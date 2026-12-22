from dataclasses import replace
from datetime import datetime

import pytest

from douyin_wiki.favorites_time import (
    HOUR,
    MINUTE,
    POLICY,
    SECOND,
    Evidence,
    Observation,
    Progress,
    ReadError,
    Reply,
    decode,
    micros,
    scan_round,
)

ZONE = "Asia/Shanghai"
T = micros(datetime.fromisoformat("2026-12-22T00:00:00+08:00"))
DAY = 24 * HOUR
START = T - DAY


def evidence():
    samples = []
    for night in (T - 4 * DAY, T - 3 * DAY):
        for offset in (-1, 1):
            t = night + offset * MINUTE
            samples.append(
                Observation(
                    work_id=str(t),
                    clicked_us=t,
                    uncertainty_us=SECOND,
                    grouped=offset == 1,
                    after_15m=t,
                    after_2h=t,
                    after_24h=t,
                )
            )
    return Evidence(
        account="test",
        timezone=ZONE,
        reader_version="offline",
        policy=POLICY,
        samples=samples,
        reopened=True,
        confirmed_empty=True,
        confirmed_end=True,
    )


def test_null_only_accepted_on_a_zero_count_lookup_with_a_valid_next_cursor():
    body = dict(status_code=0, invalid_item_count=0, aweme_list=None, has_more=1, cursor=T)
    reply = Reply("head", 0, 0, body)
    assert decode(reply, 0, 0, "head", evidence(), T) == (T, None)
    for cursor, count, changed in [
        (0, 0, {k: v for k, v in body.items() if k != "aweme_list"}),
        (0, 0, {**body, "has_more": 0, "cursor": 0}),
        (0, 0, {**body, "cursor": 0}),
        (0, 0, {**body, "invalid_item_count": 1}),
        (0, 1, body),
        (T, 1, {**body, "cursor": T - 1}),
    ]:
        with pytest.raises(ReadError):
            decode(Reply("read", cursor, count, changed), cursor, count, "read", evidence(), T)


class Reader:
    version = "offline"
    account = "test"
    generation = "1"

    def __init__(self, *times):
        self.times = list(times)
        self.requests = []
        self.notes = set()

    def identity(self):
        return self.account, self.generation

    async def read(self, cursor, count, request_id):
        assert count == int(bool(cursor)) or (not self.times and count == 1)
        self.requests.append((cursor, count, request_id))
        i = self.times.index(cursor) + 1 if cursor else 0
        works = (
            [
                {
                    "aweme_id": str(cursor),
                    "create_time": cursor // SECOND - 5000,
                    "video": {},
                    "images": [{}] if cursor in self.notes else [],
                }
            ]
            if cursor
            else []
        )
        return Reply(
            request_id,
            cursor,
            count,
            {
                "status_code": 0,
                "invalid_item_count": 0,
                "aweme_list": works,
                "cursor": self.times[i] if i < len(self.times) else 0,
                "has_more": int(i < len(self.times)),
            },
        )


def progress():
    return Progress(account="test", zone=ZONE, start=START, end=T, due=T)


async def run(p, reader, t=T + 2 * HOUR, limit=50, proof=None):
    snapshots = []
    await scan_round(
        p,
        reader,
        proof or evidence(),
        lambda: t,
        lambda state: snapshots.append(state.model_dump_json()),
        request_limit=limit,
    )
    return Progress.model_validate_json(snapshots[-1])


@pytest.mark.parametrize(
    "fault", ["single", "late", "missing", "ambiguous", "zone", "version", "reopen"]
)
async def test_gate(fault):
    e = evidence()
    if fault == "single":
        e.samples = e.samples[:2]
    if fault == "late":
        e.samples[0].after_2h = None
    if fault == "missing":
        e.samples[0].after_24h = None
    if fault == "ambiguous":
        e.samples[0].uncertainty_us = MINUTE * 2
    if fault == "zone":
        e.timezone = "UTC"
    if fault == "version":
        e.reader_version = "old"
    if fault == "reopen":
        e.reopened = False
    reader = Reader(T - MINUTE)
    p = await run(progress(), reader, proof=e)
    assert p.state == "blocked" and not reader.requests


async def test_late():
    reader = Reader()
    p = await run(progress(), reader, T)
    assert p.state == "provisional" and p.resume == T + 15 * MINUTE and not p.as_of
    p = await run(p, reader, p.resume)
    assert p.state == "provisional" and p.resume == T + 2 * HOUR
    reader.times = [T - MINUTE]
    p = await run(p, reader, p.resume)
    assert p.state == "complete" and [r.timestamp for r in p.verified()] == [T - MINUTE]
    used = p.spent
    reader.times.insert(0, T - 1)
    assert (await run(p, reader, T + DAY)).spent == used


async def test_two_long_passes_survive_restart():
    reader = Reader(T, T - 1, START, START - 1)
    reader.notes.add(T - 1)
    p = progress()
    seen_b = False
    for i in range(12):
        p = await run(p, reader, T + 2 * HOUR + i * MINUTE, 2)
        if p.state == "complete":
            break
        seen_b |= p.first is not None
    assert seen_b and p.state == "complete"
    assert [(r.work.source_kind, r.timestamp) for r in p.verified()] == [
        ("image_note", T - 1),
        ("video", START),
    ]
    assert len(reader.requests) == p.spent


@pytest.mark.parametrize(
    "fault", ["duplicate", "missing", "mismatch", "old", "gap", "more", "time"]
)
async def test_refuse_inconsistent_pages(fault):
    class Broken(Reader):
        async def read(self, cursor, count, request_id):
            response = await super().read(cursor, count, request_id)
            if not cursor:
                return response
            if fault == "duplicate":
                response.body["cursor"] = cursor
            if fault == "missing":
                del response.body["cursor"]
            if fault == "mismatch":
                return replace(response, matches=2)
            if fault == "old":
                return replace(response, request_id="old")
            if fault == "gap":
                response.body["invalid_item_count"] = 1
            if fault == "more":
                response.body["aweme_list"] = []
            if fault == "time":
                response.body["aweme_list"][0]["create_time"] = T // SECOND + 1
            return response

    p = await run(progress(), Broken(T - 1, START))
    assert p.state in {"retry", "blocked"} and not p.as_of


async def test_no_progress_and_lost_boundary():
    r = Reader(T - 1, START)
    p = await run(progress(), r, limit=2)
    r.times.insert(1, T - 2)
    p = await run(p, r, p.resume)
    assert p.state == "retry" and not p.current.rows
    r.account = "other"
    p = await run(p, r, p.resume)
    assert p.state == "auth"
    r.account = "test"
    p = progress()
    for i in range(12):
        p = await run(p, r, T + 2 * HOUR + i * MINUTE, 1)
    assert p.state == "review" and p.resume == 0
    assert (await run(p, r, T + 5 * DAY)).spent == 12


async def test_disappearing_provisional_and_no_extra_retry():
    r = Reader(T - 1)
    p = await run(progress(), r, T)
    r.times = []
    now = T + 2 * HOUR
    for _ in range(4):
        p = await run(p, r, now)
        now = p.resume
    assert p.state == "review" and p.attempt == 3 and not p.as_of


@pytest.mark.parametrize("point", ["reserved", "last", "switch", "during_b"])
async def test_crash_keeps_spent_budget_and_rechecks_only_active_pass(point):
    reader = Reader(T - 1, T - 2, T - 3)
    saved = []

    class Interrupted(Exception):
        pass

    def save(p):
        saved.append(p.model_dump_json())
        if (
            point == "reserved"
            and p.spent == 2
            and not p.current.rows
            or point == "last"
            and not p.first
            and len(p.current.rows) == 2
            or point == "switch"
            and p.first
            and p.current.head is None
            or point == "during_b"
            and p.first
            and len(p.current.rows) == 1
        ):
            raise Interrupted

    with pytest.raises(Interrupted):
        await scan_round(progress(), reader, evidence(), lambda: T + 2 * HOUR, save)
    p = Progress.model_validate_json(saved[-1])
    before, old_page = p.spent, p.page_id
    reader.requests.clear()
    result = await run(p, reader, T + 2 * HOUR + MINUTE)
    assert result.state == "complete" and result.page_id != old_page
    assert result.spent == before + len(reader.requests)
    assert reader.requests[0][0] == {"last": T - 2, "during_b": T - 1}.get(point, 0)
    assert [r.timestamp for r in result.verified()] == reader.times
    if point in {"switch", "during_b"}:
        assert len(reader.requests) <= 4


@pytest.mark.parametrize("cap", ["rounds", "requests", "deadline"])
async def test_never_reset_budget_or_deadline_at_restart(cap):
    r = Reader(T - 1, T - 2)
    p = await run(progress(), r, limit=2)
    if cap == "rounds":
        p.rounds = 12
    if cap == "requests":
        p.requests = 599
        p.spent = 599
    clock = p.deadline if cap == "deadline" else p.resume
    end = await run(p, r, clock)
    assert end.state == "review" and not end.resume and not end.as_of
    assert end.spent == (600 if cap == "requests" else 2)
    assert (await run(end, r, T + 4 * DAY)) == end


async def test_two_individually_valid_but_different_passes_are_rejected():
    r = Reader(T - MINUTE)
    p = await run(progress(), r, limit=2)
    assert p.first and p.first.stop == "end"
    r.times = []
    after = await run(p, r, p.resume)
    assert after.state == "retry" and not after.first and not after.as_of
    assert "不一致" in after.problem
