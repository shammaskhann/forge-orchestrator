import unittest

from shelf.catalog import Catalog
from shelf.models import Library


class CatalogTest(unittest.TestCase):
    def test_add_and_search(self):
        catalog = Catalog(Library())
        catalog.add("978-0-306-40615-7", " Signals ", "Ann Lee")
        self.assertEqual([b.title for b in catalog.search("sign")], ["Signals"])

    def test_duplicate_is_rejected(self):
        catalog = Catalog(Library())
        catalog.add("9780306406157", "Signals", "Ann Lee")
        with self.assertRaises(ValueError):
            catalog.add("9780306406157", "Signals", "Ann Lee")


if __name__ == "__main__":
    unittest.main()
