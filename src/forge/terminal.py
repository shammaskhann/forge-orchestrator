"""What FORGE prints. Models, servers and repositories wrote much of it, so none of it may steer the terminal."""

from rich.console import Console
from rich.segment import Segment


def clean(value: object) -> str:
    """The text without control or other invisible characters; new lines and tabs stay."""
    return "".join(c for c in str(value) if c.isprintable() or c in "\n\t")


class CleanConsole(Console):
    """Cleans everything it prints, table cells too; only Rich's own colours are left."""

    def render(self, renderable, options=None):
        for piece in super().render(renderable, options):
            yield piece if piece.control else Segment(clean(piece.text), piece.style)


out = CleanConsole(highlight=False)
