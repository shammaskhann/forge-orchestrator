import tempfile
import unittest
from datetime import date
from pathlib import Path

from shelf import storage
from shelf.loans import LoanDesk
from shelf.models import Book, Library, Member

A, B = "9780306406157", "9783161484100"


def reloaded():
    library = Library(
        books={A: Book(A, "T", "X"), B: Book(B, "U", "Y")},
        members={"m1": Member("m1", "N"), "m2": Member("m2", "O")},
    )
    desk = LoanDesk(library)
    desk.checkout(A, "m1", date(2026, 3, 1))
    desk.checkout(B, "m1", date(2026, 3, 1))
    desk.give_back(A, date(2026, 3, 5))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "data.json"
        storage.save(library, path)
        first = storage.load(path)
        storage.save(first, path)
        return LoanDesk(storage.load(path))


class Hidden(unittest.TestCase):
    def test_c1_return_date_is_kept(self):
        loan = next(x for x in reloaded().library.loans if x.isbn == A)
        self.assertEqual(loan.returned_on, date(2026, 3, 5))

    def test_c2_book_can_be_borrowed_again(self):
        self.assertEqual(reloaded().checkout(A, "m2", date(2026, 3, 6)).member_id, "m2")

    def test_c3_active_loans_stay_active(self):
        self.assertIsNotNone(reloaded().active(B))
