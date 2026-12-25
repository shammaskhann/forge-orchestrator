"""Find out which engines are ready."""

import asyncio
import tempfile
from pathlib import Path

from .adapters import Adapter, all_adapters
from .config import Settings
from .process import run_process


async def _one(a: Adapter) -> dict:
    exe, result = a.executable(), {"name": a.name, "model": a.model or "default"}
    if not a.config.enabled or not exe:
        return result | {"ready": False, "detail": "disabled" if exe else "not installed"}
    args = a.status_command()
    if not args:
        return result | {"ready": True, "detail": "no sign-in needed"}
    with tempfile.TemporaryDirectory() as tmp:
        p = await run_process([exe, *args], Path(tmp), Path(tmp) / "log", timeout=45)
    good = a.signed_in(p)
    return result | {"ready": good, "detail": "signed in" if good else "not signed in"}


def engine_status(settings: Settings) -> list[dict]:
    async def every():
        return await asyncio.gather(*(_one(a) for a in all_adapters(settings).values()))

    return asyncio.run(every())
