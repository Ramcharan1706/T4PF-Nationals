"""Initialize a dedicated Neon database with portable, idempotent schema and curriculum.

Run from the repository root. No users, child data, or audio are imported.
Use a direct (unpooled) owner/migration connection in DIRECT_DATABASE_URL.
"""
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import os
import sys

import psycopg


def main():
    url = os.environ.get("DIRECT_DATABASE_URL", "").strip()
    parsed = urlsplit(url)
    if not url or parsed.scheme not in {"postgresql", "postgres"} or not parsed.hostname:
        sys.exit("Set DIRECT_DATABASE_URL to the direct PostgreSQL connection URL.")
    if "-pooler" in parsed.hostname:
        sys.exit("Use the direct connection URL, not the pooler.")
    if parsed.hostname not in ("localhost", "127.0.0.1") and parse_qs(parsed.query).get("sslmode", [""])[0] not in {"require", "verify-ca", "verify-full"}:
        sys.exit("Remote database connections must require TLS.")
    migrations = Path(__file__).resolve().parents[2] / "neon" / "migrations"
    try:
        with psycopg.connect(url, autocommit=True, connect_timeout=10) as conn:
            for file in sorted(migrations.glob("*.sql")):
                conn.execute(file.read_text(encoding="utf-8"), prepare=False)
                print(f"Applied {file.name}")
    except psycopg.Error as exc:
        # No URL or SQL data values are printed.
        sys.exit(f"Migration failed ({type(exc).__name__}, SQLSTATE {exc.sqlstate or 'n/a'}). Check your migration connection and database state.")


if __name__ == "__main__":
    main()
