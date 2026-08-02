"""Create or remove the durable translation-request envelope.

Upgrade before starting the math-protection-enabled daemon:
``uv run python migrate_translation_requests.py``.

The upgrade also settles requests left PREPARED by a killed extractor before
creating the one-open-request-per-chunk index.

The down migration removes only this feature's table, trigger/function, and
reuse index:
``uv run python migrate_translation_requests.py --down``.
"""

import argparse
import os

from dotenv import load_dotenv
from sqlalchemy import text, update

from db_manager import DBManager
from models import (
    Chunk,
    ChunkStatus,
    TranslationRequest,
    TranslationRequestStatus,
)


POSTGRES_HASH_CONSTRAINTS_DDL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_translation_request_source_sha256_hex'
    ) THEN
        ALTER TABLE translation_requests
        ADD CONSTRAINT ck_translation_request_source_sha256_hex
        CHECK (source_sha256 ~ '^[0-9a-f]{64}$');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_translation_request_masked_sha256_hex'
    ) THEN
        ALTER TABLE translation_requests
        ADD CONSTRAINT ck_translation_request_masked_sha256_hex
        CHECK (masked_sha256 ~ '^[0-9a-f]{64}$');
    END IF;
END
$$;
"""

POSTGRES_FUNCTION_DDL = """
CREATE OR REPLACE FUNCTION reject_translation_request_contract_update()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.chunk_id IS DISTINCT FROM OLD.chunk_id
       OR NEW.custom_id IS DISTINCT FROM OLD.custom_id
       OR NEW.request_no IS DISTINCT FROM OLD.request_no
       OR NEW.contract_version IS DISTINCT FROM OLD.contract_version
       OR NEW.protection_mode IS DISTINCT FROM OLD.protection_mode
       OR NEW.source_sha256 IS DISTINCT FROM OLD.source_sha256
       OR NEW.masked_sha256 IS DISTINCT FROM OLD.masked_sha256
       OR NEW.manifest_json IS DISTINCT FROM OLD.manifest_json THEN
        RAISE EXCEPTION 'translation request contract fields are immutable';
    END IF;
    RETURN NEW;
END;
$$;
"""

POSTGRES_TRIGGER_DDL = """
DROP TRIGGER IF EXISTS trg_translation_request_contract_immutable
ON translation_requests;
CREATE TRIGGER trg_translation_request_contract_immutable
BEFORE UPDATE ON translation_requests
FOR EACH ROW
EXECUTE FUNCTION reject_translation_request_contract_update();
"""

POSTGRES_DOWN_DDL = """
DROP TRIGGER IF EXISTS trg_translation_request_contract_immutable
ON translation_requests;
DROP FUNCTION IF EXISTS reject_translation_request_contract_update();
"""


def _engine(db_or_engine):
    return getattr(db_or_engine, "engine", db_or_engine)


def _index(table, name):
    return next(index for index in table.indexes if index.name == name)


def _release_orphan_prepared(engine) -> tuple[int, int]:
    """Settle leftover prepared requests so the open-request index can be built.

    An unlinked PREPARED request only exists while an extractor is building a
    batch file, and the migration runs with the daemon stopped, so every such
    row here is debris from a killed process. They must be settled before
    ``uq_translation_request_open_prepared`` is created: two of them on one
    chunk would make the index creation fail, and leaving them would block that
    chunk's next request forever. Mirrors DBManager.reset_submitting_chunks.
    """
    with engine.begin() as connection:
        abandoned = connection.execute(
            update(TranslationRequest)
            .where(
                TranslationRequest.status == TranslationRequestStatus.PREPARED,
                TranslationRequest.batch_id.is_(None),
            )
            .values(status=TranslationRequestStatus.ABANDONED)
        ).rowcount
        released = connection.execute(
            update(Chunk)
            .where(Chunk.status == ChunkStatus.SUBMITTING)
            .values(status=ChunkStatus.PENDING, batch_id=None)
        ).rowcount
    return released, abandoned


def upgrade(db_or_engine) -> None:
    """Idempotently install the table, indexes, and PostgreSQL backstop."""
    engine = _engine(db_or_engine)
    TranslationRequest.__table__.create(bind=engine, checkfirst=True)
    _index(Chunk.__table__, "ix_chunks_reuse_lookup").create(
        bind=engine, checkfirst=True
    )
    released, abandoned = _release_orphan_prepared(engine)
    if released or abandoned:
        print(
            f"Settled {abandoned} orphaned prepared request(s) and released "
            f"{released} SUBMITTING chunk(s) before indexing."
        )
    _index(
        TranslationRequest.__table__, "uq_translation_request_open_prepared"
    ).create(bind=engine, checkfirst=True)
    if engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            connection.execute(text(POSTGRES_HASH_CONSTRAINTS_DDL))
            connection.execute(text(POSTGRES_FUNCTION_DDL))
            for statement in POSTGRES_TRIGGER_DDL.strip().split(";"):
                if statement.strip():
                    connection.execute(text(statement))


def downgrade(db_or_engine) -> None:
    """Remove the request envelope without changing pre-existing rows."""
    engine = _engine(db_or_engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            for statement in POSTGRES_DOWN_DDL.strip().split(";"):
                if statement.strip():
                    connection.execute(text(statement))
    TranslationRequest.__table__.drop(bind=engine, checkfirst=True)
    _index(Chunk.__table__, "ix_chunks_reuse_lookup").drop(
        bind=engine, checkfirst=True
    )


migrate = upgrade


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate the durable translation-request envelope."
    )
    parser.add_argument(
        "--down",
        action="store_true",
        help="remove the translation_requests feature schema",
    )
    args = parser.parse_args()
    load_dotenv()
    db = DBManager(os.environ["POSTGRES_URL"])
    if args.down:
        downgrade(db)
        print("Removed translation_requests schema.")
    else:
        upgrade(db)
        print("Ensured translation_requests schema.")


if __name__ == "__main__":
    main()
