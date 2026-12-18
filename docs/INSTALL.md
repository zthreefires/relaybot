# Install

Requirements: macOS or Linux, `bash`, `python3` (3.8+), a signed-in CLI for each target you use (Claude Code, Codex CLI or the Codex/ChatGPT desktop app), and a personal agent that can run shell commands on that computer and has webhook routines
(built for Grok Bot).

1. Clone and install the scripts (default prefix `~/bin`; re-running updates them):

   ```bash
   git clone https://github.com/zthreefires/relaybot.git
   cd relaybot
   ./install.sh                 # or ./install.sh --prefix ~/.local/bin
   ```

   This copies `all-run`, `agent_registry.py`, `claude-run`, `claude-stream-run`, `claude_preference.py`, `desktop_handoff.py`, `handoff_sync.py`, `session_progress.py`, `relaybot_files.py`, `relaybot_routes.py`, `codex-run`, `codex-app-run`, `codex-notify`, `codex-relay-hook`, `relaybot-doctor`,
   creates `~/.config/relaybot/` (mode 700) with `webhooks/`, and creates `config.env` from
   `config.example.env` if it does not exist.

2. Edit `~/.config/relaybot/config.env` (all optional): model, effort, default workdir, repos root,
   binary paths. See [Configuration](#configuration).

3. For Codex desktop runs, in the Codex desktop app, create a project whose root is your default workdir
   (`RELAYBOT_DEFAULT_WORKDIR`, default `~/Documents/relaybot`). Unmatched non-repository workdirs can use this fallback. Git repository roots get their own project. Isolated Codex tasks use the main repository's project and Codex's managed worktree directory. A preexisting `~/Documents/codex-for-grok` project is preferred as fallback when both root settings are unset. [Worktree usage](USAGE.md#isolated-codex-tasks)

4. Check: `relaybot-doctor` (read-only). From a clone, `tests/selftest.sh` runs an offline end-to-end
   test with stub Codex exec/app-server, Claude CLI and a local webhook. Pass an installed prefix to test that copy, e.g. `tests/selftest.sh ~/bin`.

5. Install `skills/codex/SKILL.md`, `skills/claude/SKILL.md`, `skills/self/SKILL.md`, `skills/handoff/SKILL.md`, `skills/auto-sync/SKILL.md`, and `skills/relaybot-setup/SKILL.md` into your agent. Then,
   in each bot that should dispatch to either target, send `/relaybot-setup` once. It checks installation and sign-in for both CLIs and tests their shared webhook. New bots get one `relaybot-events` routine. Setup reuses an existing `codex-events` routine as is. A missing or signed-out CLI can be added later by rerunning setup.

## Configuration

Environment variables win over `config.env`. All keys are optional.

| key | default | meaning |
|---|---|---|
| `RELAYBOT_HOME` | `~/.config/relaybot` | config dir: `config.env`, `webhooks/`, `outbox.jsonl` (env only) |
| `RELAYBOT_CODEX_BIN` | desktop-bundled codex, else `codex` on PATH | Codex binary |
| `RELAYBOT_CLAUDE_BIN` | `claude` on PATH, then `~/.local/bin/claude` | Claude Code binary with print mode, stream-json and stdio permission requests |
| `RELAYBOT_CLAUDE_SKIP_PERMISSIONS` | unset | Inherit local permissions. A skippable tool approval can trigger a one-time choice for this installation. A saved `0` keeps local permissions and suppresses the question. A saved `1` adds `--dangerously-skip-permissions` on new and resumed turns. |
| `RELAYBOT_MODEL` | Codex default | model |
| `RELAYBOT_EFFORT` | Codex default | reasoning effort |
| `RELAYBOT_SANDBOX` | Codex configuration | optional Codex sandbox override |
| `RELAYBOT_DEFAULT_WORKDIR` | `~/Documents/relaybot` | workdir for tasks tied to no project (`codex-run <bot> - ...`) |
| `RELAYBOT_PROJECT_FALLBACK_ROOT` | configured default workdir, else existing codex-for-grok or default project | desktop project root used when no project matches |
| `RELAYBOT_REPOS_ROOT` | `~/Developer` | where existing clones live (`<root>/<repo>`); read by the `codex` skill |
| `RELAYBOT_RUN_ROOT` | `/tmp` | parent of run dirs |
| `RELAYBOT_EXTRA_PATH` | empty | prepended to PATH for the runners |
| `RELAYBOT_PYTHON` | `python3` on PATH | interpreter for the helper scripts |
| `RELAYBOT_CLIENT_NAME` | `relaybot` | client name reported to Codex |
| `RELAYBOT_MAX_SECONDS` | none | optional cap per turn |
| `RELAYBOT_HANDOFF_AUTO_SYNC` | 1 | Schedule a desktop sync after each successful macOS handoff. Set 0 to disable automatic scheduling and delivery globally. |
| `RELAYBOT_HANDOFF_SYNC_HOURS` | 12 | Hours from the latest successful handoff to its one-shot desktop sync |
| `RELAYBOT_LOCAL_ALERTS` | `1` | Set to `0` to disable best-effort macOS delivery failure notifications. |
| `RELAYBOT_FORCE_EXEC` | empty | skip app-server for ordinary Codex runs (env only). Managed worktree runs require app-server and fail when this is set. |

Webhook files: `~/.config/relaybot/webhooks/<slug>.json`, mode 600, shaped like
[`examples/webhook.example.json`](../examples/webhook.example.json). `/relaybot-setup` writes them for you.
Keep the directory private (700), use owned regular files (600) and never commit them. The webhooks directory may be an owned symlink to a private directory owned by the same user. Individual registration files must be regular files.
Existing three-field files still work by slug. Add the optional `agent_id` from the dispatching bot’s system profile path only after a test reaches its own chat. Replace the example UUID or omit it. Optional `aliases` is a list of explicit alternative display names. Inspect `relaybot-doctor --list-bots` locally for duplicate IDs and ambiguous names. [Routing and recovery](USAGE.md#choosing-the-webhook-route)

## Uninstall

Disable outstanding handoff timers with `/auto-sync off` before removing the installed scripts from the prefix and `~/.config/relaybot/`. relaybot
passes no Codex hooks; installs from before this change may have left a relaybot hook trust entry under
`[hooks.state]` in `~/.codex/config.toml`, which is now unused and can be deleted.
