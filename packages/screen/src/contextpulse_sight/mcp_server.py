# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Jerard Ventures LLC

"""MCP stdio server exposing screenshot tools to Claude Code.

Tools:
  get_screenshot       — capture current screen (active, all, specific monitor, or region)
  get_recent           — last N frames from rolling buffer
  get_screen_text      — OCR the current screen (full-res, on-demand)
  get_buffer_status    — check daemon/buffer health + token cost estimates
  get_activity_summary — app usage distribution over last N hours
  search_history       — full-text search across window titles and OCR text
  get_context_at       — retrieve frame + metadata from N minutes ago
  get_agent_stats      — MCP client usage statistics
"""

import functools
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import mss as mss_lib
from contextpulse_core.license import get_license_tier, has_pro_access
from contextpulse_core.spine import EventBus
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp import Image as MCPImage
from PIL import Image

from contextpulse_sight import capture
from contextpulse_sight.activity import ActivityDB
from contextpulse_sight.buffer import (
    RollingBuffer,
    estimate_image_tokens,
    estimate_text_tokens,
    parse_frame_path,
)
from contextpulse_sight.classifier import classify_and_extract
from contextpulse_sight.config import FILE_LATEST, OUTPUT_DIR
from contextpulse_sight.privacy import (
    get_foreground_process_name,
    get_foreground_window_title,
    is_blocked,
    is_record_blocked,
    is_title_blocked,
)
from contextpulse_sight.redact import redact_sensitive

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("contextpulse.sight.mcp")

mcp_app = FastMCP("ContextPulse Sight")

# Shared instances (reads data written by the daemon)
_buffer = RollingBuffer()
_activity_db = ActivityDB()
_event_bus: EventBus | None = None


_migration_done = False


def _ensure_secret_migration() -> None:
    """Sweep pre-redaction rows before this process serves anything.

    The daemon runs the same sweep at startup, but the MCP server can be a
    SEPARATE PROCESS and can be the one that starts first -- and it is the one
    with the search tools, which is where the count oracle lives. The marker
    lives in a table inside activity.db, so both processes checking is safe and
    only one does the work.

    Guarded by a process-local flag as well, purely to avoid re-opening the
    database on every tool call; correctness comes from the marker, not this.

    Backgrounded for the same reason as the daemon's: it is a full-table scan,
    and a tool call must not block on one. The search paths redact
    independently, so a sweep still in flight costs nothing.
    """
    global _migration_done
    if _migration_done:
        return
    _migration_done = True
    try:
        from contextpulse_core.daemon import start_secret_migration

        start_secret_migration()
    except Exception:
        # Never let a cleanup stop the server from answering. The search paths
        # redact independently, so a failed sweep degrades to the previous
        # behaviour rather than opening a hole.
        logger.warning("secret migration skipped at MCP startup", exc_info=True)


def _get_event_bus() -> EventBus:
    """Lazy-init EventBus (reads the same activity.db as the daemon)."""
    global _event_bus
    if _event_bus is None:
        _ensure_secret_migration()
        _event_bus = EventBus(_activity_db.db_path)
    return _event_bus


def _redact(value: Any) -> str:
    """Scrub secrets from any stored text on its way out of an MCP tool.

    Second layer, not the primary one -- ClipboardMonitor and OCRWorker redact
    before writing. This exists because rows written before that fix are still
    on disk, and because a store is not the only thing that can put text in
    front of a model: everything read back out of activity.db goes through
    here so a future reader of a new column cannot forget.

    Redact BEFORE truncating a preview, never after: every pattern has a
    minimum length, so a token a [:200] slice cuts in half matches nothing and
    its leading half would be echoed verbatim.
    """
    if not value:
        return ""
    return redact_sensitive(str(value))


def _track_call(func):
    """Decorator to log MCP tool calls for agent awareness tracking."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        _activity_db.record_mcp_call(tool_name=func.__name__)
        return func(*args, **kwargs)
    return wrapper


def _require_pro(func):
    """Decorator that gates a tool behind a Pro license (or active trial).

    Allows access if (see ``contextpulse_core.license.has_pro_access``):
    - User has a valid pro-tier license, not past its expiry grace period
      (a starter-tier license does not unlock Pro tools), OR
    - User is within their 30-day trial period (``TRIAL_DAYS``)
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        if has_pro_access():
            return func(*args, **kwargs)
        tier = get_license_tier()
        return (
            f"This tool requires a ContextPulse Pro license. "
            f"Current tier: {'free' if not tier else tier}. "
            f"Upgrade at https://contextpulse.ai/pricing"
        )
    return wrapper


@mcp_app.tool()
@_track_call
def get_monitor_summary() -> str:
    """Get a lightweight text summary of what's on each monitor RIGHT NOW.

    Returns per-monitor metadata: app name, window title, and how recently
    the content changed. Costs ~50-100 tokens (vs ~1,200+ for an image).

    Call this FIRST to decide which monitor to screenshot, or whether you
    need a screenshot at all. Then call get_screenshot(monitor_index=N)
    for the specific monitor you need.
    """
    # Get live info from each physical monitor
    with mss_lib.mss() as sct:
        physical = sct.monitors[1:]

    # Get cursor position to mark active monitor
    try:
        cx, cy = capture._get_cursor_pos()
    except Exception:
        cx, cy = 0, 0

    # Get latest activity per monitor from DB
    monitor_states = _activity_db.get_monitor_states()
    state_map = {s["monitor_index"]: s for s in monitor_states}

    # Get current foreground window info
    fg_title = get_foreground_window_title()
    fg_app = get_foreground_process_name()

    lines = [f"=== Monitor Summary ({len(physical)} monitors) ===\n"]

    for i, mon in enumerate(physical):
        w, h = mon["width"], mon["height"]
        # Check if cursor is on this monitor
        is_active = (
            mon["left"] <= cx < mon["left"] + mon["width"]
            and mon["top"] <= cy < mon["top"] + mon["height"]
        )
        marker = " [ACTIVE]" if is_active else ""

        state = state_map.get(i, {})
        app = state.get("app_name", "unknown")
        title = state.get("window_title", "unknown")
        diff = state.get("diff_score", 0.0)
        ts = state.get("timestamp", 0)

        # Override with live foreground info for the active monitor
        if is_active:
            app = fg_app or app
            title = fg_title or title

        # Privacy check AFTER override so blocked foreground windows are
        # caught, and BEFORE redaction -- redacting first could rewrite the
        # very substring a blocklist pattern matches on.
        if is_title_blocked(title):
            title = "[BLOCKED]"
            app = "[BLOCKED]"
        else:
            app = _redact(app)
            title = _redact(title)

        # Calculate staleness
        if ts:
            age = time.time() - ts
            if age < 10:
                freshness = "just now"
            elif age < 60:
                freshness = f"{age:.0f}s ago"
            elif age < 3600:
                freshness = f"{age / 60:.0f}m ago"
            else:
                freshness = f"{age / 3600:.1f}h ago"
        else:
            freshness = "no data"

        # Estimate change level
        if diff >= 50:
            change = "major change"
        elif diff >= 10:
            change = "some change"
        elif diff >= 1:
            change = "minor change"
        else:
            change = "static"

        lines.append(f"Monitor {i}{marker}: {w}x{h}")
        lines.append(f"  App: {app}")
        lines.append(f"  Title: {title[:80]}")
        lines.append(f"  Last change: {freshness} ({change}, diff={diff:.1f}%)")
        lines.append("")

    lines.append(
        "Tip: Use get_screenshot(mode='monitor', monitor_index=N) to capture a specific monitor, "
        "or get_screenshot(mode='smart') to only get monitors with recent changes."
    )
    return "\n".join(lines)


# --- Pre-compressed frame cache for fast retrieval ---
_jpeg_cache: dict[int, tuple[bytes, float]] = {}  # monitor_index -> (jpeg_bytes, timestamp)
_jpeg_cache_lock = threading.Lock()
_CACHE_MAX_AGE = 2.0  # seconds — serve from in-memory cache if fresher than this
_BUFFER_MAX_AGE = 5.0  # seconds — serve from buffer file if fresher than this


def _cache_get(monitor_index: int) -> bytes | None:
    """Return cached JPEG bytes if fresh, else None. Thread-safe."""
    with _jpeg_cache_lock:
        cached = _jpeg_cache.get(monitor_index)
        if cached and (time.time() - cached[1]) < _CACHE_MAX_AGE:
            return cached[0]
    return None


def _cache_put(monitor_index: int, jpeg_bytes: bytes) -> None:
    """Store JPEG bytes in cache. Thread-safe."""
    with _jpeg_cache_lock:
        _jpeg_cache[monitor_index] = (jpeg_bytes, time.time())


def _read_buffer_frame(monitor_index: int) -> bytes | None:
    """Read the latest buffer frame for a monitor if it's fresh enough.

    Returns JPEG bytes if a buffer frame exists and is < _BUFFER_MAX_AGE old,
    otherwise None. This avoids re-capturing when the daemon has already
    written a recent frame to disk.
    """
    latest = _buffer.get_latest_for_monitor(monitor_index)
    if latest is None:
        return None
    parsed = parse_frame_path(latest)
    if parsed is None:
        return None
    frame_age = time.time() - (parsed[0] / 1000.0)
    if frame_age > _BUFFER_MAX_AGE:
        return None
    try:
        return latest.read_bytes()
    except OSError:
        return None


def _get_cached_or_capture(monitor_index: int | None = None) -> tuple[int, bytes]:
    """Return JPEG bytes using the fastest available source.

    Priority: in-memory cache (0ms) > buffer file (~1ms) > live capture (~170ms).
    If monitor_index is None, captures the active monitor.
    Returns (monitor_index, jpeg_bytes).
    """
    if monitor_index is not None:
        # 1. In-memory cache
        cached = _cache_get(monitor_index)
        if cached is not None:
            logger.info("get_screenshot: serving monitor %d from memory cache", monitor_index)
            return monitor_index, cached
        # 2. Buffer file
        buf_bytes = _read_buffer_frame(monitor_index)
        if buf_bytes is not None:
            logger.info("get_screenshot: serving monitor %d from buffer file", monitor_index)
            _cache_put(monitor_index, buf_bytes)
            return monitor_index, buf_bytes
        # 3. Live capture
        img = capture.capture_single_monitor(monitor_index)
        jpeg_bytes = capture.capture_to_bytes(img, "JPEG")
        _cache_put(monitor_index, jpeg_bytes)
        return monitor_index, jpeg_bytes

    # Active monitor — need to determine which monitor first
    # Check buffer for all monitors and find the freshest
    idx, img = capture.capture_active_monitor()

    # 1. In-memory cache
    cached = _cache_get(idx)
    if cached is not None:
        logger.info("get_screenshot: serving monitor %d from memory cache", idx)
        return idx, cached
    # 2. Buffer file
    buf_bytes = _read_buffer_frame(idx)
    if buf_bytes is not None:
        logger.info("get_screenshot: serving monitor %d from buffer file", idx)
        _cache_put(idx, buf_bytes)
        return idx, buf_bytes
    # 3. Already captured above, encode it
    jpeg_bytes = capture.capture_to_bytes(img, "JPEG")
    capture.save_image(img, FILE_LATEST, fmt="JPEG")
    _cache_put(idx, jpeg_bytes)
    return idx, jpeg_bytes


@mcp_app.tool()
@_track_call
def get_screenshot(mode: str = "active", monitor_index: int | None = None) -> Any:
    """Capture the current screen and return as an image.

    Args:
        mode: "active" (monitor with cursor — default),
              "all" (all monitors as separate images),
              "smart" (only monitors that changed recently — saves tokens),
              "monitor" (specific monitor by index),
              "region" (800x600 around cursor).
        monitor_index: Which monitor to capture (0-based). Only used with mode="monitor".

    Returns the screenshot as an inline image that Claude can see directly.
    When mode="all" or "smart", returns a list of images (one per monitor).

    Tip: Call get_monitor_summary() first to see what's on each monitor
    before deciding which to capture. This avoids wasting tokens on
    unchanged or uninteresting monitors.
    """
    if is_blocked():
        return "Capture blocked: active window matches privacy blocklist."

    valid_modes = {"active", "all", "monitor", "region", "smart"}
    if mode not in valid_modes:
        return f"Invalid mode '{mode}'. Must be one of: {', '.join(sorted(valid_modes))}"

    if mode == "smart":
        # Only return monitors with meaningful recent changes
        monitors = capture.capture_all_monitors()
        monitor_states = _activity_db.get_monitor_states()
        state_map = {s["monitor_index"]: s for s in monitor_states}

        results = []
        skipped = []
        for idx, img in monitors:
            state = state_map.get(idx, {})
            diff = state.get("diff_score", 100.0)  # unknown = include
            title = _redact(state.get("window_title", ""))
            app = _redact(state.get("app_name", ""))

            if diff < 1.0 and state.get("timestamp", 0):
                # Static monitor — return text summary only
                skipped.append(f"Monitor {idx}: {app} — {title[:60]} (unchanged, diff={diff:.1f}%)")
                continue

            # Changed monitor — return image
            jpeg_bytes = capture.capture_to_bytes(img, "JPEG")
            _cache_put(idx, jpeg_bytes)
            logger.info("get_screenshot(smart): monitor %d %dx%d (diff=%.1f%%)", idx, img.width, img.height, diff)
            results.append(f"--- Monitor {idx}: {app} — {title[:60]} (diff={diff:.1f}%) ---")
            results.append(MCPImage(data=jpeg_bytes, format="jpeg"))

        if not results:
            # No monitors had meaningful changes
            if skipped:
                return (
                    "All monitors are static (no recent changes):\n"
                    + "\n".join(skipped)
                    + "\n\nUse mode='all' to force capture."
                )
            return "All monitors are static (no recent changes). Use mode='all' to force capture."

        if skipped:
            results.insert(0, "Unchanged monitors (text only):\n" + "\n".join(skipped) + "\n")

        return results

    if mode == "all":
        monitors = capture.capture_all_monitors()
        results = []
        for idx, img in monitors:
            jpeg_bytes = capture.capture_to_bytes(img, "JPEG")
            _cache_put(idx, jpeg_bytes)
            capture.save_image(img, OUTPUT_DIR / f"screen_monitor_{idx}.png")
            logger.info("get_screenshot(all): monitor %d %dx%d", idx, img.width, img.height)
            results.append(f"--- Monitor {idx} ---")
            results.append(MCPImage(data=jpeg_bytes, format="jpeg"))
        return results

    if mode == "monitor":
        idx = monitor_index if monitor_index is not None else 0
        idx, jpeg_bytes = _get_cached_or_capture(idx)
        logger.info("get_screenshot(monitor=%d)", idx)
        return MCPImage(data=jpeg_bytes, format="jpeg")

    if mode == "region":
        img = capture.capture_region()
        logger.info("get_screenshot(region): %dx%d", img.width, img.height)
        return MCPImage(data=capture.capture_to_bytes(img, "JPEG"), format="jpeg")

    # Default: active monitor (with cache)
    idx, jpeg_bytes = _get_cached_or_capture(None)
    logger.info("get_screenshot(active): monitor %d", idx)
    return MCPImage(data=jpeg_bytes, format="jpeg")


@mcp_app.tool()
@_track_call
def get_recent(count: int = 3, seconds: int = 60, min_diff: float = 0.0) -> list:
    """Get recent screenshots from the rolling buffer.

    The daemon auto-captures every few seconds. This returns the most recent
    frames from the buffer (up to `count` frames from the last `seconds` seconds).

    Args:
        count: Max number of frames to return (default 3).
        seconds: Look back this many seconds (default 60).
        min_diff: Minimum visual diff score (0-100) to include. Use to filter
                  out minor changes. E.g. min_diff=50 returns only frames where
                  the screen changed significantly (app switch, new page).

    Returns images inline so Claude can see them directly.
    """
    count = max(1, min(count, 50))
    seconds = max(1, min(seconds, 86400))
    min_diff = max(0.0, min(min_diff, 100.0))

    frames = _buffer.get_recent(seconds)
    if not frames:
        return []

    # Filter by diff score if requested — look up from activity DB
    if min_diff > 0:
        filtered = []
        for f in frames:
            parsed = parse_frame_path(f)
            if parsed:
                # Search activity DB for this frame's diff score
                results = _activity_db.search_by_frame(str(f))
                if results and results.get("diff_score", 0) >= min_diff:
                    filtered.append(f)
                elif not results:
                    filtered.append(f)  # no record, include by default
        frames = filtered

    frames = frames[-count:]

    results = []
    for frame_path in frames:
        parsed = parse_frame_path(frame_path)
        monitor_label = f"m{parsed[1]}" if parsed else "m?"
        img = Image.open(frame_path)
        results.append(f"[{monitor_label}]")
        results.append(MCPImage(data=capture.capture_to_bytes(img, "JPEG"), format="jpeg"))

    return results


@mcp_app.tool()
@_track_call
def get_screen_text() -> str:
    """OCR the current screen at full resolution and return extracted text.

    This captures at native resolution (e.g. 3840x2160) for OCR quality,
    then runs OCR. Much cheaper in tokens than sending an image (~200-700
    tokens for text vs ~1,229 for an image).

    Use this when you think the screen contains mostly text (code, terminal,
    docs, chat). Use get_screenshot() for visual content (diagrams, UIs, etc).
    """
    if is_blocked():
        return "Capture blocked: active window matches privacy blocklist."

    with mss_lib.mss() as sct:
        _, mon = capture.find_monitor_at_cursor(sct)
        sct_img = sct.grab(mon)
        img = capture.mss_to_pil(sct_img)

    logger.info("get_screen_text: captured %dx%d for OCR", img.width, img.height)

    result = classify_and_extract(img)

    if result["type"] == "text" and result["text"]:
        # This is a LIVE capture, so it never passed through the OCR worker
        # where redact_ocr_text is honoured -- a user with redaction enabled
        # got it at write time and not through this tool, which returns
        # whatever is on screen right now, password manager included
        # (review S6). Gated on the same setting so the two paths agree.
        from contextpulse_core.config import get as cfg_get

        text = result["text"]
        if cfg_get("redact_ocr_text", True):
            text = _redact(text)
        return (
            f"[OCR: {result['lines']} lines, {result['chars']} chars, "
            f"confidence={result['confidence']:.2f}, time={result['ocr_time']:.1f}s]\n\n"
            f"{text}"
        )
    else:
        return (
            f"Screen appears to be mostly visual (OCR found only {result['chars']} chars "
            f"with {result['confidence']:.2f} confidence). "
            f"Use get_screenshot() instead to see the screen as an image."
        )


@mcp_app.tool()
@_track_call
def get_buffer_status() -> str:
    """Check the status of the rolling screenshot buffer.

    Returns frame count, age range, and buffer directory info.
    Useful for verifying the daemon is running and capturing.
    """
    count = _buffer.frame_count()
    frames = _buffer.list_frames()

    if not frames:
        return "Buffer is empty. Is the ContextPulse Sight daemon running?"

    oldest_parsed = parse_frame_path(frames[0])
    newest_parsed = parse_frame_path(frames[-1])
    if not oldest_parsed or not newest_parsed:
        return f"Buffer: {count} frames (could not parse timestamps)"

    oldest_ts = oldest_parsed[0] / 1000.0
    newest_ts = newest_parsed[0] / 1000.0
    age = time.time() - newest_ts

    # Count unique monitors and estimate token costs
    monitor_indices = set()
    total_image_tokens = 0
    total_text_tokens = 0
    text_frames = 0
    image_frames = 0
    for f in frames:
        parsed = parse_frame_path(f)
        if parsed:
            monitor_indices.add(parsed[1])
        txt_path = f.with_suffix(".txt") if f.suffix == ".jpg" else f
        if f.suffix == ".jpg":
            image_frames += 1
            try:
                img = Image.open(f)
                total_image_tokens += estimate_image_tokens(img.width, img.height)
            except Exception:
                pass
        if txt_path.exists():
            try:
                import json
                meta = json.loads(txt_path.read_text(encoding="utf-8"))
                text = meta.get("text", "")
                if text:
                    text_frames += 1
                    total_text_tokens += estimate_text_tokens(text)
            except Exception:
                pass

    lines = [
        f"Buffer: {count} frames across {len(monitor_indices)} monitor(s)",
        f"Monitors: {sorted(monitor_indices)}",
        f"Span: {newest_ts - oldest_ts:.0f}s of history",
        f"Latest frame: {age:.0f}s ago",
    ]

    if image_frames:
        avg_img = total_image_tokens // image_frames
        lines.append(f"Token cost (images): ~{total_image_tokens:,} total, ~{avg_img:,} avg/frame")
    if text_frames:
        avg_txt = total_text_tokens // text_frames
        lines.append(f"Token cost (text):   ~{total_text_tokens:,} total, ~{avg_txt:,} avg/frame")
    if image_frames and text_frames:
        savings = (1 - total_text_tokens / max(1, total_image_tokens)) * 100
        lines.append(f"Text vs image savings: {savings:.0f}% fewer tokens using text")

    lines.append(f"Directory: {OUTPUT_DIR / 'buffer'}")
    return "\n".join(lines)


@mcp_app.tool()
@_track_call
def get_activity_summary(hours: float = 8.0) -> str:
    """Summarize which apps and websites were used over the last N hours.

    Returns app usage time distribution, most visited window titles,
    and total capture count. Useful for understanding daily patterns
    and recommending automations.

    Args:
        hours: How many hours back to look (default 8).
    """
    hours = max(0.1, min(hours, 168.0))  # cap at 1 week
    summary = _activity_db.get_summary(hours)
    if not summary["total_captures"]:
        return f"No activity recorded in the last {hours:.0f} hours."

    lines = [f"=== Activity Summary (last {hours:.0f}h) ===\n"]
    lines.append(f"Total captures: {summary['total_captures']}")

    start, end = summary["time_range"]
    lines.append(
        f"Time range: {datetime.fromtimestamp(start).strftime('%H:%M')} - "
        f"{datetime.fromtimestamp(end).strftime('%H:%M')}\n"
    )

    if summary["apps"]:
        lines.append("Apps (by frequency):")
        for app, count in list(summary["apps"].items())[:15]:
            pct = count / summary["total_captures"] * 100
            lines.append(f"  {_redact(app)}: {count} captures ({pct:.0f}%)")

    if summary["titles"]:
        lines.append("\nRecent window titles:")
        for title in summary["titles"][:10]:
            if is_title_blocked(title):
                lines.append("  - [BLOCKED — matches privacy blocklist]")
            else:
                lines.append(f"  - {_redact(title)[:80]}")

    return "\n".join(lines)


@mcp_app.tool()
@_track_call
def search_history(query: str, minutes_ago: int = 60, sources: str = "all") -> str:
    """Search what was on screen, copied, dictated or corrected.

    Finds when specific content appeared: window titles and on-screen (OCR)
    text, clipboard copies, voice dictations and typing corrections. Every
    source is matched on its REDACTED text and filtered by the privacy
    blocklist. Useful for finding errors, pages, conversations, or something
    the user said or copied earlier.

    Args:
        query: Search terms.
        minutes_ago: How far back to search (default 60 minutes, at most 1 week).
        sources: "all" (default), or a comma list of screen, clipboard, voice, touch.
    """
    minutes_ago = max(1, min(minutes_ago, 10080))  # cap at 1 week
    if not query or not query.strip():
        return "Search query cannot be empty."
    wanted = {s.strip().lower() for s in (sources or "all").split(",") if s.strip()}
    if not wanted or "all" in wanted:
        wanted = set(_SEARCH_SOURCES)
    unknown = wanted - set(_SEARCH_SOURCES)
    if unknown:
        return (
            f"Unknown source(s): {', '.join(sorted(unknown))}. "
            f"Use all, or any of: {', '.join(_SEARCH_SOURCES)}."
        )
    sections: list[str] = []
    if "screen" in wanted:
        sections.extend(_search_screen(query, minutes_ago))
    if "clipboard" in wanted:
        sections.extend(_search_clipboard_section(query, minutes_ago))
    kinds = tuple(k for k in ("voice", "touch") if k in wanted)
    if kinds:
        sections.extend(_search_events_section(query, minutes_ago, kinds))
    if not sections:
        return f"No results for '{query}' in the last {minutes_ago} minutes."
    return "\n".join(sections)


_SEARCH_SOURCES = ("screen", "clipboard", "voice", "touch")


def _search_screen(query: str, minutes_ago: int) -> list[str]:
    results = _activity_db.search(query, minutes_ago)
    if not results:
        return []

    # Filter out results from blocked windows
    filtered = [r for r in results if not is_record_blocked(r)]
    skipped = len(results) - len(filtered)

    lines = [f"=== Search: '{query}' ({len(filtered)} results) ===\n"]
    if skipped:
        lines.append(f"({skipped} result(s) hidden — matched privacy blocklist)\n")
    for r in filtered:
        ts_str = datetime.fromtimestamp(r["timestamp"]).strftime("%H:%M:%S")
        lines.append(f"[{ts_str}] {_redact(r['app_name'])} — {_redact(r['window_title'])[:80]}")
        if r.get("ocr_text"):
            snippet = _redact(r["ocr_text"])[:200].replace("\n", " ")
            lines.append(f"  OCR: {snippet}...")
        lines.append(f"  Monitor: {r['monitor_index']}, Frame: {r.get('frame_path', 'N/A')}")
        lines.append("")

    return lines


def _search_clipboard_section(query: str, minutes_ago: int) -> list[str]:
    results = [e for e in _activity_db.search_clipboard(query, minutes_ago)
               if not is_title_blocked(e.get("text") or "")]
    if not results:
        return []
    lines = [f"=== Clipboard: '{query}' ({len(results)} results) ===\n"]
    for e in results:
        ts_str = datetime.fromtimestamp(e["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
        text = _redact(e["text"])
        preview = text[:200].replace("\n", " ")
        lines.append(f"[{ts_str}] copied: {preview}{'...' if len(text) > 200 else ''}")
    lines.append("")
    return lines


def _search_events_section(query: str, minutes_ago: int, kinds: tuple[str, ...]) -> list[str]:
    rows = [
        r for r in _activity_db.search_event_text(query, minutes_ago, kinds)
        if not is_record_blocked(r) and not is_title_blocked(r["text"])
    ]
    if not rows:
        return []
    lines = [f"=== Voice and corrections: '{query}' ({len(rows)} results) ===\n"]
    for r in rows:
        ts_str = datetime.fromtimestamp(r["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
        where = f" in {_redact(r['app_name'])}" if r.get("app_name") else ""
        text = _redact(r["text"])
        preview = text[:200].replace("\n", " ")
        lines.append(f"[{ts_str}] {r['kind']}{where}: {preview}{'...' if len(text) > 200 else ''}")
    lines.append("")
    return lines


@mcp_app.tool()
@_track_call
def get_context_at(minutes_ago: float = 5.0) -> list:
    """Get the frame + window title + OCR text from approximately N minutes ago.

    Useful when Claude needs to reference what was on screen earlier,
    like an error message that scrolled away.

    Args:
        minutes_ago: How many minutes ago to look (default 5).

    Returns the frame as an image with metadata text.
    """
    minutes_ago = max(0.1, min(minutes_ago, 10080.0))  # cap at 1 week
    record = _activity_db.get_context_at(minutes_ago)
    if not record:
        return f"No frame found from approximately {minutes_ago:.0f} minutes ago."

    if is_record_blocked(record):
        return f"Frame from {minutes_ago:.0f} minutes ago is blocked by privacy blocklist."

    ts_str = datetime.fromtimestamp(record["timestamp"]).strftime("%H:%M:%S")

    meta = (
        f"[Context at {ts_str}]\n"
        f"App: {_redact(record['app_name'])}\n"
        f"Window: {_redact(record['window_title'])}\n"
        f"Monitor: {record['monitor_index']}"
    )

    results = [meta]

    # Try to include the frame image
    frame_path = record.get("frame_path")
    if frame_path:
        fp = Path(frame_path)
        if fp.exists():
            img = Image.open(fp)
            results.append(
                MCPImage(data=capture.capture_to_bytes(img, "JPEG"), format="jpeg")
            )

    if record.get("ocr_text"):
        results.append(f"\nOCR Text:\n{_redact(record['ocr_text'])[:500]}")

    return results


@mcp_app.tool()
@_track_call
def get_clipboard_history(count: int = 10) -> str:
    """Get recent clipboard contents captured by ContextPulse.

    Returns the last N clipboard entries (text that was copied). Useful for
    retrieving error messages, URLs, code snippets, or stack traces that
    were copied but may have been overwritten since.

    Args:
        count: Number of recent entries to return (default 10).
    """
    count = max(1, min(count, 100))
    entries = _activity_db.get_clipboard_history(count)
    if not entries:
        return "No clipboard history recorded. Is the daemon running?"

    lines = [f"=== Clipboard History ({len(entries)} entries) ===\n"]
    for entry in entries:
        ts_str = datetime.fromtimestamp(entry["timestamp"]).strftime("%H:%M:%S")
        # Redact before the preview slice, so the char count and the 200-char
        # cut both describe what is actually returned. Rows written before
        # clipboard redaction shipped are still raw on disk; this is what
        # stops them reaching a model.
        text = _redact(entry["text"])
        # Show first 200 chars with line count
        line_count = text.count("\n") + 1
        preview = text[:200].replace("\n", " \\n ")
        if len(text) > 200:
            preview += "..."
        lines.append(f"[{ts_str}] ({len(text)} chars, {line_count} lines)")
        lines.append(f"  {preview}")
        lines.append("")

    return "\n".join(lines)


@mcp_app.tool()
@_track_call
def search_clipboard(query: str, minutes_ago: int = 60) -> str:
    """Search clipboard history for specific text.

    Searches through captured clipboard contents. Useful for finding a
    specific error message, URL, or code snippet that was copied earlier.

    SCAN LIMIT: only the 2000 most recent entries inside the window are
    examined. Matching is done in Python against the REDACTED text -- that is
    what stops the result count leaking a stored secret one character at a time
    -- and a bounded scan is what keeps that affordable, so a large
    minutes_ago cannot become a full-table scan. When the window holds more
    than 2000 entries the response says `truncated: true`, and "no results"
    then means "none in the part that was examined", not "none at all".
    Narrow minutes_ago to search further back reliably.

    Args:
        query: Text to search for in clipboard history.
        minutes_ago: How far back to search (default 60 minutes).
    """
    minutes_ago = max(1, min(minutes_ago, 10080))
    if not query or not query.strip():
        return "Search query cannot be empty."
    results = _activity_db.search_clipboard(query, minutes_ago)

    # Counted separately from the search itself: a row COUNT over a time range
    # says nothing about any row's content, so reporting it does not reopen the
    # oracle the redacted matching closed.
    scan_limit = _activity_db._SEARCH_SCAN_LIMIT
    in_window = _activity_db.clipboard_rows_in_window(minutes_ago)
    truncated = in_window > scan_limit
    notice = (
        f"truncated: true — only the {scan_limit} most recent of {in_window} "
        f"entries in this window were scanned\n"
        if truncated else ""
    )

    if not results:
        return (
            notice
            + f"No clipboard entries matching '{query}' in the last {minutes_ago} minutes."
            + (" (in the entries that were scanned)" if truncated else "")
        )

    lines = [notice + f"=== Clipboard Search: '{query}' ({len(results)} results) ===\n"]
    for entry in results:
        ts_str = datetime.fromtimestamp(entry["timestamp"]).strftime("%H:%M:%S")
        text = _redact(entry["text"])
        preview = text[:300].replace("\n", " \\n ")
        if len(text) > 300:
            preview += "..."
        lines.append(f"[{ts_str}] ({len(text)} chars)")
        lines.append(f"  {preview}")
        lines.append("")

    return "\n".join(lines)


@mcp_app.tool()
@_track_call
def get_agent_stats(hours: float = 24.0) -> str:
    """Show which MCP clients have called ContextPulse tools and how often.

    Tracks tool usage per client. Useful for understanding which AI agents
    are actively consuming context from ContextPulse Sight.

    Args:
        hours: How many hours back to report (default 24).
    """
    hours = max(0.1, min(hours, 168.0))
    stats = _activity_db.get_agent_stats(hours)
    if not stats["total_calls"]:
        return f"No MCP tool calls recorded in the last {hours:.0f} hours."

    lines = [f"=== Agent Stats (last {hours:.0f}h) ===\n"]
    lines.append(f"Total tool calls: {stats['total_calls']}")

    start, end = stats["time_range"]
    if start and end:
        lines.append(
            f"Time range: {datetime.fromtimestamp(start).strftime('%H:%M')} - "
            f"{datetime.fromtimestamp(end).strftime('%H:%M')}\n"
        )

    for client_id, tools in stats["clients"].items():
        total_for_client = sum(tools.values())
        lines.append(f"{client_id}: {total_for_client} calls")
        for tool_name, count in sorted(tools.items(), key=lambda x: -x[1]):
            lines.append(f"  {tool_name}: {count}")
        lines.append("")

    return "\n".join(lines)


@mcp_app.tool()
@_track_call
@_require_pro
def search_all_events(query: str, minutes_ago: int = 60, modality: str | None = None) -> str:
    """Search across ALL event types (screen, voice, clipboard, keys, flow) using full-text search.

    Cross-modal search powered by the ContextPulse spine. Finds when specific
    content appeared on screen, was spoken, typed, or copied — all in one query.

    Args:
        query: Search terms (searches window titles, app names, OCR text, transcripts, clipboard).
        minutes_ago: How far back to search (default 60 minutes).
        modality: Optional filter: "sight", "voice", "clipboard", "keys", "flow", "system".
    """
    minutes_ago = max(1, min(minutes_ago, 10080))
    if not query or not query.strip():
        return "Search query cannot be empty."
    valid_modalities = {None, "sight", "voice", "clipboard", "keys", "flow", "system"}
    if modality not in valid_modalities:
        return f"Invalid modality '{modality}'. Must be one of: {', '.join(str(m) for m in sorted(valid_modalities, key=str))}"
    bus = _get_event_bus()
    results = bus.search(query, minutes_ago=minutes_ago, modality=modality)

    if not results:
        scope = f" in {modality}" if modality else ""
        return f"No results for '{query}'{scope} in the last {minutes_ago} minutes."

    # Filter blocked titles
    filtered = [r for r in results if not is_record_blocked(r)]
    skipped = len(results) - len(filtered)

    lines = [f"=== Cross-Modal Search: '{query}' ({len(filtered)} results) ===\n"]
    if skipped:
        lines.append(f"({skipped} result(s) hidden — privacy blocklist)\n")

    for r in filtered[:25]:
        ts_str = datetime.fromtimestamp(r["timestamp"]).strftime("%H:%M:%S")
        mod = r.get("modality", "?")
        evt = r.get("event_type", "?")
        app = _redact(r.get("app_name", ""))
        title = _redact(r.get("window_title", ""))[:60]

        lines.append(f"[{ts_str}] [{mod}/{evt}] {app} — {title}")

        # Extract searchable text from payload. Redact before the 150-char
        # snippet: this is the tool that reaches clipboard events (modality
        # "clipboard" reads payload.text) as well as OCR and voice text.
        try:
            import json as _json
            payload = _json.loads(r["payload"]) if isinstance(r["payload"], str) else r.get("payload", {})
            text = payload.get("ocr_text") or payload.get("transcript") or payload.get("text") or ""
            if text:
                text = _redact(text)
                snippet = text[:150].replace("\n", " ")
                lines.append(f"  {snippet}{'...' if len(text) > 150 else ''}")
        except Exception:
            logger.debug("search_all_events: unreadable payload", exc_info=True)
        lines.append("")

    return "\n".join(lines)


@mcp_app.tool()
@_track_call
@_require_pro
def get_event_timeline(minutes_ago: float = 5.0, modality: str | None = None) -> str:
    """Get a timeline of ALL events across modalities for the last N minutes.

    Shows what was happening across screen, voice, keyboard, mouse, and clipboard
    at a specific time window. Useful for understanding context around an event
    or reconstructing what the user was doing.

    Args:
        minutes_ago: How many minutes back to look (default 5).
        modality: Optional filter: "sight", "voice", "clipboard", "keys", "flow", "system".
    """
    minutes_ago = max(0.1, min(minutes_ago, 10080.0))
    valid_modalities = {None, "sight", "voice", "clipboard", "keys", "flow", "system"}
    if modality not in valid_modalities:
        return f"Invalid modality '{modality}'. Must be one of: {', '.join(str(m) for m in sorted(valid_modalities, key=str))}"
    bus = _get_event_bus()
    seconds = minutes_ago * 60
    events = bus.query_recent(seconds=seconds, modality=modality, limit=100)

    if not events:
        scope = f" ({modality})" if modality else ""
        return f"No events{scope} in the last {minutes_ago:.0f} minutes."

    # Filter blocked titles
    filtered = [
        e for e in events
        if not is_record_blocked({"window_title": e.window_title, "app_name": e.app_name,
                                  "payload": e.payload})
    ]
    skipped = len(events) - len(filtered)

    # Reverse to chronological order
    filtered = list(reversed(filtered))

    lines = [f"=== Event Timeline (last {minutes_ago:.0f}m, {len(filtered)} events) ===\n"]
    if skipped:
        lines.append(f"({skipped} event(s) hidden — privacy blocklist)\n")

    # Group by modality for summary
    modality_counts: dict[str, int] = {}
    for e in filtered:
        mod = e.modality.value if hasattr(e.modality, 'value') else str(e.modality)
        modality_counts[mod] = modality_counts.get(mod, 0) + 1

    lines.append("Modalities: " + ", ".join(f"{k}={v}" for k, v in sorted(modality_counts.items())))
    lines.append("")

    for e in filtered[:50]:
        ts_str = datetime.fromtimestamp(e.timestamp).strftime("%H:%M:%S")
        mod = e.modality.value if hasattr(e.modality, 'value') else str(e.modality)
        evt = e.event_type.value if hasattr(e.event_type, 'value') else str(e.event_type)
        app = _redact(e.app_name)
        title = _redact(e.window_title)[:50] if e.window_title else ""

        line = f"[{ts_str}] {mod:>9}/{evt:<20} {app}"
        if title:
            line += f" — {title}"
        lines.append(line)

        # Show key payload info
        payload = e.payload if isinstance(e.payload, dict) else {}
        extras = []
        if payload.get("diff_score"):
            extras.append(f"diff={payload['diff_score']:.1%}")
        if payload.get("ocr_confidence"):
            extras.append(f"ocr_conf={payload['ocr_confidence']:.0%}")
        if payload.get("wpm"):
            extras.append(f"wpm={payload['wpm']}")
        if payload.get("word_count"):
            extras.append(f"words={payload['word_count']}")
        if extras:
            lines.append(f"  {'  '.join(extras)}")

    return "\n".join(lines)


def main():
    # Before the transport opens, not lazily on first search: a standalone
    # sight MCP server may be the only process that ever touches this store.
    _ensure_secret_migration()
    mcp_app.run(transport="stdio")


if __name__ == "__main__":
    main()
