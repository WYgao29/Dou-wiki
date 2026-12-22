"""Single-item reads for the opt-in verifier and locally qualified daily jobs."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ..errors import BrowserAuthRequiredError
from ..favorites_time import ReadError, Reply
from .favorites import DouyinFavoritesAdapter

PATH = "/aweme/v1/web/aweme/listcollection/"
_NATIVE = r"""
async p => {
  if (location.origin !== "https://www.douyin.com" ||
      p.path !== "/aweme/v1/web/aweme/listcollection/") return false;
  const chunks = window.webpackChunkdouyin_web;
  if (!Array.isArray(chunks)) return false;
  const req = chunks.push([[Symbol("favorites-read-only")], {}, r => r]);
  chunks.pop();
  if (!req?.m) return false;
  const functions = new Set();
  for (const [id, mod] of Object.entries(req.m)) {
    if (!Function.prototype.toString.call(mod).includes(p.path)) continue;
    for (const [name, fn] of Object.entries(req(id) || {})) {
      if (typeof fn !== "function") continue;
      const src = Function.prototype.toString.call(fn);
      if (!src.includes(p.path) || !src.includes("maxCursor") || !src.includes("count")) continue;
      if (name === "fetchUserCollection" || fn.name === "fetchUserCollection") functions.add(fn);
    }
  }
  if (functions.size !== 1) return false;
  const call = [...functions][0]({maxCursor:p.cursor, count:p.count});
  if (!call || typeof call.then !== "function") return false;
  await call;
  return true;
}
"""


class TimeBrowserReader:
    version = "listcollection/form-cursor-count/status-invalid-aweme/v2"

    def __init__(self, page, adapter, account: str, generation: str):
        self.page = page
        self.adapter = adapter
        self.account = account
        self.binding = account
        self.generation = generation
        self.url = page.url
        self.closed = False
        self.pending = False
        self.expected = None
        self.sent = False
        self.used: set[str] = set()
        self.page.on("framenavigated", self._navigation)

    def _navigation(self, frame):
        if frame == self.page.main_frame:
            self.closed = True

    def identity(self):
        u = urlsplit(self.page.url)
        if (
            self.closed
            or self.page.is_closed()
            or self.page.url != self.url
            or (u.scheme, u.netloc) != ("https", "www.douyin.com")
            or not u.path.startswith("/user/")
            or not self.account
            or self.account == "self"
            or not self.generation
        ):
            raise BrowserAuthRequiredError("无法确认本人收藏页面")
        return self.binding, self.generation

    async def read(self, cursor: int, count: int, request_id: str) -> Reply:
        if (
            self.pending
            or not request_id
            or request_id in self.used
            or type(cursor) is not int
            or type(count) is not int
            or not (cursor == 0 and count in (0, 1) or 10**15 <= cursor < 10**16 and count == 1)
        ):
            raise ReadError("仅允许独立的首条定位或单条读取")
        self.identity()
        self.pending = True
        self.sent = False
        self.used.add(request_id)
        requests = []

        def observe(request):
            if urlsplit(request.url).path == PATH:
                requests.append(request)

        self.page.on("request", observe)
        try:
            async with asyncio.timeout(20):
                await self.adapter._assert_account(self.page, self.account)
                self.identity()
                self.expected = (cursor, count)
                if requests or not await self.page.evaluate(
                    _NATIVE, {"path": PATH, "cursor": str(cursor), "count": count}
                ):
                    raise ReadError("无法唯一确认网页收藏函数或存在预取")
                if len(requests) != 1:
                    raise ReadError("未匹配到唯一的收藏请求")
                req = requests[0]
                if not _allow_collection(req, self):
                    raise ReadError("非本次收藏请求或参数不匹配")
                response = await req.response()
                if not response or response.request != req or response.from_service_worker:
                    raise ReadError("无法确认收藏响应来源")
                body = json.loads(await response.body())
                await self.adapter._assert_account(self.page, self.account)
                self.identity()
                if len(requests) != 1:
                    raise ReadError("并发收藏请求无法区分")
                return Reply(request_id, cursor, count, body, response.status)
        except (BrowserAuthRequiredError, ReadError):
            self.closed = True
            raise
        except Exception:
            # Browser exceptions may include request URLs. Never persist them.
            self.closed = True
            raise ReadError("收藏网页调用失败或超时，请重新核验") from None
        finally:
            self.page.remove_listener("request", observe)
            self.pending = False
            self.expected = None


_SESSION_FILES = ["Local State", "First Run", "Last Version"] + [
    f"Default/{name}"
    for name in (
        "Cookies",
        "Cookies-journal",
        "Network",
        "Preferences",
        "Secure Preferences",
        "Local Storage",
        "Session Storage",
        "IndexedDB",
        "Web Data",
        "Web Data-journal",
    )
]


def _copy_session(profile, copy):
    copy.mkdir(mode=0o700)
    for name in _SESSION_FILES:
        src, dst = profile / name, copy / name
        if not src.exists():
            continue
        if (
            not src.resolve().is_relative_to(profile.resolve())
            or src.is_symlink()
            or (src.is_dir() and any(p.is_symlink() for p in src.rglob("*")))
        ):
            raise ReadError("会话副本不能包含外部链接")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)


def _allow_collection(request, reader):
    if reader is None or reader.closed or not reader.expected:
        return False
    try:
        reader.identity()
        cursor, count = reader.expected
        url = urlsplit(request.url)
        form = parse_qs(request.post_data or "", keep_blank_values=True, strict_parsing=True)
        return (
            (url.scheme, url.netloc, url.path) == ("https", "www.douyin.com", PATH)
            and request.method == "POST"
            and request.frame == reader.page.main_frame
            and request.redirected_from is None
            and form.get("cursor") == [str(cursor)]
            and form.get("count") == [str(count)]
            and not {"cursor", "count"} & parse_qs(url.query, keep_blank_values=True).keys()
        )
    except Exception:
        return False


@asynccontextmanager
async def open_time_reader(config, generation):
    """Keep the dedicated profile lock through the caller's final identity check."""
    from playwright.async_api import async_playwright

    source = DouyinFavoritesAdapter(config.media, config.browser_profile_dir)
    if not source.profile_dir.is_dir():
        raise BrowserAuthRequiredError("专用浏览器尚未登录")
    reader = None
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(source._locked_profile())
            temp = stack.enter_context(tempfile.TemporaryDirectory(prefix="douku-time-"))
            copy = Path(temp) / "profile"
            copying = asyncio.create_task(
                asyncio.to_thread(_copy_session, source.profile_dir, copy)
            )
            try:
                await asyncio.shield(copying)
            except asyncio.CancelledError:
                # No background thread may recreate the disposable directory
                # after it is removed or keep copying after releasing the lock.
                await copying
                raise
            adapter = DouyinFavoritesAdapter(config.media, copy)
            pw = await stack.enter_async_context(async_playwright())
            context = await pw.chromium.launch_persistent_context(
                **adapter._launch_options(headless=True),
                accept_downloads=False,
                service_workers="block",
            )
            stack.push_async_callback(context.close)

            async def filter_requests(route):
                request = route.request
                if request.resource_type in {"media", "image", "font"}:
                    return await route.abort()
                if urlsplit(request.url).path.rstrip("/") == PATH.rstrip("/"):
                    if not _allow_collection(request, reader) or reader.sent:
                        return await route.abort()
                    reader.sent = True
                await route.continue_()

            await context.route("**/*", filter_requests)
            page = await context.new_page()
            await page.goto(
                "https://www.douyin.com/user/self?showTab=favorite_collection",
                wait_until="load",
                timeout=60000,
            )
            # The initial self page may replace its document while loading.
            # Bind the account and the navigation guard only after that redirect.
            await page.wait_for_timeout(2300)
            account = (await adapter._read_initial_account(page))["account_id"]
            await adapter._assert_account(page, account)
            reader = TimeBrowserReader(page, adapter, account, generation)
            reader.identity()
        except (BrowserAuthRequiredError, ReadError):
            raise
        except Exception:
            raise ReadError("无法打开单条收藏核验页面") from None
        try:
            yield reader
        finally:
            reader.closed = True
