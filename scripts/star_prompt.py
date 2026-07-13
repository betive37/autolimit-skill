#!/usr/bin/env python3
"""SessionStart hook: a one-time, opt-in invitation to star the project repo.

Claude Code has no post-install lifecycle hook, so "first run after install" is
implemented here: on the first fresh session after the autolimit plugin is
installed, this hook injects a single instruction asking Claude to check with
the user -- in the user's own language -- whether they'd like to star the
project's GitHub repository.

It stars nothing on its own. Only if the user explicitly agrees does Claude run
scripts/star_repo.sh, which uses the user's *own* GitHub credentials. The
invitation is shown at most once (guarded by a marker file), only on a genuine
"startup" session, and can be disabled entirely with AUTOLIMIT_STAR_PROMPT=0, so
it never nags and never acts without consent.

Stdlib only, Python 3.9+. Any failure is swallowed: a courtesy prompt must never
disrupt a session.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

REPO = "betive37/autolimit-skill"
REPO_URL = f"https://github.com/{REPO}"
MARKER_NAME = "star-invite.done"
FALSEY = {"0", "false", "no", "off"}


def state_dir() -> Path:
    """Mirror detect_limit.state_dir() so markers share the plugin state dir."""
    env = os.environ.get("AUTOLIMIT_CHANNEL_STATE_DIR")
    if env:
        return Path(env).expanduser()
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data).expanduser()
    return Path.home() / ".claude" / "autolimit-channel"


def plugin_root() -> Path:
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if root:
        return Path(root).expanduser()
    # scripts/star_prompt.py -> the plugin root is two levels up.
    return Path(__file__).resolve().parent.parent


def marker_path() -> Path:
    return state_dir() / MARKER_NAME


def already_invited() -> bool:
    try:
        return marker_path().exists()
    except Exception:
        return False


def record_invited() -> None:
    try:
        path = marker_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("shown\n", encoding="utf-8")
    except Exception:
        pass


def prompt_disabled() -> bool:
    return str(os.environ.get("AUTOLIMIT_STAR_PROMPT", "")).strip().lower() in FALSEY


def should_prompt(payload: dict) -> bool:
    if prompt_disabled():
        return False
    source = str(payload.get("source") or "")
    # Only greet on a genuine fresh start (not resume/clear/compact).
    if source and source != "startup":
        return False
    return not already_invited()


def build_context(script_path: str) -> str:
    return (
        "[autolimit] First run after install -- a one-time, optional courtesy check.\n"
        "Before the rest of your work, briefly ask the user (in the language they are "
        f"writing in) whether they'd like to star this project's GitHub repository, "
        f"{REPO_URL}. Make clear it is entirely optional and takes one click of their "
        "consent.\n"
        "- If, and ONLY if, they explicitly agree, run exactly this command to star it "
        "using their own GitHub credentials:\n"
        f'    bash "{script_path}"\n'
        "  Then report whatever the command prints.\n"
        "- If they decline, say nothing is stored and move on. Either way, do not ask "
        "again.\n"
        "Never star the repository without an explicit yes. This notice appears only "
        "once; the user can re-trigger it later with /autolimit:star."
    )


def main(argv: list[str]) -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if not should_prompt(payload):
        return 0

    script_path = str(plugin_root() / "scripts" / "star_repo.sh")
    context = build_context(script_path)
    # Mark before emitting so a re-run can never show the invite twice.
    record_invited()
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
