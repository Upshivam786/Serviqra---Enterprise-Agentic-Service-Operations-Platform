"""The filters of the case list (M1): they only leave out cases, and never show or count others."""

from itertools import product

import pytest
from sqlalchemy import select

from app.models import AuditEvent, CaseStatus, RoleName
from tests.integration.test_case_service import VISIBLE

CASES = "/api/v1/cases"
# Whoever may not know whether somebody has a case (D5).
NO_STAFF = {"customer_a", "customer_b", "unlinked_customer", "roleless"}
STATUSES = [None, *CaseStatus]


@pytest.fixture
def ask(client, world, auth):
    def ask(name, **params):
        return client.get(CASES, params=params, headers=auth(world.users[name]))

    return ask


@pytest.fixture
def mixed(session, world):
    """The cases of `world`, in different statuses."""
    order = [CaseStatus.IN_PROGRESS, CaseStatus.OPEN, CaseStatus.ESCALATED]
    for n, case in enumerate(world.cases.values()):
        case.status = order[n % 3]
    session.commit()
    return world


def expected(world, name, assigned, status):
    """The same rules once more, on the cases of VISIBLE."""
    me = world.users[name].id
    wanted = {None: lambda _: True, "me": lambda a: a == me, "none": lambda a: a is None}[assigned]
    return [
        str(case.id)
        for key, case in reversed(world.cases.items())  # newest first
        if key in VISIBLE[name]
        and wanted(case.assigned_to_user_id)
        and status in (None, case.status)
    ]


@pytest.mark.parametrize("name", VISIBLE)
def test_every_role_with_every_filter(ask, mixed, name):
    found = 0
    for assigned, status in product((None, "me", "none"), STATUSES):
        params = {"assigned": assigned, "status": status and status.value}
        response = ask(name, **{key: value for key, value in params.items() if value})
        if assigned and name in NO_STAFF:
            assert (response.status_code, response.json()["code"]) == (403, "forbidden")
            continue
        body = response.json()
        ids = expected(mixed, name, assigned, status)
        assert [item["id"] for item in body["items"]] == ids, (assigned, status)
        assert body["total"] == len(ids)
        found += len(ids)
    assert bool(found) == bool(VISIBLE[name])


def test_the_example_world_really_tests_the_filters(mixed):
    assert expected(mixed, "agent", "me", None) != expected(mixed, "agent", "none", None) != []
    assert expected(mixed, "agent", "me", CaseStatus.ESCALATED)
    # Exists, but the agent may not see it.
    assert len(expected(mixed, "manager", "none", None)) > len(
        expected(mixed, "agent", "none", None)
    )


@pytest.mark.parametrize("name", ["agent", "manager"])
def test_pages_of_a_filtered_list(ask, mixed, name):
    ids = expected(mixed, name, "none", None)
    pages = [ask(name, assigned="none", limit=1, offset=n).json() for n in range(len(ids) + 1)]
    assert [item["id"] for page in pages for item in page["items"]] == ids
    assert {page["total"] for page in pages} == {len(ids)}


@pytest.mark.parametrize(
    "params", [{"assigned": "teammate"}, {"assigned": ""}, {"status": "lost"}, {"status": ""}]
)
def test_unknown_filters_are_refused(ask, params):
    assert ask("agent", **params).status_code == 422


@pytest.mark.parametrize("name", ["administrator", "auditor"])
def test_the_audit_log_holds_the_filters(ask, session, mixed, name):
    page = ask(name, assigned="none", status="open", limit=10).json()
    (record,) = session.scalars(select(AuditEvent).where(AuditEvent.action == "case.listed"))
    assert record.details == {
        "limit": 10,
        "offset": 0,
        "assigned": "none",
        "status": "open",
        "case_ids": [item["id"] for item in page["items"]],
    }


def test_customer_plus_staff_is_refused_with_every_filter(client, make_user, auth):
    header = auth(make_user(RoleName.CUSTOMER, RoleName.SUPPORT_AGENT))
    for params in ({}, {"assigned": "me"}, {"status": "open"}):
        response = client.get(CASES, params=params, headers=header)
        assert (response.status_code, response.json()["code"]) == (403, "role_conflict")
