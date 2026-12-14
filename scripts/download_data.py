"""Download the real Goodbooks-10k files (run this on YOUR machine, it needs internet access).

    python scripts/download_data.py            # saves books.csv, ratings.csv, book_tags.csv, tags.csv into data/raw
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

REPO = "https://github.com/zygmuntz/goodbooks-10k.git"

BASE = "https://raw.githubusercontent.com/zygmuntz/goodbooks-10k/master/"
FILES = ["books.csv", "ratings.csv", "book_tags.csv", "tags.csv"]


def _via_http(dest: Path) -> None:
    for name in FILES:
        target = dest / name
        print(f"downloading {name} ...", flush=True)
        try:
            urllib.request.urlretrieve(BASE + name, target)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        print(f"  -> {target} ({target.stat().st_size / 1e6:.1f} MB)")


def _via_git(dest: Path) -> None:
    """Fallback when raw.githubusercontent.com is unreachable but git over HTTPS works."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**__import__("os").environ, "GIT_LFS_SKIP_SMUDGE": "1"}
        subprocess.run(["git", "clone", "--depth", "1", REPO, tmp + "/repo"], check=True, env=env)
        commit = subprocess.run(["git", "-C", tmp + "/repo", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        for name in FILES:
            shutil.copy(Path(tmp) / "repo" / name, dest / name)
            print(f"  -> {dest / name}")
        print("git commit:", commit)


def download(dest: Path, source_dir: Path | None = None) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        if source_dir is not None:  # an existing local clone / extracted copy
            for name in FILES:
                shutil.copy(Path(source_dir) / name, dest / name)
        else:
            try:
                _via_http(dest)
            except Exception as exc:
                print(f"HTTP download failed ({exc}); trying git clone ...", flush=True)
                _via_git(dest)
    except Exception as exc:
        sys.exit(f"Could not obtain the dataset: {exc}\nDownload the four files manually from "
                 f"https://github.com/zygmuntz/goodbooks-10k and put them in {dest}")
    (dest / "data_source.json").write_text('{"kind": "dataset", "name": "Goodbooks-10k (Goodreads)"}', encoding="utf-8")
    print("Done. Real data is in", dest)


if __name__ == "__main__":
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    download(Path(__file__).resolve().parents[1] / "data" / "raw", src)
