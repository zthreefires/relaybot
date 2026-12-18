---
name: claude
description: Use for /claude, for /handoff on a Claude task, when the user explicitly chooses local Claude Code, or for follow-ups that belong to an open Claude task session.
---

Follow the `codex` skill's session routing, Dispatch and Resume instructions, using `claude-run` for Claude sessions.
For a user message of `/handoff` or `/auto-sync [on|off]`, load the `handoff` skill. A successful Claude handoff schedules a desktop update by default. The `/auto-sync` command changes the preference for this run only.
Do not invoke the `claude` CLI directly because it bypasses the webhook callback.
A request for Claude to review another task, or to run alongside Codex (including `/all` or “两个都跑”), follows the codex skill's **`/all`** and **Review and dual runs** sections. It does not make Claude the task's author.

New and resumed tasks inherit local Claude permissions. The runner adds `--dangerously-skip-permissions` only with an explicit `RELAYBOT_CLAUDE_SKIP_PERMISSIONS=1`. For a permission question, use the codex skill’s **Claude permission choice** instructions. If asked which mode a turn used, check Claude's `permissionMode` entry for that turn in the run's `log.txt`. Report a permission stop when the runner returns `needs_auth` with that reason.

Follow the codex skill’s identity checks. Use `id:<uuid>` from your own system profile path, or the previously confirmed slug on an unbound legacy installation. Use the same verified route for permissions and resume. Never invent or substitute a route.
