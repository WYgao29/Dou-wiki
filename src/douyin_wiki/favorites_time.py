"""Independent time evidence and restartable one-item favorites reads."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from .adapters.favorites_api import _work
from .errors import BrowserAuthRequiredError, ExternalToolError
from .favorites_models import FavoriteWork

SECOND = 1_000_000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
POLICY = "listcollection-1/0,15,120/v1"
OFFSETS = (0, 15 * MINUTE, 2 * HOUR)
RETRY = (15 * MINUTE, HOUR, 4 * HOUR)


def micros(stamp: datetime) -> int:
    if stamp.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return (stamp.astimezone(UTC) - EPOCH) // timedelta(microseconds=1)


def instant(t: int, zone: str = "UTC") -> datetime:
    return (EPOCH + timedelta(microseconds=t)).astimezone(ZoneInfo(zone))


class Observation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    work_id: str
    clicked_us: int
    uncertainty_us: int
    grouped: bool
    after_15m: int | None
    after_2h: int | None
    after_24h: int | None


class Evidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    account: str
    timezone: str
    reader_version: str
    policy: str
    reopened: bool
    samples: list[Observation]
    observation_set: str = ""
    confirmed_empty: bool = False
    confirmed_end: bool = False

    def accepts(self, account: str, timezone: str, reader_version: str, now: int) -> bool:
        if (
            not account
            or not reader_version
            or not self.reopened
            or (account, timezone, reader_version, POLICY)
            != (self.account, self.timezone, self.reader_version, self.policy)
        ):
            return False
        nights: dict[int, set[bool]] = {}
        seen = set()
        groups = set()
        for obs in self.samples:
            click = obs.clicked_us
            t = obs.after_2h
            if (
                not obs.work_id.isascii()
                or not obs.work_id.isdecimal()
                or obs.work_id in seen
                or not 0 <= obs.uncertainty_us < 24 * HOUR
                or not 10**15 <= click < 10**16
                or t is None
                or not 10**15 <= t < 10**16
                or abs(click - t) > obs.uncertainty_us
                or obs.after_24h != t
                or obs.after_15m not in (None, t)
            ):
                return False
            seen.add(obs.work_id)
            local = instant(click, timezone)
            if any(
                instant(v, timezone).date() != local.date()
                for v in (click - obs.uncertainty_us, click + obs.uncertainty_us, t)
            ):
                return False
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
            for boundary in (micros(midnight), micros(midnight + timedelta(days=1))):
                if abs(click - boundary) <= 5 * MINUTE and now >= boundary + 24 * HOUR:
                    nights.setdefault(boundary, set()).add(click >= boundary)
                    groups.add(obs.grouped)
                    break
            else:
                return False
        return len(groups) == 2 and sum(len(ends) == 2 for ends in nights.values()) >= 2


class ReadError(ExternalToolError):
    pass


class ProtocolChanged(ReadError):
    pass


@dataclass(frozen=True)
class Reply:
    request_id: str
    cursor: int
    count: int
    body: dict
    status: int = 200
    matches: int = 1


class Reader(Protocol):
    version: str

    def identity(self) -> tuple[str, str]:
        """Account and login generation. Never credentials."""
        ...

    async def read(self, cursor: int, count: int, request_id: str) -> Reply: ...


class Row(BaseModel):
    work: FavoriteWork
    timestamp: int
    following: int | None
    published: int
    first_seen: int

    def key(self):
        return (
            self.work.work_id,
            self.work.source_kind,
            self.work.available,
            self.timestamp,
            self.following,
            self.published,
        )


class ScanPass(BaseModel):
    head: int | None = None
    cursor: int | None = None
    rows: list[Row] = Field(default_factory=list)
    stop: str = ""

    def coverage(self, start: int, end: int):
        return [r for r in self.rows if start <= r.timestamp < end]


class Progress(BaseModel):
    account: str
    zone: str
    start: int
    end: int
    due: int
    stage: int = -1
    attempt: int = 0
    rounds: int = 0
    requests: int = 0
    spent: int = 0
    deadline: int = 0
    resume: int = 0
    state: str = "unread"
    problem: str = ""
    generation: str = ""
    page_id: str = ""
    first: ScanPass | None = None
    current: ScanPass = Field(default_factory=ScanPass)
    provisional: list[Row] = Field(default_factory=list)
    as_of: int | None = None

    def reset_pair(self):
        self.first = None
        self.current = ScanPass()
        self.generation = ""
        self.as_of = None

    def stop(self, reason: str):
        self.problem = reason
        self.state = "waiting" if self.stage < 2 else "review"
        self.resume = self.due + OFFSETS[self.stage + 1] if self.stage < 2 else 0

    def fail(self, reason: str, now: int):
        self.reset_pair()
        if (
            self.attempt >= len(RETRY)
            or self.rounds >= 12
            or self.requests >= 600
            or now + RETRY[self.attempt] >= self.deadline
        ):
            self.stop(reason)
            return
        self.resume = now + RETRY[self.attempt]
        self.attempt += 1
        self.problem = reason
        self.state = "retry"

    def begin(self, now: int) -> bool:
        if self.state in {"complete", "review", "blocked", "auth"} or now < self.due:
            return False
        stage = max(i for i, delta in enumerate(OFFSETS) if self.due + delta <= now)
        if stage < self.stage:
            return False
        if stage > self.stage:
            self.stage = stage
            self.attempt = self.requests = self.rounds = self.resume = 0
            self.deadline = now + 8 * HOUR if stage == 2 else self.due + OFFSETS[stage + 1]
            self.reset_pair()
        if now >= self.deadline or self.requests >= 600 or self.rounds >= 12:
            self.stop("已达本次清点上限")
            return False
        if now < self.resume:
            return False
        self.page_id = uuid.uuid4().hex
        self.rounds += 1
        self.state = "reading"
        self.problem = ""
        self.resume = 0
        return True

    def verified(self) -> list[Row]:
        if self.first is None or not self.current.stop or not self.first.stop:
            raise ReadError("两遍尚未完成")
        a, b = self.first, self.current
        left, right = (p.coverage(self.start, self.end) for p in (a, b))
        if (a.stop, a.cursor, [r.key() for r in left]) != (
            b.stop,
            b.cursor,
            [r.key() for r in right],
        ):
            raise ReadError("两遍清点不一致")
        known = {r.work.work_id: r for r in self.provisional}
        for row in left:
            previous = known.pop(row.work.work_id, None)
            if previous:
                if (previous.timestamp, previous.work.source_kind, previous.work.available) != (
                    row.timestamp,
                    row.work.source_kind,
                    row.work.available,
                ):
                    raise ReadError("暂定作品信息变化")
                row.first_seen = min(row.first_seen, previous.first_seen)
        if known:
            raise ReadError("暂定作品已消失")
        return left

    def finish_pass(self, now: int):
        if self.first is None:
            self.first = self.current
            self.current = ScanPass()
            return
        rows = self.verified()
        if self.stage == 2:
            self.state = "complete"
            self.as_of = now
            self.resume = 0
        else:
            self.provisional = rows
            self.state = "provisional"
            self.resume = self.due + OFFSETS[self.stage + 1]


def decode(reply: Reply, cursor: int, count: int, request_id: str, evidence: Evidence, now: int):
    if (reply.request_id, reply.cursor, reply.count, reply.matches) != (
        request_id,
        cursor,
        count,
        1,
    ):
        raise ReadError("页面或响应无法唯一匹配")
    body = reply.body
    if reply.status != 200 or not isinstance(body, dict):
        raise ReadError("读取收藏失败")
    status = body.get("status_code")
    if status == 2483:
        raise BrowserAuthRequiredError("收藏需要重新登录")
    if type(status) is not int or status != 0:
        raise ReadError("未确认收藏读取成功")
    works = body.get("aweme_list")
    more = body.get("has_more")
    nxt = body.get("cursor")
    invalid = body.get("invalid_item_count")
    # A zero-count lookup may return an explicit null with a valid next
    # cursor. This is never an empty-list or last-page signal.
    if cursor == 0 and count == 0 and "aweme_list" in body and works is None and more == 1:
        works = []
    if (
        not isinstance(works, list)
        or type(more) not in (int, bool)
        or more not in (0, 1)
        or type(nxt) is not int
        or type(invalid) is not int
    ):
        raise ProtocolChanged("收藏响应格式变化")
    if invalid or len(works) != (count if cursor else 0):
        raise ReadError("作品数量或首条定位异常")
    if not more:
        if nxt != 0 or not (evidence.confirmed_end if cursor else evidence.confirmed_empty):
            raise ReadError("列表终点未经核实")
        nxt = None
    elif not (10**15 <= nxt < 10**16 and nxt <= now and (not cursor or nxt < cursor)):
        raise ReadError("收藏游标同值、逆序或无效")
    if not cursor:
        if count and nxt is not None:
            raise ReadError("空列表未确认")
        return nxt, None
    if not isinstance(works[0], dict):
        raise ReadError("作品格式异常")
    work, warning = _work(works[0], None)
    published = works[0].get("create_time")
    if work is None or warning or type(published) is not int or published <= 0:
        raise ReadError("作品信息不完整")
    if published * SECOND > cursor:
        raise ProtocolChanged("推算收藏时间早于发布")
    return nxt, Row(work=work, timestamp=cursor, following=nxt, published=published, first_seen=now)


async def scan_round(
    progress: Progress,
    reader: Reader,
    evidence: Evidence,
    now: Callable[[], int],
    save: Callable[[Progress], None],
    *,
    request_limit: int = 50,
    started: float | None = None,
):
    """The caller checks lease and evidence on every atomic save."""
    p = progress
    if not evidence.accepts(p.account, p.zone, reader.version, now()):
        p.state, p.resume, p.problem = "blocked", 0, "收藏日期未验证"
        save(p)
        return
    if started is None:
        if not p.begin(now()):
            save(p)
            return
        started = time.monotonic()
    remaining = min(50, request_limit, 600 - p.requests)
    resume = bool(p.current.rows or p.current.head is not None)

    def identify():
        account, generation = reader.identity()
        if account != p.account or not generation:
            raise BrowserAuthRequiredError("收藏账号不一致或登录状态不明")
        if p.generation and p.generation != generation:
            raise ReadError("收藏授权已变化")
        p.generation = generation

    async def read(cursor, count):
        nonlocal remaining
        identify()
        remaining -= 1
        p.requests += 1
        p.spent += 1
        request_id = f"{p.page_id}/{p.requests}"
        save(p)
        async with asyncio.timeout(120 - (time.monotonic() - started)):
            response = await reader.read(cursor, count, request_id)
        identify()
        if time.monotonic() - started >= 120 or now() >= p.deadline:
            raise ReadError("已过本时点截止时间")
        return decode(response, cursor, count, request_id, evidence, now())

    try:
        identify()
        save(p)
        while remaining > 0 and time.monotonic() - started < 120 and now() < p.deadline:
            scan = p.current
            if resume:
                resume = False
                if scan.rows:
                    tail = scan.rows[-1]
                    _, row = await read(tail.timestamp, 1)
                    if row is None or row.key() != tail.key():
                        raise ReadError("续读位置已变化")
                else:
                    head, _ = await read(0, 0)
                    if head != scan.head:
                        raise ReadError("首条已变化")
                continue
            if scan.head is None:
                head, _ = await read(0, 0)
                if head is None:
                    if not remaining:
                        break
                    await read(0, 1)
                    scan.stop = "empty"
                else:
                    scan.head = scan.cursor = head
            else:
                cursor = scan.cursor
                nxt, row = await read(cursor, 1)
                if any(r.work.work_id == row.work.work_id for r in scan.rows):
                    raise ReadError("作品重复")
                scan.rows.append(row)
                scan.cursor = nxt
                if nxt is None:
                    scan.stop = "end"
            if scan.cursor is not None and scan.cursor < p.start:
                scan.stop = "lower"
            if scan.stop:
                p.finish_pass(now())
            identify()
            save(p)
            if p.state != "reading":
                return
        if p.requests >= 600 or p.rounds >= 12 or now() + MINUTE >= p.deadline:
            p.stop("读取上限内未完成两遍校验")
        else:
            p.resume = now() + MINUTE
            p.state = "continue"
    except BrowserAuthRequiredError as exc:
        p.reset_pair()
        p.state, p.problem, p.resume = "auth", str(exc), 0
    except ProtocolChanged as exc:
        p.state, p.problem, p.resume = "blocked", str(exc), 0
    except (ExternalToolError, TimeoutError) as exc:
        p.fail(str(exc) or "读取超时", now())
    save(p)
