"""Open the app in its own window, and create a desktop shortcut."""

import os
import subprocess
import sys
import webbrowser
from pathlib import Path

import psutil

from .config import ROOT
from .process import program

_BROWSERS = {
    "brave.exe": "BraveSoftware/Brave-Browser/Application/brave.exe",
    "chrome.exe": "Google/Chrome/Application/chrome.exe",
    "msedge.exe": "Microsoft/Edge/Application/msedge.exe",
}


def _browser() -> Path | None:
    """A browser that supports app windows, preferring one that is running, to save memory."""
    bases = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    found = {}
    for name, rest in _BROWSERS.items():
        for base in filter(None, bases):
            if (Path(base) / rest).exists():
                found.setdefault(name, Path(base) / rest)
    running = {(p.info["name"] or "").lower() for p in psutil.process_iter(["name"])}
    ordered = sorted(found, key=lambda n: (n not in running, n != "msedge.exe"))
    return found[ordered[0]] if ordered else None


def open_window(url: str) -> None:
    if browser := _browser():
        subprocess.Popen([str(browser), f"--app={url}", "--window-size=1500,940"])
    else:
        webbrowser.open(url)


_SHORTCUT = """
$s = (New-Object -ComObject WScript.Shell).CreateShortcut(
  [IO.Path]::Combine([Environment]::GetFolderPath('Desktop'), 'FORGE.lnk'))
$s.TargetPath = $env:FORGE_TARGET
$s.Arguments = '-m forge.cli ui'
$s.WorkingDirectory = $env:FORGE_ROOT
$s.IconLocation = $env:FORGE_ICON
$s.Description = 'FORGE'
$s.Save()
$s.FullName
"""


def create_shortcut() -> str:
    target = Path(sys.executable).with_name("pythonw.exe")
    env = os.environ | {
        "FORGE_TARGET": str(target), "FORGE_ROOT": str(ROOT), "FORGE_ICON": str(ROOT / "src/forge/console/forge.ico"),
    }  # fmt: skip
    p = subprocess.run(
        [program("powershell") or "powershell", "-NoProfile", "-Command", _SHORTCUT],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return p.stdout.strip()
