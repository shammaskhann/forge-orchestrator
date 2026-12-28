import contextlib
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

from shelf import cli, storage
from shelf.models import Library, Loan


def run(loans, today="2026-03-20"):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "data.json"
        storage.save(Library(loans=loans), path)
        os.environ["SHELF_DATA"] = str(path)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["overdue", "--today", today])
    return code, out.getvalue().splitlines()


def loan(isbn, member, due):
    return Loan(isbn, member, date(2026, 1, 1), date.fromisoformat(due))


class Hidden(unittest.TestCase):
    def test_c1_one_line_per_overdue_loan(self):
        code, lines = run([loan("9780306406157", "m1", "2026-03-19")])
        self.assertEqual((code, lines), (0, ["9780306406157 m1 1"]))

    def test_c2_most_days_late_first_then_isbn(self):
        _, lines = run(
            [
                loan("9783161484100", "m2", "2026-03-18"),
                loan("9781861972712", "m3", "2026-03-10"),
                loan("9780306406157", "m1", "2026-03-18"),
            ]
        )
        self.assertEqual(lines, ["9781861972712 m3 10", "9780306406157 m1 2", "9783161484100 m2 2"])

    def test_c3_due_today_is_not_listed(self):
        code, lines = run([loan("9780306406157", "m1", "2026-03-20")])
        self.assertEqual((code, lines), (0, []))
