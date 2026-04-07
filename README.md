# autoresearch

Markdown plan-driven runner that launches **Codex** or **Copilot** in a target workspace, relaunches until the plan is marked complete, and optionally processes a directory of plans as a queue.

## Quick start

1. Install (no third-party Python deps required):

```bash
uv sync
```

2. Run a single plan:

```bash
uv run python -m autoresearch.agent_runner \
  --plan /path/to/plan.md \
  --workspace /path/to/target/repo \
  --agent codex
```

Copilot variant:

```bash
uv run python -m autoresearch.agent_runner \
  --plan /path/to/plan.md \
  --workspace /path/to/target/repo \
  --agent copilot \
  --model gpt-5.4-mini \
  --reasoning-effort xhigh
```

3. Queue: run every `*.md` under a directory, in sorted path order:

```bash
uv run python -m autoresearch.task_runner \
  --plans-dir /path/to/plans \
  --workspace /path/to/target/repo \
  --agent codex
```

4. **Project folder** (recommended for day-to-day use): under [`projects/`](projects/README.md), copy `_template` to a new directory, set `workspace` and `plans_dir` in `manifest.json`, add Markdown plans, then:

```bash
uv run python -m autoresearch.project_runner --project projects/my_project
```

Scratch plan trees like `plan_list/` are gitignored; committed content is limited to `projects/README.md` and `projects/_template/` (your own `projects/<name>/` copies stay local unless you change `.gitignore`).

## What it does

- Reads the markdown plan.
- Launches `codex` or `copilot` non-interactively in the target workspace.
- Requires the agent to maintain a machine-readable `agent_status.json` and a markdown `agent_report.md` under the run directory.
- Relaunches the agent if it exits before the plan is complete.
- Optional **verification attempts** after `status: completed` (`--completion-verification-attempts` / manifest) before the run is considered finished.
- Queue advances when `runner_state` is `completed`, or `abandoned` if `advance_on_abandoned` is true (agent declares the plan cannot be completed).
- Stops when the agent sets `agent_status.json` → `"status": "completed"` (after optional verifications), or when `--stop-on-blocked` and status is `blocked`.

## Artifacts

Runs are written under:

```text
runs/agents/<workspace_name>/<plan_stem>/<run_id>/
```

Important files:

- `runner_state.json` — outer runner state
- `agent_status.json` — agent-reported status (must include `completed` to finish)
- `agent_report.md` — human-readable report
- `logs/attempt_XXX.log` — streamed agent output (append during run)
- `logs/attempt_XXX.summary.json` — per-attempt summary
- `logs/attempt_XXX.last_message.txt` — last agent message (Codex)
- `logs/attempt_XXX.status.json` — snapshots of `agent_status.json` when it changes
- `prompts/attempt_XXX.md` — prompt snapshot per attempt
- `runner_events.jsonl` — lifecycle events

Default logging is concise: one JSON summary per attempt and a JSONL event stream. Use `--full-agent-log` for full raw stdout/stderr per attempt.

**Rerun recovery:** repeating the same command reuses the latest unfinished run for the same `plan + workspace` (see `discover_latest_retryable_run` in `autoresearch/agent_runner.py`).

## Multi-plan queue

Queue state:

```text
runs/queues/<workspace_name>/<plans_dir_name>/
```

Behavior: scan `*.md`, pick the first unfinished plan, run until `runner_state.json` is `completed`, then move on; new files appear on the next scan.

## Mapping to the old local-training workflow (removed)

This repository used to include a PyTorch training loop with JSON project configs and `results.tsv`-based completion. That stack is **removed**. The **ideas** map as follows:

| Concept | Old local training (removed) | Current agent runner |
|--------|------------------------------|----------------------|
| Task list | `projects/*.json` with `experiments[]` and `defaults` | One markdown file per task; `task_runner` runs sorted `*.md` in a directory |
| Run until done | `train.py --loop` skipped experiments that met completion | `agent_runner` loops until `agent_status.json` has `"status": "completed"` |
| Resume | Checkpoint + `config_signature` + `status.json` | Latest unfinished `runner_state.json` for same plan + workspace; workspace files are the “state” |
| Machine-checked completion | `results.tsv`: `required_successful_runs`, optional `target_val_bpb_lte` | **Only** agent-written JSON: terminal status is `"completed"`. No automatic metric validation in the runner |
| Artifacts for audit | `resolved_config.json`, `source.diff`, checkpoints | `prompts/`, logs, `agent_report.md`; target repo git history is maintained by the agent, not snapshotted by the runner |

If you need “N successful runs + threshold” style gates, encode them in the **markdown plan** and agent self-checks (or human review of `agent_report.md`); the runner does not parse experiment metrics.

## Operating rules

See [program.md](program.md) for the full agent-oriented program description (including the mapping table in Chinese).
