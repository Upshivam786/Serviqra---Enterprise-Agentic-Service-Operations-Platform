"""How many sign-ins may fail (M4 of the web app design).

Attempts are counted in PostgreSQL, so the limit holds for any number of API
processes, and an attempt counts before its password is checked, so many at the
same moment do not get past it. Every email is treated alike, whether it has an
account or not.

Counted together are the failures of one email from one address. One address may
fail far more often with all emails together, and then waits only shortly, because
colleagues can share it. A browser that signed in before has a count of its own,
which no stranger can use up.

There is no count of one email from everywhere, on purpose: with a few addresses, a
stranger could keep it full and lock the owner out for as long as they like.
"""

import hashlib
import hmac
import ipaddress
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from app.repositories import cases as case_repository
from app.repositories import sign_ins
from app.services.errors import SignInLimitError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SignInLimits:
    own: int = 5  # one email from one address, or from one known browser
    shared: int = 50  # one address, with every email
    period: timedelta = timedelta(hours=1)
    first_wait: timedelta = timedelta(minutes=1)  # doubles with each further failure
    longest_wait: timedelta = timedelta(minutes=5)


@dataclass(frozen=True)
class _Count:
    key: UUID
    is_shared: bool


@dataclass(frozen=True)
class Attempt:
    counts: tuple[_Count, ...]


def start(
    session: Session,
    key: bytes,
    limits: SignInLimits,
    *,
    email: str,
    address: str,
    browser: str | None,
) -> Attempt:
    """Count a new attempt, or refuse it. Commits."""
    counts = _counts(key, email.lower(), _network(address), browser)
    try:
        sign_ins.lock(session, [count.key for count in counts])
        now = case_repository.clock(session)
        waits = [_wait(session, count, limits, now) for count in counts]
        if any(waits):
            logger.warning("sign-in refused", extra={"reason": "too_many_failures"})
            raise SignInLimitError(retry_after_seconds=math.ceil(max(waits)))
        sign_ins.add(session, sign_ins.STARTED, [count.key for count in counts], now)
        session.commit()
    except Exception:
        session.rollback()
        raise
    return Attempt(counts)


def succeeded(session: Session, attempt: Attempt) -> None:
    """The password was right: this one was no failure. Commits."""
    now = case_repository.clock(session)
    sign_ins.add(session, sign_ins.SUCCEEDED, [count.key for count in attempt.counts], now)
    session.commit()


def _counts(key: bytes, email: str, address: str, browser: str | None) -> tuple[_Count, ...]:
    def count(kind: str, *values: str, is_shared: bool = False) -> _Count:
        text = "\0".join((kind, *values)).encode()
        digest = hmac.new(key, text, hashlib.sha256).digest()
        return _Count(UUID(bytes=digest[:16]), is_shared)

    if browser:
        return (count("browser", email, browser),)
    return (
        count("email and address", email, address),
        count("address", address, is_shared=True),
    )


def _network(address: str) -> str:
    """One household or office has a whole /64 of IPv6, so that counts as one address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip.packed, 64), strict=False))
    return str(ip)


def _wait(session: Session, count: _Count, limits: SignInLimits, now: datetime) -> float:
    """0 if another attempt may start now, else the seconds until then."""
    events = sign_ins.since(session, count.key, now - limits.period)
    failures, last = 0, None
    for action, at in events:
        if action == sign_ins.STARTED:
            failures, last = failures + 1, at
        elif count.is_shared:  # of others too, so one success says nothing about the rest
            failures = max(0, failures - 1)
        else:
            failures = 0
    more = failures - (limits.shared if count.is_shared else limits.own)
    if last is None or more < 0:
        return 0
    wait = limits.first_wait
    if not count.is_shared:
        wait = min(limits.first_wait * 2 ** min(more, 20), limits.longest_wait)
    return max(0.0, (last + wait - now).total_seconds())
