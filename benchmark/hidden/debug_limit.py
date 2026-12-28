import unittest
from datetime import date

from shelf.loans import LoanDesk, LoanError
from shelf.models import Book, Library, Member

DAY = date(2026, 3, 1)
BOOKS = ["b1", "b2", "b3", "b4", "b5"]


def make():
    library = Library(
        books={i: Book(i, i, "A") for i in BOOKS},
        members={"m1": Member("m1", "N"), "m2": Member("m2", "O")},
    )
    return LoanDesk(library)


class Hidden(unittest.TestCase):
    def test_c1_returned_books_do_not_count(self):
        desk = make()
        for isbn in BOOKS[:3]:
            desk.checkout(isbn, "m1", DAY)
            desk.give_back(isbn, DAY)
        for isbn in BOOKS[:3]:
            desk.checkout(isbn, "m1", DAY)

    def test_c2_still_at_most_three_at_once(self):
        desk = make()
        desk.checkout("b5", "m1", DAY)
        desk.give_back("b5", DAY)
        for isbn in BOOKS[:3]:
            desk.checkout(isbn, "m1", DAY)
        with self.assertRaises(LoanError):
            desk.checkout("b4", "m1", DAY)
        desk.checkout("b4", "m2", DAY)
