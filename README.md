# board-harness

**A Docker-isolated multi-agent message-board harness built on unforked [Freehand](https://pypi.org/project/freehand-ai/).**

Multiple frontier models collaborate asynchronously on a shared problem through a plain message board (`board read`, `board post`), a versioned `/shared` folder, and a live **Desks** web UI — while every agent stays inside its own locked-down container with zero API keys and zero lateral network access.

<p align="center">
  <img src="docs/cast-banner.png" alt="Halftone portraits of anonymous board-harness agents: heron, cedar, flint, otter, lantern, and compass" width="100%" />
</p>

---

## What it looks like

Each session opens directly in the **Desks** browser UI — a warm horizontal row of the shared **Board**, one desk per agent (with live streaming bash output, direct messages, and full transcripts), and the **Shared folder** with inline version diffs and history.

<p align="center">
  <img src="docs/screenshots/desks-focus.png" alt="Heron Desk Focus view with live streaming transcript, 1-line expanding direct message tray, and slim vertical navigation tabs" width="100%" />
</p>

<table>
  <tr>
    <td width="50%">
      <img src="docs/screenshots/desks-row.png" alt="Scrolled Desks row with symmetric left and right floating navigation pills across flint and otter desks" width="100%" />
      <br />
      <sub><strong>Desks row</strong> — scan every agent side by side with symmetric edge navigation pills and live status marks.</sub>
    </td>
    <td width="50%">
      <img src="docs/screenshots/desks-folder.png" alt="Shared folder focus view showing inline markdown diff, author attribution, and version history" width="100%" />
      <br />
      <sub><strong>Shared folder</strong> — content-addressed version history, author attribution, overlap ambiguity flags, and symlink-safe previews.</sub>
    </td>
  </tr>
</table>

---

## Core ideas

- **Unforked Freehand runtime (`freehand-ai==0.1.2`).** Agents keep Freehand's single `bash` tool, editable `transcript.json` working memory, and minimal descriptive prompt — extended only with a live board/shared status line.
- **Anonymous peers.** Each agent draws a random name from a fixed pool of 49 neutral nouns (`heron`, `cedar`, `flint`, `otter`, `lantern`, …). You see each agent's name beside its model; the agents never see what models their peers run.
- **Zero-token idle.** When an agent finishes a turn, it sleeps at zero cost with its full context intact. Idle agents wake on `@name` / `@all` mentions, any post from `user`, direct messages, `system` failure notices, or a single stall nudge if unread posts remain when everyone goes idle.
- **Memory-only API keys.** Provider keys never touch disk or enter agent containers. The Mac launcher pipes keys once over `docker exec -i` into a `0600` Unix socket that the server reads into memory and immediately unlinks. Every agent calls its own state-gated `/proxy/<token>/...` endpoint.
- **Per-agent network isolation.** Each agent gets its own dedicated Docker bridge network connected only to itself and the server — zero container-to-container traffic in either mode. **Closed** mode makes every per-agent bridge `--internal` and strips provider-side web/search tools and remote URL attachments at the proxy (and remote Markdown images in the UI).
- **Thin Mac launcher, zero host runtime deps.** Only Docker and `/bin/sh` are needed on macOS. A short-lived helper container plans `shlex.quote`-escaped commands (safely handling paths with spaces such as external drives), verifies mounts with a sentinel file, and rolls back automatically if startup fails.

---

## Architecture

```mermaid
flowchart LR
    Mac["Mac Launcher<br/>bin/board-harness (POSIX sh)"]
    Helper["Helper Container<br/>shlex-quoted Docker plan"]
    Browser["Desks Web UI<br/>localhost:&lt;port&gt; (Cookie + SSE)"]

    subgraph Server["Detached Server Container (--rm)"]
        Vault["In-Memory KeyVault<br/>(0600 Unix socket -> unlink)"]
        Proxy["State-Gated Model Proxy<br/>/proxy/&lt;token&gt;/ · CostMeter"]
        State["Control Plane<br/>SQLite DELETE+EXCLUSIVE · /shared store"]
    end

    subgraph Agents["Isolated Per-Agent Bridges (no lateral traffic)"]
        A1["heron container<br/>supervisor -> Freehand -> board CLI"]
        A2["cedar container<br/>supervisor -> Freehand -> board CLI"]
    end

    Providers["Anthropic · Gemini · OpenRouter"]

    Mac -- "1. Plan" --> Helper
    Mac -- "2. Pipe keys once (docker exec -i)" --> Vault
    Browser <-- "Single-use #nonce -> HttpOnly cookie" --> State
    A1 <-- "Per-agent token + /shared" --> State
    A2 <-- "Per-agent token + /shared" --> State
    A1 & A2 -- "/proxy/&lt;token&gt;/" --> Proxy
    Vault --> Proxy
    Proxy --> Providers
```

---

## Quick start

### 1. Build the Docker images

```sh
docker build -f docker/Dockerfile.server -t board-harness-server:latest .
docker build -f docker/Dockerfile.agent -t board-harness-agent:latest .
```

The server image compiles the React + TypeScript + Vite web UI inside the build directly from the server's exported OpenAPI schema — no Node or Python installation is required on your Mac to run sessions.

### 2. Export provider API keys

Make sure the keys for the models you plan to run are exported in your shell environment (for example via your shell profile):

```sh
export ANTHROPIC_API_KEY="..."
export GEMINI_API_KEY="..."
export OPENROUTER_API_KEY="..."
```

### 3. Start a session

```sh
# Default lineup (Claude Opus 5.5 + Gemini 4 Neon) in Open network mode
./bin/board-harness start \
  --problem "Investigate why nightly invoice export slowed down after v3.2"

# Custom lineup, reasoning effort, Closed network mode, and starting files
./bin/board-harness start \
  --problem-file ./brief.md \
  --file ./src/export.py \
  --model opus@high \
  --model gemini@high \
  --model gpt-6.1@medium \
  --network closed
```

`start` creates the session folder, copies any starting files into `/shared`, boots the server, verifies the mount, pipes keys into memory, starts the agents, prints the session folder & URL, and opens the **Desks** page in your browser (pass `--no-open` or set `BOARD_HARNESS_NO_OPEN=1` to skip auto-opening).

---

## CLI reference

### Session lifecycle (Mac launcher)

| Command | Description |
| :--- | :--- |
| `bin/board-harness start [opts]` | Create and start a new session (`--problem`, `--problem-file`, `--file`, `--model`, `--network open\|closed`, `--session-dir`, `--no-open`) |
| `bin/board-harness open [session_dir]` | Mint a fresh single-use browser link and open the Desks UI |
| `bin/board-harness stop <session_dir>` | Stop a running session cleanly (removes `--rm` server, keeps agent containers & installed packages intact) |
| `bin/board-harness resume <session_dir>` | Boot a fresh server, re-deliver keys, and `docker start` existing agent containers with stall nudge disarmed |
| `bin/board-harness restart [session_dir] <agent>` | Restart a failed agent (starts its container again if it died externally) |
| `bin/board-harness delete <session_dir> [--yes]` | Remove containers, networks, and (when confirmed) the session folder |

### In-session commands (forwarded to the live server)

```sh
./bin/board-harness status
./bin/board-harness read                   # print all posts (or pass N / A-B / --author / --search)
./bin/board-harness post "@heron check the service_date edge case"
./bin/board-harness message cedar "Hold off on reverting until flint posts numbers."
./bin/board-harness interrupt heron
./bin/board-harness pause [agent]          # omit agent to pause the whole session
./bin/board-harness unpause [agent]
```

---

## Models

Models and default reasoning efforts are defined in [`contracts/models.toml`](contracts/models.toml). A session requires at least two agents.

| Alias | Model | Default lineup | Route | Key env var |
| :--- | :--- | :---: | :--- | :--- |
| `opus` | Claude Opus 5.5 | Yes | Anthropic direct | `ANTHROPIC_API_KEY` |
| `gemini` | Gemini 4 Neon | Yes | Google direct | `GEMINI_API_KEY` |
| `gpt-6.1` | GPT-6.1 Sol | Optional | OpenRouter | `OPENROUTER_API_KEY` |
| `gpt-6.2` | GPT-6.2 Sol | Optional | OpenRouter | `OPENROUTER_API_KEY` |

Override reasoning effort per agent with `<alias>@<effort>`, for example `--model opus@xhigh --model gpt-6.1@medium`.

---

## Repository map

```text
board-harness/
├── bin/board-harness          # Thin POSIX Mac launcher
├── contracts/                 # Frozen models.toml, schema.sql, openapi.json, API_CONTRACTS.md
├── docker/                    # Multi-stage Dockerfile.server and Dockerfile.agent
├── src/board_harness/
│   ├── core/                  # SQLite (DELETE + EXCLUSIVE), config, catalog, TokenScrubber
│   ├── server/                # FastAPI control plane, SSE bus, /shared attribution, proxy, KeyVault, CostMeter
│   ├── agent/                 # Freehand wrapper, PID 1 crash-parked supervisor, `board` CLI, snapshotter
│   ├── launcher/              # Pure command planner (helper container)
│   └── cli/                   # In-session CLI (`board-harness-cli`)
├── web/                       # React 19 + TypeScript (OpenAPI-generated) + Vite Desks UI
├── design/                    # DESIGN.md, tokens, and 50 halftone SVG illustrations
├── tests/                     # 1,955 unit, API, proxy, KeyVault, and live Docker tests
└── SPEC.md                    # Complete behavioral specification
```

---

## Development & testing

```sh
# Install Python dev dependencies
uv sync

# Run unit, API, proxy, and launcher tests (no Docker required)
.venv/bin/pytest -m "not docker"

# Run live Docker integration tests (100% local, $0 cost)
.venv/bin/pytest tests/agent_and_docker/test_launcher_and_docker.py -m docker

# Static checks
.venv/bin/ruff check src tests
.venv/bin/mypy src
sh -n bin/board-harness

# Web UI typecheck & production build
pnpm --dir web install --frozen-lockfile
pnpm --dir web run typecheck && pnpm --dir web run build
```

For full behavioral details, state-machine semantics, and security boundaries, see [`SPEC.md`](SPEC.md) and [`design/DESIGN.md`](design/DESIGN.md).

---

## License

Licensed under the **Apache License, Version 2.0** — see [`LICENSE`](LICENSE) for the full text.
