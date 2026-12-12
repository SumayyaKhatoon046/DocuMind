-- Batch 5 Group 3C: single-use MFA recovery codes.
-- Additive only. Only domain-separated HMAC-SHA256 hashes of codes are stored;
-- plaintext codes exist only in the one enrolment-confirmation response.
-- used_at is set atomically when a code is spent during recovery login.

CREATE TABLE IF NOT EXISTS mfa_recovery_codes (
    code_hash  TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    used_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS mfa_recovery_codes_user_idx ON mfa_recovery_codes(user_id);
