from __future__ import annotations

import os
from datetime import datetime
from urllib.parse import urlsplit

import pytest

from douyin_wiki.adapters.share import assert_creator_share, extract_creator_sec_uid
from douyin_wiki.config import load_config
from douyin_wiki.service import DouyinWikiService


@pytest.mark.live
@pytest.mark.asyncio
async def test_live_douyin_browser_sessions_are_ready() -> None:
    """Opt-in, read-only smoke test for the real local browser sessions."""
    if os.environ.get("DOUYIN_WIKI_RUN_LIVE") != "1":
        pytest.skip("set DOUYIN_WIKI_RUN_LIVE=1 to run real browser checks")

    service = DouyinWikiService(load_config())
    service.initialize_runtime()
    status = await service.get_auth_status()

    assert status["image_note"]["ok"] is True
    assert status["image_note"]["server_verified"] is True
    assert status["creator"]["ok"] is True
    assert status["creator"]["server_verified"] is True
    assert status["cookie_values_exposed"] is False


@pytest.mark.live
async def test_live_favorites_directory_readonly(tmp_path):
    if os.environ.get("DOUYIN_WIKI_RUN_LIVE") != "1":
        pytest.skip("set DOUYIN_WIKI_RUN_LIVE=1 to run real browser checks")
    import runpy
    from pathlib import Path

    verify = runpy.run_path(str(Path(__file__).parents[1] / "scripts/verify_favorites_api.py"))[
        "verify_readonly"
    ]
    result = await verify(
        directory_only=True, folder_ids=None, page_size=2, output_dir=tmp_path / "favorites-results"
    )
    assert result["passed"]
    assert result["folders_complete"]
    assert not result["works"]
    assert result["temporary_profile_removed"]


def _creator_daily_case(case):
    start, end = (datetime.fromisoformat(case[key]) for key in ("window_start", "window_end"))
    assert start.utcoffset() is not None and end.utcoffset() is not None and start < end
    profiles = case["profiles"]
    assert len(profiles) >= 2, "provide at least two independently verified creator profiles"
    seen = set()
    for profile in profiles:
        url = profile["url"]
        path = urlsplit(assert_creator_share(url)).path.rstrip("/")
        identity = extract_creator_sec_uid(path)
        assert identity and path == f"/user/{identity}", "provide direct creator profile URLs"
        assert identity not in seen, "provide distinct creator profiles"
        seen.add(identity)
        video_ids = profile["video_ids"]
        assert isinstance(video_ids, list) and all(
            isinstance(video_id, str) and video_id.isascii() and video_id.isdigit()
            for video_id in video_ids
        ), "video_ids must be a list of Douyin video ID strings"
    assert any(profile["video_ids"] for profile in profiles), "verify at least one in-window video"
    return start, end, profiles


@pytest.mark.parametrize(("second_url", "first_ids", "error"), [
    ("https://douyin.com/user/creator-alice/?share=1", ["7612345678900000100"], "distinct"),
    ("https://www.douyin.com/user/creator-bob", [], "at least one in-window"),
    ("https://www.douyin.com/user/creator-bob", ["7612345678900000100"], None),
])
def test_live_creator_case_requires_distinct_profiles_and_known_video(second_url, first_ids, error):
    case = {
        "window_start": "2026-11-24T09:00:00+08:00", "window_end": "2026-11-25T09:00:00+08:00",
        "profiles": [
            {"url": "https://www.douyin.com/user/creator-alice", "video_ids": first_ids},
            {"url": second_url, "video_ids": []},
        ],
    }
    if error:
        with pytest.raises(AssertionError, match=error):
            _creator_daily_case(case)
    else:
        assert _creator_daily_case(case)[2] == case["profiles"]


@pytest.mark.live
async def test_live_creator_report_matches_known_daily_window():
    """Compare an independently checked window against real profiles, using a disposable session."""
    import json
    import shutil
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from douyin_wiki.adapters.creator import DouyinCreatorAdapter
    from douyin_wiki.models import SourceKind
    from scripts.verify_favorites_api import _SESSION_FILES

    case_path = os.environ.get("DOUYIN_WIKI_DAILY_LIVE_CASE")
    if os.environ.get("DOUYIN_WIKI_RUN_LIVE") != "1" or not case_path:
        pytest.skip("set DOUYIN_WIKI_DAILY_LIVE_CASE and enable live tests")
    start, end, profiles = _creator_daily_case(json.loads(Path(case_path).read_text()))
    config = load_config()
    source = DouyinCreatorAdapter(config.media, config.browser_profile_dir)
    with TemporaryDirectory(prefix="douyin-daily-live-") as temporary:
        root = Path(temporary)
        session = root / "profile"
        session.mkdir(mode=0o700)
        async with source._locked_profile():
            for relative in _SESSION_FILES:
                original, copied = source.profile_dir / relative, session / relative
                if original.is_file():
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original, copied)
                elif original.is_dir():
                    shutil.copytree(original, copied)
        adapter = DouyinCreatorAdapter(config.media, session)
        resolved = set()
        for profile in profiles:
            result = await adapter.inventory(
                profile["url"], root / "inventory", published_since=start
            )
            assert result.complete, result.warnings
            assert result.profile.sec_uid not in resolved, "aliases resolved to the same creator"
            resolved.add(result.profile.sec_uid)
            videos = [w for w in result.works if w.source_kind == SourceKind.VIDEO]
            assert all(w.published_at for w in videos)
            assert {w.work_id for w in videos if start <= w.published_at < end} == set(
                profile["video_ids"]
            )
