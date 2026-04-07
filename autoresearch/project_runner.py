"""Run task_runner from a projects/<name>/manifest.json definition."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .task_runner import run_queue


def _resolve_path(manifest_dir: Path, value: str) -> Path:
    p = Path(value)
    return p.resolve() if p.is_absolute() else (manifest_dir / p).resolve()


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    with manifest_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def build_namespace(
    manifest_dir: Path,
    data: dict[str, Any],
    *,
    workspace_override: str | None,
    plans_dir_override: str | None,
) -> argparse.Namespace:
    workspace_raw = workspace_override if workspace_override is not None else data["workspace"]
    plans_raw = plans_dir_override if plans_dir_override is not None else data["plans_dir"]
    workspace = _resolve_path(manifest_dir, workspace_raw)
    plans_dir = _resolve_path(manifest_dir, plans_raw)

    return argparse.Namespace(
        plans_dir=str(plans_dir),
        workspace=str(workspace),
        agent=data.get("agent", "codex"),
        model=data.get("model"),
        reasoning_effort=data.get("reasoning_effort"),
        retry_delay_seconds=float(data.get("retry_delay_seconds", 10.0)),
        poll_interval_seconds=float(data.get("poll_interval_seconds", 15.0)),
        max_attempts=int(data.get("max_attempts", 0)),
        codex_search=bool(data.get("codex_search", False)),
        full_agent_log=bool(data.get("full_agent_log", False)),
        max_log_chars=int(data.get("max_log_chars", 8000)),
        stop_on_blocked=bool(data.get("stop_on_blocked", False)),
        exit_when_idle=bool(data.get("exit_when_idle", False)),
        completion_verification_attempts=int(data.get("completion_verification_attempts", 0)),
        verification_require_exit_zero=bool(data.get("verification_require_exit_zero", False)),
        trust_existing_completed=bool(data.get("trust_existing_completed", True)),
        advance_on_abandoned=bool(data.get("advance_on_abandoned", True)),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the plan queue using projects/<name>/manifest.json (see projects/README.md).",
    )
    parser.add_argument(
        "--project",
        type=Path,
        required=True,
        help="Path to a project directory that contains manifest.json",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Override manifest.json 'workspace' path (absolute or relative to project dir)",
    )
    parser.add_argument(
        "--plans-dir",
        default=None,
        dest="plans_dir",
        help="Override manifest.json 'plans_dir' path (absolute or relative to project dir)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manifest_dir = args.project.resolve()
    manifest_path = manifest_dir / "manifest.json"
    data = load_manifest(manifest_path)
    for key in ("workspace", "plans_dir"):
        if key not in data:
            print(f"manifest.json must contain {key!r}", file=sys.stderr)
            return 2
    ns = build_namespace(
        manifest_dir,
        data,
        workspace_override=args.workspace,
        plans_dir_override=args.plans_dir,
    )
    return run_queue(ns)


if __name__ == "__main__":
    raise SystemExit(main())
