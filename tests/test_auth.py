"""Authentication & authorization tests against the real FastAPI app.

These exercise the actual endpoints in backend/main.py with auth enforcement
ON. They start the app via TestClient, which runs the startup lifecycle and
therefore needs a reachable PostgreSQL (provided by docker-compose locally or a
Postgres service in CI) — hence the `database` marker.
"""
import importlib
import os

import pytest

ADMIN_USER = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "admin_password")

pytestmark = pytest.mark.database


@pytest.fixture(scope="module")
def client():
    """A TestClient for the app with authentication enforced."""
    os.environ["REQUIRE_AUTH"] = "true"
    from fastapi.testclient import TestClient
    import main as main_module
    main_module = importlib.reload(main_module)
    with TestClient(main_module.app) as c:
        yield c


def _login(client, username=ADMIN_USER, password=ADMIN_PASS):
    r = client.post("/auth/login", params={"username": username, "password": password})
    return r


def _auth_header(client):
    r = _login(client)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# --- Public endpoints -------------------------------------------------------

def test_health_is_public(client):
    assert client.get("/health").status_code == 200


# --- Unauthenticated access is rejected ------------------------------------

@pytest.mark.parametrize("method,path", [
    ("get", "/agents"),
    ("get", "/memory/search"),
    ("post", "/memory"),
    ("delete", "/memory/abc"),
    ("patch", "/agents/abc"),
    ("delete", "/agents/abc"),
    ("post", "/llm/optimize"),
])
def test_protected_requires_token(client, method, path):
    resp = client.request(method, path)
    assert resp.status_code == 401, f"{method} {path} -> {resp.status_code}"


def test_malformed_and_bad_tokens_rejected(client):
    assert client.get("/agents", headers={"Authorization": "nonsense"}).status_code == 401
    assert client.get("/agents", headers={"Authorization": "Bearer not-a-real-token"}).status_code == 401


# --- Login ------------------------------------------------------------------

def test_login_success(client):
    r = _login(client)
    assert r.status_code == 200
    assert r.json().get("token")


def test_login_wrong_password(client):
    assert _login(client, password="wrong").status_code == 401


def test_auth_token_endpoint(client):
    r = client.post("/auth/token", params={"username": ADMIN_USER, "password": ADMIN_PASS})
    assert r.status_code == 200
    assert r.json()["access_token"]
    assert client.post("/auth/token", params={"username": ADMIN_USER, "password": "nope"}).status_code == 401


# --- Authorized access ------------------------------------------------------

def test_authorized_read(client):
    assert client.get("/agents", headers=_auth_header(client)).status_code == 200


def test_authorized_mutation_passes_authz(client):
    # Admin has DELETE; the endpoint must not reject on auth grounds (401/403).
    resp = client.delete("/memory/does-not-exist", headers=_auth_header(client))
    assert resp.status_code not in (401, 403)


# --- Token lifecycle --------------------------------------------------------

def test_refresh_and_revoke(client):
    headers = _auth_header(client)
    refreshed = client.post("/auth/refresh", headers=headers)
    assert refreshed.status_code == 200
    new_token = refreshed.json()["access_token"]
    new_headers = {"Authorization": f"Bearer {new_token}"}

    assert client.get("/agents", headers=new_headers).status_code == 200
    assert client.request("DELETE", "/auth/revoke", headers=new_headers).status_code == 200
    # After revocation the token must no longer be accepted.
    assert client.get("/agents", headers=new_headers).status_code == 401
