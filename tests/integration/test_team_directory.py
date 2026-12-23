"""Listing teams and the agents who can be assigned cases."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.models import AuditEvent, RoleName, SupportTeam, SupportTeamMember
from app.services import case_policy
from app.services.case_assignment import lock_eligibility
from tests.integration.test_case_api import documented_codes
from tests.integration.test_case_assignment import outcome

TEAMS = "/api/v1/support-teams"


@pytest.fixture
def teams(world):
    return {
        "Deliveries": world.cases["a_queue"].team_id,
        "Legacy": world.cases["b_inactive_queue"].team_id,  # inactive
        "Billing": world.cases["b_other_queue"].team_id,
    }


@pytest.fixture
def get(client, world, auth):
    def get(name, path="", **params):
        return client.get(TEAMS + path, params=params, headers=auth(world.users[name]))

    return get


@pytest.mark.parametrize(
    ("name", "visible"),
    [
        ("manager", ["Billing", "Deliveries"]),
        ("administrator", ["Billing", "Deliveries"]),
        ("auditor", ["Billing", "Deliveries"]),
        ("agent_manager", ["Billing", "Deliveries"]),
        ("agent", ["Deliveries"]),  # also in Legacy, which is inactive
        ("teammate", ["Deliveries"]),
        ("teamless_agent", []),
        ("customer_a", None),
        ("unlinked_customer", None),
        ("roleless", None),
    ],
)
def test_who_sees_which_teams(teams, get, name, visible):
    response = get(name)
    if visible is None:
        assert outcome(response) == (403, "forbidden")
        for team_id in (*teams.values(), uuid4()):
            assert outcome(get(name, f"/{team_id}/agents")) == (403, "forbidden")
        return
    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": str(teams[team]), "name": team} for team in visible],
        "total": len(visible),
    }
    missing = get(name, f"/{uuid4()}/agents")
    assert outcome(missing) == (404, "team_not_found")
    for team, team_id in teams.items():
        agents = get(name, f"/{team_id}/agents")
        if team in visible:
            assert agents.status_code == 200
        else:  # hidden, inactive and missing teams look the same
            assert (agents.status_code, agents.content) == (404, missing.content)


def test_a_token_and_a_single_kind_of_role_are_needed(client, teams, make_user, auth):
    both = auth(make_user(RoleName.CUSTOMER, RoleName.MANAGER, email="both@example.com"))
    for path in (TEAMS, f"{TEAMS}/{teams['Deliveries']}/agents"):
        assert client.get(path).status_code == 401
        assert outcome(client.get(path, headers=both)) == (403, "role_conflict")


@pytest.fixture
def members(session, teams, make_user):
    """Members of Deliveries of every kind, besides `agent` and `teammate`."""
    kinds = {
        "Zoe Able": ((RoleName.SUPPORT_AGENT,), True),
        "Also Manager": ((RoleName.SUPPORT_AGENT, RoleName.MANAGER), True),
        "Inactive": ((RoleName.SUPPORT_AGENT,), False),
        "Not An Agent": ((RoleName.MANAGER,), True),
        "Also Customer": ((RoleName.SUPPORT_AGENT, RoleName.CUSTOMER), True),
        "Without Role": ((), True),
    }
    users = {}
    for n, (name, (roles, active)) in enumerate(kinds.items()):
        user = make_user(*roles, email=f"member{n}@example.com", is_active=active)
        user.full_name = name
        session.add(SupportTeamMember(team_id=teams["Deliveries"], user_id=user.id))
        users[name] = user
    session.commit()
    return users


def test_only_assignable_agents_are_listed(session, world, teams, get, members):
    team_id = teams["Deliveries"]
    response = get("manager", f"/{team_id}/agents")
    body = response.json()
    assert set(body) == {"items", "total"}
    assert all(set(item) == {"id", "full_name"} for item in body["items"])
    assert [item["full_name"] for item in body["items"]] == [
        "Also Manager",
        "Synthetic User",
        "Synthetic User",
        "Zoe Able",
    ]
    assert body["total"] == 4
    for private in ("@example.com", "argon2", "password", "email", "role", "is_active"):
        assert private not in response.text

    # Exactly those the assignment itself would accept.
    listed = {item["id"] for item in body["items"]}
    for user in (*members.values(), *world.users.values()):
        denial = case_policy.deny_eligibility(lock_eligibility(session, team_id, user.id))
        assert (str(user.id) in listed) is (denial is None), user.full_name


def test_a_team_without_assignable_agents_is_empty(get, teams):
    assert get("manager", f"/{teams['Billing']}/agents").json() == {"items": [], "total": 0}


def test_a_deactivated_team_disappears(session, get, teams):
    session.get_one(SupportTeam, teams["Deliveries"]).is_active = False
    session.commit()
    assert get("agent").json() == {"items": [], "total": 0}
    assert [team["name"] for team in get("manager").json()["items"]] == ["Billing"]
    for name in ("agent", "manager"):
        response = get(name, f"/{teams['Deliveries']}/agents")
        assert outcome(response) == (404, "team_not_found")


def test_pages(get, teams, members):
    for path in ("", f"/{teams['Deliveries']}/agents"):
        whole = get("manager", path).json()
        pages = [get("manager", path, limit=1, offset=n).json() for n in range(whole["total"] + 1)]
        assert [item for page in pages for item in page["items"]] == whole["items"]
        assert {page["total"] for page in pages} == {whole["total"]}
        for bad in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"offset": 10_001}):
            assert get("manager", path, **bad).status_code == 422
    assert get("manager", "/not-a-uuid/agents").status_code == 422


@pytest.mark.parametrize(
    ("name", "audited"),
    [("administrator", True), ("auditor", True), ("manager", False), ("agent", False)],
)
def test_administrator_and_auditor_reads_are_audited(session, world, get, teams, name, audited):
    def records():
        session.rollback()
        return session.scalars(select(AuditEvent).order_by(AuditEvent.occurred_at)).all()

    team_id, missing = teams["Deliveries"], uuid4()
    get(name, limit=1)
    assert len(records()) == audited
    get(name, f"/{team_id}/agents", limit=1)
    assert len(records()) == 2 * audited
    get(name, f"/{missing}/agents")
    assert len(records()) == 3 * audited
    if not audited:
        return
    first = get(name, f"/{team_id}/agents", limit=1).json()["items"][0]["id"]
    listed, viewed, not_found, _ = records()
    assert {record.actor_user_id for record in records()} == {world.users[name].id}
    assert (listed.action, listed.entity_id) == ("support_team.listed", None)
    assert listed.details == {"limit": 1, "offset": 0, "team_ids": [str(teams["Billing"])]}
    assert (viewed.action, viewed.entity_id) == ("support_team.agents_listed", team_id)
    assert viewed.details == {"found": True, "limit": 1, "offset": 0, "user_ids": [first]}
    assert (not_found.entity_id, not_found.details["found"]) == (missing, False)


@pytest.mark.parametrize("name", ["administrator", "auditor"])
def test_nothing_is_returned_when_the_audit_write_fails(client, session, world, auth, teams, name):
    headers = auth(world.users[name])
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    quiet = TestClient(client.app, raise_server_exceptions=False)
    for path in (TEAMS, f"{TEAMS}/{teams['Deliveries']}/agents"):
        response = quiet.get(path, headers=headers)
        assert (response.status_code, response.text) == (500, "Internal Server Error")


def test_openapi_documents_the_directory(client):
    assert documented_codes(client, "get", TEAMS) == {"403": {"forbidden", "role_conflict"}}
    assert documented_codes(client, "get", f"{TEAMS}/{{team_id}}/agents") == {
        "403": {"forbidden", "role_conflict"},
        "404": {"team_not_found"},
    }
    models = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(models["TeamResponse"]["properties"]) == {"id", "name"}
    assert set(models["AssignableAgentResponse"]["properties"]) == {"id", "full_name"}
