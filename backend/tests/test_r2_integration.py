"""REAL R2 integration test. Skipped unless R2 credentials and bucket are configured.

This test uploads, reads, and deletes a uniquely named object. It never logs secrets.
"""
import os
import uuid

import pytest

from app.config import Settings
from app.storage.keys import object_key
from app.storage.r2 import R2Client, ObjectNotFound

REQUIRED = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]
missing = [name for name in REQUIRED if not os.environ.get(name)]
pytestmark = pytest.mark.skipif(bool(missing), reason=f"Missing R2 credentials: {', '.join(missing)}")


def test_real_r2_put_get_delete_roundtrip():
    settings = Settings(
        storage_backend="r2",
        r2_account_id=os.environ["R2_ACCOUNT_ID"],
        r2_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        r2_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        r2_bucket=os.environ["R2_BUCKET"],
        r2_endpoint=os.environ.get("R2_ENDPOINT", ""),
    )
    client = R2Client(settings)
    key = object_key(str(uuid.uuid4()), str(uuid.uuid4()), "upload.pdf")
    payload = b"%PDF-1.4\n% integration-test\n"
    try:
        client.put(key, payload)
        assert client.get(key) == payload
    finally:
        client.delete(key)
    with pytest.raises(ObjectNotFound):
        client.get(key)
