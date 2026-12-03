"""Native images / PDFs: ingest rules, the show-once delivery, the prompt text,
every adapter's request payload, and the runtime flow that ties them together."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

import unified.runtime as runtime_module
from unified import attachments as attachments_module
from unified.adapters.claude_adapter import ClaudeAdapter
from unified.adapters.gemini_adapter import GeminiAdapter
from unified.adapters.openai_adapter import OpenAIAdapter
from unified.adapters.openai_responses_adapter import OpenAIResponsesAdapter
from unified.attachment_blocks import (
    AttachmentCaps,
    caps_from_llm_config,
    delivered_note,
    expand_content,
    flatten_content,
    make_ref,
)
from unified.attachment_convert import AttachmentUnsupported, convert
from unified.attachments import AttachmentError, AttachmentStore
from unified.runtime import UnifiedRuntime
from unified.runtime_config import _coerce_runtime_profile
from unified.session_persistence import SessionPersistence
from unified.session_store import SessionStore

from .adapters import test_gemini_adapter as gemini_tests
from .adapters.test_claude_adapter import _capture_stream
from .test_attachments import _make_pdf

USER = "alice"
TOOL_SET = "unified"
PNG = b"\x89PNG\r\n\x1a\n" + b"pixels" * 8
JPEG = b"\xff\xd8\xff\xe0" + b"jfif" * 8
GIF = b"GIF89a" + b"frames" * 4
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"data" * 4
BOTH = AttachmentCaps(images=True, pdf=True)
IMAGES_ONLY = AttachmentCaps(images=True)
NOTHING = AttachmentCaps()


@pytest.fixture
def persistence(tmp_path):
    return SessionPersistence(tmp_path / "sessions")


@pytest.fixture
def store(persistence):
    return AttachmentStore(persistence)


def _file(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _text_pdf(tmp_path: Path, name: str = "manual.pdf") -> Path:
    pytest.importorskip("pypdf")
    return _file(tmp_path, name, _make_pdf(["Page one has plenty of readable text here", "Page two does too, honestly"]))


def _scan(tmp_path: Path, name: str = "scan.pdf") -> Path:
    pytest.importorskip("pypdf")
    return _file(tmp_path, name, _make_pdf([""]))


# ------------------------------------------------------------------ converters


@pytest.mark.parametrize(
    "name, data, media_type",
    [("a.png", PNG, "image/png"), ("a.JPG", JPEG, "image/jpeg"), ("a.gif", GIF, "image/gif"), ("a.webp", WEBP, "image/webp")],
)
def test_images_are_recognised_by_their_signature(tmp_path, name, data, media_type):
    converted = convert(_file(tmp_path, name, data), name)
    assert (converted.kind, converted.text, converted.media_type) == ("image", "", media_type)


@pytest.mark.parametrize("name", ["a.bmp", "a.svg", "a.heic", "a.tiff"])
def test_other_image_formats_are_rejected_with_the_supported_list(tmp_path, name):
    with pytest.raises(AttachmentUnsupported, match="PNG, JPEG, GIF or WebP"):
        convert(_file(tmp_path, name, b"BM....."), name)


def test_a_misnamed_file_is_judged_by_content_not_extension(tmp_path):
    with pytest.raises(AttachmentUnsupported):
        convert(_file(tmp_path, "evil.png", b"<script>alert(1)</script>"), "evil.png")


# ----------------------------------------------------------------- store: ingest


def test_image_needs_a_model_that_can_view_images(store, tmp_path):
    with pytest.raises(AttachmentError, match="can't look at images"):
        store.add(USER, TOOL_SET, 1, _file(tmp_path, "shot.png", PNG), "shot.png", NOTHING)


def test_image_is_stored_native_undelivered_and_without_a_text_file(store, persistence, tmp_path):
    entry = store.add(USER, TOOL_SET, 1, _file(tmp_path, "shot.png", PNG), "shot.png", IMAGES_ONLY)

    assert entry["kind"] == "image" and entry["media_type"] == "image/png"
    assert entry["native"] is True and entry["delivered"] is False and entry["text_chars"] == 0
    on_disk = sorted(p.name for p in persistence.attachment_dir(USER, TOOL_SET, 1).iterdir())
    assert on_disk == ["1.orig", "manifest.json"]


def test_oversized_image_is_refused(store, tmp_path, monkeypatch):
    monkeypatch.setattr(attachments_module, "MAX_IMAGE_BYTES", 10)
    with pytest.raises(AttachmentError, match="too large for an image"):
        store.add(USER, TOOL_SET, 1, _file(tmp_path, "big.png", PNG), "big.png", IMAGES_ONLY)


def test_reading_an_image_explains_it_has_no_text(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "shot.png", PNG), "shot.png", IMAGES_ONLY)
    with pytest.raises(AttachmentError, match="is an image"):
        store.read(USER, TOOL_SET, 1, 1)


def test_scanned_pdf_needs_a_model_that_can_view_pdf_pages(store, tmp_path):
    with pytest.raises(AttachmentError, match="can't read PDF pages directly"):
        store.add(USER, TOOL_SET, 1, _scan(tmp_path), "scan.pdf", IMAGES_ONLY)


def test_scanned_pdf_is_accepted_for_a_pdf_capable_model_but_has_no_text_to_read(store, tmp_path):
    entry = store.add(USER, TOOL_SET, 1, _scan(tmp_path), "scan.pdf", BOTH)

    assert entry["native"] is True and entry["text_chars"] == 0
    with pytest.raises(AttachmentError, match="no extractable text"):
        store.read(USER, TOOL_SET, 1, 1)


def test_scanned_pdf_too_long_to_show_is_refused(store, tmp_path, monkeypatch):
    monkeypatch.setattr(attachments_module, "NATIVE_PDF_MAX_PAGES", 0)
    with pytest.raises(AttachmentError, match="too long to show"):
        store.add(USER, TOOL_SET, 1, _scan(tmp_path), "scan.pdf", BOTH)


def test_text_pdf_is_always_readable_and_native_only_when_short_enough(store, tmp_path, monkeypatch):
    entry = store.add(USER, TOOL_SET, 1, _text_pdf(tmp_path), "manual.pdf", NOTHING)
    assert entry["native"] is True and entry["text_chars"] > 0
    assert "Page one" in store.read(USER, TOOL_SET, 1, 1)["text"]

    monkeypatch.setattr(attachments_module, "NATIVE_PDF_MAX_PAGES", 1)
    long_entry = store.add(USER, TOOL_SET, 1, _text_pdf(tmp_path, "long.pdf"), "long.pdf", BOTH)
    assert long_entry["native"] is False


# ----------------------------------------------------- store: show-once delivery


def _add_image_and_pdf(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "a.png", PNG), "a.png", BOTH)
    store.add(USER, TOOL_SET, 1, _text_pdf(tmp_path), "manual.pdf", BOTH)
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "notes.txt", b"plain text"), "notes.txt", BOTH)


def test_pending_native_lists_images_and_pdfs_with_paths_to_the_stored_originals(store, persistence, tmp_path):
    _add_image_and_pdf(store, tmp_path)

    refs = store.pending_native(USER, TOOL_SET, 1, BOTH)

    directory = persistence.attachment_dir(USER, TOOL_SET, 1)
    assert [(r["id"], r["kind"], r["media_type"]) for r in refs] == [
        (1, "image", "image/png"),
        (2, "pdf", "application/pdf"),
    ]
    assert [r["path"] for r in refs] == [str(directory / "1.orig"), str(directory / "2.orig")]


def test_pending_native_only_returns_what_the_model_can_be_shown(store, tmp_path):
    _add_image_and_pdf(store, tmp_path)
    assert [r["kind"] for r in store.pending_native(USER, TOOL_SET, 1, IMAGES_ONLY)] == ["image"]
    assert store.pending_native(USER, TOOL_SET, 1, NOTHING) == []


def test_mark_delivered_means_never_pending_again(store, tmp_path):
    _add_image_and_pdf(store, tmp_path)

    store.mark_delivered(USER, TOOL_SET, 1, [1])

    assert [r["id"] for r in store.pending_native(USER, TOOL_SET, 1, BOTH)] == [2]
    assert [e["delivered"] for e in store.list(USER, TOOL_SET, 1)] == [True, False, False]


def test_a_turn_sends_at_most_its_size_budget_and_the_rest_wait(store, tmp_path, monkeypatch):
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "a.png", PNG), "a.png", BOTH)
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "b.png", PNG), "b.png", BOTH)
    monkeypatch.setattr(attachments_module, "NATIVE_TURN_BUDGET_BYTES", len(PNG) + 1)

    first = store.pending_native(USER, TOOL_SET, 1, BOTH)
    assert [r["id"] for r in first] == [1]

    store.mark_delivered(USER, TOOL_SET, 1, [1])
    assert [r["id"] for r in store.pending_native(USER, TOOL_SET, 1, BOTH)] == [2]


def test_removing_an_attachment_removes_its_original(store, persistence, tmp_path):
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "a.png", PNG), "a.png", BOTH)
    store.remove(USER, TOOL_SET, 1, 1)
    assert not (persistence.attachment_dir(USER, TOOL_SET, 1) / "1.orig").exists()


# ------------------------------------------------------------- store: prompt text


def test_prompt_line_for_an_image_tracks_what_the_model_can_do(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "a.png", PNG), "a.png", BOTH)

    assert "shown to you with the customer's current message" in store.prompt_section(USER, TOOL_SET, 1, BOTH)
    assert "can't view images" in store.prompt_section(USER, TOOL_SET, 1, NOTHING)

    store.mark_delivered(USER, TOOL_SET, 1, [1])
    assert "can't view it again" in store.prompt_section(USER, TOOL_SET, 1, BOTH)


def test_prompt_line_for_a_scanned_pdf(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _scan(tmp_path), "scan.pdf", BOTH)

    assert "its pages are shown to you" in store.prompt_section(USER, TOOL_SET, 1, BOTH)
    assert "can't view PDF pages" in store.prompt_section(USER, TOOL_SET, 1, NOTHING)
    store.mark_delivered(USER, TOOL_SET, 1, [1])
    assert "can't view them again" in store.prompt_section(USER, TOOL_SET, 1, BOTH)


def test_prompt_line_for_a_readable_pdf_mentions_pages_only_until_delivered(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _text_pdf(tmp_path), "manual.pdf", BOTH)
    assert "its pages are shown to you" in store.prompt_section(USER, TOOL_SET, 1, BOTH)
    assert "pages are shown" not in store.prompt_section(USER, TOOL_SET, 1, NOTHING)
    store.mark_delivered(USER, TOOL_SET, 1, [1])
    assert "pages are shown" not in store.prompt_section(USER, TOOL_SET, 1, BOTH)


def test_listing_shows_a_dash_for_files_without_text(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _file(tmp_path, "a.png", PNG), "a.png", BOTH)
    assert "| 1 | a.png | image | — |" in store.format_listing(store.list(USER, TOOL_SET, 1))


# ------------------------------------------------------------ neutral block helpers


def _ref(tmp_path, kind="image", data=PNG, name="a.png", media_type="image/png"):
    path = _file(tmp_path, name, data)
    return make_ref(attachment_id=3, kind=kind, media_type=media_type, name=name, path=str(path))


def _text(text):
    return {"type": "text", "text": text}


def _native(ref, data):
    return {"native": ref["kind"], "data": data}


def test_expand_content_labels_each_file_and_inlines_its_base64(tmp_path):
    ref = _ref(tmp_path)
    expanded = expand_content([ref, _text("look")], BOTH, _native, _text)

    assert expanded == [
        _text("Attached image [3] a.png:"),
        {"native": "image", "data": base64.b64encode(PNG).decode()},
        _text("look"),
    ]


def test_expand_content_turns_an_unsupported_or_missing_file_into_a_note(tmp_path):
    ref = _ref(tmp_path)

    unsupported = expand_content([ref], NOTHING, _native, _text)
    assert unsupported == [_text("[Attached image [3] a.png -- the current AI model can't view image files]")]

    Path(ref["path"]).unlink()
    missing = expand_content([ref], BOTH, _native, _text)
    assert missing == [_text("[Attached image [3] a.png -- the file is no longer available]")]


def test_flatten_content_keeps_text_and_notes_the_files(tmp_path):
    flattened = flatten_content([_ref(tmp_path), _text("question")])
    assert flattened.endswith("question") and "a.png" in flattened


def test_delivered_note_names_what_was_shown(tmp_path):
    assert delivered_note([_ref(tmp_path)]) == "[Attached to this message and shown to you: image [3] a.png]"


def test_caps_come_from_the_profile():
    assert caps_from_llm_config({"supports_images": True}) == AttachmentCaps(images=True, pdf=False)
    assert caps_from_llm_config(None) == AttachmentCaps()


# ------------------------------------------------------------------ adapters


def _user(tmp_path, *refs, text="what is this?"):
    return [{"role": "user", "content": [*refs, _text(text)]}]


async def test_claude_sends_native_image_and_document_blocks(tmp_path):
    adapter = ClaudeAdapter(api_key="k")
    calls: list = []
    adapter._client.beta.messages.stream = _capture_stream(calls)
    image = _ref(tmp_path)
    pdf = _ref(tmp_path, "pdf", b"%PDF-1.4 fake", "m.pdf", "application/pdf")

    await adapter.generate(
        messages=_user(tmp_path, image, pdf), config={"supports_images": True, "supports_pdf": True}
    )

    content = calls[0]["messages"][0]["content"]
    assert content[0]["text"].startswith("Attached image [3]")
    assert content[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()},
    }
    assert content[3]["type"] == "document" and content[3]["title"] == "m.pdf"
    assert content[3]["source"]["media_type"] == "application/pdf"
    assert content[-1]["text"] == "what is this?"


async def test_claude_sends_a_note_not_a_block_when_the_model_cant_view_it(tmp_path):
    adapter = ClaudeAdapter(api_key="k")
    calls: list = []
    adapter._client.beta.messages.stream = _capture_stream(calls)

    await adapter.generate(messages=_user(tmp_path, _ref(tmp_path)), config={})

    content = calls[0]["messages"][0]["content"]
    assert [block["type"] for block in content] == ["text", "text"]
    assert "can't view image files" in content[0]["text"]


def test_openai_chat_builds_image_url_and_file_parts(tmp_path):
    adapter = OpenAIAdapter(api_key="k")
    pdf = _ref(tmp_path, "pdf", b"%PDF-1.4 fake", "m.pdf", "application/pdf")

    normalized = adapter._normalize_messages(_user(tmp_path, _ref(tmp_path), pdf), BOTH)

    parts = normalized[0]["content"]
    assert parts[1] == {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{base64.b64encode(PNG).decode()}"}}
    assert parts[3]["type"] == "file" and parts[3]["file"]["filename"] == "m.pdf"
    assert parts[3]["file"]["file_data"].startswith("data:application/pdf;base64,")


def test_openai_chat_flattens_to_a_plain_string_when_nothing_can_be_shown(tmp_path):
    adapter = OpenAIAdapter(api_key="k")

    for caps in (None, NOTHING):
        content = adapter._normalize_messages(_user(tmp_path, _ref(tmp_path)), caps)[0]["content"]
        assert isinstance(content, str) and "what is this?" in content and "a.png" in content


def test_openai_chat_only_shows_what_the_profile_allows(tmp_path):
    adapter = OpenAIAdapter(api_key="k")
    pdf = _ref(tmp_path, "pdf", b"%PDF-1.4 fake", "m.pdf", "application/pdf")

    parts = adapter._normalize_messages(_user(tmp_path, _ref(tmp_path), pdf), IMAGES_ONLY)[0]["content"]

    assert [p["type"] for p in parts] == ["text", "image_url", "text", "text"]
    assert "can't view PDF files" in parts[2]["text"]


def test_responses_api_builds_input_image_and_input_file_items(tmp_path):
    adapter = OpenAIResponsesAdapter(api_key="k")
    pdf = _ref(tmp_path, "pdf", b"%PDF-1.4 fake", "m.pdf", "application/pdf")

    _, items = adapter._split_messages_for_responses(_user(tmp_path, _ref(tmp_path), pdf), BOTH)

    parts = items[0]["content"]
    assert items[0]["role"] == "user" and parts[0]["type"] == "input_text"
    assert parts[1] == {"type": "input_image", "image_url": f"data:image/png;base64,{base64.b64encode(PNG).decode()}"}
    assert parts[3]["type"] == "input_file" and parts[3]["filename"] == "m.pdf"
    assert parts[-1] == {"type": "input_text", "text": "what is this?"}


def test_responses_api_flattens_when_nothing_can_be_shown(tmp_path):
    adapter = OpenAIResponsesAdapter(api_key="k")
    _, items = adapter._split_messages_for_responses(_user(tmp_path, _ref(tmp_path)), None)
    assert isinstance(items[0]["content"], str) and "what is this?" in items[0]["content"]


@pytest.fixture
def gemini_http(monkeypatch):
    gemini_tests._FakeAsyncClient.captured_urls = []
    gemini_tests._FakeAsyncClient.captured_payloads = []
    gemini_tests._FakeAsyncClient.next_response_data = {"candidates": []}
    monkeypatch.setattr(gemini_tests.gemini_adapter_module.httpx, "AsyncClient", gemini_tests._FakeAsyncClient)


async def test_gemini_sends_inline_data_parts(tmp_path, gemini_http):
    adapter = GeminiAdapter(api_key="k")
    pdf = _ref(tmp_path, "pdf", b"%PDF-1.4 fake", "m.pdf", "application/pdf")

    await adapter.generate(
        messages=_user(tmp_path, _ref(tmp_path), pdf), config={"supports_images": True, "supports_pdf": True}
    )

    parts = gemini_tests._FakeAsyncClient.captured_payloads[0]["contents"][0]["parts"]
    assert parts[1] == {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}}
    assert parts[3]["inlineData"]["mimeType"] == "application/pdf"
    assert parts[-1] == {"text": "what is this?"}
    assert all("type" not in part for part in parts)


async def test_gemini_plain_text_messages_are_unchanged(gemini_http):
    await GeminiAdapter(api_key="k").generate(messages=[{"role": "user", "content": "hi"}], config={})
    assert gemini_tests._FakeAsyncClient.captured_payloads[0]["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]


# ------------------------------------------------------------- profile defaults


@pytest.mark.parametrize(
    "provider, images, pdf",
    [
        ("claude", True, True),
        ("anthropic", True, True),
        ("openai", True, True),
        ("openai-responses", True, True),
        ("gemini", True, True),
        ("grok", True, False),
        ("llama.cpp", False, False),
        ("llamacpp", False, False),
    ],
)
def test_each_provider_has_its_own_native_attachment_defaults(provider, images, pdf):
    profile = _coerce_runtime_profile("unified", {"provider": provider}, stream_handler=None)
    assert (profile["supports_images"], profile["supports_pdf"]) == (images, pdf)


def test_a_profile_can_override_what_its_model_supports():
    profile = _coerce_runtime_profile(
        "unified", {"provider": "llama.cpp", "supports_images": True, "supports_pdf": False}, stream_handler=None
    )
    assert (profile["supports_images"], profile["supports_pdf"]) == (True, False)
    assert caps_from_llm_config(profile) == AttachmentCaps(images=True, pdf=False)


def test_a_non_boolean_capability_is_a_config_error():
    with pytest.raises(ValueError, match="supports_images must be true or false"):
        _coerce_runtime_profile("unified", {"provider": "claude", "supports_images": "yes"}, stream_handler=None)


# ------------------------------------------------------------- the runtime flow


class _FakeLoop:
    runs: list[dict] = []

    def __init__(self, **kwargs):
        pass

    async def run(self, *, system_prompt, user_message, **_):
        _FakeLoop.runs.append({"system_prompt": system_prompt, "user_message": user_message})
        return "ok", [{"role": "user", "content": user_message}, {"role": "assistant", "content": "ok"}]


async def _prompt(nucore_interface):
    return ["static", "tail"]


def _vision_runtime(sessions, **profile):
    config = {"supported_llms": {"unified": {"provider": "openai", "supports_images": True, "supports_pdf": True, **profile}}}
    return UnifiedRuntime(
        nucore_interface=SimpleNamespace(), llm_client=SimpleNamespace(), runtime_config=config, session_store=sessions
    )


@pytest.fixture
def fake_loop(monkeypatch):
    monkeypatch.setattr(runtime_module, "AgenticLoop", _FakeLoop)
    monkeypatch.setattr(runtime_module, "build_system_prompt_sections", _prompt)
    _FakeLoop.runs = []


async def test_an_attached_image_is_shown_on_the_next_turn_only(tmp_path, fake_loop):
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _file(tmp_path, "shot.png", PNG), "shot.png", BOTH)
    runtime = _vision_runtime(sessions)

    await runtime.handle_query("what is in the screenshot?", session_id=USER, durable_session=True)
    await runtime.handle_query("and now?", session_id=USER, durable_session=True)

    first, second = _FakeLoop.runs
    assert [b.get("type") for b in first["user_message"]] == ["nucore_attachment", "text"]
    assert first["user_message"][0]["name"] == "shot.png"
    assert "shown to you with the customer's current message" in first["system_prompt"][-1]
    assert isinstance(second["user_message"], str)
    assert "can't view it again" in second["system_prompt"][-1]
    assert sessions.attachments.list(USER, TOOL_SET, session)[0]["delivered"] is True


async def test_history_keeps_a_note_instead_of_the_file_reference(tmp_path, fake_loop):
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _file(tmp_path, "shot.png", PNG), "shot.png", BOTH)

    await _vision_runtime(sessions).handle_query("describe it", session_id=USER, durable_session=True)

    history = await sessions.get_or_load(USER, TOOL_SET, session, durable=True)
    stored = history.turns[-1].messages[0]["content"]
    assert isinstance(stored, str) and stored.startswith("describe it")
    assert stored.endswith("[Attached to this message and shown to you: image [1] shot.png]")
    assert str(tmp_path) not in stored


async def test_a_model_that_cant_view_images_gets_nothing_native_and_nothing_is_marked_delivered(tmp_path, fake_loop):
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _file(tmp_path, "shot.png", PNG), "shot.png", BOTH)

    await _vision_runtime(sessions, supports_images=False, supports_pdf=False).handle_query(
        "hi", session_id=USER, durable_session=True
    )

    run = _FakeLoop.runs[0]
    assert run["user_message"] == "hi" or isinstance(run["user_message"], str)
    assert "can't view images" in run["system_prompt"][-1]
    assert sessions.attachments.list(USER, TOOL_SET, session)[0]["delivered"] is False


async def test_it_is_shown_once_a_capable_model_is_in_use(tmp_path, fake_loop):
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _file(tmp_path, "shot.png", PNG), "shot.png", BOTH)
    blind = _vision_runtime(sessions, supports_images=False, supports_pdf=False)
    await blind.handle_query("hi", session_id=USER, durable_session=True)

    await _vision_runtime(sessions).handle_query("now look", session_id=USER, durable_session=True)

    assert [b.get("type") for b in _FakeLoop.runs[1]["user_message"]] == ["nucore_attachment", "text"]


async def test_a_failed_turn_leaves_the_image_pending(tmp_path, monkeypatch):
    class _Boom(_FakeLoop):
        async def run(self, **_):
            raise RuntimeError("provider down")

    monkeypatch.setattr(runtime_module, "AgenticLoop", _Boom)
    monkeypatch.setattr(runtime_module, "build_system_prompt_sections", _prompt)
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _file(tmp_path, "shot.png", PNG), "shot.png", BOTH)

    with pytest.raises(RuntimeError):
        await _vision_runtime(sessions).handle_query("hi", session_id=USER, durable_session=True)

    assert sessions.attachments.list(USER, TOOL_SET, session)[0]["delivered"] is False


async def test_a_turn_without_native_attachments_is_untouched(tmp_path, fake_loop):
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _file(tmp_path, "n.txt", b"plain"), "n.txt", BOTH)

    await _vision_runtime(sessions).handle_query("hi", session_id=USER, durable_session=True)

    assert isinstance(_FakeLoop.runs[0]["user_message"], str)


# ---------------------------------------------------------------------- inbox


async def test_inbox_accepts_an_image_for_a_capable_model_and_rejects_it_otherwise(tmp_path, monkeypatch):
    import time

    import unified.attachment_inbox as inbox_module
    from unified.attachment_inbox import AttachmentInbox

    from .test_attachments import _age, _Context, _Stream

    monkeypatch.setattr(inbox_module, "_inbox", None)
    upload_dir = tmp_path / "files"
    upload_dir.mkdir()
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    inbox = AttachmentInbox(upload_dir, sessions)
    inbox.install(asyncio.get_running_loop())
    stream = _Stream()
    inbox.register(_Context(), stream, TOOL_SET, lambda tool_set: BOTH)
    _age(_file(upload_dir, "shot.png", PNG))
    _age(_file(upload_dir, "scan.pdf", _scan(tmp_path, "src.pdf").read_bytes()))

    await inbox.scan()

    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    assert sorted(e["name"] for e in sessions.attachments.list(USER, TOOL_SET, session)) == ["scan.pdf", "shot.png"]
    assert list(upload_dir.iterdir()) == []
    assert "Attached to this session" in stream.sent[0]
