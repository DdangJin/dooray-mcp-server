"""The README tool table must be the one generated from the registry."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _generator():
    spec = importlib.util.spec_from_file_location("gen_tools_table", ROOT / "scripts" / "gen_tools_table.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_readme_tool_table_is_current():
    gen = _generator()
    readme = (ROOT / "README.md").read_text()
    start, end = readme.index(gen.START), readme.index(gen.END) + len(gen.END)
    assert readme[start:end] == gen.block(), "run: uv run python scripts/gen_tools_table.py --write"
