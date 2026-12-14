"""scripts/render_start.sh must only ever use the fixed demo area /tmp/horoof, whatever HOROOF_* the caller's shell holds.
The test points those variables at a throw-away tree that LOOKS like the real data (instance/real/horoof.db, artifacts/real, ...),
runs the script with a stand-in `gunicorn` (the real package is not installed here and nothing is downloaded), and checks that the
look-alike tree is byte-for-byte untouched while the app was configured for /tmp/horoof.  The real database is never opened.
NOTE: it recreates /tmp/horoof (the disposable demo area) before and after."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "render_start.sh"
DEMO = Path("/tmp/horoof")

STUB = '''#!/usr/bin/env python3
import json, os, sys
sys.path.insert(0, os.getcwd())
from horoof import create_app
app = create_app()
c = app.config
print("STUBREPORT " + json.dumps({
    "args": sys.argv[1:],
    "env": {k: v for k, v in os.environ.items() if k.startswith("HOROOF_") and k != "HOROOF_SECRET_KEY"},
    "cfg": {k: str(c[k]) for k in ("DATABASE", "INSTANCE_DIR", "ARTIFACT_DIR", "LOG_DIR", "COVER_DIR", "COVER_MANIFEST", "DATA_MODE", "COVER_MODE")}}), flush=True)
'''


def tree_state(root: Path):
    out = {}
    for p in sorted(root.rglob("*")):
        out[str(p.relative_to(root))] = (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir")
    return out


@unittest.skipUnless(shutil.which("bash") and Path("/tmp").resolve() == Path("/tmp"), "needs bash and a real /tmp (Linux)")
class RenderStartIsolation(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(DEMO, ignore_errors=True); self.addCleanup(shutil.rmtree, DEMO, True)
        self.tmp = Path(tempfile.mkdtemp(prefix="horoof_rs_")); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"; self.bin.mkdir()
        (self.bin / "gunicorn").write_text(STUB); (self.bin / "gunicorn").chmod(0o755)
        # a look-alike of the real data (NOT a real database: sentinel bytes only)
        self.fake = self.tmp / "fake_project"
        for rel in ("instance/real/horoof.db", "instance/real/horoof.db-wal", "instance/real/horoof.db-shm", "instance/horoof.db",
                    "artifacts/real/model_bundle.joblib", "artifacts/real/model_meta.json", "data/raw/books.csv", "logs/app.log"):
            f = self.fake / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(("SENTINEL " + rel).encode())
        self.before = tree_state(self.fake)

    def hostile_env(self):
        f = self.fake
        return {"HOROOF_DB": str(f / "instance/real/horoof.db"), "HOROOF_INSTANCE_DIR": str(f / "instance/real"),
                "HOROOF_ARTIFACT_DIR": str(f / "artifacts/real"), "HOROOF_LOG_DIR": str(f / "logs"), "HOROOF_DATA_DIR": str(f / "data/raw"),
                "HOROOF_DATA_MODE": "real", "HOROOF_COVER_DIR": str(f / "instance/real/covers"),
                "HOROOF_COVER_MANIFEST": str(f / "instance/real/m.json"), "HOROOF_ADMIN_PASSWORD": "x", "HOROOF_MIN_RATING": "9"}

    def run_script(self, extra=None, hostile=True):
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOROOF_")}
        env.update(PATH=f"{self.bin}:{env['PATH']}", PORT="18766", HOROOF_SECRET_KEY="test-only")
        if hostile:
            env.update(self.hostile_env())
        env.update(extra or {})
        return subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env, cwd=str(self.tmp), timeout=300)

    @staticmethod
    def report(r):
        line = [l for l in r.stdout.splitlines() if l.startswith("STUBREPORT ")]
        assert line, (r.returncode, r.stdout[-800:], r.stderr[-800:])
        return json.loads(line[-1][len("STUBREPORT "):])

    def test_hostile_environment_cannot_redirect_the_demo_to_real_looking_paths(self):
        r = self.run_script(); self.assertEqual(r.returncode, 0, r.stderr[-800:] + r.stdout[-800:])
        rep = self.report(r)
        self.assertEqual(rep["cfg"]["DATABASE"], "/tmp/horoof/instance/horoof_demo.db")
        self.assertEqual(rep["cfg"]["INSTANCE_DIR"], "/tmp/horoof/instance")
        self.assertEqual(rep["cfg"]["ARTIFACT_DIR"], "/tmp/horoof/artifacts")
        self.assertEqual(rep["cfg"]["LOG_DIR"], "/tmp/horoof/logs")
        self.assertTrue(rep["cfg"]["COVER_DIR"].startswith("/tmp/horoof/") and rep["cfg"]["COVER_MANIFEST"].startswith("/tmp/horoof/"), rep["cfg"])
        self.assertEqual(rep["cfg"]["DATA_MODE"], "demo")
        for k, v in rep["env"].items():                                  # nothing the app can see points outside the demo area
            if k not in ("HOROOF_COVER_MODE",):
                self.assertTrue(v == "demo" or v.startswith("/tmp/horoof"), (k, v))
        for gone in ("HOROOF_ADMIN_PASSWORD", "HOROOF_MIN_RATING", "HOROOF_DATA_DIR"):
            self.assertNotIn(gone, rep["env"])
        self.assertEqual(rep["args"][:6], ["--workers", "1", "--threads", "4", "--timeout", "120"]); self.assertIn("0.0.0.0:18766", rep["args"])
        self.assertTrue(Path("/tmp/horoof/instance/horoof_demo.db").stat().st_size > 0)       # the demo DB was built
        self.assertEqual(tree_state(self.fake), self.before)             # look-alike tree: no write, no new file (no -wal/-shm/migration), same mtimes

    def test_demo_database_is_built_from_the_labelled_sample_only(self):
        r = self.run_script(); self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertIn("SYNTHETIC sample", r.stdout)
        self.assertNotIn("data/raw", r.stdout)

    def test_second_start_reuses_the_demo_database(self):
        self.run_script(); st = Path("/tmp/horoof/instance/horoof_demo.db").stat().st_mtime_ns
        r = self.run_script(); self.assertEqual(r.returncode, 0)
        self.assertNotIn("ingested", r.stdout + r.stderr)
        self.assertEqual(self.report(r)["cfg"]["DATABASE"], "/tmp/horoof/instance/horoof_demo.db")

    def test_render_provided_settings_still_pass_through(self):
        r = self.run_script(extra={"HOROOF_COVER_MODE": "off", "HOROOF_HTTPS": "1"}, hostile=False)
        rep = self.report(r); self.assertEqual(rep["cfg"]["COVER_MODE"], "off"); self.assertEqual(rep["env"]["HOROOF_HTTPS"], "1")

    def test_symlinked_demo_paths_are_refused_and_the_target_is_untouched(self):
        decoy = self.fake / "instance/real/horoof.db"
        (DEMO / "instance").mkdir(parents=True); os.symlink(decoy, DEMO / "instance/horoof_demo.db")
        r = self.run_script()
        self.assertNotEqual(r.returncode, 0); self.assertIn("refused", r.stderr); self.assertNotIn("STUBREPORT", r.stdout)
        self.assertEqual(tree_state(self.fake), self.before)
        shutil.rmtree(DEMO); os.symlink(self.fake / "instance", DEMO)                       # the whole area redirected
        r = self.run_script(); self.assertNotEqual(r.returncode, 0); self.assertIn("refused", r.stderr)
        self.assertEqual(tree_state(self.fake), self.before)
        os.unlink(DEMO)

    def test_script_text_has_no_inherited_path_defaults(self):
        text = SCRIPT.read_text(encoding="utf-8")
        for var in ("HOROOF_DB", "HOROOF_INSTANCE_DIR", "HOROOF_ARTIFACT_DIR", "HOROOF_LOG_DIR"):
            self.assertNotIn("${" + var, text)                           # no `${VAR:-default}` that would honour the caller's value


if __name__ == "__main__":
    unittest.main()
