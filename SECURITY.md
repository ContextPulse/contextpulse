# Security Policy

ContextPulse processes sensitive data (screen captures, voice recordings, keyboard activity). We take security seriously.

## Supported Versions

| Version | Supported          |
|---------|--------------------|
| 0.1.x   | Yes                |

## Reporting a Vulnerability

Please report security vulnerabilities by emailing **security@contextpulse.ai**.

**Do NOT open a public GitHub issue for security vulnerabilities.**

We will:
- Acknowledge receipt within **48 hours**
- Provide a detailed response within **7 days**, including next steps
- Work with you to understand and address the issue before any public disclosure

## Security Design Principles

- **Local-first**: Capture, storage and search run on your machine, and there is no telemetry or analytics.
- **Network calls are few and listed**: ContextPulse never phones home, and license verification is offline (Ed25519 signature check, no network). Two kinds of call reach the network.
  - Model downloads, which send no data of yours: the Whisper speech model from huggingface.co the first time voice starts, and the two files of the open-weights embedding model (the model and its tokenizer) from huggingface.co the first time a memory is stored or searched. A file that fails its checksum is fetched again.
  - Six features that send text to a Claude model at Anthropic. The four voice features use the Claude Code CLI whenever one is on your PATH (no API key, on your own Claude plan). If that CLI is signed out or cannot run, the call fails and they send nothing; they do not fall back to an API key. With no CLI on the PATH they use an API key in `voice_anthropic_api_key` (or `ANTHROPIC_API_KEY`) if one is set. With neither, nothing is sent.
    - Voice AI cleanup sends the text of each dictation, with up to five recent window titles and known terms, redacted, for spelling. It is on by default (`voice_always_use_llm: true`); with no model route it falls back to rule-based cleanup. Turn it off with `voice_always_use_llm: false` or the Settings checkbox.
    - Fix-last (`Ctrl+Shift+Space`, on by default) re-transcribes the last dictation and always sends it to Claude for cleanup, with the same titles and terms, even when `voice_always_use_llm` is false. Set `voice_fix_hotkey` to `""` to turn it off.
    - Voice brief sends a dictation made with its hotkey held (`Ctrl+Alt+Space`, on by default) and returns a brief for an agent. Set `voice_brief_hotkey` to `""` to turn it off.
    - Voice edit sends the selected text and your spoken instruction when you hold its hotkey (`Ctrl+Alt+Shift+Space`, on by default). Set `voice_edit_hotkey` to `""` to turn it off.
    - The vocabulary learner sends recent raw and cleaned transcript pairs, redacted, to spot words that speech recognition keeps mishearing. It runs only when an API key is set.
    - The fact consolidator (`scripts/probe_consolidator.py`, or `ContextPulseCLI.exe -m contextpulse_core.probe_consolidator` in the installed build) sends recent captured events to the Claude CLI to extract facts. The prompt carries the app name, window title and captured text of each event, redacted, so screen OCR, transcripts, clipboard and typed text can all be in it. It is off by default. It runs when you run it, or on a schedule you turn on: the tray item "Distil facts every 6 h" or `facts_schedule_hours` (0 to 24, default 0), in which case the daemon starts a pass every that many hours, plus one 5 to 7 minutes after each start of ContextPulse that covers the previous that many hours again, so a restart sends some capture a second time. A pass runs through the Claude Code CLI on your own signed-in Claude plan, with `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` removed from its environment and the `opus` model,, and counts against your plan's usage. It is not governed by `knowledge_enabled`, which gates the in-daemon knowledge ingestor and the MCP tools instead.
- **Auto-context hands captured text to your agent**: The Windows installer registers a Claude Code hook by default (task "Tell Claude Code sessions what you are working on"; untick it or install with `/MERGETASKS="!autocontext"` to leave it out). With each prompt it adds a short block of recent screen text, window titles, dictations, copies and distilled facts, redacted and blocklist-filtered, and Claude Code sends that block to Anthropic with your prompt. ContextPulse itself makes no network call for it. Every block is logged in `%APPDATA%\ContextPulse\auto_context\injections.jsonl`. Turn it off with `ContextPulseCLI.exe -m contextpulse_core.auto_context uninstall` (later upgrades respect that); uninstalling ContextPulse removes the hook.
- **Redaction**: Screen OCR text, clipboard text, voice transcripts, typing bursts and corrections, stored memories, and knowledge ingest are all run through the same pattern filter before they are written to disk, and again before any MCP tool returns them. The patterns cover API keys, AWS keys, GitHub tokens, JWTs, bearer tokens, private key blocks, credit card numbers, SSNs, credential assignments and database connection strings; matches are replaced with a `[REDACTED:CATEGORY]` marker. Redaction is pattern-based, so it catches shapes we know about and cannot be complete. Treat it as a strong default, not a guarantee. Nothing carrying a matched pattern reaches the Claude features above: voice cleanup, Fix-last, voice brief and voice edit send nothing when the dictation, selection or instruction matches a pattern (cleanup falls back to rule-based cleanup), and the vocabulary learner and the consolidator prompt are redacted before they go. Rows written before 0.1.1 are redacted in place by a one-time sweep on the first daemon or MCP-server start after upgrade, covering `activity.db`, `probe.db`, `knowledge.db`, `memory.db` and `memory_cold.db` with their full-text indexes rebuilt; `scripts/purge_clipboard_secrets.py` remains for manual runs.
- **The local MCP endpoint is authenticated**: It requires a per-install bearer token, stored with user-only file permissions, and rejects requests whose `Host` or `Origin` header is not localhost. The stdio transport (`contextpulse-mcp --stdio`) is unauthenticated by design: the client spawns that process itself, as the same user, over a private pipe. The token defends against other local callers, meaning other accounts on the machine, sandboxed applications with loopback access, and other MCP clients and agents. It does not defend against a process already running as you, which can read the token file and the databases directly.
- **File permissions**: The MCP token file is the one thing ContextPulse locks down itself. The databases are not. `activity.db`, `memory.db` and `knowledge.db` are written under your profile directory (`activity.db` under `~/screenshots`) and inherit that directory's operating system permissions; they run in WAL mode, so their `-wal` and `-shm` sidecars appear at runtime with the same inherited ACL. ContextPulse does not set restrictive ACLs on any of them, so on a machine with other user accounts or an unusually permissive profile directory, another local account may be able to read them.

## What redaction does not cover

- Screenshots. Frames are stored as images. The redaction filter reads text, not pixels, so a secret visible on screen is captured in full by `get_screenshot`, `get_recent` and `get_context_at`. The window blocklist is the control for this: name an app there and nothing from it is captured at all. It ships with 14 default patterns (password managers, sign-in and two-factor prompts, Windows Security), and since 0.1.1 a change made in Settings takes effect on the next capture without a restart.
- Window titles. Titles are redacted before they are stored with every pattern except credential assignments (`password=...` and similar), and filtered again on the way out of an MCP tool. A credential assignment in a title, or a secret in a title that matches no pattern, is stored as captured.
- Patterns we do not know about. Internal token formats, customer identifiers, medical or legal text, and anything else without a recognizable shape are stored verbatim.
- Anything already on disk, until the sweep has run. Rows written before 0.1.1 are redacted in place on the first start after upgrade, one store at a time, each marked done only after a re-scan finds nothing. A store that was locked or interrupted mid-sweep is retried on the next start rather than skipped. `scripts/purge_clipboard_secrets.py` is still there for a manual run; it is a dry run by default and reports counts by category without printing the values.
- The MCP client. Redaction protects what is written and what is returned. Once your agent has a tool result, where it goes next is that client's decision.
- Who may call the tools, once they hold the token. The MCP server binds to `127.0.0.1:8420`, is not reachable from the network, and now requires a bearer token. Any process running as you can still read that token file and call any tool the server serves: seven by default, 37 with `tool_profile: full`. Redaction limits what such a caller gets back; it does not stop the call.
