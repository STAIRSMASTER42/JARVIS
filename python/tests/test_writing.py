from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from assistant.cli import followup
from assistant.writing import (
    TOPIC_INSTRUCTIONS,
    extracted_writing,
    list_topics,
    lookup_writing,
    save_prompt,
    topic_label,
    topic_slug,
    writing_dir,
)


ROOT = Path(__file__).resolve().parents[2]


class WritingLibraryTests(unittest.TestCase):
    def test_topic_label_and_slug(self) -> None:
        self.assertEqual(topic_label("Compulsory Voting.\n"), "compulsory voting")
        self.assertEqual(topic_slug("Compulsory Voting"), "compulsory-voting")
        self.assertEqual(topic_label(""), "unsorted")
        topic, writing = extracted_writing(
            '{"topic":"compulsory voting","writing":"I would not favor compulsory voting."}'
        )
        self.assertEqual(topic, "compulsory voting")
        self.assertEqual(writing, "I would not favor compulsory voting.")
        self.assertEqual(
            extracted_writing('{"topic":"compulsory voting","writing":""}'),
            ("compulsory voting", ""),
        )
        self.assertEqual(extracted_writing("compulsory voting"), ("unsorted", ""))

    def test_saved_prompts_can_be_looked_up_by_topic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            classes_root = Path(directory) / "classes"
            classes_root.mkdir()
            first = save_prompt(classes_root, "I would not favor compulsory voting.", "Compulsory Voting")
            save_prompt(classes_root, "Enforcement would be messy.", "compulsory voting")
            save_prompt(classes_root, "Photosynthesis uses light.", "biology")

            samples = lookup_writing(classes_root, "compulsory voting")
            self.assertEqual(len(samples), 2)
            self.assertEqual(samples[0]["text"], "I would not favor compulsory voting.")
            self.assertEqual(samples[1]["text"], "Enforcement would be messy.")
            self.assertTrue(first.is_file())
            self.assertEqual(writing_dir(classes_root), (Path(directory) / "writing").resolve())
            self.assertEqual(lookup_writing(classes_root, "history"), [])

            topics = {item["slug"]: item for item in list_topics(classes_root)}
            self.assertEqual(topics["compulsory-voting"]["count"], 2)
            self.assertEqual(topics["biology"]["label"], "biology")

    def test_followup_labels_and_saves_the_prompt(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_complete(_client: object, payload: dict[str, object]) -> tuple[str, str]:
            calls.append(payload)
            if payload.get("instructions") == TOPIC_INSTRUCTIONS:
                return (
                    '{"topic":"compulsory voting","writing":"I would not favor compulsory voting."}',
                    "resp_topic",
                )
            return ("Here is the answer.", "resp_chat1")

        with tempfile.TemporaryDirectory() as directory:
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
            ):
                result = followup(
                    "resp_prev",
                    "draft it. Would you favor compulsory voting? I would not favor compulsory voting.",
                    config_path,
                    human=False,
                )

            self.assertEqual(result["text"], "Here is the answer.")
            self.assertEqual(result["response_id"], "resp_chat1")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["instructions"], TOPIC_INSTRUCTIONS)
            self.assertNotIn("previous_response_id", calls[0])
            self.assertNotEqual(result["response_id"], "resp_topic")
            samples = lookup_writing(classes_root, "compulsory voting")
            self.assertEqual(len(samples), 1)
            self.assertEqual(samples[0]["text"], "I would not favor compulsory voting.")
            self.assertNotIn("Would you favor compulsory voting?", samples[0]["text"])
            self.assertNotIn("draft it", samples[0]["text"])

    def test_assignment_prompt_without_user_writing_is_not_saved(self) -> None:
        def fake_complete(_client: object, payload: dict[str, object]) -> tuple[str, str]:
            if payload.get("instructions") == TOPIC_INSTRUCTIONS:
                return ('{"topic":"compulsory voting","writing":""}', "resp_topic")
            return ("Here is the answer.", "resp_chat1")

        with tempfile.TemporaryDirectory() as directory:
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
            ):
                followup(
                    "",
                    "Would you favor compulsory voting? How difficult might it be to enforce such a law?",
                    config_path,
                    human=False,
                )
            self.assertEqual(list_topics(classes_root), [])
            self.assertEqual(lookup_writing(classes_root, "compulsory voting"), [])


if __name__ == "__main__":
    unittest.main()
