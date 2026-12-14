"""Translate indiecode conversations and replies to and from Anthropic Messages."""
import json
import re

from .tools.common import ToolResult

_IMAGE_DATA = re.compile(r"data:(image/(?:jpeg|png|gif|webp));base64,", re.IGNORECASE)


def headers(api_key: str) -> dict:
    return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}


def _content_blocks(content) -> list:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    blocks = []
    for part in content:
        if part["type"] == "text":
            if part["text"].strip():
                blocks.append({"type": "text", "text": part["text"]})
        elif part["type"] == "image_url":
            url = part["image_url"]["url"]
            data_header = _IMAGE_DATA.match(url)
            if data_header and url[data_header.end():]:
                source = {"type": "base64", "media_type": data_header[1].lower(),
                          "data": url[data_header.end():]}
            elif url.startswith(("http://", "https://")):
                source = {"type": "url", "url": url}
            else:
                raise ValueError("Anthropic images require an HTTP(S) URL or a base64 JPEG, PNG, GIF, or WebP")
            blocks.append({"type": "image", "source": source})
        else:
            raise ValueError(f"unsupported Anthropic message content type: {part['type']}")
    return blocks


def _tool_use(call: dict) -> dict:
    function = call["function"]
    arguments = function.get("arguments") or "{}"
    try:
        decoded = json.loads(arguments)
    except (TypeError, ValueError):
        decoded = None
    # Older transcripts can contain unsuccessful tool calls with invalid JSON arguments.
    if not isinstance(decoded, dict):
        decoded = {"_raw_arguments": arguments}
    return {"type": "tool_use", "id": call["id"], "name": function["name"], "input": decoded}


def _tool_result(message: dict) -> dict:
    result = {"type": "tool_result", "tool_use_id": message["tool_call_id"]}
    content = message.get("content")
    if isinstance(content, str):
        result["content"] = content
        tool_name = message.get("name")
        if (not ToolResult.from_text(content, tool=tool_name).ok
                or (tool_name in (None, "codemode")
                    and content.startswith(("Script failed (", "Script failed:")))):
            result["is_error"] = True
    elif content is not None:
        result["content"] = _content_blocks(content)
    if "is_error" in message:
        result["is_error"] = bool(message["is_error"])
    return result


def build_payload(messages: list, tools: list | None, *, model: str, stream: bool,
                  max_tokens: int, cache_ttl: str | None) -> dict:
    system, turns = [], []
    for message in messages:
        role = message["role"]
        if role == "tool":
            role, blocks = "user", [_tool_result(message)]
        else:
            blocks = _content_blocks(message.get("content"))
        if role in ("system", "developer"):
            if any(block["type"] != "text" for block in blocks):
                raise ValueError("Anthropic system prompts require text content")
            system.extend(blocks)
            continue
        if role not in ("assistant", "user"):
            raise ValueError(f"unsupported Anthropic message role: {role}")
        if role == "assistant":
            blocks.extend(_tool_use(call) for call in message.get("tool_calls") or [])
        if not blocks:
            continue
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})
    payload = {"model": model, "messages": turns, "max_tokens": max_tokens, "stream": stream}
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = []
        for tool in tools:
            function = tool["function"]
            spec = {"name": function["name"],
                    "input_schema": function.get("parameters", {"type": "object"})}
            if function.get("description"):
                spec["description"] = function["description"]
            payload["tools"].append(spec)
    if cache_ttl:
        payload["cache_control"] = {"type": "ephemeral", "ttl": cache_ttl}
    return payload


def normalize_usage(usage: dict, cache_ttl: str | None) -> dict:
    if not isinstance(usage, dict) or not usage:
        return {}
    uncached = usage.get("input_tokens") or 0
    created = usage.get("cache_creation_input_tokens") or 0
    read = usage.get("cache_read_input_tokens") or 0
    completion = usage.get("output_tokens") or 0
    prompt = uncached + created + read
    return {**usage, "cache_creation_input_tokens": created, "cache_read_input_tokens": read,
            "cache_creation": usage.get("cache_creation") or {
                f"ephemeral_{cache_ttl or '5m'}_input_tokens": created},
            "prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


def parse_reply(blocks: list, stop_reason: str | None) -> tuple:
    if not isinstance(blocks, list):
        raise RuntimeError("malformed Anthropic response: missing content blocks")
    content, calls, reasoning, ids = [], [], [], set()
    for block in blocks:
        if not isinstance(block, dict):
            raise RuntimeError("malformed Anthropic content block")
        kind = block.get("type")
        if kind == "text":
            content.append(block.get("text", ""))
        elif kind == "thinking":
            reasoning.append(block.get("thinking", ""))
        elif kind == "tool_use":
            arguments = block.get("input")
            call_id, name = block.get("id"), block.get("name")
            if (not isinstance(arguments, dict) or not isinstance(call_id, str)
                    or not call_id or call_id in ids or not isinstance(name, str) or not name):
                raise RuntimeError("malformed Anthropic tool call")
            ids.add(call_id)
            calls.append({"id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}})
    if calls and stop_reason != "tool_use":
        raise RuntimeError(f"Anthropic tool call ended with stop reason {stop_reason!r}")
    if not content and not calls:
        raise RuntimeError(f"Anthropic returned no text or tool calls (stop reason {stop_reason!r})")
    return "".join(content), calls or None, "".join(reasoning)


def _events(lines):
    data = []
    for raw in lines:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            yield json.loads("\n".join(data))
            data.clear()


def read_stream(lines, on_delta, error_from_payload) -> tuple:
    blocks, open_blocks, parts, usage = {}, set(), {}, {}
    stop_reason = None
    try:
        for event in _events(lines):
            kind = event.get("type")
            if kind == "error":
                raise error_from_payload(event["error"], prefix="stream error from server: ")
            if kind == "message_start":
                usage.update(event["message"].get("usage") or {})
            elif kind == "content_block_start":
                index = event["index"]
                if index in blocks:
                    raise ValueError("duplicate content block")
                block = blocks[index] = dict(event["content_block"])
                open_blocks.add(index)
                on_delta(block.get("text"), block.get("thinking"))
            elif kind == "content_block_delta":
                index, delta = event["index"], event["delta"]
                if index not in open_blocks:
                    raise ValueError("delta for inactive content block")
                block = blocks[index]
                delta_type = delta["type"]
                if delta_type == "text_delta" and block["type"] == "text":
                    parts.setdefault(index, []).append(delta["text"])
                    on_delta(delta["text"], None)
                elif delta_type == "thinking_delta" and block["type"] == "thinking":
                    parts.setdefault(index, []).append(delta["thinking"])
                    on_delta(None, delta["thinking"])
                elif delta_type == "input_json_delta" and block["type"] == "tool_use":
                    parts.setdefault(index, []).append(delta["partial_json"])
            elif kind == "content_block_stop":
                index = event["index"]
                open_blocks.remove(index)
                block = blocks[index]
                fragment = "".join(parts.pop(index, []))
                if fragment:
                    if block["type"] == "tool_use":
                        block["input"] = json.loads(fragment)
                    else:
                        field = block["type"]
                        block[field] = block.get(field, "") + fragment
            elif kind == "message_delta":
                usage.update({key: value for key, value in (event.get("usage") or {}).items()
                              if value is not None})
                stop_reason = event.get("delta", {}).get("stop_reason") or stop_reason
            elif kind == "message_stop":
                if open_blocks:
                    raise ValueError("unfinished content blocks")
                return parse_reply([block for _, block in sorted(blocks.items())], stop_reason), usage
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise RuntimeError(f"malformed data in Anthropic stream: {error}") from error
    raise RuntimeError("incomplete Anthropic stream: missing message_stop")
