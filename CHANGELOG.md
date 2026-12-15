# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.6] - 2026-12-15

### Added

- The Windows installer adds the ContextPulse MCP server to Claude Code. A new
  option, ticked by default, writes the `contextpulse` entry with this PC's
  access key into `~/.claude.json` (merged with what is there, one backup kept),
  so the recall tools work without copying the config from the welcome dialog
  and pasting it by hand. The uninstaller removes that entry when it points at
  `127.0.0.1:8420`.

### Changed

- The Windows installer shows what ContextPulse records and what leaves this
  PC on the Tasks page, above the choices it explains, instead of on a page of
  its own, so there is one page fewer to click through. The installer window
  is larger so the text and all four choices fit.

### Fixed

- Part of a token whose body is encoded text (such as a 1Password
  service-account token) captured from its middle is now redacted. When a long
  token wraps over several lines and the line with its prefix is out of view,
  OCR stored the later lines with nothing for a rule to recognise. A new rule,
  `ENCODED_SECRET`, redacts a run of 24 or more base64 characters (with a
  capital and a digit) that decodes to readable text, or that holds a
  32-character stretch that does (OCR often joins wrapped lines and drops or
  adds a character where they meet). This rule does not catch a token made of
  random letters and digits, which is what many API keys are: a piece of one
  captured without its prefix is still stored as it was read. Pieces shorter
  than 24 characters, and lines OCR misread in many places, can also still be
  missed. Ordinary words,
  paths and git hashes are left alone. Base64 of random bytes is left alone
  too, except that a very long run can, rarely, hold a stretch that reads as
  text and be redacted. The startup
  sweep runs once more (`secret-redaction-v5`) so lines already stored are
  rewritten.

## [0.1.5] - 2026-12-06

### Added

- The installed build can distil facts on its own. The fact consolidator now
  ships inside the package (`ContextPulseCLI.exe -m
  contextpulse_core.probe_consolidator`), and a new setting,
  `facts_schedule_hours` (0 to 24, default 0 = off), has the daemon run a
  pass every that many hours, the first 5 to 7 minutes after you turn it on. The
  tray item "Distil facts every 6 h (sends captured text to Claude)" toggles it.
  A pass sends redacted captured text to the Claude CLI, which is why it is
  off until you turn it on. Before this, `facts_about` and `context_at` on an
  installed build only ever answered from raw capture.
- Each dictation's log line ("Dictated N chars") now ends with the time from
  key release to the paste, so the real wait on your machine can be read off
  `contextpulse.log`.

### Changed

- The Windows installer skips the Destination and Ready pages (the install is
  per-user and the Ready page only repeated your choices), closes when done
  and starts ContextPulse itself. The Information page (what is captured) and
  the Tasks page (auto-context opt-out) stay.
- `ContextPulseCLI.exe -m <module>` exits with code 2 for a module it does not
  know, instead of starting a second daemon.

### Fixed

- The vocabulary learners (the analyzer, the session learner, the cross-modal
  miner and touch's correction bridge) no longer write learned entries the
  vocabulary loader would ignore, such as one-character keys.
- The fact consolidator's prompt now redacts each event's app name, as the
  README and SECURITY.md already said it did. Before this, the app name went
  to the Claude CLI as captured.

### Known limitations of the fact schedule

- A pass runs on your own signed-in Claude plan, through the Claude Code CLI,
  with the `opus` model, and counts against your plan's usage like any other
  Claude Code request. Each pass sends fixed instructions plus the most recent
  1,500 captured events at most from its window: each event's text, redacted
  and cut to 600 characters, with its app name and window title, both
  redacted.
  Captured text means all the text ContextPulse records: text read from your
  screen, text you type, your dictation and your clipboard.
- A pass runs every N hours, where N is `facts_schedule_hours`; the tray item
  sets N to 6. A pass also runs 5 to 7 minutes after each start of
  ContextPulse. That extra pass covers the previous N hours again, so
  restarting ContextPulse sends some capture a second time.
- A pass needs the Claude Code CLI (`claude`) installed and signed in on this
  machine. ContextPulse looks for it on its PATH, as `claude.exe` (the native
  installer) or `claude.cmd` (the npm install). When a pass fails, a tray
  notice says so. A pass that fails before its facts are saved adds none; one
  that fails after saving them keeps them. The notice names the CLI when it is
  not found, says the pass could not start when it could not be started at all,
  and otherwise gives the pass's exit code; the log has the details. The
  status line in the tray menu shows `facts=ERR` until a later pass succeeds,
  ContextPulse restarts, or the schedule reads that it has been turned off
  (see the next item for when it reads).
- A failed pass is not retried on its own. The next scheduled pass starts N
  hours after the failed one and covers only the hours since it started, so
  the failed pass's window is skipped. Restarting ContextPulse runs a pass 5
  to 7 minutes later over the previous N hours, which can cover that window
  again. Turning the schedule off and back on does the same only if the
  schedule reads the setting while it is off: it reads it once a minute, and
  not while a pass is running.
- The first pass after you turn the schedule on covers the previous N hours
  of capture (N = `facts_schedule_hours`), including capture from before you
  turned it on.
- Turning the schedule off stops new passes. A pass already running when you
  turn it off runs until it finishes, ContextPulse quits, or 15 minutes pass.
- If `CONTEXTPULSE_FACTS_SCHEDULE_HOURS` is set in the environment, it wins
  over the tray: the tray item writes your choice to `config.json`, but the
  environment value stays in force until you remove it.

## [0.1.4] - 2026-11-29

### Added

- Auto-context, on by default: a Claude Code hook that adds a short block to
  the session without the agent having to ask. At session start it carries up
  to 8 distilled facts about the project you are working in; with each prompt,
  the window you were last in (and up to 700 characters of its on-screen text
  if it was captured in the last 10 minutes), plus the last 15 minutes of that
  project's window titles, dictations and copies. Capped at 600 tokens (plus
  450 for facts at session start), never repeating a line in a session,
  redacted and blocklist-filtered, and skipped if it takes more than 1.5
  seconds. The Windows installer registers it (task "Tell Claude Code sessions
  what you are working on", ticked; untick it, or install with
  `/MERGETASKS="!autocontext"`, to leave it out). To turn it off later, run
  `ContextPulseCLI.exe -m contextpulse_core.auto_context uninstall`; later
  upgrades respect that, and the uninstaller removes the hook. See the README
  "Auto-context" section and `packages/core/AUTO_CONTEXT.md`.
- Streaming voice dictation (beta): while the hotkey is held, each phrase is
  transcribed in the background, so only the last phrase is left at release.
  The text still pastes once, on release. `voice_streaming: false` turns it
  off. An opt-in live preview shows the text as it arrives.
- Voice edit (beta, free for everyone during the beta): select text, hold
  `ctrl+alt+shift+space`, say what to change ("make this shorter", "make it
  formal"), release. The rewrite replaces the selection; in a terminal it is
  typed at the cursor and Enter is never sent. Nothing is pasted when no text
  is selected, the model call fails, or the instruction or the selection
  matches a secret pattern; the overlay says which. Set `voice_edit_hotkey` to
  `""` to turn it off.
- `ContextPulseCLI.exe --transcribe <file.wav>` transcribes a WAV with the
  local voice model, so the model can be checked without a microphone.
- `voice_keep_audio: N` keeps the audio of the next N dictations under
  `%APPDATA%/ContextPulse/voice/audio_samples` for model testing. Default 0.
- The installer shows a page before it installs saying what ContextPulse
  captures (screen, clipboard, keyboard/mouse activity, stored on this PC),
  that it adds the auto-context hook to Claude Code by default and how to turn
  it off, that dictation is beta, and how to pause capture or quit.

### Changed

- The MCP server serves seven core tools by default: `facts_about`,
  `context_at`, `search_history`, `get_screen_text`, `get_screenshot`,
  `memory_store` and `memory_recall`. Set `tool_profile` to `full` (config or
  `CONTEXTPULSE_TOOL_PROFILE`) for all 37, as every earlier release served.
- `search_history` also searches clipboard copies, dictations and typing
  corrections (`sources=all|screen,clipboard,voice,touch`), on redacted text.
- `memory_recall` takes `key=` as before, or `query=` for hybrid keyword and
  semantic search (Pro, like `memory_search`).
- Voice AI cleanup is on by default and needs no API key: it runs through
  the Claude Code CLI whenever one is on the PATH. If that CLI is signed out
  or cannot run, the call fails and nothing is sent; there is no fallback to
  an API key. With no CLI on the PATH it uses an API key if one is set. With
  neither, rule-based cleanup is used. A dictation matching a secret pattern
  is still never sent. Turn it off with
  `voice_always_use_llm: false` or the Settings checkbox.
- Whisper detects the spoken language on the first clip and reuses it for the
  rest of the run, unless `voice_language` names one.

### Fixed: fresh installs

A clean-machine install test (`.github/workflows/install-smoke.yml`) found
these; the development machine hid them.

- Facts reach a session even when the activity store is missing or broken,
  as it is on a fresh install before the daemon's first write.
- A Windows build missing its Tcl/Tk data is refused at build time. One built
  on a newer Python installed cleanly and then could not start.
- Dictation on a fresh install loaded the model and never transcribed, because
  PyAV 19 rejects an argument faster-whisper passes. Dictation audio is now
  decoded in-process.
- The Windows installer build is pinned to exact dependency versions
  (`constraints-windows-build.txt`), so a new upstream release cannot change
  what ships.
- Uninstalling ContextPulse removes the auto-context hook. Before, Claude Code
  tried to run the deleted program on every prompt.
- The installed app no longer flashes a console window at launch.
- On first run, capture and the tray icon start before the welcome dialog,
  and the dialog says how to pause or quit. On the first voice start a tray
  notice says the voice model is downloading, and another says when dictation
  is ready. Before, the first dictation looked dead while the model downloaded.

### Fixed: voice

- Learned vocabulary entries that rewrote ordinary dictations wrongly are
  dropped, and harvested context phrases no longer rewrite dictation.
- Rule-based cleanup collapses stutters and repeated words (keeping real
  doubles such as "had had"), drops one leading "so" or "okay", and corrects
  near misses of known terms.
- Consecutive dictations into one field get one space between them.
- Repeated phrases that Whisper split with an ellipsis or full stop are removed.
- The vocabulary prompt is no longer pasted back as dictated text.
- Dictation text is no longer written to the log.
- A cached Whisper model loads without contacting huggingface.co.
- Kept audio samples no longer overwrite each other when two land within one
  clock tick.
- `cleanup_applied` on a stored dictation now says whether the model's text
  was pasted. It used to read true whenever cleanup was attempted, including
  every failed API call and every Fix-last.

### Fixed: privacy

- Keys that appear in window titles are redacted before storage, and ones
  stored by earlier versions are redacted on first start.
- The privacy blocklist checks the app's process name and the text read off
  the screen, not only the window title.
- Whole tokens are redacted before rules that match part of one.

## [0.1.3] - 2026-11-19

### Fixed

- Clipboard capture no longer stores a pasted ContextPulse licence key. Pasting
  the key into the tray's Enter License Key dialog is the documented activation
  path, and 0.1.2 kept a copy of it in clipboard history.
- On first start, 0.1.3 redacts any licence key already stored in clipboard
  history by an earlier version.
- The licence dialog's text now wraps inside the window instead of running off
  its edge.

### Changed

- `ContextPulse.exe` and `ContextPulseCLI.exe` carry a Windows version resource,
  so File Properties shows the product name and version.

## [0.1.2] - 2026-11-15

### Added

- A Windows installer, `ContextPulseSetup-0.1.2.exe`, attached to the GitHub
  release. It bundles Python and every dependency, installs per user without
  administrator rights, and starts the tray daemon, which now runs the MCP
  server itself.
- `ContextPulseCLI.exe --activate-license <file>` and `--license-status`
  (`--json` for either) activate and check a Pro licence without the tray.
  The key is read from a file and never printed.
- Redaction now recognises about 220 vendor token formats (HuggingFace,
  Perplexity, DigitalOcean, GitLab, age secret keys and more) by running
  gitleaks' MIT-licensed rule list as a second pass after ContextPulse's own
  patterns. Only the token is replaced, so the text around it is kept.
  gitleaks' entropy floors, allowlists and keyword gate are honoured. Its
  `generic-api-key` rule is not run: on real captured text it mostly matched
  account labels and public keys.

### Fixed

- The MCP server reports ContextPulse's version in `serverInfo`; it used to
  report the MCP SDK's (1.30.0).
- Pausing capture now stops clipboard capture too.
- 1Password service-account tokens that screen OCR wraps or misreads are
  redacted.
- The licence and settings windows state the current Pro price, $29 one time.
- The daemon no longer grows by one full-screen staging texture (33 MB at
  3840x2160) every couple of seconds while the screen is locked. dxcam's
  display-recovery loop released those textures without flushing the D3D11
  context, so none was destroyed; the daemon reached 17 GB and 28 GB on
  overnight runs. ContextPulse now flushes the context after each recovery
  release.

## [0.1.1] - 2026-09-19

### Added

- The local MCP endpoint now requires a per-install bearer token. The token is
  generated on first use, stored with user-only file permissions, and surfaced
  in the tray under Settings -> MCP Access, via `contextpulse --setup`, and via
  `contextpulse-mcp --print-config <client>`.
- `contextpulse-mcp --print-config [claude-code|cursor|gemini|claude-desktop]`.

### Changed

- `contextpulse --setup` writes an authenticated `http` entry under the server
  name `contextpulse` and removes the stale stdio `contextpulse-sight` entry
  earlier builds wrote. Other servers in the config are preserved.
- Host/Origin protection is now configured explicitly rather than relying on
  FastMCP's localhost auto-default, and the allowed hosts pin the port.
- Minimum `mcp` is now 1.26.

### Breaking

- Existing MCP clients get `401` until their config gains the `Authorization`
  header. Fix: `contextpulse --setup`, restart the MCP server, reconnect the
  client. `CONTEXTPULSE_MCP_AUTH=off` or `contextpulse-mcp --no-auth` restores
  the old unauthenticated behaviour and logs a warning banner; there is no
  other grace path and it is not persistable in `config.json`.

### Security

Secret redaction now covers **every modality that stores text**, not only the
clipboard. The clipboard report was the one that came in; the same defect was
present in voice, touch, memory and the two derived stores.

- **Clipboard** — text is redacted before storage and at the MCP boundary, and
  the `clipboard_enabled` setting is now honoured. Reported privately by an
  external researcher.
- **Voice** — transcripts (both raw and cleaned) are redacted before the event
  is stored, and on the way out of `get_recent_transcriptions`,
  `learn_from_session`, `get_vocabulary`, `rebuild_context_vocabulary` and
  `check_corrections`. What you dictate still reaches your cursor verbatim;
  only the stored copy is scrubbed.
- **Touch** — typed-correction text is redacted before storage and at the
  boundary. The touch MCP module's docstring claimed "Privacy-safe: shows
  activity patterns, not keystrokes", which was true for typing bursts and
  false for the `corrections` filter; corrected.
- **Memory** — the key, the value and the tags are all redacted before reaching
  any tier, and on the way out of `memory_recall`, `memory_search`,
  `memory_semantic_search` and `memory_list`. All three are full-text indexed,
  so a memory stored *under* a secret-shaped key was as exposed as one that
  contained it. Note the consequence: a key is stored in its redacted form, so
  a secret-shaped key cannot be recalled under its raw spelling.
- **Knowledge graph and probe facts** — `knowledge.db` and `probe.db` hold a
  second and third copy of captured text. Both are now redacted at ingest and
  at the boundary (`search_knowledge`, `facts_about`, `context_at`,
  `kg_timeline`).
- **Vocabulary learning** — a correction pair is word-level, so a word can be a
  whole token. Pairs whose text matches a secret pattern are no longer learned.
- **Nothing carrying a secret pattern leaves the machine.** Voice LLM cleanup
  falls back to rule-based cleanup rather than sending such a dictation to the
  API; vocabulary analysis redacts before sending; the nightly consolidator's
  prompt is redacted before it reaches the model.
- **No search tool leaks through its result count.** A search that matched raw
  stored text while redacting only what it rendered let a caller recover a
  pre-release secret one character at a time — every response it saw was
  correctly redacted, and the match COUNT told it whether the guess was right.
  Every search surface now matches against redacted text: `search_clipboard`,
  `search_history`, `search_all_events`, `memory_search` and
  `memory_semantic_search`. For the FTS-backed ones the query is re-run against
  an index built over the redacted text using the same tokenizer, so stemmed
  and prefix queries keep working and a stemmed probe cannot route around the
  filter.
- `search_clipboard` scans the 2000 most recent entries in the window rather
  than the whole of it, which is what makes redacted matching affordable. When
  that cap binds the response now says `truncated: true` with the numbers, so
  "no results" is never silently partial.
- **Rows written before this release are swept once, automatically**, on the
  first daemon or MCP-server start after upgrade — `activity.db` (clipboard,
  events and the `activity` OCR table), `probe.db`, `knowledge.db`, `memory.db`
  and `memory_cold.db`, with their full-text indexes rebuilt. Each store is
  marked done only after a re-scan of it finds nothing, and each carries its own
  marker, so a store that was locked or that a mid-sweep quit interrupted is
  retried on the next start instead of being skipped for good.
- **Redaction patterns widened**: OpenSSH/EC/generic private-key blocks (the
  module claimed to cover these and did not), any `scheme://user:pass@` URL,
  HTTP Basic, Slack, Stripe, Google, npm, fine-grained GitHub and Twilio
  tokens, 15-digit Amex, and a bare AWS secret key when it appears alongside an
  access key id. A token glued to a word character (common in OCR) is now
  matched — every pattern was previously word-boundary anchored on both ends.
  A `-----BEGIN ... PRIVATE KEY-----` block with no closing armour is matched
  too; the previous rule required the pair, so a key truncated by OCR, by a
  scrolled terminal or by the clipboard length cap was stored verbatim.
- **Fewer false positives, because a false positive is now permanent.** The
  sweep above rewrites stored rows, so text wrongly identified as a secret is
  corrupted for good. Three rules were tightened: HTTP Basic no longer fires on
  any long word ("Basic responsibilities of the role"), the glued `sk-` rule no
  longer fires inside hyphenated phrases ("task-oriented-dialogue-system-
  evaluation"), and card numbers must now pass a Luhn check and carry a real
  issuer prefix rather than merely being sixteen digits. The card trade-off:
  a number whose digits were misread by OCR no longer matches.
- Voice's `paste_text_hash`, which correlates a dictation with the paste it
  produced, is computed over the redacted transcript. A short digest of raw
  text is a preimage oracle for a dictated card number or SSN.
- **Log files no longer carry captured text.** Six lines that wrote clipboard,
  dictation or correction content to a rotating log now record lengths.
- Live screen OCR (`get_screen_text`) honours the `redact_ocr_text` setting,
  which previously applied only at write time.

### Added

- `scripts/purge_clipboard_secrets.py` — scrubs secrets from clipboard, event,
  OCR-activity, knowledge-graph, probe-fact and memory rows written before this
  release, and its "verified: 0 remaining" line covers every one of them.
  Dry run by default; reports counts by category only, never a value. The pre-purge backup
  is deleted once the run verifies itself, since it holds the raw values;
  `--keep-backup` retains it with a warning.
- `memory_store` rejects values over 64 KB with a clear error rather than
  storing them unbounded.
- A "Capture clipboard contents" checkbox in Settings, and the matching
  `CONTEXTPULSE_CLIPBOARD_ENABLED` environment variable.
- **Seven settings that existed only as hardcoded constants are now real
  config keys**, settable in `config.json` and by environment variable like
  every other tunable: `auto_interval_idle`
  (`CONTEXTPULSE_AUTO_INTERVAL_IDLE`), `auto_idle_threshold`
  (`CONTEXTPULSE_AUTO_IDLE_THRESHOLD`), `ocr_diff_threshold`
  (`CONTEXTPULSE_OCR_DIFF_THRESHOLD`), `touch_burst_timeout`
  (`CONTEXTPULSE_TOUCH_BURST_TIMEOUT`), `touch_correction_window`
  (`CONTEXTPULSE_TOUCH_CORRECTION_WINDOW`), `touch_min_burst_chars`
  (`CONTEXTPULSE_TOUCH_MIN_BURST_CHARS`) and `touch_mouse_debounce`
  (`CONTEXTPULSE_TOUCH_MOUSE_DEBOUNCE`).
- Values in `config.json` are now range-checked the same way environment
  variables always were, so a hand-edited `"jpeg_quality": 500` is clamped
  instead of reaching the encoder.

### Changed

- **The default privacy blocklist is now in effect.** ContextPulse has always
  shipped fourteen default patterns — password managers, sign-in and
  two-factor windows — and documented them as the privacy behaviour, but the
  capture pipeline read a separate, empty list, so the defaults never blocked
  anything. Windows whose titles contain those patterns are no longer
  captured, and rows already stored with such titles stop appearing in MCP
  search results. If you want the old behaviour, set `blocklist_patterns` to
  `[]` in `config.json`.
- Blocklist patterns now match on word boundaries rather than as bare
  substrings, so the short defaults `"Sign in"` and `"Log in"` no longer block
  unrelated windows such as "Design in Figma" or "Blog index".
- Settings that cannot take effect until a restart are now named individually
  when you save, instead of a blanket "Hotkey changes will take effect after
  restarting" that appeared even when no hotkey had changed.

### Fixed

- **The Settings dialog silently downgraded two settings every time you
  pressed Save.** It carried its own copy of every default, and two had
  drifted from the values the daemon runs: it wrote `jpeg_quality` 75 over 90,
  and the Whisper model `base` over `small`. Opening Settings and saving with
  nothing changed was enough to trigger it.
- **"Always use AI cleanup" did nothing until the next restart.** The voice
  module read the setting once at startup and cached it; it is now read per
  dictation.
- **Setting the auto-capture interval to 0 could not be undone.** The capture
  and watchdog threads were only created when the interval was above zero at
  startup, so a zero left the process with nothing to restart — and took the
  clipboard setting's 15-second reconcile down with it, because that runs on
  the same watchdog. Both threads now always start and a zero interval is
  handled inside the loop.
- The four touch settings in `config.json` were written by the Settings dialog
  and then ignored by the daemon, which read hardcoded constants instead.
- An unparseable value in one of the touch fields discarded the entire Save —
  blocklist, hotkeys and all — with no message.
- `CONTEXTPULSE_ACTIVITY_DB` was resolved independently in three places; the
  daemon now imports the one path the rest of the codebase uses.

- Boolean environment variables were parsed as integers, so
  `CONTEXTPULSE_KNOWLEDGE_ENABLED=true` raised `ValueError` out of every
  `config.get()` caller, and `=1` / `=0` yielded the integers 1 and 0 rather
  than `True` and `False`.
- The clipboard setting is reconciled on its own timer, so unticking it takes
  effect mid-session even when auto-capture is disabled.
- `ClipboardMonitor.stop()` waits for its polling thread, so restarting the
  monitor can no longer run two of them briefly and double-capture a clip.

## [0.1.0] - 2026-04-11

Initial public release.

### Highlights

- **Sight** — Screen capture, OCR, clipboard monitoring (10 MCP tools)
- **Voice** — Hotkey dictation via faster-whisper with vocabulary learning (8 MCP tools)
- **Touch** — Keyboard/mouse activity capture and correction detection (5 MCP tools)
- **Project** — Project-aware content routing across your portfolio (5 MCP tools)
- **Memory** — Three-tier persistent memory (hot/warm/cold) with full-text search (6 MCP tools)
- Unified daemon architecture — one process, one tray icon, five modules
- EventBus spine for cross-module event correlation
- Platform support for Windows and macOS
- 1,050+ tests, GitHub Actions CI, pre-commit hooks
- AGPL-3.0 open-core license
