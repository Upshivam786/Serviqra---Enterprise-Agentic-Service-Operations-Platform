"""The offset limit shared by every list route."""

import pytest

from app.api.v1.pagination import MAX_OFFSET

LISTS = ["/api/v1/orders", "/api/v1/cases"]


def test_the_maximum_is_the_agreed_one():
    assert MAX_OFFSET == 10_000


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize(("offset", "status"), [(10_000, 200), (10_001, 422), (10**20, 422)])
def test_offset_limit(client, shop, auth, path, offset, status):
    response = client.get(path, params={"offset": offset}, headers=auth(shop.a.user))
    assert response.status_code == status
    if status == 422:
        (error,) = response.json()["detail"]
        assert (error["type"], error["loc"]) == ("less_than_equal", ["query", "offset"])


def test_every_list_route_has_the_limit(client):
    paths = client.get("/openapi.json").json()["paths"]
    limits = {
        path: parameter["schema"].get("maximum")
        for path, operations in paths.items()
        for parameter in operations.get("get", {}).get("parameters", [])
        if parameter["name"] == "offset"
    }
    others = [
        "/api/v1/approvals",
        "/api/v1/cases/{case_id}/drafts",
        "/api/v1/cases/{case_id}/notes",
        "/api/v1/documents",
        "/api/v1/support-teams",
        "/api/v1/support-teams/{team_id}/agents",
    ]
    assert limits == dict.fromkeys(LISTS + others, MAX_OFFSET)
