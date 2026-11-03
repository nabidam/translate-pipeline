"""One-off: unify case-variant domain labels in the pipeline DB.

Reads POSTGRES_URL from .env next to this script's project root.
Backs up affected rows to *_bak_<label>_<date> tables, then relabels in one
transaction. Safe to re-run (second run affects 0 rows).

Usage (on prod):
  .venv/bin/python scripts/fix_domain_case.py --from-label physics --to-label Physics
  .venv/bin/python scripts/fix_domain_case.py --from-label physics --to-label Physics --dry-run

No other writes. Run DRY-RUN first, check the counts, then run for real.
"""
import argparse
import datetime as dt
import re
from pathlib import Path

from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parent.parent

env = {}
for line in (ROOT / ".env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")


def _slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-label", required=True, help="current label, e.g. physics")
    ap.add_argument("--to-label", required=True, help="target label, e.g. Physics")
    ap.add_argument("--dry-run", action="store_true", help="report counts only, no writes")
    ap.add_argument(
        "--tag",
        default=None,
        help="backup table tag (default: <from-label-slug>_<date>). "
        "Override when the default table name already exists.",
    )
    ap.add_argument("--force", action="store_true", help="skip the domains.json taxonomy check")
    args = ap.parse_args()

    if args.from_label == args.to_label:
        raise SystemExit("--from-label and --to-label must differ")

    # Safety net: refuse to relabel to a string that is not a taxonomy domain,
    # unless explicitly forced. (Catches e.g. shell word-splitting of
    # multi-word labels like "Chemical Sciences".)
    taxo = ROOT / "domains.json"
    if taxo.exists() and not args.force:
        import json

        if args.to_label not in json.loads(taxo.read_text()):
            raise SystemExit(
                f"refusing: {args.to_label!r} is not a top-level domain in domains.json "
                "(use --force to override)"
            )

    eng = create_engine(env["POSTGRES_URL"])
    raw_tag = args.tag or f"{_slug(args.from_label)}_{dt.date.today():%Y%m%d}"
    m = re.match(r"^([a-zA-Z0-9_]{1,63})", raw_tag)
    if not m:
        raise SystemExit(f"invalid backup tag: {raw_tag!r}")
    tag = m.group(1)
    doc_bak = f"documents_bak_{tag}"
    chunk_bak = f"chunks_bak_{tag}"

    with eng.connect() as c:
        docs = c.execute(
            text("SELECT count(*) FROM documents WHERE domain = :f"),
            {"f": args.from_label},
        ).scalar_one()
        chunks = c.execute(
            text("SELECT count(*) FROM chunks WHERE domain = :f"),
            {"f": args.from_label},
        ).scalar_one()
        print(f"label {args.from_label!r}: documents={docs} chunks={chunks}")
        if docs == 0 and chunks == 0:
            print("nothing to do")
            return
        if args.dry_run:
            print("dry-run: no changes made")
            return

        has_metrics = False
        try:
            c.execute(text("SELECT 1 FROM dataset_metrics LIMIT 1"))
            has_metrics = True
        except Exception:
            pass

        # count SELECTs autobegan a transaction; release it before an explicit begin
        c.rollback()
        d = {"f": args.from_label, "t": args.to_label}
        with c.begin():
            c.execute(
                text(
                    f'CREATE TABLE "{doc_bak}" AS '
                    "SELECT * FROM documents WHERE domain = :f"
                ),
                d,
            )
            c.execute(
                text(
                    f'CREATE TABLE "{chunk_bak}" AS '
                    "SELECT * FROM chunks WHERE domain = :f"
                ),
                d,
            )
            n_docs = c.execute(
                text("UPDATE documents SET domain = :t WHERE domain = :f"), d
            ).rowcount
            n_chunks = c.execute(
                text("UPDATE chunks SET domain = :t WHERE domain = :f"), d
            ).rowcount
            if has_metrics:
                from_metrics = c.execute(
                    text("SELECT dataset, count FROM dataset_metrics WHERE domain = :f"),
                    {"f": args.from_label},
                ).fetchall()
                for ds, cnt in from_metrics:
                    exists_to = c.execute(
                        text("SELECT count FROM dataset_metrics WHERE dataset = :ds AND domain = :t"),
                        {"ds": ds, "t": args.to_label},
                    ).scalar_one_or_none()
                    if exists_to is not None:
                        c.execute(
                            text("UPDATE dataset_metrics SET count = count + :cnt WHERE dataset = :ds AND domain = :t"),
                            {"cnt": cnt, "ds": ds, "t": args.to_label},
                        )
                        c.execute(
                            text("DELETE FROM dataset_metrics WHERE dataset = :ds AND domain = :f"),
                            {"ds": ds, "f": args.from_label},
                        )
                    else:
                        c.execute(
                            text("UPDATE dataset_metrics SET domain = :t WHERE dataset = :ds AND domain = :f"),
                            {"ds": ds, "t": args.to_label, "f": args.from_label},
                        )
        print(
            f"backed up + relabeled: documents={n_docs} chunks={n_chunks} "
            f"(backups: {doc_bak}, {chunk_bak})"
        )

    with eng.connect() as c:
        left = c.execute(
            text("SELECT count(*) FROM documents WHERE domain = :f"),
            {"f": args.from_label},
        ).scalar_one()
        print(f"remaining {args.from_label!r} documents after update: {left} (expect 0)")


if __name__ == "__main__":
    main()
