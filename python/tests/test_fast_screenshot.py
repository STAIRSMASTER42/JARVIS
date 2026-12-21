from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from assistant.cli import analyze
from assistant.config import FAST_MODEL
from assistant.errors import AssistantError
from assistant.writing import TOPIC_INSTRUCTIONS


ROOT = Path(__file__).resolve().parents[2]
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


class FastScreenshotTests(unittest.TestCase):
    def test_fast_screenshot_sends_local_text_instead_of_the_image(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_complete(_client: object, payload: dict[str, object]) -> tuple[str, str]:
            calls.append(payload)
            if payload.get("instructions") == TOPIC_INSTRUCTIONS:
                return ('{"topic":"voting","writing":""}', "resp_topic")
            return ("The answer is on the screen.", "resp_fast")

        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "shot.png"
            image.write_bytes(TINY_PNG)
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            config_path = Path(directory) / "config.json"
            example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
            example["classes_enabled"] = False
            example["classes_dir"] = str(classes_root)
            config_path.write_text(json.dumps(example), encoding="utf-8")
            with (
                patch("assistant.cli.resolve_api_key", return_value="sk-test"),
                patch("assistant.cli.api.make_client", return_value=object()),
                patch("assistant.cli.api.complete", side_effect=fake_complete),
                patch("assistant.cli.read_image", return_value="Question 3. Should voting be compulsory?"),
                patch("assistant.cli.prepare_image") as prepare,
            ):
                result = analyze(
                    image,
                    config_path,
                    keep_image=True,
                    note="Answer the question.",
                    model="fast",
                )

        self.assertEqual(result["text"], "The answer is on the screen.")
        self.assertEqual(result["response_id"], "resp_fast")
        prepare.assert_not_called()
        chat = calls[-1]
        self.assertEqual(chat["model"], FAST_MODEL)
        self.assertEqual(chat["service_tier"], "fast")
        self.assertIsInstance(chat["input"], str)
        self.assertIn("Answer the question.", str(chat["input"]))
        self.assertIn("Text read from the screenshot:", str(chat["input"]))
        self.assertIn("Question 3. Should voting be compulsory?", str(chat["input"]))
        self.assertNotIn("input_image", json.dumps(chat))

    def test_fast_screenshot_without_text_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "shot.png"
            image.write_bytes(TINY_PNG)
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            config_path = Path(directory) / "config.json"
            example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
            example["classes_enabled"] = False
            example["classes_dir"] = str(classes_root)
            config_path.write_text(json.dumps(example), encoding="utf-8")
            with (
                patch("assistant.cli.resolve_api_key", return_value="sk-test"),
                patch("assistant.cli.api.make_client", return_value=object()),
                patch("assistant.cli.read_image", return_value="   "),
            ):
                with self.assertRaises(AssistantError) as caught:
                    analyze(image, config_path, keep_image=True, model="fast")
        self.assertEqual(caught.exception.code, "ocr_error")
        self.assertIn("No text found", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
