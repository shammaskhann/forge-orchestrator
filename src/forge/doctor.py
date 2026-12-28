"""Find out which engines are ready."""

import asyncio

from .adapters import Adapter, all_adapters
from .config import Settings


async def _one(a: Adapter) -> dict:
    exe, result = a.executable(), {"name": a.name, "model": a.model or "default"}
    if not a.config.enabled or not exe:
        return result | {"ready": False, "detail": "disabled" if exe else "not installed"}
    health = await a.health_check()
    if health.healthy:
        detail = "signed in" if health.authenticated else "no sign-in needed"
    else:
        detail = health.error.message
    return result | {"ready": health.healthy, "detail": detail}


def engine_status(settings: Settings) -> list[dict]:
    async def every():
        return await asyncio.gather(*(_one(a) for a in all_adapters(settings).values()))

    return asyncio.run(every())
