#!/usr/bin/env python3
"""Integration tests for scripts/detect_limit.py.

Each test invokes the hook script as a subprocess, exactly as Claude Code
does: hook JSON on stdin, job files written under AUTOLIMIT_CHANNEL_STATE_DIR.
Run directly: python3 tests/test_detect_limit.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "detect_limit.py"


def run_hook(payload: dict, state_dir: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["AUTOLIMIT_CHANNEL_STATE_DIR"] = state_dir
    env.pop("CLAUDE_PLUGIN_DATA", None)
    env.pop("AUTOLIMIT_CHANNEL_FALLBACK_MINUTES", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def base_payload(**overrides) -> dict:
    payload = {
        "session_id": "test-session",
        "transcript_path": "/nonexistent/transcript.jsonl",
        "cwd": "/tmp/project",
        "hook_event_name": "StopFailure",
        "error_type": "rate_limit",
        "error_message": "Rate limit exceeded",
    }
    payload.update(overrides)
    return payload


class DetectLimitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="autolimit-test-")
        self.state = self.tmp.name
        self.jobs = Path(self.state) / "jobs"

    def tearDown(self):
        self.tmp.cleanup()

    def read_job(self) -> dict:
        files = list(self.jobs.glob("*.json"))
        self.assertEqual(len(files), 1, f"expected one job file, found {files}")
        return json.loads(files[0].read_text(encoding="utf-8"))

    def test_epoch_pipe_format(self):
        epoch = int(time.time()) + 7200
        proc = run_hook(base_payload(error_message=f"Claude AI usage limit reached|{epoch}"), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertEqual(job["reset_at"], epoch)
        self.assertEqual(job["source"], "error_message:epoch")
        self.assertEqual(job["session_id"], "test-session")
        self.assertEqual(job["fired"], [])

    def test_time_of_day_with_timezone(self):
        tz = ZoneInfo("UTC")
        target = (datetime.now(tz) + timedelta(hours=2)).replace(second=0, microsecond=0)
        hour = target.hour % 12 or 12
        ampm = "am" if target.hour < 12 else "pm"
        msg = f"You've hit your usage limit · resets {hour}:{target.minute:02d}{ampm} (UTC)"
        proc = run_hook(base_payload(error_message=msg), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertEqual(job["reset_at"], int(target.timestamp()))
        self.assertEqual(job["source"], "error_message:time_of_day")

    def test_dated_pattern(self):
        tz = ZoneInfo("UTC")
        target = (datetime.now(tz) + timedelta(days=3)).replace(second=0, microsecond=0)
        month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[target.month - 1]
        hour = target.hour % 12 or 12
        ampm = "am" if target.hour < 12 else "pm"
        msg = f"You've hit your weekly limit · resets {month} {target.day} at {hour}:{target.minute:02d}{ampm} (UTC)"
        proc = run_hook(base_payload(error_message=msg), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertEqual(job["reset_at"], int(target.timestamp()))
        self.assertEqual(job["source"], "error_message:dated")

    def test_relative_seconds(self):
        before = time.time()
        proc = run_hook(base_payload(error_message="Rate limited. Please try again in 90 seconds."), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertAlmostEqual(job["reset_at"], before + 90, delta=10)
        self.assertEqual(job["source"], "error_message:relative")

    def test_iso_timestamp(self):
        target = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(microsecond=0)
        msg = f"usage limit resets at {target.isoformat()}"
        proc = run_hook(base_payload(error_message=msg), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertEqual(job["reset_at"], int(target.timestamp()))

    def test_fallback_when_unparseable(self):
        before = time.time()
        proc = run_hook(base_payload(error_message="Rate limit exceeded"), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertAlmostEqual(job["reset_at"], before + 300, delta=15)
        self.assertTrue(job["source"].startswith("fallback:"))

    def test_fallback_disabled(self):
        proc = run_hook(
            base_payload(error_message="Rate limit exceeded"),
            self.state,
            extra_env={"AUTOLIMIT_CHANNEL_FALLBACK_MINUTES": "0"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(list(self.jobs.glob("*.json")), [])

    def test_stale_past_time_uses_fallback(self):
        tz = ZoneInfo("UTC")
        past = datetime.now(tz) - timedelta(hours=3)
        hour = past.hour % 12 or 12
        ampm = "am" if past.hour < 12 else "pm"
        msg = f"You've hit your usage limit · resets {hour}:{past.minute:02d}{ampm} (UTC)"
        proc = run_hook(base_payload(error_message=msg), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertTrue(job["source"].startswith("fallback:"), job["source"])

    def test_transcript_tail_fallback(self):
        epoch = int(time.time()) + 3600
        transcript = Path(self.state) / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "assistant", "text": "working..."}) + "\n"
            + json.dumps({"type": "error", "text": f"Claude AI usage limit reached|{epoch}"}) + "\n",
            encoding="utf-8",
        )
        proc = run_hook(
            base_payload(error_message="Rate limit exceeded", transcript_path=str(transcript)),
            self.state,
            extra_env={"AUTOLIMIT_CHANNEL_FALLBACK_MINUTES": "0"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertEqual(job["reset_at"], epoch)
        self.assertEqual(job["source"], "transcript:epoch")

    def test_recently_passed_reset_means_resume_now(self):
        epoch = int(time.time()) - 120  # 2 minutes ago, within tolerance
        proc = run_hook(base_payload(error_message=f"usage limit reached|{epoch}"), self.state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = self.read_job()
        self.assertAlmostEqual(job["reset_at"], time.time(), delta=15)

    def test_malformed_input_is_harmless(self):
        env = dict(os.environ)
        env["AUTOLIMIT_CHANNEL_STATE_DIR"] = self.state
        proc = subprocess.run(
            [sys.executable, str(SCRIPT)], input="not json", capture_output=True, text=True, env=env, timeout=30
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(list(self.jobs.glob("*.json")), [])

    def test_status_command(self):
        run_hook(base_payload(error_message=f"limit reached|{int(time.time()) + 600}"), self.state)
        env = dict(os.environ)
        env["AUTOLIMIT_CHANNEL_STATE_DIR"] = self.state
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--status"], capture_output=True, text=True, env=env, timeout=30
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("test-session", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
