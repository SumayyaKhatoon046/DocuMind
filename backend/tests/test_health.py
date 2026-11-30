def test_health_ok(make_client):
    r = make_client().get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["version"] == "1.0.0"
    assert body["index_integrity"] == "configured"


def test_health_never_leaks_key(make_client):
    r = make_client(key="s3cret-" + "x" * 40).get("/health")
    assert "s3cret" not in r.text


def test_health_reports_missing_key(make_client):
    r = make_client(key=None).get("/health")
    assert r.status_code == 200
    assert r.json()["index_integrity"] == "key_missing"


def test_unknown_route_uses_error_shape(make_client):
    r = make_client().get("/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NOT_FOUND"


def test_cors_allows_configured_origin_only(make_client):
    c = make_client(origins="http://localhost:5173")
    ok = c.get("/health", headers={"Origin": "http://localhost:5173"})
    bad = c.get("/health", headers={"Origin": "http://evil.example"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert "access-control-allow-origin" not in bad.headers
