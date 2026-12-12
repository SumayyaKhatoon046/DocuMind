"""Finding 4: PostgreSQL URL SSL parameters are parsed, not substring-matched.

Every test is offline: only string parsing and validation run, and no connection
is opened. Error messages must never echo the DSN or its credentials.
"""
import pytest

from app.migrations import (
    MigrationError,
    validate_database_url,
    validate_migration_database_url,
    validate_runtime_database_url,
)

REMOTE = "postgresql://user:pass@db.example.com:5432/documind"
SECRET_MARKERS = ("user:pass", "pass@", "documind")


def _assert_safe(excinfo: pytest.ExceptionInfo[MigrationError]) -> None:
    message = str(excinfo.value)
    assert "sslmode" in message.lower() or "query string" in message.lower()
    for marker in SECRET_MARKERS:
        assert marker not in message
    assert "postgresql://" not in message


# --------------------------------------------------------------------------- valid
@pytest.mark.parametrize(
    "dsn",
    [
        f"{REMOTE}?sslmode=require",
        f"{REMOTE}?sslmode=verify-full",
        f"{REMOTE}?sslmode=VERIFY-FULL",
        f"{REMOTE}?sslmode=require&application_name=documind&connect_timeout=10",
        f"{REMOTE}?application_name=documind&sslmode=require",
        # URL-encoded value and name both decode to sslmode=require.
        f"{REMOTE}?sslmode=requ%69re",
        f"{REMOTE}?ssl%6Dode=require",
        # PostgreSQL/libpq accepts the value case-insensitively.
        f"{REMOTE}?sslmode=REQUIRE",
    ],
)
def test_valid_ssl_parameters_are_accepted(dsn):
    validate_database_url(dsn, allow_local=False)
    validate_migration_database_url(dsn, allow_local=False)


# --------------------------------------------------------------------------- missing
@pytest.mark.parametrize(
    "dsn",
    [
        REMOTE,
        f"{REMOTE}?application_name=documind",
        f"{REMOTE}?sslmode=",
        f"{REMOTE}?sslmode=%20",
        # A similarly named parameter is not sslmode.
        f"{REMOTE}?ssl=true",
    ],
)
def test_missing_sslmode_is_rejected(dsn):
    with pytest.raises(MigrationError) as excinfo:
        validate_database_url(dsn, allow_local=False)
    assert "sslmode=require" in str(excinfo.value)
    _assert_safe(excinfo)


# --------------------------------------------------------------------------- duplicate
@pytest.mark.parametrize(
    "dsn",
    [
        f"{REMOTE}?sslmode=require&sslmode=require",
        f"{REMOTE}?sslmode=require&sslmode=REQUIRE",
        f"{REMOTE}?sslmode=require&application_name=x&sslmode=require",
    ],
)
def test_duplicate_sslmode_is_rejected(dsn):
    with pytest.raises(MigrationError, match="duplicate") as excinfo:
        validate_database_url(dsn, allow_local=False)
    _assert_safe(excinfo)


# --------------------------------------------------------------------------- conflicting
@pytest.mark.parametrize(
    "dsn",
    [
        f"{REMOTE}?sslmode=require&sslmode=disable",
        f"{REMOTE}?sslmode=disable&sslmode=require",
        f"{REMOTE}?sslmode=require&sslmode=verify-full",
    ],
)
def test_conflicting_sslmode_values_are_rejected(dsn):
    with pytest.raises(MigrationError, match="conflicting") as excinfo:
        validate_database_url(dsn, allow_local=False)
    _assert_safe(excinfo)


# --------------------------------------------------------------------------- unsupported
@pytest.mark.parametrize(
    "value",
    ["disable", "allow", "prefer", "verify-ca", "bogus"],
)
def test_unsupported_sslmode_values_are_rejected(value):
    with pytest.raises(MigrationError) as excinfo:
        validate_database_url(f"{REMOTE}?sslmode={value}", allow_local=False)
    assert "sslmode=require" in str(excinfo.value)
    _assert_safe(excinfo)


# --------------------------------------------------------------------------- malformed
@pytest.mark.parametrize(
    "query",
    [
        "?sslmode",  # field without '='
        "?sslmode=require&bad",  # one malformed field invalidates the query
        "?sslmode=%FF",  # invalid percent-encoded bytes
        "?sslmode=require&%FF=1",
    ],
)
def test_malformed_query_strings_are_rejected(query):
    with pytest.raises(MigrationError) as excinfo:
        validate_database_url(f"{REMOTE}{query}", allow_local=False)
    assert "malformed" in str(excinfo.value).lower()
    _assert_safe(excinfo)


# --------------------------------------------------------------------------- policies
def test_local_development_keeps_the_existing_no_tls_allowance():
    validate_database_url(
        "postgresql://user:pass@localhost:5432/documind", allow_local=True
    )
    validate_runtime_database_url(
        "postgresql://user:pass@127.0.0.1:5432/documind", is_production=False
    )


def test_runtime_production_still_requires_tls_for_the_pooled_endpoint():
    dsn = "postgresql://user:pass@ep-example-pooler.us-east-2.aws.neon.tech/documind"
    with pytest.raises(MigrationError, match="sslmode=require") as excinfo:
        validate_runtime_database_url(dsn, is_production=True)
    _assert_safe(excinfo)


@pytest.mark.parametrize(
    "query, expected",
    [
        ("?sslmode=requ%69re", None),
        ("?sslmode=require&sslmode=require", "duplicate"),
        ("?sslmode=require&sslmode=disable", "conflicting"),
        ("?sslmode", "malformed"),
        ("", "sslmode=require"),
    ],
)
def test_runtime_validation_uses_the_same_parser(query, expected):
    dsn = (
        "postgresql://user:pass@ep-example-pooler.us-east-2.aws.neon.tech/documind"
        + query
    )
    if expected is None:
        validate_runtime_database_url(dsn, is_production=True)
        return
    with pytest.raises(MigrationError, match=expected) as excinfo:
        validate_runtime_database_url(dsn, is_production=True)
    _assert_safe(excinfo)


def test_encoded_credentials_are_never_echoed_on_failure():
    dsn = "postgresql://user:pa%73s@db.example.com:5432/documind?sslmode=disable"
    with pytest.raises(MigrationError) as excinfo:
        validate_database_url(dsn, allow_local=False)
    message = str(excinfo.value)
    assert "pa%73s" not in message and "pass" not in message
    assert "db.example.com" not in message
