# agentdeck

Stream Deck "agent mode" for Claude Code: a daemon tracks sessions via hooks, a
scrum-master session spawns worker agents (tmux + git worktrees), and an OpenDeck
plugin shows state and answers permission requests. Phone approvals go through ntfy.

Stowed to `~/.local/bin/agentdeck-lib/` (code), `~/.local/bin/agentdeck` (CLI) and
`~/.config/systemd/user/agentdeckd.service`. `plugin/` is copied into
`~/.config/opendeck/plugins/` by ansible, not stowed.

- `agentdeckd.py` daemon on 127.0.0.1:9210; `workers.py` tmux/worktree management
- `agentdeck-hook` hook shim (fails open); `install-hooks` registers it in `~/.claude/settings.json`
- `agentdeck-mcp` stdio MCP server (spawn_agent, list_agents, read_output, send_message, stop_agent, get_pending_questions)
- `agentdeck-scrum` starts/attaches the scrum master (`ad-scrum` tmux session; Edit/Write disabled)
- `agentdeck list | watch | allow | deny`

Permission requests only block while something is attending (the Agents deck profile, or
`agentdeck watch`), or when the session is a worker and ntfy is configured. They don't fire at all in
auto/bypass permission modes. Optional auto-allow: `~/.config/agentdeck/policy.json`
(`allow_tools`, `allow_bash_prefixes`).

Phone: copy `config.example.json` to `~/.config/agentdeck/config.json` (chmod 600), pick an unguessable ntfy
topic, subscribe the phone to it. Allow/Deny buttons call back over the tailnet to a listener that serves only
the token-protected `/p/<id>/<token>/<allow|deny>` path.

Approvals: a worker's request goes to the scrum master first (it is pinged with fixed text only; request
contents are untrusted data it fetches via MCP). It can approve, deny or escalate within ~25s, else the request
falls to the human (deck, then phone). A deterministic floor in `agentdeckd.py` (`NEVER_BASH`, `NEVER_PATH`,
anything outside the worker's worktree, plus `never_delegate` in policy.json) is never delegated, and the
review tools refuse it. Decisions are logged: `agentdeck log`.

Workers are never auto-trusted: a worker stuck on Claude's folder-trust dialog shows as waiting on the deck.
