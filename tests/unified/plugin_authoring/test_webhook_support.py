"""Tool-generated webhook support: the reserved WEBHOOK_TEST driver/editor/command the scaffold injects
into a webhook_enabled plugin's profile, and the generated plugin.py code behind it (shared-secret check,
connectivity test, webhook_url). The generated code is executed for real against a fake udi_interface."""

from __future__ import annotations

import copy
import importlib.util
import json
import logging
import sys
import time
import types

import pytest
import requests

from unified.plugin_authoring import developer_config
from unified.plugin_authoring.evidence_ledger import EvidenceLedger
from unified.plugin_authoring.handlers.boilerplate import regenerate_plugin_boilerplate
from unified.plugin_authoring.handlers.scaffold import generate_plugin_scaffold

WIRE_PROFILE = {
    "editors": [],
    "nodedefs": [
        {
            "id": "controller",
            "name": "Controller",
            "properties": [],
            "cmds": {"sends": [], "accepts": [{"id": "QUERYALL"}]},
            "links": {"ctl": [], "rsp": []},
        },
    ],
    "linkdefs": [],
}

HANDLER_BODY = "def handle_webhook(self, data):\n    self.seen = getattr(self, 'seen', []) + [data]\n"
QUERYALL_BODY = "def queryall(self, command=None):\n    pass\n"


class _FakeNuCoreInterface:
    async def refresh_eisy_ai_permissions(self):
        return {"successful": True}

    async def notify_plugin_files_changed(self, paths):
        return {"successful": True}


def _ledger() -> EvidenceLedger:
    ledger = EvidenceLedger()
    ledger.record_source(tier="github", url="https://github.com/example/repo", title="example/repo", license="MIT", license_ok=True)
    return ledger


def _args(**overrides):
    args = {
        "location": "acme_hook",
        "profile": copy.deepcopy(WIRE_PROFILE),
        "server_entry": {"name": "AcmeHook", "desc": "Acme webhook plugin", "webhook_enabled": True, "webhook_host": "my.isy.io"},
        "override_bodies": {"handle_webhook": HANDLER_BODY, "queryall": QUERYALL_BODY},
        "readme_body": "Receives Acme webhooks.",
        "tests": {},
        "iteration_note": "Initial generation.",
    }
    args.update(overrides)
    return args


async def _generate(tmp_path, args):
    developer_config.write_developer_config(str(tmp_path), email="dev@example.com", name="Dev")
    return await generate_plugin_scaffold(
        _FakeNuCoreInterface(),
        args,
        ledger=_ledger(),
        secret_values=[],
        plugin_output_root=str(tmp_path),
        get_user_id=None,
    )


def _controller_nodedef(profile):
    return next(nd for nd in profile["nodedefs"] if nd["id"] == "controller")


# --- profile injection ---


@pytest.mark.asyncio
async def test_webhook_plugin_profile_gets_the_reserved_test_property_editor_and_command(tmp_path):
    result = await _generate(tmp_path, _args())
    assert "error" not in result, result
    profile = json.loads((tmp_path / "acme_hook" / "profile.json").read_text())

    controller = _controller_nodedef(profile)
    assert {"id": "WEBHOOK_TEST", "name": "Webhook test", "editor": "ED_WEBHOOK_TEST"} in controller["properties"]
    assert {"id": "WEBHOOK_TEST", "name": "Test webhook"} in controller["cmds"]["accepts"]
    editor = next(e for e in profile["editors"] if e["id"] == "ED_WEBHOOK_TEST")
    assert editor["ranges"][0]["names"]["2"] == "Success"
    assert editor["ranges"][0]["subset"] == "0-6"
    # The LLM's own command is untouched.
    assert {"id": "QUERYALL"} in controller["cmds"]["accepts"]


@pytest.mark.asyncio
async def test_non_webhook_plugin_profile_has_no_test_pieces(tmp_path):
    args = _args(server_entry={"name": "AcmeHook", "desc": "x"}, override_bodies={"queryall": QUERYALL_BODY})
    result = await _generate(tmp_path, args)
    assert "error" not in result, result
    profile = json.loads((tmp_path / "acme_hook" / "profile.json").read_text())
    assert "WEBHOOK_TEST" not in json.dumps(profile)
    source = (tmp_path / "acme_hook" / "plugin.py").read_text()
    assert "webhook" not in source.lower()
    assert "import hmac" not in source and "import requests" not in source


@pytest.mark.asyncio
async def test_resending_a_profile_that_already_has_the_pieces_does_not_duplicate_them(tmp_path):
    first = await _generate(tmp_path, _args())
    assert "error" not in first, first
    stored = json.loads((tmp_path / "acme_hook" / "profile.json").read_text())

    second = await generate_plugin_scaffold(
        _FakeNuCoreInterface(),
        _args(profile=stored, confirm_overwrite=True),
        ledger=_ledger(),
        secret_values=[],
        plugin_output_root=str(tmp_path),
        get_user_id=None,
    )
    assert "error" not in second, second
    profile = json.loads((tmp_path / "acme_hook" / "profile.json").read_text())
    controller = _controller_nodedef(profile)
    assert [p["id"] for p in controller["properties"]].count("WEBHOOK_TEST") == 1
    assert [c["id"] for c in controller["cmds"]["accepts"]].count("WEBHOOK_TEST") == 1
    assert [e["id"] for e in profile["editors"]].count("ED_WEBHOOK_TEST") == 1


@pytest.mark.asyncio
async def test_pieces_are_stripped_when_webhook_is_not_enabled(tmp_path):
    first = await _generate(tmp_path, _args())
    assert "error" not in first, first
    stored = json.loads((tmp_path / "acme_hook" / "profile.json").read_text())

    result = await generate_plugin_scaffold(
        _FakeNuCoreInterface(),
        _args(
            profile=stored,
            server_entry={"name": "AcmeHook", "desc": "x"},
            override_bodies={"queryall": QUERYALL_BODY},
            confirm_overwrite=True,
        ),
        ledger=_ledger(),
        secret_values=[],
        plugin_output_root=str(tmp_path),
        get_user_id=None,
    )
    assert "error" not in result, result
    assert "WEBHOOK_TEST" not in (tmp_path / "acme_hook" / "profile.json").read_text()


@pytest.mark.asyncio
async def test_webhook_test_is_not_an_overridable_method(tmp_path):
    args = _args(
        override_bodies={
            "handle_webhook": HANDLER_BODY,
            "queryall": QUERYALL_BODY,
            "webhook_test": "def webhook_test(self, command=None):\n    pass\n",
        }
    )
    result = await _generate(tmp_path, args)
    assert "error" in result
    assert not (tmp_path / "acme_hook").exists()


@pytest.mark.asyncio
async def test_webhook_verify_secret_must_be_a_boolean(tmp_path):
    args = _args(server_entry={"name": "AcmeHook", "webhook_enabled": True, "webhook_host": "my.isy.io", "webhook_verify_secret": "no"})
    result = await _generate(tmp_path, args)
    assert "error" in result and "webhook_verify_secret" in result["error"]


@pytest.mark.asyncio
async def test_generated_plugin_declares_the_driver_and_a_single_webhook_test_method(tmp_path):
    result = await _generate(tmp_path, _args())
    assert "error" not in result, result
    source = (tmp_path / "acme_hook" / "plugin.py").read_text()
    assert "{'driver': 'WEBHOOK_TEST', 'value': 0, 'uom': 25, 'name': 'Webhook test'}" in source
    assert source.count("def webhook_test(") == 1
    assert "'WEBHOOK_TEST': webhook_test" in source
    assert "webhook_verify_secret = True" in source


# --- the portal host is the developer's choice (server_entry.webhook_host) ---


def _hook_entry(host, **extra):
    entry = {"name": "AcmeHook", "desc": "Acme webhook plugin", "webhook_enabled": True, **extra}
    if host is not None:
        entry["webhook_host"] = host
    return entry


@pytest.mark.asyncio
async def test_webhook_host_is_required_and_the_error_tells_the_model_to_ask(tmp_path):
    result = await _generate(tmp_path, _args(server_entry=_hook_entry(None)))
    assert "error" in result
    assert "webhook_host" in result["error"] and "Ask the developer" in result["error"]
    assert "configurable" in result["error"]
    assert not (tmp_path / "acme_hook").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["prod.isy.io", "MY.ISY.IO", "", 5, ["my.isy.io"]])
async def test_an_unsupported_webhook_host_is_rejected(tmp_path, bad):
    result = await _generate(tmp_path, _args(server_entry=_hook_entry(bad)))
    assert "error" in result and "webhook_host" in result["error"]
    assert not (tmp_path / "acme_hook").exists()


@pytest.mark.asyncio
async def test_webhook_host_is_ignored_when_webhooks_are_not_enabled(tmp_path):
    args = _args(
        server_entry={"name": "AcmeHook", "desc": "x", "webhook_host": "dev.isy.io"},
        override_bodies={"queryall": QUERYALL_BODY},
    )
    result = await _generate(tmp_path, args)
    assert "error" not in result, result
    assert "webhook" not in (tmp_path / "acme_hook" / "plugin.py").read_text().lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["my.isy.io", "dev.isy.io"])
async def test_a_fixed_host_is_used_whatever_the_store_is(tmp_path, monkeypatch, host):
    result = await _generate(tmp_path, _args(server_entry=_hook_entry(host)))
    assert "error" not in result, result
    source = (tmp_path / "acme_hook" / "plugin.py").read_text()
    assert f"webhook_host = '{host}'" in source
    assert "_webhookParamsHandler" not in source and "store" not in source
    registration = json.loads((tmp_path / "acme_hook" / "server_entry.json").read_text())
    assert "customParams" not in registration

    for store in ("local", "Local", "production", None):
        config = {"uuid": "u1", "profileNum": 3, "store": store}
        controller, poly = _load_controller(tmp_path, monkeypatch, config=config)
        assert controller.webhook_url() == f"https://{host}/api/eisy/pg3/webhook/noresponse/u1/3"
        assert "_webhookParamsHandler" not in [name for _, name in poly.subscriptions]


@pytest.mark.asyncio
async def test_the_503_message_names_the_chosen_portal(tmp_path, monkeypatch, caplog):
    assert "error" not in await _generate(tmp_path, _args(server_entry=_hook_entry("dev.isy.io")))
    controller, _ = _load_controller(tmp_path, monkeypatch)
    monkeypatch.setattr(requests, "post", lambda *a, **kw: _response(503))
    with caplog.at_level(logging.ERROR, logger="fake_udi"):
        controller.webhook_test()
        assert _wait_for_final_state(controller) == 5
    assert "On dev.isy.io, please check" in caplog.text and "my.isy.io" not in caplog.text


@pytest.mark.asyncio
async def test_configurable_adds_the_reserved_custom_param_and_its_docs(tmp_path):
    args = _args(
        server_entry=_hook_entry("configurable", customParams={"api_key": ""}),
        custom_param_docs="Paste your Acme API key here.",
    )
    result = await _generate(tmp_path, args)
    assert "error" not in result, result

    registration = json.loads((tmp_path / "acme_hook" / "server_entry.json").read_text())
    assert json.loads(registration["customParams"]) == {"api_key": "", "webhook_host": "my.isy.io"}

    source = (tmp_path / "acme_hook" / "plugin.py").read_text()
    assert "webhook_host = 'my.isy.io'" in source
    assert "self.poly.subscribe(self.poly.CUSTOMPARAMS, self._webhookParamsHandler)" in source
    assert "Paste your Acme API key here." in source and "webhook_host: the portal" in source

    # The stored inputs keep only what the author sent, so regenerating never double-adds the field.
    stored = json.loads((tmp_path / "acme_hook" / "generation_inputs.json").read_text())
    assert stored["server_entry"]["customParams"] == {"api_key": ""}
    assert stored["custom_param_docs"] == "Paste your Acme API key here."


@pytest.mark.asyncio
async def test_configurable_with_no_other_params_still_gets_a_param_and_docs(tmp_path, monkeypatch):
    result = await _generate(tmp_path, _args(server_entry=_hook_entry("configurable")))
    assert "error" not in result, result
    registration = json.loads((tmp_path / "acme_hook" / "server_entry.json").read_text())
    assert json.loads(registration["customParams"]) == {"webhook_host": "my.isy.io"}
    controller, poly = _load_controller(tmp_path, monkeypatch)
    assert poly.custom_params_doc.startswith("webhook_host: the portal") and "Restart the plugin" in poly.custom_params_doc


@pytest.mark.asyncio
async def test_configurable_rejects_an_author_supplied_webhook_host_param(tmp_path):
    args = _args(
        server_entry=_hook_entry("configurable", customParams={"webhook_host": ""}),
        custom_param_docs="docs",
    )
    result = await _generate(tmp_path, args)
    assert "error" in result and "reserved" in result["error"]
    assert not (tmp_path / "acme_hook").exists()


@pytest.mark.asyncio
async def test_configurable_follows_the_customers_choice(tmp_path, monkeypatch, caplog):
    assert "error" not in await _generate(tmp_path, _args(server_entry=_hook_entry("configurable")))
    controller, poly = _load_controller(tmp_path, monkeypatch, config={"uuid": "u1", "profileNum": 3, "store": "local"})
    assert ("CUSTOMPARAMS", "_webhookParamsHandler") in poly.subscriptions

    def host():
        return controller.webhook_url().split("/")[2]

    assert host() == "my.isy.io"  # the default until the customer chooses, whatever the store
    controller._webhookParamsHandler({"webhook_host": "dev.isy.io"})
    assert host() == "dev.isy.io"
    controller._webhookParamsHandler({"webhook_host": "  My.ISY.io "})
    assert host() == "my.isy.io"
    controller._webhookParamsHandler({"webhook_host": "dev.isy.io"})
    for empty in ({}, {"webhook_host": ""}, {"webhook_host": None}, None, "not a dict"):
        controller.webhook_host = "dev.isy.io"
        controller._webhookParamsHandler(empty)
        assert host() == "my.isy.io", empty

    controller._webhookParamsHandler({"webhook_host": "dev.isy.io"})
    with caplog.at_level(logging.ERROR, logger="fake_udi"):
        controller._webhookParamsHandler({"webhook_host": "evil.example.com"})
    assert host() == "my.isy.io"
    assert "evil.example.com" in caplog.text and "not supported" in caplog.text


# --- boilerplate regeneration ---


@pytest.mark.asyncio
async def test_regenerating_a_current_plugin_is_a_no_op(tmp_path):
    await _generate(tmp_path, _args())
    before = (tmp_path / "acme_hook" / "plugin.py").read_text()
    result = await regenerate_plugin_boilerplate(
        _FakeNuCoreInterface(), {"location": "acme_hook"}, plugin_output_root=str(tmp_path)
    )
    assert "error" not in result, result
    assert (tmp_path / "acme_hook" / "plugin.py").read_text() == before


@pytest.mark.asyncio
async def test_regenerating_a_legacy_webhook_plugin_keeps_the_direct_subscription(tmp_path):
    await _generate(tmp_path, _args())
    inputs_path = tmp_path / "acme_hook" / "generation_inputs.json"
    inputs = json.loads(inputs_path.read_text())
    controller = _controller_nodedef(inputs["profile"])
    controller["properties"] = [p for p in controller["properties"] if p["id"] != "WEBHOOK_TEST"]
    controller["cmds"]["accepts"] = [c for c in controller["cmds"]["accepts"] if c["id"] != "WEBHOOK_TEST"]
    inputs["profile"]["editors"] = [e for e in inputs["profile"]["editors"] if e["id"] != "ED_WEBHOOK_TEST"]
    inputs_path.write_text(json.dumps(inputs))

    result = await regenerate_plugin_boilerplate(
        _FakeNuCoreInterface(), {"location": "acme_hook"}, plugin_output_root=str(tmp_path)
    )
    assert "error" not in result, result
    source = (tmp_path / "acme_hook" / "plugin.py").read_text()
    assert "self.poly.subscribe(self.poly.WEBHOOK, self.handle_webhook)" in source
    assert "self.poly.webhookStart()" in source
    assert "_webhookHandler" not in source and "webhook_test" not in source and "WEBHOOK_TEST" not in source


@pytest.mark.asyncio
async def test_regenerating_a_configurable_plugin_is_a_no_op(tmp_path):
    args = _args(server_entry=_hook_entry("configurable", customParams={"api_key": ""}), custom_param_docs="Key docs.")
    assert "error" not in await _generate(tmp_path, args)
    before = (tmp_path / "acme_hook" / "plugin.py").read_text()
    result = await regenerate_plugin_boilerplate(
        _FakeNuCoreInterface(), {"location": "acme_hook"}, plugin_output_root=str(tmp_path)
    )
    assert "error" not in result, result
    after = (tmp_path / "acme_hook" / "plugin.py").read_text()
    assert after == before
    assert after.count("webhook_host: the portal") == 1


@pytest.mark.asyncio
async def test_regenerating_a_plugin_with_no_stored_webhook_host_asks_for_a_choice(tmp_path):
    assert "error" not in await _generate(tmp_path, _args())
    inputs_path = tmp_path / "acme_hook" / "generation_inputs.json"
    inputs = json.loads(inputs_path.read_text())
    del inputs["server_entry"]["webhook_host"]  # what a plugin generated by 4.5.0 looks like
    inputs_path.write_text(json.dumps(inputs))
    before = (tmp_path / "acme_hook" / "plugin.py").read_text()

    result = await regenerate_plugin_boilerplate(
        _FakeNuCoreInterface(), {"location": "acme_hook"}, plugin_output_root=str(tmp_path)
    )
    assert "error" in result
    assert "webhook_host" in result["error"] and "generate_plugin_scaffold" in result["error"]
    assert (tmp_path / "acme_hook" / "plugin.py").read_text() == before


@pytest.mark.asyncio
async def test_a_pre_test_button_webhook_plugin_needs_no_webhook_host_to_regenerate(tmp_path):
    assert "error" not in await _generate(tmp_path, _args())
    inputs_path = tmp_path / "acme_hook" / "generation_inputs.json"
    inputs = json.loads(inputs_path.read_text())
    del inputs["server_entry"]["webhook_host"]
    controller = _controller_nodedef(inputs["profile"])
    controller["properties"] = [p for p in controller["properties"] if p["id"] != "WEBHOOK_TEST"]
    controller["cmds"]["accepts"] = [c for c in controller["cmds"]["accepts"] if c["id"] != "WEBHOOK_TEST"]
    inputs["profile"]["editors"] = [e for e in inputs["profile"]["editors"] if e["id"] != "ED_WEBHOOK_TEST"]
    inputs_path.write_text(json.dumps(inputs))

    result = await regenerate_plugin_boilerplate(
        _FakeNuCoreInterface(), {"location": "acme_hook"}, plugin_output_root=str(tmp_path)
    )
    assert "error" not in result, result
    assert "webhook_host" not in (tmp_path / "acme_hook" / "plugin.py").read_text()


# --- generated code, executed against a fake udi_interface ---


class _FakeNode:
    def __init__(self, polyglot, primary, address, name):
        self.poly = polyglot
        self.driver_sets = []

    def setDriver(self, driver, value, report=True, force=False, uom=None, text=None):
        self.driver_sets.append((driver, value))


class _FakePoly:
    def __init__(self, config):
        self._config = config
        self.webhook_start_args = []
        self.subscriptions = []
        self.custom_params_doc = None

    def __getattr__(self, name):
        if name.isupper():
            return name
        raise AttributeError(name)

    def subscribe(self, topic, callback, *args, **kwargs):
        self.subscriptions.append((topic, callback.__name__))

    def setCustomParamsDoc(self, doc):
        self.custom_params_doc = doc

    def addNode(self, *args, **kwargs):
        pass

    def getConfig(self):
        return self._config

    def webhookStart(self, *args, **kwargs):
        self.webhook_start_args.append(args)


def _load_controller(tmp_path, monkeypatch, config=None):
    fake = types.ModuleType("udi_interface")
    fake.Node = _FakeNode
    fake.LOGGER = logging.getLogger("fake_udi")
    monkeypatch.setitem(sys.modules, "udi_interface", fake)
    spec = importlib.util.spec_from_file_location("generated_plugin", tmp_path / "acme_hook" / "plugin.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    poly = _FakePoly(config if config is not None else {"uuid": "00:21:b9:02:62:53", "profileNum": "7", "store": "production"})
    return module.Controller(poly), poly


def _states(controller):
    return [value for driver, value in controller.driver_sets if driver == "WEBHOOK_TEST"]


def _wait_for_final_state(controller, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        states = _states(controller)
        if states and states[-1] != 1:
            return states[-1]
        time.sleep(0.01)
    raise AssertionError(f"test never finished; states={_states(controller)}")


def _response(status):
    response = requests.Response()
    response.status_code = status
    response.url = "https://my.isy.io/x"
    return response


@pytest.fixture
async def controller(tmp_path, monkeypatch):
    result = await _generate(tmp_path, _args())
    assert "error" not in result, result
    return _load_controller(tmp_path, monkeypatch)[0]


def test_webhook_start_is_given_the_project_name(tmp_path, monkeypatch):
    import asyncio

    asyncio.run(_generate(tmp_path, _args()))
    _, poly = _load_controller(tmp_path, monkeypatch)
    assert poly.webhook_start_args == [({"name": "AcmeHook"},)]


@pytest.mark.asyncio
async def test_webhook_url_is_built_from_the_chosen_host_and_the_config(controller):
    controller.poly._config = {"uuid": "u1", "profileNum": 3}
    assert controller.webhook_url() == "https://my.isy.io/api/eisy/pg3/webhook/noresponse/u1/3"
    controller.poly._config = {}
    assert controller.webhook_url() is None


@pytest.mark.asyncio
async def test_calls_without_the_right_secret_never_reach_handle_webhook(controller):
    controller._webhookHandler({"headers": {}, "body": "{}"})
    controller._webhookHandler({"headers": {"pragma": "wrong"}, "body": "{}"})
    controller._webhookHandler({"body": "{}"})
    controller._webhookHandler(None)
    assert not hasattr(controller, "seen")


@pytest.mark.asyncio
async def test_calls_with_the_secret_reach_handle_webhook_from_header_or_query(controller):
    secret = controller.webhook_secret
    controller._webhookHandler({"headers": {"Pragma": secret}, "body": "a"})
    controller._webhookHandler({"headers": {}, "query": {"pragma": secret}, "body": "b"})
    controller._webhookHandler({"headers": {}, "query": {"pragma": [secret]}, "body": "c"})
    assert [d["body"] for d in controller.seen] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_secret_check_can_be_turned_off_for_providers_that_cannot_send_one(tmp_path, monkeypatch):
    args = _args(server_entry={"name": "AcmeHook", "webhook_enabled": True, "webhook_host": "my.isy.io", "webhook_verify_secret": False})
    assert "error" not in await _generate(tmp_path, args)
    controller, _ = _load_controller(tmp_path, monkeypatch)
    controller._webhookHandler({"headers": {}, "body": "unsigned"})
    assert controller.seen[0]["body"] == "unsigned"


@pytest.mark.asyncio
async def test_each_process_gets_its_own_secret(tmp_path, monkeypatch):
    assert "error" not in await _generate(tmp_path, _args())
    first, _ = _load_controller(tmp_path, monkeypatch)
    second, _ = _load_controller(tmp_path, monkeypatch)
    assert first.webhook_secret != second.webhook_secret and len(first.webhook_secret) >= 16


@pytest.mark.asyncio
async def test_test_button_succeeds_when_the_portal_delivers_the_message_back(controller, monkeypatch):
    posted = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        posted.update(url=url, headers=headers, json=json, timeout=timeout)
        controller._webhookHandler({"headers": {k.lower(): v for k, v in headers.items()}, "body": "{}"})
        return _response(200)

    monkeypatch.setattr(requests, "post", fake_post)
    controller.webhook_test()
    assert _wait_for_final_state(controller) == 2
    assert _states(controller) == [1, 2]
    assert posted["url"] == "https://my.isy.io/api/eisy/pg3/webhook/noresponse/00:21:b9:02:62:53/7"
    assert posted["headers"]["pragma"] == controller.webhook_secret and posted["headers"]["x-webhook-test"]
    assert posted["timeout"] == 5
    assert not hasattr(controller, "seen"), "the test message must never reach handle_webhook"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [(503, 5), (423, 6), (500, 4), (404, 4)])
async def test_test_button_maps_portal_http_errors(controller, monkeypatch, status, expected):
    monkeypatch.setattr(requests, "post", lambda *a, **kw: _response(status))
    controller.webhook_test()
    assert _wait_for_final_state(controller) == expected


@pytest.mark.asyncio
async def test_test_button_reports_failure_when_the_post_itself_fails(controller, monkeypatch):
    def boom(*a, **kw):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(requests, "post", boom)
    controller.webhook_test()
    assert _wait_for_final_state(controller) == 4


@pytest.mark.asyncio
async def test_test_button_reports_failure_before_config_has_arrived(tmp_path, monkeypatch):
    assert "error" not in await _generate(tmp_path, _args())
    controller, _ = _load_controller(tmp_path, monkeypatch, config={})
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("must not post without a URL"))
    controller.webhook_test()
    assert _wait_for_final_state(controller) == 4


@pytest.mark.asyncio
async def test_test_button_times_out_when_the_message_never_comes_back(controller, monkeypatch):
    controller.webhook_test_timeout_seconds = 0.05
    monkeypatch.setattr(requests, "post", lambda *a, **kw: _response(200))
    controller.webhook_test()
    assert _wait_for_final_state(controller) == 3


@pytest.mark.asyncio
async def test_a_stale_or_unauthenticated_test_message_does_not_complete_the_test(controller, monkeypatch):
    controller.webhook_test_timeout_seconds = 30
    monkeypatch.setattr(requests, "post", lambda *a, **kw: _response(200))
    controller.webhook_test()
    deadline = time.time() + 3
    while controller._webhook_test_timer is None and time.time() < deadline:
        time.sleep(0.01)
    nonce = controller._webhook_test_nonce
    secret = controller.webhook_secret

    controller._webhookHandler({"headers": {"pragma": secret, "x-webhook-test": "stale-nonce"}})
    controller._webhookHandler({"headers": {"pragma": "wrong", "x-webhook-test": nonce}})
    assert _states(controller) == [1]

    controller._webhookHandler({"headers": {"pragma": secret, "x-webhook-test": nonce}})
    assert _states(controller) == [1, 2]
    assert controller._webhook_test_timer is None
