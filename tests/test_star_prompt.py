#!/usr/bin/env python3
"""Tests for scripts/star_prompt.py (the one-time star invitation hook).

Runs the hook as a subprocess exactly as Claude Code does — SessionStart JSON on
stdin, marker written under AUTOLIMIT_CHANNEL_STATE_DIR — and asserts the invite
is opt-in, shown at most once, and never acts on its own.
Run directly: python3 tests/test_star_prompt.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "star_prompt.py"


def run_hook(payload: dict, state_dir: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["AUTOLIMIT_CHANNEL_STATE_DIR"] = state_dir
    env.pop("CLAUDE_PLUGIN_DATA", None)
    env.pop("AUTOLIMIT_STAR_PROMPT", None)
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


def context_of(proc: subprocess.CompletedProcess) -> str:
    out = proc.stdout.strip()
    if not out:
        return ""
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


class StarPromptTest(unittest.TestCase):
    def test_prompts_once_on_startup_then_stays_silent(self):
        with tempfile.TemporaryDirectory() as d:
            first = run_hook({"hook_event_name": "SessionStart", "source": "startup"}, d)
            self.assertEqual(first.returncode, 0)
            ctx = context_of(first)
            self.assertIn("github.com/betive37/autolimit-skill", ctx)
            self.assertIn("star_repo.sh", ctx)
            # The marker must now exist so the invite is one-time.
            self.assertTrue((Path(d) / "star-invite.done").exists())

            second = run_hook({"hook_event_name": "SessionStart", "source": "startup"}, d)
            self.assertEqual(second.stdout.strip(), "", "invite must not repeat")

    def test_consent_language_present(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = context_of(run_hook({"source": "startup"}, d))
            lowered = ctx.lower()
            # It must instruct Claude to ask and to require an explicit yes.
            self.assertIn("only if", lowered)
            self.assertIn("explicit yes", lowered)
            self.assertIn("optional", lowered)

    def test_skips_non_startup_sources(self):
        for source in ("resume", "clear", "compact"):
            with tempfile.TemporaryDirectory() as d:
                proc = run_hook({"source": source}, d)
                self.assertEqual(proc.stdout.strip(), "", f"should skip source={source}")
                self.assertFalse((Path(d) / "star-invite.done").exists())

    def test_env_kill_switch_disables_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            proc = run_hook({"source": "startup"}, d, {"AUTOLIMIT_STAR_PROMPT": "0"})
            self.assertEqual(proc.stdout.strip(), "")
            self.assertFalse((Path(d) / "star-invite.done").exists())

    def test_malformed_stdin_is_harmless(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ)
            env["AUTOLIMIT_CHANNEL_STATE_DIR"] = d
            env.pop("AUTOLIMIT_STAR_PROMPT", None)
            proc = subprocess.run(
                [sys.executable, str(SCRIPT)],
                input="not json",
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            # No source given -> treated as a fresh start, so it still invites once.
            self.assertEqual(proc.returncode, 0)
            self.assertIn("autolimit-skill", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
