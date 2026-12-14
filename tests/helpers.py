"""Shared fixtures: one ingested temp database + model bundle built from the SAMPLE data (synthetic ratings)."""
import shutil
import tempfile
from pathlib import Path

from horoof import db
from horoof.config import default_config
from horoof.ml.bundle import build_bundle
from horoof.services.ingest import ingest_dataset

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = ROOT / "data" / "sample"
_state = {}


def shared():
    """Build once per test process (ingest + SVD + K-means take a few seconds)."""
    if not _state:
        tmp = Path(tempfile.mkdtemp(prefix="horoof_test_"))
        config = default_config()
        conn = db.connect(tmp / "t.db")
        db.migrate(conn)
        report = ingest_dataset(conn, SAMPLE_DIR)
        bundle = build_bundle(conn, config)
        _state.update(tmp=tmp, config=config, conn=conn, report=report, bundle=bundle)
    return _state


def cleanup():
    if _state:
        _state["conn"].close()
        shutil.rmtree(_state["tmp"], ignore_errors=True)
        _state.clear()


def book_id(conn, title):
    row = conn.execute("SELECT id FROM books WHERE title = ?", (title,)).fetchone()
    assert row, f"sample book not found: {title}"
    return row["id"]
