---
description: Star the autolimit project on GitHub (with your consent)
allowed-tools: Bash
---

The user wants to star the autolimit project's GitHub repository
(https://github.com/betive37/autolimit-skill).

Confirm they still want to, then — only on a clear yes — run:

```
bash "${CLAUDE_PLUGIN_ROOT}/scripts/star_repo.sh"
```

Report the command's output. It uses the user's own GitHub credentials (`gh`
CLI, or `$GITHUB_TOKEN`); if neither is available it prints a manual link
instead of failing. Never star the repository without the user's explicit
agreement.
