"""Pure helpers for recording calls: hashing conversations for session grouping, detecting
Open WebUI background calls, and reassembling streamed (SSE) responses.

No I/O here, so it's easy to test.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

MAX_TAGS = 20


# --- Conversation hashing (ARCHITECTURE §3.3) -------------------------------------------
#
# Agents resend the whole conversation on every call. A call whose messages start with an
# earlier call's messages + that call's reply continues the same session. We compare a
# *chain* of hashes: chain[i] = sha256(chain[i-1] + hash(message i)), so every prefix of a
# conversation has a hash, computed in one pass.
#
# Messages are normalized first so harmless differences don't break the chain: system
# messages are skipped (some agents rewrite them every call, e.g. with the time), text is
# stripped, tool-call ids are ignored, and reasoning fields (which clients rarely resend)
# are dropped.


def _norm_content(content: Any) -> Any:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[Any] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")).strip())
            elif isinstance(part, dict) and part.get("type") == "image_url":
                url = part.get("image_url")
                url = url.get("url") if isinstance(url, dict) else url
                parts.append({"image": hashlib.sha256(str(url or "").encode()).hexdigest()})
            else:
                parts.append(part)
        if all(isinstance(p, str) for p in parts):
            return "\n".join(p for p in parts if p)
        return parts
    return content


def _norm_arguments(args: Any) -> Any:
    if isinstance(args, str):
        try:
            return json.loads(args)
        except ValueError:
            return args.strip()
    return args


def canonical_message(m: Any) -> dict[str, Any] | None:
    """The parts of a message that identify it, or None for messages left out of the chain."""
    if not isinstance(m, dict) or m.get("role") == "system":
        return None
    out: dict[str, Any] = {"role": m.get("role"), "content": _norm_content(m.get("content"))}
    calls = m.get("tool_calls")
    if isinstance(calls, list) and calls:
        fns = [c.get("function") for c in calls if isinstance(c, dict)]
        fns = [fn if isinstance(fn, dict) else {"name": fn} for fn in fns]
        out["tool_calls"] = [[fn.get("name"), _norm_arguments(fn.get("arguments"))] for fn in fns]
    if m.get("name"):
        out["name"] = m["name"]
    return out


def clean_tags(tags: list[Any]) -> list[str]:
    """Session tags: trimmed, at most 50 characters each, no duplicates, at most 20."""
    out = [t.strip()[:50] for t in tags if isinstance(t, str) and t.strip()]
    return list(dict.fromkeys(out))[:MAX_TAGS]


def chain_hashes(messages: list[Any]) -> list[tuple[int, str]]:
    """``[(i, hash of the conversation up to and including messages[i]), …]`` for each
    message that's part of the chain."""
    out: list[tuple[int, str]] = []
    h = b""
    for i, m in enumerate(messages):
        c = canonical_message(m)
        if c is None:
            continue
        mh = hashlib.sha256(json.dumps(c, sort_keys=True, ensure_ascii=False).encode()).digest()
        h = hashlib.sha256(h + mh).digest()
        out.append((i, h.hex()))
    return out


def full_hash(messages: list[Any], reply: dict[str, Any] | None) -> str | None:
    """Hash of request messages + the reply: what a follow-up call's prefix will hash to."""
    if reply is None:
        return None
    chain = chain_hashes([*messages, reply])
    return chain[-1][1] if chain else None


def prefix_candidates(messages: list[Any]) -> list[str]:
    """Hashes of the prefixes of ``messages`` that end with an assistant message, longest
    first. If an earlier call's ``full_hash`` is among them, this call continues it."""
    by_index = dict(chain_hashes(messages))
    return [
        by_index[i]
        for i in range(len(messages) - 1, -1, -1)
        if i in by_index and messages[i].get("role") == "assistant"
    ]


# --- Open WebUI background calls --------------------------------------------------------

# Open WebUI's task prompts (title, tags, follow-ups, search queries, autocomplete, image
# prompt, tool choice, emoji, merging responses). Each is sent as a single user message.
BACKGROUND_PREFIXES = (
    "### Task:",
    "Available Tools:",
    "Your task is to reflect the speaker's likely facial expression",
    "You have been provided with a set of responses from various models",
)


def is_background(messages: list[Any]) -> bool:
    users = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    if len(users) != 1:
        return False
    content = _norm_content(users[0].get("content"))
    return isinstance(content, str) and content.startswith(BACKGROUND_PREFIXES)


def first_user_text(messages: list[Any], limit: int = 300) -> str:
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "user":
            content = _norm_content(m.get("content"))
            if isinstance(content, list):
                content = " ".join(p for p in content if isinstance(p, str))
            return " ".join(str(content).split())[:limit]
    return ""


# --- Streaming ------------------------------------------------------------------------


class SSESplitter:
    """Splits a byte stream into complete server-sent events (each ending in a blank line)."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf += chunk
        events = []
        while True:
            cut = _event_end(self._buf)
            if cut is None:
                return events
            events.append(self._buf[:cut])
            self._buf = self._buf[cut:]

    def rest(self) -> bytes:
        rest, self._buf = self._buf, b""
        return rest


def _event_end(buf: bytes) -> int | None:
    ends = [(buf.find(sep), len(sep)) for sep in (b"\n\n", b"\r\n\r\n", b"\r\r")]
    found = [(i, n) for i, n in ends if i >= 0]
    if not found:
        return None
    i, n = min(found)
    return i + n


def event_data(event: bytes) -> str | None:
    """The ``data:`` payload of an event (multi-line data joined), or None."""
    lines = [
        line[5:].lstrip(" ") if line.startswith("data:") else None
        for line in event.decode("utf-8", "replace").splitlines()
    ]
    data = [line for line in lines if line is not None]
    return "\n".join(data) if data else None


@dataclass
class _Choice:
    role: str = "assistant"
    content: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    text: list[str] = field(default_factory=list)  # /v1/completions
    tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    finish_reason: str | None = None


class StreamAssembler:
    """Rebuilds the non-streaming response from streamed chunks (chat or completions)."""

    def __init__(self) -> None:
        self.meta: dict[str, Any] = {}
        self.choices: dict[int, _Choice] = {}
        self.usage: dict[str, Any] | None = None
        self.error: str | None = None
        self.done = False  # saw [DONE] or a finish_reason
        self.kind = "chat"

    def add(self, payload: str) -> None:
        if payload.strip() == "[DONE]":
            self.done = True
            return
        try:
            chunk = json.loads(payload)
        except ValueError:
            return
        if not isinstance(chunk, dict):
            return
        if "error" in chunk:
            err = chunk["error"]
            self.error = str(err.get("message", err) if isinstance(err, dict) else err)
            return
        for key in ("id", "created", "model", "system_fingerprint"):
            if key in chunk and key not in self.meta:
                self.meta[key] = chunk[key]
        if chunk.get("object") == "text_completion":
            self.kind = "completion"
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        choices = chunk.get("choices")
        for c in choices if isinstance(choices, list) else []:
            if not isinstance(c, dict):
                continue
            index = c.get("index", 0)
            choice = self.choices.setdefault(index if isinstance(index, int) else 0, _Choice())
            if c.get("finish_reason"):
                choice.finish_reason = c["finish_reason"]
                self.done = True
            if "text" in c:
                choice.text.append(str(c.get("text") or ""))
            delta = c.get("delta")
            if not isinstance(delta, dict):
                continue
            if delta.get("role"):
                choice.role = str(delta["role"])
            if delta.get("content"):
                choice.content.append(str(delta["content"]))
            for key in ("reasoning", "reasoning_content"):
                if delta.get(key):
                    choice.reasoning.append(str(delta[key]))
            calls = delta.get("tool_calls")
            for tc in calls if isinstance(calls, list) else []:
                if not isinstance(tc, dict):
                    continue
                at = tc.get("index")
                slot = choice.tool_calls.setdefault(
                    at if isinstance(at, int) else len(choice.tool_calls),
                    {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    slot["id"] = tc["id"]
                if tc.get("type"):
                    slot["type"] = tc["type"]
                fn = tc.get("function")
                fn = fn if isinstance(fn, dict) else {}
                slot["function"]["name"] += str(fn.get("name") or "")
                slot["function"]["arguments"] += str(fn.get("arguments") or "")

    def result(self) -> dict[str, Any]:
        choices = []
        for index in sorted(self.choices):
            c = self.choices[index]
            if self.kind == "completion":
                choices.append(
                    {"index": index, "text": "".join(c.text), "finish_reason": c.finish_reason}
                )
                continue
            message: dict[str, Any] = {"role": c.role, "content": "".join(c.content)}
            if c.reasoning:
                message["reasoning"] = "".join(c.reasoning)
            if c.tool_calls:
                message["tool_calls"] = [c.tool_calls[i] for i in sorted(c.tool_calls)]
            choices.append({"index": index, "message": message, "finish_reason": c.finish_reason})
        out = {
            **self.meta,
            "object": "text_completion" if self.kind == "completion" else "chat.completion",
            "choices": choices,
        }
        if self.usage is not None:
            out["usage"] = self.usage
        return out


def is_usage_only(payload: str) -> bool:
    """The extra final chunk sent for ``stream_options.include_usage`` (no choices)."""
    try:
        chunk = json.loads(payload)
    except ValueError:
        return False
    return isinstance(chunk, dict) and chunk.get("choices") == [] and "usage" in chunk


def reply_message(response: dict[str, Any] | None) -> dict[str, Any] | None:
    """The assistant message of a chat response (first choice)."""
    if not response:
        return None
    choices = response.get("choices") or []
    if choices and isinstance(choices[0], dict) and isinstance(choices[0].get("message"), dict):
        return choices[0]["message"]
    return None


def strip_embeddings(response: dict[str, Any]) -> dict[str, Any]:
    """Embedding responses without the vectors (they're large and not training data)."""
    data = response.get("data")
    if not isinstance(data, list):
        return response
    slim = [
        {
            "index": d.get("index"),
            "dimensions": len(d.get("embedding") or []) if isinstance(d, dict) else None,
        }
        for d in data
        if isinstance(d, dict)
    ]
    return {**response, "data": slim}
