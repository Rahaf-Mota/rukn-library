"""Central configuration.

Secrets are read from the environment (or a local .env file) or generated into
the git-ignored ``instance/`` folder. Nothing secret is hard-coded here.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)


def load_dotenv(path: str | Path | None = None) -> None:
    """Tiny .env loader (KEY=VALUE lines). Existing environment variables win."""
    path = Path(path or BASE_DIR / ".env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()

# Design defaults for the hybrid score. They are NOT claimed to be optimal:
# see docs/ALGORITHMS.md for the justification and for how to tune them.
DEFAULT_WEIGHTS = {
    "goal": 0.35,        # relevance to the reading goal(s) the user picked
    "content": 0.25,     # similarity to books the user liked (TF-IDF cosine)
    "collab": 0.20,      # SVD-based predicted rating from similar readers
    "preference": 0.10,  # selected genres / reading level
    "popularity": 0.10,  # Bayesian average rating, also the cold-start fallback
}


def _weights_from_env() -> dict[str, float]:
    weights = dict(DEFAULT_WEIGHTS)
    raw = os.environ.get("HOROOF_WEIGHTS")
    if raw:
        try:
            for key, value in json.loads(raw).items():
                if key in weights and float(value) >= 0:
                    weights[key] = float(value)
        except (ValueError, TypeError, AttributeError):
            log.warning("HOROOF_WEIGHTS is not valid JSON; using defaults")
    return weights


def resolve_data_dir() -> Path:
    """Use a real dataset in data/raw when present, otherwise the labelled sample."""
    explicit = os.environ.get("HOROOF_DATA_DIR")
    if explicit:
        return Path(explicit)
    raw = BASE_DIR / "data" / "raw"
    if (raw / "books.csv").exists() and (raw / "ratings.csv").exists():
        return raw
    return BASE_DIR / "data" / "sample"


def get_secret_key(instance_dir: str | Path) -> str:
    env = os.environ.get("HOROOF_SECRET_KEY")
    if env:
        return env
    path = Path(instance_dir) / "secret_key"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32)
    path.write_text(key, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # e.g. Windows
        pass
    return key


COVER_MODES = ("hotlink", "server", "off")


def cover_mode() -> str:
    """HOROOF_COVER_MODE: 'hotlink' (default) shows Open Library covers straight from covers.openlibrary.org in the visitor's
    browser using the cover ids of a manifest (the server never downloads or stores a cover); 'server' is the older mode in
    which the server fetches and caches covers itself (off by default: Open Library says its Covers API is not for bulk
    download); 'off' shows no original covers at all."""
    mode = (os.environ.get("HOROOF_COVER_MODE") or "hotlink").strip().lower()
    if mode not in COVER_MODES:
        raise ValueError(f"HOROOF_COVER_MODE must be one of {COVER_MODES}, got {mode!r}")
    return mode


DATA_MODES = ("auto", "real", "demo")


def data_mode() -> str:
    """HOROOF_DATA_MODE: 'real' only serves a database imported from the real dataset, 'demo' only the labelled
    synthetic sample, 'auto' (default) serves whatever the database holds. A mismatch is an error page, never a fallback."""
    mode = (os.environ.get("HOROOF_DATA_MODE") or "auto").strip().lower()
    if mode not in DATA_MODES:
        raise ValueError(f"HOROOF_DATA_MODE must be one of {DATA_MODES}, got {mode!r}")
    return mode


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}, got {value}")
    return value


def default_config() -> dict:
    instance_dir = Path(os.environ.get("HOROOF_INSTANCE_DIR", BASE_DIR / "instance"))
    default_khater_db = BASE_DIR / "instance" / "khater" / "horoof.db"
    fallback_db = str(default_khater_db) if default_khater_db.exists() else str(instance_dir / "horoof.db")
    database = os.environ.get("HOROOF_DB", fallback_db)
    # A custom database gets its own artifact folder unless one is given, so model files built from one database
    # can never overwrite (or be served for) another; the default database keeps ./artifacts.
    if os.environ.get("HOROOF_ARTIFACT_DIR"):
        artifact_dir = os.environ["HOROOF_ARTIFACT_DIR"]
    elif os.environ.get("HOROOF_DB"):
        artifact_dir = str(Path(database).resolve().parent / (Path(database).stem + "_artifacts"))
    else:
        artifact_dir = str(BASE_DIR / "artifacts")
    if os.environ.get("HOROOF_COVER_DIR"):
        cover_dir = os.environ["HOROOF_COVER_DIR"]
    elif os.environ.get("HOROOF_DB"):
        cover_dir = str(Path(database).resolve().parent / (Path(database).stem + "_covers"))
    else:
        cover_dir = str(instance_dir / "covers")
    if os.environ.get("HOROOF_COVER_MANIFEST"):
        cover_manifest = os.environ["HOROOF_COVER_MANIFEST"]
    elif os.environ.get("HOROOF_DB"):
        cover_manifest = str(Path(database).resolve().parent / (Path(database).stem + "_cover_manifest.json"))
    else:
        cover_manifest = str(instance_dir / "cover_manifest.json")
    return {
        "COVER_MODE": cover_mode(),
        "COVER_MANIFEST": cover_manifest,                       # written by `manage.py cover-job export`; never by the web app
        "ALT_COVER_DIR": os.environ.get("HOROOF_ALT_COVER_DIR", str(BASE_DIR / "horoof" / "static" / "img" / "alt-covers")),
        "COVER_DIR": cover_dir,
        "INSTANCE_DIR": str(instance_dir),
        "DATABASE": database,
        "DATA_MODE": data_mode(),
        "ARTIFACT_DIR": artifact_dir,
        "LOG_DIR": os.environ.get("HOROOF_LOG_DIR", str(BASE_DIR / "logs")),
        "DATA_DIR": str(resolve_data_dir()),
        "HYBRID_WEIGHTS": _weights_from_env(),
        # Data cleaning (documented in docs/DATASET.md)
        "MIN_RATING_THRESHOLD": int(os.environ.get("HOROOF_MIN_RATING", "0")),
        "MIN_USER_RATINGS_CF": 3,     # below this a user is "cold" for collaborative filtering
        "MIN_ITEM_RATINGS_CF": 5,     # below this a book is "cold" for collaborative filtering
        "MIN_GOAL_RELEVANCE": 0.15,   # hard filter when goals are selected (relaxed if too few books)
        "LIKE_THRESHOLD": 4,          # rating >= this counts as "liked"
        # Web
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": os.environ.get("HOROOF_HTTPS") == "1",
        # Number of reverse proxies in front of the app that you operate and trust to set X-Forwarded-For/-Proto
        # (0 = none: forwarded headers are ignored, the TCP peer address is used). Never set it higher than the real
        # number of proxies, or clients can forge their address and escape every rate limit.
        "TRUSTED_PROXIES": _bounded_int("HOROOF_TRUSTED_PROXIES", 0, 0, 5),
        # Strict-Transport-Security max-age in seconds; sent only when HOROOF_HTTPS=1 and the request really arrived over
        # HTTPS. 0 disables the header.
        "HSTS_SECONDS": _bounded_int("HOROOF_HSTS_SECONDS", 15552000, 0, 63072000),
        "MAX_CONTENT_LENGTH": 1 * 1024 * 1024,
        "LOGIN_MAX_FAILURES": 5,
        "LOGIN_LOCK_SECONDS": 60,
        # Password recovery. No mail service is bundled: with MAIL_BACKEND "disabled" (default) recovery is switched off.
        "MAIL_BACKEND": os.environ.get("HOROOF_MAIL_BACKEND", "disabled"),
        "MAIL_OUTBOX": os.environ.get("HOROOF_MAIL_OUTBOX", ""),
        "PUBLIC_BASE_URL": os.environ.get("HOROOF_PUBLIC_URL", ""),     # e.g. https://horoof.example ; used in recovery links
        "RESET_TOKEN_SECONDS": 30 * 60,
        "RESET_REQUEST_MAX": 5, "RESET_REQUEST_WINDOW": 15 * 60,        # per client address
        "RESET_EMAIL_MAX": 3, "RESET_EMAIL_WINDOW": 60 * 60,            # per mailbox (silent: same response)
        "RESET_TOKEN_MAX_FAILURES": 10, "RESET_TOKEN_WINDOW": 15 * 60,  # bad/expired links per client address
        "TESTING": False,
    }
