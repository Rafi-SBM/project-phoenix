"""API flow tests: agents, memory, messaging, corrections.

Regression cover for endpoints that used to 500 on missing wiring. Runs the
real app via TestClient with auth on, so it needs a Postgres (marked database).
"""
import importlib
import os

import pytest

pytestmark = pytest.mark.database

ADMIN_USER = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "admin_password")


@pytest.fixture(scope="module")
def client():
    os.environ["REQUIRE_AUTH"] = "true"
    os.environ["RATE_LIMIT_PER_MINUTE"] = "0"
    os.environ["HEALING_ENABLED"] = "false"
    from fastapi.testclient import TestClient
    import main as main_module
    main_module = importlib.reload(main_module)
    with TestClient(main_module.app) as c:
        yield c


@pytest.fixture(scope="module")
def auth(client):
    r = client.post("/auth/login", params={"username": ADMIN_USER, "password": ADMIN_PASS})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# --- Read endpoints all return 200 (previously several 500'd) --------------

@pytest.mark.parametrize("path", [
    "/status", "/agents", "/metrics", "/alerts", "/logs", "/events",
    "/corrections", "/memory/search?query=x", "/llm/health",
])
def test_read_endpoints_ok(client, auth, path):
    assert client.get(path, headers=auth).status_code == 200


# --- Agent lifecycle --------------------------------------------------------

def test_agent_lifecycle(client, auth):
    created = client.post("/agents", params={"agent_type": "monitor", "name": "m1"}, headers=auth)
    assert created.status_code == 200, created.text
    agent_id = created.json()["agent_id"]

    assert client.get(f"/agents/{agent_id}", headers=auth).status_code == 200
    assert client.post(f"/agents/{agent_id}/start", headers=auth).status_code == 200
    assert client.post(f"/agents/{agent_id}/stop", headers=auth).status_code == 200
    assert client.patch(f"/agents/{agent_id}", json={"name": "m2"}, headers=auth).status_code == 200
    assert client.delete(f"/agents/{agent_id}", headers=auth).status_code == 200
    # Gone now.
    assert client.get(f"/agents/{agent_id}", headers=auth).status_code == 404


# --- Memory CRUD ------------------------------------------------------------

def test_memory_crud(client, auth):
    stored = client.post(
        "/memory",
        headers=auth,
        json={"content": {"note": "hello"}, "memory_type": "SHORT_TERM",
              "agent_id": "a1", "tags": ["t"]},
    )
    assert stored.status_code == 200, stored.text
    memory_id = stored.json()["memory_id"]

    assert client.get(f"/memory/{memory_id}", headers=auth).status_code == 200
    assert client.get("/memory/search", params={"query": "hello"}, headers=auth).status_code == 200
    assert client.delete(f"/memory/{memory_id}", headers=auth).status_code == 200
    # Deleting a missing memory is a clean 404, not a 500.
    assert client.delete(f"/memory/{memory_id}", headers=auth).status_code == 404


def test_store_invalid_memory_type(client, auth):
    r = client.post("/memory", headers=auth,
                    json={"content": {"x": 1}, "memory_type": "NOT_A_TYPE"})
    assert r.status_code == 400


# --- Messaging & task execution --------------------------------------------

def test_messaging_and_tasks(client, auth):
    agent_id = client.post(
        "/agents", params={"agent_type": "worker", "name": "w1"}, headers=auth
    ).json()["agent_id"]

    # Execute a task against the agent.
    assert client.post(f"/agents/{agent_id}/tasks", json={"task": "noop"},
                       headers=auth).status_code == 200

    # Send a message with a valid type, then read the agent's inbox.
    sent = client.post("/messages", headers=auth, json={
        "sender_id": "api", "receiver_id": agent_id,
        "message_type": "COORDINATION", "content": {"m": 1},
    })
    assert sent.status_code == 200, sent.text
    assert client.get(f"/messages/{agent_id}", headers=auth).status_code == 200

    # An unknown message type is a clean 400, not a 500/422.
    bad = client.post("/messages", headers=auth, json={
        "sender_id": "api", "receiver_id": agent_id,
        "message_type": "NOPE", "content": {},
    })
    assert bad.status_code == 400


# --- User management (admin only) ------------------------------------------

def test_user_management(client, auth):
    # list includes the bootstrap admin
    listed = client.get("/auth/users", headers=auth)
    assert listed.status_code == 200
    assert listed.json()["count"] >= 1

    # create a viewer, then log in as them
    import uuid
    uname = f"viewer_{uuid.uuid4().hex[:8]}"
    created = client.post("/auth/users", headers=auth, json={
        "username": uname, "email": f"{uname}@x.com", "password": "pw", "role": "viewer",
    })
    assert created.status_code == 200, created.text

    login = client.post("/auth/login", params={"username": uname, "password": "pw"})
    assert login.status_code == 200
    viewer = {"Authorization": f"Bearer {login.json()['token']}"}

    # a viewer can read but can't reach admin-only user management
    assert client.get("/agents", headers=viewer).status_code == 200
    assert client.get("/auth/users", headers=viewer).status_code == 403
    # ...and can't create agents (no CREATE permission)
    assert client.post("/agents", params={"agent_type": "monitor", "name": "x"},
                       headers=viewer).status_code == 403


def test_create_user_bad_role(client, auth):
    r = client.post("/auth/users", headers=auth,
                    json={"username": "x", "email": "x@x.com", "password": "p", "role": "wizard"})
    assert r.status_code == 400


# --- Corrections ------------------------------------------------------------

def test_corrections_list_and_missing(client, auth):
    assert client.get("/corrections", headers=auth).status_code == 200
    assert client.get("/corrections/does-not-exist", headers=auth).status_code == 404


def test_correction_record_and_fetch(client, auth):
    from autonomous_system.core.orchestrator import get_orchestrator
    cid = get_orchestrator().record_correction(
        {"agent_id": "a1", "strategy": "restart", "outcome": "ok"}
    )
    listing = client.get("/corrections", headers=auth)
    assert listing.status_code == 200 and listing.json()["count"] >= 1

    one = client.get(f"/corrections/{cid}", headers=auth)
    assert one.status_code == 200
    assert one.json()["strategy"] == "restart"
