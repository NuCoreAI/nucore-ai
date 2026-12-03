"""Provider-neutral references to attached files inside a message's content,
and the shared logic every adapter uses to turn them into its own native
image/PDF blocks.

A reference carries a *path*, never the file's bytes: the conversation log,
token estimates and prompt log stay small, and the bytes are only read (and
base64-encoded) at the moment an adapter builds the actual request. Every
adapter resolves references itself, in its own request-building step, so a
reference never reaches a provider API.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

BLOCK_TYPE = "nucore_attachment"
PDF_MEDIA_TYPE = "application/pdf"


@dataclass(frozen=True)
class AttachmentCaps:
    """What the model behind a profile can be shown natively."""

    images: bool = False
    pdf: bool = False


def caps_from_llm_config(config: dict[str, Any] | None) -> AttachmentCaps:
    cfg = config or {}
    return AttachmentCaps(images=bool(cfg.get("supports_images")), pdf=bool(cfg.get("supports_pdf")))


def make_ref(*, attachment_id: int, kind: str, media_type: str, name: str, path: str) -> dict[str, Any]:
    return {"type": BLOCK_TYPE, "id": attachment_id, "kind": kind, "media_type": media_type, "name": name, "path": path}


def is_ref(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == BLOCK_TYPE


def has_refs(content: Any) -> bool:
    return isinstance(content, list) and any(is_ref(block) for block in content)


def _kind_label(ref: dict[str, Any]) -> str:
    return "PDF" if ref.get("kind") == "pdf" else str(ref.get("kind", "file"))


def _label(ref: dict[str, Any]) -> str:
    return f"Attached {_kind_label(ref)} [{ref.get('id')}] {ref.get('name')}:"


def _unavailable(ref: dict[str, Any], reason: str) -> str:
    return f"[Attached {_kind_label(ref)} [{ref.get('id')}] {ref.get('name')} -- {reason}]"


def _allowed(ref: dict[str, Any], caps: AttachmentCaps) -> bool:
    return (ref.get("kind") == "image" and caps.images) or (ref.get("kind") == "pdf" and caps.pdf)


def _read_base64(ref: dict[str, Any]) -> str | None:
    try:
        return base64.b64encode(Path(ref["path"]).read_bytes()).decode("ascii")
    except (OSError, KeyError):
        return None


def expand_content(
    content: list[Any],
    caps: AttachmentCaps,
    native_block: Callable[[dict[str, Any], str], dict[str, Any]],
    text_block: Callable[[str], dict[str, Any]],
) -> list[Any]:
    """Replace each reference in *content* with ``text_block(label)`` followed
    by ``native_block(ref, base64_data)``; a reference the model can't be
    shown (unsupported kind, or the file is gone) becomes a short text note
    instead, so the request never fails over an attachment."""
    expanded: list[Any] = []
    for block in content:
        if not is_ref(block):
            # The turn's own text arrives as a neutral {"type": "text"} block; give it
            # the provider's spelling too (e.g. Responses' "input_text").
            is_text = isinstance(block, dict) and block.get("type") == "text"
            expanded.append(text_block(str(block.get("text", ""))) if is_text else block)
            continue
        if not _allowed(block, caps):
            expanded.append(text_block(_unavailable(block, f"the current AI model can't view {_kind_label(block)} files")))
            continue
        data = _read_base64(block)
        if data is None:
            expanded.append(text_block(_unavailable(block, "the file is no longer available")))
            continue
        expanded.append(text_block(_label(block)))
        expanded.append(native_block(block, data))
    return expanded


def flatten_content(content: list[Any]) -> str:
    """Plain-text form of *content* for a provider/path that can't take blocks:
    text blocks joined, each reference replaced by a short note."""
    parts: list[str] = []
    for block in content:
        if is_ref(block):
            parts.append(_unavailable(block, f"the current AI model can't view {_kind_label(block)} files"))
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
        elif isinstance(block, str):
            parts.append(block)
        else:
            parts.append(json.dumps(block, ensure_ascii=False, default=str))
    return "\n\n".join(part for part in parts if part)


def delivered_note(refs: list[dict[str, Any]]) -> str:
    """What replaces the references once the turn that carried them is over, so
    later turns know the model was shown those files (and can't see them again)."""
    shown = ", ".join(f"{_kind_label(ref)} [{ref.get('id')}] {ref.get('name')}" for ref in refs)
    return f"[Attached to this message and shown to you: {shown}]"
