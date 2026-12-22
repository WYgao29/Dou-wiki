"""Opt-in observation of one midnight. No service, state DB, timer or import.

Use the same private sample file for each of the three separate observations.
Reports bind pseudonymous sample references to the session and the observed
time differences. Neither platform IDs nor browser credentials are exported.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from douyin_wiki.adapters.favorites_time_browser import open_time_reader
from douyin_wiki.config import load_config
from douyin_wiki.errors import BrowserAuthRequiredError
from douyin_wiki.favorites_time import (
    MINUTE,
    POLICY,
    Evidence,
    ReadError,
    decode,
    instant,
    micros,
)
from douyin_wiki.favorites_verification import (
    SLOTS,
    InvalidEvidence,
    report_summary,
    save_observation,
)

ROOT = Path(__file__).resolve().parents[1]


class Click(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    work_id: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    clicked_us: int
    uncertainty_us: int = Field(ge=0, le=5 * MINUTE)
    grouped: bool
    retained: bool


class Samples(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    account: str | None = Field(default=None, min_length=1)
    timezone: str
    midnight: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    samples: list[Click] = Field(min_length=2)

    def boundary(self):
        zone = ZoneInfo(self.timezone)
        t = micros(datetime.fromisoformat(self.midnight).replace(tzinfo=zone))
        seen, sides = set(), set()
        for item in self.samples:
            delta = item.clicked_us - t
            if (
                item.work_id in seen
                or not item.retained
                or abs(delta) > 5 * MINUTE
                or (delta - item.uncertainty_us < 0 <= delta + item.uncertainty_us)
            ):
                raise ValueError("样本无效或点击误差跨日")
            seen.add(item.work_id)
            sides.add(delta >= 0)
        if len(sides) != 2:
            raise ValueError("需要午夜两侧的已知点击样本")
        return t


def now_us():
    return time.time_ns() // 1000


async def observe(reader, sample, *, now=now_us):
    """Locate every sample by exact ID. Missing is explicit, never inferred as zero."""
    t = sample.boundary()
    started = now()
    offset = started - t
    identity = reader.identity()
    if identity[0] != sample.account or not identity[1]:
        raise BrowserAuthRequiredError("原账号未授权")
    # Only decoding. In particular, never assume an untested terminal cursor.
    flags = Evidence(
        account=sample.account,
        timezone=sample.timezone,
        reader_version=reader.version,
        policy=POLICY,
        samples=[],
        reopened=False,
    )
    target = {c.work_id: c for c in sample.samples}
    found, seen = {}, set()
    cursor = 0
    mixed = False
    for _number in range(1, 51):
        if now() - started >= 2 * MINUTE or reader.identity() != identity:
            raise ReadError("核验超时或账号已变化")
        token = uuid4().hex
        reply = await reader.read(cursor, int(bool(cursor)), token)
        if reader.identity() != identity:
            raise ReadError("账号已变化")
        nxt, row = decode(reply, cursor, int(bool(cursor)), token, flags, now())
        if row:
            key = row.work.work_id
            if key in seen:
                raise ReadError("重复作品")
            seen.add(key)
            mixed |= row.work.source_kind != "video"
            if key in target:
                if row.work.source_kind != "video" or not row.work.available:
                    raise ReadError("样本不是可用视频")
                found[key] = row.timestamp
        if len(found) == len(target) or nxt < t - 10 * MINUTE:
            break
        cursor = nxt
    else:
        raise ReadError("单轮读取额度不足，无法核对")
    differences = [
        found[s.work_id] - s.clicked_us if s.work_id in found else None for s in sample.samples
    ]
    present = [d for d in differences if d is not None]
    wrong = sum(
        instant(found[s.work_id], sample.timezone).date()
        != instant(s.clicked_us, sample.timezone).date()
        for s in sample.samples
        if s.work_id in found
    )
    return {
        "policy": POLICY,
        "reader": reader.version,
        "offset_us": offset,
        "duration_us": now() - started,
        "requests": _number,
        "mixed": mixed,
        "observed": len(found),
        "missing": len(target) - len(found),
        "wrong_day": wrong,
        "delta_us_by_position": differences,
        "min_delta_us": min(present, default=None),
        "max_delta_us": max(present, default=None),
    }


async def verify(sample_file, output_dir):
    if os.environ.get("DOUYIN_WIKI_RUN_LIVE") != "1":
        raise ValueError("必须显式选择只读账号核验")
    output_dir = Path(output_dir).expanduser().resolve()
    sample_file = Path(sample_file).expanduser().resolve()
    if any(p.is_relative_to(ROOT) for p in (sample_file, output_dir)):
        raise ValueError("核验材料必须保存在仓库外")
    sample = Samples.model_validate_json(sample_file.read_bytes())
    offset = now_us() - sample.boundary()
    if not any(
        slot - (2 * MINUTE if slot == SLOTS[1] else 0) <= offset <= slot + 2 * MINUTE
        for slot in SLOTS
    ):
        raise ValueError("尚未到复查时间或已错过本次核验窗口")
    config = load_config()
    profile = config.browser_profile_dir.resolve()
    if (
        sample.timezone != config.timezone
        or profile.is_relative_to(ROOT)
        or profile.parent.is_relative_to(output_dir)
        or any(
            target.is_relative_to(p.resolve())
            for target in (sample_file, output_dir)
            for p in (config.vault_path, profile)
        )
    ):
        raise ValueError("时区、浏览器目录或核验目录不符合要求")
    session = uuid4().hex
    async with open_time_reader(config, session) as reader:
        if sample.account is None:
            sample = sample.model_copy(update={"account": reader.identity()[0]})
        async with asyncio.timeout(120):
            report = await observe(reader, sample)
    return save_observation(config, output_dir, sample, report, session)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample-file", type=Path)
    mode.add_argument("--check-only", action="store_true", help="仅校验本机报告，不打开浏览器")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.check_only:
            directory = args.output_dir.expanduser().absolute()
            if directory.resolve().is_relative_to(ROOT):
                raise InvalidEvidence("核验材料必须保存在仓库外")
            summary = report_summary(load_config(), directory, now_us())
            print(json.dumps({"passed": True, **summary}))
            return
        print(asyncio.run(verify(args.sample_file, args.output_dir)))
    except InvalidEvidence as exc:
        if args.check_only and exc.details:
            print(json.dumps({"passed": False, **exc.details}))
        raise SystemExit(str(exc)) from None
    except BrowserAuthRequiredError:
        raise SystemExit("请先在抖库专用浏览器恢复原账号授权") from None
    except Exception:
        raise SystemExit("只读核验未完成，请检查显式授权、时间、样本和网页协议") from None


if __name__ == "__main__":
    main()
