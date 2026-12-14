"""WSGI file for «رُكن» on PythonAnywhere, serving the library database that ships with this package (3176 books).

HOW TO USE
  1. In a Bash console:   python /home/raghad977/horoof/deploy/pythonanywhere_library_wsgi.py check
  2. Web tab -> "WSGI configuration file": replace its content with this file's content, then press Reload.

Nothing is built, ingested or trained here: the app is pointed at the database and model shipped in this package
(instance/khater/horoof.db, artifacts/khater/). Only the session secret key and the logs live outside the project (RUN_ROOT).
The app's own idempotent schema migration runs on the database when the app starts, so keep a backup copy of the zip.
"""
import os
import secrets
import sys

PROJECT_DIR = "/home/raghad977/horoof"
RUN_ROOT = "/home/raghad977/horoof_run"       # secret key + logs only; must be OUTSIDE PROJECT_DIR
USE_HTTPS = True                              # session cookie is marked Secure: open the site as https://...

DB_REL = os.path.join("instance", "khater", "horoof.db")
MODEL_REL = os.path.join("artifacts", "khater", "model_bundle.joblib")
META_REL = os.path.join("artifacts", "khater", "model_meta.json")
KHATER_FILES = (os.path.join("data", "khater", "books.csv"), os.path.join("data", "khater", "embeddings.npy"))


def _inside(path: str, folder: str) -> bool:
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder + os.sep)


def _plain_file(path: str, what: str) -> None:
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuntimeError(f"{what} is missing or empty: {path}")
    if os.path.islink(path):
        raise RuntimeError(f"{what} must be a plain file, not a symbolic link: {path}")


def configure() -> dict:
    if not os.path.isfile(os.path.join(PROJECT_DIR, "manage.py")):
        raise RuntimeError(f"PROJECT_DIR={PROJECT_DIR!r} is not the project folder (manage.py not found).")
    if _inside(RUN_ROOT, PROJECT_DIR) or _inside(PROJECT_DIR, RUN_ROOT):
        raise RuntimeError("RUN_ROOT and PROJECT_DIR must be separate folders.")
    db_path = os.path.join(PROJECT_DIR, DB_REL)
    model_path = os.path.join(PROJECT_DIR, MODEL_REL)
    _plain_file(db_path, "The library database (instance/khater/horoof.db)")
    _plain_file(model_path, "The trained model (artifacts/khater/model_bundle.joblib)")
    _plain_file(os.path.join(PROJECT_DIR, META_REL), "The model metadata (artifacts/khater/model_meta.json)")
    for rel in KHATER_FILES:
        _plain_file(os.path.join(PROJECT_DIR, rel), "A file of the «ابحث بما يجول بخاطرك» page (" + rel + ")")
    for p in (db_path + "-wal", db_path + "-shm"):
        if os.path.islink(p):
            raise RuntimeError(f"{p} is a symbolic link; refusing to start.")
    if not os.access(os.path.dirname(db_path), os.W_OK):
        raise RuntimeError("The folder instance/khater/ is not writable: SQLite (WAL mode) creates its -wal/-shm files there.")

    run = os.path.realpath(RUN_ROOT)
    for sub in ("instance", "logs", "covers"):
        os.makedirs(os.path.join(run, sub), exist_ok=True)
    key_file = os.path.join(run, "secret_key")                    # random, created once, never inside the project
    if not os.path.exists(key_file):
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_hex(32))
    with open(key_file, encoding="utf-8") as fh:
        secret = fh.read().strip()

    for name in [n for n in os.environ if n.startswith("HOROOF_")]:
        del os.environ[name]
    settings = {
        "HOROOF_DATA_MODE": "real",
        "HOROOF_DB": db_path,
        "HOROOF_ARTIFACT_DIR": os.path.dirname(model_path),
        "HOROOF_INSTANCE_DIR": os.path.join(run, "instance"),
        "HOROOF_LOG_DIR": os.path.join(run, "logs"),
        "HOROOF_COVER_DIR": os.path.join(run, "covers"),
        "HOROOF_COVER_MANIFEST": os.path.join(os.path.dirname(db_path), "horoof_cover_manifest.json"),
        "HOROOF_COVER_MODE": "hotlink",
        "HOROOF_KHATER_MODE": "keyword",       # search by meaning needs torch, which does not fit the free plan
        "HOROOF_SECRET_KEY": secret,
        "HOROOF_HTTPS": "1" if USE_HTTPS else "0",
    }
    os.environ.update(settings)
    return settings


def check() -> int:
    """Console helper: confirm every shipped file is in place (reads nothing of the app)."""
    bad = 0
    for rel in (DB_REL, MODEL_REL, META_REL, *KHATER_FILES, "manage.py"):
        path = os.path.join(PROJECT_DIR, rel)
        ok = os.path.isfile(path) and os.path.getsize(path) > 0
        print("OK     " if ok else "MISSING", rel, f"({os.path.getsize(path) // 1024} KB)" if ok else "")
        bad += 0 if ok else 1
    print("all files are in place" if not bad else f"{bad} file(s) missing")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["check"]:
        sys.exit(check())
    sys.exit("usage: python pythonanywhere_library_wsgi.py check")
else:
    configure()
    if PROJECT_DIR not in sys.path:
        sys.path.insert(0, PROJECT_DIR)
    from horoof import create_app  # noqa: E402

    application = create_app()
