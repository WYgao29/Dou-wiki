"""Release identity and the three independently running clients."""

import json
import subprocess
from pathlib import Path

import pytest

from douyin_wiki import __version__, mcp_server
from douyin_wiki.build_info import MANIFEST, package_manifest
from douyin_wiki.runtime import LOADED_BUILD, source_signature
from douyin_wiki.webapp.app import create_app
from douyin_wiki.webapp.version import WEB_VERSION
from douyin_wiki.worker import Worker
from tests.support.gateway import run_gateway_roundtrip
from tests.support.web import local_client


def test_manifest_covers_runtime_files_and_survives_source_distribution(tmp_path):
    package = tmp_path / "src/douyin_wiki"
    names = ["worker.py", "webapp/templates/app.html", "webapp/static/app.js",
             "webapp/static/fonts/sample.woff2", "resources/vision_ocr.swift"]
    for name in names:
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"one")
    unknown = package_manifest(package)
    assert unknown["commit"] is None and unknown["dirty"] is None

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("add", "src")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
    clean = package_manifest(package)
    assert clean["commit"] == git("rev-parse", "HEAD")
    assert clean["dirty"] is False and set(clean["files"]) == set(names)
    signature = source_signature(package)
    for name in names:
        (package / name).write_bytes(b"two")
        modified = package_manifest(package)
        assert modified["dirty"] and modified["package_sha256"] != clean["package_sha256"]
        assert (signature != source_signature(package)) == name.endswith(".py")
        (package / name).write_bytes(b"one")
    (package / "new.py").write_bytes(b"untracked")
    assert package_manifest(package)["dirty"]
    (package / "new.py").unlink()
    (package / MANIFEST).write_text(json.dumps(clean))
    (package / "__pycache__").mkdir()
    (package / "__pycache__/worker.pyc").write_bytes(b"cache")
    assert package_manifest(package) == clean
    (package / names[-1]).write_bytes(b"changed after build")
    assert package_manifest(package)["build_id"] != clean["build_id"]


@pytest.mark.parametrize("old_worker", [False, True])
async def test_web_reports_the_actual_heartbeat_including_legacy_workers(service, old_worker):
    if old_worker:
        service.database.set_index_metadata("worker_heartbeat", '{"worker_id":"legacy"}')
    else:
        Worker(service)._heartbeat()
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        health = client.get("/api/system/health").json()
    assert health["web"]["build"] == LOADED_BUILD
    assert health["worker"]["build"] == (None if old_worker else LOADED_BUILD)


async def test_installed_build_offline_roundtrip(service, isolated_home, monkeypatch):
    """Also run against the built wheel in an isolated environment before release."""
    root = Path(mcp_server.__file__).parent
    assert LOADED_BUILD["package_version"] == __version__
    assert LOADED_BUILD["web_version"] == WEB_VERSION
    if (root / MANIFEST).is_file():
        assert package_manifest(root) == json.loads((root / MANIFEST).read_bytes())
    analysis, _ = await run_gateway_roundtrip(service, gateway_protocol=2)
    assert analysis["one_liner"] == "后半片图表记录17GB"
    [entry] = service.database.list_entries()
    assert service.search_knowledge("后半片图表记录17GB")[0].entry_id == entry.id
    media = Path(service.database.get_entry_data(entry.id)["metadata"]["media_path"])
    media.unlink()
    service.database.mark_media_removed(entry.id)
    restore = service.set_entry_favorite(entry.id, True)["restore_job"]
    done = await Worker(service).run_once()
    assert done.id == restore.id and done.result["media_restored"]
    assert media.read_bytes() == b"fake video"
    monkeypatch.setattr(mcp_server, "load_config", lambda: service.config)
    response = await mcp_server.mcp.call_tool("doctor", {})
    assert not response.is_error
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        health = client.get("/api/system/health").json()
    assert health["worker"]["build"] == health["web"]["build"] == LOADED_BUILD
    # MCP additionally translates booleans into *_label fields.
    assert LOADED_BUILD.items() <= response.structured_content["build"].items()
