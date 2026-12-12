# Uninstalling ContextPulse

## 1. Stop the daemon

If it is running in a terminal, press Ctrl+C. Otherwise, right-click the ContextPulse tray icon and
choose **Quit**.

The daemon has no `--stop` flag. Running `python -m contextpulse_core.daemon` with any flag it does
not know starts a second daemon, which exits at once if one is already running.

If the tray icon is gone, end the process. On Windows, in PowerShell:

```powershell
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match 'contextpulse_core\.(daemon|mcp_unified)' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId }
```

Or use Task Manager: look for `python.exe` or `pythonw.exe` running `contextpulse_core.daemon`.

If you set up a scheduled task or watchdog that restarts ContextPulse, remove it first (step 2), or
it starts the daemon again.

## 2. Remove scheduled tasks (if configured)

**Windows Task Scheduler:**
1. Open Task Scheduler
2. Find and delete any ContextPulse-related tasks (e.g., canary health check)

**macOS/Linux cron:**
```bash
crontab -e
# Remove any lines referencing contextpulse
```

## 3. Uninstall Python packages

```bash
pip uninstall contextpulse-core contextpulse-sight contextpulse-voice contextpulse-touch contextpulse-project contextpulse-memory
```

## 4. Remove MCP server configuration

Remove the `contextpulse` entry from your MCP client config:

- **Claude Code:** `~/.claude.json` -- delete the `"contextpulse"` key under `mcpServers` (the Windows uninstaller does this for an entry that points at `127.0.0.1:8420`). Each time ContextPulse changes that file it first keeps one copy of the old file beside it, named `.claude.json.<date-time>.contextpulse-bak` and readable only by you. The uninstaller leaves that copy; delete it once Claude Code works
- **Cursor:** `.cursor/mcp.json` -- delete the `"contextpulse"` key
- **Continue:** `~/.continue/config.yaml` or `config.json` -- remove the contextpulse server entry

## 5. Delete local data

ContextPulse stores all data locally. To remove it:

```bash
# Activity database and screenshots (default location)
rm -rf ~/screenshots/

# Or check your configured output directory:
# echo $CONTEXTPULSE_OUTPUT_DIR
```

The SQLite database (`activity.db`), screenshot buffer, and heartbeat file all live in the output directory (default: `~/screenshots/`).

## 6. Remove source code (if cloned)

```bash
rm -rf /path/to/contextpulse
```

## What ContextPulse does NOT leave behind

- No registry entries (Windows)
- No launch agents or daemons (macOS/Linux) unless you manually created them
- No cloud accounts or remote data
- No browser extensions or system drivers
