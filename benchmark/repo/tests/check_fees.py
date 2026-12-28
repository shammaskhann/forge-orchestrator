import unittest
from datetime import date

from shelf.fees import late_fee


class FeeTest(unittest.TestCase):
    def test_on_time_is_free(self):
        self.assertEqual(late_fee(date(2026, 3, 1), date(2026, 3, 1)), 0)

    def test_a_week_late(self):
        self.assertEqual(late_fee(date(2026, 3, 1), date(2026, 3, 8)), 175)


if __name__ == "__main__":
    unittest.main()
