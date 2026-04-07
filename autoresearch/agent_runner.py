from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


TERMINAL_AGENT_STATUSES = {"completed"}
RETRYABLE_AGENT_STATUSES = {"running", "blocked", "failed", "retry"}
# "abandoned" ends the plan run and may advance the queue (see task_runner.is_plan_finished).

EXIT_ABANDONED = 4


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sanitize_name(value: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in {".", "_", "-"} else "-" for ch in value)
    safe = safe.strip("-").lower()
    return safe or "run"


def make_run_id(plan_path: Path) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{ts}-{sanitize_name(plan_path.stem)}"


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    tmp_path.replace(path)


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def trim_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max_chars // 2
    tail = max_chars - head
    return text[:head] + "\n...\n" + text[-tail:]


@dataclass(frozen=True)
class RunnerPaths:
    run_dir: Path
    state_path: Path
    agent_status_path: Path
    report_path: Path
    prompts_dir: Path
    logs_dir: Path
    events_path: Path


def resolve_runner_paths(run_dir: Path) -> RunnerPaths:
    return RunnerPaths(
        run_dir=run_dir,
        state_path=run_dir / "runner_state.json",
        agent_status_path=run_dir / "agent_status.json",
        report_path=run_dir / "agent_report.md",
        prompts_dir=run_dir / "prompts",
        logs_dir=run_dir / "logs",
        events_path=run_dir / "runner_events.jsonl",
    )


def build_runs_root() -> Path:
    return Path(__file__).resolve().parents[1] / "runs" / "agents"


def build_default_run_dir(plan_path: Path, workspace: Path) -> Path:
    root = build_runs_root()
    return root / sanitize_name(workspace.name) / sanitize_name(plan_path.stem) / make_run_id(plan_path)


def discover_latest_retryable_run(plan_path: Path, workspace: Path) -> Path | None:
    plan_root = build_runs_root() / sanitize_name(workspace.name) / sanitize_name(plan_path.stem)
    if not plan_root.exists():
        return None

    candidates: list[tuple[float, Path]] = []
    for state_path in plan_root.glob("*/runner_state.json"):
        try:
            state = load_json(state_path)
        except Exception:
            continue
        if state.get("plan_path") != str(plan_path):
            continue
        if state.get("workspace") != str(workspace):
            continue
        if state.get("status") == "completed":
            continue
        updated_at = state.get("updated_at") or state.get("created_at") or ""
        try:
            sort_key = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).timestamp()
        except Exception:
            sort_key = state_path.stat().st_mtime
        candidates.append((sort_key, state_path.parent))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def initialize_or_resume_run(
    *,
    plan_path: Path,
    workspace: Path,
    agent: str,
    run_dir: Path | None,
) -> tuple[RunnerPaths, dict[str, Any]]:
    if run_dir is None:
        run_dir = discover_latest_retryable_run(plan_path, workspace)
        if run_dir is None:
            run_dir = build_default_run_dir(plan_path, workspace)
    run_dir = run_dir.resolve()
    paths = resolve_runner_paths(run_dir)
    paths.prompts_dir.mkdir(parents=True, exist_ok=True)
    paths.logs_dir.mkdir(parents=True, exist_ok=True)

    if paths.state_path.exists():
        state = load_json(paths.state_path)
        state["agent"] = agent
        state["resumed_at"] = utc_now()
        state["updated_at"] = utc_now()
        atomic_write_json(paths.state_path, state)
        return paths, state

    state = {
        "status": "created",
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "agent": agent,
        "plan_path": str(plan_path),
        "workspace": str(workspace),
        "run_dir": str(paths.run_dir),
        "agent_status_path": str(paths.agent_status_path),
        "report_path": str(paths.report_path),
        "attempts": [],
        "terminal_reason": None,
    }
    atomic_write_json(paths.state_path, state)
    return paths, state


def render_agent_prompt(
    *,
    plan_path: Path,
    workspace: Path,
    paths: RunnerPaths,
    plan_text: str,
    previous_agent_status: dict[str, Any] | None,
    attempt_index: int,
) -> str:
    status_hint = "无"
    if previous_agent_status is not None:
        status_hint = json.dumps(previous_agent_status, ensure_ascii=False, indent=2)

    return f"""你现在是一个“自动实验执行 agent”。

你的工作目录是：
{workspace}

你的唯一目标：
严格执行计划文档中的实验，直到计划真正完成，而不是做建议或停在分析阶段。

执行要求：
1. 直接在工作区内读代码、改代码、运行命令、做实验、做验证。
2. 不要把结果停留在“建议怎么做”；你必须实际执行。
3. 你必须持续推进，直到计划中的实验都满足完成标准，才允许停止。
4. 如果你遇到 API 配额、CLI 中断、shell 中断或机器重启，外层 runner 会重新启动你。你必须基于现有工作区和已有状态继续，不要从头重复。
5. 每次开始工作后，先检查已有修改、已有实验输出和已有日志，再继续推进。

你必须维护两个外部产物：

A. 机器可读状态文件（JSON）：
{paths.agent_status_path}

格式要求（下列键名必须保留；**方括号里的中文只是结构示例，禁止照抄**。`completed_items` / `remaining_items` 须根据**下方计划正文**里的验收标准、里程碑、实验步骤**自行归纳**成短句列表，并随进度更新）：
{{
  "status": "running" | "completed" | "blocked" | "failed" | "retry" | "abandoned",
  "summary": "一句话总结当前进度",
  "completed_items": ["（从本计划拆解出的、已完成条目）", "…"],
  "remaining_items": ["（从本计划拆解出的、仍待完成条目）", "…"],
  "artifacts": ["（关键产物路径）", "…"],
  "next_action": "下一步动作",
  "updated_at": "ISO-8601 时间"
}}

外层 runner **不会**解析计划 Markdown 自动生成清单；**唯一用于判定是否结束跑圈的机器字段**是 `status`。仅当本计划中的实验与验收确实完成时，才将 `status` 设为 `"completed"`。`completed_items` 用于可追溯，应与计划对齐，但不是第二套独立终止条件。

B. 人类可读报告（Markdown）：
{paths.report_path}

报告必须记录：
- 做了哪些实验
- 关键命令
- 关键结果
- 相关代码路径
- 当前结论

重要约束：
- 当且仅当计划真的完成并且你已做必要验证时，才把 JSON 里的 status 写成 "completed"。
- 如果你暂时被卡住，不要把外层流程永久终止；优先写 `blocked` 或 `retry`，并明确剩余动作。
- 只有在明确无法继续、且需要人类介入时，才写 `blocked`。
- 若你判定在**当前约束下该计划已无法完成**（硬性缺陷、环境缺失且不可恢复），将 status 写成 `"abandoned"`，并在 summary 中写明原因；外层将结束本计划并可能进入队列中的下一项。
- 除非计划真正完成，否则不要把任务当作结束。

当前是第 {attempt_index} 次外层启动。
上一次 agent 状态：
{status_hint}

计划文档路径：
{plan_path}

计划文档原文如下：

```md
{plan_text}
```
"""


def render_verification_prompt(
    *,
    plan_path: Path,
    workspace: Path,
    paths: RunnerPaths,
    plan_text: str,
    previous_agent_status: dict[str, Any] | None,
    verification_index: int,
    verification_total: int,
) -> str:
    status_hint = "无"
    if previous_agent_status is not None:
        status_hint = json.dumps(previous_agent_status, ensure_ascii=False, indent=2)

    return f"""你现在进入**复核阶段**（第 {verification_index} / {verification_total} 次复核），不是执行新实验任务。

你的工作目录仍是：
{workspace}

你的目标：
**独立、对照下方计划正文**，检查此前声称的完成情况是否真实成立：验收标准、里程碑、实验与产出是否都已满足。不要假设“之前一定做对”；请基于工作区中的文件、命令结果与日志自行核实。

你必须更新同一 JSON 文件：
{paths.agent_status_path}

规则：
1. 逐项对照计划中的**验收 / 判定门槛 / 预期产出**；若任一项未满足或无法证实，将 `status` 改为 `"retry"` 或 `"failed"`，在 `remaining_items` 中列出缺口，**不要**保持 `"completed"`。
2. 若经核实全部满足，保持 `status` 为 `"completed"`，并简要说明复核依据（可写在 `summary` 或 `completed_items`）。
3. 本阶段**不要**将 status 写成 `abandoned`（除非你在复核中确认存在硬性无法完成的缺陷；此时可写 `abandoned` 并说明原因）。

复核前一次 agent 状态：
{status_hint}

计划文档路径：
{plan_path}

计划文档原文如下：

```md
{plan_text}
```
"""


def write_prompt_snapshot(prompt: str, paths: RunnerPaths, attempt_index: int) -> Path:
    prompt_path = paths.prompts_dir / f"attempt_{attempt_index:03d}.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    return prompt_path


def find_agent_binary(agent: str) -> str:
    path = shutil.which(agent)
    if path is None:
        raise FileNotFoundError(f"Agent binary not found in PATH: {agent}")
    return path


def build_codex_command(
    *,
    binary: str,
    workspace: Path,
    run_dir: Path,
    model: str | None,
    search: bool,
    last_message_path: Path,
) -> list[str]:
    cmd = [
        binary,
        "exec",
        "--cd",
        str(workspace),
        "--add-dir",
        str(run_dir),
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
        "--output-last-message",
        str(last_message_path),
        "-",
    ]
    if model:
        cmd[2:2] = ["--model", model]
    # `codex exec` does not accept `--search`; the flag is global: `codex --search exec ...`
    if search:
        cmd.insert(1, "--search")
    return cmd


def build_copilot_command(
    *,
    binary: str,
    run_dir: Path,
    prompt: str,
    model: str | None,
    reasoning_effort: str | None,
) -> list[str]:
    cmd = [
        binary,
        "--prompt",
        prompt,
        "--allow-all",
        "--no-ask-user",
        "--add-dir",
        str(run_dir),
        "--output-format",
        "text",
        "--no-color",
    ]
    if model:
        cmd.extend(["--model", model])
    if reasoning_effort:
        cmd.extend(["--reasoning-effort", reasoning_effort])
    return cmd


def write_attempt_logs(
    *,
    paths: RunnerPaths,
    attempt_index: int,
    command: list[str],
    output_text: str,
    exit_code: int,
    elapsed_seconds: float,
    last_message_path: Path,
    keep_full_log: bool,
    max_log_chars: int,
    stream_log_path: Path,
    status_snapshot_path: Path,
) -> dict[str, Any]:
    summary_path = paths.logs_dir / f"attempt_{attempt_index:03d}.summary.json"
    full_log_path = paths.logs_dir / f"attempt_{attempt_index:03d}.full.log"
    output_chars = len(output_text)
    summary_payload = {
        "attempt": attempt_index,
        "command": command,
        "exit_code": exit_code,
        "elapsed_seconds": elapsed_seconds,
        "output_chars": output_chars,
        "log_excerpt": trim_text(output_text, max_log_chars),
        "last_message_path": str(last_message_path),
        "stream_log_path": str(stream_log_path),
        "status_snapshot_path": str(status_snapshot_path),
        "finished_at": utc_now(),
    }
    atomic_write_json(summary_path, summary_payload)
    if keep_full_log:
        full_log_path.write_text(output_text, encoding="utf-8")
    append_jsonl(
        paths.events_path,
        {
            "event": "attempt_finished",
            "attempt": attempt_index,
            "exit_code": exit_code,
            "elapsed_seconds": elapsed_seconds,
            "output_chars": output_chars,
            "finished_at": utc_now(),
        },
    )
    return {
        "summary_path": str(summary_path),
        "stream_log_path": str(stream_log_path),
        "status_snapshot_path": str(status_snapshot_path),
        "full_log_path": str(full_log_path) if keep_full_log else None,
        "output_chars": output_chars,
    }


def snapshot_agent_status(
    *,
    source_path: Path,
    snapshot_path: Path,
    attempt_index: int,
    paths: RunnerPaths,
    last_snapshot_text: str | None,
) -> str | None:
    if not source_path.exists():
        return last_snapshot_text
    try:
        snapshot_text = source_path.read_text(encoding="utf-8")
        snapshot_payload = json.loads(snapshot_text)
    except Exception:
        return last_snapshot_text
    if snapshot_text == last_snapshot_text:
        return last_snapshot_text
    snapshot_path.write_text(snapshot_text + ("\n" if not snapshot_text.endswith("\n") else ""), encoding="utf-8")
    append_jsonl(
        paths.events_path,
        {
            "event": "agent_status_updated",
            "attempt": attempt_index,
            "status": snapshot_payload.get("status"),
            "summary": snapshot_payload.get("summary"),
            "updated_at": snapshot_payload.get("updated_at"),
            "observed_at": utc_now(),
        },
    )
    return snapshot_text


def run_agent_once(
    *,
    agent: str,
    workspace: Path,
    paths: RunnerPaths,
    prompt: str,
    attempt_index: int,
    model: str | None,
    reasoning_effort: str | None,
    codex_search: bool,
    keep_full_log: bool,
    max_log_chars: int,
) -> dict[str, Any]:
    binary = find_agent_binary(agent)
    last_message_path = paths.logs_dir / f"attempt_{attempt_index:03d}.last_message.txt"
    stream_log_path = paths.logs_dir / f"attempt_{attempt_index:03d}.log"
    status_snapshot_path = paths.logs_dir / f"attempt_{attempt_index:03d}.status.json"

    if agent == "codex":
        cmd = build_codex_command(
            binary=binary,
            workspace=workspace,
            run_dir=paths.run_dir,
            model=model,
            search=codex_search,
            last_message_path=last_message_path,
        )
        stdin_payload: str | None = prompt
    elif agent == "copilot":
        cmd = build_copilot_command(
            binary=binary,
            run_dir=paths.run_dir,
            prompt=prompt,
            model=model,
            reasoning_effort=reasoning_effort,
        )
        stdin_payload = None
    else:
        raise ValueError(f"Unsupported agent: {agent}")

    append_jsonl(
        paths.events_path,
        {
            "event": "attempt_started",
            "attempt": attempt_index,
            "command": cmd,
            "started_at": utc_now(),
        },
    )
    start_ts = time.time()
    process = subprocess.Popen(
        cmd,
        cwd=workspace,
        text=True,
        stdin=subprocess.PIPE if stdin_payload is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=1,
    )

    output_chunks: list[str] = []

    def stream_output() -> None:
        assert process.stdout is not None
        with stream_log_path.open("w", encoding="utf-8") as handle:
            for line in process.stdout:
                output_chunks.append(line)
                handle.write(line)
                handle.flush()

    # Read stdout before writing stdin. If we write a large prompt first, `codex` may print
    # to stdout before consuming stdin; an unread stdout pipe can fill and deadlock both sides.
    reader = threading.Thread(target=stream_output, daemon=True)
    reader.start()

    stdin_note = ""
    if stdin_payload is not None and process.stdin is not None:
        try:
            process.stdin.write(stdin_payload)
        except BrokenPipeError:
            stdin_note = (
                "\n[autoresearch] BrokenPipeError while writing stdin: the agent process exited "
                "early (often missing/invalid API key, CLI error, or crash). "
                "See captured stdout above and exit_code in the summary.\n"
            )
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass

    last_snapshot_text: str | None = None
    while process.poll() is None:
        last_snapshot_text = snapshot_agent_status(
            source_path=paths.agent_status_path,
            snapshot_path=status_snapshot_path,
            attempt_index=attempt_index,
            paths=paths,
            last_snapshot_text=last_snapshot_text,
        )
        time.sleep(0.25)

    reader.join()
    last_snapshot_text = snapshot_agent_status(
        source_path=paths.agent_status_path,
        snapshot_path=status_snapshot_path,
        attempt_index=attempt_index,
        paths=paths,
        last_snapshot_text=last_snapshot_text,
    )

    stdout_text = "".join(output_chunks) + stdin_note
    elapsed_s = round(time.time() - start_ts, 3)
    combined_output = stdout_text
    log_paths = write_attempt_logs(
        paths=paths,
        attempt_index=attempt_index,
        command=cmd,
        output_text=combined_output,
        exit_code=process.returncode,
        elapsed_seconds=elapsed_s,
        last_message_path=last_message_path,
        keep_full_log=keep_full_log,
        max_log_chars=max_log_chars,
        stream_log_path=stream_log_path,
        status_snapshot_path=status_snapshot_path,
    )
    return {
        "command": cmd,
        "summary_path": log_paths["summary_path"],
        "stream_log_path": log_paths["stream_log_path"],
        "status_snapshot_path": log_paths["status_snapshot_path"],
        "full_log_path": log_paths["full_log_path"],
        "last_message_path": str(last_message_path),
        "exit_code": process.returncode,
        "elapsed_seconds": elapsed_s,
        "output_chars": log_paths["output_chars"],
        "finished_at": utc_now(),
    }


def load_agent_status(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return load_json(path)
    except Exception:
        return None


def update_runner_state(
    state: dict[str, Any],
    paths: RunnerPaths,
    *,
    runner_status: str,
    terminal_reason: str | None = None,
) -> None:
    state["status"] = runner_status
    state["terminal_reason"] = terminal_reason
    state["updated_at"] = utc_now()
    atomic_write_json(paths.state_path, state)


def run_verification_passes(
    *,
    args: argparse.Namespace,
    paths: RunnerPaths,
    state: dict[str, Any],
    plan_path: Path,
    workspace: Path,
    plan_text: str,
    attempt_index: int,
    previous_agent_status: dict[str, Any] | None,
) -> tuple[int, bool]:
    """Run N verification attempts after a *completed* status. Returns (attempt_index, all_passed)."""
    n = int(getattr(args, "completion_verification_attempts", 0) or 0)
    if n <= 0:
        return attempt_index, True

    prev = previous_agent_status
    for v in range(1, n + 1):
        attempt_index += 1
        prompt = render_verification_prompt(
            plan_path=plan_path,
            workspace=workspace,
            paths=paths,
            plan_text=plan_text,
            previous_agent_status=prev,
            verification_index=v,
            verification_total=n,
        )
        prompt_path = write_prompt_snapshot(prompt, paths, attempt_index)
        print(
            f"Starting verification {v}/{n} (attempt {attempt_index}) with prompt snapshot: {prompt_path}"
        )
        attempt_payload = run_agent_once(
            agent=args.agent,
            workspace=workspace,
            paths=paths,
            prompt=prompt,
            attempt_index=attempt_index,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            codex_search=args.codex_search,
            keep_full_log=args.full_agent_log,
            max_log_chars=args.max_log_chars,
        )
        attempt_payload["prompt_path"] = str(prompt_path)
        attempt_payload["kind"] = "verification"
        attempt_payload["verification_index"] = v
        state["attempts"].append(attempt_payload)
        atomic_write_json(paths.state_path, state)

        st = load_agent_status(paths.agent_status_path)
        prev = st
        if st is None or st.get("status") != "completed":
            return attempt_index, False
        if bool(getattr(args, "verification_require_exit_zero", False)) and attempt_payload.get(
            "exit_code"
        ) != 0:
            return attempt_index, False
    return attempt_index, True


def run_loop(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan).resolve()
    workspace = Path(args.workspace).resolve()
    if not plan_path.exists():
        raise FileNotFoundError(f"Plan file not found: {plan_path}")
    if not workspace.exists():
        raise FileNotFoundError(f"Workspace not found: {workspace}")

    paths, state = initialize_or_resume_run(
        plan_path=plan_path,
        workspace=workspace,
        agent=args.agent,
        run_dir=None if args.run_dir is None else Path(args.run_dir),
    )
    plan_text = plan_path.read_text(encoding="utf-8")
    previous_agent_status = load_agent_status(paths.agent_status_path)

    print(f"Run directory: {paths.run_dir}")
    print(f"Workspace: {workspace}")
    print(f"Plan: {plan_path}")
    print(f"Agent: {args.agent}")

    attempt_index = len(state.get("attempts", []))
    update_runner_state(state, paths, runner_status="running")

    while True:
        if args.max_attempts and attempt_index >= args.max_attempts:
            update_runner_state(
                state,
                paths,
                runner_status="stopped",
                terminal_reason="max_attempts_reached",
            )
            return 2

        current_agent_status = load_agent_status(paths.agent_status_path)

        if current_agent_status is not None and current_agent_status.get("status") == "abandoned":
            update_runner_state(
                state,
                paths,
                runner_status="abandoned",
                terminal_reason="agent_marked_abandoned",
            )
            return EXIT_ABANDONED

        if current_agent_status is not None and current_agent_status.get("status") == "completed":
            if bool(getattr(args, "trust_existing_completed", True)):
                n_verify = int(getattr(args, "completion_verification_attempts", 0) or 0)
                if n_verify > 0:
                    attempt_index, verify_ok = run_verification_passes(
                        args=args,
                        paths=paths,
                        state=state,
                        plan_path=plan_path,
                        workspace=workspace,
                        plan_text=plan_text,
                        attempt_index=attempt_index,
                        previous_agent_status=current_agent_status,
                    )
                    if verify_ok:
                        update_runner_state(
                            state,
                            paths,
                            runner_status="completed",
                            terminal_reason="agent_marked_completed",
                        )
                        return 0
                    print(
                        f"Verification failed or incomplete after {n_verify} pass(es). "
                        f"Sleeping {args.retry_delay_seconds:.1f}s before next main attempt."
                    )
                    time.sleep(args.retry_delay_seconds)
                    continue
                update_runner_state(
                    state,
                    paths,
                    runner_status="completed",
                    terminal_reason="agent_marked_completed",
                )
                return 0

        if (
            current_agent_status is not None
            and current_agent_status.get("status") == "blocked"
            and args.stop_on_blocked
        ):
            update_runner_state(
                state,
                paths,
                runner_status="blocked",
                terminal_reason="agent_marked_blocked",
            )
            return 3

        attempt_index += 1
        prompt = render_agent_prompt(
            plan_path=plan_path,
            workspace=workspace,
            paths=paths,
            plan_text=plan_text,
            previous_agent_status=current_agent_status or previous_agent_status,
            attempt_index=attempt_index,
        )
        prompt_path = write_prompt_snapshot(prompt, paths, attempt_index)
        print(f"Starting attempt {attempt_index} with prompt snapshot: {prompt_path}")

        attempt_payload = run_agent_once(
            agent=args.agent,
            workspace=workspace,
            paths=paths,
            prompt=prompt,
            attempt_index=attempt_index,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            codex_search=args.codex_search,
            keep_full_log=args.full_agent_log,
            max_log_chars=args.max_log_chars,
        )
        attempt_payload["prompt_path"] = str(prompt_path)
        attempt_payload["kind"] = "main"
        state["attempts"].append(attempt_payload)
        atomic_write_json(paths.state_path, state)

        current_agent_status = load_agent_status(paths.agent_status_path)
        previous_agent_status = current_agent_status

        if current_agent_status is not None and current_agent_status.get("status") == "abandoned":
            update_runner_state(
                state,
                paths,
                runner_status="abandoned",
                terminal_reason="agent_marked_abandoned",
            )
            return EXIT_ABANDONED

        if current_agent_status is not None and current_agent_status.get("status") == "completed":
            n_verify = int(getattr(args, "completion_verification_attempts", 0) or 0)
            if n_verify > 0:
                attempt_index, verify_ok = run_verification_passes(
                    args=args,
                    paths=paths,
                    state=state,
                    plan_path=plan_path,
                    workspace=workspace,
                    plan_text=plan_text,
                    attempt_index=attempt_index,
                    previous_agent_status=current_agent_status,
                )
                if verify_ok:
                    update_runner_state(
                        state,
                        paths,
                        runner_status="completed",
                        terminal_reason="agent_marked_completed",
                    )
                    return 0
                print(
                    f"Verification failed or incomplete after main attempt marked completed. "
                    f"Sleeping {args.retry_delay_seconds:.1f}s before next attempt."
                )
                time.sleep(args.retry_delay_seconds)
                continue
            update_runner_state(
                state,
                paths,
                runner_status="completed",
                terminal_reason="agent_marked_completed",
            )
            return 0

        retry_hint = ""
        if current_agent_status is not None:
            retry_hint = f" Agent status={current_agent_status.get('status')}."
        print(
            f"Attempt {attempt_index} exited with code {attempt_payload['exit_code']}.{retry_hint} "
            f"Sleeping {args.retry_delay_seconds:.1f}s before next attempt."
        )
        time.sleep(args.retry_delay_seconds)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run Codex/Copilot against a target workspace according to a markdown plan.",
    )
    parser.add_argument("--plan", required=True, help="Path to the markdown plan document")
    parser.add_argument("--workspace", required=True, help="Target repository/workspace path")
    parser.add_argument(
        "--agent",
        choices=["codex", "copilot"],
        default="codex",
        help="Which CLI agent to launch",
    )
    parser.add_argument("--run-dir", default=None, help="Existing or desired run directory")
    parser.add_argument("--model", default=None, help="Agent model override")
    parser.add_argument(
        "--reasoning-effort",
        choices=["low", "medium", "high", "xhigh"],
        default=None,
        help="Copilot reasoning effort override",
    )
    parser.add_argument(
        "--retry-delay-seconds",
        type=float,
        default=10.0,
        help="Delay before the runner relaunches the agent if the plan is not complete",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=0,
        help="Maximum outer restart attempts. 0 means unlimited.",
    )
    parser.add_argument(
        "--codex-search",
        action="store_true",
        help="Enable Codex live web search during exec runs",
    )
    parser.add_argument(
        "--full-agent-log",
        action="store_true",
        help="Persist the full raw agent stdout/stderr log for each attempt",
    )
    parser.add_argument(
        "--max-log-chars",
        type=int,
        default=8000,
        help="Maximum chars kept in the concise attempt log excerpt",
    )
    parser.add_argument(
        "--stop-on-blocked",
        action="store_true",
        help="Treat agent_status=blocked as terminal. Default is to retry on the next loop.",
    )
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
        help="If agent_status is already completed at loop start, accept it (after optional verifications). "
        "Use --no-trust-existing-completed to always run at least one main attempt when resuming.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    return run_loop(args)


if __name__ == "__main__":
    raise SystemExit(main())
