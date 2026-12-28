"""A short text summary of the library."""

from datetime import date

from .loans import LoanDesk


def summary(desk: LoanDesk, today: date) -> str:
    library = desk.library
    out = sum(x.returned_on is None for x in library.loans)
    return "\n".join(
        [
            f"books: {len(library.books)}",
            f"members: {len(library.members)}",
            f"on loan: {out}",
            f"overdue: {len(desk.overdue(today))}",
        ]
    )
