from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from assistant.cli import followup
from assistant.errors import AssistantError
from assistant.human import (
    CHAT2_INSTRUCTIONS,
    HUMAN_GUIDANCE,
    SEARCH_PROMPT,
    first_words,
    human_prompt,
    search_prompt,
    strip_transcript,
    transcript_sample,
)


ROOT = Path(__file__).resolve().parents[2]


def _sample_words(count: int) -> str:
    return " ".join(f"word{index}" for index in range(count))


class HumanTranscriptTests(unittest.TestCase):
    def test_search_prompt_asks_for_a_goofy_on_topic_podcast(self) -> None:
        self.assertEqual(search_prompt(""), SEARCH_PROMPT)
        prompt = search_prompt("Write this essay.")
        self.assertTrue(prompt.startswith("Write this essay."))
        self.assertIn(SEARCH_PROMPT, prompt)

    def test_strip_removes_timestamps_and_speaker_names(self) -> None:
        raw = """WEBVTT

1
00:00:00,000 --> 00:00:02,000
Host: Hey everybody, welcome back.

2
00:00:02,500 --> 00:00:06,000
[00:00:03] Jane Doe: So today we are talking about volcanoes, which is honestly wild.
"""
        cleaned = strip_transcript(raw)
        self.assertNotIn("00:00", cleaned)
        self.assertNotIn("WEBVTT", cleaned)
        self.assertNotIn("Host:", cleaned)
        self.assertNotIn("Jane Doe:", cleaned)
        self.assertIn("Hey everybody, welcome back.", cleaned)
        self.assertIn("volcanoes", cleaned)
        self.assertIn("\n", cleaned)

    def test_human_prompt_uses_the_request_and_2000_words(self) -> None:
        transcript = "Host: [00:01] " + _sample_words(2500)
        prompt = human_prompt("Write this essay.", transcript)
        self.assertTrue(prompt.startswith("Write this essay. and follow the tone verbage and flow"))
        self.assertIn("Copy this sample's wording, rhythm, fillers, jokes, asides, and transitions.", prompt)
        self.assertIn("Do not clean it up into formal essay English:", prompt)
        sample = prompt.split("\n\n", 1)[1]
        self.assertEqual(len(sample.split()), 2000)
        self.assertEqual(first_words(_sample_words(2500), 2000).split()[-1], "word1999")
        self.assertNotIn("word2000", sample)
        self.assertNotIn("[00:01]", prompt)

    def test_missing_transcript_is_an_error(self) -> None:
        with self.assertRaises(AssistantError) as caught:
            transcript_sample("NO_TRANSCRIPT")
        self.assertEqual(caught.exception.code, "bad_response")
        with self.assertRaises(AssistantError):
            human_prompt("Write this essay.", "too short")

    def test_human_followup_keeps_chat1_and_hides_chat2(self) -> None:
        calls: list[dict[str, object]] = []

        def fake_complete(_client: object, payload: dict[str, object]) -> tuple[str, str]:
            calls.append(payload)
            if payload.get("instructions") == CHAT2_INSTRUCTIONS:
                return ("SPEAKER 1: [00:00:01] " + _sample_words(80), "resp_chat2")
            return ("Here is your essay.", "resp_chat1")

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
            example["classes_enabled"] = False
            config_path.write_text(json.dumps(example), encoding="utf-8")
            with (
                patch("assistant.cli.resolve_api_key", return_value="sk-test"),
                patch("assistant.cli.api.make_client", return_value=object()),
                patch("assistant.cli.api.complete", side_effect=fake_complete),
            ):
                result = followup("resp_chat1_prev", "Write this essay.", config_path, human=True)

        self.assertEqual(result["response_id"], "resp_chat1")
        self.assertEqual(result["text"], "Here is your essay.")
        self.assertEqual(len(calls), 2)
        chat2, chat1 = calls
        self.assertEqual(chat2["instructions"], CHAT2_INSTRUCTIONS)
        self.assertEqual(chat2["previous_response_id"], "resp_chat1_prev")
        self.assertIn(SEARCH_PROMPT, str(chat2["input"]))
        self.assertEqual(chat2["tools"][0]["type"], "web_search")
        self.assertEqual(chat1["previous_response_id"], "resp_chat1_prev")
        self.assertIn("Write this essay. and follow the tone verbage and flow", str(chat1["input"]))
        self.assertIn("Copy this sample's wording, rhythm, fillers, jokes, asides, and transitions.", str(chat1["input"]))
        self.assertIn(HUMAN_GUIDANCE, str(chat1["instructions"]))
        self.assertIn("word0", str(chat1["input"]))
        self.assertNotEqual(chat1.get("previous_response_id"), "resp_chat2")


if __name__ == "__main__":
    unittest.main()
