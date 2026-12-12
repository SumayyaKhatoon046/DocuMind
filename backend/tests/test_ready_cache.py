"""M-04: /ready is public, so its database checks are cached and single-flighted.

All database access is faked. No PostgreSQL connection is opened.
"""
import pytest
from pydantic import ValidationError

from app.config import Settings


class CountingRepository:
    def __init__(self, *, schema_ok=True):
        self.schema_ok = schema_ok
        self.calls: list[str] = []

    async def ping(self):
        self.calls.append("ping")

    async def check_schema(self):
        self.calls.append("schema")
        return self.schema_ok


def _with_repositories(client, auth, documents):
    client.app.state.auth_repository = auth
    client.app.state.document_repository = documents
    return client


def test_ready_success_is_cached_for_the_ttl(make_api):
    auth = CountingRepository()
    documents = CountingRepository()
    client = _with_repositories(make_api(READY_CACHE_SECONDS="60"), auth, documents)

    assert client.get("/ready").status_code == 200
    assert client.get("/ready").status_code == 200
    assert client.get("/ready").json() == {"status": "ready"}

    # One real check, not one per probe.
    assert auth.calls == ["ping", "schema"]
    assert documents.calls == ["ping", "schema"]


def test_ready_failure_is_cached_and_stays_generic(make_api):
    auth = CountingRepository(schema_ok=False)
    documents = CountingRepository()
    client = _with_repositories(make_api(READY_CACHE_SECONDS="60"), auth, documents)

    for _ in range(3):
        response = client.get("/ready")
        assert response.status_code == 503
        body = response.json()
        assert body["error"]["code"] == "NOT_READY"
        assert "auth schema" not in response.text

    assert auth.calls == ["ping", "schema"]


def test_zero_ttl_disables_the_cache(make_api):
    auth = CountingRepository()
    documents = CountingRepository()
    client = _with_repositories(make_api(READY_CACHE_SECONDS="0"), auth, documents)

    assert client.get("/ready").status_code == 200
    assert client.get("/ready").status_code == 200

    assert auth.calls == ["ping", "schema", "ping", "schema"]
    assert documents.calls == ["ping", "schema", "ping", "schema"]


def test_health_is_liveness_only_and_does_not_touch_the_database(make_api):
    class ExplodingRepository:
        async def ping(self):
            raise AssertionError("/health must not query the database")

        async def check_schema(self):
            raise AssertionError("/health must not query the database")

    client = _with_repositories(make_api(), ExplodingRepository(), ExplodingRepository())
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_negative_ready_cache_seconds_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ready_cache_seconds=-1)
