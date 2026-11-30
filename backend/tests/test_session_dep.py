import uuid

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.deps import get_session_id
from app.errors import register_error_handlers


@pytest.fixture
def client():
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/whoami")
    def whoami(sid: str = Depends(get_session_id)):
        return {"sid": sid}

    return TestClient(app)


def test_missing_header(client):
    r = client.get("/whoami")
    assert r.status_code == 400 and r.json()["error"]["code"] == "MISSING_SESSION_ID"


def test_path_traversal_rejected(client):
    r = client.get("/whoami", headers={"X-Session-ID": "../../etc"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_SESSION_ID"


def test_valid_uuid4_accepted(client):
    sid = str(uuid.uuid4())
    assert client.get("/whoami", headers={"X-Session-ID": sid}).json() == {"sid": sid}
