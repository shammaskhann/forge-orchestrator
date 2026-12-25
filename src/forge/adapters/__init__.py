from ..config import Settings
from .antigravity import Antigravity
from .base import Adapter
from .claude import Claude
from .opencode import OpenCode


def all_adapters(settings: Settings) -> dict[str, Adapter]:
    return {a.name: a(settings) for a in (Claude, Antigravity, OpenCode)}
