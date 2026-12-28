import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from shelf import storage
from shelf.loans import LoanDesk, LoanError
from shelf.models import Book, Library, Member

ISBN, START = "9780306406157", date(2026, 3, 1)
DUE = START + timedelta(days=14)


def lend():
    library = Library(books={ISBN: Book(ISBN, "T", "A")}, members={"m1": Member("m1", "N")})
    desk = LoanDesk(library)
    return desk, desk.checkout(ISBN, "m1", START)


class Hidden(unittest.TestCase):
    def test_c1_extends_from_the_current_due_date(self):
        desk, loan = lend()
        self.assertEqual(loan.renewals, 0)
        renewed = desk.renew(ISBN, START + timedelta(days=3))
        self.assertEqual(renewed.due_on, DUE + timedelta(days=14))
        self.assertEqual(renewed.renewals, 1)
        self.assertEqual(desk.active(ISBN).due_on, DUE + timedelta(days=14))

    def test_c1_allowed_on_the_due_date(self):
        desk, _ = lend()
        self.assertEqual(desk.renew(ISBN, DUE).due_on, DUE + timedelta(days=14))

    def test_c2_not_on_loan(self):
        desk, _ = lend()
        with self.assertRaises(LoanError):
            desk.renew("9783161484100", START)

    def test_c2_overdue(self):
        desk, loan = lend()
        with self.assertRaises(LoanError):
            desk.renew(ISBN, DUE + timedelta(days=1))
        self.assertEqual(loan.due_on, DUE)

    def test_c2_only_once(self):
        desk, loan = lend()
        desk.renew(ISBN, START)
        with self.assertRaises(LoanError):
            desk.renew(ISBN, START)
        self.assertEqual(loan.due_on, DUE + timedelta(days=14))

    def test_c3_survives_save_and_load(self):
        desk, _ = lend()
        desk.renew(ISBN, START)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data.json"
            storage.save(desk.library, path)
            loan = LoanDesk(storage.load(path)).active(ISBN)
        self.assertEqual((loan.renewals, loan.due_on), (1, DUE + timedelta(days=14)))
