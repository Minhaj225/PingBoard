"""Integration tests for the monitor endpoints against a live Postgres database.

Outbound network is stubbed: the SSRF guard's DNS lookup and the real HTTP probe
are replaced so the suite does not depend on any external host being reachable.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User
from app.monitors import router as monitors_router
from app.monitors import service as monitors_service
from app.monitors.checker import CheckOutcome
from app.orgs.models import MemberRole, Membership

MONITOR_URL = "https://example.com/health"


@pytest.fixture(autouse=True)
def _no_outbound_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def allow_url(url: str) -> None:
        return None

    async def fake_run_check(monitor: Any, client: Any) -> CheckOutcome:
        return CheckOutcome(ok=True, status_code=200, latency_ms=12)

    monkeypatch.setattr(monitors_service, "validate_url", allow_url)
    monkeypatch.setattr(monitors_router, "run_check", fake_run_check)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _signup(client: AsyncClient, password: str = "TestPass123!") -> str:
    """Register a fresh user and return their access token."""
    email = f"test_{uuid.uuid4().hex[:8]}@example.com"
    register = await client.post(
        "/auth/register", json={"email": email, "password": password, "name": "Test"}
    )
    assert register.status_code == 201, register.text
    login = await client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    token: str = login.json()["access_token"]
    return token


async def _create_org(client: AsyncClient, token: str, name: str = "Test Org") -> str:
    """Create an organization owned by the caller and return its id."""
    org = await client.post("/orgs", json={"name": name}, headers=_auth(token))
    assert org.status_code == 201, org.text
    org_id: str = org.json()["id"]
    return org_id


async def _create_monitor(
    client: AsyncClient, token: str, org_id: str, **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "Test Monitor", "url": MONITOR_URL, "method": "GET"}
    body.update(overrides)
    resp = await client.post(
        "/monitors", json=body, headers=_auth(token), params={"org_id": org_id}
    )
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


class TestMonitorsCRUD:
    async def test_create_monitor_as_owner(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_id = await _create_org(client, token)

        data = await _create_monitor(
            client,
            token,
            org_id,
            name="Production API Health",
            interval_s=60,
            timeout_ms=5000,
            assertions={"status_code": 200},
        )

        assert data["name"] == "Production API Health"
        assert data["status"] == "unknown"
        assert data["is_active"] is True
        assert data["consecutive_failures"] == 0
        assert uuid.UUID(data["org_id"]) == uuid.UUID(org_id)

    async def test_list_monitors_scoped_to_org(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_a = await _create_org(client, token, "Org A")
        org_b = await _create_org(client, token, "Org B")
        await _create_monitor(client, token, org_a)

        list_a = await client.get("/monitors", headers=_auth(token), params={"org_id": org_a})
        list_b = await client.get("/monitors", headers=_auth(token), params={"org_id": org_b})

        assert list_a.status_code == 200
        assert len(list_a.json()) == 1
        assert list_b.status_code == 200
        assert list_b.json() == []

    async def test_get_monitor_by_id(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_id = await _create_org(client, token)
        monitor = await _create_monitor(client, token, org_id)

        resp = await client.get(f"/monitors/{monitor['id']}", headers=_auth(token))

        assert resp.status_code == 200
        assert resp.json()["id"] == monitor["id"]
        assert resp.json()["name"] == "Test Monitor"

    async def test_monitor_in_other_org_is_404(self, client: AsyncClient) -> None:
        owner = await _signup(client)
        org_id = await _create_org(client, owner, "Org 1")
        monitor = await _create_monitor(client, owner, org_id)

        outsider = await _signup(client)
        await _create_org(client, outsider, "Org 2")

        resp = await client.get(f"/monitors/{monitor['id']}", headers=_auth(outsider))
        assert resp.status_code == 404

        listing = await client.get("/monitors", headers=_auth(outsider), params={"org_id": org_id})
        assert listing.status_code == 404

    async def test_patch_monitor(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_id = await _create_org(client, token)
        monitor = await _create_monitor(client, token, org_id)

        resp = await client.patch(
            f"/monitors/{monitor['id']}", json={"name": "Updated Name"}, headers=_auth(token)
        )

        assert resp.status_code == 200
        assert resp.json()["name"] == "Updated Name"

    async def test_delete_monitor(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_id = await _create_org(client, token)
        monitor = await _create_monitor(client, token, org_id)

        delete = await client.delete(f"/monitors/{monitor['id']}", headers=_auth(token))
        assert delete.status_code == 204

        get = await client.get(f"/monitors/{monitor['id']}", headers=_auth(token))
        assert get.status_code == 404

    async def test_run_now_and_check_history(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_id = await _create_org(client, token)
        monitor = await _create_monitor(client, token, org_id)

        for _ in range(3):
            run = await client.post(f"/monitors/{monitor['id']}/run-now", headers=_auth(token))
            assert run.status_code == 200, run.text
            assert run.json()["ok"] is True

        page = await client.get(
            f"/monitors/{monitor['id']}/checks", headers=_auth(token), params={"limit": 2}
        )
        assert page.status_code == 200
        data = page.json()
        assert len(data["items"]) == 2
        assert data["next_cursor"] is not None

        rest = await client.get(
            f"/monitors/{monitor['id']}/checks",
            headers=_auth(token),
            params={"limit": 2, "cursor": data["next_cursor"]},
        )
        assert rest.status_code == 200
        assert len(rest.json()["items"]) == 1
        assert rest.json()["next_cursor"] is None

    async def test_viewer_can_list_but_not_create(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        owner = await _signup(client)
        org_id = await _create_org(client, owner)
        await _create_monitor(client, owner, org_id)

        viewer_email = f"viewer_{uuid.uuid4().hex[:8]}@example.com"
        reg = await client.post(
            "/auth/register",
            json={"email": viewer_email, "password": "TestPass123!", "name": "Viewer"},
        )
        assert reg.status_code == 201
        viewer_token = reg.json()["access_token"]

        viewer = (
            await db_session.execute(select(User).where(User.email == viewer_email))
        ).scalar_one()
        db_session.add(
            Membership(org_id=uuid.UUID(org_id), user_id=viewer.id, role=MemberRole.VIEWER)
        )
        await db_session.commit()

        listing = await client.get(
            "/monitors", headers=_auth(viewer_token), params={"org_id": org_id}
        )
        assert listing.status_code == 200
        assert len(listing.json()) == 1

        create = await client.post(
            "/monitors",
            json={"name": "Nope", "url": MONITOR_URL},
            headers=_auth(viewer_token),
            params={"org_id": org_id},
        )
        assert create.status_code == 403

    async def test_api_key_auth_on_monitors(self, client: AsyncClient) -> None:
        token = await _signup(client)
        org_id = await _create_org(client, token)

        key = await client.post(
            f"/orgs/{org_id}/api-keys", json={"name": "CI key"}, headers=_auth(token)
        )
        assert key.status_code == 201, key.text
        secret = key.json()["secret"]

        create = await client.post(
            "/monitors",
            json={"name": "From CI", "url": MONITOR_URL},
            headers={"X-API-Key": secret},
            params={"org_id": org_id},
        )
        assert create.status_code == 201, create.text
        assert create.json()["org_id"] == org_id

        other_org = await _create_org(client, token, "Other Org")
        wrong_org = await client.post(
            "/monitors",
            json={"name": "Wrong org", "url": MONITOR_URL},
            headers={"X-API-Key": secret},
            params={"org_id": other_org},
        )
        assert wrong_org.status_code == 403

        bad_key = await client.post(
            "/monitors",
            json={"name": "Bad key", "url": MONITOR_URL},
            headers={"X-API-Key": "pb_not_a_real_key"},
            params={"org_id": org_id},
        )
        assert bad_key.status_code == 401
