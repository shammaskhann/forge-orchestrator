"""The command line: python -m shelf.cli <command>."""

import argparse
import os
import sys
from datetime import date
from pathlib import Path

from . import config, storage
from .catalog import Catalog
from .loans import LoanDesk, LoanError
from .models import Member
from .report import summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shelf")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="add a book")
    for name in ("isbn", "title", "author"):
        add.add_argument(name)
    join = commands.add_parser("join", help="add a member")
    join.add_argument("member_id")
    join.add_argument("name")
    checkout = commands.add_parser("checkout", help="lend a book")
    checkout.add_argument("isbn")
    checkout.add_argument("member_id")
    back = commands.add_parser("return", help="take a book back")
    back.add_argument("isbn")
    report = commands.add_parser("report", help="count books and loans")
    for command in (checkout, back, report):
        command.add_argument("--today", type=date.fromisoformat, default=date.today())
    return parser


def main(argv: list[str] | None = None) -> int:
    """Exit code 0 on success and 2 when the request cannot be carried out."""
    args = _parser().parse_args(argv)
    path = Path(os.environ.get(config.DATA_ENV) or config.DATA_FILE)
    library = storage.load(path)
    desk = LoanDesk(library)
    try:
        if args.command == "add":
            Catalog(library).add(args.isbn, args.title, args.author)
        elif args.command == "join":
            library.members[args.member_id] = Member(args.member_id, args.name)
        elif args.command == "checkout":
            print("due", desk.checkout(args.isbn, args.member_id, args.today).due_on)
        elif args.command == "return":
            print("fee", desk.give_back(args.isbn, args.today))
        else:
            print(summary(desk, args.today))
    except (LoanError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    storage.save(library, path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
