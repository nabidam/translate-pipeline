"""Idempotent schema migration: add the nullable ``subfield`` column.

Adds ``documents.subfield`` and ``chunks.subfield`` (both VARCHAR, nullable)
for the optional per-document subject label used by
``translate.include_domain_context`` (translation prompt context).

- Safe to re-run: ``ADD COLUMN IF NOT EXISTS`` is a no-op when present.
- Adds no data: existing rows get NULL ("subfield unknown"). Backfilling
  existing documents (e.g. from a provider catalog) is a separate, explicit
  step (see docs/PROD_TASKS_INVESTIGATION.md, T2).
- No daemon restart needed for the column itself; the daemon must be stopped
  before any backfill/relabel run.

Reads POSTGRES_URL from .env next to the project root (same convention as
fix_domain_case.py).

Usage (from the instance directory, its venv active):
  .venv/bin/python scripts/add_subfield_columns.py            # apply
  .venv/bin/python scripts/add_subfield_columns.py --dry-run  # report only
"""
import argparse
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parent.parent

env = {}
for line in (ROOT / ".env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")

TABLES = ("documents", "chunks")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report which tables lack the column; change nothing",
    )
    args = parser.parse_args()

    if "POSTGRES_URL" not in env:
        print("ERROR: POSTGRES_URL not set in .env", file=sys.stderr)
        return 1

    engine = create_engine(env["POSTGRES_URL"])
    with engine.begin() as conn:
        for table in TABLES:
            cols = {c["name"] for c in inspect(conn).get_columns(table)}
            if "subfield" in cols:
                print(f"{table}: subfield already present (no-op)")
                continue
            if args.dry_run:
                print(f"{table}: subfield MISSING (would add nullable VARCHAR)")
                continue
            conn.execute(
                text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subfield VARCHAR")
            )
            print(f"{table}: added subfield (nullable VARCHAR)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
