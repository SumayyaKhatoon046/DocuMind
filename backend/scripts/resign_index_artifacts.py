"""Operator CLI for local-only INDEX_SIGNING_KEY signature rotation.

Examples (run from the backend directory):

    python scripts/resign_index_artifacts.py
        Dry run using the currently configured old key.

    python scripts/resign_index_artifacts.py --manifest report.json
        Dry run plus a JSON manifest outside the sessions directory.

    python scripts/resign_index_artifacts.py --apply --backup-dir <new-empty-dir>
        Re-sign only *.sig files after a verified backup.

    python scripts/resign_index_artifacts.py --rollback --backup-dir <dir> \
        --old-key-env <OLD_KEY_VARIABLE>
        Restore original signatures; the old key must be supplied explicitly.

No network, database, object-store or .env-writing operation is performed by this tool.
Stop the application server before ``--apply`` or ``--rollback``; the tool takes a
fail-closed local maintenance lock and does not coordinate with a running server.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.maintenance.index_resign import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
