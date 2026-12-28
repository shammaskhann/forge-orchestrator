"""The books the library owns."""

from .isbn import normalize
from .models import Book, Library


class Catalog:
    def __init__(self, library: Library):
        self.library = library

    def add(self, isbn: str, title: str, author: str) -> Book:
        number = normalize(isbn)
        if number in self.library.books:
            raise ValueError(f"{number} is already in the catalog")
        book = Book(number, title.strip(), author.strip())
        self.library.books[number] = book
        return book

    def search(self, text: str) -> list[Book]:
        """Books whose title contains the text, ignoring case, sorted by title."""
        wanted = text.strip().casefold()
        found = [b for b in self.library.books.values() if wanted in b.title.casefold()]
        return sorted(found, key=lambda b: b.title.casefold())
