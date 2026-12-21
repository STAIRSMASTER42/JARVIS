"""Save and load popup chats on this Mac."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from assistant.classes import _assert_dedicated_folder
from assistant.errors import AssistantError, sanitize

_CHAT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_ROLES = {"user", "assistant", "error"}
_INDEX_NAME = "index.json"
_MAX_MESSAGES = 400
_MAX_TEXT = 120_000
_MAX_TITLE = 80


def chats_dir(classes_root: Path) -> Path:
    """Folder beside the classes folder, never inside a class."""
    classes = classes_root.resolve()
    path = (classes.parent / "chats").resolve()
    _assert_dedicated_folder(path)
    if path == classes or classes in path.parents or path in classes.parents:
        raise AssistantError("config_error", "Saved chats must stay outside the classes folder.")
    return path


def _index_path(classes_root: Path) -> Path:
    return chats_dir(classes_root) / _INDEX_NAME


def _chat_path(classes_root: Path, chat_id: str) -> Path:
    if not _CHAT_ID.match(chat_id or ""):
        raise AssistantError("bad_request", "That chat id is not valid.")
    return chats_dir(classes_root) / f"{chat_id}.json"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def chat_title(messages: list[dict[str, str]], fallback: str = "Chat") -> str:
    for message in messages:
        if message.get("role") == "user":
            text = " ".join(str(message.get("text") or "").split())
            if text:
                return text[:_MAX_TITLE]
    return fallback


def _clean_messages(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise AssistantError("bad_request", "A saved chat needs a list of messages.")
    messages: list[dict[str, str]] = []
    for item in raw[:_MAX_MESSAGES]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip()
        text = sanitize(str(item.get("text") or "")).strip()
        if role not in _ROLES or not text:
            continue
        if len(text) > _MAX_TEXT:
            text = text[:_MAX_TEXT]
        messages.append({"role": role, "text": text})
    return messages


def _read_index(classes_root: Path) -> dict[str, Any]:
    path = _index_path(classes_root)
    if path.is_symlink() or not path.is_file():
        return {"chats": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"chats": []}
    chats = data.get("chats") if isinstance(data, dict) else None
    if not isinstance(chats, list):
        return {"chats": []}
    return {"chats": chats}


def _write_index(classes_root: Path, chats: list[dict[str, Any]]) -> None:
    folder = chats_dir(classes_root)
    folder.mkdir(parents=True, exist_ok=True)
    path = _index_path(classes_root)
    if path.is_symlink():
        raise AssistantError("class_file", "The chat index cannot be a link.")
    path.write_text(json.dumps({"chats": chats}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def list_chats(classes_root: Path) -> list[dict[str, Any]]:
    """Return saved chats, newest first."""
    found: list[dict[str, Any]] = []
    for item in _read_index(classes_root)["chats"]:
        if not isinstance(item, dict):
            continue
        chat_id = str(item.get("id") or "")
        if not _CHAT_ID.match(chat_id):
            continue
        found.append(
            {
                "id": chat_id,
                "title": str(item.get("title") or "Chat"),
                "updated": str(item.get("updated") or ""),
                "model": str(item.get("model") or ""),
            }
        )
    found.sort(key=lambda item: item["updated"], reverse=True)
    return found


def load_chat(classes_root: Path, chat_id: str) -> dict[str, Any]:
    path = _chat_path(classes_root, chat_id)
    if path.is_symlink() or not path.is_file():
        raise AssistantError("bad_request", "That chat could not be found.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssistantError("bad_request", "That chat could not be read.") from exc
    if not isinstance(data, dict):
        raise AssistantError("bad_request", "That chat could not be read.")
    messages = _clean_messages(data.get("messages"))
    return {
        "id": chat_id,
        "title": str(data.get("title") or chat_title(messages)),
        "updated": str(data.get("updated") or ""),
        "model": str(data.get("model") or ""),
        "response_id": str(data.get("response_id") or ""),
        "human": bool(data.get("human")),
        "messages": messages,
    }


def save_chat(classes_root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AssistantError("bad_request", "A saved chat needs an object.")
    chat_id = str(payload.get("id") or "").strip() or _now()
    path = _chat_path(classes_root, chat_id)
    messages = _clean_messages(payload.get("messages"))
    if not messages:
        raise AssistantError("bad_request", "There is no chat to save.")
    title = " ".join(str(payload.get("title") or "").split()) or chat_title(messages)
    record = {
        "id": chat_id,
        "title": title[:_MAX_TITLE],
        "updated": _now(),
        "model": str(payload.get("model") or ""),
        "response_id": str(payload.get("response_id") or ""),
        "human": bool(payload.get("human")),
        "messages": messages,
    }
    folder = chats_dir(classes_root)
    folder.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise AssistantError("class_file", "A saved chat cannot be a link.")
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    index = [item for item in list_chats(classes_root) if item["id"] != chat_id]
    index.append(
        {
            "id": record["id"],
            "title": record["title"],
            "updated": record["updated"],
            "model": record["model"],
        }
    )
    index.sort(key=lambda item: item["updated"], reverse=True)
    _write_index(classes_root, index)
    return record
