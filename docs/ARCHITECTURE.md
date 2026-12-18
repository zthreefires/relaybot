# Architecture

Grok Bot holds the context and dispatches a task to the selected local runner. Both runners share the run-directory lifecycle and post one event through `codex-notify`. The diagram details the Codex path.

```
chat ──> bot (skill: codex) ──Shell──> codex-run ──> codex-app-run ──stdio JSON-RPC──> codex app-server
                ^                          │                │                              │
                │                          │                └─IPC "thread-unarchived"──> Codex desktop (sidebar refresh)
                │                          │
                │                          ├─(exit 97)──> codex exec   (fallback, not visible in desktop)
                │                          │
                │                          └─ approval / user-input requests ──> turn pause record
                │
                └──── webhook routine `relaybot-events` <── codex-notify (one event per launch)
```

## Bot identity and preflight

`relaybot_routes.py` reads a fresh registry for each operation. All launchers accept a registered slug, `id:<Grok UUID>` or `name:<exact display name or alias>`. Each UUID must uniquely identify one registration. A name collision only prevents resolving that name. The machine receives no implicit bot identity. The selector routes events within the local user's trust boundary and does not authenticate the caller.

New runs validate before directory creation and registry marking. A resume verifies the origin slug, original configuration directory, pinned UUID if present, workdir and session under the run lock before creating a turn or rotating history. A rejected preflight produces no webhook or task event. This applies to detached launches too. Claude permission claims check the original route even when the previous worker still holds the lock. The canonical slug is used in the thread title and permission binding. The prompt is unchanged.

`all-run` resolves its parent route before launching children and gives them the same task snapshot. The parent saves separate events for each progress turn and the final comparison. Final callbacks, handoff snapshots and resends recheck the saved route using the same configuration snapshot as the POST. A changed pinned UUID prevents delivery. The task result remains independent of delivery.

A missing or incorrect historical origin needs an explicitly verified destination. [Repair](USAGE.md#recovery-and-delivery) checks the old value and locks the run and handoff state. It cannot change a pinned agent ID, redirect an existing delivered route, or race an active resend. Legacy configuration files gain an optional UUID through setup. The next verified resume pins the UUID on an unbound run.

## Run directory

A new task creates a private directory with `mktemp -d` under `RELAYBOT_RUN_ROOT` (default `/tmp`). Its name starts with `codex-run-`, `claude-run-`, or `all-run-` and its mode is `0700`. Resume reuses an owned run directory and takes an exclusive lock. Each launch snapshots its task before rotating results. A valid historical run is tightened to `0700` on resume. The worktree keeps the caller's umask.

### Used-agent registry and `/all`

Each successful dispatch through `codex-run` / `claude-run` marks that agent in `$RELAYBOT_HOME/used-agents.json`. The catalog of known agents (runner name + read-only env) lives in `agent_registry.py`, overridable via `$RELAYBOT_HOME/agents.catalog.json`. `all-run` fans the same task out in parallel to every used agent, sets each agent's read-only env (`RELAYBOT_SANDBOX=read-only` for Codex; `RELAYBOT_CLAUDE_PERMISSION_MODE=plan` plus plan-strict settings for Claude), and sets `RELAYBOT_SUPPRESS_WEBHOOK=1` on children. There is no `/all` wall-clock timeout — agents run until they finish. As each child exits, `all-run` posts an event with `source=all-run`, `all_phase=agent`, that agent's result (`agent`, `session_id`, `agent_run_dir`), and `still_running`. When the last child finishes, it posts `all_phase=final` with a short agree/differ note and full `agents[]`. Child `codex-run-*` / `claude-run-*` directories remain available for single-agent resume.

| file | written by | meaning |
|---|---|---|
| `task.md` | shared launcher | the task as dispatched (first line names the Codex desktop thread) |
| `prompt.md` | shared launcher | the task text sent to the selected agent, verbatim |
| `log.txt` | selected backend | readable log; contains `session id: <thread id>` |
| `session` | selected backend | Codex thread id or Claude session UUID, used for `resume` |
| `worktree` | codex-app-run | absolute checkout path for a run opened with `--worktree <branch>`, also used as the webhook workdir |
| `turn-*/input.md` | shared launcher | input snapshot for this launch |
| `turn-*/seq` | shared launcher | 1-based turn number within the run, counted under the run lock |
| `turn-*/last.md` | shared launcher | this turn's final reply, read-only and never rewritten by later turns |
| `turn-*/partial.md` | selected backend | latest agent text of a turn that has no final reply (kept for stopped or failed turns) |
| `turn-*/backend.json` | selected backend | `{outcome, failure_kind, detail}` when the backend knows why the turn stopped |
| `turn-*/event.json` | codex-notify | the turn's final webhook body (no credentials), used by `/resend` |
| `turn-*/delivery.json` | codex-notify | `{turn_id, delivered, attempts, last_attempt_at, last_error, delivered_at}` |
| `turn-*/previous-last.md` | shared launcher | previous published reply, moved aside on resume |
| `last.md` | shared launcher | copy of the latest turn's reply, replaced atomically |
| `status.json` | shared status resolver | `{status, outcome, failure_kind, reason, pause, turn_id, turn_seq, session_id, reply_file, partial_reply_file?, delivery?, source, ts}`; see [Turn status](#codex-turn-status) |
| `binding.json` | shared launcher | `{workdir, session}` recorded by the first launch; a resume must match it |
| `turn-*/pending.json` | shared pause recorder | first approval/user-input request of this launch |
| `pause` | shared launcher | id of this launch; notifications and status are scoped to it |
| `notified.jsonl` | codex-notify | dedupe ledger |
| `exit`, `pid` | shared launcher | exit code and pid |
| `origin.json` | shared launcher | canonical slug (`bot`), configuration directory (`home`), optional `agent_id`, schema version and any repair history |
| `handoff/state.json` | handoff helpers | per-run sync preference, latest handoff time, workdir, transcript root, session ID and pending launchd job |
| `sync.md`, `sync-status.json` | handoff sync | desktop snapshot and its status, handoff time and session ID |
| `followup.md` | the agent | text for a `resume` turn |

## Desktop handoff sync

A successful handoff records the session and time under a separate run-local lock. By default it installs a calendar LaunchAgent under `~/Library/LaunchAgents/local.relaybot.handoff-sync.<id>.plist`. Both the run preference and the global `RELAYBOT_HANDOFF_AUTO_SYNC` switch must be on. Each new timer has its own ID. At load and at the calendar deadline, the worker checks the current ID and due time under the same lock. A per-run opt-out or another handoff invalidates the previous ID. At delivery time the worker rechecks the global switch, skips delivery if disabled, then removes its plist and unloads the job.

The worker opens the exact Codex rollout under `$CODEX_HOME/sessions` (default `~/.codex/sessions`) or Claude transcript under `$CLAUDE_CONFIG_DIR/projects` (default `~/.claude/projects`) read-only. It uses timestamped assistant messages, tool activity and turn lifecycle records. A missing, ambiguous or unreadable transcript produces `unavailable`. Running status reflects the latest recorded turn state. The originating bot receives the sync through its existing webhook, independently of the turn notification ledger.

## app-server flow (preferred path)

`codex exec` threads are recorded with source `exec`, and the Codex desktop's thread list shows
interactive threads only, so exec runs never appear there. codex-app-run talks to
`codex app-server` over stdio instead, which produces normal interactive threads:

1. `initialize` with `clientInfo` (`RELAYBOT_CLIENT_NAME`) and `capabilities.experimentalApi`, then `initialized`.
2. Page through `project/list` to find a matching real root, preferring a single-root project. If the workdir is the root of a linked Git worktree (`--git-dir` differs from `--git-common-dir`) and no project has that exact root, resolve the main worktree root (the parent of the common `.git`) and match on it with the same ranking, using the main folder name. At an unmatched Git worktree root, call `project/create` with the folder name, its canonical root and the stable idempotency key `relaybot:<real path>`; for a linked worktree these are the main root's name and path, never the worktree's. The thread cwd stays the workdir. Skip creation for default and fallback directories. On creation failure, log the error and look up the fallback project. With no project match, omit `projectId`.
3. `thread/start` with `{cwd, threadSource: "user", projectId?, model?, sandbox?, config.model_reasoning_effort?}`.
   The server persists `projectId` for project-filtered queries. For a continuation, use `thread/resume` with the stored thread ID.
4. `thread/name/set` to `[<bot>] <first line of task>`.
5. `turn/start` with the prompt (and `effort` if configured).
6. Stream notifications: `item/completed` (an `agentMessage` item gives the latest reply),
   `turn/completed`, and `hook/completed` for the user's own hooks (logged only). Approval and user-input
   requests from the server are declined (runs are unattended) and recorded for the final `needs_auth` decision.

Exit codes: `0` turn completed, `1` failed after the server was up, `2` usage, `97` the app-server
could not be spawned or initialized, `130/143` killed. Ordinary runs fall back to `codex exec` on `97`.
A managed worktree needs the interactive thread and main project, so an unavailable app-server produces a failed event for both the initial launch and a resume.

Concurrency: while a run is writing a thread, the desktop cannot write to it ("active writer").
If the user continues the thread in the desktop, a later `resume` may fail until they close it there.

### Desktop project membership

In desktop build `26.1117.41037`, the local project sidebar reads `thread-project-assignments` from desktop state. In the bundled webview, `Pv8s.GT` builds the project history filter from assigned thread IDs, root hints, project root paths and their prefixes. `XyS0.ap` groups local threads by explicit assignment or workspace path. For managed worktrees it can also match the Git origin or common directory. Codex creates these under `$CODEX_HOME/worktrees` by default and can save an explicit assignment when starting the conversation. [Codex worktrees](https://learn.chatgpt.com/docs/environments/git-worktrees)

An isolated run with the same app-server project ID on three threads reproduced the local grouping. The desktop function included the main checkout and the managed-layout worktree. It included the sibling worktree after it received a desktop assignment for that thread. The app-server's `thread/list` project filter already returned the sibling.

The bundled app-server (`0.171.0-alpha.13`) exposes `projectId` on `thread/start` and `thread/metadata/update`. Its schema has no desktop membership or worktree-parent field. Setting `runtimeWorkspaceRoots` changes execution roots. Using the main checkout as `cwd` and a separate worktree environment also loses the execution directory on a cold resume in this version. Relaybot keeps the actual worktree as the thread cwd and logs a desktop link. See [usage](USAGE.md#running-the-scripts-by-hand) for filing an existing thread.

### Managed worktree creation

In the same build, `codex app-server generate-json-schema --experimental` exposes no worktree creation method or flag on `thread/start`. A live `worktree/create` request returned RPC error `-32600` (unknown variant). The CLI accepts `codex exec --worktree`, which starts an exec turn at detached HEAD. Running `codex --worktree app-server` was rejected. The desktop implements `create-worktree` in its own Git worker. Its inputs include `cwd`, `startingState` and `worktreesRoot`. The desktop tool named `create_worktree` is supplied by the host.

Relaybot uses the on-disk convention verified in this build.

1. Read `codexHome` from `initialize` and select or create the main root's project. Reserve a four-hex-digit directory under `<codexHome>/worktrees` and create a Git linked checkout named after the main folder. The slot contains the desktop marker `.codex-worktree-name`. Relaybot checks out the requested local branch, creating it from `HEAD` when necessary. Concurrent relaybot launches serialize Git creation for the same repository.
2. Send `thread/start` with the checkout's actual `cwd` and the main `projectId`. Record the checkout and session in the run directory. Match the desktop worker's `set-worktree-owner-thread` format by writing `{"version":1,"ownerThreadId":"<thread-id>"}` at `git rev-parse --git-path codex-thread.json` in the linked checkout. A separate `codex exec --worktree` probe produced the same directory shape and private owner file.
3. On resume, verify the linked checkout and its owner, then send the saved `threadId` to `thread/resume`. Before starting a turn, verify that both the thread's stored cwd and the server's effective cwd match the saved checkout. The main project root and the execution directory remain independent.

**Verification on 26.1117.41037.** An isolated main repository, Codex home and relaybot home exercised the launcher against the bundled executable. A loopback model fixture requested real shell commands. Three turns (start plus two resumes in fresh server processes) returned the same `pwd -P`, branch and Git common directory. All three loopback webhooks reported `done` and that checkout. Two `thread/resume` calls in one process and a third after restarting it also returned the same thread ID, project ID and cwd. Shell commands in each resumed thread confirmed the directory. The main project's `thread/list` included the thread.

The installed webview's `XyS0.ap` consumed the six thread/project snapshots and actual Git paths. With an empty desktop assignment map it grouped the worktree under the main root and emitted a root hint. `Pv8s.GT` included the thread using that hint. All six snapshots passed with only a shared Git common directory and again with an `origin` URL. A sibling checkout of the same repository was excluded in both cases.

## Claude Code CLI

`claude-run` selects the Claude backend by its executable name. It runs `claude -p` in the requested workdir with stream-json input/output and `--permission-prompt-tool stdio`. One user frame carries the UTF-8 task, preserving whitespace and line endings. The runner reads the session UUID from the CLI, saves it in `session`, and checks the UUID again on `--resume <uuid>`. The full reply comes from the terminal `result` frame. Codex model, effort, sandbox and desktop settings apply only to Codex.

A tool approval, `AskUserQuestion`, or MCP elicitation delivered as a control request stops the CLI while the request is outstanding. Relaybot offers the persistent choice for ordinary approvals identified by the CLI’s permission suggestions. Unclassified approvals, explicit ask rules, safety checks, connector interactions and denials remain reportable pauses. Relaybot records the reason as `needs_auth`, grants no permission, and lets Claude flush its transcript on termination. Structured permission denials, deferred tool calls and explicit account/authentication errors can also produce `needs_auth`. If a stop precedes the final result, `reply` is empty and `reply_file` is null. An unsuccessful or missing result, unexpected session ID, timeout or unexpected exit produces `failed`. A question expressed only in the final text is delivered as a normal reply. See the [Claude Code approvals interface](https://code.claude.com/docs/en/agent-sdk/user-input) and [print-mode lifecycle](https://code.claude.com/docs/en/headless).

A follow-up uses the same workdir and `claude --resume <uuid>`. New and resumed turns inherit local permissions unless `RELAYBOT_CLAUDE_SKIP_PERMISSIONS=1`. A structured ordinary tool approval can trigger the [installation-wide choice](USAGE.md#claude-each-task). If Claude requests interactive approval, the user can open that session locally to handle it.

## Desktop live refresh (undocumented, best-effort)

Without a nudge, the desktop only shows the new thread after a restart. codex-app-run connects to the
desktop's IPC socket `~/.codex/ipc/ipc.sock`. Frames are a 4-byte little-endian length followed by JSON.
It sends `initialize` (`clientType`), then a `broadcast` with method `thread-unarchived`, version `1`,
params `{hostId: "local", conversationId: <thread id>}`, and the desktop re-reads the thread. It does
this after `turn/start`, at most every 15 s on item completion, and at the end.

This is not a documented interface. It may change or stop working with any desktop update; failures are
ignored and only cost the live refresh.

## Codex turn status

`prompt.md` is the task file, byte for byte. relaybot appends no rules or markers and passes no
hooks, so the thread in the desktop reads exactly like a task the user typed, and continuing it by
hand there carries nothing from relaybot. Constraints (for example "don't push", "stop before a
login") belong in the task text, which the dispatching bot writes.

The turn's status comes only from system signals (process exit, signals, app-server requests and
turn notifications, Claude stream frames):

- the process exit: nonzero from codex-app-run or `codex exec` means `failed`;
- the app-server's requests: `item/commandExecution/requestApproval`, `item/fileChange/requestApproval`,
  `execCommandApproval`, `applyPatchApproval`, `item/permissions/requestApproval`,
  `item/tool/requestUserInput` and `mcpServer/elicitation/request`. Runs are unattended, so codex-app-run
  declines or refuses each one and records the first as the turn's pause (`turn-*/pending.json`,
  through `codex-notify <bot> needs_auth ...`). That makes the turn `needs_auth`;
- an empty final reply on a clean exit means `failed`.

### Final reply

Only a Codex `agentMessage` with `phase: "final_answer"` in the current turn is the reply; the last such
message wins. Commentary is never the reply, and a message after the final answer does not replace it.
An unphased message is used only when the turn has no final answer (servers that send no phases). If a
turn ends without a reply, its latest agent text is kept in `turn-*/partial.md`. Claude's reply is the
`result` frame; the latest assistant text is the partial. Reply files are written as bytes, so CRLF
line endings are preserved.

### Outcome and failure kind

`status` keeps its three values. `outcome` separates how the turn ended:

| `outcome` | `status` | meaning |
|---|---|---|
| `done` | `done` | the turn finished with a final reply |
| `needs_auth` | `needs_auth` (or `blocked`) | a pause was recorded |
| `interrupted` | `failed` | the turn was stopped: the runner got TERM/INT/HUP, the backend exited from a signal, or the Codex turn completed as `interrupted` |
| `failed` | `failed` | the turn ended with an error; `failure_kind` says which |

The launcher forwards a stop signal to the backend as TERM, waits for it and still sends the turn's
event. A stopped or failed turn keeps any partial text (`partial_reply_file`).

| `failure_kind` | source |
|---|---|
| `cli_missing` | the CLI could not be started (Claude spawn error, exec exit 126/127) |
| `auth` | the Codex turn failed with `codexErrorInfo: unauthorized` (Claude account problems are `needs_auth`) |
| `usage_limit` | the Codex turn failed with `usageLimitExceeded` |
| `agent_error` | the agent reported an error for the turn (other Codex turn errors, unsuccessful Claude result) |
| `timeout` | `RELAYBOT_MAX_SECONDS` was exceeded |
| `resume_mismatch` | the backend resumed a different session or checkout. Preflight mismatches are rejected synchronously before a new turn exists |
| `resume_failed` | the saved Codex thread could not be resumed (unknown thread, held by the desktop, missing worktree) |
| `start_failed` | the app-server was up but the thread, worktree or turn could not start |
| `no_reply` | a clean exit without a final reply |
| `crash` | any other nonzero exit (backend died, malformed stream, exec failure) |

`outcome` and `failure_kind` are `null` in older status files. Webhook delivery is tracked separately
and never changes the turn's status or exit code.

Everything else is `done`: the turn finished. Whether Codex completed the task, asked a question or got
stuck is in the reply text; the receiving bot reads it. relaybot never parses the reply.

At finalization `codex-relay-hook --result` (a plain helper, not a Codex hook) writes `status.json`.
A nonzero exit wins and keeps its code; then a recorded pause; then a missing reply (exit 1); else
`done`. `done` and `needs_auth` return 0. The exit code, `exit` file, final output line and webhook all
agree.

The `codex exec` fallback has no app-server requests (`codex exec` never asks for approval), so it
yields `done` or `failed`.

Older sessions that were started with the previous dispatcher rules may still call
`codex-notify <bot> blocked ...`; that is recorded like a pause and sent as `blocked`.

## Webhook events

Each runner posts exactly one event per launch (a new task or a resume), after the turn ends or the
runner exits. Pauses recorded during the turn are held until then. `codex-notify` POSTs JSON to the URL
in `$RELAYBOT_HOME/webhooks/<bot>.json`:

```json
{"event": "done", "run_id": "codex-run-AbC123xy", "run_dir": "/tmp/codex-run-AbC123xy",
 "workdir": "/path/to/repo", "ts": 1767240000,
 "message": "<first 1500 chars of the reply>",
 "session_id": "<thread id>", "exit_code": 0,
 "reply": "<final reply, up to 8000 chars>", "reply_truncated": false,
 "reply_file": "/tmp/codex-run-AbC123xy/last.md"}
```

Headers: `Content-Type: application/json`, `Authorization: Bearer <key>`, `X-Automation-Key: <key>`.

| field | meaning |
|---|---|
| `event` | `done`, `needs_auth`, `failed`, `handoff_sync`, `test` (`blocked` only from older sessions, see above) |
| `run_id`, `run_dir`, `workdir`, `ts` | the run directory's name and path, the agent's cwd, send time (unix seconds) |
| `message` | Up to 2000 characters. For `done`, the reply start. For `needs_auth`, the request and any reply start. For `failed`, the reason and the current turn's log tail. |
| `pause_kind` | For a structured Claude pause, the kind of request, such as `tool_approval`, `user_input`, `account` or `denial`. Older events may omit it. |
| `permission_question_turn` | Candidate Claude turn ID. The bot claims the question locally before offering a persistent permission choice. |
| `session_id` | Codex thread id or Claude session UUID, or `null` if none was created |
| `exit_code` | the runner's exit code for this launch (`0` for `done`/`needs_auth`) |
| `reply` | this turn's final agent message (`last.md`), first 8000 chars; `""` if there was none |
| `reply_truncated` | `true` when `reply` was cut; read `reply_file` for the rest |
| `reply_file` | path of `sync.md` for `handoff_sync`, otherwise `last.md` on the relaybot computer, or `null` when there is no reply |
| `turn_id`, `turn_seq`, `event_id` | the turn directory name, its 1-based number in the run, and `<run_id>/<turn_id>`, stable across resends |
| `outcome`, `failure_kind` | see [Outcome and failure kind](#outcome-and-failure-kind) |
| `turn_reply_file` | `turn-*/last.md`, this turn's immutable reply, or `null` |
| `partial_reply`, `partial_reply_truncated`, `partial_reply_file` | only for a stopped or failed turn with partial text: first 8000 chars and the `turn-*/partial.md` path |
| `resent`, `delivery_attempt` | only on a `/resend`: `true` and the attempt number |

The turn fields are present on run events from this version on; older events and `test`/`handoff_sync`
events omit them.

A `handoff_sync` event carries the snapshot in `reply` (first 8000 characters), the captured `session_id`, `handoff_at` and `synced_at` (Unix seconds), and `sync_status` (`done`, `running`, `interrupted`, `no_progress` or `unavailable`). The `message` describes the read result. The desktop snapshot has no runner exit code.

`test` events carry only `event, run_id, run_dir, workdir, message, ts`.

| event | when it fires | what the receiver does |
|---|---|---|
| `done` | the turn completed with a final reply and no pause was recorded | read `reply`: report the result, relay the agent's question, or say what blocks it |
| `needs_auth` | Codex requested approval/input or Claude reported one of the pause signals above | tell the user what the agent requested (`message`, `status.json` `reason`) and any final reply (`reply`); continue only after they agree |
| `failed` | nonzero exit (app-server error, interrupted, killed, exec failure, resume mismatch), or no final reply | report `outcome`, `failure_kind`, the reason and log tail, and any `partial_reply` |
| `handoff_sync` | the handoff timer fired or the user requested a manual sync | report desktop results and open issues in the originating chat. A no-progress event may stay quiet |
| `test` | `/relaybot-setup` or `relaybot-doctor --webhook-test` | confirm the webhook works |

Delivery requires a direct HTTP 2xx. For a failed `handoff_sync`, `codex-notify` exits nonzero
and skips the outbox. The run can be scheduled again with `/auto-sync on`.
For other events, redirects and delivery failures go to `$RELAYBOT_HOME/outbox.jsonl` without
credentials. Queuing preserves the task's exit code. Retries are manual.
A static macOS notification reports failures without task or destination details unless `RELAYBOT_LOCAL_ALERTS=0`.
`relaybot-doctor --pending` checks each retained turn’s delivery record, then counts unverified history separately.
Each launch has its own dedupe slot in `notified.jsonl`.

Each turn's event body is kept in `turn-*/event.json` and every attempt is recorded in
`turn-*/delivery.json` (`delivered`, `attempts`, `last_error` such as `HTTP 503` or an exception class
name, never a URL or key). While that turn is current, `status.json` mirrors it under `delivery`.
`<runner> /resend <run_dir> [turn-id] [--force]` posts the recorded event again to the run's original
bot (`origin.json`) with a fresh `ts`, `resent: true` and `delivery_attempt`. It never reruns the task,
defaults to the current turn, and refuses an event that was already delivered unless `--force` is given.

Each dispatching bot has one webhook routine shared by both runners. New bots use `relaybot-events`. Existing `codex-events` routines keep their name, prompt and webhook. Both prompts point to the same event handler in the `codex` skill.
