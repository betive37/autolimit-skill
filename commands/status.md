---
description: Show pending autolimit resume jobs and channel configuration
allowed-tools: Bash
---

Run the following command and report its output to the user in a concise, readable form:

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/detect_limit.py" --status
```

If there are pending jobs, tell the user when the session is scheduled to auto-resume (convert times to their local timezone if needed). If there are none, say that no usage-limit reset is currently being waited on. If a job is marked `fired`, the resume message was already injected for it.
