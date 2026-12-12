"""Batch 5 Group 3D: opt-in storage availability probe.

Fake transports only: no Filebase/R2 request is ever made. The probe must be
GET-only, single-attempt, timeout-bounded, and must never surface endpoint,
bucket, key, or credential details.
"""
import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from app.api import health as health_module
from app.config import Settings
from app.storage.r2 import R2Client

ENDPOINT = "https://storage.example.invalid"
BUCKET = "bkt-sentinel-bucket"


class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code
        self.content = b"SENTINEL-BODY"


class _FakeHTTP:
    def __init__(self, script):
        self.script = script  # status int, or exception instance to raise
        self.calls = []

    def request(self, method, url, headers=None, content=None, timeout=None):
        self.calls.append({"method": method, "url": url, "timeout": timeout})
        if isinstance(self.script, Exception):
            raise self.script
        return _FakeResponse(self.script)


def _settings(**overrides):
    values = {
        "_env_file": None,
        "app_env": "development",
        "storage_backend": "r2",
        "r2_access_key_id": "ak-test-only",
        "r2_secret_access_key": "sk-test-only-secret",
        "r2_bucket": BUCKET,
        "r2_endpoint": ENDPOINT,
    }
    values.update(overrides)
    return Settings(**values)


def _client(script, **overrides):
    http = _FakeHTTP(script)
    client = R2Client(_settings(**overrides), client=http)
    return client, http


# --------------------------------------------------------------------- unit mapping
@pytest.mark.parametrize(
    "status,expected",
    [(404, "ok"), (401, "auth_failed"), (403, "auth_failed"),
     (429, "unavailable"), (500, "unavailable"), (503, "unavailable"), (400, "unavailable"),
     (200, "unavailable")],
)
def test_probe_status_mapping_single_get(status, expected):
    client, http = _client(status)
    assert client.probe(2.5) == expected
    assert [c["method"] for c in http.calls] == ["GET"]  # exactly one GET, never retried
    assert http.calls[0]["timeout"] == 2.5


def test_probe_timeout_maps_to_unavailable():
    request = httpx.Request("GET", ENDPOINT)
    client, http = _client(httpx.ConnectTimeout("t", request=request))
    assert client.probe(1.0) == "unavailable"
    assert [c["method"] for c in http.calls] == ["GET"]


def test_probe_misconfigured_when_credentials_missing():
    client, http = _client(404, r2_access_key_id="", r2_secret_access_key="")
    assert client.probe(1.0) == "misconfigured"
    assert http.calls == []


def test_probe_never_writes_or_lists():
    client, http = _client(404)
    client.probe(1.0)
    methods = {c["method"] for c in http.calls}
    assert methods == {"GET"}
    assert not ({"PUT", "DELETE", "HEAD"} & methods)


# --------------------------------------------------------------------- settings guards
def test_probe_settings_validation():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, storage_healthcheck_enabled=True, storage_probe_cache_seconds=5)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, storage_probe_timeout_seconds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, storage_probe_timeout_seconds=16)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, storage_probe_cache_seconds=-1)
    # Defaults: disabled.
    assert _settings().storage_healthcheck_enabled is False


# --------------------------------------------------------------------- endpoint
class _FakeProbeClient:
    """Stand-in for R2Client in endpoint tests; records construction + probes."""

    def __init__(self, settings, result="ok"):
        type(self).instances.append(self)
        self.result = result
        self.probe_calls = []

    def probe(self, timeout_seconds):
        self.probe_calls.append(timeout_seconds)
        return self.result

    @classmethod
    def total_calls(cls):
        return sum(len(i.probe_calls) for i in cls.instances)


def _probe_api(make_api, monkeypatch, result="ok", **env):
    _FakeProbeClient.instances = []
    defaults = {
        "STORAGE_BACKEND": "r2",
        "STORAGE_HEALTHCHECK_ENABLED": "true",
        "R2_ACCESS_KEY_ID": "ak-test-only",
        "R2_SECRET_ACCESS_KEY": "sk-test-only-secret",
        "R2_BUCKET": BUCKET,
        "R2_ENDPOINT": ENDPOINT,
    }
    defaults.update({k.upper(): str(v) for k, v in env.items()})
    client = make_api(**defaults)

    def factory(settings):
        return _FakeProbeClient(settings, result=result)

    monkeypatch.setattr(health_module, "R2Client", factory)
    return client


def test_storage_probe_disabled_by_default_never_constructs_client(make_api):
    client = make_api(
        STORAGE_BACKEND="r2",
        R2_ACCESS_KEY_ID="ak-test-only",
        R2_SECRET_ACCESS_KEY="sk-test-only-secret",
        R2_BUCKET=BUCKET,
        R2_ENDPOINT=ENDPOINT,
    )

    def exploding(settings):  # pragma: no cover - must never run
        raise AssertionError("R2Client constructed while probe disabled")

    import app.api.health as hm

    original = hm.R2Client
    hm.R2Client = exploding
    try:
        r = client.get("/ready/storage")
    finally:
        hm.R2Client = original
    assert r.status_code == 200 and r.json() == {"status": "disabled"}
    # Database readiness semantics are untouched by the storage probe.
    assert client.get("/ready").status_code == 200


def test_storage_probe_ok_cached_and_single_flight(make_api, monkeypatch):
    client = _probe_api(make_api, monkeypatch, result="ok")
    first = client.get("/ready/storage")
    second = client.get("/ready/storage")
    assert first.status_code == 200 and first.json() == {"status": "ok"}
    assert second.status_code == 200
    assert _FakeProbeClient.total_calls() == 1  # second response served from cache
    timeouts = [t for i in _FakeProbeClient.instances for t in i.probe_calls]
    assert timeouts == [3.0]  # default bounded probe timeout

    # Expire the cache entry: the next probe re-checks exactly once more.
    client.app.state.storage_probe_cache["checked_at"] = 0.0
    assert client.get("/ready/storage").status_code == 200
    assert _FakeProbeClient.total_calls() == 2


def test_storage_probe_degraded_hides_provider_details(make_api, monkeypatch):
    client = _probe_api(make_api, monkeypatch, result="auth_failed")
    r = client.get("/ready/storage")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "STORAGE_NOT_READY"
    body = r.text
    assert BUCKET not in body and ENDPOINT not in body
    assert "probe/healthcheck-missing" not in body
    assert "sk-test-only-secret" not in body


def test_storage_probe_client_construction_failure_is_generic_503(make_api, monkeypatch):
    client = _probe_api(make_api, monkeypatch, result="ok")

    def exploding_factory(settings):
        raise RuntimeError(f"SENTINEL construction failure for {BUCKET} at {ENDPOINT}")

    monkeypatch.setattr(health_module, "R2Client", exploding_factory)
    r = client.get("/ready/storage")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "STORAGE_NOT_READY"
    assert BUCKET not in r.text and ENDPOINT not in r.text and "SENTINEL" not in r.text


def test_storage_probe_single_flight_under_concurrency(make_api, monkeypatch):
    client = _probe_api(make_api, monkeypatch, result="ok")
    calls = []

    class _SlowClient:
        def __init__(self, settings):
            pass

        def probe(self, timeout_seconds):
            calls.append(timeout_seconds)
            time.sleep(0.3)
            return "ok"

    monkeypatch.setattr(health_module, "R2Client", _SlowClient)
    request = SimpleNamespace(app=client.app)

    async def go():
        return await asyncio.gather(
            *[health_module.ready_storage(request) for _ in range(6)]
        )

    results = asyncio.run(go())
    assert results == [{"status": "ok"}] * 6
    assert len(calls) == 1  # one actual probe for six concurrent callers


def test_storage_probe_local_backend_stays_disabled(make_api, monkeypatch):
    client = _probe_api(make_api, monkeypatch, result="ok", STORAGE_BACKEND="local")
    r = client.get("/ready/storage")
    assert r.status_code == 200 and r.json() == {"status": "disabled"}
    assert _FakeProbeClient.total_calls() == 0
