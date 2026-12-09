import json

from boxd.traces import capture


def test_prefix_matches_the_previous_call_plus_its_reply():
    first = [{"role": "system", "content": "be nice"}, {"role": "user", "content": "hi"}]
    reply = {"role": "assistant", "content": "hello!", "reasoning": "greet them"}
    h = capture.full_hash(first, reply)
    # The client resends the reply without reasoning, with null content details and a
    # different system prompt (agents often put the time in it).
    follow_up = [
        {"role": "system", "content": "be nice. It is 10:42."},
        {"role": "user", "content": [{"type": "text", "text": "hi "}]},
        {"role": "assistant", "content": "hello!"},
        {"role": "user", "content": "how are you"},
    ]
    assert capture.prefix_candidates(follow_up)[0] == h
    other = [*follow_up[:2], {"role": "assistant", "content": "hey"}, follow_up[3]]
    assert h not in capture.prefix_candidates(other)


def test_tool_call_ids_and_argument_formatting_are_ignored():
    asked = [{"role": "user", "content": "weather?"}]
    reply = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "w", "arguments": '{"a":1}'}}
        ],
    }
    resent = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "x", "type": "function", "function": {"name": "w", "arguments": '{ "a": 1 }'}}
        ],
    }
    nxt = [*asked, resent, {"role": "tool", "tool_call_id": "x", "content": "sunny"}]
    assert capture.full_hash(asked, reply) in capture.prefix_candidates(nxt)


def test_background_detection():
    task = [{"role": "user", "content": "### Task:\nGenerate a concise title"}]
    assert capture.is_background(task)
    chat = [
        {"role": "user", "content": "### Task: is just how I write"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "more"},
    ]
    assert not capture.is_background(chat)
    assert not capture.is_background([{"role": "user", "content": "hello"}])


def _sse(*chunks):
    return [f"data: {json.dumps(c)}\n\n".encode() for c in chunks] + [b"data: [DONE]\n\n"]


def test_stream_assembler_rebuilds_tool_calls_and_usage():
    events = _sse(
        {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {"choices": [{"index": 0, "delta": {"content": "Let me "}}]},
        {"choices": [{"index": 0, "delta": {"content": "check.", "reasoning": "hmm"}}]},
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "t1", "function": {"name": "get", "arguments": ""}}
                        ]
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"q":'}}]},
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}},
    )
    # Split the bytes awkwardly, like a network would.
    raw = b"".join(events)
    splitter, asm = capture.SSESplitter(), capture.StreamAssembler()
    for i in range(0, len(raw), 7):
        for event in splitter.feed(raw[i : i + 7]):
            asm.add(capture.event_data(event))
    assert asm.done and asm.error is None
    out = asm.result()
    assert out["id"] == "c1" and out["object"] == "chat.completion"
    msg = out["choices"][0]["message"]
    assert msg["content"] == "Let me check."
    assert msg["reasoning"] == "hmm"
    assert msg["tool_calls"] == [
        {"id": "t1", "type": "function", "function": {"name": "get", "arguments": '{"q":1}'}}
    ]
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    assert out["usage"]["prompt_tokens"] == 7
    assert capture.is_usage_only(json.dumps({"choices": [], "usage": {}}))


def test_stream_assembler_completions_and_errors():
    asm = capture.StreamAssembler()
    asm.add(json.dumps({"object": "text_completion", "choices": [{"index": 0, "text": "ab"}]}))
    asm.add(json.dumps({"object": "text_completion", "choices": [{"index": 0, "text": "c"}]}))
    assert asm.result()["choices"][0]["text"] == "abc"
    asm.add(json.dumps({"error": {"message": "model crashed"}}))
    assert asm.error == "model crashed"


def test_strip_embeddings():
    out = capture.strip_embeddings({"data": [{"index": 0, "embedding": [0.1, 0.2]}], "model": "e"})
    assert out == {"data": [{"index": 0, "dimensions": 2}], "model": "e"}


def test_oddly_shaped_messages_are_tolerated():
    odd = [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": None}}]},
        {"role": "user", "content": [{"type": "image_url", "image_url": None}]},
        {"role": "assistant", "content": "", "tool_calls": [{"function": "x"}, "junk"]},
        {"role": "assistant", "content": None, "tool_calls": [{"function": None}]},
    ]
    assert len(capture.chain_hashes(odd)) == 4
    assert capture.full_hash(odd, {"role": "assistant", "content": "ok"})


def test_stream_assembler_ignores_malformed_chunks():
    a = capture.StreamAssembler()
    for payload in [
        '{"choices": 5}',
        '{"choices": [{"index": "x", "delta": "text"}]}',
        json.dumps(
            {
                "choices": [
                    {"delta": {"content": 7, "tool_calls": [1, {"index": "a", "function": "f"}]}}
                ]
            }
        ),
        '{"choices": [{"delta": {"tool_calls": {"index": 0}}, "finish_reason": "stop"}]}',
    ]:
        a.add(payload)
    message = a.result()["choices"][0]["message"]
    assert message["content"] == "7" and a.done
    assert message["tool_calls"][0]["function"] == {"name": "", "arguments": ""}
