"""Regression tests for the training-data review findings: export corrections located by
hash (M9), session corrections after queued calls (M10), longest prefix first (M11),
session paging (M13) and size limits (M14)."""

import asyncio
import json
from collections import namedtuple

from sqlalchemy import select

from boxd.traces import recorder as recorder_module
from boxd.traces.queries import corrections
from boxd.traces.recorder import unpack
from boxd.traces.tables import Call, TraceSession

AUTH_CHAT = "/v1/chat/completions"


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


def system(text):
    return {"role": "system", "content": text}


async def chat(box, messages, headers=None):
    r = await box.client.post(
        AUTH_CHAT,
        json={"model": "assistant", "messages": messages},
        headers={**box.auth, **(headers or {})},
    )
    assert r.status_code == 200, r.text
    return r.headers["x-box-call-id"]


async def calls_by_id(box):
    await box.app.state.recorder.flush()
    async with box.app.state.traces.session() as s:
        return {c.id: c for c in await s.scalars(select(Call))}


async def test_export_finds_corrected_answer_by_hash_not_position(box, admin):
    """M9: call 1 had two system messages, the later calls none. The corrections must
    replace A1 and A2 where they appear, not whatever sits at len(call 1's messages)."""
    c1 = await chat(box, [system("you are"), system("helpful"), user("u1")])
    a1, a2 = assistant("echo: u1"), assistant("echo: u2")
    c2 = await chat(box, [user("u1"), a1, user("u2")])
    c3 = await chat(box, [user("u1"), a1, user("u2"), a2, user("u3")])
    calls = await calls_by_id(box)
    assert calls[c2].parent_id == c1 and calls[c3].parent_id == c2

    for call_id, text in [(c1, "FIXED 1"), (c2, "FIXED 2")]:
        r = await admin.put(f"/api/ui/traces/calls/{call_id}/correction", json={"content": text})
        assert r.status_code == 200, r.text
    r = await admin.get("/api/ui/traces/export", params={"format": "finetune"})
    lines = [json.loads(x) for x in r.text.splitlines()]
    assert [[m["content"] for m in line["messages"]] for line in lines] == [
        ["u1", "FIXED 1", "u2", "FIXED 2", "u3", "echo: u3"]
    ]


async def test_session_correction_waits_for_queued_call(box, monkeypatch):
    """M10: the newest answer is still queued when the app corrects "the session's last
    answer" (the session already exists): the correction must land on that answer."""
    headers = {"X-Session-Id": "conv-1"}
    first = await chat(box, [user("u1")], headers)
    await box.app.state.recorder.flush()

    rec = box.app.state.recorder
    gate = asyncio.Event()
    write, flush = rec._write, rec.flush

    async def held_write(batch):  # the writer is behind until someone flushes
        await gate.wait()
        await write(batch)

    async def releasing_flush():
        gate.set()
        await flush()

    monkeypatch.setattr(rec, "_write", held_write)
    monkeypatch.setattr(rec, "flush", releasing_flush)
    second = await chat(box, [user("u1"), assistant("echo: u1"), user("u2")], headers)
    assert not gate.is_set()

    r = await box.client.post(
        "/v1/box/feedback",
        json={"session_id": "conv-1", "correction": "Better answer to u2."},
        headers=box.auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["call_id"] == second != first
    async with box.app.state.traces.session() as s:
        fixes = await corrections(s, r.json()["session_id"])
    assert list(fixes) == [second]


async def test_prefix_match_prefers_longest_prefix(box):
    """M11: two runs of a deterministic agent. Run 1's third call matches run 1's second
    call (long prefix) and run 2's first call (short prefix, more recent): longest wins."""
    task, step1 = user("task"), assistant("echo: task")
    r1c1 = await chat(box, [task])
    r1c2 = await chat(box, [task, step1, user("r1")])
    r2c1 = await chat(box, [task])  # run 2 starts: same question, same answer
    r1c3 = await chat(box, [task, step1, user("r1"), assistant("echo: r1"), user("r2")])
    calls = await calls_by_id(box)
    assert calls[r1c3].parent_id == r1c2
    assert calls[r1c3].session_id == calls[r1c1].session_id != calls[r2c1].session_id

    # Same rule inside a header-keyed session.
    h = {"X-Session-Id": "agent-7"}
    a = await chat(box, [user("go")], h)
    b = await chat(box, [user("go"), assistant("echo: go"), user("more")], h)
    await chat(box, [user("go")], h)
    d = await chat(
        box,
        [user("go"), assistant("echo: go"), user("more"), assistant("echo: more"), user("x")],
        h,
    )
    calls = await calls_by_id(box)
    assert calls[d].parent_id == b and calls[b].parent_id == a


async def test_session_detail_is_paged(box, admin):
    """M13: GET /sessions/{id}?offset&limit returns one page of calls plus the total."""
    h = {"X-Session-Id": "long"}
    ids = [await chat(box, [user(f"q{i}")], h) for i in range(5)]
    await box.app.state.recorder.flush()
    sid = (await admin.get("/api/ui/traces/sessions")).json()["sessions"][0]["id"]
    r = await admin.put(f"/api/ui/traces/calls/{ids[2]}/correction", json={"content": "fix"})
    assert r.status_code == 200

    page = (
        await admin.get(f"/api/ui/traces/sessions/{sid}", params={"offset": 1, "limit": 2})
    ).json()
    assert page["calls_total"] == 5 and page["calls_offset"] == 1
    assert [c["id"] for c in page["calls"]] == ids[1:3]
    assert page["calls"][1]["correction"]["content"] == "fix"
    assert page["calls"][0]["request"]["messages"][0]["content"] == "q1"
    assert page["call_count"] == 5 and page["app_name"] == "Hermes"

    default = (await admin.get(f"/api/ui/traces/sessions/{sid}")).json()
    assert default["calls_offset"] == 0 and len(default["calls"]) == 5
    past_end = (await admin.get(f"/api/ui/traces/sessions/{sid}", params={"offset": 9})).json()
    assert past_end["calls"] == [] and past_end["calls_total"] == 5
    for bad in [{"limit": 0}, {"limit": 201}, {"offset": -1}]:
        r = await admin.get(f"/api/ui/traces/sessions/{sid}", params=bad)
        assert r.status_code == 422, bad


async def test_oversized_bodies_are_stored_truncated_and_left_out_of_exports(
    box, admin, monkeypatch
):
    """M14: bodies over MAX_STORED_BODY become a marker; matching still uses the real
    messages; exports skip those calls."""
    monkeypatch.setattr(recorder_module, "MAX_STORED_BODY", 2000)
    monkeypatch.setattr(recorder_module, "TRUNCATED_PREVIEW", 100)
    big = "x" * 5000
    c1 = await chat(box, [user(big)])
    c2 = await chat(box, [user(big), assistant(f"echo: {big}"), user("next")])
    await chat(box, [user("small")])
    calls = await calls_by_id(box)
    assert calls[c2].parent_id == c1 and calls[c2].session_id == calls[c1].session_id

    detail = (await admin.get(f"/api/ui/traces/sessions/{calls[c1].session_id}")).json()
    request = detail["calls"][0]["request"]
    sent = {"model": "assistant", "messages": [user(big)]}
    size = len(json.dumps(sent, ensure_ascii=False, separators=(",", ":")).encode())
    assert request == {"_box_truncated": True, "bytes": size, "preview": request["preview"]}
    assert len(request["preview"]) == 100 and request["preview"].startswith('{"model"')
    assert unpack(calls[c1].response_zst)["_box_truncated"] is True

    r = await admin.get("/api/ui/traces/export", params={"format": "finetune"})
    assert [json.loads(x)["messages"][0]["content"] for x in r.text.splitlines()] == ["small"]
    raw = [
        json.loads(x)
        for x in (await admin.get("/api/ui/traces/export?format=raw")).text.splitlines()
    ]
    assert sorted(len(line["calls"]) for line in raw) == [0, 1]
    assert all(line["feedback"] == [] and line["session"]["id"] for line in raw)


async def test_recording_pauses_while_disk_is_nearly_full(box, monkeypatch):
    """M14: below the free-space floor calls aren't recorded (counted), then it resumes."""
    usage = namedtuple("usage", "total used free")
    free = {"bytes": 100 * 1024**2}
    monkeypatch.setattr(recorder_module, "DISK_CHECK_INTERVAL", 0.0)
    monkeypatch.setattr(
        recorder_module.shutil,
        "disk_usage",
        lambda _p: usage(500 * 1024**3, 0, free["bytes"]),
    )
    await chat(box, [user("lost")])
    rec = box.app.state.recorder
    assert rec.stats() == {"paused_low_disk": True, "dropped_low_disk": 1, "dropped_queue_full": 0}
    free["bytes"] = 50 * 1024**3
    await chat(box, [user("kept")])
    calls = await calls_by_id(box)
    assert [unpack(c.request_zst)["messages"][0]["content"] for c in calls.values()] == ["kept"]
    assert rec.paused_low_disk is False and rec.dropped_low_disk == 1


async def test_correction_and_header_tag_caps(box):
    """M14: corrections over 1 MiB are refused; X-Box-Tags can't grow a session's tags past
    the UI's limit of 20."""
    call_id = await chat(
        box, [user("hi")], {"X-Session-Id": "t", "X-Box-Tags": ",".join(f"a{i}" for i in range(15))}
    )
    await chat(
        box,
        [user("again")],
        {"X-Session-Id": "t", "X-Box-Tags": ",".join(f"b{i}" for i in range(15))},
    )
    await box.app.state.recorder.flush()
    async with box.app.state.traces.session() as s:
        session = (await s.scalars(select(TraceSession))).one()
    assert len(session.tags) == 20 and session.tags[:15] == [f"a{i}" for i in range(15)]

    r = await box.client.post(
        "/v1/box/feedback",
        json={"call_id": call_id, "correction": "y" * (1024 * 1024 + 1)},
        headers=box.auth,
    )
    assert r.status_code == 400 and "too long" in r.json()["error"]["message"]
