"""One-off T2 migration: move book PDFs into per-domain dirs + relabel DB.

Consumes the operator-reviewed mapping (docs/book_domain_mapping_final.json):
  moves           - PDFs moved from general/ to <domain_dir>/, with the new
                    taxonomy domain label and subfield (nullable)
  stay_in_general - no action; the dir stays in source.domain_dirs
Document ids never change, so the chunk cache (keyed by doc id), the
approved state, and all paid translations stay valid. No rows are deleted.

Safety:
- Dry run by default; --apply executes.
- Refuses to start if any mapping row's current DB state differs from the
  expected old state (prevents double-apply and drift).
- All DB writes happen in ONE transaction, after every file move succeeded.
- Rollback: move the files back (the script prints the exact reverse plan)
  and restore documents/chunks from the *_bak_domains_* backup tables.
Run the backup step before --apply.

Usage (from the instance directory, its venv active):
  .venv/bin/python migrate_books_domains.py --mapping docs/book_domain_mapping_final.json
  .venv/bin/python migrate_books_domains.py --mapping docs/book_domain_mapping_final.json --apply
"""
import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

import yaml
from dotenv import load_dotenv

from db_manager import DBManager
from models import Chunk, Document


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mapping", required=True, help="operator-reviewed mapping JSON")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--input-root", default=None,
                    help="default: source.input_root from config.yaml")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    with open(args.mapping, encoding="utf-8") as f:
        mapping = json.load(f)
    moves = mapping["moves"]
    stays = mapping.get("stay_in_general", [])

    with open(args.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    input_root = Path(args.input_root or cfg.get("source", {}).get("input_root", "."))

    load_dotenv()
    url = os.environ.get("POSTGRES_URL")
    if not url:
        print("ERROR: POSTGRES_URL not set in .env", file=sys.stderr)
        sys.exit(1)
    db = DBManager(url)

    # The subfield columns must exist first (scripts/add_subfield_columns.py).
    with db.get_session() as session:
        try:
            session.query(Document.subfield).filter(
                Document.id == -1).one_or_none()
        except Exception as e:
            print(f"ERROR: documents.subfield column missing ({e}). "
                  "Run scripts/add_subfield_columns.py first.", file=sys.stderr)
            sys.exit(1)

    with db.get_session() as session:
        docs = {d.id: (d.rel_path, d.domain) for d in session.query(Document).all()}
    existing_rels = {rp for rp, _ in docs.values()}

    errors = []
    target_dirs = set()
    for m in moves:
        cur = docs.get(m["doc_id"])
        if cur is None:
            errors.append(f"doc {m['doc_id']}: not in DB")
            continue
        if cur[0] != m["old_rel_path"]:
            errors.append(f"doc {m['doc_id']}: rel_path {cur[0]!r} != expected "
                          f"{m['old_rel_path']!r}")
        if cur[1] != "general":
            errors.append(f"doc {m['doc_id']}: domain {cur[1]!r} != general")
        if not (input_root / m["old_rel_path"]).is_file():
            errors.append(f"doc {m['doc_id']}: file missing: {m['old_rel_path']}")
        target_dirs.add(m["new_rel_path"].split("/", 1)[0])
        if m["new_rel_path"] in existing_rels:
            errors.append(f"doc {m['doc_id']}: target rel_path already used: "
                          f"{m['new_rel_path']}")
    for st in stays:
        cur = docs.get(st["doc_id"])
        if cur is None or cur[0] != "general/" + st["pdf"]:
            errors.append(f"stay doc {st['doc_id']}: unexpected state {cur}")

    if errors:
        print("MAPPING VALIDATION FAILED (nothing changed):")
        for e in errors:
            print("  -", e)
        sys.exit(1)

    by_domain = Counter(m["domain"] for m in moves)
    print(f"Plan: {len(moves)} moves into {len(target_dirs)} dir(s), "
          f"{len(stays)} stay in general/ (of {len(docs)} documents)")
    for d, c in sorted(by_domain.items()):
        print(f"  {d:40s} {c}")
    if not args.apply:
        print("Dry run only. Re-run with --apply to move files and update the DB.")
        return

    # 1. target dirs
    for d in sorted(target_dirs):
        (input_root / d).mkdir(parents=True, exist_ok=True)
    # 2. move files (same filesystem -> atomic rename)
    for m in moves:
        os.replace(input_root / m["old_rel_path"], input_root / m["new_rel_path"])
    print(f"Moved {len(moves)} file(s).")
    # 3. one transaction for every row
    with db.get_session() as session:
        for m in moves:
            session.query(Document).filter(Document.id == m["doc_id"]).update(
                {Document.rel_path: m["new_rel_path"],
                 Document.domain: m["domain"],
                 Document.subfield: m["subfield"]},
                synchronize_session=False)
            session.query(Chunk).filter(Chunk.document_id == m["doc_id"]).update(
                {Chunk.domain: m["domain"], Chunk.subfield: m["subfield"]},
                synchronize_session=False)
        session.commit()
    print("DB updated (one transaction, committed).")
    # 4. verify
    with db.get_session() as session:
        got = Counter(d.domain for d in session.query(Document).all())
        missing = [m["new_rel_path"] for m in moves
                   if not (input_root / m["new_rel_path"]).is_file()]
    print("documents by domain now:")
    for d, c in sorted(got.items()):
        print(f"  {d:40s} {c}")
    if missing:
        print("ERROR: files missing after move:", missing, file=sys.stderr)
        sys.exit(1)
    print("OK. Rollback if needed: "
          "mv each file back from <dir>/<name> to general/<name>, then "
          "INSERT INTO documents SELECT * FROM documents_bak_domains_* "
          "(same for chunks) after TRUNCATE, and restore the pre-window "
          "config.yaml. See docs/PROD_TASKS_INVESTIGATION.md step 10.")


if __name__ == "__main__":
    main()
