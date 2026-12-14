"""Static scan of every user-visible message in the code base (used by tests/test_i18n.py and to build the catalog).

* messages(): every msgid passed to _()/t()/N_()/T() in templates, Python and JavaScript
* leaks(): Arabic text that reaches the page WITHOUT going through a translation call
"""
import ast
import re
from pathlib import Path

from jinja2 import Environment, nodes

ROOT = Path(__file__).resolve().parent.parent / "horoof"
AR = re.compile(r"[ء-ي٠-٩]")          # letters and Arabic-Indic digits
JS_CALL = re.compile(r'\bT\(("(?:[^"\\]|\\.)*")')
PY_FILES = [p for p in sorted(ROOT.rglob("*.py")) if "__pycache__" not in p.parts]
# data tables / algorithm vocabularies: Arabic here is dataset or keyword data, not interface text
PY_DATA = {"sample_data.py", "ml/goals.py", "ml/genres.py", "ml/textutil.py", "services/ingest.py", "services/khater.py", "services/khater_classes.py", "translations_en.py", "i18n.py"}
_jinja = Environment(extensions=[])


def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _py_rel(p):
    return p.relative_to(ROOT).as_posix()


def _py_messages(path, found, leaks):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    wrapped = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("t", "N_") and node.args:
            s = _const_str(node.args[0])
            if s is not None:
                found.add(s); wrapped.add(id(node.args[0]))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and _const_str(first.value) is not None:
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        s = _const_str(node)
        if s and AR.search(s) and id(node) not in wrapped and id(node) not in docstrings:
            leaks.append(f"{_py_rel(path)}:{node.lineno}: {s[:60]}")
        if isinstance(node, ast.JoinedStr):                          # f-strings can never be translated
            for part in node.values:
                s = _const_str(part)
                if s and AR.search(s):
                    leaks.append(f"{_py_rel(path)}:{node.lineno}: f-string {s[:50]}")


def _jinja_messages(path, found, leaks):
    src = path.read_text(encoding="utf-8")
    tree = _jinja.parse(src)
    inside = set()
    for call in tree.find_all(nodes.Call):
        if isinstance(call.node, nodes.Name) and call.node.name == "_" and call.args and isinstance(call.args[0], nodes.Const):
            found.add(call.args[0].value); inside.add(id(call.args[0]))
    rel = path.relative_to(ROOT).as_posix()
    for node in tree.find_all(nodes.TemplateData):
        if AR.search(node.data):
            leaks.append(f"{rel}:{node.lineno}: text {' '.join(node.data.split())[:60]}")
    for node in tree.find_all(nodes.Const):
        if isinstance(node.value, str) and AR.search(node.value) and id(node) not in inside:
            leaks.append(f"{rel}:{node.lineno}: literal {node.value[:60]}")


def messages(with_leaks=False):
    found, leaks = set(), []
    for p in PY_FILES:
        if _py_rel(p) in PY_DATA or "ml/" in _py_rel(p) and _py_rel(p) not in ("ml/explain.py", "ml/hybrid.py"):
            continue
        _py_messages(p, found, leaks)
    for p in sorted((ROOT / "templates").rglob("*.html")):
        _jinja_messages(p, found, leaks)
    js = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
    import json
    for m in JS_CALL.findall(js):
        found.add(json.loads(m))
    stripped = re.sub(r"/\*.*?\*/|//[^\n]*", "", JS_CALL.sub("", js), flags=re.S)
    for i, line in enumerate(stripped.splitlines(), 1):
        if AR.search(line):
            leaks.append(f"static/js/app.js: untranslated literal {line.strip()[:60]}")
    return (found, leaks) if with_leaks else found


def import_time_calls():
    """t() calls that run at import time (module/class level) would freeze the Arabic text: they must use N_()."""
    bad = []
    for p in PY_FILES:
        tree = ast.parse(p.read_text(encoding="utf-8"))
        def walk(node, in_func):
            for ch in ast.iter_child_nodes(node):
                f = in_func or isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
                if isinstance(ch, ast.Call) and isinstance(ch.func, ast.Name) and ch.func.id == "t" and not in_func:
                    bad.append(f"{_py_rel(p)}:{ch.lineno}")
                walk(ch, f)
        walk(tree, False)
    return bad
