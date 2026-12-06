<p align="center">
  <img src="logo.png" alt="ContextPulse" width="80" />
</p>

<h1 align="center">ContextPulse</h1>

<p align="center">
  <strong>Local-first ambient context for AI agents.</strong><br>
  Screen capture, voice dictation, clipboard, keyboard/mouse activity. Captured locally, with captured text redacted before it is stored.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg" alt="AGPL-3.0" /></a>
  <img src="https://img.shields.io/badge/python-3.12+-3776AB.svg" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/platform-Windows-0078D6.svg" alt="Windows" />
  <img src="https://img.shields.io/badge/MCP-native-orange.svg" alt="MCP Native" />
</p>

---

> **Developer Preview.** ContextPulse is under active development. APIs and configuration may change between releases. Voice dictation and voice edit are **beta**: they work, and they are still being tuned. [Report issues](https://github.com/ContextPulse/contextpulse/issues).

ContextPulse is a desktop daemon that captures your screen, voice, and keyboard/mouse activity in real time, then delivers it to AI agents through the [Model Context Protocol (MCP)](https://modelcontextprotocol.io). One tray-icon daemon does the capture, a companion MCP process serves it to your agent. Seven MCP tools by default (37 with `tool_profile: full`), and no ContextPulse cloud service.

Capture, storage and search all run on your machine, and there is no telemetry. ContextPulse downloads models from huggingface.co and sends no data of yours with them: the Whisper speech model the first time voice starts, and the two files of the embedding model (the model and its tokenizer) the first time a memory is stored or searched, fetched again if a file fails its checksum. Text leaves the machine only through the features below.

The [auto-context](#auto-context-for-claude-code) hook, on by default, hands Claude Code a short redacted block with each prompt (recent screen text, window titles, dictations, clipboard copies and distilled facts, capped at 600 tokens), and Claude Code sends it to Anthropic with your prompt. ContextPulse itself makes no network call for it.

Six features send text to a Claude model at Anthropic:

- **Voice AI cleanup** (on by default) sends the text of each dictation to fix grammar and strip filler words, with up to five recent window titles and known terms, redacted, to spell names right. Turn it off with `voice_always_use_llm: false` or the Settings checkbox.
- **Fix-last** (on by default) re-transcribes your last dictation when you press `Ctrl+Shift+Space` and always sends it to Claude for cleanup, with the same window titles and terms, even when AI cleanup is off. Set `voice_fix_hotkey` to `""` (or clear the field in Settings) to turn it off.
- **Voice brief** (on by default) sends a dictation made with `Ctrl+Alt+Space` held, to turn it into a brief for an agent. It sends only when you use that hotkey; set `voice_brief_hotkey` to `""` to turn it off.
- **Voice edit** (on by default) sends the text you selected and your spoken instruction when you hold `Ctrl+Alt+Shift+Space`. Set `voice_edit_hotkey` to `""` to turn it off.
- **The vocabulary learner** sends recent raw and cleaned transcript pairs, redacted, to find words that speech recognition keeps mishearing. It runs only when an API key is set in `voice_anthropic_api_key` (or `ANTHROPIC_API_KEY`).
- **The fact consolidator** pipes recent captured events to the Claude CLI to distill them into facts. That prompt carries app names, window titles and the captured text itself, redacted. It is off by default and runs only when you start it (`scripts/probe_consolidator.py`, or `ContextPulseCLI.exe -m contextpulse_core.probe_consolidator` in the installed build) or turn on its schedule: the tray item "Distil facts every 6 h", or `facts_schedule_hours`. It runs through the Claude Code CLI on your own signed-in Claude plan, with `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` removed from its environment and the `opus` model, and counts against your plan's usage. With the schedule on, a pass also runs 5 to 7 minutes after each start of ContextPulse and covers the previous N hours again, so a restart sends some capture a second time.

The four voice features use the Claude Code CLI whenever one is on your PATH (no API key, on your own Claude plan). If that CLI is signed out or cannot run, the call fails and nothing is sent; they do not fall back to an API key. With no CLI on the PATH they use an API key in `voice_anthropic_api_key` (or `ANTHROPIC_API_KEY`) if one is set. With neither, nothing is sent: cleanup and Fix-last fall back to rule-based cleanup, a brief pastes your dictation as spoken, and voice edit leaves the selection unchanged. A dictation, selection or instruction that matches a secret pattern is never sent.

Captured text is redacted before it is stored and again before any MCP tool returns it. Rows written before 0.1.1 are redacted in place by a one-time sweep on the first daemon or MCP-server start after upgrade; `scripts/purge_clipboard_secrets.py` is there if you want to run it by hand. See [SECURITY.md](SECURITY.md) for what the filter covers and what it does not.

**A note on MCP clients.** Where a client sends a tool result is that client's choice, not ours. That applies to every context tool you give an agent, and ContextPulse cannot see or control the hop.

```
┌─────────────────────────────────────────────────┐
│              ContextPulse Daemon                 │
│                                                  │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐      │
│  │  Sight   │  │  Voice   │  │  Touch   │      │
│  │ Screen   │  │ Dictate  │  │ Keys +   │      │
│  │ OCR      │  │ Whisper  │  │ Mouse    │      │
│  │ Clipboard│  │ Vocab    │  │ Bursts   │      │
│  └────┬─────┘  └────┬─────┘  └────┬─────┘      │
│       └──────────────┼──────────────┘            │
│                      ▼                           │
│              ┌──────────────┐                    │
│              │  EventBus    │                    │
│              │  (Spine)     │                    │
│              └──────┬───────┘                    │
│                     ▼                            │
│              ┌──────────────┐                    │
│              │ activity.db  │                    │
│              │ SQLite+FTS5  │                    │
│              └──────────────┘                    │
└────────────────────┬────────────────────────────┘
                     │ MCP (streamable-http :8420)
        ┌────────────┼────────────┐
        ▼            ▼            ▼
   Claude Code    Cursor      Any MCP
                              Client
```

## Auto-context for Claude Code

Your agent gets context without being asked. Auto-context is a Claude Code hook, **installed by default**, that adds a short note to the session when it starts and with each prompt you send: up to 8 distilled facts about the project at session start, then the window you were last in (other than the agent's terminal) with up to 700 characters of its on-screen text if it was captured in the last 10 minutes, plus window titles, dictations and copies from the last 15 minutes that name the project you are in.

It is capped at 600 tokens (plus 450 for facts at session start), skips any line it already sent in the same session, runs every piece of text through redaction and the privacy blocklist first, and gives up after 1.5 seconds so your prompt is never held. The note goes to Anthropic with your prompt, like anything you type; every note sent is logged on your PC. It is free.

The Windows installer adds it unless you untick "Tell Claude Code sessions what you are working on". To turn it off later:

```powershell
# Windows installer build: stop it for good (upgrades will not add it back)
"%LOCALAPPDATA%\Programs\ContextPulse\ContextPulseCLI.exe" -m contextpulse_core.auto_context uninstall
# pip or source install
python -m contextpulse_core.auto_context uninstall
```

`status`, `show -n 3`, `off` and `on` work the same way. Uninstalling the Windows build removes the hook. More in [Auto-context](#auto-context) below and [packages/core/AUTO_CONTEXT.md](packages/core/AUTO_CONTEXT.md).

## Quick Demo

```
> You: "What am I looking at right now?"

Claude calls get_screenshot → get_screen_text:

  Active window: VS Code, src/auth/middleware.ts
  OCR text: "export async function validateToken(req: Request)..."
  Clipboard: "[REDACTED:BEARER]"

> Claude: "You're editing the auth middleware in VS Code.
>          I can see the validateToken function. You copied a
>          bearer token, but ContextPulse masked it on the way
>          to disk, so all I get is the marker. Want me to help
>          debug the token validation?"
```

```
> You hold Ctrl+Space and say: "refactor this to use the new auth provider"

ContextPulse Voice transcribes → pastes into editor
Claude calls get_recent_transcriptions → get_screen_text:

> Claude: "I can see your dictation and the current file.
>          Here's the refactored middleware using AuthProvider..."
```

```
> You: "What was I working on before lunch?"

Claude calls get_activity_summary(hours=4) → search_history("auth"):

  10:15 AM  VS Code, auth/middleware.ts (45 min)
  11:00 AM  Chrome, JWT.io (12 min)
  11:15 AM  VS Code, auth/tests/test_middleware.py (30 min)
  11:45 AM  Slack, #backend channel (15 min)

> Claude: "You spent the morning on auth middleware: writing
>          the implementation, checking JWT specs, then adding
>          tests. You were in Slack #backend right before lunch."
```

## Why ContextPulse?

AI coding assistants are powerful but blind. They can't see your screen, hear your voice notes, or know what you were just doing. ContextPulse bridges this gap:

- **Local-first.** Capture, storage and search run on your machine. Core features need no account. Pro is an optional paid tier unlocked by a license key that verifies offline. ContextPulse contacts no third-party server except through the model downloads and the six Claude features listed above, plus Claude Code itself for the auto-context hook.
- **MCP-native from day one.** ContextPulse exposes all context as MCP tools over streamable HTTP, so any standards-compliant MCP client can read it without a custom integration. Ready-made config snippets for Claude Code, Cursor and Continue are in [docs/mcp-configs](docs/mcp-configs/README.md).
- **True multi-modal in a single daemon.** Screen capture, voice dictation and keyboard/mouse input all run in one background process. No stitching multiple tools together.
- **Open source (AGPL-3.0).** Fully auditable, self-hostable, and extensible. No vendor lock-in, no SaaS dependency, no risk of acquisition-driven shutdowns.

### What Makes ContextPulse Different

| Capability | ContextPulse | Typically Available? |
|---|---|---|
| **Screen capture + OCR** | Yes, native resolution | Common |
| **Voice dictation** | Yes, local Whisper (beta) | Rare as integrated feature |
| **Keyboard + mouse tracking** | Yes | Rare |
| **Semantic memory** | Yes, three-tier with hybrid search | Rare |
| **All capture in one daemon** | Yes, single background process | No, usually separate tools |
| **MCP-native** | Yes, 7 core tools by default, 37 in full | Emerging |
| **Local capture and storage** | Yes; everything that leaves the machine is listed above | Uncommon |
| **Open source** | AGPL-3.0 | Varies |

### Platform Support

| Platform | Status |
|----------|--------|
| Windows 10+ | Supported. Installer on the [Releases page](https://github.com/ContextPulse/contextpulse/releases/latest) |
| macOS | Planned. Platform code exists but has not been verified end to end; no Mac build is offered |
| Linux | Community contributions welcome -- core abstractions are in place, platform modules need implementation |

## Installation

### Windows installer (no Python needed)

1. Download `ContextPulseSetup-<version>.exe` from the [latest release](https://github.com/ContextPulse/contextpulse/releases/latest) and run it. It installs for your user account only, so it needs no administrator rights. The installer is not code-signed yet, so Windows SmartScreen may warn you first: choose **More info**, then **Run anyway**.
2. ContextPulse starts in the system tray. Pro tools are open for a 30-day trial from first use, with no card needed.
3. Connect your agent: copy the access token from the tray under **Settings -> MCP Access**. Then see [Manual MCP configuration](#manual-mcp-configuration) below.
4. Claude Code also gets [auto-context](#auto-context) unless you untick it during setup.

#### Activating Pro

1. Buy a Pro licence ($29, one time) at [gumroad.com/l/lpcuoe](https://gumroad.com/l/lpcuoe). Your licence key arrives by email.
2. In the tray menu choose **Enter License Key** and paste the key. The key is checked offline against a public key built into the app.

Without the tray, save the key to a text file and run, from the install folder (by default `%LOCALAPPDATA%\Programs\ContextPulse`):

```powershell
.\ContextPulseCLI.exe --activate-license C:\path\to\key.txt
.\ContextPulseCLI.exe --license-status
```

`--license-status` should report `tier=pro` and `source=license`. Add `--json` to either command for machine-readable output.

#### Voice dictation (beta)

Hold `Ctrl+Space`, speak, let go: the text is typed into the window that has the cursor. Speech is transcribed on your PC by a Whisper model (default `small`; the language is detected on your first dictation and reused). While you hold the key, each phrase is transcribed in the background, so at release only the last phrase is left to do. How fast the text arrives depends on your CPU.

Voice edit (beta): select text, hold `Ctrl+Alt+Shift+Space`, say what to change ("make this shorter"), let go, and the rewrite replaces the selection. It sends the selection and your instruction to Claude through the same route as AI cleanup. It is free for everyone while dictation is in beta.

#### Checking voice without a microphone

Dictation downloads its Whisper model (the default `small` is several hundred MB) the first time ContextPulse starts, into `%APPDATA%\ContextPulse\voice\models`. To check that the model works, transcribe a WAV file:

```powershell
.\ContextPulseCLI.exe --transcribe C:\path\to\speech.wav
```

It prints the text. Add `--model base` to try another model size.

### From source

macOS from source is unverified: the `[macos]` extras below are what the code expects, but no Mac install has been tested end to end.

```bash
git clone https://github.com/ContextPulse/contextpulse
cd contextpulse
# Windows
pip install -e packages/core -e packages/screen -e packages/voice -e packages/touch -e packages/project

# macOS — the [macos] extras are REQUIRED, not optional niceties. They pull in
# pyobjc (clipboard, window, caret, session monitor), rumps (menu bar) and
# mlx-whisper (Apple Silicon transcription). Without them the install succeeds
# and then fails at runtime.
pip install -e "packages/core[macos]" -e "packages/screen[macos]" -e "packages/voice[macos]" \
            -e packages/touch -e packages/project

# Optional: persistent memory + semantic search
pip install -e packages/memory
```

Configure your AI agent and install companion skills:

```bash
contextpulse --setup claude-code   # configures MCP + installs skills
# or: contextpulse --setup gemini  # for Gemini CLI
# or: contextpulse --setup all     # both
```

`contextpulse --setup` writes the authenticated `contextpulse` entry into Claude Code, Cursor and Gemini CLI, creating the access token if this is the first run. Re-run it after regenerating the token. For Claude Code it also registers [auto-context](#auto-context); add `--no-auto-context` to skip that.

Start ContextPulse:

```bash
contextpulse       # starts the background daemon
contextpulse-mcp   # starts the MCP server on port 8420
```

That's it. Your AI agent now has tools for reading your screen, voice, activity, and memory.

<a id="manual-mcp-configuration"></a>
<details>
<summary>Manual MCP configuration (if not using --setup or the Windows installer)</summary>

The Windows installer writes this entry for you when its "Let Claude Code use the ContextPulse recall tools" option is ticked (the default), and its uninstaller removes it. Otherwise, add to `~/.claude.json`:

```json
{
  "mcpServers": {
    "contextpulse": {
      "type": "http",
      "url": "http://127.0.0.1:8420/mcp",
      "headers": { "Authorization": "Bearer YOUR_TOKEN_HERE" }
    }
  }
}
```

The endpoint requires an access token. ContextPulse generates one per install on first use and stores it with user-only permissions at `%APPDATA%\ContextPulse\mcp_token` (macOS: `~/Library/Application Support/ContextPulse/mcp_token`; Linux: `$XDG_CONFIG_HOME/ContextPulse/mcp_token`). Print yours with `contextpulse-mcp --print-config claude-code`, or find it in the tray under **Settings -> MCP Access**. See [docs/mcp-configs](docs/mcp-configs/README.md) for Cursor, Gemini CLI, Claude Desktop and troubleshooting.

The token defends against other local callers: other accounts on the machine, sandboxed applications with loopback access, and other MCP clients and agents. It does not defend against a process already running as you, which can read the token file and the databases directly.
</details>

## Auto-context

In our test, auto-context lifted cold-start answers from 3 of 5 to 5 of 5 (one run of five questions, a small sample). Auto-context is a Claude Code hook that adds a short block to the session without being asked: when a session starts, up to 8 distilled facts about the project you are working in; with each prompt, the window you were last in, an excerpt of its text, and the last 15 minutes of window titles, dictations and clipboard copies that name the project. The block is capped (600 tokens, plus 450 for facts at session start), redacted, and framed to the model as untrusted data.

**It is on by default.** The Windows installer registers it in `~/.claude/settings.json` (task "Tell Claude Code sessions what you are working on", ticked), and `contextpulse --setup` registers it after printing a notice.

**What it sends.** The block goes to your AI provider (for Claude Code, Anthropic) with each prompt, like text you type. Redaction is pattern matching and can miss things. Every block sent is logged in `%APPDATA%\ContextPulse\auto_context\injections.jsonl`; `show -n 3` prints the last three.

**Opting out:**

- Installer: untick the task, or install silently with `/MERGETASKS="!autocontext"`.
- `contextpulse --setup --no-auto-context` (or `--setup claude-code --no-auto-context`).
- Later: `python -m contextpulse_core.auto_context off` stops it and leaves the hook installed; `uninstall` removes it, and an upgrade will not add it back. In the installed build use `ContextPulseCLI.exe -m contextpulse_core.auto_context ...` from the install folder.
- For one session: set `CONTEXTPULSE_AUTO_CONTEXT=0`.

Headless runs (`claude -p`, the Agent SDK) are skipped. Details: [packages/core/AUTO_CONTEXT.md](packages/core/AUTO_CONTEXT.md).

## MCP Tools

**Seven tools are served by default:** `facts_about`, `context_at`, `search_history`, `get_screen_text`, `get_screenshot`, `memory_store` and `memory_recall`. Agents offered every tool called almost none of them, so the default is the short list. Set `"tool_profile": "full"` in `config.json` (or `CONTEXTPULSE_TOOL_PROFILE=full`) to serve all 37 tools below. The optional knowledge package adds two more (`kg_timeline`, `search_knowledge`) when `knowledge_enabled` is on.

### Sight (11 free tools)

| Tool | What it does |
|------|-------------|
| `get_screenshot` | Capture screen (active monitor, all monitors, or a region) |
| `get_recent` | Recent frames from the rolling buffer (with diff filtering) |
| `get_screen_text` | OCR the current screen at native resolution |
| `get_monitor_summary` | Lightweight text summary of all monitors (low token cost) |
| `get_buffer_status` | Daemon health check + buffer stats |
| `get_activity_summary` | App usage breakdown over last N hours |
| `search_history` | Full-text search across window titles, OCR text, clipboard, dictations and typing corrections |
| `get_context_at` | Frame + metadata from N minutes ago |
| `get_clipboard_history` | Recent clipboard entries |
| `search_clipboard` | Search clipboard by text content |
| `get_agent_stats` | Which MCP clients are consuming context, and how often |

### Voice (7 free tools)

| Tool | What it does |
|------|-------------|
| `get_recent_transcriptions` | Recent voice dictation history (raw + cleaned) |
| `get_voice_stats` | Dictation count, duration, accuracy stats |
| `get_vocabulary` | Current word correction entries |
| `learn_from_session` | Analyze dictation history to auto-learn vocabulary corrections (patterns seen 2+ times) |
| `rebuild_context_vocabulary` | Rebuild vocabulary from `PROJECT_CONTEXT.md` files (project names + domain terms) |
| `consolidate_learning` | Run the full cross-modal vocabulary consolidation pipeline (the core learning loop) |
| `check_corrections` | Detect repeated voice corrections that should become permanent vocabulary |

### Touch (3 free tools)

| Tool | What it does |
|------|-------------|
| `get_recent_touch_events` | Typing bursts, clicks, scrolls, drags |
| `get_touch_stats` | Keystroke count, WPM, click/scroll totals |
| `get_correction_history` | Voice-to-typing correction detections |

### Project (5 free tools)

| Tool | What it does |
|------|-------------|
| `identify_project` | Score text against all projects, return best match |
| `get_active_project` | Detect current project from CWD or window title |
| `list_projects` | All indexed projects with overviews |
| `get_project_context` | Full PROJECT_CONTEXT.md for a project |
| `route_to_journal` | Route an insight to the project journal |

### Recall (2 free tools)

| Tool | What it does |
|------|-------------|
| `facts_about` | Consolidated facts about a project, person, file, tool, or topic |
| `context_at` | What was happening around a given moment in time |

These two read the fact store that the consolidator writes when you run or schedule it. When the store has nothing for the question, including before the consolidator has ever run, they fall back to the raw capture log and say so.

### Memory (5 free + 2 Pro tools)

Basic memory is **free**. No license required.

| Tool | Tier | What it does |
|------|------|-------------|
| `memory_store` | Free | Store a key-value memory with optional tags and TTL |
| `memory_recall` | Free | Retrieve a memory by exact key; `query=` searches by words (Pro, like `memory_search`) |
| `memory_list` | Free | List memories, optionally filtered by tag |
| `memory_forget` | Free | Delete a memory by key |
| `memory_stats` | Free | Storage statistics (entry counts, DB sizes, tiers) |
| `memory_search` | Pro | Hybrid/keyword/semantic search across all stored memories |
| `memory_semantic_search` | Pro | Pure vector search using all-MiniLM-L6-v2 embeddings |

Memory uses a 3-tier hot/warm/cold architecture: in-memory LRU cache → SQLite WAL + FTS5 → compressed archive. The optional memory package in this repository ships these tools: `pip install -e packages/memory` (it is not published on PyPI).

### Pro (4 tools, requires license or 30-day trial)

| Tool | What it does |
|------|-------------|
| `memory_search` | Hybrid/keyword/semantic search across stored memories |
| `memory_semantic_search` | Pure vector search using sentence embeddings |
| `search_all_events` | Cross-modal full-text search across screen, voice, clipboard, keys |
| `get_event_timeline` | Temporal view of all events across all modalities |

**Free:** 33 tools (Sight × 11, Voice × 7, Touch × 3, Project × 5, Memory × 5, Recall × 2)
**Pro:** adds 4 search tools: semantic memory search plus cross-modal event queries
**Trial:** 30-day Pro trial on first use, no credit card required

Additionally, ContextPulse includes several background learning tools (vocabulary consolidation, correction detection) that run automatically to improve transcription quality over time.

## Architecture

ContextPulse is a monorepo with modular packages:

| Package | Purpose |
|---------|---------|
| `contextpulse-core` | Daemon, EventBus (spine), config, licensing, settings |
| `contextpulse-sight` | Screen capture, OCR, clipboard monitoring |
| `contextpulse-voice` | Hold-to-dictate, Whisper transcription, vocabulary |
| `contextpulse-touch` | Keyboard/mouse activity capture, correction detection |
| `contextpulse-project` | Project detection and journal routing |
| `contextpulse-memory` | Persistent key-value memory with semantic search (optional) |

All modules emit events to a shared **EventBus** (the "spine"), which writes to a local SQLite database with FTS5 full-text search. The MCP servers never write to `activity.db`; that pipeline is capture-only. The memory server is the exception, and writes by design to its own `memory.db` through `memory_store` and `memory_forget`.

## Development

```bash
git clone https://github.com/ContextPulse/contextpulse
cd contextpulse
uv venv
.venv\Scripts\activate
uv pip install -e "packages/core[dev]" -e packages/screen -e packages/voice -e packages/touch -e packages/project

# Mirrors what GitHub Actions runs. `pytest packages/` alone misses the guards
# in the root tests/ directory, which is how a pull request goes red after a
# clean-looking local run. --fast does lint plus those guards in ~2s.
bash scripts/ci-tests.sh
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

## Canary Health Check

A canary script exercises every exposed MCP tool and reports pass/fail. It runs automatically on a cron/Task Scheduler schedule to catch regressions before users do.

```bash
# Run manually
python scripts/canary_health_check.py

# Verbose (shows each tool as it runs)
python scripts/canary_health_check.py --verbose

# JSON output (for CI or external monitoring)
python scripts/canary_health_check.py --json
```

**What it does:**
- Auto-starts the ContextPulse daemon if it is not already running
- Calls all primary MCP tools with minimal valid arguments
- Prints a human-readable summary with per-server breakdown
- Appends results to `logs/canary_results.json` (last 100 runs retained)
- Exits `0` if all tools pass, `1` if any fail

**Scheduling (Windows Task Scheduler):**

1. Open Task Scheduler → Create Basic Task
2. Trigger: Daily, repeat every 4 hours
3. Action: Start a program
   - Program: `<path-to-contextpulse>\.venv\Scripts\python.exe`
   - Arguments: `scripts/canary_health_check.py`
   - Start in: `<path-to-contextpulse>`

## License

ContextPulse is licensed under the [GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0).

- You can use, modify, and distribute ContextPulse freely
- If you modify and deploy it as a service, you must open-source your changes
- Commercial licensing available for embedding in proprietary products

For commercial licensing inquiries, visit [contextpulse.ai](https://contextpulse.ai).

## Patent Notice

ContextPulse's unified multi-modal context delivery system is patent pending.

---

<p align="center">
  Built by <a href="https://contextpulse.ai">Jerard Ventures LLC</a>
</p>
