"""A record of what all paid calls together may cost, for measuring (D64).

The limits in the database are for each day and each database. This one is for a
whole piece of work: it is a file, so it outlives test databases, and every process
that uses the same file shares it. The most a call can cost is written down before
the call is made. The real cost replaces that afterwards. If it never becomes
known, the highest one stays. The file holds numbers and names of models only.
"""

import fcntl
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Self
from uuid import uuid4

from app.core.config import Settings


class SpendingLimitError(Exception):
    """The next call could cost more than is left, or the record cannot be trusted."""


class SpendingRecord:
    def __init__(self, path: Path, limit: Decimal) -> None:
        self.path, self.limit = path, limit

    @classmethod
    def of(cls, settings: Settings) -> Self | None:
        """None if no file is set: then only the limits in the database hold."""
        if not settings.spending_file:
            return None
        return cls(Path(settings.spending_file), settings.spending_limit)

    def reserve(self, model: str, highest: Decimal) -> str:
        """Write down a call that is about to be made, or refuse it."""
        id_ = uuid4().hex

        def add(spent: Decimal) -> dict[str, Any]:
            if spent + highest > self.limit:
                raise SpendingLimitError
            at = datetime.now(UTC).isoformat(timespec="seconds")
            return {"id": id_, "at": at, "model": model, "highest": str(highest)}

        self._write(add)
        return id_

    def settle(self, id_: str, cost: Decimal) -> None:
        self._write(lambda _: {"id": id_, "cost": str(cost)})

    def spent(self) -> Decimal:
        """Real costs, and the highest ones of calls whose cost is not known."""
        if not self.path.exists():
            return Decimal(0)
        with self.path.open(encoding="utf-8") as file:
            fcntl.flock(file, fcntl.LOCK_SH)
            return _total(file.read())

    def _write(self, line_for: Callable[[Decimal], dict[str, Any]]) -> None:
        with self.path.open("a+", encoding="utf-8") as file:
            fcntl.flock(file, fcntl.LOCK_EX)  # until the file is closed
            file.seek(0)
            line = line_for(_total(file.read()))
            file.write(json.dumps(line) + "\n")
            file.flush()
            os.fsync(file.fileno())


def _total(text: str) -> Decimal:
    costs: dict[str, Decimal] = {}
    try:
        for line in text.splitlines():
            row = json.loads(line)
            cost = Decimal(row["cost"] if "cost" in row else row["highest"])
            if not cost.is_finite() or cost < 0 or ("cost" in row) != (row["id"] in costs):
                raise SpendingLimitError
            costs[row["id"]] = cost
    except (ValueError, KeyError, TypeError, InvalidOperation):
        # Whatever is damaged could have been a cost.
        raise SpendingLimitError from None
    return sum(costs.values(), Decimal(0))
