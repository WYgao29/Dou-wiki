<div align="center">

<img src="docs/images/banner.png" alt="抖库 Dou-wiki" width="100%">

**English** · [简体中文](README.zh-CN.md)

**A local Douyin knowledge base for AI agents.**<br>
Turn Douyin videos and image notes into searchable, source-linked Obsidian Markdown on your Mac — driven by your agent over MCP.

[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue.svg)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-STDIO%20server-8A2BE2.svg)](docs/gateway-agents.md)
[![Platform](https://img.shields.io/badge/platform-macOS%20·%20Apple%20Silicon-lightgrey.svg)](#requirements)
[![Last commit](https://img.shields.io/github/last-commit/WYgao29/Dou-wiki.svg)](https://github.com/WYgao29/Dou-wiki/commits/main)

<img src="docs/images/web-library.png" alt="Local Web UI: library view" width="100%">

</div>

## Contents

[Why](#why) · [Features](#features) · [How it works](#how-it-works) · [Quickstart](#quickstart) · [Agent integration](#use-it-from-your-agent) · [Screenshots](#screenshots) · [FAQ](#faq) · [Roadmap](#roadmap) · [Contributing](#contributing) · [License](#license)

## Why

Short videos carry a lot of useful knowledge — tutorials, explanations, recommendations — but it stays locked inside a feed: hard to search, hard to cite, and gone when you need it. Pasting a link into a chat model doesn't help: the model can't watch the video, and nothing is kept.

抖库 Dou-wiki does the heavy media work **locally** (download, speech recognition, OCR), then hands only the text to the model your agent is *already* using, to correct and analyze it. The result is a durable knowledge base you own, where every point links back to the original work with a timestamp or image number.

## Features

| | Feature | Details |
|---|---|---|
| 🤖 | **Agent-first MCP server** | `douyin-wiki-mcp` over STDIO: `capture_douyin`, `capture_douyin_creator`, `capture_douyin_collection`, `get_job`, `get_analysis_context`, `submit_transcript_correction`, `submit_gateway_analysis`, `search_knowledge`, `get_entry`, `list_job_events`, and more. |
| 🔗 | **Capture from share text** | Extracts the short link from a pasted Douyin share message and detects video vs. image note. |
| 👤 | **Creators, collections, favorites** | Inventory a creator's public works, a full paginated collection, or your favorites; pick what to import; resume saved batches. [Daily favorites](docs/favorites-import.md) cover all newly favorited videos, including ungrouped ones. Scheduling and backfill stay off until the account and two midnight checks are verified. |
| 🗞️ | **Daily creator digest** | Give your agent several creator profile links and a daily check time. The worker collects newly published videos into one dated Obsidian note with source links, transcript excerpts and available analysis. Read it in `wiki/syntheses/博主日报/` or ask the agent for the latest issue. |
| 📚 | **Topic changes** | Select saved videos beside their summaries in the web digest, then add them to a new or existing topic. Compare enabled sources with the latest review or an earlier one. Carry open questions forward and keep ordinary memos without changing the comparison. [Agent guide](docs/gateway-agents.md#追踪专题变化) |
| 🎙️ | **Local transcription & OCR** | Qwen3-ASR + Silero VAD + Qwen3 ForcedAligner on Apple Silicon (MLX); OCR via RapidOCR or macOS Vision. Pinned model revisions, safetensors only, no remote code. |
| 🧠 | **Gateway analysis, no API keys** | The worker pauses after transcription; your agent's own model corrects the transcript and submits a structured analysis. The video is never uploaded to the model. |
| 📝 | **Obsidian output** | Immutable `raw/` records, one-screen `wiki/sources/` pages, concept/entity wikilinks, content-type cards, and a chapter-by-chapter timeline for videos, with cover images. |
| 🔍 | **Evidence search** | SQLite FTS5 + optional local embeddings (`BAAI/bge-small-zh-v1.5`, falls back to character n-grams); results distinguish source material, AI analysis, personal notes and metadata. Source links, time ranges and image numbers support verification. See the [retrieval benchmark](docs/retrieval-evaluation.md). |
| 🖥️ | **Local Web UI** | Bound to `127.0.0.1`: library, reader, keyframe gallery, keyword / semantic search, tags, imports and jobs. |
| 🧹 | **Maintenance** | Weekly stale-content and orphan-page checks, media retention policies, optional macOS Reminders. |

## How it works

```mermaid
flowchart LR
  U[User shares a Douyin link<br/>+ notes] --> A[AI agent<br/>OpenClaw · Hermes · …]
  A -- capture_douyin --> M[Dou-wiki MCP server]
  M --> W[Local worker]
  W --> D[Playwright profile + yt-dlp<br/>download media]
  D --> T[ffmpeg · Qwen3-ASR · VAD · aligner<br/>RapidOCR / Vision]
  T -- transcript & OCR text only --> A
  A -- submit_transcript_correction<br/>submit_gateway_analysis --> M
  M --> V[(Obsidian Vault<br/>raw/ · wiki/sources/)]
  M --> S[(SQLite FTS5<br/>+ embeddings)]
  A -- search_knowledge --> S
```

The MCP server and worker run on your Mac. Only text (transcript, OCR, page text) goes to the agent's model; every result is written to your Vault and indexed for search.

## Quickstart

### Requirements

- macOS with Apple Silicon for Qwen3-ASR and Google Chrome for the default `media.browser = "chrome"` setting. Use the same browser for sign-in and capture.
- Python 3.12–3.13, [`uv`](https://github.com/astral-sh/uv), `ffmpeg`, and `yt-dlp`
- Obsidian (recommended for reading the Vault)

### Install (development)

The project is now **抖库 Dou-wiki**. The Python package, `douyin-wiki` / `douyin-wiki-mcp` commands, MCP server name, configuration paths and environment variables keep their existing identifiers. The explicit clone directory below preserves the existing setup commands.

With Homebrew, install the media tools with `brew install ffmpeg yt-dlp` and check the downloader with `yt-dlp --version`.

```bash
git clone https://github.com/WYgao29/Dou-wiki.git douyin-wiki
cd douyin-wiki
uv sync --locked --extra dev --extra embeddings --extra asr --extra ocr
uv run --no-sync python -m playwright install chromium
export DOUYIN_WIKI_CONFIG="$HOME/douyin-wiki-dev/config.toml"
export DOUYIN_WIKI_BROWSER_PROFILE="$HOME/douyin-wiki-dev/browser-profile"
uv run --no-sync douyin-wiki init --vault "$HOME/douyin-wiki-dev/Vault"
uv run --no-sync douyin-wiki doctor    # checks dependencies, models, browser and Vault
```

This example keeps the development config, browser profile and Vault separate. Repeat both `export` commands in each development terminal. Omit `--vault` on first setup for the interactive prompt. `init` checks the database, adds missing folders and templates, and can update generated pages and Git settings. It preserves Obsidian settings.

Download the pinned speech models once; transcription itself then stays offline:

```bash
uv run --no-sync hf download mlx-community/Qwen3-ASR-1.7B-bf16 --revision e1f6c266914abc5a46e8756e02580f834a6cf8a7 --include '*.safetensors' --include '*.json' --include '*.txt'
uv run --no-sync hf download mlx-community/silero-vad --revision 7bc17f22d3c0451bd3a6cd71e759b009271ff49a --include '*.safetensors' --include '*.json' --include '*.txt'
uv run --no-sync hf download mlx-community/Qwen3-ForcedAligner-0.6B-8bit --revision 0e1a68e91d815300c7c9754b2a7639378b23db15 --include '*.safetensors' --include '*.json' --include '*.txt'
```

For optional embeddings, run `uv run --no-sync hf download BAAI/bge-small-zh-v1.5`. Set `HF_ENDPOINT` if you need a mirror.

### Run

```bash
uv run --no-sync douyin-wiki auth douyin              # sign in once in the dedicated browser profile
uv run --no-sync douyin-wiki worker run --forever
```

For the Web UI, run `uv run --no-sync douyin-wiki web run` in a second development terminal. Open `http://127.0.0.1:8765` or run `uv run --no-sync douyin-wiki web open`. If port 8765 is in use, set a free `port` in the development config’s `[web]` section before starting the server.

### Default locations

| What | Path |
|---|---|
| Config | `~/Library/Application Support/douyin-wiki/config.toml` |
| Vault | `~/Documents/Obsidian/抖库` (existing Vaults are not renamed or moved) |
| State DB | `<Vault>/.douyin-wiki/state.sqlite3` |
| Browser profile | `~/Library/Application Support/douyin-wiki/browser-profile/` |

### Annotating source pages in Obsidian

Write notes below the page properties and before `<!-- douyin-wiki:generated:start … -->`,
or after `<!-- douyin-wiki:generated:end -->`. Toggling a favorite only changes properties.
The first full update of a legacy page matches the previously generated body and keeps surrounding notes.
For an unversioned import with no identifiable generated text, the entire original body stays below
the new analysis under `原有正文`.
If the body has conflicting edits, the update stops and reports paths to the original and proposed files.
Compare the two, move your notes outside the generated region, restore the original generated text
and markers, then retry. Restarting the service recovers interrupted writes.

### Builds and upgrades

This build initializes an empty database at schema 17 and checks existing databases for compatibility. A schema 16 database requires an [offline migration](docs/architecture.md#按日收藏与版本隔离). Never run both versions on one Vault or downgrade after schema 17 has been opened for writes.

<details>
<summary><b>Production install (wheel in a separate runtime, mirror-friendly)</b></summary>

Run `uv build` to create the source archive and wheel. Each contains a `douyin_wiki/_build.json`
manifest with the Git commit, working tree status and SHA-256 hashes of the runtime files.
Install the wheel into a separate runtime shared by the worker, maintenance, Web UI and MCP.
The commands below use a mirror and preserve the locked versions and hashes.

```bash
uv build --out-dir /absolute/path/douyin-build
uv export --locked --no-dev --extra asr --extra ocr --extra embeddings --no-emit-project --output-file /absolute/path/douyin-requirements.txt
uv venv /absolute/path/douyin-runtime
uv pip install --python /absolute/path/douyin-runtime/bin/python --require-hashes --index-url https://pypi.tuna.tsinghua.edu.cn/simple -r /absolute/path/douyin-requirements.txt
uv pip install --python /absolute/path/douyin-runtime/bin/python --no-deps /absolute/path/douyin-build/douyin_wiki-*.whl
```

Install Chromium with `/absolute/path/douyin-runtime/bin/python -m playwright install chromium`. For a custom source, set `PLAYWRIGHT_DOWNLOAD_HOST`. Use a fresh terminal with the production config and browser profile. Run `init`, `doctor` and `auth douyin` with the installed `douyin-wiki` command. For automatic startup on macOS, `douyin-wiki service install` registers the worker and maintenance jobs. `douyin-wiki web install` registers the Web UI. See the [agent quickstart](docs/agents/quickstart.md).

For the [managed local MCP launcher](docs/local-mcp-upgrades.md), run the installation and Web and worker restarts through `upgrade`. Keep the client connected during compatible updates. Direct STDIO clients need to reconnect after restarting the Web UI and worker. Compare the Web and worker
build IDs in System Settings with `build.build_id` from the MCP `doctor` tool. A `-dirty` marker
indicates uncommitted changes at build time or modified files in the installed package.
A worker that has not yet reported a build ID is shown as unknown.

</details>

## Use it from your agent

For a direct STDIO connection, replace the paths below with your installed Python, an existing working directory outside the repository, your config file and your dedicated browser profile. If you already use `local_mcp.py serve`, keep its launch arguments.

```json
{
  "command": "/absolute/path/douyin-runtime/bin/python",
  "cwd": "/absolute/path/agent/work",
  "args": ["-B", "-m", "douyin_wiki.mcp_server"],
  "env": {
    "PYTHONDONTWRITEBYTECODE": "1",
    "DOUYIN_WIKI_CONFIG": "/abs/path/config.toml",
    "DOUYIN_WIKI_BROWSER_PROFILE": "/abs/path/browser-profile"
  }
}
```

Typical flow:

1. Call `capture_douyin` with the share text, verbatim `inspirations` and available `gateway_context`. Keep following the returned `job_id`.
2. Check the tool schemas and poll with `get_job(job_id, gateway_protocol=2)`. Set `gateway_protocol=2` explicitly on context reads and submissions to use the [compact protocol](docs/gateway-agents.md#紧凑协议gateway_protocol2).
3. For videos, read `get_analysis_context` and call `submit_transcript_correction`. Image notes skip this step. Read the analysis context and call `submit_gateway_analysis`. Include that stage’s `context_revision` in each submission.
4. Deliver the result, using `get_entry` for details if needed. Acknowledge only events handled for this conversation. Use `search_knowledge` for subsequent questions.

Creators, collections and favorites use `capture_douyin_creator`, `capture_douyin_collection` and the favorites tools. Full contract: [Gateway guide](docs/gateway-agents.md) · [Integration contract](docs/agents/integration-contract.md).

## Screenshots

| Reader with timeline & source info | Job center |
|---|---|
| <img src="docs/images/web-article.png" alt="Article reader"> | <img src="docs/images/web-jobs.png" alt="Job center"> |
| **Synced creators** | **Generated Obsidian note (Markdown source)** |
| <img src="docs/images/web-creators.png" alt="Creator imports"> | <img src="docs/images/obsidian-note-source.png" alt="Generated wiki/sources note"> |

Screenshots are from a real local install (Web 0.2.83) with public Douyin tech content.

## FAQ

<details><summary><b>Does it need an OpenAI / Anthropic API key?</b></summary>

No. The tool stores no model keys. Correction and analysis are done by the model of the agent that calls it ("gateway" mode, the only supported mode).
</details>

<details><summary><b>Is my video uploaded anywhere?</b></summary>

No. Media is downloaded and processed on your Mac; only extracted text is passed to the agent. Media is kept 30 days by default (keyframes kept long-term on new installs), configurable per request with `retention` / `keep_keyframes`.
</details>

<details><summary><b>Does it touch my everyday Chrome profile?</b></summary>

No. Capture uses a dedicated Playwright profile. Only as a last resort, when no media URL can be obtained, can it fall back to system Chrome cookies.
</details>

<details><summary><b>Why can't I create captures from the Web UI or CLI?</b></summary>

New capture requests go through MCP so the agent can finish correction and analysis in the same conversation. You can manage existing batches, jobs, tags and topics in the Web UI. Retired CLI commands such as `capture` and `search` exit with code `2` and point to the corresponding MCP tool.
</details>

<details><summary><b>Which languages are supported?</b></summary>

Chinese and mixed Chinese–English are tested. Other languages need support in both the recognizer and the aligner.
</details>

## Roadmap

- [ ] English agent guide and docs
- [ ] Prebuilt wheel releases on GitHub
- [ ] Demo Vault and end-to-end demo video
- [ ] ASR / OCR backends beyond macOS and Apple Silicon
- [ ] More agent clients documented and tested
- [ ] Automated tests in CI

## Contributing

Issues and PRs are welcome. Please read [`AGENTS.md`](AGENTS.md), [`docs/architecture.md`](docs/architecture.md) and [`docs/troubleshooting.md`](docs/troubleshooting.md) first, and lint with `ruff`. Keep changes local-first: no media goes to models, and the tool stores no API keys.

## License

[MIT](LICENSE) © 2026 WYgao29.
Model weights are not distributed and follow their upstream licenses: [Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR) / ForcedAligner (Apache-2.0), [Silero VAD](https://github.com/snakers4/silero-vad) (MIT; MLX conversion cards declare no license), [RapidOCR](https://github.com/RapidAI/RapidOCR).
