# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""MCP config generator — points MCP clients at the unified ContextPulse endpoint.

Usage:
    contextpulse --setup                 # configure every auto-configurable client
    contextpulse --setup print           # print the snippets instead of writing

What it writes, under the server name `contextpulse`:

    "contextpulse": {
      "type": "http",
      "url": "http://127.0.0.1:8420/mcp",
      "headers": { "Authorization": "Bearer <this install's token>" }
    }

Until 2026-09-19 this wrote a stdio `contextpulse-sight` entry pointing at
`contextpulse-sight-mcp`. That was two things wrong at once: it named a
per-package server that the unified endpoint replaced (each stdio server
re-loads the whisper and OCR models in its own process), and it predated the
bearer token, so a client configured by --setup could not authenticate. The
stale entry is removed when found.
"""

import json
import os
import sys
import time
from pathlib import Path

from contextpulse_core import mcp_auth


def _claude_desktop_config_path() -> Path:
    """Claude Desktop's config, which is not in the same place on every OS."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"

# Every config path MUST be user-scoped -- under the user's home directory,
# absolute, and never derived from the current working directory. This file
# writes a live bearer token, and Cursor's path used to be
# `Path.cwd() / ".cursor" / "mcp.json"`: running `contextpulse --setup` from
# the ContextPulse checkout dropped the token into the working tree of a
# public AGPL repo, where the next `git add -A` would stage it.
# _is_user_scoped() below enforces the invariant rather than trusting this
# table to stay correct.
#
#   auto=False  -> configured only on explicit request, never by setup_all().
#                  Claude Desktop's entry shells out to `npx mcp-remote`, so
#                  writing it unasked would hand a user a config that fails
#                  unless Node is installed.
_CLIENTS = {
    "claude-code": {
        "paths": [Path.home() / ".claude.json"],
        "key": "mcpServers",
        "description": "Claude Code (global)",
        "auto": True,
    },
    "cursor": {
        # Cursor's global config, per its own docs: "Create ~/.cursor/mcp.json
        # in your home directory for tools available everywhere." The
        # project-level .cursor/mcp.json is deliberately NOT used.
        "paths": [Path.home() / ".cursor" / "mcp.json"],
        "key": "mcpServers",
        "description": "Cursor (global)",
        "auto": True,
    },
    "gemini": {
        "paths": [Path.home() / ".gemini" / "settings.json"],
        "key": "mcpServers",
        "description": "Gemini CLI (global)",
        "auto": True,
    },
    "claude-desktop": {
        "paths": [_claude_desktop_config_path()],
        "key": "mcpServers",
        "description": "Claude Desktop (via npx mcp-remote)",
        "auto": False,
    },
}

SERVER_NAME = mcp_auth.SERVER_NAME  # "contextpulse"

# The names `--setup <client>` accepts. Exported so callers dispatch on the
# same list this module implements, instead of keeping their own copy.
KNOWN_CLIENTS = tuple(_CLIENTS)

# Server names THIS tool wrote in earlier builds, removed on sight so a client
# does not end up with two ContextPulse servers fighting over the same tool
# names. Deliberately only the name we wrote: contextpulse-memory and
# contextpulse-project entries can only exist because a user made them by
# hand, and deleting a user's own config is not this function's business.
_LEGACY_SERVER_NAMES = ("contextpulse-sight",)

BACKUP_SUFFIX = ".contextpulse-bak"


def _under(path: Path, parent: Path) -> bool:
    """Is `path` inside `parent`? Compared as case-insensitively as the disk."""
    return str(path).lower().startswith(str(parent).lower().rstrip(os.sep) + os.sep)


def _is_user_scoped(path: Path) -> bool:
    """Refuse any config path that is relative, or that lands in the cwd.

    The invariant that stops a live bearer token being written into whatever
    directory the command happened to be run from. Checked on every path
    before it is opened, so a future edit to _CLIENTS cannot quietly
    reintroduce a cwd-relative location.

    The one exception is running FROM the home directory, where every
    legitimate target (~/.claude.json, ~/.cursor/mcp.json) is trivially
    "under the cwd" -- there the rule becomes "must be under home", which is
    the same invariant stated the other way round.
    """
    if not path.is_absolute():
        return False
    try:
        resolved = path.resolve()
        cwd = Path.cwd().resolve()
        home = Path.home().resolve()
    except OSError:
        return False
    if cwd == home:
        return _under(resolved, home)
    return not _under(resolved, cwd)


def _write_durably(path: Path, data: bytes, restrict: bool = False) -> None:
    """Write `data` to a fresh `path` and force it to the platter.

    `write_bytes()` closes the handle, which hands the bytes to the OS cache;
    it does NOT push them to disk. For the temp file of an atomic replace that
    is the difference between surviving a process kill and surviving a power
    cut: without the fsync, the rename can land while the contents have not,
    leaving the target present, renamed and empty -- the end state the atomic
    write exists to prevent, with the original already gone.

    `restrict=True` applies user-only permissions while the file is still
    EMPTY, before any bytes are written. That is the ordering
    `mcp_auth.load_or_create_token` uses for the token file; written the other
    way round, a copy of a credential file exists on disk under whatever
    permissions it inherited, however briefly.

    The directory entry itself is not fsynced: there is no portable handle to
    a directory on Windows, and the backup is what covers a lost rename.
    """
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    if restrict:
        mcp_auth.restrict_to_user(path)
    with open(path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _write_config_atomically(path: Path, payload: str) -> None:
    """Replace `path` with `payload`, keeping one timestamped backup.

    ~/.claude.json is Claude Code's entire user state -- every project entry,
    its history, and OAuth material. A bare write_text() truncates it first,
    so a kill or a full disk between truncate and flush loses all of it with
    nothing to restore from.

    tmp + os.replace() is atomic on both Windows and POSIX as long as both
    names are in the same directory, which is why the temp file is a sibling
    rather than something under %TEMP%. The backup is written with the same
    user-only permissions as the token file: it is a copy of a credential
    file, so it must not be more readable than the original.

    Both writes go through _write_durably, so the bytes are on disk before the
    rename rather than merely in the OS cache.
    """
    backup = path.with_name(f"{path.name}.{time.strftime('%Y%m%dT%H%M%S')}{BACKUP_SUFFIX}")
    if path.exists():
        _write_durably(backup, path.read_bytes(), restrict=True)
        for older in sorted(path.parent.glob(f"{path.name}.*{BACKUP_SUFFIX}"))[:-1]:
            # One generation only -- these are copies of a credential file.
            older.unlink(missing_ok=True)

    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        _write_durably(tmp, payload.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _claude_code_is_running() -> bool:
    """Best-effort: is a `claude` process live right now?

    A session that is already open read its MCP servers when it started, so
    it does not see an entry added now; the user needs a new session.

    This used to warn that a running Claude Code rewrites ~/.claude.json from
    memory and drops the entry. Measured 2026-12-10 against the 2026-12-08
    build, that is not so: an entry written while 14 sessions were open
    survived their next save, because Claude Code re-reads the file under a
    lock before it writes (saveConfigWithLock).
    """
    try:
        import psutil
    except ImportError:
        return False
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if name in ("claude", "claude.exe"):
                return True
    except Exception:
        return False
    return False


def setup_client(
    client_name: str,
    token: str | None = None,
    paths: list[Path] | None = None,
) -> bool:
    """Write the ContextPulse MCP entry into one client's config file.

    Merges: every other server in the file is preserved byte for byte, and
    only the `contextpulse` key is replaced. Returns True on success.

    `paths` exists so tests can target a scratch file; it is not reachable
    from the CLI and does not bypass anything.
    """
    client_name = client_name.lower().strip()
    if client_name not in _CLIENTS:
        print(f"Unknown client: {client_name}")
        print(f"Supported clients: {', '.join(_CLIENTS)}")
        return False

    client = _CLIENTS[client_name]
    if token is None:
        token = mcp_auth.load_or_create_token()
    server_entry = mcp_auth.server_entry(client_name, token=token)

    wrote_any = False
    for config_path in (paths if paths is not None else client["paths"]):
        if not _is_user_scoped(config_path):
            print(f"REFUSING to write {config_path}")
            print(
                "  MCP client configs carry a live access token. They belong in your "
                f"home directory ({Path.home()}), never inside the directory you "
                "happen to be running from."
            )
            return False

        existing: dict = {}
        if config_path.exists():
            try:
                existing = json.loads(config_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as e:
                # Never overwrite a config we could not parse -- it is the
                # user's file and it may hold every other server they use.
                print(f"ERROR: could not parse {config_path}: {e}")
                print("  Left it untouched. Fix the JSON, or add this by hand:")
                print(json.dumps({SERVER_NAME: server_entry}, indent=2))
                return False
            if not isinstance(existing, dict):
                print(f"ERROR: {config_path} is not a JSON object. Left it untouched.")
                return False

        servers = existing.setdefault(client["key"], {})
        removed = [name for name in _LEGACY_SERVER_NAMES if servers.pop(name, None) is not None]
        unchanged = servers.get(SERVER_NAME) == server_entry and not removed
        servers[SERVER_NAME] = server_entry

        if unchanged:
            print(f"Already configured: {client['description']} ({config_path})")
            wrote_any = True
            continue

        config_path.parent.mkdir(parents=True, exist_ok=True)
        _write_config_atomically(config_path, json.dumps(existing, indent=2) + "\n")
        print(f"Configured {client['description']}: {config_path}")
        print(f"  Server: {SERVER_NAME} -> {mcp_auth.endpoint_url()}")
        print("  Auth:   Authorization: Bearer <token>")
        for name in removed:
            print(f"  Removed stale entry: {name}")
        if client_name == "claude-code" and _claude_code_is_running():
            print(
                "  NOTE: Claude Code is running. A session that is already open does\n"
                "  not see this entry. Start a new Claude Code session to use the\n"
                "  ContextPulse recall tools."
            )
        wrote_any = True

    return wrote_any


def setup_all() -> None:
    """Configure every client that is safe to configure unattended."""
    token = mcp_auth.load_or_create_token()
    for name, client in _CLIENTS.items():
        if not client["auto"]:
            continue
        print(f"\n--- {client['description']} ---")
        setup_client(name, token=token)

    print(f"\nAccess token: {mcp_auth.TOKEN_FILE}")
    print("Restart the ContextPulse MCP server, then reconnect the client.")
    skipped = [c["description"] for c in _CLIENTS.values() if not c["auto"]]
    if skipped:
        print(f"Not configured automatically: {', '.join(skipped)}")
        print("  Run:  contextpulse-mcp --print-config claude-desktop")


def print_config(client_name: str | None = None) -> None:
    """Print config snippets without writing anything."""
    token = mcp_auth.load_or_create_token()
    names = [client_name.lower().strip()] if client_name else list(_CLIENTS)
    for name in names:
        if name not in _CLIENTS:
            print(f"Unknown client: {name}")
            print(f"Supported clients: {', '.join(_CLIENTS)}")
            return
        print(f"\n--- {_CLIENTS[name]['description']} ---")
        print(mcp_auth.config_snippet(name, token=token))
    print(f"\n# Access token file: {mcp_auth.TOKEN_FILE}")


def _is_our_entry(entry: object) -> bool:
    """An entry is ours if it points at this install's local endpoint.

    Checked over the whole entry, so it holds for every client shape: `url`
    (Claude Code, Cursor), `httpUrl` (Gemini) and the mcp-remote argument list
    (Claude Desktop). A `contextpulse` entry a user pointed somewhere else is
    theirs, and removing it is not the uninstaller's business.
    """
    return entry is not None and mcp_auth.endpoint_url() in json.dumps(entry)


def remove_client(client_name: str, paths: list[Path] | None = None) -> bool:
    """Remove the ContextPulse MCP entry from one client's config file.

    The uninstaller's half of setup_client: same path check, same atomic
    write and backup, and only our `contextpulse` key goes. Returns True when
    the file no longer holds our entry (including when it never did), False
    when a file could not be read or its path was refused.
    """
    client_name = client_name.lower().strip()
    if client_name not in _CLIENTS:
        print(f"Unknown client: {client_name}")
        return False
    client = _CLIENTS[client_name]

    ok = True
    for config_path in (paths if paths is not None else client["paths"]):
        if not _is_user_scoped(config_path):
            print(f"REFUSING to touch {config_path}: not under your home directory")
            ok = False
            continue
        if not config_path.exists():
            continue
        try:
            existing = json.loads(config_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            print(f"ERROR: could not parse {config_path}: {e}. Left it untouched.")
            ok = False
            continue
        servers = existing.get(client["key"]) if isinstance(existing, dict) else None
        if not isinstance(servers, dict) or not _is_our_entry(servers.get(SERVER_NAME)):
            continue
        del servers[SERVER_NAME]
        _write_config_atomically(config_path, json.dumps(existing, indent=2) + "\n")
        print(f"Removed {SERVER_NAME} from {client['description']}: {config_path}")
    return ok


def main(argv: list[str] | None = None) -> int:
    """``-m contextpulse_sight.setup install|uninstall <client>``, what the installer runs.

    Exit 0 on success, 1 when a config could not be read or written, 2 on a
    usage error. The installer does not check the code, so a failure never
    stops an install; the welcome dialog's "Copy MCP config" stays the fallback.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="contextpulse_sight.setup",
        description="Add or remove the ContextPulse MCP server in one client's config.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd in ("install", "uninstall"):
        sub.add_parser(cmd).add_argument("client", choices=KNOWN_CLIENTS)
    args = parser.parse_args(argv)
    done = setup_client(args.client) if args.cmd == "install" else remove_client(args.client)
    return 0 if done else 1
