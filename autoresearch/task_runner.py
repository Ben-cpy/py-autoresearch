from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent_runner import atomic_write_json, run_loop, sanitize_name


def utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class QueuePaths:
    queue_dir: Path
    state_path: Path
    plans_root: Path


def resolve_queue_paths(plans_dir: Path, workspace: Path) -> QueuePaths:
    queue_dir = (
        Path(__file__).resolve().parents[1]
        / "runs"
        / "queues"
        / sanitize_name(workspace.name)
        / sanitize_name(plans_dir.name)
    )
    return QueuePaths(
        queue_dir=queue_dir,
        state_path=queue_dir / "queue_state.json",
        plans_root=queue_dir / "plans",
    )


def load_queue_state(path: Path) -> dict[str, Any]:
    if path.exists():
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    return {
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "plans": {},
        "current_plan": None,
    }


def save_queue_state(path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now()
    atomic_write_json(path, state)


def discover_plans(plans_dir: Path) -> list[Path]:
    root = plans_dir.resolve()
    out: list[Path] = []
    for path in root.rglob("*.md"):
        if not path.is_file():
            continue
        if path.name.lower() == "readme.md":
            continue
        out.append(path.resolve())
    return sorted(out)


def plan_run_dir(queue_paths: QueuePaths, plans_dir: Path, plan_path: Path) -> Path:
    relative = plan_path.resolve().relative_to(plans_dir.resolve())
    relative_parts = [sanitize_name(part) for part in relative.parts[:-1]]
    plan_name = sanitize_name(relative.stem)
    return queue_paths.plans_root.joinpath(*relative_parts, plan_name)


def is_plan_completed(run_dir: Path) -> bool:
    state_path = run_dir / "runner_state.json"
    if not state_path.exists():
        return False
    try:
        with state_path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
    except Exception:
        return False
    return state.get("status") == "completed"


def is_plan_finished(run_dir: Path, *, advance_on_abandoned: bool) -> bool:
    """True if the queue should advance past this plan (completed, or abandoned when allowed)."""
    state_path = run_dir / "runner_state.json"
    if not state_path.exists():
        return False
    try:
        with state_path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
    except Exception:
        return False
    status = state.get("status")
    if status == "completed":
        return True
    if status == "abandoned" and advance_on_abandoned:
        return True
    return False


def update_known_plans(state: dict[str, Any], plans_dir: Path, queue_paths: QueuePaths, plans: list[Path]) -> None:
    known = state.setdefault("plans", {})
    for plan_path in plans:
        key = str(plan_path)
        known.setdefault(
            key,
            {
                "run_dir": str(plan_run_dir(queue_paths, plans_dir, plan_path)),
                "status": "pending",
                "first_seen_at": utc_now(),
            },
        )


def build_agent_namespace(args: argparse.Namespace, plan_path: Path, run_dir: Path) -> argparse.Namespace:
    return argparse.Namespace(
        plan=str(plan_path),
        workspace=args.workspace,
        agent=args.agent,
        run_dir=str(run_dir),
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        retry_delay_seconds=args.retry_delay_seconds,
        max_attempts=args.max_attempts,
        codex_search=args.codex_search,
        full_agent_log=args.full_agent_log,
        max_log_chars=args.max_log_chars,
        stop_on_blocked=args.stop_on_blocked,
        completion_verification_attempts=getattr(args, "completion_verification_attempts", 0),
        verification_require_exit_zero=getattr(args, "verification_require_exit_zero", False),
        trust_existing_completed=getattr(args, "trust_existing_completed", True),
    )


def run_queue(args: argparse.Namespace) -> int:
    plans_dir = Path(args.plans_dir).resolve()
    workspace = Path(args.workspace).resolve()
    if not plans_dir.exists():
        raise FileNotFoundError(f"Plans directory not found: {plans_dir}")
    if not workspace.exists():
        raise FileNotFoundError(f"Workspace not found: {workspace}")

    queue_paths = resolve_queue_paths(plans_dir, workspace)
    queue_paths.queue_dir.mkdir(parents=True, exist_ok=True)
    queue_paths.plans_root.mkdir(parents=True, exist_ok=True)

    state = load_queue_state(queue_paths.state_path)

    while True:
        plans = discover_plans(plans_dir)
        update_known_plans(state, plans_dir, queue_paths, plans)
        save_queue_state(queue_paths.state_path, state)

        advance_ab = bool(getattr(args, "advance_on_abandoned", True))
        pending_plans = [
            plan
            for plan in plans
            if not is_plan_finished(plan_run_dir(queue_paths, plans_dir, plan), advance_on_abandoned=advance_ab)
        ]
        if not pending_plans:
            state["current_plan"] = None
            save_queue_state(queue_paths.state_path, state)
            if args.exit_when_idle:
                return 0
            print(
                f"No pending plans under {plans_dir}. Sleeping {args.poll_interval_seconds:.1f}s before rescan."
            )
            time.sleep(args.poll_interval_seconds)
            continue

        next_plan = pending_plans[0]
        next_run_dir = plan_run_dir(queue_paths, plans_dir, next_plan)
        state["current_plan"] = str(next_plan)
        state["plans"][str(next_plan)]["run_dir"] = str(next_run_dir)
        state["plans"][str(next_plan)]["status"] = "running"
        save_queue_state(queue_paths.state_path, state)

        print(f"Running plan: {next_plan}")
        exit_code = run_loop(build_agent_namespace(args, next_plan, next_run_dir))

        rd = plan_run_dir(queue_paths, plans_dir, next_plan)
        if is_plan_finished(rd, advance_on_abandoned=advance_ab):
            st_path = rd / "runner_state.json"
            try:
                inner = json.loads(st_path.read_text(encoding="utf-8"))
                inner_status = inner.get("status")
            except Exception:
                inner_status = None
            if inner_status == "abandoned":
                state["plans"][str(next_plan)]["status"] = "abandoned"
            else:
                state["plans"][str(next_plan)]["status"] = "completed"
        else:
            state["plans"][str(next_plan)]["status"] = f"retry_pending_exit_{exit_code}"
        save_queue_state(queue_paths.state_path, state)

        time.sleep(args.poll_interval_seconds)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Continuously scan a directory of markdown plans and execute them one by one.",
    )
    parser.add_argument("--plans-dir", required=True, help="Directory containing markdown task plans")
    parser.add_argument("--workspace", required=True, help="Target repository/workspace path")
    parser.add_argument("--agent", choices=["codex", "copilot"], default="codex")
    parser.add_argument("--model", default=None)
    parser.add_argument("--reasoning-effort", choices=["low", "medium", "high", "xhigh"], default=None)
    parser.add_argument("--retry-delay-seconds", type=float, default=10.0)
    parser.add_argument("--poll-interval-seconds", type=float, default=15.0)
    parser.add_argument("--max-attempts", type=int, default=0)
    parser.add_argument("--codex-search", action="store_true")
    parser.add_argument("--full-agent-log", action="store_true")
    parser.add_argument("--max-log-chars", type=int, default=8000)
    parser.add_argument("--stop-on-blocked", action="store_true")
    parser.add_argument("--exit-when-idle", action="store_true")
    parser.add_argument(
        "--completion-verification-attempts",
        type=int,
        default=0,
        help="After status=completed, run this many verification-only attempts before finishing the plan.",
    )
    parser.add_argument(
        "--verification-require-exit-zero",
        action="store_true",
        help="Each verification attempt must exit with code 0 to count as passed.",
    )
    parser.add_argument(
        "--trust-existing-completed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="If agent_status is already completed at loop start, accept it (after optional verifications).",
    )
    parser.add_argument(
        "--advance-on-abandoned",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="When runner_state is abandoned, advance the queue to the next plan.",
    )
    return parser.parse_args()


def main() -> int:
    return run_queue(parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
