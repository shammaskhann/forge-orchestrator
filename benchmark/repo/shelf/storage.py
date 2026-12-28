"""Keep the library in one JSON file."""

import json
from datetime import date
from pathlib import Path

from .models import Book, Library, Loan, Member


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def save(library: Library, path: Path) -> None:
    data = {
        "books": [vars(b) for b in library.books.values()],
        "members": [vars(m) for m in library.members.values()],
        "loans": [
            {
                "isbn": x.isbn,
                "member_id": x.member_id,
                "borrowed_on": x.borrowed_on.isoformat(),
                "due_on": x.due_on.isoformat(),
                "returned_on": x.returned_on.isoformat() if x.returned_on else None,
            }
            for x in library.loans
        ],
    }
    Path(path).write_text(json.dumps(data, indent=2), "utf-8")


def load(path: Path) -> Library:
    """An absent file is an empty library."""
    path = Path(path)
    if not path.exists():
        return Library()
    data = json.loads(path.read_text("utf-8"))
    return Library(
        books={b["isbn"]: Book(**b) for b in data["books"]},
        members={m["member_id"]: Member(**m) for m in data["members"]},
        loans=[
            Loan(
                x["isbn"],
                x["member_id"],
                _day(x["borrowed_on"]),
                _day(x["due_on"]),
                _day(x.get("returned")),
            )
            for x in data["loans"]
        ],
    )
