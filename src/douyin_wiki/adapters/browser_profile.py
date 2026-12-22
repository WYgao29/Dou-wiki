"""Launch settings shared by all users of the dedicated Douyin browser profile."""

from pathlib import Path
from typing import Any

from ..config import MediaSettings

_CHANNELS = {
    "chrome", "chrome-beta", "chrome-dev", "chrome-canary",
    "msedge", "msedge-beta", "msedge-dev", "msedge-canary",
}


def profile_launch_options(
    settings: MediaSettings, profile_dir: Path, *, headless: bool
) -> dict[str, Any]:
    # Opening a Chrome profile with Playwright's bundled Chromium can discard
    # persistent cookies, even when the browser only visits a public video.
    options: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": headless,
        "locale": "zh-CN",
        "viewport": {"width": 1440, "height": 1000},
    }
    channel = settings.browser.lower()
    if channel == "edge":
        channel = "msedge"
    if channel in _CHANNELS:
        options["channel"] = channel
    return options
