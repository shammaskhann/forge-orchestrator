"""What to do after a failed attempt. Pure and deterministic: the same facts give the same answer."""

from dataclasses import dataclass
from enum import StrEnum

from .config import RetrySettings, Settings
from .contract import ErrorCategory, ExecutionError


class Action(StrEnum):
    RETRY = "retry"  # same engine, same prompt
    REPAIR = "repair"  # same engine, ask only for the missing or invalid parts
    FEEDBACK = "feedback"  # same engine, redo the work, told why it was rejected
    FALLBACK = "fallback"  # next eligible engine
    STOP = "stop"  # needs the user


@dataclass(frozen=True)
class Decision:
    action: Action
    delay_seconds: float
    reason: str  # shown to the user
    reconcile: bool  # first save the partial diff and reset the worktree


@dataclass(frozen=True)
class Rule:
    problem: str  # what happened, in plain words
    advice: str  # what the user can do when FORGE has to stop
    again: Action | None = None  # how the same engine may be tried again, if at all
    limit: str | int = 0  # how many such tries: a number, or the RetrySettings field that says
    fallback_first: bool = False  # try the same engine only when no other one is left
    backoff: float = 0  # first wait in seconds; it doubles with each attempt


C = ErrorCategory
RULES: dict[ErrorCategory, Rule] = {
    C.NETWORK: Rule(
        "The connection failed", "Check your network, then resume.",
        Action.RETRY, "transient_network", backoff=5,
    ),
    C.RATE_LIMIT: Rule(
        "The usage limit was reached", "Wait for the limit to reset, then resume.",
        Action.RETRY, "rate_limits", fallback_first=True, backoff=30,
    ),
    C.AUTH: Rule("The engine is not signed in", "Sign in to the engine, then resume."),
    C.MISSING_BINARY: Rule("The engine program was not found", "Install it or set its path, then resume."),
    C.PERMISSION: Rule(
        "The engine was not allowed to do something it needed", "Change the request or the engine, then resume."
    ),
    C.INVALID_OUTPUT: Rule(
        "The answer was not in the required form", "Resume to try again, or reword the request.",
        Action.REPAIR, "malformed_output",
    ),
    C.SCOPE: Rule(
        "The changes went outside the allowed files", "Make the request clearer about which files may change.",
        Action.FEEDBACK, 1,
    ),
    C.EVIDENCE: Rule(
        "The work claimed was not there to check", "Resume to try again, or reword the request.",
        Action.FEEDBACK, 1,
    ),
    C.TIMEOUT: Rule(
        "The engine ran out of time", "Ask for a smaller task or allow more time, then resume.",
        Action.RETRY, "timeout", fallback_first=True,
    ),
    C.STALLED: Rule("The engine went silent", "Resume to try again.", Action.RETRY, 1),
    C.ENGINE: Rule("The engine reported an error", "Read the error, fix its cause, then resume.", Action.RETRY, 1),
    C.CANCELLED: Rule("The run was cancelled", "Resume when you are ready."),
}  # fmt: skip


def retryable(category: ErrorCategory) -> bool:
    """Whether trying the same engine again can ever help."""
    return RULES[category].again is not None


def _limit(rule: Rule, retry: RetrySettings) -> int:
    if isinstance(rule.limit, int):
        return rule.limit
    value = getattr(retry, rule.limit)
    # An on/off setting allows as many tries as max_attempts does.
    if isinstance(value, bool):
        return retry.max_attempts if value else 0
    return value


def _used(rule: Rule, category: ErrorCategory, history: list[ErrorCategory]) -> int:
    """Earlier failures that already spent this rule's tries; SCOPE and EVIDENCE share theirs."""
    return sum(RULES[c].again == rule.again if rule.again != Action.RETRY else c == category for c in history)


def decide(
    error: ExecutionError,
    *,
    attempts_on_engine: int,
    history: list[ErrorCategory],
    has_fallback: bool,
    wrote_files: bool,
    settings: Settings,
) -> Decision:
    """`attempts_on_engine` counts the attempt that just failed; `history` holds only the ones before it."""
    category, retry = error.category, settings.retry
    rule = RULES[category]

    def answer(action: Action, what: str, delay: float = 0) -> Decision:
        return Decision(action, delay, f"{rule.problem}. {what}", wrote_files)

    if category == C.CANCELLED:
        return answer(Action.STOP, rule.advice)
    may_repeat = (
        rule.again is not None
        and not (rule.fallback_first and has_fallback)
        and attempts_on_engine < retry.max_attempts
        and _used(rule, category, history) < _limit(rule, retry)
    )
    delay = 0.0
    if may_repeat and rule.backoff:
        said = error.retry_after_seconds
        delay = said if said is not None else rule.backoff * 2 ** (attempts_on_engine - 1)
        # A wait the provider asked for is not cut short; a guess of our own is.
        if said is None:
            delay = min(delay, retry.max_backoff_seconds)
        may_repeat = delay <= retry.max_backoff_seconds
    if may_repeat:
        words = {
            Action.RETRY: f"Trying again in {delay:.0f} seconds." if delay else "Trying again.",
            Action.REPAIR: "Asking for the missing or wrong parts.",
            Action.FEEDBACK: "Asking for the work again, with the reason.",
        }
        return answer(rule.again, words[rule.again], delay)
    if has_fallback:
        return answer(Action.FALLBACK, "Switching to another engine.")
    return answer(Action.STOP, rule.advice)
