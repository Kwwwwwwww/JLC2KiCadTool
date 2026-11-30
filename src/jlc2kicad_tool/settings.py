"""Tool root, KiCad runtime and process environment. Nothing here depends on a particular project."""
from __future__ import annotations

import json
import os
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_KICAD_VERSION = "10.0.6"


def workspace_config() -> dict:
    return json.loads((TOOL_ROOT / "config" / "workspace.json").read_text(encoding="utf-8"))


def runtime_root() -> Path:
    explicit = os.environ.get("JLC2KICAD_RUNTIME")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (TOOL_ROOT / workspace_config()["kicad"]["runtime_root"]).resolve()


def default_kicad_cli() -> Path:
    return runtime_root() / "bin" / "kicad-cli.exe"


def configure_environment(kicad_cli: Path) -> None:
    """Point the conversion engine at this tool's config and at the single KiCad runtime.

    The engine resolves its workspace (config/workspace.json, acceptance policy) and runtime
    paths at import time, so call this before importing ``jlc2kicad_tool.native.backend``.
    """
    os.environ["JLC_WORKSPACE_ROOT"] = str(TOOL_ROOT)
    os.environ["JLC_KICAD_RUNTIME_ROOT"] = str(kicad_cli.parent.parent)
    os.environ["KICAD_CLI"] = str(kicad_cli)
    # The engine's own ERC step uses KICAD_ERC_CLI first: the same binary as import.
    os.environ["KICAD_ERC_CLI"] = str(kicad_cli)
    # Legacy per-project supplements are not used; source evidence comes from 源DRC/source_drc.json.
    os.environ.pop("JLC_DRC_ACCEPTANCE_POLICY", None)
