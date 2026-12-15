# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Jerard Ventures LLC
"""A token captured from the MIDDLE must not survive screen OCR either.

A 1Password service-account token is "ops_" plus base64 of a JSON document.
Notepad wraps it at the window width (56 characters on the 2026-12-09 capture),
and when the first line is scrolled out of view OCR stores the later lines with
no "ops_ey" prefix for any rule to anchor on. On 2026-12-09 activity.db held 108
such lines across 5 records; every one was left raw
(cp-purge-misses-midtoken-1password-capture).

What the captured lines DO carry is the shape of base64-encoded text: decoded at
the right alignment they are printable ASCII (measured 0.95 to 1.00 on the live
lines, OCR misreads included). Base64 of random bytes decodes to about 37%
printable, and ordinary words, paths and identifiers fail to decode as text at
all, so the rule keys on that and nothing narrower.

Every value here is SYNTHETIC. The JSON mirrors the field names of a service-
account token with made-up values; the prefix is assembled at import time so no
committed blob carries a string a secret scanner would flag.
"""

import base64
import json
import random
import string

import pytest
from contextpulse_core.redact import redact_sensitive, redact_with_counts

_rng = random.Random(11)


def _hex(n: int) -> str:
    return "".join(_rng.choice("0123456789abcdef") for _ in range(n))


def _b64url(n: int) -> str:
    return "".join(_rng.choice(string.ascii_letters + string.digits + "-_") for _ in range(n))


_DOC = {
    "signInAddress": "my.example-vault.test",
    "userAuth": {"method": "SRPg-4096", "alg": "PBES2g-HS256", "iterations": 650000, "salt": _b64url(22)},
    "email": "abc123xyz@serviceaccounts.example.test",
    "srpX": _hex(64),
    "muk": {"alg": "A256GCM", "ext": False, "k": _b64url(43), "key_ops": ["encrypt", "decrypt"], "kty": "oct", "kid": "mp"},
    "secretKey": "A3-" + _b64url(6).upper() + "-" + _b64url(6).upper() + "-" + _b64url(5).upper(),
    "throttleSecret": {"seed": _hex(64), "uuid": _b64url(26).upper()},
    "deviceUuid": _b64url(26).lower(),
}
TOKEN = "ops" + "_" + base64.urlsafe_b64encode(json.dumps(_DOC, separators=(",", ":")).encode()).decode().rstrip("=")
WIDTH = 56


def _lines(token: str, width: int = WIDTH) -> list[str]:
    return [token[i : i + width] for i in range(0, len(token), width)]


def _no_token_material_left(out: str, token: str) -> bool:
    flat = out.replace("\n", "").replace("\r", "")
    return not any(token[i : i + 12] in flat for i in range(4, len(token) - 12, 6))


def test_fixture_is_long_enough_to_wrap():
    assert len(TOKEN) > 8 * WIDTH


@pytest.mark.parametrize("skip", [1, 3, 6])
def test_token_lines_without_their_prefix_line_are_redacted(skip):
    """The Notepad case: the ops_ey line is out of view, later lines are not."""
    visible = "\n".join(_lines(TOKEN)[skip:])
    text = f"*Untitled - Notepad\nFile Edit View\n{visible}\nLn 1, Col 1  100%  Windows (CRLF)  UTF-8"
    out = redact_sensitive(text)
    assert _no_token_material_left(out, TOKEN), out[:300]
    assert out.startswith("*Untitled - Notepad\nFile Edit View\n")
    assert out.endswith("Windows (CRLF)  UTF-8")


def test_one_middle_line_alone_is_redacted_and_counted():
    line = _lines(TOKEN)[4]
    out, counts = redact_with_counts(f"pasted {line} here")
    assert line not in out
    assert counts.get("ENCODED_SECRET") == 1
    assert out.startswith("pasted ") and out.endswith(" here")


def test_crlf_line_endings_are_handled():
    visible = "\r\n".join(_lines(TOKEN)[2:])
    out = redact_sensitive(visible)
    assert _no_token_material_left(out, TOKEN)


def test_ocr_misread_inside_a_line_still_redacts_it():
    line = _lines(TOKEN)[5]
    misread = line[:20] + ("0" if line[20] != "0" else "O") + line[21:]
    out = redact_sensitive(misread)
    assert misread not in out


def test_short_last_line_of_a_token_is_redacted():
    """The live capture held a 30-character tail line on its own."""
    tail = TOKEN[-30:]
    out = redact_sensitive(f"x {tail} y")
    assert tail not in out


@pytest.mark.parametrize(
    "benign",
    [
        "C:/Users/someone/Projects/ContextPulse/packages/core/src/contextpulse_core",
        "packages/screen/src/contextpulse_sight/setup.py",
        "0ff1a57e9b0c1d2e3f405162738495a6b7c8d9e0",  # git sha: no capitals
        "ThisIsAVeryLongPascalCaseClassNameForTesting2026",
        "test_redact_encoded_text_one_middle_line_alone_is_redacted_and_counted",
        "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
        "https://github.com/ContextPulse/contextpulse/releases/tag/v0.1.5",
        "SELECT_rowid_FROM_events_WHERE_app_name_LIKE_42",
        "QmYwAPJzv5CZsnA625s3Xf2nemtYgPpHdWEz79ojWnPbdG",  # IPFS-style base58 id
    ],
)
def test_ordinary_long_strings_are_left_alone(benign):
    out, counts = redact_with_counts(f"see {benign} now")
    assert "ENCODED_SECRET" not in counts, benign
    assert benign in out


def test_base64_of_random_bytes_is_left_alone():
    """A binary blob (hash, nonce, image chunk) is not text and is not this rule's job."""
    raw = bytes(random.Random(5).randrange(256) for _ in range(60))
    blob = base64.b64encode(raw).decode()
    _, counts = redact_with_counts(f"digest {blob}")
    assert "ENCODED_SECRET" not in counts


@pytest.mark.parametrize("seed", range(10))
def test_middle_of_a_random_alphanumeric_token_is_not_caught(seed):
    """Pins the limit CHANGELOG 0.1.6 states: a piece of a random-character
    token (many API key bodies) seen without its prefix is stored as read.
    If a rule ever starts catching these, this test fails and the CHANGELOG
    sentence must change with it."""
    rng = random.Random(seed)
    alphabet = string.ascii_letters + string.digits
    piece = "Q7" + "".join(rng.choice(alphabet) for _ in range(38))
    out, counts = redact_with_counts(f"wrapped line {piece} end")
    assert piece in out
    assert "[REDACTED:" not in out, counts


def test_startup_sweep_rewrites_a_stored_line_on_a_store_marked_v4(tmp_path):
    """Installs already swept by v4 hold these lines raw; the marker must move."""
    import sqlite3
    import time

    from contextpulse_core import purge
    from contextpulse_core.spine import EventBus
    from contextpulse_sight.activity import ActivityDB

    assert purge.MIGRATION_NAME != "secret-redaction-v4"
    line = _lines(TOKEN)[3]
    db_path = tmp_path / "activity.db"
    ActivityDB(db_path=db_path).close()
    EventBus(db_path).close()
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT INTO clipboard (timestamp, text) VALUES (?, ?)", (time.time(), f"note {line}"))
    conn.execute("INSERT INTO clipboard (timestamp, text) VALUES (?, ?)", (time.time(), "note ordinary text"))
    conn.execute(purge._MIGRATIONS_DDL)
    conn.execute(
        "INSERT INTO cp_migrations (name, applied_at, rows_affected) VALUES (?, ?, 0)",
        ("secret-redaction-v4", time.time()),
    )
    conn.commit()
    conn.close()

    counts = purge.ensure_migrated(db_path)
    assert counts.get("ENCODED_SECRET") == 1

    conn = sqlite3.connect(str(db_path))
    texts = [r[0] for r in conn.execute("SELECT text FROM clipboard ORDER BY id")]
    conn.close()
    assert texts == ["note [REDACTED:ENCODED_SECRET]", "note ordinary text"]


def test_redacting_twice_is_stable():
    once = redact_sensitive("\n".join(_lines(TOKEN)[3:]))
    assert redact_sensitive(once) == once


def _glued(lines: list[str], seam: str) -> str:
    """OCR joined wrapped lines into one run; at each seam it dropped or added a character."""
    out = lines[0]
    for line in lines[1:]:
        out = out[:-1] + line if seam == "drop" else out + "x" + line
    return out


@pytest.mark.parametrize("seam", ["drop", "add"])
def test_glued_lines_with_a_shifted_seam_are_redacted(seam):
    """Measured 2026-12-11: 143 surviving runs of 32-176 characters, no whole-run alignment was text."""
    run = _glued(_lines(TOKEN)[2:5], seam)
    assert len(run) > 150
    out, counts = redact_with_counts(f"*Untitled - Notepad\n{run}\nLn 1, Col 1")
    assert counts.get("ENCODED_SECRET") == 1
    assert _no_token_material_left(out, TOKEN), out[:200]


@pytest.mark.parametrize(
    "benign",
    [
        "".join(["ThisIsAVeryLongPascalCaseClassNameForTesting2026"] * 4),
        "QmYwAPJzv5CZsnA625s3Xf2nemtYgPpHdWEz79ojWnPbdG" * 3,
        "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789" * 4,
    ],
)
def test_long_ordinary_runs_are_left_alone_by_the_window_rule(benign):
    out, counts = redact_with_counts(f"see {benign} now")
    assert "ENCODED_SECRET" not in counts, benign[:40]
    assert benign in out


def test_long_base64_of_random_bytes_is_left_alone_by_the_window_rule():
    raw = bytes(random.Random(7).randrange(256) for _ in range(3000))
    blob = base64.b64encode(raw).decode().rstrip("=")
    _, counts = redact_with_counts(f"chunk {blob}")
    assert "ENCODED_SECRET" not in counts
