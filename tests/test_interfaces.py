from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from typer.testing import CliRunner

import douyin_wiki
from douyin_wiki import cli, mcp_server
from douyin_wiki.adapters.reminders import JXA_SCRIPT
from douyin_wiki.database import STATE_SCHEMA_VERSION
from douyin_wiki.errors import JobStateError
from douyin_wiki.mcp_server import mcp
from douyin_wiki.models import AnalysisMode, GatewayContext, JobStatus
from douyin_wiki.setup import LaunchAgentInstaller, WebLaunchAgentInstaller
from douyin_wiki.worker import Worker

DISABLED_BUSINESS_COMMANDS = [
    (("capture",), ("分享文本", "--purpose", "原灵感", "--allow-long"), "capture_douyin"),
    (("search",), ("信息源",), "search_knowledge"),
    (("creator", "add"), ("博主主页",), "capture_douyin_creator"),
    (("creator", "inventory"), ("job-1",), "get_creator_inventory"),
    (("creator", "select"), ("job-1", "--include", "1-2"), "set_creator_work_selection"),
    (("creator", "confirm"), ("job-1",), "confirm_creator_import"),
    (("creator", "import"), ("creator-1", "--work-id", "work-1"), "import_creator_works"),
    (("creator", "show"), ("creator-1",), "get_creator"),
    (("creator", "list"), (), "list_creators"),
    (("creator", "works"), ("creator-1",), "list_creator_works"),
    (("creator", "sync"), ("creator-1",), "sync_creator"),
    (("favorites", "scan"), ("--folder-id", "folder-1"), "scan_favorites"),
    (("favorites", "list"), (), "list_favorites_imports"),
    (("favorites", "show"), ("job-1",), "get_favorites_import"),
    (("favorites", "select"), ("job-1", "--work-id", "work-1"), "set_favorites_selection"),
    (("favorites", "confirm"), ("job-1",), "confirm_favorites_import"),
    (("favorites", "retry"), ("job-1",), "retry_favorites_import"),
    (("collection", "add"), ("合集链接",), "capture_douyin_collection"),
    (("collection", "inventory"), ("job-1",), "get_collection_inventory"),
    (("collection", "select"), ("job-1", "--ordinal", "1"), "set_collection_work_selection"),
    (("collection", "confirm"), ("job-1",), "confirm_collection_import"),
    (("collection", "retry"), ("job-1",), "retry_collection_import"),
    (("collection", "list"), (), "list_collections"),
    (("collection", "show"), ("mix-1",), "get_collection"),
    (("collection", "history"), (), "list_collection_imports"),
    (("jobs", "get"), ("job-1",), "get_job"),
    (("jobs", "list"), (), "list_jobs"),
    (("jobs", "events"), (), "list_job_events"),
    (("jobs", "ack-event"), ("1",), "acknowledge_job_event"),
    (("jobs", "approve"), ("job-1",), "approve_job"),
    (("jobs", "retry"), ("job-1",), "retry_job"),
    (("review", "resolve"), ("job-1", "--accept-uncertain"), "resolve_review"),
    (("gateway", "context"), ("job-1", "--gateway-protocol", "2"), "get_analysis_context"),
    (
        ("gateway", "submit-correction"),
        ("job-1", "missing.json", "--producer", "agent"),
        "submit_transcript_correction",
    ),
    (
        ("gateway", "submit-analysis"),
        ("job-1", "missing.json", "--producer", "agent"),
        "submit_gateway_analysis",
    ),
    (("entry", "show"), ("dy-1",), "get_entry"),
    (
        ("entry", "submit-analysis"),
        ("dy-1", "missing.json", "--producer", "agent"),
        "submit_analysis",
    ),
    (("entry", "reanalyze"), ("dy-1", "--force"), "reanalyze_entry"),
    (("entry", "reanalyze-all"), ("--force",), "reanalyze_all"),
    (("topic", "create"), ("研究", "--entry-id", "dy-1"), "create_topic"),
    (("topic", "list"), (), "list_topics"),
    (("topic", "show"), ("topic-1",), "get_topic"),
    (("topic", "sources"), ("topic-1", "--enable", "dy-1"), "set_topic_sources"),
    (("topic", "search"), ("topic-1", "关键词"), "search_topic"),
    (("inspiration", "add"), ("dy-1", "保存灵感"), "add_inspiration"),
    (("purpose", "add"), ("dy-1", "保存灵感"), "add_purpose"),
    (("reminder", "confirm"), ("dy-1", "reminder-1"), "confirm_reminder"),
    (("topic", "generate"), ("topic-1", "--kind", "overview"), None),
    (
        ("configure-model",),
        ("--model", "old-model", "--base-url", "http://localhost:8000/v1"),
        None,
    ),
    (("migrate-vocabulary",), (), None),
    (("migrate-remove-validation",), (), None),
    (("migrate-covers",), (), None),
]


@pytest.mark.parametrize(("command", "old_arguments", "mcp_tool"), DISABLED_BUSINESS_COMMANDS)
@pytest.mark.parametrize("with_old_arguments", [False, True])
def test_disabled_business_commands_do_not_initialize_service(
    tmp_path, monkeypatch, command, old_arguments, mcp_tool, with_old_arguments
):
    def forbidden(*args, **kwargs):
        pytest.fail("停用命令不应初始化服务、读取配置、写文件或请求交互")

    for name in (
        "_service",
        "load_config",
        "write_config",
        "update_config_values",
        "LaunchAgentInstaller",
    ):
        monkeypatch.setattr(cli, name, forbidden)
    monkeypatch.setattr(cli.typer, "prompt", forbidden)
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "missing.toml"
    arguments = [
        *command,
        *(old_arguments if with_old_arguments else ()),
        "--config-path",
        str(config_path),
    ]
    result = CliRunner().invoke(cli.app, arguments)
    assert result.exit_code == 2, result.output
    assert "已停用" in result.output
    if mcp_tool:
        assert mcp_tool in result.output
    assert not config_path.exists()
    assert list(tmp_path.iterdir()) == []


def test_package_version_matches_metadata() -> None:
    assert douyin_wiki.__version__ == importlib.metadata.version("douyin-wiki")


def test_web_version_import_is_lightweight_and_keeps_package_exports() -> None:
    code = """
import sys
from douyin_wiki.webapp.version import WEB_VERSION
assert "douyin_wiki.webapp.app" not in sys.modules
import douyin_wiki.webapp as webapp
assert {"create_app", "run_web"} <= set(dir(webapp))
from douyin_wiki.webapp import create_app, run_web
from douyin_wiki.webapp import app
assert create_app is app.create_app
assert run_web is app.run_web
assert app.WEB_VERSION == WEB_VERSION
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_mcp_exposes_public_tools() -> None:
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert {
        "capture_douyin",
        "get_job",
        "list_jobs",
        "get_auth_status",
        "list_job_events",
        "acknowledge_job_event",
        "get_analysis_context",
        "submit_transcript_correction",
        "submit_gateway_analysis",
        "approve_job",
        "retry_job",
        "resolve_review",
        "submit_analysis",
        "reanalyze_entry",
        "reanalyze_all",
        "search_knowledge",
        "create_topic",
        "get_topic",
        "list_topics",
        "set_topic_sources",
        "search_topic",
        "save_topic_note",
        "get_entry",
        "add_inspiration",
        "add_purpose",
        "confirm_reminder",
        "run_maintenance",
        "doctor",
    } <= names
    assert "submit_fact_checks" not in names


def test_mcp_preserves_structured_douyin_wiki_error(monkeypatch) -> None:
    class BrokenService:
        def get_job(self, job_id: str):
            raise JobStateError("任务状态不允许", details={"job_id": job_id})

    monkeypatch.setattr(mcp_server, "_SERVICE", BrokenService())
    with pytest.raises(ToolError) as captured:
        asyncio.run(mcp.call_tool("get_job", {"job_id": "job-bad"}))

    payload = json.loads(str(captured.value))
    assert payload == {
        "error": {
            "code": "invalid_job_state",
            "message": "任务状态不允许",
            "details": {"job_id": "job-bad"},
        }
    }


async def test_mcp_rejects_unsupported_state_until_initialization_succeeds(
    service, monkeypatch
) -> None:
    monkeypatch.setattr(mcp_server, "_SERVICE", None)
    monkeypatch.setattr(mcp_server, "load_config", lambda: service.config)
    with service.database.connect() as conn:
        conn.execute("PRAGMA user_version=15")

    request = {"share_text": "https://www.douyin.com/video/7672717300746907078"}
    for _ in range(2):
        with pytest.raises(ToolError, match="不支持此状态库"):
            await mcp.call_tool("capture_douyin", request)
    with pytest.raises(JobStateError):
        service.database.count_jobs()
    with sqlite3.connect(service.database.path) as conn:
        assert conn.execute("SELECT count(*) FROM jobs_v17").fetchone()[0] == 0
        conn.execute(f"PRAGMA user_version={STATE_SCHEMA_VERSION}")
    await mcp.call_tool("capture_douyin", request)
    assert service.database.count_jobs(status=JobStatus.QUEUED) == 1


@pytest.mark.asyncio
async def test_mcp_gateway_video_order_validation_and_reanalysis(service, monkeypatch) -> None:
    service.config.analysis_mode = AnalysisMode.GATEWAY
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/",
        gateway_context=GatewayContext(gateway="test-agent", conversation_id="thread-1"),
    )
    paused = await Worker(service).run_once()
    assert paused.status == JobStatus.AWAITING_AGENT_ANALYSIS
    await mcp.call_tool("get_analysis_context", {"job_id": job.id})

    with pytest.raises(ToolError, match="请先提交逐字稿校正"):
        await mcp.call_tool(
            "submit_gateway_analysis",
            {"job_id": job.id, "analysis": {"title": "测试"}, "producer": "test-agent"},
        )
    for corrections in (
        [],
        [{"id": 0, "text": "仅提交第一段"}],
        [{"id": 0, "text": ""}],
        [{"id": 0, "text": " \n "}, {"id": 1, "text": "完整第二段"}],
        [{"id": 999, "text": "未知片段"}],
        [{"id": 0, "text": "正文"}, {"id": 0, "text": "重复正文"}],
    ):
        with pytest.raises(ToolError):
            await mcp.call_tool(
                "submit_transcript_correction",
                {"job_id": job.id, "corrections": corrections, "producer": "test-agent"},
            )
        assert "transcript_corrected" not in service.database.get_job(job.id).artifacts

    await mcp.call_tool(
        "submit_transcript_correction",
        {
            "job_id": job.id,
            "corrections": [
                {"id": item["id"], "text": item["text"]}
                for item in service.database.get_job(job.id).artifacts["transcript_raw"]
            ],
            "producer": "test-agent",
        },
    )
    assert service.database.get_job(job.id).result["phase"] == "analysis"
    with pytest.raises(ToolError):
        await mcp.call_tool(
            "submit_gateway_analysis",
            {"job_id": job.id, "analysis": {"one_liner": "缺少标题"}, "producer": "test-agent"},
        )
    assert "analysis" not in service.database.get_job(job.id).artifacts
    await mcp.call_tool(
        "submit_gateway_analysis",
        {
            "job_id": job.id,
            "analysis": {"title": "测试资料", "one_liner": "测试摘要"},
            "producer": "test-agent",
        },
    )
    completed = await Worker(service).run_once()
    assert completed.status == JobStatus.COMPLETED
    entry_id = completed.result["entry_id"]
    await mcp.call_tool(
        "reanalyze_entry",
        {
            "entry_id": entry_id,
            "force": True,
            "gateway_context": {"gateway": "test-agent", "conversation_id": "thread-1"},
        },
    )
    reanalysis = service.list_jobs()[0]
    resumed = await Worker(service).run_once()
    assert resumed.id == reanalysis.id
    assert resumed.status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert service.get_analysis_context(resumed.id)["phase"] == "analysis"


@pytest.mark.asyncio
async def test_mcp_gateway_legacy_notes_do_not_require_resolution(service, monkeypatch) -> None:
    service.config.analysis_mode = AnalysisMode.GATEWAY
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    paused = await Worker(service).run_once()
    assert paused.status == JobStatus.AWAITING_AGENT_ANALYSIS
    await mcp.call_tool(
        "submit_transcript_correction",
        {
            "job_id": job.id,
            "corrections": [
                {"id": item["id"], "text": item["text"]}
                for item in service.database.get_job(job.id).artifacts["transcript_raw"]
            ],
            "producer": "test-agent",
            "review_issues": [
                {
                    "id": "agent-0",
                    "start_ms": 0,
                    "end_ms": 1000,
                    "raw_text": "离职以后我取关了很多财经媒体。",
                    "reason": "专有名词待核实",
                    "suggestions": ["离职以后，我取关了很多财经媒体。"],
                }
            ],
        },
    )
    assert service.database.get_job(job.id).status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert service.database.get_review_issues(job.id, open_only=True) == []
    await mcp.call_tool(
        "submit_gateway_analysis",
        {"job_id": job.id, "analysis": {"title": "测试"}, "producer": "test-agent"},
    )
    completed = await Worker(service).run_once()
    assert completed.status == JobStatus.COMPLETED
    assert completed.result["warnings"] == []


@pytest.mark.asyncio
async def test_gateway_monitor_replays_unacked_and_detects_same_status_phase(
    service, monkeypatch, capsys
) -> None:
    service.config.analysis_mode = AnalysisMode.GATEWAY
    monkeypatch.setattr(cli, "_service", lambda _config_path: service)
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/",
        gateway_context=GatewayContext(gateway="test-agent", conversation_id="thread-1"),
    )
    cli.gateway_monitor_events()
    assert capsys.readouterr().out == ""
    await Worker(service).run_once()
    cli.gateway_monitor_events()
    first = capsys.readouterr().out
    assert len(json.loads(first)) == 1
    assert json.loads(first)[0]["result"]["phase"] == "transcript_correction"
    cli.gateway_monitor_events()
    assert capsys.readouterr().out == first
    restarted_store = type(service.database)(service.config.database_path)
    assert restarted_store.list_job_events()[0].id == json.loads(first)[0]["id"]

    await mcp.call_tool(
        "submit_transcript_correction",
        {
            "job_id": job.id,
            "corrections": [
                {"id": item["id"], "text": item["text"]}
                for item in service.database.get_job(job.id).artifacts["transcript_raw"]
            ],
            "producer": "test-agent",
        },
    )
    cli.gateway_monitor_events()
    second = json.loads(capsys.readouterr().out)
    assert len(second) == 1
    assert second[0]["id"] != json.loads(first)[0]["id"]
    assert second[0]["status"] == json.loads(first)[0]["status"]
    assert second[0]["result"]["phase"] == "analysis"
    service.acknowledge_job_event(second[0]["id"])
    cli.gateway_monitor_events()
    assert capsys.readouterr().out == ""


def test_launch_agent_has_homebrew_path_and_unbuffered_logs(monkeypatch, tmp_path: Path) -> None:
    installer = LaunchAgentInstaller(tmp_path / "config.toml")
    installer.launch_agents = tmp_path / "LaunchAgents"
    installer.logs = tmp_path / "Logs"
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(command, 0),
    )
    worker_path, maintenance_path = installer.install()
    with worker_path.open("rb") as handle:
        payload = plistlib.load(handle)
    assert "/opt/homebrew/bin" in payload["EnvironmentVariables"]["PATH"].split(":")
    assert payload["EnvironmentVariables"]["PYTHONUNBUFFERED"] == "1"
    with maintenance_path.open("rb") as handle:
        maintenance = plistlib.load(handle)
    assert maintenance["EnvironmentVariables"]["PYTHONUNBUFFERED"] == "1"


def test_web_launch_agent_has_unbuffered_logs(monkeypatch, tmp_path: Path) -> None:
    installer = WebLaunchAgentInstaller(tmp_path / "config.toml")
    installer.launch_agents = tmp_path / "LaunchAgents"
    installer.logs = tmp_path / "Logs"
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(command, 0),
    )
    with installer.install().open("rb") as handle:
        payload = plistlib.load(handle)
    assert payload["EnvironmentVariables"]["PYTHONUNBUFFERED"] == "1"


@pytest.mark.parametrize(
    ("group", "installer_type", "label"),
    [
        ("service", LaunchAgentInstaller, LaunchAgentInstaller.WORKER_LABEL),
        ("service", LaunchAgentInstaller, LaunchAgentInstaller.MAINTENANCE_LABEL),
        ("web", WebLaunchAgentInstaller, WebLaunchAgentInstaller.LABEL),
    ],
)
def test_install_cli_reports_failed_launchctl_load(
    monkeypatch, tmp_path, group, installer_type, label,
) -> None:
    installer = installer_type(tmp_path / "config.toml")
    installer.launch_agents = tmp_path / "LaunchAgents"
    installer.logs = tmp_path / "Logs"
    monkeypatch.setattr(cli, installer_type.__name__, lambda config: installer)

    def launchctl(command, **_kwargs):
        _, action, path = command
        if action == "unload":
            return subprocess.CompletedProcess(command, 3, stdout="", stderr="Not loaded")
        if Path(path).stem == label:
            return subprocess.CompletedProcess(command, 5, stdout="", stderr="Load failed")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", launchctl)
    result = CliRunner().invoke(cli.app, [group, "install"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert label in result.stderr
    assert "Load failed" in result.stderr


@pytest.mark.parametrize(
    ("load_error", "registered", "expected_error"),
    [
        ("Load failed: 5: Input/output error", True, "Load failed"),
        ("", False, "Could not find service"),
        ("", True, None),
    ],
    ids=["reported-load-error", "missing-service", "registered-service"],
)
def test_install_checks_launchctl_service_after_zero_exit(
    tmp_path, monkeypatch, load_error, registered, expected_error,
):
    installer = WebLaunchAgentInstaller(tmp_path / "config.toml")
    installer.launch_agents = tmp_path / "LaunchAgents"
    installer.logs = tmp_path / "Logs"
    monkeypatch.setattr(cli, "WebLaunchAgentInstaller", lambda config: installer)
    queries = []

    def launchctl(command, **_kwargs):
        if command[1] == "print":
            queries.append(command[2])
            if not registered:
                return subprocess.CompletedProcess(command, 113, "", "Could not find service")
        detail = load_error if command[1] == "load" else ""
        return subprocess.CompletedProcess(command, 0, "", detail)

    monkeypatch.setattr(subprocess, "run", launchctl)
    result = CliRunner().invoke(
        cli.app, ["web", "install", "--config-path", str(installer.config_path)],
    )
    if expected_error:
        assert result.exit_code == 1 and not result.stdout
        assert installer.LABEL in result.stderr and expected_error in result.stderr
    else:
        assert result.exit_code == 0 and installer.LABEL in result.stdout
    if not load_error:
        assert queries == [f"gui/{os.getuid()}/{installer.LABEL}"]


@pytest.mark.parametrize("suffix", ["\n", "\r\n用户补写的备注"], ids=["trailing-newline", "edited"])
def test_macos_reminder_script_matches_the_entire_marker(suffix) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to run the JXA script with fake Reminders objects")
    stub = r"""
const rows = [{
  body: () => 'notes\n\n[douyin-wiki:entry:reminder-10]',
  id: () => 'reminder-10',
  name: () => 'Other reminder'
}];
const reminders = () => rows;
reminders.push = row => rows.push(row);
function Application() {
  return {
    lists: () => [{reminders}],
    Reminder: ({name, body}) => ({
      body: () => body + process.argv[1], id: () => 'reminder-1', name: () => name
    })
  };
}
const marker = 'douyin-wiki:entry:reminder-1';
const argv = ['This reminder', '2026-12-09T12:00:00Z', 'notes\n\n[' + marker + ']', marker];
console.log(JSON.stringify([JSON.parse(run(argv)), JSON.parse(run(argv)), rows.length]));
"""
    result = subprocess.run(
        [node, "-e", JXA_SCRIPT + stub, suffix], check=True, capture_output=True, text=True,
    )
    created, reused, count = json.loads(result.stdout)
    assert created == {"id": "reminder-1", "name": "This reminder"}
    assert count == 2  # The separate reminder-10 is still present.
    assert reused == {**created, "existing": True}
