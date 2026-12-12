-- Batch 1 Task 14: optional TOTP MFA enrolment.
-- Additive only. The secret is stored AES-256-GCM encrypted (see app/auth/totp.py);
-- the plaintext base32 secret exists only in the enrolment response and the user's
-- authenticator app. enabled_at IS NULL means enrolment started but never confirmed.
-- last_used_step makes each 30-second code single-use (replay protection).

CREATE TABLE IF NOT EXISTS user_mfa (
    user_id           TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    secret_encrypted  TEXT NOT NULL,
    enabled_at        TIMESTAMPTZ,
    last_used_step    BIGINT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
