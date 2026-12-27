"""Rate-limit middleware test. App startup needs a Postgres, so marked database."""
import importlib
import os

import pytest

pytestmark = pytest.mark.database


def test_rate_limit_kicks_in():
    os.environ["REQUIRE_AUTH"] = "true"
    os.environ["RATE_LIMIT_PER_MINUTE"] = "3"
    os.environ["HEALING_ENABLED"] = "false"
    from fastapi.testclient import TestClient
    import main as m
    m = importlib.reload(m)
    try:
        with TestClient(m.app) as c:
            # /auth/login needs no token and isn't exempt, so it's a clean probe
            codes = [
                c.post("/auth/login",
                       params={"username": "admin", "password": "admin_password"}).status_code
                for _ in range(5)
            ]
            # /health is exempt, so it's never throttled
            assert c.get("/health").status_code == 200
        assert codes[:3] == [200, 200, 200]
        assert codes[-1] == 429
    finally:
        os.environ["RATE_LIMIT_PER_MINUTE"] = "0"
