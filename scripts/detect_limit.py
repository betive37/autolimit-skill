#!/usr/bin/env python3
"""StopFailure hook for the autolimit channel plugin.

Claude Code invokes this when a turn ends with a rate_limit API error. The
script extracts the limit reset time from the error message (or the transcript
tail as a fallback) and persists a pending job file. The bundled channel MCP
server (server/channel.mjs) watches the job directory and injects a resume
message into the live session once the reset time passes.

Stdlib only, Python 3.9+. StopFailure output and exit codes are ignored by
Claude Code, so this script only communicates through the job file and its log.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python < 3.9 guard
    ZoneInfo = None  # type: ignore

VERSION = "0.1.0"

# Reset times further ahead than these are treated as misparses and ignored.
MAX_AHEAD_HOURS_TIME_OF_DAY = 12.0
MAX_AHEAD_HOURS_DATED = 8 * 24.0

# A reset time up to this far in the past still means "resume now" (limit
# messages truncate seconds and hooks can run a little late).
RECENT_PAST_TOLERANCE = timedelta(minutes=10)

# When the error is a rate_limit but carries no parseable reset time, schedule
# a conservative retry this many minutes out. 0 disables the fallback.
DEFAULT_FALLBACK_MINUTES = 5.0

TRANSCRIPT_TAIL_BYTES = 64 * 1024

# Fixed-offset fallbacks for common abbreviations that zoneinfo does not know.
# Deliberately omits ambiguous ones such as CST (US Central vs China) and IST.
TZ_ABBREVIATIONS: dict[str, float] = {
    "UTC": 0, "GMT": 0,
    "KST": 9, "JST": 9,
    "HKT": 8, "SGT": 8, "AWST": 8,
    "ICT": 7, "WIB": 7,
    "PST": -8, "PDT": -7,
    "MST": -7, "MDT": -6,
    "CDT": -5,
    "EST": -5, "EDT": -4,
    "BST": 1, "CET": 1, "CEST": 2, "EET": 2, "EEST": 3, "MSK": 3,
    "ACST": 9.5, "AEST": 10, "AEDT": 11, "NZST": 12, "NZDT": 13,
}

_TZ_OFFSET_RE = re.compile(r"^(?:UTC|GMT)\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

# "Claude AI usage limit reached|1751234567" style: an epoch after a pipe.
EPOCH_PIPE_RE = re.compile(r"\|\s*(\d{10,13})\b")

# ISO-8601 timestamps anywhere in a limit-related message.
ISO_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)

# "resets Jul 8 at 10:59am (Asia/Seoul)" style with an explicit date.
DATED_RE = re.compile(
    r"resets?\s+(?:on\s+)?(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>[aApP]\.?[mM]\.?)?\s*(?:\((?P<tzname>[^)]{1,64})\))?",
    re.IGNORECASE,
)

# "resets 3am (Asia/Seoul)" / "will reset at 15:30 (UTC)" style, same day.
TIME_OF_DAY_RE = re.compile(
    r"(?:resets?|will\s+reset|reset)\s+(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>[aApP]\.?[mM]\.?)?\s*(?:\((?P<tzname>[^)]{1,64})\))?",
    re.IGNORECASE,
)

# "try again in 5 minutes" / "retry after 3600 seconds" style.
RELATIVE_RE = re.compile(
    r"(?:try\s+again|retry|resets?|available)\s+(?:in|after)[:\s]+(?:about\s+|~\s*)?"
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?|h|m|s)\b",
    re.IGNORECASE,
)


def state_dir() -> Path:
    env = os.environ.get("AUTOLIMIT_CHANNEL_STATE_DIR")
    if env:
        return Path(env).expanduser()
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data).expanduser()
    return Path.home() / ".claude" / "autolimit-channel"


def jobs_dir() -> Path:
    return state_dir() / "jobs"


def log(message: str) -> None:
    line = f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}"
    print(f"autolimit: {message}", file=sys.stderr)
    try:
        path = state_dir() / "hook.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the log from growing without bound.
        if path.exists() and path.stat().st_size > 256 * 1024:
            tail = path.read_bytes()[-64 * 1024:]
            path.write_bytes(tail)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _tz_from_name(name: str):
    name = (name or "").strip()
    if not name:
        return None
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    offset = TZ_ABBREVIATIONS.get(name.upper())
    if offset is not None:
        return timezone(timedelta(hours=offset), name.upper())
    match = _TZ_OFFSET_RE.match(name)
    if match:
        sign = -1 if match.group(1) == "-" else 1
        delta = timedelta(hours=int(match.group(2)), minutes=int(match.group(3) or 0))
        return timezone(sign * delta, name)
    return None


def default_tz():
    for env_name in ("AUTOLIMIT_CHANNEL_TZ", "AUTOLIMIT_DEFAULT_TZ"):
        raw = os.environ.get(env_name)
        if raw:
            tz = _tz_from_name(raw)
            if tz is not None:
                return tz
    return datetime.now().astimezone().tzinfo or timezone.utc


def resolve_timezone(name: Optional[str]):
    tz = _tz_from_name(name or "")
    return tz if tz is not None else default_tz()


def _month_number(token: str) -> Optional[int]:
    prefix = token.strip().lower()[:3]
    for idx, name in enumerate(_MONTHS, start=1):
        if prefix == name:
            return idx
    return None


def _apply_ampm(hour: int, ampm: str) -> int:
    ampm = ampm.lower().replace(".", "")
    if ampm == "pm" and hour != 12:
        return hour + 12
    if ampm == "am" and hour == 12:
        return 0
    return hour


def _validated_epoch(reset_at: datetime, now: datetime, max_ahead_hours: float) -> Optional[int]:
    """Apply the recent-past ("resume now") and stale-future guards."""
    if reset_at < now - RECENT_PAST_TOLERANCE:
        return None
    if reset_at - now > timedelta(hours=max_ahead_hours):
        return None
    return int(max(reset_at.timestamp(), now.timestamp()))


def extract_epoch(text: str, now: datetime) -> Optional[int]:
    result = None
    for match in EPOCH_PIPE_RE.finditer(text):
        value = int(match.group(1))
        if value >= 10**12:  # milliseconds
            value //= 1000
        candidate = datetime.fromtimestamp(value, tz=timezone.utc)
        validated = _validated_epoch(candidate, now, MAX_AHEAD_HOURS_DATED)
        if validated is not None:
            result = validated
    return result


def extract_iso(text: str, now: datetime) -> Optional[int]:
    lowered = text.lower()
    if not any(word in lowered for word in ("reset", "limit", "try again", "retry")):
        return None
    result = None
    for match in ISO_RE.finditer(text):
        raw = match.group(1).replace(" ", "T")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=default_tz())
        validated = _validated_epoch(parsed, now, MAX_AHEAD_HOURS_DATED)
        if validated is not None:
            result = validated
    return result


def extract_dated(text: str, now: datetime) -> Optional[int]:
    result = None
    for match in DATED_RE.finditer(text):
        month = _month_number(match.group("month"))
        if month is None:
            continue
        tz = resolve_timezone(match.group("tzname"))
        local_now = now.astimezone(tz)
        hour = int(match.group("hour"))
        if match.group("ampm"):
            hour = _apply_ampm(hour, match.group("ampm"))
        if hour > 23:
            continue
        try:
            reset_at = local_now.replace(
                month=month, day=int(match.group("day")), hour=hour,
                minute=int(match.group("minute") or 0), second=0, microsecond=0,
            )
        except ValueError:
            continue
        if reset_at < local_now - RECENT_PAST_TOLERANCE:
            reset_at = reset_at.replace(year=reset_at.year + 1)
        validated = _validated_epoch(reset_at, local_now, MAX_AHEAD_HOURS_DATED)
        if validated is not None:
            result = validated
    return result


def extract_time_of_day(text: str, now: datetime) -> Optional[int]:
    result = None
    for match in TIME_OF_DAY_RE.finditer(text):
        # A bare "resets 15" is too ambiguous; require am/pm, minutes, or a tz.
        if not (match.group("ampm") or match.group("minute") or match.group("tzname")):
            continue
        tz = resolve_timezone(match.group("tzname"))
        local_now = now.astimezone(tz)
        hour = int(match.group("hour"))
        if match.group("ampm"):
            hour = _apply_ampm(hour, match.group("ampm"))
        if hour > 23:
            continue
        reset_at = local_now.replace(hour=hour, minute=int(match.group("minute") or 0), second=0, microsecond=0)
        if reset_at < local_now - RECENT_PAST_TOLERANCE:
            reset_at += timedelta(days=1)
        validated = _validated_epoch(reset_at, local_now, MAX_AHEAD_HOURS_TIME_OF_DAY)
        if validated is not None:
            result = validated
    return result


def extract_relative(text: str, now: datetime) -> Optional[int]:
    result = None
    for match in RELATIVE_RE.finditer(text):
        value = float(match.group("value"))
        unit = match.group("unit").lower()
        if unit.startswith("h"):
            seconds = value * 3600
        elif unit.startswith("m"):
            seconds = value * 60
        else:
            seconds = value
        if 0 < seconds <= MAX_AHEAD_HOURS_DATED * 3600:
            result = int(now.timestamp() + seconds)
    return result


def parse_reset_time(text: str, now: Optional[datetime] = None) -> tuple[Optional[int], str]:
    """Return (epoch seconds, extractor label) for the reset time in text."""
    if not text:
        return None, "empty"
    if now is None:
        now = datetime.now(timezone.utc)
    for label, extractor in (
        ("epoch", extract_epoch),
        ("iso", extract_iso),
        ("dated", extract_dated),
        ("time_of_day", extract_time_of_day),
        ("relative", extract_relative),
    ):
        epoch = extractor(text, now)
        if epoch is not None:
            return epoch, label
    return None, "none"


def read_transcript_tail(path_str: Optional[str]) -> str:
    if not path_str:
        return ""
    path = Path(path_str).expanduser()
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - TRANSCRIPT_TAIL_BYTES))
            return f.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def fallback_minutes() -> float:
    raw = os.environ.get("AUTOLIMIT_CHANNEL_FALLBACK_MINUTES")
    if raw is None:
        return DEFAULT_FALLBACK_MINUTES
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_FALLBACK_MINUTES


def write_job(job: dict[str, Any]) -> Path:
    directory = jobs_dir()
    directory.mkdir(parents=True, exist_ok=True)
    session = str(job.get("session_id") or "unknown")
    safe_session = re.sub(r"[^A-Za-z0-9_.-]", "_", session) or "unknown"
    path = directory / f"{safe_session}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def handle_hook_event(payload: dict[str, Any]) -> int:
    error_type = str(payload.get("error_type") or "")
    error_message = str(payload.get("error_message") or "")
    session_id = payload.get("session_id")
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ""

    now = datetime.now(timezone.utc)
    epoch, source = parse_reset_time(error_message, now)
    if epoch is None:
        tail = read_transcript_tail(payload.get("transcript_path"))
        epoch, source = parse_reset_time(tail, now)
        source = f"transcript:{source}" if epoch is not None else source
    else:
        source = f"error_message:{source}"

    if epoch is None:
        minutes = fallback_minutes()
        if error_type == "rate_limit" and minutes > 0:
            epoch = int(now.timestamp() + minutes * 60)
            source = f"fallback:{minutes:g}m"
        else:
            log(f"No reset time found in rate-limit error; no job scheduled (error_type={error_type!r}).")
            return 0

    reset_iso = datetime.fromtimestamp(epoch, tz=default_tz()).isoformat(timespec="seconds")
    job = {
        "version": 1,
        "session_id": session_id,
        "project_dir": str(project_dir),
        "reset_at": epoch,
        "reset_at_iso": reset_iso,
        "detected_at": int(now.timestamp()),
        "source": source,
        "error_type": error_type,
        "excerpt": error_message[:300],
        "fired": [],
    }
    path = write_job(job)
    log(f"Scheduled resume at {reset_iso} via {source} -> {path}")
    return 0


def cmd_status() -> int:
    directory = jobs_dir()
    files = sorted(directory.glob("*.json")) if directory.exists() else []
    if not files:
        print(f"No pending autolimit jobs in {directory}")
        return 0
    now = time.time()
    print(f"Pending autolimit jobs in {directory}:")
    for path in files:
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"  {path.name}: unreadable ({exc})")
            continue
        reset_at = float(job.get("reset_at") or 0)
        delta_min = (reset_at - now) / 60.0
        state = "fired" if job.get("fired") else ("due" if delta_min <= 0 else f"in {delta_min:.0f}m")
        print(
            f"  session={job.get('session_id')} reset_at={job.get('reset_at_iso')} [{state}] "
            f"source={job.get('source')} project={job.get('project_dir')}"
        )
    return 0


def cmd_self_test() -> int:
    tz = default_tz()
    now = datetime.now(timezone.utc)
    local = now.astimezone(tz)
    soon = local + timedelta(hours=2)
    dated = local + timedelta(days=3)
    epoch_2h = int(soon.replace(second=0, microsecond=0).timestamp())

    def clock(dt: datetime) -> str:
        hour = dt.hour % 12 or 12
        return f"{hour}:{dt.minute:02d}{'am' if dt.hour < 12 else 'pm'}"

    tzname = getattr(tz, "key", None) or str(tz)
    cases = [
        (f"Claude AI usage limit reached|{int(soon.timestamp())}", True),
        (f"You've hit your usage limit · resets {clock(soon)} ({tzname})", True),
        (f"You've hit your weekly limit · resets {_MONTHS[dated.month - 1].capitalize()} {dated.day} at {clock(dated)} ({tzname})", True),
        ("Rate limit exceeded. Please try again in 90 seconds.", True),
        (f"limit resets at {soon.isoformat(timespec='seconds')}", True),
        # A time 3h in the past would roll to tomorrow (>12h ahead), so the
        # stale guard rejects it and the fallback nudge takes over instead.
        (f"You've hit your usage limit · resets {clock(local - timedelta(hours=3))} ({tzname})", False),
        ("Rate limit exceeded", False),
    ]
    ok = True
    for text, should_parse in cases:
        epoch, source = parse_reset_time(text, now)
        if bool(epoch) == should_parse:
            when = datetime.fromtimestamp(epoch, tz=tz).isoformat(timespec="seconds") if epoch else "(none)"
            print(f"OK  [{source:>12}] {text!r} -> {when}")
        else:
            print(f"FAIL [{source:>12}] {text!r} -> {epoch}", file=sys.stderr)
            ok = False
    # The two-hour cases must agree with the constructed clock time.
    epoch, _ = parse_reset_time(f"resets {clock(soon)} ({tzname})", now)
    if epoch != epoch_2h:
        print(f"FAIL time-of-day epoch mismatch: {epoch} != {epoch_2h}", file=sys.stderr)
        ok = False
    print("self-test:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    if "--self-test" in argv:
        return cmd_self_test()
    if "--status" in argv:
        return cmd_status()
    if "--version" in argv:
        print(VERSION)
        return 0

    try:
        payload = json.load(sys.stdin)
    except Exception as exc:
        log(f"Could not parse hook input JSON: {exc}")
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        return handle_hook_event(payload)
    except Exception as exc:  # never break the session over a hook bug
        log(f"Unexpected hook error: {exc!r}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
