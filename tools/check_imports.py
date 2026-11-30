"""Resolve internal imports, including function-local ones. --with-step loads the CAD adapter."""
import argparse
import ast
import importlib
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
from jlc2kicad_tool.settings import configure_environment  # noqa: E402
configure_environment(Path("offline/bin/kicad-cli.exe"))

parser = argparse.ArgumentParser()
parser.add_argument("--with-step", action="store_true", help="also load the optional Open CASCADE runtime")
args = parser.parse_args()
cad = "jlc2kicad_tool.conversion.models3d.cad_adapter"
problems = []
for path in sorted((SRC / "jlc2kicad_tool").rglob("*.py")):
    module = ".".join(path.relative_to(SRC).with_suffix("").parts)
    package = module if path.name == "__init__.py" else module.rsplit(".", 1)[0]
    if path.name == "__init__.py":
        module = module.rsplit(".", 1)[0]
    tree = ast.parse(path.read_text(encoding="utf8"))
    if module == cad and not args.with_step:
        continue
    try:
        importlib.import_module(module)
    except Exception as exc:
        problems.append(f"{module}: import failed: {exc!r}")
        continue
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level == 0 and not (node.module or "").startswith("jlc2kicad_tool"):
            continue
        target = importlib.util.resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
        if target == cad and not args.with_step:
            if importlib.util.find_spec(target) is None:
                problems.append(f"{module}:{node.lineno}: missing optional adapter {target}")
            continue
        try:
            mod = importlib.import_module(target)
        except Exception as exc:
            problems.append(f"{module}:{node.lineno}: cannot import {target}: {exc!r}")
            continue
        for alias in node.names:
            if alias.name != "*" and not hasattr(mod, alias.name):
                try:
                    importlib.import_module(f"{target}.{alias.name}")
                except Exception:
                    problems.append(f"{module}:{node.lineno}: {target} has no {alias.name}")
print("\n".join(problems) or ("all imports resolve" if args.with_step else "core imports resolve"))
raise SystemExit(1 if problems else 0)
