# agent-guardrails

Six lightweight, zero-dependency safety and orchestration rails for running parallel AI coding agents without babysitting.

Built with Python 3.11+ stdlib (`sqlite3`, `fcntl`, JSON hooks). No background daemon bloat, no popup spam.

## Included tools

| Tool | What it prevents | Hook / Mode |
| --- | --- | --- |
| `safety-gate` | Force pushes, `git reset --hard`, `DROP DATABASE`, destructive `rm -rf` on vaults, unapproved email/Stripe API mutations | `PreToolUse` stdin JSON |
| `quota-guard` | Lookup subagents cloning expensive parent models; undetected context bloat past 80K-250K tokens | `PreToolUse` + `PreInvocation` |
| `repo-lock` | Two parallel agents committing or deploying the same repo concurrently (with dead-PID & TTL auto-recovery) | CLI (`acquire` / `release` / `status`) |
| `chat-badges` | Losing track of which open agent tabs are working, waiting on approval, stalled, or finished | Hook + `--scan` |
| `ceo-inbox` | Asking 12 open tabs what needs attention; consolidates idle chats into `punch_list`, `building`, and `done` | CLI read-only scanner |
| `post-edit-lint` | Unformatted Python/JS/TS diffs after agent edits | `PostToolUse` (`ruff` + `biome`) |

## Architecture

```mermaid
flowchart LR
  CALL["Agent Tool Call"] --> SG["safety-gate<br/>(blocks destructive commands & vaults)"]
  CALL --> QG["quota-guard<br/>(routes lookups to fast models + context watch)"]
  SG --> ALLOW["Execute Safely"]
  QG --> ALLOW
  ALLOW --> LINT["post-edit-lint<br/>(ruff / biome)"]
  ALLOW --> LOCK["repo-lock<br/>(cross-agent deploy lock)"]
```

## Quickstart

```bash
git clone https://github.com/shinnjr/agent-guardrails.git
cd agent-guardrails
pip install -e .
```

Copy `examples/guardrails.example.json` to `~/.config/agent-guardrails/config.json` (or point `AGENT_GUARDRAILS_CONFIG` at it) to customize protected directories and subagent routing.

```bash
# Cross-agent deploy lock (auto-expires dead PIDs and after 10 min)
repo-lock acquire my-repo --wait 60
repo-lock release my-repo

# Test safety gate from stdin
echo '{"toolCall":{"name":"run_command","args":{"CommandLine":"git push --force"}}}' | safety-gate

# Scan open chats read-only
ceo-inbox --days 7
```

## Verification

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

All Rights Reserved (Source-Available, View-Only). See [LICENSE](LICENSE).
