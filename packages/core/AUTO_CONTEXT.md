# Auto-context: Claude Code already knows what you are working on

Until now an agent got ContextPulse's context only by calling one of its MCP tools,
and agents rarely remember to. Auto-context removes the asking. It is a Claude Code
hook that adds a short block to the session when it starts and with each prompt you
send.

## What the block contains

- **Screen now.** The window you were last in, other than the agent's own terminal,
  how long ago, and up to 700 characters of the text ContextPulse read off it (OCR).
  It is only shown if that window was captured in the last 10 minutes.
- **Recent activity on this project.** Window titles, dictations and clipboard copies
  from the last 15 minutes that name the project you are working in. The project is
  the folder your session runs in: the first folder under `~/Projects`, otherwise
  the git repository's folder name, otherwise the folder itself.
- **Distilled facts about this project** (once, when a session starts). Up to 8 of
  the newest facts ContextPulse's consolidator distilled whose subject, or failing
  that whose text, names the project, under their own 450-token budget and marked
  UNVERIFIED.

It does not guess which past facts match your prompt: facts are chosen by the
session's project only. For anything else the agent still has to ask
(`facts_about`, `search_history`).

## Limits it keeps

- **Size.** The block is capped at 600 tokens (estimated as characters / 3.5),
  header included, plus at most 450 for the facts section at session start.
- **No repeats.** A line already sent in a session is not sent again. A prompt that
  brings nothing new adds nothing.
- **Redaction.** Every title and every piece of text goes through ContextPulse's
  redaction (API keys, passwords, card numbers and about 220 vendor token formats)
  before it is added.
- **Privacy blocklist.** The screen blocklist (password managers, sign-in and 2FA
  windows by default) is applied to window titles, app names and the text itself.
  If the window you are in now is blocked, there is no "screen now" line at all; the
  window before it is not shown instead. On-screen text that matches the blocklist
  is withheld. Apps listed in `auto_context_exclude_apps` are never read.
- **Your own typing is not echoed.** Dictations into, and copies from, the agent's
  terminal (`auto_context_self_apps`) are skipped, because they are already in the
  session.
- **Read-only.** The local store is opened read-only.
- **Never blocks a prompt.** The work has 1.5 seconds. Past that, or on any error,
  nothing is added, one line is logged, and your prompt goes through unchanged.
- **Interactive sessions only by default.** Headless runs (`claude -p`, the Agent SDK)
  are skipped.

## What leaves your computer

The block is sent to your AI provider (for Claude Code, Anthropic) with your prompt,
exactly like text you type. Redaction is pattern matching and can miss things. Every
evaluation is logged locally, including the full text of every block that was sent,
in `%APPDATA%\ContextPulse\auto_context\injections.jsonl` (on macOS,
`~/Library/Application Support/ContextPulse/auto_context/`). Your prompt is never
logged, only a short hash of it.

## Turning it on and off

It is on by default. Both ways of setting ContextPulse up register it, and each
says what is sent before it does:

- **Windows installer:** the task "Tell Claude Code sessions what you are working
  on" is ticked. Untick it, or install silently with `/MERGETASKS="!autocontext"`,
  to leave Claude Code's settings alone.
- **`contextpulse --setup`** (all clients, or `claude-code`): prints the notice and
  installs it. Add `--no-auto-context` to skip it.

If you run `uninstall` yourself, that choice is remembered: a later upgrade or
`--setup` does not add it back (they run `install --respect-opt-out`). Running
`install` again clears it. Uninstalling ContextPulse removes the hook without
recording a choice.

```
python -m contextpulse_core.auto_context install     # shows this notice, asks for "yes"
python -m contextpulse_core.auto_context status      # installed? enabled? last results
python -m contextpulse_core.auto_context show -n 3   # the last three blocks sent
python -m contextpulse_core.auto_context off         # stop sending; hook stays installed
python -m contextpulse_core.auto_context on
python -m contextpulse_core.auto_context uninstall   # remove it from Claude Code
```

`install` adds one entry each to `SessionStart` and `UserPromptSubmit` in
`~/.claude/settings.json` and leaves every other setting and hook alone. Setting
`CONTEXTPULSE_AUTO_CONTEXT=0` turns it off for one session.

Settings, all optional, in ContextPulse's `config.json`: `auto_context_token_cap`,
`auto_context_minutes`, `auto_context_screen_max_age_s`, `auto_context_ocr_chars`,
`auto_context_max_lines`, `auto_context_exclude_apps`, `auto_context_self_apps`,
`auto_context_projects_root`, `auto_context_enabled`, `auto_context_facts_max`
(0 turns the facts section off), `auto_context_facts_token_cap`,
`auto_context_facts_min_confidence`.

## Availability

Free tier. It runs from a pip or source install of ContextPulse, and from the Windows
installer build through its console program, which takes the same commands:

```
"%LOCALAPPDATA%\Programs\ContextPulse\ContextPulseCLI.exe" -m contextpulse_core.auto_context install
```

That is the installer's default per-user folder; use yours if you chose another.
The installer runs that command for you unless you untick its task.
