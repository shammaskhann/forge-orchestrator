"""Run child processes with a timeout, cancellation, memory tracking and full-tree kill."""

import asyncio
import ctypes
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil

# Everything else in the environment (API keys, tokens) is withheld from agents and tests.
_ENV_KEEP = {
    "ALLUSERSPROFILE", "ANDROID_HOME", "ANDROID_SDK_ROOT", "APPDATA", "COMMONPROGRAMFILES", "COMSPEC", "HOME", "HOMEDRIVE", "HOMEPATH", "HTTPS_PROXY",
    "HTTP_PROXY", "JAVA_HOME", "LANG", "LOCALAPPDATA", "NO_PROXY", "NUMBER_OF_PROCESSORS", "OS", "PATH", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE", "SYSTEMROOT",
    "TEMP", "TMP", "USERDOMAIN", "USERNAME", "USERPROFILE", "WINDIR",
}  # fmt: skip


# Parsers need the final events only; the whole output stays on disk, itself capped.
STDOUT_KEPT = 8 * 2**20
STDERR_KEPT = 64 * 2**10
MAX_LOG_BYTES = 200 * 2**20
OUTPUT_LIMIT = "output limit"  # ProcResult.ended when the log cap stopped the process


def search_path() -> str:
    """PATH plus ~/.local/bin, where uv and the engines install themselves."""
    return os.pathsep.join([os.environ.get("PATH", ""), str(Path.home() / ".local/bin")])


def program(name: str) -> str | None:
    """Full path of a command on PATH. Windows by itself looks in the current folder first, and that may be a
    project with its own git.exe in it."""
    for folder in search_path().split(os.pathsep):
        if os.path.isabs(folder) and (found := shutil.which(os.path.join(folder, name))):
            return found
    return None


def git_program() -> str:
    global _git
    if _git is None or not os.path.exists(_git):
        _git = program("git")
        if _git is None:
            raise RuntimeError("git was not found; install Git for Windows")
    return _git


_git: str | None = None


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k.upper(): v for k, v in os.environ.items() if k.upper() in _ENV_KEEP}
    env["PATH"] = search_path()
    return env | {"PYTHONUTF8": "1", "GIT_TERMINAL_PROMPT": "0"} | (extra or {})


@dataclass
class ProcResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    cancelled: bool
    peak_mb: int
    seconds: float
    ended: str | None = None  # why `watch` or the log cap stopped the process


def _tree(proc: psutil.Process) -> list[psutil.Process]:
    try:
        return [*proc.children(recursive=True), proc]
    except psutil.Error:
        return []


def kill_tree(pid: int, started: float | None = None) -> bool:
    """Kill a process and its children. `started` guards against a reused pid."""
    try:
        root = psutil.Process(pid)
        if started is not None and abs(root.create_time() - started) > 1:
            return False
    except psutil.Error:
        return False
    victims = _tree(root)
    for p in reversed(victims):  # parent first, so it cannot start replacements
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(victims, timeout=5)
    return True


def is_alive(pid: int | None, started: float | None) -> bool:
    try:
        return pid is not None and abs(psutil.Process(pid).create_time() - (started or 0)) <= 1
    except psutil.Error:
        return False


def _sample(pid: int, seen: dict[int, float]) -> int:
    """Total memory of a process tree in bytes; remembers each member in `seen`."""
    total = 0
    try:
        members = _tree(psutil.Process(pid))
    except psutil.Error:
        return 0
    for p in members:
        try:
            total += p.memory_info().rss
            seen[p.pid] = p.create_time()
        except psutil.Error:
            pass
    return total


def _job(child: subprocess.Popen):
    """A Windows job holding the child and everything it starts, even once their parents are gone.

    Closing the handle does not kill them, so agents still survive FORGE itself dying.
    """
    if os.name != "nt":
        return None
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32")
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    if not k.AssignProcessToJobObject(job, int(child._handle)):
        k.CloseHandle(job)
        return None
    return k, job


def _end_job(job) -> None:
    if job:
        k, handle = job
        k.TerminateJobObject(handle, 1)
        k.CloseHandle(handle)


def _tail(path: Path, limit: int) -> str:
    """The last `limit` bytes of a log, starting at a whole line."""
    size = path.stat().st_size
    with path.open("rb") as f:
        f.seek(max(0, size - limit))
        data = f.read(limit)
    if size > limit:
        data = data[data.find(b"\n") + 1 :]  # nothing found: keep it all
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n")


def kill_leftovers(folder: Path) -> None:
    """Stop what a FORGE that died left running. Their folders still hold the mark each process has."""
    for mark in folder.rglob("*.pid"):
        try:
            pid, started = mark.read_text().split()
            kill_tree(int(pid), float(started))
        except ValueError:  # FORGE died while writing it
            pass
        mark.unlink(missing_ok=True)


async def run_process(
    argv: list[str],
    cwd: Path,
    log_dir: Path,
    *,
    name: str = "process",
    stdin: str = "",
    env: dict[str, str] | None = None,
    timeout: float = 600,
    cancelled: Callable[[], bool] = lambda: False,
    on_start: Callable[[int, float], None] = lambda pid, started: None,
    watch: Callable[[Path, float], str | None] = lambda output, idle: None,
    on_output: Callable[[int], None] = lambda total: None,
    max_log_bytes: int = MAX_LOG_BYTES,
) -> ProcResult:
    """`watch(output_file, seconds_since_last_output)` may return a reason to stop the process early.

    `on_output(bytes_so_far)` is called at most once a second, when stdout has grown.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    files = {k: log_dir / f"{name}.{k}" for k in ("in", "out", "err")}
    files["in"].write_text(stdin, "utf-8", newline="\n")
    mark = log_dir / f"{name}.pid"
    began = time.monotonic()
    timed_out = was_cancelled = False
    peak, ended = 0, None
    # Files rather than pipes: no deadlocks, and output survives if FORGE itself dies.
    with files["in"].open("rb") as i, files["out"].open("wb") as o, files["err"].open("wb") as e:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        child = subprocess.Popen(
            argv, cwd=cwd, stdin=i, stdout=o, stderr=e, env=clean_env(env), creationflags=flags
        )
        job = _job(child)
        seen: dict[int, float] = {}
        try:
            try:
                started = psutil.Process(child.pid).create_time()
            except psutil.Error:
                started = time.time()  # already gone; it was spawned a moment ago
            mark.write_text(f"{child.pid} {started}")
            on_start(child.pid, started)
            next_sample, size, grew = 0.0, 0, began
            while child.poll() is None:
                # Walking the process table is slow on Windows, so sample less often than we poll.
                if time.monotonic() >= next_sample:
                    peak = max(peak, _sample(child.pid, seen))
                    next_sample = time.monotonic() + 1
                    if (new := files["out"].stat().st_size) != size:
                        size, grew = new, time.monotonic()
                        on_output(size)
                    ended = watch(files["out"], time.monotonic() - grew)
                    if size + files["err"].stat().st_size > max_log_bytes:
                        ended = OUTPUT_LIMIT
                timed_out = time.monotonic() - began > timeout
                was_cancelled = cancelled()
                if timed_out or was_cancelled or ended:
                    break
                await asyncio.sleep(0.1)
        finally:
            if child.poll() is None:
                kill_tree(child.pid)
            # Children that outlived their parent.
            for pid, created in seen.items():
                if pid != child.pid:
                    kill_tree(pid, created)
            _end_job(job)
            child.wait()
            mark.unlink(missing_ok=True)
    out, err = _tail(files["out"], STDOUT_KEPT), _tail(files["err"], STDERR_KEPT)
    if ended == OUTPUT_LIMIT:
        err += f"\nforge: stopped, the process wrote more than {max_log_bytes // 2**20} MB of output"
    seconds = time.monotonic() - began
    return ProcResult(child.returncode, out, err, timed_out, was_cancelled, peak // 2**20, seconds, ended)
