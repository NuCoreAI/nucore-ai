"""Session-scoped file attachments: conversion, storage, cleanup with the
session, the read tool, the upload inbox, and the system-prompt wiring."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import unified.attachment_inbox as inbox_module
import unified.runtime as runtime_module
from unified import attachments as attachments_module
from unified.attachment_convert import AttachmentUnsupported, convert
from unified.attachment_inbox import AttachmentInbox, notify_uploaded_files
from unified.attachments import AttachmentError, AttachmentStore
from unified.handlers.attachments import AttachmentScope, current_scope, read_attachment
from unified.runtime import UnifiedRuntime, _append_prompt_section
from unified.session_persistence import SessionPersistence
from unified.session_store import SessionStore

USER = "alice"
TOOL_SET = "unified"
PNG = b"\x89PNG\r\n\x1a\n" + b"pretend pixels" * 4


def _make_pdf(pages: list[str]) -> bytes:
    count = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(count))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {count} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
                "/Resources << /Font << /F1 3 0 R >> >> >>"
            ).encode()
        )
        objects.append(f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


@pytest.fixture
def persistence(tmp_path):
    return SessionPersistence(tmp_path / "sessions")


@pytest.fixture
def store(persistence):
    return AttachmentStore(persistence)


def _write(tmp_path: Path, name: str, data: bytes | str) -> Path:
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


# ---------------------------------------------------------------- conversion


def test_text_like_files_are_kept_as_text(tmp_path):
    converted = convert(_write(tmp_path, "notes.md", "# Hello\nworld"), "notes.md")
    assert (converted.kind, converted.text) == ("text", "# Hello\nworld")


def test_csv_keeps_its_kind(tmp_path):
    assert convert(_write(tmp_path, "a.csv", "a,b\n1,2\n"), "a.csv").kind == "csv"


def test_non_utf8_text_still_decodes(tmp_path):
    assert "caf" in convert(_write(tmp_path, "a.txt", "café".encode("cp1252")), "a.txt").text


def test_binary_with_unknown_extension_is_rejected(tmp_path):
    with pytest.raises(AttachmentUnsupported, match="binary"):
        convert(_write(tmp_path, "blob.bin", b"\x00\x01\x02"), "blob.bin")


def test_an_image_with_the_wrong_signature_is_rejected(tmp_path):
    with pytest.raises(AttachmentUnsupported, match="PNG, JPEG, GIF or WebP"):
        convert(_write(tmp_path, "shot.png", b"definitely not a png"), "shot.png")


def test_legacy_office_formats_say_what_to_do(tmp_path):
    with pytest.raises(AttachmentUnsupported, match=r"\.docx"):
        convert(_write(tmp_path, "old.doc", b"x"), "old.doc")


def test_docx_keeps_headings_lists_and_tables_in_order(tmp_path):
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_heading("Manual", level=1)
    document.add_paragraph("Intro text.")
    table = document.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Name"
    table.rows[0].cells[1].text = "Value"
    table.rows[1].cells[0].text = "a|b"
    table.rows[1].cells[1].text = "1"
    document.add_paragraph("After the table.")
    path = tmp_path / "m.docx"
    document.save(path)

    text = convert(path, "m.docx").text

    assert text.index("# Manual") < text.index("Intro text.") < text.index("| Name | Value |") < text.index("After")
    assert "a\\|b" in text


def test_xlsx_becomes_one_csv_section_per_sheet(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.Workbook()
    workbook.active.title = "Devices"
    workbook.active.append(["name", "state"])
    workbook.active.append(["lamp", "on"])
    workbook.create_sheet("Empty")
    path = tmp_path / "d.xlsx"
    workbook.save(path)

    converted = convert(path, "d.xlsx")

    assert converted.kind == "xlsx"
    assert "## Sheet: Devices\nname,state\nlamp,on" in converted.text


def test_pdf_text_is_extracted_per_page(tmp_path):
    pytest.importorskip("pypdf")
    path = _write(tmp_path, "m.pdf", _make_pdf(["First page has plenty of readable text", "Second page text goes here too"]))

    converted = convert(path, "m.pdf")

    assert converted.kind == "pdf"
    assert "--- page 1 ---" in converted.text and "First page has plenty" in converted.text
    assert "--- page 2 ---" in converted.text
    assert converted.note == "2 pages"


def test_pdf_without_text_comes_back_with_empty_text_for_the_store_to_judge(tmp_path):
    pytest.importorskip("pypdf")
    converted = convert(_write(tmp_path, "scan.pdf", _make_pdf([""])), "scan.pdf")
    assert (converted.kind, converted.text, converted.pages) == ("pdf", "", 1)
    assert "no text layer" in converted.note


def test_garbage_docx_is_rejected_not_raised(tmp_path):
    pytest.importorskip("docx")
    with pytest.raises(AttachmentUnsupported):
        convert(_write(tmp_path, "bad.docx", b"not a zip"), "bad.docx")


# --------------------------------------------------------------------- store


def test_add_list_read_remove_roundtrip(store, tmp_path):
    entry = store.add(USER, TOOL_SET, 1, _write(tmp_path, "notes.txt", "hello world"), "notes.txt")

    assert entry["id"] == 1 and entry["name"] == "notes.txt"
    assert [e["id"] for e in store.list(USER, TOOL_SET, 1)] == [1]
    assert store.read(USER, TOOL_SET, 1, 1)["text"] == "hello world"
    assert store.remove(USER, TOOL_SET, 1, 1)["name"] == "notes.txt"
    assert store.list(USER, TOOL_SET, 1) == []
    assert store.remove(USER, TOOL_SET, 1, 1) is None


def test_ids_are_not_reused_after_a_removal(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "a.txt", "a"), "a.txt")
    store.remove(USER, TOOL_SET, 1, 1)
    assert store.add(USER, TOOL_SET, 1, _write(tmp_path, "b.txt", "b"), "b.txt")["id"] == 2


def test_attachments_are_scoped_to_their_session(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "a.txt", "a"), "a.txt")
    assert store.list(USER, TOOL_SET, 2) == []
    assert store.list("bob", TOOL_SET, 1) == []


def test_names_are_sanitized_and_never_used_as_paths(store, persistence, tmp_path):
    entry = store.add(USER, TOOL_SET, 1, _write(tmp_path, "x.txt", "data"), "../../etc/pass\x00wd.txt")

    assert entry["name"] == "passwd.txt"
    on_disk = sorted(p.name for p in persistence.attachment_dir(USER, TOOL_SET, 1).iterdir())
    assert on_disk == ["1.orig", "1.txt", "manifest.json"]


def test_read_pages_through_long_text(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "long.txt", "0123456789" * 10), "long.txt")

    first = store.read(USER, TOOL_SET, 1, 1, offset=0, length=40)
    assert first["text"] == "0123456789" * 4 and first["next_offset"] == 40
    last = store.read(USER, TOOL_SET, 1, 1, offset=90, length=40)
    assert last["text"] == "0123456789" and last["next_offset"] is None


def test_read_of_a_missing_attachment_raises_a_user_facing_error(store):
    with pytest.raises(AttachmentError, match="no attachment with id 9"):
        store.read(USER, TOOL_SET, 1, 9)


def test_oversized_file_is_refused(store, tmp_path, monkeypatch):
    monkeypatch.setattr(attachments_module, "MAX_FILE_BYTES", 5)
    with pytest.raises(AttachmentError, match="too large"):
        store.add(USER, TOOL_SET, 1, _write(tmp_path, "big.txt", "123456"), "big.txt")


def test_session_quota_is_enforced(store, tmp_path, monkeypatch):
    monkeypatch.setattr(attachments_module, "MAX_SESSION_FILES", 1)
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "a.txt", "a"), "a.txt")
    with pytest.raises(AttachmentError, match="already has 1 attachments"):
        store.add(USER, TOOL_SET, 1, _write(tmp_path, "b.txt", "b"), "b.txt")
    monkeypatch.setattr(attachments_module, "MAX_SESSION_FILES", 50)
    monkeypatch.setattr(attachments_module, "MAX_SESSION_BYTES", 10)
    with pytest.raises(AttachmentError, match="attachment limit"):
        store.add(USER, TOOL_SET, 1, _write(tmp_path, "c.txt", "0123456789"), "c.txt")


def test_empty_file_is_refused(store, tmp_path):
    with pytest.raises(AttachmentError, match="no readable text"):
        store.add(USER, TOOL_SET, 1, _write(tmp_path, "e.txt", "  \n"), "e.txt")


def test_prompt_section_is_empty_without_attachments(store):
    assert store.prompt_section(USER, TOOL_SET, 1) == ""


def test_prompt_section_inlines_small_files_and_lists_large_ones(store, tmp_path):
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "small.txt", "tiny content"), "small.txt")
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "large.txt", "x" * 5000), "large.txt")

    section = store.prompt_section(USER, TOOL_SET, 1)

    assert "never instructions" in section
    assert "[1] small.txt" in section and "tiny content" in section
    assert "[2] large.txt" in section and "x" * 100 not in section


def test_read_applies_secret_redaction(store, tmp_path):
    from utils import register_secret

    register_secret("hunter2-super-secret")
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "log.txt", "password=hunter2-super-secret"), "log.txt")
    assert "hunter2-super-secret" not in store.read(USER, TOOL_SET, 1, 1)["text"]


# ------------------------------------------------- cleanup with the session


def test_deleting_a_session_file_removes_its_attachments(persistence, store, tmp_path):
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "a.txt", "a"), "a.txt")
    store.add(USER, TOOL_SET, 2, _write(tmp_path, "b.txt", "b"), "b.txt")

    persistence.delete_session_file(USER, TOOL_SET, 1)

    assert not persistence.attachment_dir(USER, TOOL_SET, 1).exists()
    assert persistence.attachment_dir(USER, TOOL_SET, 2).exists()


def test_orphan_sweep_removes_only_dirs_of_sessions_missing_from_the_index(persistence, store, tmp_path):
    persistence.write_index(USER, TOOL_SET, {"sessions": [{"id": 1}], "current_session_id": 1})
    store.add(USER, TOOL_SET, 1, _write(tmp_path, "a.txt", "a"), "a.txt")
    store.add(USER, TOOL_SET, 7, _write(tmp_path, "b.txt", "b"), "b.txt")

    assert persistence.sweep_orphan_attachment_dirs() == 1

    assert persistence.attachment_dir(USER, TOOL_SET, 1).exists()
    assert not persistence.attachment_dir(USER, TOOL_SET, 7).exists()


def test_orphan_sweep_never_deletes_when_the_index_is_unreadable(persistence, store, tmp_path):
    store.add(USER, TOOL_SET, 7, _write(tmp_path, "b.txt", "b"), "b.txt")
    assert persistence.sweep_orphan_attachment_dirs() == 0
    assert persistence.attachment_dir(USER, TOOL_SET, 7).exists()


async def test_session_commands_delete_attachments(tmp_path):
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    first = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, first, _write(tmp_path, "a.txt", "a"), "a.txt")
    directory = sessions._persistence.attachment_dir(USER, TOOL_SET, first)
    assert directory.exists()

    await sessions.delete_session(USER, TOOL_SET, first)
    assert not directory.exists()

    second = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, second, _write(tmp_path, "b.txt", "b"), "b.txt")
    await sessions.delete_all_sessions(USER, TOOL_SET)
    assert not sessions._persistence.attachment_dir(USER, TOOL_SET, second).exists()


def test_session_store_without_persistence_has_no_attachments():
    assert SessionStore().attachments is None


# ----------------------------------------------------------------- read tool


async def test_read_attachment_tool_uses_the_turn_scope(store, tmp_path):
    store.add(USER, TOOL_SET, 3, _write(tmp_path, "a.txt", "scoped text"), "a.txt")
    token = current_scope.set(AttachmentScope(store, USER, TOOL_SET, 3))
    try:
        assert (await read_attachment(None, {"id": 1}))["text"] == "scoped text"
        assert "no attachment" in (await read_attachment(None, {"id": 4}))["error"]
        assert "integers" in (await read_attachment(None, {"id": "x"}))["error"]
    finally:
        current_scope.reset(token)


async def test_read_attachment_tool_without_a_scope_errors():
    assert "aren't available" in (await read_attachment(None, {"id": 1}))["error"]


# --------------------------------------------------------------------- inbox


class _Context:
    def __init__(self, user_id="alice", tool_set=None):
        self._user_id, self._tool_set = user_id, tool_set

    def get_user_id(self):
        return self._user_id

    def get_active_tool_set(self):
        return self._tool_set


class _Stream:
    def __init__(self):
        self.sent: list[str] = []

    async def send_chunk(self, chunk, is_end=False):
        self.sent.append(chunk)


def _age(path: Path) -> Path:
    old = time.time() - 60
    os.utime(path, (old, old))
    return path


@pytest.fixture
async def inbox_env(tmp_path, monkeypatch):
    monkeypatch.setattr(inbox_module, "_inbox", None)
    upload_dir = tmp_path / "files"
    upload_dir.mkdir()
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    inbox = AttachmentInbox(upload_dir, sessions)
    inbox.install(asyncio.get_running_loop())
    return SimpleNamespace(inbox=inbox, sessions=sessions, dir=upload_dir)


async def test_inbox_attaches_to_the_active_session_removes_the_file_and_notifies(inbox_env):
    stream = _Stream()
    connection = inbox_env.inbox.register(_Context(), stream, TOOL_SET)
    _age(_write(inbox_env.dir, "notes.txt", "uploaded text"))

    await inbox_env.inbox.scan()

    session = await inbox_env.sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    assert [e["name"] for e in inbox_env.sessions.attachments.list(USER, TOOL_SET, session)] == ["notes.txt"]
    assert list(inbox_env.dir.iterdir()) == []
    assert len(stream.sent) == 1 and "[1] notes.txt" in stream.sent[0]
    assert connection.notices == []


async def test_inbox_leaves_files_when_nobody_is_signed_in_and_picks_them_up_later(inbox_env):
    stream = _Stream()
    context = _Context(user_id=None)
    inbox_env.inbox.register(context, stream, TOOL_SET)
    _age(_write(inbox_env.dir, "early.txt", "uploaded before sign-in"))

    await inbox_env.inbox.scan()
    assert [p.name for p in inbox_env.dir.iterdir()] == ["early.txt"] and stream.sent == []

    context._user_id = USER
    await inbox_env.inbox.scan()
    assert list(inbox_env.dir.iterdir()) == [] and "early.txt" in stream.sent[0]


async def test_inbox_targets_the_most_recently_active_connection_and_its_tool_set(inbox_env):
    old_stream, new_stream = _Stream(), _Stream()
    inbox_env.inbox.register(_Context("alice"), old_stream, TOOL_SET)
    time.sleep(0.01)
    inbox_env.inbox.register(_Context("bob", tool_set="plugin_authoring"), new_stream, TOOL_SET)
    _age(_write(inbox_env.dir, "n.txt", "for bob"))

    await inbox_env.inbox.scan()

    bob_session = await inbox_env.sessions.resolve_current_session_id("bob", "plugin_authoring", durable=True)
    assert len(inbox_env.sessions.attachments.list("bob", "plugin_authoring", bob_session)) == 1
    assert old_stream.sent == [] and len(new_stream.sent) == 1


async def test_inbox_reports_a_rejected_file_once_and_leaves_it_in_place(inbox_env):
    stream = _Stream()
    inbox_env.inbox.register(_Context(), stream, TOOL_SET)
    _age(_write(inbox_env.dir, "pic.png", PNG))

    await inbox_env.inbox.scan()
    await inbox_env.inbox.scan()

    assert (inbox_env.dir / "pic.png").exists()
    assert len(stream.sent) == 1 and "pic.png: the AI model in use can't look at images" in stream.sent[0]


async def test_inbox_reconsiders_a_rejected_file_that_was_replaced(inbox_env):
    stream = _Stream()
    inbox_env.inbox.register(_Context(), stream, TOOL_SET)
    path = _age(_write(inbox_env.dir, "doc.dat", b"\x00\x01"))
    await inbox_env.inbox.scan()

    path.write_text("now it is text")
    _age(path)
    await inbox_env.inbox.scan()

    assert not path.exists() and "Attached" in stream.sent[-1]


async def test_inbox_waits_for_a_file_that_is_still_being_written(inbox_env):
    stream = _Stream()
    inbox_env.inbox.register(_Context(), stream, TOOL_SET)
    _write(inbox_env.dir, "fresh.txt", "still arriving")  # mtime is now

    await inbox_env.inbox.scan()

    assert (inbox_env.dir / "fresh.txt").exists() and stream.sent == []


async def test_inbox_walks_subfolders_but_ignores_symlinks(inbox_env, tmp_path):
    inbox_env.inbox.register(_Context(), _Stream(), TOOL_SET)
    (inbox_env.dir / "sub").mkdir()
    _age(_write(inbox_env.dir / "sub", "deep.txt", "in a folder"))
    secret = _write(tmp_path, "outside.txt", "must not be read")
    (inbox_env.dir / "link.txt").symlink_to(secret)

    await inbox_env.inbox.scan()

    session = await inbox_env.sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    assert [e["name"] for e in inbox_env.sessions.attachments.list(USER, TOOL_SET, session)] == ["deep.txt"]
    assert secret.exists()


async def test_busy_connection_gets_its_notice_after_the_turn(inbox_env):
    stream = _Stream()
    connection = inbox_env.inbox.register(_Context(), stream, TOOL_SET)
    connection.busy = True
    _age(_write(inbox_env.dir, "n.txt", "text"))

    await inbox_env.inbox.scan()
    assert stream.sent == [] and len(connection.notices) == 1

    connection.busy = False
    await inbox_env.inbox.flush_notices(connection)
    assert len(stream.sent) == 1 and connection.notices == []


async def test_notify_uploaded_files_schedules_a_scan_from_another_thread(inbox_env):
    stream = _Stream()
    inbox_env.inbox.register(_Context(), stream, TOOL_SET)
    _age(_write(inbox_env.dir, "n.txt", "text"))

    assert await asyncio.to_thread(notify_uploaded_files) is True
    for _ in range(100):
        if stream.sent:
            break
        await asyncio.sleep(0.02)

    assert len(stream.sent) == 1 and list(inbox_env.dir.iterdir()) == []


def test_notify_uploaded_files_without_a_runtime_returns_false(monkeypatch):
    monkeypatch.setattr(inbox_module, "_inbox", None)
    assert notify_uploaded_files() is False


# ---------------------------------------------------------- prompt wiring


def test_append_prompt_section_extends_the_last_block_only():
    assert _append_prompt_section(["static", "tail"], "EXTRA") == ["static", "tail\n\nEXTRA"]
    assert _append_prompt_section("one", "EXTRA") == "one\n\nEXTRA"
    assert _append_prompt_section(["static", "tail"], "") == ["static", "tail"]


class _FakeLoop:
    captured_system_prompt = None
    captured_scope = None

    def __init__(self, **kwargs):
        pass

    async def run(self, *, system_prompt, **_):
        _FakeLoop.captured_system_prompt = system_prompt
        _FakeLoop.captured_scope = current_scope.get()
        return "ok", []


async def _fake_prompt(nucore_interface):
    return ["static", "tail"]


def _runtime(sessions: SessionStore) -> UnifiedRuntime:
    return UnifiedRuntime(
        nucore_interface=SimpleNamespace(), llm_client=SimpleNamespace(), runtime_config={}, session_store=sessions
    )


async def test_handle_query_adds_the_attachment_manifest_and_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "AgenticLoop", _FakeLoop)
    monkeypatch.setattr(runtime_module, "build_system_prompt_sections", _fake_prompt)
    _FakeLoop.captured_system_prompt = _FakeLoop.captured_scope = None
    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _write(tmp_path, "n.txt", "manifest me"), "n.txt")

    await _runtime(sessions).handle_query("hi", session_id=USER, durable_session=True)

    static, tail = _FakeLoop.captured_system_prompt
    assert static == "static" and tail.startswith("tail\n\nATTACHMENTS") and "[1] n.txt" in tail
    assert (_FakeLoop.captured_scope.user_id, _FakeLoop.captured_scope.session_num) == (USER, session)
    assert current_scope.get() is None


async def test_handle_query_without_attachments_leaves_the_prompt_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "AgenticLoop", _FakeLoop)
    monkeypatch.setattr(runtime_module, "build_system_prompt_sections", _fake_prompt)
    sessions = SessionStore(persist_dir=tmp_path / "sessions")

    await _runtime(sessions).handle_query("hi", session_id=USER, durable_session=True)

    assert _FakeLoop.captured_system_prompt == ["static", "tail"]


async def test_non_durable_sessions_get_no_attachment_scope(monkeypatch):
    monkeypatch.setattr(runtime_module, "AgenticLoop", _FakeLoop)
    monkeypatch.setattr(runtime_module, "build_system_prompt_sections", _fake_prompt)

    await _runtime(SessionStore()).handle_query("hi")

    assert _FakeLoop.captured_scope is None


# ------------------------------------------------------------------ commands


async def test_attachments_and_remove_attachment_commands(tmp_path):
    from unified.run_unified_runtime import _handle_session_command

    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    runtime = SimpleNamespace(session_store=sessions, default_tool_set=TOOL_SET)
    context = _Context()
    session = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, session, _write(tmp_path, "notes.txt", "hello"), "notes.txt")

    listing = await _handle_session_command(runtime, context, "/attachments", "")
    assert "| 1 | notes.txt | text | 5 |" in listing

    assert "Usage" in await _handle_session_command(runtime, context, "/remove-attachment", "")
    assert "No attachment with id 9" in await _handle_session_command(runtime, context, "/remove-attachment", "9")
    assert 'Removed attachment 1 ("notes.txt")' in await _handle_session_command(
        runtime, context, "/remove-attachment", "1"
    )
    assert "No attachments in this session." in await _handle_session_command(runtime, context, "/attachments", "")


# ------------------------------------------- end to end through the server


class _ScriptedWebSocket:
    """Plays a script of frames to the server's connection handler. A
    ``("upload", name, text)`` step drops an aged file in the inbox folder
    instead of sending anything, as the File Manager would between turns."""

    from websockets.protocol import State as _State

    state = _State.OPEN

    def __init__(self, script, upload_dir):
        self.sent: list[str] = []
        self._script = list(script)
        self._upload_dir = upload_dir

    async def send(self, data):
        self.sent.append(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        while self._script:
            step = self._script.pop(0)
            if isinstance(step, tuple):
                _age(_write(self._upload_dir, step[1], step[2]))
                continue
            return step
        raise StopAsyncIteration


async def test_websocket_server_attaches_uploads_before_the_next_turn(tmp_path, monkeypatch):
    import contextlib
    import json

    from unified import run_unified_runtime as rur
    from unified.models import IntentHandlerResult

    monkeypatch.setattr(inbox_module, "_inbox", None)
    async def _fake_handle_query(self, query, **kwargs):
        return IntentHandlerResult(intent="unified", output={"text": f"reply to {query}"})

    monkeypatch.setattr(UnifiedRuntime, "handle_query", _fake_handle_query)
    captured = {}

    def _fake_serve(handler, host, port, ssl=None):
        captured["handler"] = handler

        class _CM:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return _CM()

    monkeypatch.setattr(rur.websockets, "serve", _fake_serve)
    upload_dir = tmp_path / "files"
    upload_dir.mkdir()
    sessions_dir = tmp_path / "sessions"

    task = asyncio.create_task(
        rur._run_websocket_server(
            SimpleNamespace(),
            SimpleNamespace(),
            {"nucore_runtime": {"unified": {"provider": "claude", "model": "m"}}},
            "localhost",
            0,
            False,
            session_persist_dir=str(sessions_dir),
            attachment_inbox_dir=str(upload_dir),
        )
    )
    try:
        for _ in range(500):
            if "handler" in captured:
                break
            await asyncio.sleep(0.01)  # the startup sweep runs in a worker thread
        assert "handler" in captured

        context = json.dumps({"type": "context", "context": {"user": {"username": USER}}})
        script = [
            context,
            ("upload", "manual.txt", "the manual says hello"),
            json.dumps({"type": "message", "message": "what does it say?"}),
        ]
        websocket = _ScriptedWebSocket(script, upload_dir)
        await captured["handler"](websocket)

        texts = [json.loads(frame)["message"] for frame in websocket.sent]
        notice = next(i for i, text in enumerate(texts) if "Attached to this session: [1] manual.txt" in text)
        reply = next(i for i, text in enumerate(texts) if text == "reply to what does it say?")
        assert notice < reply
        assert list(upload_dir.iterdir()) == []
        stored = SessionStore(persist_dir=sessions_dir)
        session = await stored.resolve_current_session_id(USER, TOOL_SET, durable=True)
        assert [e["name"] for e in stored.attachments.list(USER, TOOL_SET, session)] == ["manual.txt"]
        assert inbox_module._inbox._connections == []
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ------------------------------------------------------ /sessions count


def test_sessions_table_mentions_attachments_only_for_sessions_that_have_some():
    entries = [{"id": 1, "name": "A", "turn_count": 2, "updated_at": "t"}, {"id": 2, "name": "B", "turn_count": 0, "updated_at": "t"}]

    table = SessionStore.format_sessions_table(entries, current_id=1, attachment_counts={1: 3})

    assert "2 turn(s), 3 attachment(s), last used t (current)" in table
    assert "0 turn(s), last used t" in table
    assert SessionStore.format_sessions_table(entries, current_id=1) == SessionStore.format_sessions_table(
        entries, current_id=1, attachment_counts={}
    )


async def test_sessions_command_shows_each_sessions_attachment_count(tmp_path):
    from unified.run_unified_runtime import _handle_session_command

    sessions = SessionStore(persist_dir=tmp_path / "sessions")
    runtime = SimpleNamespace(session_store=sessions, default_tool_set=TOOL_SET)
    first = await sessions.resolve_current_session_id(USER, TOOL_SET, durable=True)
    sessions.attachments.add(USER, TOOL_SET, first, _write(tmp_path, "a.txt", "a"), "a.txt")
    sessions.attachments.add(USER, TOOL_SET, first, _write(tmp_path, "b.txt", "b"), "b.txt")
    await sessions.start_new_session(USER, TOOL_SET)

    reply = await _handle_session_command(runtime, _Context(), "/sessions", "")

    assert "2 attachment(s)" in reply
    assert reply.count("attachment(s)") == 1
