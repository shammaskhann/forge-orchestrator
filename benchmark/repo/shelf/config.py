"""The library's rules, in one place."""

LOAN_DAYS = 14
GRACE_DAYS = 2  # a loan this late or less costs nothing
DAILY_FEE_CENTS = 25
MAX_FEE_CENTS = 1000
MAX_LOANS = 3  # books one member may hold at the same time
DATA_FILE = "shelf.json"
DATA_ENV = "SHELF_DATA"
