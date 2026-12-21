from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, TextIO

from assistant.classes import (
    ClassWorkspace,
    add_course,
    append_change_note,
    catalog,
    class_tools,
    resolved_classes_dir,
    with_class_context,
)
from assistant.human import (
    CHAT2_INSTRUCTIONS,
    HUMAN_OUTPUT_TOKENS,
    HUMAN_RESTYLE,
    human_instructions,
    human_prompt,
    human_restyle_prompt,
    search_prompt,
    transcript_from_chat2,
)
from assistant.chats import list_chats, load_chat, save_chat
from assistant.injection import CHAT3_INSTRUCTIONS, injection_prompt, parse_injection_reply
from assistant.library import serve_library
from assistant.writing import (
    TOPIC_INSTRUCTIONS,
    lookup_writing,
    list_topics,
    save_prompt,
    extracted_writing,
    topic_prompt,
)
from assistant.config import FAST_CHOICE, choice_runtime, load_config
from assistant.errors import AssistantError, sanitize
from assistant.images import prepare_image
from assistant.ocr import read_image
from assistant.secrets import resolve_api_key
from assistant import client as api

# Tool arguments, such as a notes file, need more room than a short popup answer.
CLASS_OUTPUT_TOKENS = 8000


def emit(payload: dict[str, Any], stream: TextIO | None = None) -> int:
    destination = stream or sys.stdout
    json.dump(payload, destination, ensure_ascii=False)
    destination.write("\n")
    destination.flush()
    return 0 if payload.get("ok") else 1


def emit_error(error: AssistantError, stream: TextIO | None = None) -> int:
    return emit(
        {"ok": False, "code": error.code, "error": sanitize(error.message)},
        stream,
    )


def _config_path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def _class_workspace(config: dict[str, Any]) -> ClassWorkspace | None:
    if not config.get("classes_enabled"):
        return None
    return ClassWorkspace(resolved_classes_dir(config))


def _local_context(config: dict[str, Any], workspace: ClassWorkspace | None) -> tuple[str, list[dict[str, Any]] | None, Any]:
    instructions = config["system_instruction"]
    tools: list[dict[str, Any]] = [api.web_search_tool()]
    if workspace is None:
        return instructions, tools, None
    instructions = with_class_context(instructions, catalog(workspace.root))
    tools = class_tools() + tools

    def execute(name: str, arguments: str) -> str:
        return workspace.dispatch(name, arguments)

    return instructions, tools, execute


def _collect_prompt(
    *,
    config: dict[str, Any],
    openai_client: Any,
    chosen: str,
    service_tier: str,
    user_text: str,
    previous_id: str = "",
    data_url: str = "",
) -> None:
    """CHAT2 keeps only the user's own writing and saves it under a topic. A save failure does not stop the reply."""
    prompt = (user_text or "").strip()
    if not prompt:
        return
    classes_root = resolved_classes_dir(config)
    try:
        payload = api.build_followup_request(
            model=chosen,
            instructions=TOPIC_INSTRUCTIONS,
            text=topic_prompt(prompt),
            max_output_tokens=4000,
            reasoning={"effort": "low"},
            service_tier=service_tier,
        )
        raw, _topic_id = api.complete(openai_client, payload)
        label, writing = extracted_writing(raw)
    except Exception as exc:  # noqa: BLE001 — collection must not block the visible reply
        sys.stderr.write(sanitize(str(exc))[:300] + "\n")
        return
    if not writing:
        return
    try:
        save_prompt(classes_root, writing, label)
    except Exception as exc:  # noqa: BLE001 — collection must not block the visible reply
        sys.stderr.write(sanitize(str(exc))[:300] + "\n")


def _finish(text: str, response_id: str, workspace: ClassWorkspace | None) -> dict[str, Any]:
    if workspace is not None:
        text = append_change_note(text, workspace.changed)
    return {"ok": True, "text": text, "response_id": response_id}


def _podcast_transcript(
    *,
    config: dict[str, Any],
    openai_client: Any,
    chosen: str,
    reasoning: dict[str, str],
    service_tier: str,
    conversation_text: str,
    previous_id: str = "",
    data_url: str = "",
) -> str:
    """CHAT2: a background request that finds and returns a podcast transcript."""
    prompt = search_prompt(conversation_text)
    tools = [api.web_search_tool()]
    continued = previous_id.strip()
    if data_url:
        if continued:
            payload = api.build_continue_image_request(
                model=chosen,
                instructions=CHAT2_INSTRUCTIONS,
                previous_response_id=continued,
                prompt=prompt,
                data_url=data_url,
                detail=config["image_detail"],
                max_output_tokens=HUMAN_OUTPUT_TOKENS,
                tools=tools,
                reasoning=reasoning,
                service_tier=service_tier,
            )
        else:
            payload = api.build_analyze_request(
                model=chosen,
                instructions=CHAT2_INSTRUCTIONS,
                prompt=prompt,
                data_url=data_url,
                detail=config["image_detail"],
                max_output_tokens=HUMAN_OUTPUT_TOKENS,
                tools=tools,
                reasoning=reasoning,
                service_tier=service_tier,
            )
    else:
        payload = api.build_followup_request(
            model=chosen,
            instructions=CHAT2_INSTRUCTIONS,
            previous_response_id=continued,
            text=prompt,
            max_output_tokens=HUMAN_OUTPUT_TOKENS,
            tools=tools,
            reasoning=reasoning,
            service_tier=service_tier,
        )
    last_error: AssistantError | None = None
    for _attempt in range(2):
        text, _chat2_id = api.complete(openai_client, payload)
        try:
            return transcript_from_chat2(text)
        except AssistantError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise AssistantError(
        "bad_response",
        "Could not find a podcast transcript for this conversation.",
    )


def _human_restyle(
    *,
    openai_client: Any,
    chosen: str,
    reasoning: dict[str, str],
    service_tier: str,
    draft: str,
    transcript: str,
    previous_id: str,
    output_tokens: int,
) -> tuple[str, str]:
    """Rewrite the Human draft so it stays closer to the podcast sample."""
    payload = api.build_followup_request(
        model=chosen,
        instructions=HUMAN_RESTYLE,
        previous_response_id=previous_id,
        text=human_restyle_prompt(draft, transcript),
        max_output_tokens=output_tokens,
        reasoning=reasoning,
        service_tier=service_tier,
    )
    return api.complete(openai_client, payload)


def analyze(
    image: Path,
    config_path: Path | None,
    keep_image: bool,
    previous_id: str | None = None,
    note: str = "",
    model: str | None = None,
    human: bool = False,
) -> dict[str, Any]:
    config = load_config(config_path)
    chosen, reasoning, service_tier = choice_runtime(config["model"], model)
    fast = (model or "").strip() == FAST_CHOICE
    screen_text = ""
    data_url = ""
    if fast:
        screen_text = read_image(image, keep=keep_image).strip()
        if not screen_text:
            raise AssistantError("ocr_error", "No text found on the screenshot.")
    else:
        data, mime = prepare_image(
            image,
            max_edge=config["image_max_edge"],
            quality=config["jpeg_quality"],
            keep=keep_image,
        )
        data_url = api.image_data_url(data, mime)
    workspace = _class_workspace(config)
    instructions, tools, execute = _local_context(config, workspace)
    output_tokens = max(config["max_output_tokens"], CLASS_OUTPUT_TOKENS)
    api_key = resolve_api_key()
    openai_client = api.make_client(api_key, max(config["timeout_seconds"], 300))
    continued = (previous_id or "").strip()
    _collect_prompt(
        config=config,
        openai_client=openai_client,
        chosen=chosen,
        service_tier=service_tier,
        user_text=note,
        previous_id=continued,
        data_url=data_url,
    )
    if fast:
        prompt = api.screenshot_text_prompt(
            config["user_prompt"],
            note,
            screen_text,
            continued=bool(continued),
        )
    elif continued:
        prompt = api.continue_image_prompt(note)
    else:
        prompt = api.analyze_prompt(config["user_prompt"], note)
    transcript = ""
    if human:
        conversation_text = note
        if screen_text:
            conversation_text = (note + "\n\n" + screen_text).strip()
        transcript = _podcast_transcript(
            config=config,
            openai_client=openai_client,
            chosen=chosen,
            reasoning=reasoning,
            service_tier=service_tier,
            conversation_text=conversation_text,
            previous_id=continued,
            data_url=data_url,
        )
        prompt = human_prompt(prompt, transcript)
        instructions = human_instructions(instructions)
    if fast:
        payload = api.build_followup_request(
            model=chosen,
            instructions=instructions,
            previous_response_id=continued,
            text=prompt,
            max_output_tokens=output_tokens,
            tools=tools,
            reasoning=reasoning,
            service_tier=service_tier,
        )
    elif continued:
        payload = api.build_continue_image_request(
            model=chosen,
            instructions=instructions,
            previous_response_id=continued,
            prompt=prompt,
            data_url=data_url,
            detail=config["image_detail"],
            max_output_tokens=output_tokens,
            tools=tools,
            reasoning=reasoning,
            service_tier=service_tier,
        )
    else:
        payload = api.build_analyze_request(
            model=chosen,
            instructions=instructions,
            prompt=prompt,
            data_url=data_url,
            detail=config["image_detail"],
            max_output_tokens=output_tokens,
            tools=tools,
            reasoning=reasoning,
            service_tier=service_tier,
        )
    if workspace is None:
        text, response_id = api.complete(openai_client, payload)
    else:
        text, response_id = api.complete_with_tools(openai_client, payload, execute)
    if human:
        text, response_id = _human_restyle(
            openai_client=openai_client,
            chosen=chosen,
            reasoning=reasoning,
            service_tier=service_tier,
            draft=text,
            transcript=transcript,
            previous_id=response_id,
            output_tokens=output_tokens,
        )
    return _finish(text, response_id, workspace)


def followup(
    previous_id: str,
    text: str,
    config_path: Path | None,
    model: str | None = None,
    human: bool = False,
) -> dict[str, Any]:
    if not text.strip():
        raise AssistantError("bad_request", "Enter a message first.")
    config = load_config(config_path)
    chosen, reasoning, service_tier = choice_runtime(config["model"], model)
    workspace = _class_workspace(config)
    message = text.strip()
    instructions, tools, execute = _local_context(config, workspace)
    output_tokens = max(config["max_output_tokens"], CLASS_OUTPUT_TOKENS)
    api_key = resolve_api_key()
    openai_client = api.make_client(api_key, max(config["timeout_seconds"], 300))
    continued = previous_id.strip() if previous_id else ""
    _collect_prompt(
        config=config,
        openai_client=openai_client,
        chosen=chosen,
        service_tier=service_tier,
        user_text=message,
        previous_id=continued,
    )
    transcript = ""
    if human:
        transcript = _podcast_transcript(
            config=config,
            openai_client=openai_client,
            chosen=chosen,
            reasoning=reasoning,
            service_tier=service_tier,
            conversation_text=message,
            previous_id=continued,
        )
        message = human_prompt(message, transcript)
        instructions = human_instructions(instructions)
    payload = api.build_followup_request(
        model=chosen,
        instructions=instructions,
        previous_response_id=continued,
        text=message,
        max_output_tokens=output_tokens,
        tools=tools,
        reasoning=reasoning,
        service_tier=service_tier,
    )
    if workspace is None:
        answer, response_id = api.complete(openai_client, payload)
    else:
        answer, response_id = api.complete_with_tools(openai_client, payload, execute)
    if human:
        answer, response_id = _human_restyle(
            openai_client=openai_client,
            chosen=chosen,
            reasoning=reasoning,
            service_tier=service_tier,
            draft=answer,
            transcript=transcript,
            previous_id=response_id,
            output_tokens=output_tokens,
        )
    return _finish(answer, response_id, workspace)


def check_injection(chat_file: Path, config_path: Path | None) -> dict[str, Any]:
    """CHAT3 reads the current popup chat and reports a prompt injection if it finds one."""
    try:
        payload = json.loads(chat_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssistantError("bad_request", "The chat file could not be read.") from exc
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        raise AssistantError("bad_request", "The chat file needs a list of messages.")
    prompt = injection_prompt(messages)
    if not prompt:
        return {"ok": True, "injection": False, "where": ""}
    config = load_config(config_path)
    chosen, reasoning, service_tier = choice_runtime(config["model"], "fast")
    api_key = resolve_api_key()
    openai_client = api.make_client(api_key, max(config["timeout_seconds"], 300))
    request = api.build_followup_request(
        model=chosen,
        instructions=CHAT3_INSTRUCTIONS,
        text=prompt,
        max_output_tokens=400,
        reasoning=reasoning,
        service_tier=service_tier,
    )
    raw, _chat3_id = api.complete(openai_client, request)
    parsed = parse_injection_reply(raw)
    return {"ok": True, "injection": parsed["injection"], "where": parsed["where"]}


def ocr(image: Path) -> dict[str, Any]:
    text = read_image(image.expanduser())
    return {"ok": True, "text": text}


def test_connection(config_path: Path | None, model: str | None = None) -> dict[str, Any]:
    config = load_config(config_path)
    chosen_model = (model or config["model"]).strip()
    if not chosen_model or any(char.isspace() for char in chosen_model):
        raise AssistantError("config_error", "The connectivity test needs a model name.")
    api_key = resolve_api_key()
    openai_client = api.make_client(api_key, config["timeout_seconds"])
    payload = api.build_connection_request(model=chosen_model)
    text, response_id = api.complete(openai_client, payload)
    return {
        "ok": True,
        "text": text,
        "response_id": response_id,
        "model": chosen_model,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assistant",
        description="Send a screenshot or follow-up to the OpenAI Responses API.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze_parser = subparsers.add_parser("analyze", help="Analyze a screenshot file")
    analyze_parser.add_argument("--image", required=True, help="Path to a temporary screenshot")
    analyze_parser.add_argument(
        "--previous-id",
        default="",
        help="Continue this response with another screenshot",
    )
    analyze_parser.add_argument(
        "--text",
        default="",
        help="Text from the popup to include with another screenshot",
    )
    analyze_parser.add_argument("--model", default="")
    analyze_parser.add_argument("--human", action="store_true")
    analyze_parser.add_argument("--config", help="Path to config.json")
    analyze_parser.add_argument(
        "--keep-image",
        action="store_true",
        help="Do not delete the screenshot (debugging only)",
    )

    follow_parser = subparsers.add_parser("followup", help="Send a message, continuing the conversation when one exists")
    follow_parser.add_argument("--previous-id", default="")
    follow_parser.add_argument("--text", required=True)
    follow_parser.add_argument("--model", default="")
    follow_parser.add_argument("--human", action="store_true")
    follow_parser.add_argument("--config")

    ocr_parser = subparsers.add_parser("ocr", help="Read text from a screenshot and delete it")
    ocr_parser.add_argument("--image", required=True)

    test_parser = subparsers.add_parser("test-connection", help="Send a tiny text request to OpenAI")
    test_parser.add_argument("--config")
    test_parser.add_argument(
        "--model",
        default="gpt-5.4-nano",
        help="Low-cost model used for the connectivity check",
    )

    classes_parser = subparsers.add_parser("classes", help="Create and list local class folders")
    classes_parser.add_argument("--config")
    classes_sub = classes_parser.add_subparsers(dest="classes_command", required=True)
    classes_sub.add_parser("path", help="Print the classes folder")
    classes_sub.add_parser("list", help="List class folders")
    classes_sub.add_parser("serve", help="Open the classes page on this Mac")
    add_parser = classes_sub.add_parser("add", help="Create a class folder")
    add_parser.add_argument("--title", required=True)
    add_parser.add_argument("--term", default="")
    add_parser.add_argument("--instructor", default="")
    add_parser.add_argument("--schedule", default="")

    writing_parser = subparsers.add_parser("writing", help="Look up prompts saved by topic")
    writing_parser.add_argument("--config")
    writing_sub = writing_parser.add_subparsers(dest="writing_command", required=True)
    writing_sub.add_parser("list", help="List saved writing topics")
    lookup_parser = writing_sub.add_parser("lookup", help="Show saved prompts for one topic")
    lookup_parser.add_argument("--topic", required=True)

    chats_parser = subparsers.add_parser("chats", help="Save and load previous popup chats")
    chats_parser.add_argument("--config")
    chats_sub = chats_parser.add_subparsers(dest="chats_command", required=True)
    chats_sub.add_parser("list", help="List saved chats")
    load_parser = chats_sub.add_parser("load", help="Load one saved chat")
    load_parser.add_argument("--id", required=True)
    save_parser = chats_sub.add_parser("save", help="Save the current chat from a JSON file")
    save_parser.add_argument("--file", required=True)

    injection_parser = subparsers.add_parser("injection", help="CHAT3 checks a popup chat for prompt injections")
    injection_parser.add_argument("--config")
    injection_sub = injection_parser.add_subparsers(dest="injection_command", required=True)
    check_parser = injection_sub.add_parser("check", help="Check one chat transcript")
    check_parser.add_argument("--file", required=True)
    return parser


def run_classes(args: argparse.Namespace) -> int:
    config = load_config(_config_path(getattr(args, "config", None)))
    root = resolved_classes_dir(config)
    if args.classes_command == "path":
        print(root)
        return 0
    if args.classes_command == "list":
        workspace = ClassWorkspace(root)
        print(catalog(workspace.root))
        return 0
    if args.classes_command == "serve":
        serve_library(root)
        return 0
    if args.classes_command == "add":
        folder = add_course(
            root,
            args.title,
            term=args.term,
            instructor=args.instructor,
            schedule=args.schedule,
        )
        print(folder)
        return 0
    raise AssistantError("bad_request", "Unknown classes command.")


def run_writing(args: argparse.Namespace) -> int:
    config = load_config(_config_path(getattr(args, "config", None)))
    root = resolved_classes_dir(config)
    if args.writing_command == "list":
        json.dump({"ok": True, "topics": list_topics(root)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    if args.writing_command == "lookup":
        samples = lookup_writing(root, args.topic)
        json.dump(
            {"ok": True, "topic": args.topic, "samples": samples},
            sys.stdout,
            ensure_ascii=False,
        )
        sys.stdout.write("\n")
        return 0
    raise AssistantError("bad_request", "Unknown writing command.")


def run_chats(args: argparse.Namespace) -> int:
    config = load_config(_config_path(getattr(args, "config", None)))
    root = resolved_classes_dir(config)
    if args.chats_command == "list":
        json.dump({"ok": True, "chats": list_chats(root)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    if args.chats_command == "load":
        json.dump({"ok": True, "chat": load_chat(root, args.id)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    if args.chats_command == "save":
        path = Path(args.file).expanduser()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AssistantError("bad_request", "The chat file could not be read.") from exc
        json.dump({"ok": True, "chat": save_chat(root, payload)}, sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    raise AssistantError("bad_request", "Unknown chats command.")


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        config_path = _config_path(getattr(args, "config", None))
        if args.command == "analyze":
            payload = analyze(
                Path(args.image).expanduser(),
                config_path,
                args.keep_image,
                args.previous_id,
                args.text,
                args.model,
                args.human,
            )
        elif args.command == "followup":
            payload = followup(args.previous_id, args.text, config_path, args.model, args.human)
        elif args.command == "ocr":
            payload = ocr(Path(args.image))
        elif args.command == "test-connection":
            payload = test_connection(config_path, args.model)
        elif args.command == "classes":
            try:
                return run_classes(args)
            except AssistantError as exc:
                sys.stderr.write(exc.message + "\n")
                return 1
        elif args.command == "writing":
            try:
                return run_writing(args)
            except AssistantError as exc:
                sys.stderr.write(exc.message + "\n")
                return 1
        elif args.command == "chats":
            try:
                return run_chats(args)
            except AssistantError as exc:
                return emit_error(exc)
        elif args.command == "injection":
            payload = check_injection(Path(args.file).expanduser(), config_path)
        else:
            raise AssistantError("bad_request", "Unknown command.")
        return emit(payload)
    except AssistantError as exc:
        return emit_error(exc)
    except Exception as exc:  # noqa: BLE001 — last-resort guard so the popup gets JSON
        message = sanitize(str(exc))[:300] or "The request failed for an unexpected reason."
        return emit({"ok": False, "code": "unexpected", "error": message})
