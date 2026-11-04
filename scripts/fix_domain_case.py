"""One-off: unify case-variant domain labels in the pipeline DB and CSV exports.

Reads POSTGRES_URL from .env next to this script's project root.
Backs up affected rows to *_bak_<label>_<date> tables, then relabels in one
transaction, and reconciles export CSV artifacts with canonical labels. Safe
to re-run (second run affects 0 rows).

Migration/Rebuild/Resume Sequence:
1. Stop pipeline daemons (main.py, watch_pipeline.py).
2. Run this script in --dry-run mode to verify document, chunk, and CSV counts:
     python scripts/fix_domain_case.py --from-label physics --to-label Physics --dry-run
3. Apply the relabeling to the database and export CSV artifacts:
     python scripts/fix_domain_case.py --from-label physics --to-label Physics
4. Rebuild dataset metrics from the reconciled CSV artifacts:
     python rebuild_dataset_metrics.py --apply
5. Verify domain caps with:
     python -c "from domain_limits import DomainLimitPolicy; ..."
6. Resume pipeline daemons.

Usage (on prod):
  .venv/bin/python scripts/fix_domain_case.py --from-label physics --to-label Physics
  .venv/bin/python scripts/fix_domain_case.py --from-label physics --to-label Physics --dry-run

Run DRY-RUN first, check the counts, then run for real.
"""
import argparse
import csv
import datetime as dt
import os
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


def _reconcile_csv(csv_path: Path, from_label: str, to_label: str, dry_run: bool = False) -> int:
    if not csv_path.is_file():
        return 0
    prev_limit = csv.field_size_limit()
    try:
        csv.field_size_limit(50 * 1024 * 1024)
    except (OverflowError, ValueError):
        pass

    try:
        try:
            with csv_path.open("r", newline="", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if not header or "domain" not in header:
                    return 0
                domain_idx = header.index("domain")
        except Exception:
            return 0

        if dry_run:
            match_count = 0
            try:
                with csv_path.open("r", newline="", encoding="utf-8-sig") as f:
                    reader = csv.reader(f)
                    next(reader, None)
                    for row in reader:
                        if len(row) > domain_idx and row[domain_idx] == from_label:
                            match_count += 1
            except Exception:
                return 0
            return match_count

        tmp_path = csv_path.with_name(f"{csv_path.name}.tmp.{os.getpid()}")
        updated_count = 0
        try:
            with csv_path.open("r", newline="", encoding="utf-8-sig") as src, \
                 tmp_path.open("w", newline="", encoding="utf-8") as dst:
                reader = csv.reader(src)
                writer = csv.writer(dst)
                hdr = next(reader)
                writer.writerow(hdr)
                for row in reader:
                    if len(row) > domain_idx and row[domain_idx] == from_label:
                        row[domain_idx] = to_label
                        updated_count += 1
                    writer.writerow(row)
            tmp_path.replace(csv_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink()
            raise
        return updated_count
    finally:
        csv.field_size_limit(prev_limit)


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
    ap.add_argument("--exported-path", default=None, help="optional path to raw export CSV")
    ap.add_argument("--clean-path", default=None, help="optional path to clean export CSV")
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
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,49}", raw_tag):
        raise SystemExit(f"invalid backup tag: {raw_tag!r}")
    tag = raw_tag
    doc_bak = f"documents_bak_{tag}"
    chunk_bak = f"chunks_bak_{tag}"

    candidate_csvs: set[Path] = set()
    if getattr(args, "exported_path", None):
        candidate_csvs.add(Path(args.exported_path))
    if getattr(args, "clean_path", None):
        candidate_csvs.add(Path(args.clean_path))

    for cfg_dir in (ROOT, Path.cwd()):
        cfg_file = cfg_dir / "config.yaml"
        if cfg_file.exists():
            try:
                import yaml
                cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8")) or {}
                post = cfg.get("translate", {}).get("postprocess", {})
                if "export_path" in post:
                    candidate_csvs.add(cfg_dir / post["export_path"])
                if "preprocessed_path" in post:
                    candidate_csvs.add(cfg_dir / post["preprocessed_path"])
            except Exception:
                pass

    for search_dir in (ROOT, Path.cwd()):
        for name in ("final_translations.csv", "preprocessed_translations.csv", "raw.csv", "clean.csv"):
            p = search_dir / name
            if p.is_file():
                candidate_csvs.add(p)
        try:
            for p in search_dir.glob("*.csv"):
                if p.is_file():
                    candidate_csvs.add(p)
        except Exception:
            pass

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
            csv_reconciled = 0
            if not args.dry_run:
                for cp in sorted(candidate_csvs):
                    cnt = _reconcile_csv(cp, args.from_label, args.to_label, dry_run=False)
                    if cnt > 0:
                        print(f"reconciled CSV {cp.name}: {cnt} rows updated to {args.to_label!r}")
                        csv_reconciled += cnt
            if csv_reconciled == 0:
                print("nothing to do")
                return
            return
        if args.dry_run:
            for cp in sorted(candidate_csvs):
                cnt = _reconcile_csv(cp, args.from_label, args.to_label, dry_run=True)
                if cnt > 0:
                    print(f"dry-run: CSV {cp.name} has {cnt} rows with domain {args.from_label!r}")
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

        for cp in sorted(candidate_csvs):
            cnt = _reconcile_csv(cp, args.from_label, args.to_label, dry_run=False)
            if cnt > 0:
                print(f"reconciled CSV {cp.name}: {cnt} rows updated to {args.to_label!r}")

    with eng.connect() as c:
        left = c.execute(
            text("SELECT count(*) FROM documents WHERE domain = :f"),
            {"f": args.from_label},
        ).scalar_one()
        print(f"remaining {args.from_label!r} documents after update: {left} (expect 0)")

    with eng.connect() as c:
        left = c.execute(
            text("SELECT count(*) FROM documents WHERE domain = :f"),
            {"f": args.from_label},
        ).scalar_one()
        print(f"remaining {args.from_label!r} documents after update: {left} (expect 0)")


if __name__ == "__main__":
    main()
