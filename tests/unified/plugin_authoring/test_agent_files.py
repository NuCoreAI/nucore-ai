"""Agent-instruction files written into a generated plugin (agent_files.py),
how scaffold/regenerate keep them current, and the CLI an IDE agent uses to
call the authoring tools. Builds real plugins through generate_plugin_scaffold,
local disk only -- same posture as test_boilerplate.py."""

from __future__ import annotations

import asyncio
import json

import pytest

from unified.plugin_authoring import agent_files, cli, developer_config
from unified.plugin_authoring.evidence_ledger import EvidenceLedger, render_sources_md
from unified.plugin_authoring.handlers.boilerplate import regenerate_plugin_boilerplate
from unified.plugin_authoring.handlers.scaffold import generate_plugin_scaffold
from unified.plugin_authoring.prompt import prompt_builder

WIRE_PROFILE = {
    "editors": [{"id": "ED_ONOFF", "ranges": [{"uom": "25", "subset": "0,1"}]}],
    "nodedefs": [
        {
            "id": "switch",
            "name": "Switch",
            "properties": [{"id": "ST", "name": "Status", "editor": "ED_ONOFF"}],
            "cmds": {"sends": [], "accepts": [{"id": "DON"}]},
            "links": {"ctl": [], "rsp": []},
        },
        {
            "id": "controller",
            "name": "Controller",
            "properties": [],
            "cmds": {"sends": [], "accepts": []},
            "links": {"ctl": [], "rsp": []},
        },
    ],
    "linkdefs": [],
}

ALL_AGENT_FILES = [*agent_files.AGENT_INSTRUCTION_PATHS, agent_files.GUIDE_PATH]


class _FakeNuCoreInterface:
    async def refresh_eisy_ai_permissions(self):
        return {"successful": True}

    async def notify_plugin_files_changed(self, paths):
        return {"successful": True}


def _ledger_with_evidence() -> EvidenceLedger:
    ledger = EvidenceLedger()
    ledger.record_source(tier="github", url="https://github.com/example/repo", title="example/repo", license="MIT", license_ok=True)
    return ledger


def _args(**overrides):
    args = {
        "location": "acme_pool",
        "profile": WIRE_PROFILE,
        "server_entry": {"name": "AcmePool", "desc": "Acme pool controller"},
        "override_bodies": {"start": 'def start(self):\n    LOGGER.info("custom start")\n'},
        "readme_body": "This plugin integrates with the Acme Pool API.",
        "tests": {},
        "iteration_note": "Initial generation.",
    }
    args.update(overrides)
    return args


async def _generate(tmp_path, **overrides):
    developer_config.write_developer_config(str(tmp_path), email="dev@example.com", name="Dev Name")
    return await generate_plugin_scaffold(
        _FakeNuCoreInterface(), _args(**overrides), ledger=_ledger_with_evidence(), secret_values=[], plugin_output_root=str(tmp_path)
    )


# --- renderer ---------------------------------------------------------------


def test_every_agent_file_carries_the_same_instructions():
    files = agent_files.render_agent_files("AcmePool")
    bodies = {path: files[path] for path in agent_files.AGENT_INSTRUCTION_PATHS}
    for path, body in bodies.items():
        assert agent_files.OWNERSHIP_MARKER in body, path
        assert "# AcmePool: agent instructions" in body, path
        assert agent_files.GUIDE_PATH in body, path
    assert bodies["AGENTS.md"] == bodies["CLAUDE.md"] == bodies["GEMINI.md"] == bodies[".github/copilot-instructions.md"]


def test_cursor_rule_is_always_applied_and_starts_with_frontmatter():
    cursor = agent_files.render_agent_files("AcmePool")[".cursor/rules/nucore.mdc"]
    assert cursor.startswith("---\n")
    assert "alwaysApply: true" in cursor.split("---")[1]


def test_instruction_json_examples_render_with_single_braces():
    text = agent_files.render_instructions("AcmePool")
    assert '{"override_bodies":' in text
    assert "'{\"profile\": {...}}'" in text
    assert "{{" not in text


def test_guide_is_extracted_from_the_prompt_without_chat_only_content():
    guide = agent_files.build_agent_guide()
    assert "validate_profile" in guide
    assert "Picking the right persistent-data bucket" in guide
    assert "Every `node_classes` entry needs a class variable `id`" in guide
    assert "list_installed_plugins" not in guide  # hub-only "test an installed plugin" bullet
    assert "Mobile alerts" not in guide
    assert "agent-guide:" not in guide
    assert not any(line.startswith("   - ") for line in guide.splitlines()), "persistence block not dedented"


def test_guide_documents_property_hide():
    guide = agent_files.build_agent_guide()
    assert '`"hide": true`' in guide
    assert "Never hide a nodedef's `ST` property" in guide


def test_chat_prompt_is_unchanged_by_the_guide_markers():
    template = (agent_files._PROMPT_PATH).read_text(encoding="utf-8")
    assert "agent-guide:start" in template
    stripped = prompt_builder._AGENT_GUIDE_MARKER.sub("", template)
    assert "agent-guide" not in stripped
    assert stripped.count("\n") == template.count("\n") - 4


# --- scaffold ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_scaffold_writes_every_agent_file(tmp_path):
    result = await _generate(tmp_path)
    assert "error" not in result
    plugin_dir = tmp_path / "acme_pool"
    for rel in ALL_AGENT_FILES:
        assert (plugin_dir / rel).is_file(), rel
        assert rel in result["files_written"]
    assert "# AcmePool: agent instructions" in (plugin_dir / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_scaffold_never_overwrites_a_developer_owned_agent_file(tmp_path):
    plugin_dir = tmp_path / "acme_pool"
    plugin_dir.mkdir()
    (plugin_dir / "AGENTS.md").write_text("my own rules\n", encoding="utf-8")

    result = await _generate(tmp_path)

    assert "error" not in result
    assert (plugin_dir / "AGENTS.md").read_text(encoding="utf-8") == "my own rules\n"
    assert result["agent_files_skipped"] == ["AGENTS.md"]
    assert "AGENTS.md" not in result["files_written"]
    assert (plugin_dir / "CLAUDE.md").is_file()


# --- regenerate_plugin_boilerplate -------------------------------------------


@pytest.mark.asyncio
async def test_regenerate_backfills_agent_files_on_an_existing_plugin(tmp_path):
    await _generate(tmp_path)
    plugin_dir = tmp_path / "acme_pool"
    for rel in ALL_AGENT_FILES:  # a plugin generated before this feature existed
        (plugin_dir / rel).unlink()

    result = await regenerate_plugin_boilerplate(_FakeNuCoreInterface(), {"location": "acme_pool"}, plugin_output_root=str(tmp_path))

    assert sorted(result["agent_files_regenerated"]) == sorted(ALL_AGENT_FILES)
    assert result["regenerated"] == []
    for rel in ALL_AGENT_FILES:
        assert (plugin_dir / rel).is_file(), rel


@pytest.mark.asyncio
async def test_regenerate_is_a_noop_when_agent_files_are_current(tmp_path):
    await _generate(tmp_path)
    result = await regenerate_plugin_boilerplate(_FakeNuCoreInterface(), {"location": "acme_pool"}, plugin_output_root=str(tmp_path))
    assert "agent_files_regenerated" not in result
    assert "agent_files_skipped" not in result


@pytest.mark.asyncio
async def test_regenerate_refreshes_stale_generated_file_but_not_an_owned_one(tmp_path):
    await _generate(tmp_path)
    plugin_dir = tmp_path / "acme_pool"
    (plugin_dir / "GEMINI.md").write_text(f"{agent_files.OWNERSHIP_MARKER}\nstale\n", encoding="utf-8")
    (plugin_dir / "CLAUDE.md").write_text("taken over\n", encoding="utf-8")

    result = await regenerate_plugin_boilerplate(_FakeNuCoreInterface(), {"location": "acme_pool"}, plugin_output_root=str(tmp_path))

    assert result["agent_files_regenerated"] == ["GEMINI.md"]
    assert result["agent_files_skipped"] == ["CLAUDE.md"]
    assert "stale" not in (plugin_dir / "GEMINI.md").read_text(encoding="utf-8")
    assert (plugin_dir / "CLAUDE.md").read_text(encoding="utf-8") == "taken over\n"


# --- CLI ---------------------------------------------------------------------


def _run_cli(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_list_names_the_local_tools(capsys, tmp_path):
    code, out, _ = _run_cli(capsys, "--plugin-dir", str(tmp_path), "--list")
    assert code == 0
    names = [line.split(":")[0] for line in out.splitlines()]
    assert {"validate_profile", "lookup_uom", "generate_plugin_scaffold", "regenerate_plugin_boilerplate"} <= set(names)
    assert "switch_to_customer_mode" not in names


def test_cli_describe_prints_the_schema(capsys, tmp_path):
    code, out, _ = _run_cli(capsys, "--plugin-dir", str(tmp_path), "--describe", "validate_profile")
    assert code == 0
    assert '"profile"' in out


def test_cli_unknown_tool(capsys, tmp_path):
    code, _, err = _run_cli(capsys, "--plugin-dir", str(tmp_path), "no_such_tool")
    assert code == 2
    assert "unknown tool" in err


def test_cli_validate_profile(capsys, tmp_path):
    code, out, _ = _run_cli(capsys, "--plugin-dir", str(tmp_path), "validate_profile", json.dumps({"profile": WIRE_PROFILE}))
    assert code == 0, out


def test_cli_reads_arguments_from_a_file(capsys, tmp_path):
    args_file = tmp_path / "args.json"
    args_file.write_text(json.dumps({"profile": WIRE_PROFILE}), encoding="utf-8")
    code, _, _ = _run_cli(capsys, "--plugin-dir", str(tmp_path), "validate_profile", f"@{args_file}")
    assert code == 0


def test_cli_hub_only_tool_reports_an_error(capsys, tmp_path):
    plugin_dir = tmp_path / "acme_pool"
    plugin_dir.mkdir()
    code, out, _ = _run_cli(capsys, "--plugin-dir", str(plugin_dir), "setup_vscode_debug_config", "{}")
    assert code == 1
    assert "error" in json.loads(out)


def test_cli_regenerates_in_the_current_plugin_by_default(capsys, tmp_path):
    asyncio.run(_generate(tmp_path))
    plugin_dir = tmp_path / "acme_pool"
    (plugin_dir / "AGENTS.md").unlink()

    code, out, _ = _run_cli(capsys, "--plugin-dir", str(plugin_dir), "regenerate_plugin_boilerplate", "{}")

    assert code == 0, out
    assert json.loads(out)["agent_files_regenerated"] == ["AGENTS.md"]


def test_cli_scaffold_from_inputs_overlays_one_override_and_passes_the_evidence_guard(capsys, tmp_path):
    asyncio.run(_generate(tmp_path))
    plugin_dir = tmp_path / "acme_pool"
    sources = [{"tier": "github", "url": "https://github.com/example/repo", "title": "example/repo", "license": "MIT", "license_ok": True}]
    (plugin_dir / "sources.md").write_text(render_sources_md(sources), encoding="utf-8")
    overlay = {
        "override_bodies": {"stop": 'def stop(self):\n    LOGGER.info("custom stop")\n'},
        "iteration_note": "Add a stop override.",
        "confirm_overwrite": True,
    }

    code, out, _ = _run_cli(capsys, "--plugin-dir", str(plugin_dir), "--from-inputs", "generate_plugin_scaffold", json.dumps(overlay))

    assert code == 0, out
    inputs = json.loads((plugin_dir / "generation_inputs.json").read_text(encoding="utf-8"))
    assert set(inputs["override_bodies"]) == {"start", "stop"}, "overlay must merge, not replace, override_bodies"
    assert "custom stop" in (plugin_dir / "plugin.py").read_text(encoding="utf-8")


def test_first_sentence_does_not_split_on_abbreviations():
    assert cli._first_sentence("Search the catalogue of ids (e.g. CLITEMP). More text.") == "Search the catalogue of ids (e.g. CLITEMP)"
    assert cli._first_sentence("x" * 300).endswith("...")


# --- instruction text: .venv rules -------------------------------------------


def test_instructions_tell_the_agent_to_stop_without_a_venv_and_to_install_nucore_ai_into_it():
    text = agent_files.render_instructions("AcmePool")
    assert "If `.venv/` does not exist" in text
    assert "and stop" in text
    assert "do not fall back to the system Python" in text
    assert '.venv/bin/python3 -c "import unified.plugin_authoring.cli"' in text
    assert ".venv/bin/python3 -m pip install --upgrade nucore-ai" in text


# --- NuCore itself knows about the agent files (developer mode only) ---------


def _developer_prompt() -> str:
    return prompt_builder._AGENT_GUIDE_MARKER.sub("", agent_files._PROMPT_PATH.read_text(encoding="utf-8"))


def test_developer_prompt_explains_the_agent_files_and_how_to_get_them():
    prompt = _developer_prompt()
    assert "Instructions for AI coding agents" in prompt
    for name in agent_files.AGENT_INSTRUCTION_PATHS:
        assert name in prompt, name
    assert "regenerate_plugin_boilerplate(location)" in prompt
    assert "agent_files_regenerated" in prompt
    assert "agent_files_skipped" in prompt


def test_new_prompt_text_stays_out_of_the_plugin_developer_guide():
    guide = agent_files.build_agent_guide()
    assert "Instructions for AI coding agents" not in guide
    assert "agent_files_skipped" not in guide


def test_customer_mode_prompt_knows_nothing_about_the_agent_files():
    customer_prompts = list((agent_files._PROMPT_PATH.parent.parent.parent / "prompt").glob("*.md"))
    assert customer_prompts, "customer prompt directory not found"
    for path in customer_prompts:
        text = path.read_text(encoding="utf-8")
        assert "AGENTS.md" not in text, path
        assert "agent_files_" not in text, path


@pytest.mark.parametrize("tool", ["regenerate_plugin_boilerplate", "generate_plugin_scaffold"])
def test_tool_descriptions_mention_the_agent_files(tool):
    from unified.plugin_authoring import TOOLS_DIR

    description = json.loads((TOOLS_DIR / f"tool_{tool}.json").read_text(encoding="utf-8"))["description"]
    assert "AGENTS.md" in description
    assert "agent_files_skipped" in description
