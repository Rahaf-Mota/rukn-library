#!/usr/bin/env python
"""Horoof command line:  python manage.py <command>

  setup        initdb + (sample data unless data/raw exists) + ingest + build        [first run]
  download     fetch the REAL Goodbooks-10k files into data/raw (needs internet)
  sample       (re)generate the labelled SYNTHETIC sample dataset into data/sample
  initdb       create/upgrade the database schema
  ingest       validate, clean and load the dataset folder into the database
  backfill-isbn  fill ISBN columns of already imported real books from books.csv (no re-import)
  verify-covers  fetch+validate+cache covers (legacy; needs internet AND HOROOF_COVER_MODE=server; --report is offline)
  cover-report read-only cover coverage report (no network, never writes; --csv for candidates only)
  cover-job    one resumable job to find+verify an original cover for every book (see docs)
  build        train content/collaborative/cluster models and save artifacts/
  evaluate     leakage-free offline evaluation -> artifacts/evaluation.json
  createadmin  create an administrator (password prompted, or HOROOF_ADMIN_PASSWORD)
  seed-demo    create a demo reader account with a random password (printed once)
  run          start the web server
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import secrets
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from horoof import db  # noqa: E402
from horoof.config import default_config, resolve_data_dir  # noqa: E402
_khater_db = ROOT / "instance" / "khater" / "horoof.db"
if _khater_db.exists():
    os.environ.setdefault("HOROOF_DB", str(_khater_db))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")


def _conn(config):
    conn = db.connect(config["DATABASE"])
    db.migrate(conn)
    return conn


def cmd_initdb(args, config):
    conn = _conn(config)
    from horoof.services.ingest import seed_reference_data
    seed_reference_data(conn)
    print("database ready:", config["DATABASE"])


def cmd_sample(args, config):
    from horoof import sample_data
    out = ROOT / "data" / "sample"
    info = sample_data.generate(out, n_users=args.users, seed=args.seed)
    print("sample dataset written to", out, "(SYNTHETIC ratings)")
    return info


def cmd_download(args, config):
    sys.path.insert(0, str(ROOT / "scripts"))
    import download_data
    download_data.download(ROOT / "data" / "raw", Path(args.source) if args.source else None)


def cmd_ingest(args, config):
    from horoof.services.ingest import ingest_dataset
    conn = _conn(config)
    data_dir = Path(args.data_dir) if args.data_dir else resolve_data_dir()
    from horoof.services.ingest import IngestError
    try:
        report = ingest_dataset(conn, data_dir, min_rating=args.min_rating or config["MIN_RATING_THRESHOLD"])
    except IngestError as exc:
        sys.exit(f"refused: {exc}")
    print(f"source: {report['source']}  (kind: {report['kind']})")
    print(f"books={report['books']} tags={report['tags']} dataset_ratings={report['dataset_ratings']} "
          f"goal_mappings={report['goal_mappings']}")
    for line in report["notes"]:
        print("note:", line)
    if report["kind"] == "sample":
        print("WARNING: this is the SYNTHETIC sample. Run `python manage.py download` for the real dataset.")


def cmd_backfill_isbn(args, config):
    from horoof.services.ingest import IngestError, backfill_isbn
    conn = _conn(config)
    data_dir = Path(args.data_dir) if args.data_dir else resolve_data_dir()
    try:
        res = backfill_isbn(conn, data_dir)
    except IngestError as exc:
        sys.exit(f"refused: {exc}")
    print(res)


def cmd_verify_covers(args, config):
    """Fetch+validate+cache covers from their identifier-matched sources (needs internet). Resumable batches.
    Only touches the cover_cache table and the cover folder: books and every other table are never modified."""
    from horoof.services import covers, datamode
    if not args.report and config.get("COVER_MODE") != "server":
        sys.exit(f"refused: COVER_MODE is {config.get('COVER_MODE')!r}, so covers are shown from Open Library by the visitor's browser and "
                 "this server must not fetch images. Network verification is the legacy server mode: choose it deliberately with "
                 "HOROOF_COVER_MODE=server (nothing was fetched, no database was opened). `--report` needs no network and works in any mode.")
    if not Path(config["DATABASE"]).is_file():
        sys.exit(f"refused: database file not found: {config['DATABASE']} (set HOROOF_DB, e.g. HOROOF_DB=instance/real/horoof.db)")
    conn = _conn(config)
    kind = db.get_setting(conn, "data_source_kind")
    reason = datamode.problem(conn, config["DATA_MODE"])
    if kind != "dataset" or reason:
        sys.exit(f"refused: this database is not a clean real-dataset database (kind={kind!r}, problem={reason!r}). "
                 f"Point HOROOF_DB at the real database, e.g. HOROOF_DB=instance/real/horoof.db")
    print("database  :", Path(config["DATABASE"]).resolve())
    print("cover dir :", Path(config["COVER_DIR"]).resolve())
    if not args.report:
        ids = covers.pending_ids(conn, recheck_missing=args.recheck_missing, limit=args.limit)
        print(f"checking {len(ids)} books this run (most-rated first; pause {args.sleep}s between books)")
        out = covers.verify_many(conn, config, ids, sleep=args.sleep, progress=lambda n, o: print(f"  {n}/{len(ids)}", o, flush=True))
        print("this run  :", out)
        if out["aborted"]:
            print("STOPPED: the cover sources could not be reached (nothing was marked as missing). Check the internet "
                  "connection/firewall and run the same command again; finished books are skipped.")
    sm = covers.summary(conn)
    print("summary   :", {k: v for k, v in sm.items() if k != "ok_by_source"})
    print("ok by source/identifier:", sm["ok_by_source"])
    print("identical images shared by several books:", covers.shared_images(config), "(large groups suggest a generic placeholder)")
    if not args.report:
        left = len(covers.pending_ids(conn, recheck_missing=args.recheck_missing))
        print(f"still to check: {left} books -> run the same command again to continue")
        if out["aborted"]:
            sys.exit(2)


def cmd_cover_report(args, config):
    """Read-only coverage report. Never migrates, writes or touches the network. --csv reports candidates only."""
    import json
    import sqlite3
    from horoof.services import covers
    NA = "n/a (not available in the local check / غير متاح في الفحص المحلي)"
    if args.csv:
        import pandas as pd
        from horoof.ml import data as dataio
        df = pd.read_csv(args.csv)
        rows = [{"source": "dataset", "goodreads_book_id": r.goodreads_book_id,
                 "image_url": r.image_url if isinstance(r.image_url, str) else "",
                 "isbn": dataio.clean_isbn10(r.isbn), "isbn13": dataio.clean_isbn13(r.isbn13)} for r in df.itertuples()]
        rep = covers.candidate_report(rows)
        rep.update(downloaded=None, passed_checks=None, missing=None, error=None, unchecked=None)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2)); return
        n, d, c = rep["books"], rep["dataset_books"], rep["with_candidate"]
        print(f"source: {args.csv} (candidates only)")
        print(f"books                       : {n}")
        print(f"with identifier-matched candidate: {c} / {d} dataset books = {rep['pct_with_candidate_of_dataset_books']}%")
        print(f"without any candidate       : {rep['without_candidate']} (no cover can ever be fetched for them)")
        print("candidate sources           :", rep["candidate_sources"])
        for k in ("downloaded", "passed verification", "missing", "error", "unchecked"):
            print(f"{k:28s}: {NA}")
        print("A candidate is only an identifier-matched address: it does not prove the file is online or shows the right cover.")
        return
    path = Path(config["DATABASE"])
    if not path.is_file():
        sys.exit(f"refused: database file not found: {path}")
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True); conn.row_factory = sqlite3.Row
    rep = covers.coverage_report(conn, config)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2)); return
    c, pb, pc, dn = rep["counts"], rep["pct_of_books"], rep["pct_of_candidates"], rep["denominators"]
    print("database  :", path.resolve()); print("cover dir :", Path(config["COVER_DIR"]).resolve())
    print(f"denominators: books={dn['of_books']}  dataset books={dn['of_dataset_books']}  with candidate={dn['of_candidates']}")
    print(f"{'bucket':34s}{'count':>8s}{'% of books':>12s}{'% of candidates':>18s}")
    rows = [("with identifier-matched candidate", "with_candidate"), ("downloaded (file on disk)", "downloaded"),
            ("passed automated checks", "passed_checks"), ("suspect (downloaded, not trusted)", "suspect"),
            ("checked, no cover at source", "missing"), ("error (undecided, retried later)", "error"),
            ("candidate, never checked", "unchecked"), ("dataset book, no candidate", "no_candidate"),
            ("not a dataset book", "not_dataset")]
    for label, k in rows:
        print(f"{label:34s}{c[k]:>8d}{str(pb.get(k)):>12s}{str(pc.get(k, '')):>18s}")
    print(f"{'NO trusted cover (books - passed)':34s}{rep['no_trusted_cover']:>8d}{str(pb['no_trusted_cover']):>12s}")
    print("suspect reasons:", rep["suspect_reasons"]); print("passed by source/identifier:", rep["passed_by_source"])
    if not rep["cover_cache_table"]:
        print("note: this database has no cover_cache table: nothing was ever checked")
    print(rep["note"])


def cmd_cover_job(args, config):
    """cover-job: one resumable job (plan, index, fetch, verify, decide, report). Never writes the application database."""
    from horoof.services import coverjob as cj
    root = Path(__file__).resolve().parent
    try:
        cj.check_paths(Path(args.work_dir), Path(args.books_db) if args.books_db else None, root)
        cfg = cj.JobConfig(work_dir=Path(args.work_dir), request_interval=args.interval, max_attempts=args.max_attempts,
                           ocr=not args.skip_ocr, mode=args.mode)
        manifest_out = args.manifest_out or str(Path(args.work_dir) / "cover_manifest.json")
        if args.action == "download-dumps":
            if not args.network:
                sys.exit("refused: download-dumps needs --network (about 9.7 GB for editions+authors; see docs)")
            dest = Path(args.work_dir) / "dumps"; dest.mkdir(parents=True, exist_ok=True)
            for name in args.dumps.split(","):
                url = cj.DUMP_URLS[name.strip()]
                print(name, cj.download_resumable(url, dest / url.rsplit("/", 1)[1], ua=f"Horoof-cover-job/1.0 ({args.contact})"))
            return
        if args.action == "status":
            led = cj.Ledger(Path(args.work_dir))
            try:
                print(cj.format_report(cj.phase_report(led, cfg)))
            finally:
                led.close()
            return
        books = None
        if args.books_csv:
            books = cj.load_books_csv(args.books_csv)
        elif args.books_db:
            books = cj.load_books_db_readonly(args.books_db)
        provider = None
        if args.network:
            if not args.contact:
                sys.exit("refused: --network needs --contact (e-mail or URL put in the User-Agent)")
            if args.mode == "images":
                provider = cj.HttpCoverProvider(cfg, args.contact)
        metadata = cj.load_covers_metadata(args.covers_metadata) if args.covers_metadata else None
        phases = cj.PHASES if args.action == "run" else (args.action,)
        res = cj.run_job(cfg, books, args.editions_dump, args.authors_dump, provider, metadata, phases,
                         max_seconds=args.max_minutes * 60 if args.max_minutes else None, manifest_out=manifest_out)
        if "report" in res:
            print(cj.format_report(res["report"]))
        fetch = res.get("fetch") or {}
        if args.mode == "images" and (res.get("interrupted") or fetch.get("stopped_by_budget") or fetch.get("pending_left")):
            print("NOT FINISHED: run the same command again to continue (completed work is never repeated).")
            sys.exit(2)
    except cj.JobError as exc:
        sys.exit(f"cover-job: {exc}")


def cmd_build(args, config):
    from horoof.services.models import ModelManager
    conn = _conn(config)
    bundle = ModelManager(config).rebuild(conn)
    print(f"model built: {len(bundle)} books, {bundle.meta['n_training_ratings']} ratings, "
          f"collab={bundle.meta['collab_enabled']}, clusters={bundle.meta['n_clusters']}")
    print("source:", bundle.meta["data_source"])


def cmd_evaluate(args, config):
    from horoof.ml.evaluate import run_evaluation, save_evaluation
    conn = _conn(config)
    res = run_evaluation(conn, config, ks=(5, 10), max_eval_users=args.max_users, seed=args.seed)
    path = save_evaluation(conn, res, config["ARTIFACT_DIR"])
    if res["warning"]:
        print("WARNING:", res["warning"])
    for k, methods in res["ranking"].items():
        print(f"\n{k}   precision recall  ndcg   map    coverage diversity")
        for m, v in methods.items():
            print(f"  {m:14s} {v['precision']:.3f}    {v['recall']:.3f}   {v['ndcg']:.3f}  {v['map']:.3f}  "
                  f"{v['coverage']:.3f}    {v['diversity'] or 0:.3f}")
    print("\nrating prediction:", {m: round(v["rmse"], 3) for m, v in res["rating_prediction"].items()}, "(RMSE)")
    print("saved:", path)


def _create_user(conn, username, email, display, password, admin):
    from horoof.services import users
    try:
        return users.create_user(conn, username, email, display, password, is_admin=admin)
    except sqlite3.IntegrityError:
        sys.exit(f"username or email already exists: {username} / {email}")


def cmd_createadmin(args, config):
    from horoof.services import users
    conn = _conn(config)
    password = os.environ.get("HOROOF_ADMIN_PASSWORD") or getpass.getpass("Admin password: ")
    problems = users.validate_password(password, args.username)
    if problems:
        sys.exit("weak password: " + " ".join(problems))
    _create_user(conn, args.username, args.email.lower(), args.display_name or args.username, password, True)
    print(f"admin '{args.username}' created.")


def cmd_seed_demo(args, config):
    """A demo reader with a few ratings so that the profile page and personalised results can be shown."""
    conn = _conn(config)
    if not conn.execute("SELECT 1 FROM books LIMIT 1").fetchone():
        sys.exit("no books yet: run `python manage.py setup` first")
    password = secrets.token_urlsafe(9) + "7a"
    uid = _create_user(conn, "demo_reader", "demo@horoof.local", "قارئ تجريبي", password, False)
    picks = conn.execute("SELECT id FROM books ORDER BY ratings_count DESC LIMIT 12").fetchall()
    for i, r in enumerate(picks):
        conn.execute("INSERT INTO ratings(user_id, book_id, rating) VALUES (?,?,?)", (uid, r["id"], 5 - (i % 3)))
    for r in picks[:3]:
        conn.execute("INSERT INTO favorites(user_id, book_id) VALUES (?,?)", (uid, r["id"]))
    for r in picks[:5]:
        conn.execute("INSERT INTO reading_history(user_id, book_id, status, finished_at) VALUES (?,?, 'read', datetime('now'))",
                     (uid, r["id"]))
    conn.commit()
    db.set_setting(conn, "model_stale", "1")
    print("demo account created (sample activity, not real user data)")
    print("  username: demo_reader")
    print("  password:", password, " <- shown once, store it now")


def cmd_setup(args, config):
    khater_dir = ROOT / "data" / "khater"
    khater_db = ROOT / "instance" / "khater" / "horoof.db"

    if (khater_dir / "books.csv").exists():
        os.environ["HOROOF_DATA_MODE"] = "auto"
        if khater_db.exists():
            os.environ.setdefault("HOROOF_DB", str(khater_db))
        config = default_config()
        data_dir = khater_dir
    else:
        data_dir = resolve_data_dir()

    cmd_initdb(args, config)

    if config["DATA_MODE"] == "real" and not ((data_dir / "books.csv").exists() and not data_dir.name == "sample"):
        sys.exit("HOROOF_DATA_MODE=real but no real dataset was found: run `python manage.py download` first "
                 "(the synthetic sample is never used as a fallback in real mode).")
    if config["DATA_MODE"] == "demo":
        data_dir = ROOT / "data" / "sample"
    if not (data_dir / "books.csv").exists():
        print("no dataset found: generating the labelled SYNTHETIC sample")
        from horoof import sample_data
        sample_data.generate(ROOT / "data" / "sample")
        data_dir = ROOT / "data" / "sample"

    args.data_dir, args.min_rating = str(data_dir), 0
    cmd_ingest(args, config)
    cmd_build(args, config)
    print("\nsetup complete. Next: python manage.py createadmin --username admin --email you@example.com ; python manage.py run")


def cmd_run(args, config):
    from horoof import create_app
    app = create_app()
    app.run(host=args.host, port=args.port, debug=False)


def main(argv=None):
    config = default_config()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("setup").set_defaults(func=cmd_setup)
    d = sub.add_parser("download")
    d.add_argument("--source", help="existing local copy/clone of goodbooks-10k to copy from instead of downloading")
    d.set_defaults(func=cmd_download)
    s = sub.add_parser("sample"); s.add_argument("--users", type=int, default=500); s.add_argument("--seed", type=int, default=42)
    s.set_defaults(func=cmd_sample)
    sub.add_parser("initdb").set_defaults(func=cmd_initdb)
    i = sub.add_parser("ingest"); i.add_argument("--data-dir"); i.add_argument("--min-rating", type=int, default=0,
        help="drop dataset ratings below this value (default 0 = keep all)"); i.set_defaults(func=cmd_ingest)
    b = sub.add_parser("backfill-isbn", help="fill ISBN columns of already imported real books (no re-import)")
    b.add_argument("--data-dir"); b.set_defaults(func=cmd_backfill_isbn)
    v = sub.add_parser("verify-covers", help="fetch+validate covers from their identifier-matched sources (needs internet)")
    v.add_argument("--limit", type=int, default=200, help="books to check in this run (default 200); rerun to continue")
    v.add_argument("--sleep", type=float, default=0.3, help="seconds to wait between books (default 0.3)")
    v.add_argument("--recheck-missing", action="store_true", help="also re-check books previously recorded as having no cover (errors are always retried)")
    v.add_argument("--report", action="store_true", help="only print the counts; no network access")
    v.set_defaults(func=cmd_verify_covers)
    cr = sub.add_parser("cover-report", help="read-only cover coverage report (no network, no writes)")
    cr.add_argument("--csv", help="books.csv: report identifier-matched candidates only (no database needed)")
    cr.add_argument("--json", action="store_true", help="machine-readable output")
    cr.set_defaults(func=cmd_cover_report)
    cj_ = sub.add_parser("cover-job", help="resumable cover job: run | plan | index | fetch | verify | decide | report | status | download-dumps")
    cj_.add_argument("action", choices=["run", "plan", "index", "metadata", "fetch", "verify", "decide", "report", "export", "status", "download-dumps"])
    cj_.add_argument("--mode", choices=["record", "images"], default="record",
                     help="record (default): covers are shown from Open Library by cover id, nothing is downloaded or checked by OCR/eye; "
                          "images: also download and check the pictures (needs --network)")
    cj_.add_argument("--manifest-out", help="where `export` writes the cover manifest (default: <work-dir>/cover_manifest.json); "
                                            "copy it to HOROOF_COVER_MANIFEST to publish")
    cj_.add_argument("--work-dir", required=True, help="ledger + images + review/ (never inside instance/)")
    src = cj_.add_mutually_exclusive_group()
    src.add_argument("--books-csv", help="Goodbooks books.csv"); src.add_argument("--books-db", help="a COPY of the database, opened read-only")
    cj_.add_argument("--editions-dump"); cj_.add_argument("--authors-dump"); cj_.add_argument("--covers-metadata")
    cj_.add_argument("--network", action="store_true", help="allow downloads (images by cover id / dumps); off by default")
    cj_.add_argument("--contact", help="e-mail or URL for the User-Agent (required with --network)")
    cj_.add_argument("--interval", type=float, default=1.0, help="minimum seconds between image requests")
    cj_.add_argument("--max-attempts", type=int, default=5); cj_.add_argument("--max-minutes", type=float)
    cj_.add_argument("--skip-ocr", action="store_true")
    cj_.add_argument("--dumps", default="editions,authors,covers_metadata", help="for download-dumps")
    cj_.set_defaults(func=cmd_cover_job)
    sub.add_parser("build").set_defaults(func=cmd_build)
    e = sub.add_parser("evaluate"); e.add_argument("--max-users", type=int, default=2000); e.add_argument("--seed", type=int, default=42)
    e.set_defaults(func=cmd_evaluate)
    a = sub.add_parser("createadmin"); a.add_argument("--username", required=True); a.add_argument("--email", required=True)
    a.add_argument("--display-name"); a.set_defaults(func=cmd_createadmin)
    sub.add_parser("seed-demo").set_defaults(func=cmd_seed_demo)
    r = sub.add_parser("run"); r.add_argument("--host", default="127.0.0.1"); r.add_argument("--port", type=int, default=5000)
    r.set_defaults(func=cmd_run)
    args = p.parse_args(argv)
    args.func(args, config)


if __name__ == "__main__":
    main()