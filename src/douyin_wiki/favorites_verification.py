"""Turn repeatable one-item observations into local, account-bound evidence.

The verifier alone writes receipts. Reading them never launches a browser, creates
a secret, or contacts the state database. The local user and machine are trusted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .adapters.favorites_time_browser import TimeBrowserReader
from .errors import JobStateError
from .favorites_time import HOUR, MINUTE, POLICY, Evidence, Observation, instant

SLOTS = (15 * MINUTE, 2 * HOUR, 24 * HOUR)


class InvalidEvidence(JobStateError):
    pass


class SamplePoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    token: str = Field(pattern=r"^\d{1,78}$")
    click_offset_us: int = Field(ge=-5 * MINUTE, le=5 * MINUTE)
    uncertainty_us: int = Field(ge=0, le=5 * MINUTE)
    grouped: bool


class Receipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    session: str = Field(pattern=r"^[0-9a-f]{32}$")
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")
    timezone: str
    midnight_us: int = Field(ge=10**15, lt=10**16)
    samples: list[SamplePoint] = Field(min_length=2)
    policy: str
    reader: str
    offset_us: int
    duration_us: int = Field(ge=0, le=2 * MINUTE)
    requests: int = Field(ge=1, le=50)
    mixed: bool
    observed: int
    missing: int
    wrong_day: int
    delta_us_by_position: list[int | None]
    min_delta_us: int | None
    max_delta_us: int | None

    def slot(self, zone: str, now: int) -> int:
        present = [d for d in self.delta_us_by_position if d is not None]
        start = self.midnight_us + self.offset_us
        if (
            (self.policy, self.reader, self.timezone) != (POLICY, TimeBrowserReader.version, zone)
            or start + self.duration_us > now
            or instant(self.midnight_us, zone).time().isoformat() != "00:00:00"
            or not 0 <= self.wrong_day <= len(present)
            or len(self.samples) != len(self.delta_us_by_position)
            or self.observed != len(present)
            or self.missing != len(self.samples) - len(present)
            or self.min_delta_us != min(present, default=None)
            or self.max_delta_us != max(present, default=None)
            or self.requests < 1 + len(present) + int(self.mixed)
        ):
            raise InvalidEvidence("复读报告与当前读取器、时区或样本不符")
        # Allow up to one round of clock alignment. A late 2 h observation
        # cannot prove visibility by the deadline without the earlier sighting.
        for slot in SLOTS:
            early = 2 * MINUTE if slot == 2 * HOUR else 0
            if slot - early <= self.offset_us <= slot + 2 * MINUTE:
                return slot
        raise InvalidEvidence("复读时间不在核验窗口内")


def _key(config, *, create=False):
    profile = config.browser_profile_dir.expanduser().resolve()
    path = profile.parent / ".favorites-time.key"
    if path.is_relative_to(config.vault_path.resolve()):
        raise InvalidEvidence("核验密钥不能保存在知识库内")
    if create:
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(os.urandom(32))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise InvalidEvidence("本机核验密钥不可用")
        key = handle.read(33)
    if len(key) != 32:
        raise InvalidEvidence("本机核验密钥不完整")
    return key


def _mac(key: bytes, purpose: str, value) -> str:
    payload = json.dumps([purpose, value], sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _target(config):
    return [
        str(config.vault_path.resolve()),
        str(config.browser_profile_dir.resolve()),
        config.media.browser,
        config.timezone,
    ]


def account_binding(config, account: str) -> str:
    try:
        return _mac(_key(config), "account", account)
    except OSError:
        raise InvalidEvidence("本机核验密钥不可用") from None


def _directory(config, folder: Path | None) -> Path:
    profile = config.browser_profile_dir.resolve()
    if (
        not folder
        or not folder.is_absolute()
        or folder.is_symlink()
        or folder.resolve().is_relative_to(config.vault_path.resolve())
        or folder.resolve().is_relative_to(profile)
        or profile.parent.is_relative_to(folder.resolve())
    ):
        raise InvalidEvidence("请指定知识库和浏览器目录外的独立核验目录")
    return folder.resolve()


def save_observation(config, folder, sample, report, session: str):
    """Invoked only after a successful opt-in read on a newly opened profile copy."""
    directory = _directory(config, folder)
    midnight = sample.boundary()
    if (
        not sample.account
        or sample.timezone != config.timezone
        or report["reader"] != TimeBrowserReader.version
    ):
        raise InvalidEvidence("核验来源不匹配")
    key = _key(config, create=True)
    points = [
        SamplePoint(
            token=str(int(_mac(key, "work", item.work_id), 16)),
            click_offset_us=item.clicked_us - midnight,
            uncertainty_us=item.uncertainty_us,
            grouped=item.grouped,
        )
        for item in sample.samples
    ]
    receipt = Receipt(
        session=session,
        timezone=sample.timezone,
        midnight_us=midnight,
        samples=points,
        binding=_mac(key, "account", sample.account),
        **report,
    )
    data = receipt.model_dump()
    signed = {"observation": data, "mac": _mac(key, "observation", [_target(config), data])}
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"observation-{uuid4().hex}.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump(signed, handle, ensure_ascii=False, indent=2)
    return path


def _assemble(config, folder: Path | None, now: int) -> tuple[Evidence, int]:
    directory = _directory(config, folder)
    key = _key(config)
    nights = defaultdict(dict)
    accounts, sessions, signatures = set(), set(), []
    mixed = False
    for path in sorted(directory.glob("observation-*.json")):
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 128 * 1024:
            raise InvalidEvidence("核验报告文件异常")
        envelope = json.loads(path.read_bytes())
        if not isinstance(envelope, dict) or set(envelope) != {"observation", "mac"}:
            raise InvalidEvidence("只接受新版只读核验报告")
        data = envelope["observation"]
        expected = _mac(key, "observation", [_target(config), data])
        if not isinstance(envelope["mac"], str) or not hmac.compare_digest(
            envelope["mac"], expected
        ):
            raise InvalidEvidence("核验报告来自其他环境或内容已变更")
        receipt = Receipt.model_validate(data)
        signatures.append(expected)
        slot = receipt.slot(config.timezone, now)
        night = nights[receipt.midnight_us]
        if slot in night or receipt.session in sessions:
            raise InvalidEvidence("复读时点或浏览器会话重复")
        sessions.add(receipt.session)
        accounts.add(receipt.binding)
        night[slot] = receipt
        mixed |= receipt.mixed
    dates = {instant(midnight, config.timezone).date() for midnight in nights}
    if len(dates) < 2 or len(accounts) != 1 or not mixed:
        raise InvalidEvidence("需要同一账号的两个午夜及图文混排样本")
    samples = []
    late = False
    wrong_day = False
    for midnight, reads in sorted(nights.items()):
        if set(reads) != set(SLOTS):
            raise InvalidEvidence("每晚都必须完成 15 分钟、2 小时和 24 小时复读")
        early, check, final = (reads[slot] for slot in SLOTS)
        if not early.samples == check.samples == final.samples:
            raise InvalidEvidence("复读样本、分组、顺序或独立点击时间变化")
        if {p.click_offset_us >= 0 for p in early.samples} != {True, False}:
            raise InvalidEvidence("缺少午夜两侧的点击")
        wrong_day |= any(r.wrong_day for r in reads.values())
        for i, point in enumerate(early.samples):
            click = midnight + point.click_offset_us
            a, b, c = (r.delta_us_by_position[i] for r in (early, check, final))
            if (
                b is None
                or c is None
                or (a is None and check.offset_us + check.duration_us > 2 * HOUR)
            ):
                late = True
            samples.append(
                Observation(
                    work_id=point.token,
                    clicked_us=click,
                    grouped=point.grouped,
                    uncertainty_us=point.uncertainty_us,
                    after_15m=click + a if a is not None else None,
                    after_2h=click + b if b is not None else None,
                    after_24h=click + c if c is not None else None,
                )
            )
    account = accounts.pop()
    proof = Evidence(
        account=account,
        timezone=config.timezone,
        reader_version=TimeBrowserReader.version,
        policy=POLICY,
        reopened=len(sessions) > 1,
        observation_set=_mac(key, "set", sorted(signatures)),
        samples=samples,
    )
    if (
        late
        or wrong_day
        or not proof.accepts(account, config.timezone, TimeBrowserReader.version, now)
    ):
        reason = (
            "无法证明持续保留的样本在两小时内可见且复读完整"
            if late
            else "按日派发证据不足或出现时间反例"
        )
        raise InvalidEvidence(reason, details=_metrics(proof, len(dates)))
    return proof, len(dates)


def _checked_reports(config, folder: Path | None, now: int) -> tuple[Evidence, int]:
    try:
        return _assemble(config, folder, now)
    except (OSError, ValueError, TypeError, OverflowError, KeyError, RecursionError):
        raise InvalidEvidence("收藏日期未验证，本机核验材料缺失或无效") from None


def _metrics(proof: Evidence, nights: int) -> dict[str, int | None]:
    deltas = []
    wrong_day = changed = 0
    for sample in proof.samples:
        click_day = instant(sample.clicked_us, proof.timezone).date()
        times = (sample.after_15m, sample.after_2h, sample.after_24h)
        values = [t for t in times if t is not None]
        deltas.extend(t - sample.clicked_us for t in values)
        wrong_day += any(instant(t, proof.timezone).date() != click_day for t in values)
        changed += len(set(values)) > 1
    return {
        "midnights": nights,
        "samples": len(proof.samples),
        "missing_15m": sum(s.after_15m is None for s in proof.samples),
        "missing_2h": sum(s.after_2h is None for s in proof.samples),
        "missing_24h": sum(s.after_24h is None for s in proof.samples),
        "min_delta_us": min(deltas, default=None),
        "max_delta_us": max(deltas, default=None),
        "wrong_day": wrong_day,
        "changed_time": changed,
    }


def report_summary(config, folder: Path, now: int) -> dict[str, int | None]:
    """Offline preflight. Return aggregate metrics only, never an enrollment token."""
    return _metrics(*_checked_reports(config, folder, now))


def verified_evidence(config, now: int) -> Evidence:
    if not config.favorites_daily.allow_browser:
        raise InvalidEvidence("未允许按日读取专用浏览器")
    proof, _ = _checked_reports(config, config.favorites_daily.reports_dir, now)
    return proof
