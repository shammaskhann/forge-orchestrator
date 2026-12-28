import unittest

from shelf.catalog import Catalog
from shelf.models import Library


def make():
    catalog = Catalog(Library())
    catalog.add("9780306406157", "zebra tales", "Ann Lee")
    catalog.add("9783161484100", "Apple Days", "ann lee")
    catalog.add("9781861972712", "Middle", "Ann Leeson")
    return catalog


class Hidden(unittest.TestCase):
    def test_c1_matches_whole_name_ignoring_case_and_spaces(self):
        found = make().by_author("  ANN LEE ")
        self.assertEqual({b.isbn for b in found}, {"9780306406157", "9783161484100"})

    def test_c2_sorted_by_title_ignoring_case(self):
        self.assertEqual([b.title for b in make().by_author("Ann Lee")], ["Apple Days", "zebra tales"])

    def test_c3_nobody(self):
        self.assertEqual(make().by_author("Nobody"), [])
