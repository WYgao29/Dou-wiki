from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import mimetypes
import re
import subprocess
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from ..config import MediaSettings
from ..errors import (
    BrowserAuthRequiredError,
    ExternalToolError,
    InvalidShareTextError,
    VideoUnavailableError,
)
from ..models import (
    AuthCheckResult,
    CreatorInventoryResult,
    CreatorInventoryWork,
    CreatorProfile,
    SourceKind,
)
from .creator_daily_evidence import DailyPageEvidence
from .image_download import ImageDownloadRejected, download_image_playwright
from .image_note import _page_auth_blocked, _usable_auth_cookies
from .media import preferred_yt_dlp_cookie_spec
from .share import DouyinShareResolver, extract_creator_sec_uid, extract_douyin_url


def creator_id_for(sec_uid: str) -> str:
    return f"dyc-{hashlib.sha256(sec_uid.encode()).hexdigest()[:16]}"


def transient_creator_network_error(exc: Exception) -> bool:
    """Recognize retryable transport failures, including wrapped short-link requests."""
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, (TimeoutError, ConnectionError, httpx.TransportError)):
            return True
        if isinstance(cause, httpx.HTTPStatusError) and (
            cause.response.status_code in {408, 429} or cause.response.is_server_error
        ):
            return True
        if type(cause).__module__.startswith("playwright."):
            from playwright.async_api import TimeoutError as BrowserTimeout

            if isinstance(cause, BrowserTimeout) or any(code in str(cause) for code in (
                "ERR_TIMED_OUT", "ERR_CONNECTION_", "ERR_NETWORK_CHANGED",
                "ERR_INTERNET_DISCONNECTED", "ERR_NAME_NOT_RESOLVED", "ERR_HTTP2_PROTOCOL_ERROR",
            )):
                return True
        cause = cause.__cause__
    return False


def _profile_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _release_profile_lock(handle: Any) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _first_url(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("http"):
        return value
    if isinstance(value, list):
        for item in value:
            if result := _first_url(item):
                return result
    if isinstance(value, dict):
        for key in ("url_list", "download_url_list", "url", "uri"):
            if key in value and (result := _first_url(value[key])):
                return result
    return None


def _author_from_node(node: Any, *, work_id: str | None = None) -> dict[str, Any] | None:
    if isinstance(node, dict):
        node_work_id = str(node.get("aweme_id") or node.get("item_id") or "")
        author = node.get("author")
        if (
            isinstance(author, dict)
            and author.get("sec_uid")
            and (work_id is None or node_work_id == work_id)
        ):
            return author
        for child in node.values():
            if result := _author_from_node(child, work_id=work_id):
                return result
    elif isinstance(node, list):
        for child in node:
            if result := _author_from_node(child, work_id=work_id):
                return result
    return None


def _work_from_aweme(detail: dict[str, Any]) -> CreatorInventoryWork | None:
    work_id = str(detail.get("aweme_id") or detail.get("item_id") or "")
    if not work_id.isdigit():
        return None
    image_info = detail.get("image_post_info")
    images = detail.get("images") or (
        image_info.get("images") if isinstance(image_info, dict) else None
    )
    source_kind = SourceKind.IMAGE_NOTE if images else SourceKind.VIDEO
    route = "note" if source_kind == SourceKind.IMAGE_NOTE else "video"
    description = str(detail.get("desc") or detail.get("description") or "").strip()
    title = description.splitlines()[0][:160] if description else "抖音作品"
    published_at = None
    with suppress(TypeError, ValueError, OverflowError, OSError):
        timestamp = float(detail.get("create_time") or 0)
        if timestamp:
            published_at = datetime.fromtimestamp(timestamp, UTC)
    video = detail.get("video") if isinstance(detail.get("video"), dict) else {}
    duration = video.get("duration") or detail.get("duration")
    duration_seconds = None
    with suppress(TypeError, ValueError):
        value = float(duration)
        duration_seconds = value / 1000
    cover = None
    for candidate in (
        detail.get("cover"),
        video.get("cover"),
        video.get("origin_cover"),
        video.get("dynamic_cover"),
        images[0] if isinstance(images, list) and images else None,
    ):
        if cover := _first_url(candidate):
            break
    return CreatorInventoryWork(
        work_id=work_id,
        source_kind=source_kind,
        canonical_url=f"https://www.douyin.com/{route}/{work_id}",
        original_url=f"https://www.douyin.com/{route}/{work_id}",
        title=title,
        published_at=published_at,
        duration_seconds=duration_seconds,
        thumbnail_url=cover,
        is_pinned=bool(detail.get("is_top") or detail.get("is_pinned")),
    )


def _collect_post_payload(payload: Any) -> tuple[list[CreatorInventoryWork], bool | None]:
    works: list[CreatorInventoryWork] = []
    has_more: bool | None = None

    def visit(node: Any) -> None:
        nonlocal has_more
        if isinstance(node, dict):
            if node.get("aweme_id") and (work := _work_from_aweme(node)):
                works.append(work)
            if "has_more" in node and isinstance(node.get("has_more"), (bool, int)):
                has_more = bool(node["has_more"])
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(payload)
    unique = {item.work_id: item for item in works}
    return list(unique.values()), has_more


def _profile_requires_login(payload: Any) -> bool:
    if not isinstance(payload, dict) or payload.get("status_code", 0) == 0:
        return False
    return str(payload.get("status_code")) == "2483" or bool(re.search(
        r"请.*登录|未登录|登录.*(?:失效|过期)|login\s+(?:required|expired)|not\s+logged\s+in",
        str(payload.get("status_msg") or ""), re.I,
    ))


def _daily_post_page(
    payload: Any, profile_id: str, requested_id: str | None, *,
    uid: str | None = None, listed_ids: set[str] | None = None,
    evidence: list[tuple[CreatorInventoryWork, str]] | None = None,
) -> tuple[list[CreatorInventoryWork], bool | None] | None:
    """Use only the profile feed's own posts, ignoring nested or recommended works."""
    if not isinstance(payload, dict):
        return None
    targeted = requested_id == profile_id or (uid is not None and requested_id == uid)
    if requested_id and not targeted:
        return None
    code = payload.get("status_code", 0)
    if code != 0:
        if targeted and _profile_requires_login(payload):
            raise BrowserAuthRequiredError("博主主页要求重新登录抖音")
        return None
    more = payload.get("has_more")
    last_page = more in (0, False, "0") if more in (0, 1, "0", "1") else None
    items = payload.get("aweme_list")
    if "aweme_list" in payload and items is None and last_page and targeted:
        items = []
    if not isinstance(items, list):
        return None
    works = []
    verified = targeted
    unresolved = False
    for item in items:
        if not isinstance(item, dict):
            unresolved = True
            continue
        author = item.get("author") if isinstance(item.get("author"), dict) else {}
        sec_id = str(author.get("sec_uid") or "")
        author_uid = str(author.get("uid") or "")
        if sec_id and sec_id != profile_id:
            continue
        if uid and author_uid and author_uid != uid:
            unresolved |= sec_id == profile_id or not author_uid.isdigit()
            continue
        if sec_id == profile_id or (uid and author_uid == uid):
            verified = True
        elif author_uid or not targeted:
            unresolved = True
            continue
        work_id = str(item.get("aweme_id") or item.get("item_id") or "")
        if listed_ids is not None and work_id.isdigit():
            # The profile total includes articles and image posts as well as videos.
            listed_ids.add(work_id)
        try:
            share = urlsplit(str(item.get("share_url") or ""))
        except ValueError:
            unresolved = True
            continue
        route = ""
        if share.scheme in {"http", "https"} and share.hostname in {
            "www.douyin.com", "douyin.com", "www.iesdouyin.com", "iesdouyin.com",
        }:
            route = share.path.removeprefix("/share").rstrip("/")
        if route in {f"/article/{work_id}", f"/note/{work_id}", f"/gallery/{work_id}"}:
            continue
        image_info = item.get("image_post_info")
        images = item.get("images") or (
            image_info.get("images") if isinstance(image_info, dict) else None
        )
        if images and (
            not isinstance(images, list) or not all(isinstance(img, dict) for img in images)
            or not any(_first_url(img) or _first_url(img.get("display_image"))
                       or str(img.get("uri") or "").strip() for img in images)
            or route == f"/video/{work_id}"
        ):
            unresolved = True
            continue
        work = _work_from_aweme(item)
        video = item.get("video")
        duration = work.duration_seconds if work else None
        if work and (
            work.source_kind == SourceKind.IMAGE_NOTE
            or route == f"/video/{work_id}"
            or (duration is not None and math.isfinite(duration) and duration > 0)
            or (isinstance(video, dict) and (
                _first_url(video.get("play_addr")) or _first_url(video.get("download_addr"))
            ))
        ):
            works.append(work)
            if evidence is not None:
                required_uid = (author_uid if author_uid.isascii() and author_uid.isdigit()
                                else uid if requested_id == uid else "")
                evidence.append((work, required_uid or ""))
        else:
            unresolved = True
    if not verified:
        return None
    return works, None if unresolved else last_page


def _merge_profile(primary: dict, other: dict) -> dict:
    """Prefer profile fields but keep disagreement about identity or totals in either order."""
    merged = {**other, **primary}
    for key, conflict in (("uid", "_conflicting_uid"), ("aweme_count", "_conflicting_count")):
        values = set()
        for profile in (primary, other):
            value = str(profile.get(key, ""))
            if value.isascii() and value.isdigit():
                values.add(value if key == "uid" else int(value))
        if primary.get(conflict) or other.get(conflict) or len(values) > 1:
            merged[conflict] = True
            merged.pop(key, None)
        elif values:
            merged[key] = next(iter(values))
        else:
            merged.pop(key, None)
    return merged


def _matching_profile(node: Any, profile_id: str) -> dict[str, Any] | None:
    """Collect all evidence for the same creator, preferring the explicit user object."""
    match = None
    if isinstance(node, dict):
        if node.get("sec_uid") and (
            str(node["sec_uid"]) == profile_id
            or (profile_id.isdigit() and str(node.get("uid")) == profile_id)
        ):
            match = _merge_profile(node, {})
        children = ([node["user"], *(v for k, v in node.items() if k != "user")]
                    if "user" in node else node.values())
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        if candidate := _matching_profile(child, profile_id):
            match = _merge_profile(match, candidate) if match else candidate
    return match


def _profile_from_author(
    author: dict[str, Any], original_url: str, *, daily: bool = False,
) -> CreatorProfile:
    sec_uid = str(author.get("sec_uid") or "")
    optional = {}
    nickname = author.get("nickname") or (author.get("unique_id") if not daily else None)
    if nickname:
        optional["nickname"] = str(nickname)
    if isinstance(author.get("signature"), str):
        optional["signature"] = author["signature"]
    if str(author.get("aweme_count")).isdigit():
        optional["reported_work_count"] = int(author["aweme_count"])
    return CreatorProfile(
        sec_uid=sec_uid,
        canonical_url=f"https://www.douyin.com/user/{sec_uid}",
        original_url=original_url,
        uid=str(author.get("uid") or "") or None,
        unique_id=str(author.get("unique_id") or "") or None,
        avatar_url=_first_url(author.get("avatar_larger") or author.get("avatar_thumb")),
        **optional,
    )


@dataclass
class _PostPage:
    next_cursor: str | None
    last: bool | None
    before_window: bool
    ids: set[str]


def _daily_coverage(pages: dict[str, _PostPage]) -> tuple[bool, bool, bool, int]:
    """Only the cursor chain starting at the first page can prove coverage."""
    cursor = "0"
    visited = set()
    ids = set()
    while cursor in pages and cursor not in visited:
        visited.add(cursor)
        page = pages[cursor]
        ids.update(page.ids)
        if page.last is None:
            return False, False, True, len(ids)
        if page.last or page.before_window:
            return page.last, page.before_window, False, len(ids)
        if not page.next_cursor:
            break
        cursor = page.next_cursor
    return False, False, False, len(ids)


class _DailyFeed:
    def __init__(self, profile_url: str, since: datetime, folder: Path):
        self.expected = extract_creator_sec_uid(profile_url)
        self.since = since
        self.history = DailyPageEvidence(folder, profile_url, since)
        self.previous_sec_uid = (self.history.previous_owner()
                                 if self.expected and self.expected.isdigit() else None)
        self.author: dict = {}
        self.requests: list[tuple[str | None, str, Any]] = []
        self.processed = 0
        self.identity = None
        self.pages: dict[str, _PostPage] = {}
        self.listed: set[str] = set()
        self.works: dict[str, CreatorInventoryWork] = {}
        self.conflicts: set[str] = set()
        self.requires_login = False
        self.profile_confirms_zero = False

    def add_work(self, work: CreatorInventoryWork) -> None:
        previous = self.works.setdefault(work.work_id, work)
        if previous.source_kind != work.source_kind or (
            previous.published_at and work.published_at
            and previous.published_at != work.published_at
        ):
            self.conflicts.add(work.work_id)
        elif not previous.published_at and work.published_at:
            self.works[work.work_id] = work

    def receive(self, url: str, payload: Any) -> None:
        query = parse_qs(urlsplit(url).query)
        requested = next(iter(query.get("sec_user_id") or query.get("user_id") or []), None)
        post = "aweme/post" in url.lower()
        if self.expected and (candidate := _matching_profile(payload, self.expected)):
            identities = {None, self.expected, self.author.get("uid"), self.author.get("sec_uid"),
                          candidate.get("uid"), candidate.get("sec_uid")}
            unknown_numeric = (requested and requested.isdigit()
                               and not (candidate.get("uid") or self.author.get("uid")))
            if requested in identities or unknown_numeric:
                self.author = (_merge_profile(self.author, candidate) if post
                               else _merge_profile(candidate, self.author))
        sec_uid = str(self.author.get("sec_uid") or self.previous_sec_uid or self.expected)
        uid = self.author.get("uid")
        if post:
            cursor = query.get("max_cursor") or query.get("cursor") or ["0"]
            self.requests.append((requested, cursor[0], payload))
            if requested == self.expected and self.previous_sec_uid and not self.author:
                self.requires_login |= _profile_requires_login(payload)
        elif requested in {None, self.expected, sec_uid, uid}:
            if requested is not None:
                self.requires_login |= _profile_requires_login(payload)
            if isinstance(payload, dict) and payload.get("status_code", 0) == 0:
                # A zero in a nested post preview cannot establish an empty creator profile.
                for container in (payload, payload.get("data")):
                    if not isinstance(container, dict):
                        continue
                    for record in (container, container.get("user"), container.get("user_info")):
                        if (isinstance(record, dict) and record.get("sec_uid") == sec_uid
                                and str(record.get("aweme_count")) == "0"):
                            self.profile_confirms_zero = True

        changed = self.identity != (sec_uid, uid)
        if changed:
            self.identity = (sec_uid, uid)
            self.processed = 0
            self.works.clear()
            self.conflicts.clear()
            self.pages.clear()
            self.listed.clear()
        batch = []
        for index in range(self.processed, len(self.requests)):
            requested, cursor, data = self.requests[index]
            ids: set[str] = set()
            evidence: list[tuple[CreatorInventoryWork, str]] = []
            try:
                parsed = _daily_post_page(data, sec_uid, requested, uid=uid,
                                          listed_ids=ids, evidence=evidence)
            except BrowserAuthRequiredError:
                self.requires_login = True
                continue
            if parsed is None:
                continue
            works, last_page = parsed
            self.listed.update(ids)
            ordinary = [w for w in works if not w.is_pinned]
            before = bool(ordinary) and len(works) == len(ids) and all(
                w.published_at and w.published_at < self.since for w in ordinary
            )
            next_cursor = data.get("max_cursor", data.get("next_cursor"))
            self.pages[cursor] = _PostPage(
                str(next_cursor) if next_cursor is not None else None, last_page, before, ids,
            )
            for work in works:
                self.add_work(work)
            batch.extend(evidence)
        self.history.record(sec_uid, batch, replace_attempt=changed, conflicts=self.conflicts)
        self.processed = len(self.requests)


class DouyinCreatorAdapter:
    """Resolve a creator from a profile or work URL and inventory public posts."""

    def __init__(
        self,
        settings: MediaSettings,
        profile_dir: Path,
        resolver: DouyinShareResolver | None = None,
    ) -> None:
        self.settings = settings
        self.profile_dir = profile_dir
        self.resolver = resolver or DouyinShareResolver()
        self._process_lock = asyncio.Lock()

    def _launch_options(self, *, headless: bool) -> dict[str, Any]:
        browser = self.settings.browser.lower()
        if browser == "edge":
            browser = "msedge"
        options: dict[str, Any] = {
            "user_data_dir": str(self.profile_dir),
            "headless": headless,
            "locale": "zh-CN",
            "viewport": {"width": 1440, "height": 1000},
        }
        if browser in {
            "chrome",
            "chrome-beta",
            "chrome-dev",
            "chrome-canary",
            "msedge",
            "msedge-beta",
            "msedge-dev",
            "msedge-canary",
        }:
            options["channel"] = browser
        return options

    @asynccontextmanager
    async def _locked_profile(self):
        async with self._process_lock:
            lock_path = self.profile_dir.parent / f"{self.profile_dir.name}.lock"
            handle = await asyncio.to_thread(_profile_lock, lock_path)
            try:
                yield
            finally:
                await asyncio.to_thread(_release_profile_lock, handle)

    async def check_auth(self) -> AuthCheckResult:
        if not self.profile_dir.exists():
            return AuthCheckResult(
                scope="creator",
                state="missing",
                ok=False,
                cookie_source=str(self.profile_dir),
                message="博主清点使用的专用浏览器会话尚未登录",
                action="douyin-wiki auth douyin",
            )
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return AuthCheckResult(
                scope="creator",
                state="unavailable",
                ok=False,
                cookie_source=str(self.profile_dir),
                message="未安装 Playwright，无法清点博主主页",
                action="uv sync",
            )
        async with self._locked_profile():
            try:
                async with async_playwright() as playwright:
                    context = await playwright.chromium.launch_persistent_context(
                        **self._launch_options(headless=True)
                    )
                    page = context.pages[0] if context.pages else await context.new_page()
                    response = await page.goto(
                        "https://www.douyin.com/", wait_until="domcontentloaded", timeout=60_000
                    )
                    await page.wait_for_timeout(750)
                    cookies = await context.cookies("https://www.douyin.com/")
                    body = (await page.locator("body").inner_text(timeout=10_000))[:20_000]
                    status = response.status if response else None
                    final_url = page.url
                    await context.close()
                ready = bool(_usable_auth_cookies(cookies)) and not _page_auth_blocked(
                    body, status, final_url
                )
                return AuthCheckResult(
                    scope="creator",
                    state="ready" if ready else "needs_login",
                    ok=ready,
                    server_verified=True,
                    cookie_source=str(self.profile_dir),
                    message=(
                        "专用浏览器可以访问抖音博主主页" if ready else "专用浏览器需要重新登录抖音"
                    ),
                    action=None if ready else "douyin-wiki auth douyin",
                )
            except Exception as exc:
                return AuthCheckResult(
                    scope="creator",
                    state="error",
                    ok=False,
                    cookie_source=str(self.profile_dir),
                    message=f"博主会话验证失败：{type(exc).__name__}",
                    action="douyin-wiki auth douyin",
                )

    async def inventory(
        self, source_text: str, target_dir: Path, *, published_since: datetime | None = None
    ) -> CreatorInventoryResult:
        source_url = extract_douyin_url(source_text)
        sec_uid = extract_creator_sec_uid(source_url)
        work_id: str | None = None
        work_url: str | None = None
        if sec_uid is None:
            # Profile short links redirect to /share/user/<sec_uid> (or /user/<sec_uid>).
            # Work short links still resolve to a video/note ID. Prefer sec_uid from the
            # redirect chain when the share resolver finds no work identity.
            try:
                resolved = await self.resolver.resolve(source_text)
            except InvalidShareTextError as exc:
                for candidate in (exc.details or {}).get("redirect_chain") or []:
                    sec_uid = extract_creator_sec_uid(str(candidate))
                    if sec_uid:
                        break
                else:
                    raise
            else:
                work_id = resolved.video_id
                work_url = resolved.canonical_url

        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ExternalToolError("未安装 Playwright；请运行 uv sync") from exc

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        target_dir.mkdir(parents=True, exist_ok=True)
        async with self._locked_profile(), async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                **self._launch_options(headless=True)
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                cookies = await context.cookies("https://www.douyin.com/")
                if not _usable_auth_cookies(cookies):
                    raise BrowserAuthRequiredError(
                        "博主主页清点需要专用浏览器登录",
                        details={"action": "douyin-wiki auth douyin"},
                    )

                if sec_uid is None and work_url and work_id:
                    sec_uid = await self._creator_from_work(page, work_url, work_id)
                    if sec_uid is None:
                        sec_uid = await asyncio.to_thread(self._yt_dlp_creator_sec_uid, work_url)
                    if sec_uid is None:
                        raise VideoUnavailableError("无法从该作品识别稳定的博主主页")

                profile_url = f"https://www.douyin.com/user/{sec_uid}"
                return await self._inventory_profile(
                    context, page, profile_url, original_url=source_url, target_dir=target_dir,
                    published_since=published_since,
                )
            finally:
                await context.close()

    async def _creator_from_work(self, page: Any, url: str, work_id: str) -> str | None:
        payloads: list[Any] = []

        async def capture(response: Any) -> None:
            lowered = response.url.lower()
            if not any(token in lowered for token in ("aweme/detail", "aweme/v1/web/aweme")):
                return
            if "json" not in response.headers.get("content-type", "").lower():
                return
            with suppress(Exception):
                payloads.append(await response.json())

        page.on("response", capture)
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(2000)
        for payload in payloads:
            if (author := _author_from_node(payload, work_id=work_id)) and (
                sec_uid := author.get("sec_uid")
            ):
                return str(sec_uid)
        scripts = await page.locator('script[type="application/ld+json"]').all_text_contents()
        for raw in scripts:
            with suppress(json.JSONDecodeError):
                data = json.loads(raw)
                for item in data.get("itemListElement", []):
                    candidate = str(item.get("item") or "")
                    if sec_uid := extract_creator_sec_uid(candidate):
                        return sec_uid
        return None

    def _yt_dlp_creator_sec_uid(self, url: str) -> str | None:
        browser, _, _ = preferred_yt_dlp_cookie_spec(self.profile_dir, self.settings)
        try:
            result = subprocess.run(
                [
                    "yt-dlp",
                    "--no-playlist",
                    "--cookies-from-browser",
                    browser,
                    "--simulate",
                    "--no-warnings",
                    "--print",
                    "%(channel_url)s",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if result.returncode:
            return None
        return extract_creator_sec_uid(result.stdout.strip())

    async def _inventory_profile(
        self,
        context: Any,
        page: Any,
        profile_url: str,
        *,
        original_url: str,
        target_dir: Path,
        published_since: datetime | None = None,
    ) -> CreatorInventoryResult:
        post_payloads: list[Any] = []
        other_payloads: list[Any] = []
        expected_sec_uid = extract_creator_sec_uid(profile_url)
        daily = None
        if published_since is not None:
            daily = _DailyFeed(profile_url, published_since, target_dir)
        pending_responses: set[asyncio.Task] = set()
        scan_interrupted = False
        unreadable_response = False
        capture_error = None
        accepting = True

        async def capture(response: Any) -> None:
            nonlocal unreadable_response, capture_error
            lowered = response.url.lower()
            if "json" not in response.headers.get("content-type", "").lower():
                return
            if not any(token in lowered for token in ("aweme/post", "user/profile", "user/detail")):
                return
            try:
                payload = await response.json()
            except Exception:
                unreadable_response = True
                return
            if not accepting:
                return
            if daily:
                try:
                    daily.receive(response.url, payload)
                except Exception as exc:
                    capture_error = exc
            elif "aweme/post" in lowered:
                post_payloads.append(payload)
            else:
                other_payloads.append(payload)

        def receive(response):
            task = asyncio.create_task(capture(response))
            pending_responses.add(task)
            task.add_done_callback(pending_responses.discard)
            return task

        page.on("response", receive)
        try:
            response = await page.goto(profile_url, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(2000)
            body = (await page.locator("body").inner_text(timeout=10_000))[:50_000]
            if _page_auth_blocked(body, response.status if response else None, page.url):
                if not daily:
                    raise BrowserAuthRequiredError("博主主页要求登录或安全验证",
                                                   details={"action": "douyin-wiki auth douyin"})
                daily.requires_login = True
        except Exception as exc:
            if not daily or not transient_creator_network_error(exc):
                raise
            if not daily.requests and not pending_responses and not daily.history.exists():
                raise
            scan_interrupted = True

        discovered: dict[str, CreatorInventoryWork] = {}
        terminal = reached_start = ownership_gap = False
        idle_rounds, previous_count, processed, covered_count = 0, -1, 0, 0
        for _ in range(500):
            if capture_error:
                raise capture_error
            if daily:
                terminal, reached_start, ownership_gap, covered_count = _daily_coverage(daily.pages)
                count = len(daily.listed)
            else:
                for payload in post_payloads[processed:]:
                    works, has_more = _collect_post_payload(payload)
                    terminal |= has_more is False
                    for work in works:
                        discovered.setdefault(work.work_id, work)
                processed = len(post_payloads)
                count = len(discovered)
            idle_rounds = idle_rounds + 1 if count == previous_count else 0
            previous_count = count
            covered = (terminal or reached_start) and not ownership_gap
            if covered or idle_rounds >= 5 or scan_interrupted or (daily and daily.requires_login):
                if daily and pending_responses:
                    _, unfinished = await asyncio.wait(tuple(pending_responses), timeout=2)
                    if unfinished:
                        scan_interrupted = True
                        for task in unfinished:
                            task.cancel()
                        await asyncio.gather(*unfinished, return_exceptions=True)
                    continue
                break
            try:
                await page.evaluate(
                    """() => {
                      const container = document.querySelector('.route-scroll-container');
                      if (container) container.scrollTop = container.scrollHeight;
                      else window.scrollTo(0, document.documentElement.scrollHeight);
                    }"""
                )
                await page.wait_for_timeout(1000)
            except Exception as exc:
                if not daily or not transient_creator_network_error(exc):
                    raise
                if not (daily.requests or pending_responses or daily.history.exists()):
                    raise
                scan_interrupted = True

        accepting = False
        if capture_error:
            raise capture_error
        author = daily.author if daily else next((
            candidate for payload in [*other_payloads, *post_payloads]
            if expected_sec_uid and (candidate := _matching_profile(payload, expected_sec_uid))
        ), None)
        if not author and daily and daily.previous_sec_uid:
            # Only a fresh response may confirm coverage for the numeric profile.
            # Its earlier verified identity still lets us recover confirmed works.
            author = {"sec_uid": daily.previous_sec_uid, "uid": expected_sec_uid}
        if not author:
            if str(expected_sec_uid).isdigit():
                if daily and daily.requires_login:
                    raise BrowserAuthRequiredError("博主主页要求重新登录抖音")
                raise VideoUnavailableError("无法把数字 uid 解析为稳定的 sec_uid")
            author = {"sec_uid": expected_sec_uid}
            title = ""
            if not scan_interrupted and not (daily and daily.requires_login):
                try:
                    title = (await page.title()).strip()
                except Exception as exc:
                    if not daily or not transient_creator_network_error(exc):
                        raise
                    scan_interrupted = True
            if published_since is None or title.endswith("的抖音 - 抖音"):
                author["nickname"] = title.removesuffix("的抖音 - 抖音").strip()

        if daily and str(author.get("aweme_count")) == "0" and not daily.profile_confirms_zero:
            author = {key: value for key, value in author.items() if key != "aweme_count"}
        profile = _profile_from_author(author, original_url, daily=published_since is not None)
        reported = profile.reported_work_count
        complete = terminal or (reported is not None and len(discovered) >= reported)
        warnings: list[str] = []
        if daily:
            uid_conflict = bool(daily.author.get("_conflicting_uid"))
            for work in daily.history.previous(
                profile.sec_uid, profile.uid, conflicting_uid=uid_conflict,
            ):
                daily.add_work(work)
            if daily.requires_login and not daily.works:
                raise BrowserAuthRequiredError("博主主页要求重新登录抖音")
            complete = terminal or reached_start
            if daily.requires_login:
                complete = False
                warnings.append("主页要求重新登录，已保留确认的作品。")
            elif daily.previous_sec_uid and not daily.author:
                complete = False
                warnings.append("本次未核实数字 UID 对应的博主主页，已保留上次确认的作品。")
            elif uid_conflict or daily.conflicts:
                complete = False
                warnings.append("主页返回的作者身份、作品类型或发布时间不一致。")
            elif daily.author.get("_conflicting_count"):
                complete = False
                warnings.append("主页返回的作品总数不一致，本期检查未完成。")
            elif scan_interrupted or unreadable_response:
                complete = False
                warnings.append("读取主页分页中断，已保留确认的作品。")
            elif ownership_gap:
                warnings.append("部分作品的作者身份或作品类型尚未核实")
            elif (
                terminal and not reached_start
                and reported is not None and covered_count < reported
            ):
                complete = False
                warnings.append(f"主页显示 {reported} 条作品，实际取得 {covered_count} 条")
            elif terminal and not covered_count and reported is None:
                complete = False
                warnings.append("主页返回空清单，尚未核实博主的作品总数。")
            elif not complete:
                warnings.append("无法确认本期主页分页是否完整")
        elif reported is not None and len(discovered) != reported:
            complete = False
            warnings.append(f"主页显示 {reported} 条作品，实际取得 {len(discovered)} 条")
        elif not terminal and reported is None:
            complete = False
            warnings.append("无法确认主页分页是否完整")
        if not (daily.requests if daily else post_payloads):
            complete = False
            warnings.append("未取得主页的结构化作品列表；为避免混入推荐内容，未使用全页链接兜底")

        works = ([work for key, work in daily.works.items() if key not in daily.conflicts]
                 if daily else list(discovered.values()))
        if published_since is None:
            for index, work in enumerate(works, start=1):
                if work.thumbnail_url:
                    work.thumbnail_path = await self._download_preview(
                        context, work.thumbnail_url, target_dir / f"{index:03d}-{work.work_id}"
                    )
            if profile.avatar_url:
                profile.avatar_path = await self._download_preview(
                    context, profile.avatar_url, target_dir / "avatar"
                )
        return CreatorInventoryResult(
            profile=profile,
            works=works,
            complete=complete,
            reported_count=reported,
            warnings=warnings,
            requires_login=bool(daily and daily.requires_login),
        )

    async def _download_preview(self, context: Any, url: str, stem: Path) -> str | None:
        try:
            content, content_type = await download_image_playwright(
                context.request,
                url,
                timeout_ms=30_000,
                headers={"Referer": "https://www.douyin.com/"},
            )
        except ImageDownloadRejected:
            return None
        if len(content) > 12 * 1024 * 1024:
            return None
        mime = content_type.partition(";")[0]
        suffix = mimetypes.guess_extension(mime) or Path(urlsplit(url).path).suffix
        if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".avif"}:
            suffix = ".jpg"
        target = stem.with_suffix(suffix)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        except OSError:
            return None
        return str(target)
