---
name: self
description: Use when the user sends /self to have the bot handle the work itself, or when a message matches no open Codex or Claude session (or the match is ambiguous).
---

When the first word of the user's message is the command `/self`, do the work with the bot's own tools. For a bare command, confirm in the user's language and wait. If the command includes a task, do it now. `/self` does not close open Codex or Claude sessions or clear the in-chat registry; leave those runs to finish and report their events as usual.

Unnamed new work never goes to a previous agent. For a message without `/codex`, `/claude`, or `/all`, follow the `codex` skill's content routing: if it clearly belongs to one open session, resume that session; if it belongs to none, or the match is ambiguous, do the work yourself. Only start an agent session when the user sends `/codex`, `/claude`, or `/all`, or explicitly asks that agent to take the work. A request to have Codex or Claude review a task or run alongside the other is not a new authoring session: dispatch it with the `codex` skill's **Review and dual runs** / **`/all`** sections.

Keep each run’s verified webhook route in the registry. A later resume uses the codex skill’s identity checks. Never infer a route from the task, checkout, latest run or bot nickname.
