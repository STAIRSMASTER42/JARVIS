from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from assistant.cli import followup
from assistant.errors import AssistantError
from assistant.writing import TOPIC_INSTRUCTIONS
from assistant.human import (
    CHAT2_INSTRUCTIONS,
    HUMAN_GUIDANCE,
    HUMAN_RESTYLE,
    SEARCH_PROMPT,
    candidate_urls,
    first_words,
    human_instructions,
    human_prompt,
    looks_spoken,
    search_prompt,
    strip_transcript,
    transcript_from_chat2,
    transcript_from_page,
    transcript_sample,
    transcript_url,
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
        self.assertTrue(
            prompt.startswith(
                "Write this essay.\n\ntry to sound human by following this conversational tone in your post"
            )
        )
        self.assertNotIn("Copy this sample's wording", prompt)
        sample = prompt.split("try to sound human by following this conversational tone in your post\n\n", 1)[1]
        self.assertEqual(len(sample.split()), 2000)
        self.assertEqual(first_words(_sample_words(2500), 2000).split()[-1], "word1999")
        self.assertNotIn("word2000", sample)
        self.assertNotIn("[00:01]", prompt)

    def test_chat2_url_and_page_transcript_are_read(self) -> None:
        self.assertEqual(
            transcript_url("https://freakonomics.com/podcast/we-the-sheeple/"),
            "https://freakonomics.com/podcast/we-the-sheeple/",
        )
        self.assertEqual(
            candidate_urls(
                "NO_TRANSCRIPT\n\nSources:\n"
                "- Show notes (https://example.com/notes)\n"
                "- Episode (https://example.com/episode-transcript)"
            ),
            [
                "https://example.com/episode-transcript",
                "https://example.com/notes",
            ],
        )
        html = """
        <html><body>
        <h1>Show notes</h1>
        <p>Ignore this intro.</p>
        <h2>Episode Transcript</h2>
        <p>Host: Hey everybody, welcome back to the show.</p>
        <p>Guest: Voting is a mess, and that is honestly kind of funny.</p>
        </body></html>
        """
        text = transcript_from_page(html)
        self.assertIn("Hey everybody, welcome back to the show.", text)
        self.assertNotIn("Ignore this intro.", text)
        self.assertTrue(looks_spoken("Hey everybody, welcome back. So today we are talking about voting."))
        self.assertFalse(
            looks_spoken(
                "Democracy Works Episodes About American Politics Syllabus "
                "Newsletter Subscribe Democracy Works Subscribe Newsletter Donate"
            )
        )
        guided = human_instructions(
            "You are an academic research assistant. Keep the reply concise, and name any file or folder you create, change, or delete."
        )
        self.assertNotIn("Keep the reply concise", guided)
        self.assertIn(HUMAN_GUIDANCE, guided)
        self.assertEqual(
            HUMAN_GUIDANCE,
            "try to sound human by following this conversational tone in your post",
        )

    def test_later_transcript_url_is_used_when_the_first_page_fails(self) -> None:
        pages = {
            "https://example.com/missing-transcript": AssistantError(
                "bad_response",
                "Could not find a podcast transcript for this conversation.",
            ),
            "https://example.com/good-transcript": "Host: " + _sample_words(80),
        }

        def fake_fetch(url: str) -> str:
            result = pages[url]
            if isinstance(result, AssistantError):
                raise result
            return result

        with patch("assistant.human.fetch_transcript_page", side_effect=fake_fetch):
            sample = transcript_from_chat2(
                "https://example.com/missing-transcript\n"
                "https://example.com/good-transcript"
            )
        self.assertGreaterEqual(len(sample.split()), 40)
        self.assertIn("word0", sample)

    def test_show_notes_page_is_skipped_for_a_spoken_transcript(self) -> None:
        pages = {
            "https://example.com/show-notes": (
                "Democracy Works Episodes About American Politics Syllabus "
                "Newsletter Subscribe Democracy Works Subscribe Newsletter Donate "
                + _sample_words(80)
            ),
            "https://example.com/good-transcript": "Hey everybody, welcome back. " + _sample_words(80),
        }

        with patch("assistant.human.fetch_transcript_page", side_effect=lambda url: pages[url]):
            sample = transcript_from_chat2(
                "https://example.com/show-notes\nhttps://example.com/good-transcript"
            )
        self.assertIn("Hey everybody, welcome back.", sample)
        self.assertNotIn("Newsletter Subscribe", sample)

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
            if payload.get("instructions") == TOPIC_INSTRUCTIONS:
                return ('{"topic":"school essay","writing":"This is my own paragraph."}', "resp_topic")
            if payload.get("instructions") == CHAT2_INSTRUCTIONS:
                return ("https://example.com/podcast-transcript", "resp_chat2")
            if payload.get("instructions") == HUMAN_RESTYLE:
                return ("Here is your rewritten essay.", "resp_restyle")
            return ("Here is your essay.", "resp_chat1")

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
                patch(
                    "assistant.human.fetch_transcript_page",
                    return_value="SPEAKER 1: [00:00:01] " + _sample_words(80),
                ),
            ):
                result = followup("resp_chat1_prev", "Write this essay.", config_path, human=True)

        self.assertEqual(result["response_id"], "resp_restyle")
        self.assertEqual(result["text"], "Here is your rewritten essay.")
        self.assertEqual(len(calls), 4)
        topic, chat2, chat1, restyle = calls
        self.assertEqual(topic["instructions"], TOPIC_INSTRUCTIONS)
        self.assertEqual(chat2["instructions"], CHAT2_INSTRUCTIONS)
        self.assertEqual(chat2["previous_response_id"], "resp_chat1_prev")
        self.assertIn(SEARCH_PROMPT, str(chat2["input"]))
        self.assertEqual(chat2["tools"][0]["type"], "web_search")
        self.assertEqual(chat1["previous_response_id"], "resp_chat1_prev")
        self.assertIn(
            "Write this essay.\n\ntry to sound human by following this conversational tone in your post",
            str(chat1["input"]),
        )
        self.assertNotIn("Copy this sample's wording", str(chat1["input"]))
        self.assertIn(HUMAN_GUIDANCE, str(chat1["instructions"]))
        self.assertNotIn("Keep the reply concise", str(chat1["instructions"]))
        self.assertIn("word0", str(chat1["input"]))
        self.assertNotEqual(chat1.get("previous_response_id"), "resp_chat2")
        self.assertEqual(restyle["instructions"], HUMAN_RESTYLE)
        self.assertEqual(restyle["previous_response_id"], "resp_chat1")
        self.assertIn("try to sound human by following this conversational tone in your post", str(restyle["input"]))
        self.assertIn("Here is your essay.", str(restyle["input"]))

    def test_human_followup_retries_chat2_when_the_first_page_fails(self) -> None:
        calls: list[dict[str, object]] = []
        fetches = {"count": 0}

        def fake_complete(_client: object, payload: dict[str, object]) -> tuple[str, str]:
            calls.append(payload)
            if payload.get("instructions") == TOPIC_INSTRUCTIONS:
                return ('{"topic":"school essay","writing":"This is my own paragraph."}', "resp_topic")
            if payload.get("instructions") == CHAT2_INSTRUCTIONS:
                if sum(1 for call in calls if call.get("instructions") == CHAT2_INSTRUCTIONS) == 1:
                    return ("https://example.com/missing-transcript", "resp_chat2a")
                return ("https://example.com/good-transcript", "resp_chat2b")
            if payload.get("instructions") == HUMAN_RESTYLE:
                return ("Here is your rewritten essay.", "resp_restyle")
            return ("Here is your essay.", "resp_chat1")

        def fake_fetch(url: str) -> str:
            fetches["count"] += 1
            if url.endswith("missing-transcript"):
                raise AssistantError(
                    "bad_response",
                    "Could not find a podcast transcript for this conversation.",
                )
            return "Host: " + _sample_words(80)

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
                patch("assistant.human.fetch_transcript_page", side_effect=fake_fetch),
            ):
                result = followup("resp_chat1_prev", "Write this essay.", config_path, human=True)

        self.assertEqual(result["response_id"], "resp_restyle")
        self.assertEqual(len(calls), 5)
        self.assertEqual(fetches["count"], 2)
        self.assertEqual(calls[0]["instructions"], TOPIC_INSTRUCTIONS)
        self.assertEqual(calls[1]["instructions"], CHAT2_INSTRUCTIONS)
        self.assertEqual(calls[2]["instructions"], CHAT2_INSTRUCTIONS)
        self.assertEqual(calls[3]["previous_response_id"], "resp_chat1_prev")
        self.assertEqual(calls[4]["instructions"], HUMAN_RESTYLE)


if __name__ == "__main__":
    unittest.main()
