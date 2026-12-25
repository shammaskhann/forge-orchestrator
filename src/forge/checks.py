"""Run the setup and check commands registered for a project."""

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Check, ProjectConfig
from .process import run_process, search_path


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str
    seconds: float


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
    exe = shutil.which(check.command[0], path=search_path())
    if not exe:
        return CheckResult(check.name, False, f"command not found: {check.command[0]}", 0)
    p = await run_process(
        [exe, *check.command[1:]], cwd, log_dir, name=f"check-{check.name}",
        timeout=check.timeout_seconds, cancelled=cancelled,
    )  # fmt: skip
    note = f"timed out after {check.timeout_seconds}s\n" if p.timed_out else ""
    passed = p.exit_code == 0 and not p.timed_out and not p.cancelled
    return CheckResult(check.name, passed, note + (p.stdout + "\n" + p.stderr).strip()[-6000:], p.seconds)
