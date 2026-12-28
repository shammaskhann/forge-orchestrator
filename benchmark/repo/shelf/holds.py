"""The queue of members waiting for a book."""


class HoldQueue:
    def __init__(self):
        self._queues: dict[str, list[str]] = {}

    def add(self, isbn: str, member_id: str) -> int:
        """Join the queue for a book and return the place in it, counted from 1."""
        queue = self._queues.setdefault(isbn, [])
        if member_id in queue:
            raise ValueError(f"{member_id} already waits for {isbn}")
        queue.append(member_id)
        return len(queue)

    def position(self, isbn: str, member_id: str) -> int | None:
        """The member's place counted from 1, or None if not waiting."""
        queue = self._queues.get(isbn, [])
        if member_id not in queue:
            return None
        return queue.index(member_id) + 1

    def next_for(self, isbn: str) -> str | None:
        """Take the longest-waiting member out of the queue, or None if nobody waits."""
        queue = self._queues.get(isbn, [])
        return queue.pop(0) if queue else None

    def cancel(self, isbn: str, member_id: str) -> bool:
        """Leave the queue. False if the member was not in it."""
        queue = self._queues.get(isbn, [])
        if member_id not in queue:
            return False
        queue.remove(member_id)
        return True
