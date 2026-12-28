"""Run the setup and check commands registered for a project."""

import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Check, ProjectConfig
from .context import redact
from .process import run_process, search_path


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str
    seconds: float
    missing: bool = False  # the program is not on this PC, so no change to the project can help


# Projects often ship their own pinned copy of the build tool.
WRAPPERS = {"mvn": "mvnw", "gradle": "gradlew"}


def find_program(name: str, cwd: Path) -> str | None:
    """Full path of a check's program: a file in the project (./mvnw) or a command on PATH."""
    if "/" in name or "\\" in name:
        # On Windows the file without an extension is usually the Unix script next to the .cmd one.
        endings = (".cmd", ".bat", ".exe", "") if os.name == "nt" else ("",)
        return next((str(p) for e in endings if (p := cwd / (name + e)).is_file()), None)
    if found := shutil.which(name, path=search_path()):
        return found
    return find_program(f"./{WRAPPERS[name]}", cwd) if name in WRAPPERS else None


async def run_checks(
    cfg: ProjectConfig, cwd: Path, log_dir: Path, cancelled: Callable[[], bool]
) -> list[CheckResult]:
    results = []
    for step in cfg.setup:
        results.append(await _run(step, cwd, log_dir, cancelled))
        if not results[-1].passed:
            return results  # checks would only repeat the setup failure
    for check in cfg.checks:
        results.append(await _run(check, cwd, log_dir, cancelled))
    return results


async def _run(check: Check, cwd: Path, log_dir: Path, cancelled) -> CheckResult:
    name = check.command[0]
    exe = find_program(name, cwd)
    if not exe:
        # A missing file inside the project may be the agents' work; a missing program never is.
        installable = "/" not in name and "\\" not in name
        return CheckResult(check.name, False, f"command not found: {name}", 0, missing=installable)
    p = await run_process(
        [exe, *check.command[1:]], cwd, log_dir, name=f"check-{check.name}",
        timeout=check.timeout_seconds, cancelled=cancelled,
    )  # fmt: skip
    note = f"timed out after {check.timeout_seconds}s\n" if p.timed_out else ""
    passed = p.exit_code == 0 and not p.timed_out and not p.cancelled
    # Agents and reports get this text, and a failing test can print a credential.
    output = redact((p.stdout + "\n" + p.stderr).strip()[-60_000:])[-6000:]
    return CheckResult(check.name, passed, note + output, p.seconds)
