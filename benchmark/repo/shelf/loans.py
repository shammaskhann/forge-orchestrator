"""Lending and returning books."""

from datetime import date, timedelta

from . import config
from .fees import late_fee
from .models import Library, Loan


class LoanError(Exception):
    pass


class LoanDesk:
    def __init__(self, library: Library):
        self.library = library

    def active(self, isbn: str) -> Loan | None:
        return next((x for x in self.library.loans if x.isbn == isbn and x.returned_on is None), None)

    def checkout(self, isbn: str, member_id: str, today: date) -> Loan:
        if isbn not in self.library.books:
            raise LoanError(f"no book {isbn}")
        if member_id not in self.library.members:
            raise LoanError(f"no member {member_id}")
        if self.active(isbn):
            raise LoanError(f"{isbn} is already on loan")
        mine = [x for x in self.library.loans if x.member_id == member_id]
        if len(mine) >= config.MAX_LOANS:
            raise LoanError(f"{member_id} already has {config.MAX_LOANS} books")
        loan = Loan(isbn, member_id, today, today + timedelta(days=config.LOAN_DAYS))
        self.library.loans.append(loan)
        return loan

    def give_back(self, isbn: str, today: date) -> int:
        """Return a book and get the late fee in cents."""
        loan = self.active(isbn)
        if loan is None:
            raise LoanError(f"{isbn} is not on loan")
        loan.returned_on = today
        return late_fee(loan.due_on, today)

    def overdue(self, today: date) -> list[Loan]:
        return [x for x in self.library.loans if x.returned_on is None and x.due_on < today]
