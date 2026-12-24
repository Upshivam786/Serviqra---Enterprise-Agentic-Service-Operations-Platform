"""How many searches one person may make (D58). Each can be a paid call.

Every search that starts is recorded in the audit log, and those records are
counted. So the limit holds for the route and the tool together, and for any
number of API processes and workers, because all of them share PostgreSQL.
"""

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Self
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.repositories import search_starts
from app.services import audit
from app.services.errors import SearchLimitError

MINUTE, DAY = timedelta(minutes=1), timedelta(days=1)


@dataclass(frozen=True)
class SearchLimits:
    per_minute: int = 10
    per_day: int = 200

    @classmethod
    def of(cls, settings: Settings) -> Self:
        return cls(settings.search_limit_per_minute, settings.search_limit_per_day)


def start(session: Session, user_id: UUID, limits: SearchLimits) -> None:
    """Record a new search, or refuse it. Commits, so it counts even if the search fails.

    The periods end now, so there is no moment at which everybody starts again.
    """
    # Two searches at once would otherwise both see room for one more.
    search_starts.lock(session, user_id)
    waits = [
        search_starts.seconds_until_free(session, user_id, allowed, period)
        for allowed, period in ((limits.per_minute, MINUTE), (limits.per_day, DAY))
    ]
    if any(waits):
        session.rollback()
        raise SearchLimitError(retry_after_seconds=math.ceil(max(waits)))
    audit.record(
        session, action=search_starts.ACTION, entity_type="knowledge", actor_user_id=user_id
    )
    session.commit()
