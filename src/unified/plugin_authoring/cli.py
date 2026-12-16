"""Run the plugin-authoring tools from a terminal, so an IDE agent can call
them the way it runs pytest: ``python -m unified.plugin_authoring.cli <tool> '<json>'``.

No server and no transport -- it builds the same handlers the chat runtime
does and runs one of them. Tools that only touch files work as-is; tools
that need the hub report an error. Run from the plugin's folder.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from . import TOOLS_DIR, dispatch
from .evidence_ledger import EvidenceLedger, parse_sources_md

_OUTPUT_ROOT_ENV = "NUCORE_PLUGIN_OUTPUT_ROOT"
_GENERATION_INPUTS = "generation_inputs.json"
_SOURCES = "sources.md"


class _OfflineInterface:
    """Stands in for the hub: the post-write hooks succeed, everything else
    fails with a message the agent can act on."""

    async def refresh_eisy_ai_permissions(self) -> dict[str, Any]:
        return {}

    async def notify_plugin_files_changed(self, paths: list[str]) -> dict[str, Any]:
        return {}

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"'{name}' needs a connected hub, which the CLI does not have")


def _load_specs() -> dict[str, dict[str, Any]]:
    specs = {}
    for path in sorted(TOOLS_DIR.glob("tool_*.json")):
        spec = json.loads(path.read_text(encoding="utf-8"))
        specs[spec["name"]] = spec
    return specs


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_args(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if raw == "-":
        raw = sys.stdin.read()
    elif raw.startswith("@"):
        raw = Path(raw[1:]).read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("tool arguments must be a JSON object")
    return parsed


def _first_sentence(text: str, limit: int = 140) -> str:
    head = re.split(r"(?<!e\.g)(?<!i\.e)\.\s", text.strip(), maxsplit=1)[0].rstrip(".")
    return head if len(head) <= limit else head[: limit - 3].rstrip() + "..."


def _seed_ledger(plugin_dir: Path) -> EvidenceLedger:
    ledger = EvidenceLedger()
    sources_path = plugin_dir / _SOURCES
    if sources_path.is_file():
        ledger.sources = parse_sources_md(sources_path.read_text(encoding="utf-8"))
    return ledger


def _build_handlers(plugin_dir: Path, output_root: Path) -> dict[str, Any]:
    return dispatch.build_tool_handlers(
        ledger=_seed_ledger(plugin_dir),
        search_engine=None,
        search_engine_api_key=None,
        secret_values=[],
        plugin_output_root=str(output_root),
        get_user_id=None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m unified.plugin_authoring.cli",
        description="Run a NuCore plugin-authoring tool. Arguments are a JSON object, @file, or - for stdin.",
    )
    parser.add_argument("tool", nargs="?", help="tool name (see --list)")
    parser.add_argument("args", nargs="?", help="JSON object, @file or - (stdin)")
    parser.add_argument("--list", action="store_true", help="list the tools")
    parser.add_argument("--describe", metavar="TOOL", help="print a tool's description and argument schema")
    parser.add_argument("--plugin-dir", default=".", help="the plugin folder (default: current directory)")
    parser.add_argument(
        "--output-root",
        help=f"folder holding developer_config.json and the plugin folders (default: ${_OUTPUT_ROOT_ENV}, "
        "else the plugin folder's parent)",
    )
    parser.add_argument(
        "--from-inputs",
        action="store_true",
        help=f"start from the plugin's {_GENERATION_INPUTS} and overlay the given arguments on top",
    )
    parsed = parser.parse_args(argv)

    plugin_dir = Path(parsed.plugin_dir).resolve()
    output_root = Path(parsed.output_root or os.environ.get(_OUTPUT_ROOT_ENV) or plugin_dir.parent).resolve()
    specs = _load_specs()
    handlers = _build_handlers(plugin_dir, output_root)
    available = sorted(name for name in specs if name in handlers)

    if parsed.list:
        for name in available:
            print(f"{name}: {_first_sentence(specs[name]['description'])}")
        return 0
    if parsed.describe:
        spec = specs.get(parsed.describe)
        if spec is None:
            print(f"unknown tool '{parsed.describe}'", file=sys.stderr)
            return 2
        print(spec["description"])
        print(json.dumps(spec["input_schema"], indent=2))
        return 0
    if not parsed.tool:
        parser.print_usage(sys.stderr)
        return 2
    if parsed.tool not in available:
        print(f"unknown tool '{parsed.tool}' (see --list)", file=sys.stderr)
        return 2

    try:
        args = _read_args(parsed.args)
        if parsed.from_inputs:
            args = _deep_merge(json.loads((plugin_dir / _GENERATION_INPUTS).read_text(encoding="utf-8")), args)
        if "location" in specs[parsed.tool]["input_schema"].get("properties", {}) and "location" not in args:
            args["location"] = plugin_dir.relative_to(output_root).as_posix()
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    result = asyncio.run(
        dispatch.execute_tool(parsed.tool, args, nucore_interface=_OfflineInterface(), tool_handlers=handlers)
    )
    print(json.dumps(result, indent=2, default=str))
    return 1 if isinstance(result, dict) and "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
