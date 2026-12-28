"""ISBN-13 numbers."""


def normalize(text: str) -> str:
    """Return the 13 digits of an ISBN, or raise ValueError.

    Hyphens and spaces are ignored. The digits, weighted 1, 3, 1, 3 and so on, must add up to a
    multiple of 10.
    """
    cleaned = text.replace("-", "").replace(" ", "")
    if len(cleaned) != 13 or not cleaned.isdigit():
        raise ValueError(f"not an ISBN-13: {text!r}")
    total = sum(int(digit) * (1 if place % 2 == 0 else 3) for place, digit in enumerate(cleaned))
    if total % 10:
        raise ValueError(f"wrong check digit: {text!r}")
    return cleaned
