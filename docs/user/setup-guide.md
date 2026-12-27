# Nightshift — Setup Guide

This guide brings Nightshift up from nothing on a single machine or VM, then shows how to add a second worker (same box or another one).
For the full list of every knob, see the [Configuration Reference](configuration-reference.md).

## What you are running

Nightshift is three cooperating pieces:

- **Manager** (`just manager`, default `:8800`) — owns the queues, the canonical briefs, the centralized config, Postgres-backed state and stats, the landing locks, and the git authority. It serves the operator UI and the worker/operator HTTP API.
- **Worker** (`just worker`, worker UI default `:8810`) — polls the manager for work, executes each task with the backend selected by the task's resolved `provider/model` id, validates it, then squash-submits the result for the manager to land. It also serves a minimal worker UI (Now + History).
- **Operator UI** — served by the manager at `:8800`; this is the product surface, where you add tasks, watch runs, compare backends, and configure routing.

Routing is pull-based: a worker advertises its capabilities (queues, priorities, models, MCP connectors) on every poll, and the manager hands back the first runnable task that fits.

```mermaid
flowchart LR
  op["Operator (browser)"] -->|"HTTP :8800"| mgr["Manager\nqueues · state · git authority"]
  w1["Worker A\nbackend + capabilities"] -->|"poll / submit"| mgr
  w2["Worker B"] -->|"poll / submit"| mgr
  mgr -->|"squash to main"| repo["canonical main"]
```

## Prerequisites

- The repo is cloned and its Python environment is installed: `just install` (== `uv sync`, creates `.venv`). To provision a fresh Ubuntu VM from scratch, see [`provision.sh`](../../provision.sh).
- At least one backend's tooling is available on the worker machine (you only need the ones whose models you advertise):
  - `claude-code` — the `claude` CLI on `PATH`, logged in with `claude login` (subscription billing). An `ANTHROPIC_API_KEY` is **not** its credential; see [Claude billing](configuration-reference.md#claude-billing).
  - `cursor` — the `cursor-agent` CLI on `PATH`.
  - `antigravity` — the `agy` CLI on `PATH`, with an authenticated Google account (`agy` login).
  - `anthropic` — `ANTHROPIC_API_KEY` set (single-shot API backend, no CLI).
  - `ollama` — the `ollama` CLI on `PATH` (a local daemon at `http://localhost:11434`).
  - `ollama-cloud` — `OLLAMA_API_KEY` set (cloud-hosted models on `ollama.com`).
- **Postgres is recommended but optional.** With a DSN (`NIGHTSHIFT_PG_DSN`) the manager persists state durably and every browser converges on the same source of truth. Without one it falls back to an in-memory store — fine for a quick try, but state is lost on restart and there is no cross-restart history. A clean Nightshift-only database is the default posture (point `NIGHTSHIFT_PG_DSN` at an existing database if you want to share one).

## The workspace

Everything Nightshift touches at run time lives under a single **workspace** directory — the value passed as `--workspace` to the manager and each worker.
The workspace parents every git repo your workers operate on (each a direct child, e.g. `<workspace>/my-project/`), the `nightshift-tasks/` content-store repo (briefs + queue config), and the runtime dirs (`.worktrees/`, `.nightshift/`).
Settings live in `<workspace>/.nightshift/{manager,worker,player}.json`; secrets in `.env`.

Because the config files live *inside* the workspace, the workspace itself is **not** a config key (that would be circular).
It is set, in precedence order:

1. `--workspace <dir>` on the command line (highest), then
2. `NIGHTSHIFT_WORKSPACE` from `.env` / the environment — read by the `just` recipes, which forward it as `--workspace`, then
3. the repo dir (`just`'s own directory) when neither is set.

`just manager` / `just worker` already forward `--workspace "$NIGHTSHIFT_WORKSPACE"` (falling back to the repo dir), so the simplest way to pin it is one line in the repo-root `.env`:

```bash
# Absolute path (or $HOME/...) — a literal "~" is not expanded by the justfile.
NIGHTSHIFT_WORKSPACE=$HOME/workspaces
```

The operator UI shows the bound workspace read-only (it is fixed for the life of the process); change it here and relaunch.
For a manager and a co-located worker on one box, point both at the same directory.

> **Where `.env` is read from.** There are two `.env` locations, and they cooperate:
> the `justfile` loads the `.env` at the **repo root** before running any recipe (this is where `NIGHTSHIFT_WORKSPACE` must live, since it is needed to *find* the workspace), and each entry point additionally loads `<workspace>/.env` at startup (real environment variables win).
> When the workspace *is* the repo dir — the default — they are the same file.
> When they differ, put launch vars in the repo-root `.env` and keep secrets in either; the workspace `.env` is the one `just init` scaffolds.

## Quickstart — everything on one machine

This runs the manager and one worker co-located on a single box.

### 1. Configure the environment

Put secrets and launch vars in `.env` at the repo root (copy [`.env.example`](../../.env.example), or let `just init` scaffold one in the workspace):

```bash
# The workspace that parents your target repos + the nightshift-tasks content
# store (see "The workspace" above). Shared by the manager and co-located worker.
NIGHTSHIFT_WORKSPACE=$HOME/workspaces

# Where workers find the manager (also used by a co-located worker).
NIGHTSHIFT_MANAGER_URL=http://localhost:8800

# Durable state (recommended). Nightshift's own DSN — a clean, dedicated DB.
# Omit to use the in-memory fallback.
NIGHTSHIFT_PG_DSN=postgresql://nightshift:nightshift@127.0.0.1:5432/nightshift

# Backend credentials — only for API-billed paths (anthropic/ models, the
# harness's anthropic vendor, claude_billing: api). claude-code uses the
# CLI's own login; leave this unset on a subscription box.
#ANTHROPIC_API_KEY=sk-ant-...
```

If you expose the manager beyond localhost, also set a shared secret on both sides (see step 6 and the reference): `NIGHTSHIFT_SHARED_SECRET=...`.

### 2. Scaffold the config files

Run `just init` to create `<workspace>/.nightshift/{manager,worker,player}.json` from the shipped templates (and a workspace `.env` from `.env.example` if one is absent):

```bash
just init
```

Then edit the files to taste. The templates carry sensible defaults; see the [Configuration Reference](configuration-reference.md) for every knob.

### 3. Put a target repo in the workspace

Clone (or move) the repo you want Nightshift to work on as a **direct child** of the workspace:

```bash
git clone git@github.com:you/my-project.git "$NIGHTSHIFT_WORKSPACE/my-project"
```

Repos are always addressed by their bare child name (`my-project`), never by absolute path.
Each queue binds to a repo in its queue config (editable in the operator UI); a task can override it with `repo:` frontmatter.

The `nightshift-tasks/` content store (briefs + queue config) is created on demand when you add the first task.
Make it a git repo if you want briefs version-controlled — the manager then commits brief/config churn automatically (local commits only, no remote needed):

```bash
git init "$NIGHTSHIFT_WORKSPACE/nightshift-tasks"
```

### 4. Create the schema (Postgres only)

Nightshift carries its own migrations under `src/nightshift/assets/migrations/`, applied by the repo's `just migrate` recipe against `NIGHTSHIFT_PG_DSN`:

```bash
just migrate
```

It is idempotent (tracked in `_meta.schema_migrations` in that database) and errors out if `NIGHTSHIFT_PG_DSN` is unset. Skip it if you are using the in-memory fallback.
`just rollback` reverses the migrations newest-first (drops the `nightshift` schema).

> The migrations are plain SQL with `-- migrate:up` / `-- migrate:down` sections, so on a host without `just` you can apply the up-sections of each file in filename order with `psql`.

### 5. Start the manager

```bash
just manager        # binds :8800 (override: just manager 8801)
```

Open `http://localhost:8800` — that is the operator UI.
Wait for the `Uvicorn running on …` line before starting a worker.

### 6. Start a worker

> **The manager must be running first.** The worker checks in with `NIGHTSHIFT_MANAGER_URL` immediately on startup; if the manager isn't up yet, the worker will crash with `httpx.ConnectError: [Errno 111] Connection refused`.

In a second terminal, declare the worker's identity and capabilities in `<workspace>/.nightshift/worker.json` (committed; per-box overrides come from env).
Models are **provider-qualified** — `provider/model` — and the provider prefix picks the backend per task:

```json
{
  "worker_id": "vm-1",
  "manager_url": "http://localhost:8800",
  "models": ["claude-code/claude-sonnet-4-6", "claude-code/claude-opus-4-8"],
  "mcps": []
}
```

```bash
just worker         # polls the manager; worker UI on :8810
```

The same settings can come from `NIGHTSHIFT_*` environment variables instead (env wins over `worker.json`); see the reference.

### 7. Add work and watch it run

In the operator UI (`:8800`): add a task to a queue, and the worker will pick it up on its next poll, run it in a git worktree, validate, and submit. The manager squashes the result onto the target repo's `main` under its landing lock. The worker's own UI at `:8810` shows what it is doing now plus its local history; the manager's Workers page shows all workers, per-backend/model/queue stats, advertised capabilities, and blocked tasks.

> The full recipe list is `just --list`; the day-to-day ones are `manager`, `worker`, `worker-headless`, `restart`, `migrate` / `rollback`, `init`, and `validate`.

### 8. Repeat a task

Set *Repeat* in the task form to run a task on an interval or at set times.
It then appears under *Scheduled* on that playlist's Up Next screen, and each time it is due it queues an ordinary task there.

If a run fails, the schedule pauses until that run succeeds or you re-activate it.
If runs were missed, one run catches up.

### 9. Review the code on a schedule

Each playlist has a *Janitor*, which is off until you turn it on in the playlist's info page (Playlists → the playlist → *Get info*).
Its first run lists what is worth reviewing in the repository. Each later run reviews the part that has waited longest and lands nothing.

What it finds waits under *FINDINGS* on Up Next, and stays there until you act on it.
*Promote* or drag a finding to UP NEXT to make it an ordinary task, or remove it, and the Janitor will not report it again.
With *Auto-promote* on, findings go straight to UP NEXT with their recommended answers accepted. Those that need a decision and recommend none arrive disabled.
A finding tagged *Needs decision* opens with a question, and its row shows the recommended answer.
*Accept decision* in its menu, or *ACCEPT* on its page, takes that answer, and *Accept and Promote* also moves the finding to UP NEXT. To give another, write it in the brief and choose *Decided*. Either way it then promotes like the others.
*Promote all* leaves out findings that wait for a decision; *Accept and Promote all* accepts every recommended answer and moves those too.

The schedule, the number of areas and findings per run and the inventory are on the same page.
Each run reviews its areas three times: once for drift, hidden faults and weak tests, then a stricter *Thermo review* for correctness, security and structure, then a *Cleanup review* for code to delete, merge, simplify or split.
The last two have their own limits on findings and can be turned off there.
*Discover* fills the inventory from the repository, also before you turn the Janitor on, so that you can edit it first.
Use it again when the repository has grown: it adds what is missing and leaves your rows alone.
*Disable* keeps a row but skips it in every run until you choose *Enable*.
The model is *Janitor model* in Settings → Models, and changing it needs a manager restart.

### 10. Review the numbers on a schedule

Below the Janitor on the same page is the *Quant review*, also off until you turn it on.
It works like the Janitor but asks only whether the numbers are right: formulas and algorithms, trade pricing, EV and R, options, scenarios, projections, sizing and risk, backtests, and the research, models and theses in the repository.
Each finding shows the worked example that proves it.

It has its own switch, schedule, limits, priority, auto-promote, instructions and inventory, and its first run lists only what has numbers to check.
Its findings wait under *FINDINGS* with the Janitor's, tagged *Quant review*, and keep the tag when promoted.
Each reviewer is told what the other has already filed.
With both on, *Run now* above the findings asks which one to start.
The model is *Quant review model* in Settings → Models, and changing it needs a manager restart.

It reviews what is in the repository.
To include theses or research kept in a database, name a read-only HTTP API for them under *Extra instructions*, with its address and paths, and then use *Discover* to add a row for each item.
The worker's machine must be able to reach that address.
The review is told to send only `GET` requests to the paths you name; nothing else enforces that, so prefer an API that cannot write.
If the API does not answer, the run fails and the schedule pauses, so that nothing is recorded as reviewed unread.
A mistake in stored text arrives as a decision with a suggested edit: make the edit yourself and then remove the finding, because a task cannot change the database.
New rows are reviewed after the ones already waiting.

## What one worker runs at once

A worker runs one ordinary task and one scheduled run (such as the Janitor or the Quant review) at the same time.
Scheduled runs take turns among themselves, and so do ordinary tasks.
The Workers page and the worker's own Now page list everything that is running.
Expect up to two agents at once per worker, and allow for that in its machine and model limits.

## Add a second worker

The point of a second worker is to run more tasks in parallel, or to compare backends/models head-to-head on the same queue. The manager treats each worker as independent and routes by the capabilities each one advertises.

### Same box

A second co-located worker shares the manager's workspace — the same target repos and `nightshift-tasks/` store — so it only needs a distinct **identity** and **worker-UI port**. Each task runs in its own git worktree and the manager serializes landing per repo, so co-located workers can share the workspace's repo clones safely.

Because `worker.json` is read from the shared `<workspace>`, give the second worker its distinguishing knobs as environment variables when you launch it (the environment wins over `worker.json`):

```bash
NIGHTSHIFT_WORKER_ID=vm-2 \
NIGHTSHIFT_WORKER_MODELS=cursor/claude-opus-4-8,cursor/gpt-5.5 \
just worker 8811        # second worker UI on :8811 (the CLI arg overrides ui_port)
```

Both workers now poll the same manager. Because the first advertises `claude-code/*` models and the second `cursor/*` models, the manager can compare the backends on identical tasks — the Workers page breaks down turns/tokens/cost per worker, backend, and model.

### A second (or remote) machine

1. Clone and install the repo on the new machine; make sure its backend tooling and credentials are present.
2. Point it at the manager and give it an identity in `.env` or `.nightshift/worker.json`:

```bash
NIGHTSHIFT_MANAGER_URL=http://manager-host:8800
NIGHTSHIFT_WORKER_ID=box-2
NIGHTSHIFT_WORKER_MODELS=antigravity/gemini-3.1-pro-high,antigravity/gemini-3.5-flash-low
# Must match the manager's secret if one is set:
NIGHTSHIFT_SHARED_SECRET=...
# Cross-machine landing: the git remote (resolved in each repo) this worker
# publishes its validated task branch to for the manager to fetch + land.
NIGHTSHIFT_RENDEZVOUS_REMOTE=origin
```

3. Start the worker:

```bash
just worker
```

Expose the manager's `:8800` to the worker's network and protect it with `NIGHTSHIFT_SHARED_SECRET` (the worker sends it as the `X-Nightshift-Secret` header on every call).

#### Cross-machine landing (the rendezvous remote)

Co-located workers share the manager's workspace, so the manager can squash the worker's branch directly. A worker on a *different* machine has its own clones, so its commits must reach the manager over git. Set `NIGHTSHIFT_RENDEZVOUS_REMOTE` (default `origin`) on both sides and the flow becomes:

1. The worker runs and **validates** the task (validation is the trust boundary), then pushes its branch to the rendezvous remote as `refs/heads/<prefix>/<queue>/<task>` and submits `branch_ref` + `head_sha` over the API. The `<prefix>` is the manager's `wip_ref_prefix` (default `nightshift-wip`), handed to the worker in the work order.
2. The manager fetches that ref into its own clone, verifies the tip matches `head_sha` (fail-closed on any mismatch), then runs its normal squash/drift/conflict landing. It prunes the WIP ref once consumed and keeps it on conflict for a resolve re-fetch.
3. The manager stays the **sole** writer of `main` and the sole PR author. A worker only ever pushes `<prefix>/*`.

Credentials: give each worker push access scoped to `<prefix>/*` only — never `main` or `task/*`. On GitHub use a deploy key/token plus branch protection on `main`; on a bare rendezvous host use a `pre-receive` hook rejecting writes outside `refs/heads/<prefix>/*`. Leave `NIGHTSHIFT_RENDEZVOUS_REMOTE` unset on a worker that shares the manager's workspace (co-located) — it then publishes nothing and the manager squashes locally as before.

The WIP namespace is configurable via the top-level `wip_ref_prefix` key (editable in the manager Settings UI as "Branch prefix"). It's read at launch, so a change applies on the next manager restart — and the credential scope above must move with it (`<new-prefix>/*`).

In `pr` landing mode the manager keeps `origin/main` authoritative: it resyncs its local `main` to `origin/main` before pinning each task's base and before each squash, so its local `main` and `origin/main` never diverge after GitHub re-squashes the merged PR. A task can force PR mode regardless of the manager default with `make_pr: true` in its brief frontmatter. See the [cross-machine landing spec](../spec/remote-landing.md) for the full design.

## Targeting work at specific workers

Two mechanisms let you steer tasks:

- **Capability matching (automatic).** Pin a brief's `model:` to an id only one worker advertises, or declare `mcp:` connectors only one worker has, and the task self-routes there. If no live worker can serve it, the manager marks it blocked with a specific reason on the Workers page.
- **Queue dedication (manager-side).** On the Workers page, bind a queue to one or more worker ids: that queue's tasks are then offered only to those workers, while they still serve their other queues. Combined with a worker configured *without* certain MCP connectors, this fences a sensitive queue by configuration alone.

## Common operations

| Goal | Command |
|---|---|
| Scaffold workspace config | `just init` |
| Start the manager | `just manager [port]` |
| Restart the manager | `just restart [port]` |
| Start a worker | `just worker [ui-port]` |
| Run a worker with no UI (loop only) | `just worker-headless` (or `python -m nightshift.worker --workspace <dir> --no-ui`) |
| Apply Nightshift DB schema | `NIGHTSHIFT_PG_DSN=… just migrate` |
| Lint + tests | `just validate` |
| End-to-end smoke test | `just smoke` (see [`docs/topics/smoke-test.md`](../topics/smoke-test.md)) |
| Kill orphaned nightshift processes | `just expunge` |

## Troubleshooting

- **Worker crashes with `Connection refused` on startup.** The manager isn't running (or hasn't finished binding its port yet). Start the manager first (`just manager`) and wait for its `Uvicorn running on …` message before launching workers. If the manager *is* running, check that `NIGHTSHIFT_MANAGER_URL` in `.env` (or `manager_url` in `worker.json`) points to the correct host and port.
- **Tasks stay pending.** Check the Workers page for blocked reasons. A pinned `model:` or declared `mcp:` with no live worker advertising it will block until a matching worker checks in.
- **A worker never appears.** Confirm `manager_url` is reachable from the worker and the `NIGHTSHIFT_SHARED_SECRET` matches on both sides. Also confirm the worker actually advertises models: a model is only advertised when its provider's backend is available on that box (CLI on `PATH`, or the credential set).
- **Two workers fight on one box.** They must have distinct `worker_id` and `ui_port` (pass the port as `just worker <port>` or `NIGHTSHIFT_WORKER_UI_PORT`).
- **State resets on restart.** You are on the in-memory fallback; set `NIGHTSHIFT_PG_DSN` and run `just migrate` for durable state.
- **Settings UI shows no fields.** The workspace is missing `.nightshift/manager.json` (or `worker.json` / `player.json`). Run `just init` to scaffold them from the shipped templates.
- **Every run fails validation immediately.** The default validate command is `just validate` and the default environment preflight is `uv sync --frozen` — both assume a `just`/`uv`-based target repo. Set the queue's `validate` / `preflight` (or the manager-wide `validate`) to your repo's own commands; an empty string disables the step.
- **Cross-machine task errors with `publish_failed`.** The worker validated but could not push to its `rendezvous_remote`. Confirm the remote name resolves in the target repo on the worker and that its credential may push `<wip_ref_prefix>/*` (default `nightshift-wip/*`). Nothing lands; the branch is kept for a retry.
- **Cross-machine land is rejected (`merge_rejected`).** The fetched branch tip did not match the submitted `head_sha` (or no `rendezvous_remote`/`head_sha` reached the manager) — a fail-closed refusal so unverified content never lands. The WIP ref is kept; the next attempt re-fetches and re-verifies. A transient fetch error instead fails *recoverable* and is retried.
