"""Argon2id password hashing and a small, explicit password policy.

Argon2id is the current default recommendation for password storage. Hashes include their
own salt and parameters, so changing the parameters later does not invalidate old hashes;
`needs_rehash()` lets a successful login upgrade them quietly.
"""
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128

_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=32768,  # 32 MiB: comfortably above the OWASP minimum, still fast enough for signup
    parallelism=2,
    hash_len=32,
    salt_len=16,
)

# Verifying against a real hash when an email does not exist keeps "unknown email" and
# "wrong password" requests taking a similar amount of time. The value is not a credential.
_DUMMY_HASH = _hasher.hash("this-is-not-a-real-password-7f3a9c2e")


class PasswordPolicyError(ValueError):
    """Raised when a chosen password breaks the published policy."""


def validate_password(password: object) -> str:
    if not isinstance(password, str):
        raise PasswordPolicyError("Password must be text.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters long.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters long.")
    if not password.strip():
        raise PasswordPolicyError("Password cannot be blank.")
    if "\x00" in password:
        raise PasswordPolicyError("Password contains an unsupported character.")
    return password


def hash_password(password: str) -> str:
    return _hasher.hash(validate_password(password))


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_dummy_password(password: str) -> None:
    """Spend the same argon2 work as a real check when no account was found."""
    try:
        _hasher.verify(_DUMMY_HASH, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        pass


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return False
