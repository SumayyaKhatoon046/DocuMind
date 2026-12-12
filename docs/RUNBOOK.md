# DocuMind runbook — backup/restore and incident response (Batch 1 Task 20)

Operator document. Nothing here authorizes a live action by itself: every destructive or
credential step needs explicit approval from the project owner and, where stated, a
second person. Record what you did, when, and the outcome in the incident log.

What is stateful, in order of importance:

1. **PostgreSQL (Neon)** — users, Argon2 password hashes, sessions, refresh/email token
   hashes, document ownership rows, (migration `003_mfa.sql`) AES-GCM-encrypted TOTP
   secrets, and (migration `004_mfa_recovery_codes.sql`) HMAC hashes of single-use MFA
   recovery codes. Uses `DATABASE_URL` (pooled, runtime) and `DATABASE_URL_DIRECT` (migrations).
2. **Object storage (Filebase/R2, `STORAGE_BACKEND=r2`)** — uploads, signed registries,
   chunks and FAISS indexes per user/session. With `STORAGE_BACKEND=local` the Render
   disk is a disposable cache and documents are simply lost on restart (by design).
3. **Secrets** — `JWT_SECRET` (access tokens, MFA challenge tokens, and the MFA secret
   encryption key derived from it), `INDEX_SIGNING_KEY` (artifact signatures),
   `GOOGLE_API_KEY`, `RESEND_API_KEY`/SMTP credentials, object-store keys, database URLs.

## 1. Backup

- **Database:** rely on Neon point-in-time recovery, and additionally export a logical
  backup (`pg_dump` against the direct URL, from an approved shell) before every
  migration and store it encrypted, off-platform. Verify the backup is readable
  (list its TOC) — an unverified backup is a hope, not a backup. Keep at least the last
  pre-migration backup plus one weekly backup per the owner's retention decision.
- **Objects:** enable bucket versioning or lifecycle retention on the Filebase/R2 bucket
  so a bad delete/purge is recoverable; periodically list object counts per user prefix
  and compare with `documents` rows (orphans are expected to be rare and investigated,
  not silently deleted). Actual Filebase plan support for bucket versioning/lifecycle
  retention and its configuration have not been verified in this repository; confirm
  them in the live console under owner approval before relying on either.
- **Secrets:** store copies in the team's password manager/secret store, never in git,
  tickets or chat. Losing `INDEX_SIGNING_KEY` makes existing signed artifacts unloadable;
  losing `JWT_SECRET` forces re-login for everyone **and** MFA re-enrolment (secrets
  become undecryptable — see §4).
- **Config:** keep `render.yaml`, `frontend/vercel.ts` and this repo as the config
  source of truth; export the dashboard env var *names* (not values) after any change so
  drift is visible.

## 2. Restore

Prerequisites: approval, a maintenance window, and the exact backup/restore point
identified. Never restore over production without a fresh backup of the current state first.

1. Stop writes: pause/scale the Render service (or accept downtime) so no upload/chat
   races the restore. The app is single-worker by design; do not "speed up" a restore by
   adding workers — process-local locks, gates and limiters would disagree.
2. Database: restore the chosen Neon restore point (or `pg_restore` the logical backup
   into a *new* database), run the migration plan review (`scripts/migrate.py` validates
   the whole add-only plan before connecting), then point `DATABASE_URL` at it.
3. Objects: restore the bucket snapshot/version set closest to the database restore
   point. Database rows whose artifacts are missing fail closed (`503
   SEARCH_UNAVAILABLE` for chat) — owners can recover individual documents with
   `DELETE /documents/{id}/purge`; expect re-uploads where objects are truly gone.
4. Signatures: if `INDEX_SIGNING_KEY` changed, existing artifacts will not verify. The
   supported fix is the approved resign procedure (`backend/scripts/resign_index_artifacts.py`);
   do not hand-edit signature files, and do not disable verification to "make it load".
5. Restart the single worker, confirm `/health` and `/ready` (ready verifies the real
   schema), then smoke-test with a dedicated test account: signup + verify, login,
   upload a small PDF, wait for `ready`, ask a question with a citation, delete the
   document. Check `SECURITY_AUDIT` lines appear for these events.
6. Announce completion and keep the pre-restore backup until the owner confirms.

Local-disk mode (`STORAGE_BACKEND=local`) has no object restore: accounts/sessions come
back from PostgreSQL, documents do not. Tell users to re-upload; do not promise otherwise.

## 3. Incident response — first hour

1. **Preserve evidence.** Export the application logs (production JSON lines include
   `security_event`/`audit_outcome` for `SECURITY_AUDIT` events) and note timestamps in
   UTC. Logs never contain passwords, tokens, emails in audit lines, questions or
   document text — if you think they do, that is itself an incident (log-scrubbing failure).
2. **Classify.** Account takeover, credential stuffing, token/session abuse, data
   deletion, index/object tampering, key exposure, or external-service outage (Gemini,
   HIBP, email, Neon, object store) — the mitigations differ; do not rotate secrets on
   autopilot (see §4 for consequences).
3. **Contain** with the narrowest lever (§4), then **communicate** to affected users what
   happened and what they must do (e.g. reset password, re-enrol MFA), and log decisions.

Useful signals in logs: repeated `event=login outcome=failure`, `password_breach_check
outcome=breached|unavailable`, refresh-reuse warnings, `event=mfa_login outcome=failure`,
`event=document_purge`, worker-drain timeouts, and `503`s from startup checks.

## 4. Playbooks

- **Suspected account takeover.** Force a password reset for the account (the reset flow
  revokes every session atomically), or revoke all of the user's sessions via the normal
  account flows. Tell the user to sign out other devices and check the session list.
  Preserve the audit trail before revoking — revocation is not evidence destruction, but
  new logins will overwrite the "current attack" picture.
- **Credential stuffing against one account.** Confirm the login backoff is active
  (`LOGIN_BACKOFF_*`), check the per-email auth limiter, and force a password reset;
  a breached-password refusal on the new password is the system working as designed.
  Do not raise thresholds as a containment step.
- **Breached-password service (HIBP) outage.** With the check enabled (production
  default), signup/reset/change fail closed with `503 PASSWORD_CHECK_UNAVAILABLE`.
  Existing logins are unaffected. Wait/retry; only the owner may temporarily set
  `BREACHED_PASSWORD_CHECK_ENABLED=false`, and must re-enable it afterwards and note the
  window — passwords chosen in that window were never checked.
- **Lost authenticator (MFA recovery codes).** At enrolment confirmation the user receives
  10 single-use recovery codes (shown once; only HMAC hashes are stored). After a correct
  password the user may sign in with one code at `POST /auth/mfa/recovery-login`. Spending
  a code atomically disables MFA, deletes the remaining codes and revokes every other
  session, and the response requires re-enrolment — tell the user to set MFA up again
  immediately. Regeneration (`POST /auth/mfa/recovery-codes/regenerate`) requires the
  password plus a current TOTP code and invalidates the old set. Never ask a user to share
  a code or a TOTP secret, and never edit `user_mfa` by hand as a "recovery" shortcut.
- **JWT_SECRET compromise or rotation.** Rotating immediately invalidates all access and
  MFA challenge tokens (users re-login; refresh sessions survive only if you also keep
  trusting them — for a suspected compromise, plan on forcing resets too). MFA secrets
  encrypted under the old secret become unreadable and recovery-code hashes (derived from
  the same secret) stop matching, so MFA-enabled users cannot complete sign-in until the
  owner follows an approved operator procedure to reset those MFA enrolments and the
  affected users re-enrol. Announce this before rotating.
- **INDEX_SIGNING_KEY compromise.** Rotate the key, then run the approved resign
  procedure for existing artifacts (§2.4) or accept re-upload. Never load unsigned or
  wrongly-signed indexes to "keep chat working" — that is the integrity boundary.
- **Object-store compromise or mass deletion.** Freeze writes, restore from bucket
  versions/snapshot (§2), and reconcile against `documents` rows. Remember chat already
  fails closed on missing/corrupt artifacts; owners purge only what is unrecoverable.
- **Orphaned object-store test objects (interrupted live test).** The opt-in live
  integration test (DEPLOYMENT.md, "Running the opt-in live object-store test") tracks
  its keys and deletes them in a `finally` block, so orphans arise only if the run is
  killed between PUT and cleanup. They are tiny (a 28-byte synthetic payload) and live
  under random-UUID keys matching `users/<uuid>/documents/<uuid>/upload.pdf`. The
  DocuMind client implements only PUT/GET/DELETE — **there is no LIST, HEAD or
  presigned-URL capability** — so identification and removal are provider-console
  operations, never app code:
  1. In the Filebase console, browse objects by last-modified time inside the recorded
     UTC window of the interrupted run.
  2. Cross-check candidates read-only against the database (`documents.object_key`):
     a test object is referenced by no row. If a key is referenced, it is production
     data — leave it alone.
  3. Delete only individually confirmed test keys in the console (or with an operator's
     approved S3 CLI using the same injected credentials), then verify each is gone.
     Never run broad prefix deletes, and never touch session artifact prefixes
     (`users/<uuid>/sessions/...`) or `.sig`/index objects that belong to real sessions.
  4. If ownership of an object is uncertain, leave it and escalate: a 28-byte orphan is
     harmless; deleting a user's document is not.
- **Private-bucket verification.** In the provider console confirm: bucket access is
  private (no public ACL/grants), no public custom domain or website endpoint is
  attached, and the app key is scoped to this bucket's object read/write/delete. To
  verify denial without exposing content, do it only during an approved live test while
  its synthetic object exists: an **unsigned** HTTPS GET of that object's path-style URL
  (no `Authorization` header) must return 401/403 — record only the status class, discard
  the body, and never make the bucket or object public even briefly. The signed app
  client reading the same object in the same run is the control proving the denial is
  access control, not absence. There is no supported way to enumerate or probe bucket
  policy through the app client (no LIST/HEAD), so console attestation is part of the
  evidence.
- **Storage probe (`GET /ready/storage`, disabled by default).** Only with
  `STORAGE_HEALTHCHECK_ENABLED=true` does the app make one bounded GET of a fixed
  non-existent key per cache window (default 60s, single-flighted): 404 = reachable,
  401/403 = authentication failure, timeout/5xx = unavailable. It never writes, lists, or
  enumerates objects, and responses/logs carry only the coarse status enum. Treat
  `auth_failed` as a credential/permissions incident (check region, endpoint, and key
  scope before rotating anything); treat repeated `unavailable` as a provider outage.
  `/ready` (database/schema) is unchanged and remains the Render health check.
- **Retention and orphan reports (report-only tools).** `scripts/purge_expired_auth.py`
  counts expired sessions/tokens/used recovery codes beyond the owner-selected proposed
  30-day windows (selected proposal; report-only — no purge authorized) from an operator JSON export, and
  `scripts/reconcile_orphans.py` classifies an operator-supplied key listing against a
  read-only database export (orphan candidates are uploads unreferenced for ≥30 days;
  session artifacts always need manual review; reports carry only key fingerprints).
  Neither tool connects anywhere or removes data. These report-only scripts are distinct
  from the owner-authorised document purge/recovery endpoint
  (`DELETE /documents/{id}/purge`, below), which removes a single unrecoverable document
  after an ambiguous deletion; the retention scripts never purge documents or any other
  data. Any future execution/purge step, bucket
  lifecycle or versioning change, and provider-console cleanup remains an owner-approved
  live action — do not treat the proposed windows or documented provider features as
  verified until they are confirmed in the live console.
- **BROKEN document scope (`503 SCOPE_INCONSISTENT`).** This is fail-closed behaviour
  after an ambiguous deletion. Do not edit registry/signature files by hand. The owning
  user can purge the unrecoverable document (`DELETE /documents/{id}/purge`, audited as
  `document_purge`); a process restart clears the in-memory gate but does not repair
  inconsistent artifacts.
- **Gemini/embedding outage.** Uploads and chat degrade (documents end `failed` with a
  clean error code; no raw provider text reaches users). No data action needed; retry
  after the provider recovers.
- **Deploy/rollback.** Deploys are single-worker (`--workers 1`); startup rejects
  multi-worker env. Roll back by redeploying the previous build; database migrations are
  add-only and forward-only — rolling back code must tolerate the newer schema (the
  current build does: `/ready` checks exactly the columns it uses).

## 5. Drills (staging only)

Quarterly, on a staging project with synthetic data: restore the database backup,
restore objects, re-login, upload/chat/delete smoke test, rotate `JWT_SECRET` on staging
and confirm MFA re-enrolment is understandable, and run one document purge-recovery
drill (the endpoint above, not the report-only retention scripts). Record gaps
here. Never drill against production data or real user accounts.

## Approval gates (recap)

Applying migrations to a live database, live backup/restore, secret rotation, bucket
changes, and production deploys are owner-approved actions. This runbook prepares them;
it does not perform them.
