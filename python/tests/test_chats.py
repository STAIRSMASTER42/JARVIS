from __future__ import annotations

import json
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from assistant.chats import chats_dir, list_chats, load_chat, save_chat
from assistant.cli import main
from assistant.errors import AssistantError


class ChatStoreTests(unittest.TestCase):
    def test_chat_can_be_saved_listed_and_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            saved = save_chat(
                classes_root,
                {
                    "id": "chat-1",
                    "model": "gpt-6-astra",
                    "response_id": "resp_123",
                    "human": True,
                    "messages": [
                        {"role": "user", "text": "Would you favor compulsory voting?"},
                        {"role": "assistant", "text": "I would not."},
                    ],
                },
            )
            self.assertEqual(saved["title"], "Would you favor compulsory voting?")
            listed = list_chats(classes_root)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["id"], "chat-1")
            loaded = load_chat(classes_root, "chat-1")
            self.assertEqual(loaded["response_id"], "resp_123")
            self.assertTrue(loaded["human"])
            self.assertEqual(loaded["messages"][1]["text"], "I would not.")

    def test_empty_or_invalid_chat_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            with self.assertRaises(AssistantError):
                save_chat(classes_root, {"id": "chat-2", "messages": []})
            with self.assertRaises(AssistantError):
                load_chat(classes_root, "../secret")
            with self.assertRaises(AssistantError):
                load_chat(classes_root, "missing")

    def test_chats_stay_beside_the_classes_folder(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            self.assertEqual(chats_dir(classes_root), (Path(directory) / "chats").resolve())

    def test_cli_lists_and_loads_a_saved_chat(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            config_path = Path(directory) / "config.json"
            example = json.loads((Path(__file__).resolve().parents[2] / "config.example.json").read_text(encoding="utf-8"))
            example["classes_dir"] = str(classes_root)
            config_path.write_text(json.dumps(example), encoding="utf-8")
            chat_file = Path(directory) / "chat.json"
            chat_file.write_text(
                json.dumps(
                    {
                        "id": "chat-cli",
                        "messages": [{"role": "user", "text": "Hello Jarvis"}],
                    }
                ),
                encoding="utf-8",
            )
            with patch("sys.stdout", new=StringIO()):
                self.assertEqual(main(["chats", "--config", str(config_path), "save", "--file", str(chat_file)]), 0)
                self.assertEqual(main(["chats", "--config", str(config_path), "list"]), 0)
                self.assertEqual(main(["chats", "--config", str(config_path), "load", "--id", "chat-cli"]), 0)
            loaded = load_chat(classes_root, "chat-cli")
            self.assertEqual(loaded["messages"][0]["text"], "Hello Jarvis")


if __name__ == "__main__":
    unittest.main()
