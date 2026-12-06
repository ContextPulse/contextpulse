"""The installer registers and removes the Claude Code MCP entry.

Before 2026-12-06 only ``contextpulse --setup`` wrote the ``contextpulse`` entry
into ~/.claude.json. The installer registered the auto-context hook and nothing
else, so a stranger's Claude Code had no recall tools until they pressed "Copy
MCP config" in the welcome dialog and pasted JSON into ~/.claude.json by hand.
``ContextPulseCLI.exe -m contextpulse_sight.setup install claude-code`` is what
the installer now runs, and ``uninstall claude-code`` is what its uninstaller runs.

Every test passes ``paths=`` or replaces the writer. A call without them edits
the real ~/.claude.json.
"""

import json

import pytest
from contextpulse_sight import setup as setup_mod
from contextpulse_sight.setup import BACKUP_SUFFIX, SERVER_NAME, remove_client, setup_client

TOKEN = "test-token-abc"
OURS = {
    "type": "http",
    "url": "http://127.0.0.1:8420/mcp",
    "headers": {"Authorization": f"Bearer {TOKEN}"},
}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class TestRemoveClient:
    def test_removes_our_entry_and_keeps_everything_else(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        cfg.write_text(
            json.dumps(
                {"mcpServers": {SERVER_NAME: OURS, "other": {"command": "x"}}, "projects": {"a": 1}}
            ),
            encoding="utf-8",
        )
        assert remove_client("claude-code", paths=[cfg]) is True
        data = _read(cfg)
        assert SERVER_NAME not in data["mcpServers"]
        assert data["mcpServers"]["other"] == {"command": "x"}
        assert data["projects"] == {"a": 1}

    def test_round_trip_with_setup_client(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
        setup_client("claude-code", token=TOKEN, paths=[cfg])
        assert SERVER_NAME in _read(cfg)["mcpServers"]
        remove_client("claude-code", paths=[cfg])
        assert _read(cfg)["mcpServers"] == {"other": {"command": "x"}}

    def test_an_entry_pointing_somewhere_else_is_left_alone(self, tmp_path):
        """A user's own `contextpulse` entry for another host or port is not ours."""
        cfg = tmp_path / ".claude.json"
        theirs = {"type": "http", "url": "http://10.0.0.5:9000/mcp"}
        cfg.write_text(json.dumps({"mcpServers": {SERVER_NAME: theirs}}), encoding="utf-8")
        before = cfg.read_bytes()
        remove_client("claude-code", paths=[cfg])
        assert cfg.read_bytes() == before

    def test_the_old_file_is_backed_up_before_the_entry_goes(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        cfg.write_text(json.dumps({"mcpServers": {SERVER_NAME: OURS}}), encoding="utf-8")
        before = cfg.read_bytes()
        remove_client("claude-code", paths=[cfg])
        backups = list(tmp_path.glob(f".claude.json.*{BACKUP_SUFFIX}"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == before

    def test_no_entry_means_no_write(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
        before = cfg.read_bytes()
        assert remove_client("claude-code", paths=[cfg]) is True
        assert cfg.read_bytes() == before
        assert not list(tmp_path.glob(f"*{BACKUP_SUFFIX}"))

    def test_no_file_means_nothing_to_do(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        assert remove_client("claude-code", paths=[cfg]) is True
        assert not cfg.exists()

    def test_an_unparseable_file_is_never_rewritten(self, tmp_path):
        cfg = tmp_path / ".claude.json"
        cfg.write_text('{"mcpServers": {"contextpulse": ', encoding="utf-8")
        before = cfg.read_bytes()
        assert remove_client("claude-code", paths=[cfg]) is False
        assert cfg.read_bytes() == before

    def test_a_cwd_relative_path_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cfg = tmp_path / ".claude.json"
        cfg.write_text(json.dumps({"mcpServers": {SERVER_NAME: OURS}}), encoding="utf-8")
        before = cfg.read_bytes()
        assert remove_client("claude-code", paths=[cfg]) is False
        assert cfg.read_bytes() == before

    def test_unknown_client(self):
        assert remove_client("no-such-client") is False


class TestMain:
    """The CLI the installer calls. The writers are replaced, so nothing real is touched."""

    @pytest.fixture
    def calls(self, monkeypatch):
        seen = []
        monkeypatch.setattr(
            setup_mod, "setup_client", lambda name: seen.append(("install", name)) or True
        )
        monkeypatch.setattr(
            setup_mod, "remove_client", lambda name: seen.append(("uninstall", name)) or True
        )
        return seen

    def test_install_registers_the_named_client(self, calls):
        assert setup_mod.main(["install", "claude-code"]) == 0
        assert calls == [("install", "claude-code")]

    def test_uninstall_removes_the_named_client(self, calls):
        assert setup_mod.main(["uninstall", "claude-code"]) == 0
        assert calls == [("uninstall", "claude-code")]

    def test_a_failed_write_exits_non_zero(self, monkeypatch):
        monkeypatch.setattr(setup_mod, "setup_client", lambda name: False)
        assert setup_mod.main(["install", "claude-code"]) == 1

    def test_an_unknown_client_is_refused_before_any_write(self, calls):
        with pytest.raises(SystemExit) as exc:
            setup_mod.main(["install", "no-such-client"])
        assert exc.value.code == 2
        assert calls == []

    def test_a_missing_subcommand_is_refused(self, calls):
        with pytest.raises(SystemExit) as exc:
            setup_mod.main([])
        assert exc.value.code == 2
        assert calls == []
