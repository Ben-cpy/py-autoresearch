# autoresearch 程序说明

本仓库专注于：**用 Markdown 计划驱动外部 AI Agent（Codex / Copilot），在指定工作区内自动执行实验**，直到计划被标记完成。不包含本地 PyTorch 训练脚本。

## 目标

1. 严格按计划文档推进，而不是停在“建议”或单次脚本退出。
2. 每次运行可定位到计划路径、工作区、运行目录与日志。
3. Agent 进程退出或中断后，外层 runner 能基于同一 run 目录与工作区继续（重试 / 续跑）。
4. 支持单计划模式与多计划队列模式。

## 入口

**单计划：**

```bash
uv run python -m autoresearch.agent_runner \
  --plan /path/to/plan.md \
  --workspace /path/to/target/repo \
  --agent codex
```

**计划目录队列（按路径排序，串行执行未完成项）：**

```bash
uv run python -m autoresearch.task_runner \
  --plans-dir /path/to/plans \
  --workspace /path/to/target/repo \
  --agent codex
```

**从 `projects/` 目录一键跑队列（推荐）：** 复制 `projects/_template` 为自有目录，填写其中 `manifest.json` 的 `workspace` 与 `plans_dir`，将计划 Markdown 放入对应 `plans/`，然后：

```bash
uv run python -m autoresearch.project_runner --project projects/你的项目目录名
```

说明见 [projects/README.md](projects/README.md)。临时计划目录如 `plan_list/` 默认被 `.gitignore` 忽略；可提交内容仅为 `projects/README.md` 与 `projects/_template/`（用户自建的 `projects/<name>/` 默认不提交）。

职责划分：

1. 读取计划 Markdown。
2. 在目标工作区启动 `codex` 或 `copilot`（非交互）。
3. 由 Agent 在工作区内读代码、改代码、运行命令、做实验与验证。
4. 通过 `agent_status.json` 判断计划是否完成。
5. 若 Agent 在未完成时退出，则等待后再次拉起（可配置 `--retry-delay-seconds`、`--max-attempts`）。

## 与已移除的「本地训练轨」的概念映射

历史上本仓库曾包含：JSON 项目配置、`train.py` 训练循环、`results.tsv` 聚合完成条件等。**该轨已删除**，下列对照仅用于理解设计意图是否一致。

| 概念 | 旧本地训练轨（已移除） | 当前 Agent 轨 |
|------|------------------------|---------------|
| 配置 / 任务列表 | `projects/*.json` 中 `experiments[]` + `defaults` 深度合并 | 一个 Markdown = 一个任务；`task_runner` 扫描目录下 `*.md` 排序后依次执行 |
| 「跑完再停」 | `train.py --loop`：跳过已满足完成标准的实验 | `agent_runner`：在 `agent_status.json` 为 `completed` 且（若配置了 `completion_verification_attempts`）复核通过时终止；可选 `abandoned` 结束本计划并进入队列下一项（见 manifest）。若启用 `--stop-on-blocked`，则 `blocked` 也可终止。 |
| 中断恢复 | 未完成的 run + checkpoint + `config_signature` | 同一 `plan + workspace` 下最近的未完成 `runner_state.json`；**工作区与 Agent 写入的状态**即续跑依据，无 `.pt` checkpoint |
| 完成标准（机器复核） | `results.tsv`：`required_successful_runs`、可选 `target_val_bpb_lte` | **终止条件**由 Agent 写入 JSON：`"status": "completed"`。Runner **不**读取 TSV、**不**自动校验指标 |
| 可复现 / 审计产物 | `resolved_config.json`、`source.diff`、`checkpoints/` | `prompts/attempt_*.md`、`runner_events.jsonl`、日志快照、`agent_report.md`；目标仓库 git 由 Agent 维护，Runner 不强制落 `git diff` |

**非一一对应之处（重要）：**

- 旧轨的「完成」是 **数据驱动**（TSV 行数 + 阈值）；当前轨的「完成」是 **Agent 自报**（`completed`）。若需要「N 次成功 + 指标门槛」，应在 **计划正文 + Agent 自检** 中约定，或由人审 `agent_report.md` / 工作区产物。
- 旧轨的「多实验」对应 JSON 里有序列表；当前轨的「多任务」对应多个 Markdown 文件 + 队列扫描。

## 运行产物

单次 Agent 运行目录示例：

```text
runs/agents/<workspace>/<plan>/<run_id>/
```

关键文件：

1. `runner_state.json` — 外层 runner 状态与 attempts 列表  
2. `agent_status.json` — Agent 必须维护的机器可读状态（含是否 `completed`）  
3. `agent_report.md` — 人类可读报告  
4. `logs/` — 每次 attempt 的日志与摘要  
5. `prompts/` — 每次 attempt 的完整提示快照  
6. `runner_events.jsonl` — 关键事件流  

队列状态：

```text
runs/queues/<workspace>/<plans-dir>/
```

## 恢复规则

1. Runner 维护 `runner_state.json`；Agent 维护 `agent_status.json`。  
2. 默认仅当 Agent 标记 `completed`（并经可选的复核 attempt）时正常结束；`abandoned` 表示 Agent 声明无法完成本计划（队列是否前进由 `advance_on_abandoned` 控制）；`blocked` / `failed` / `retry` 会触发再次拉起（除非 `--stop-on-blocked`）。  
3. 使用相同 `plan` + `workspace` 再次执行同一命令时，会自动接续最近未完成的 run（见 `discover_latest_retryable_run`）。

## 日志策略

默认不强制保存完整 Agent 原始输出；保留摘要与事件流。使用 `--full-agent-log` 可保存完整 attempt 日志。

## Agent 行为约束（摘要）

1. 「实验完成」不等于「某脚本退出一次」；须满足计划中约定的完成标准，并写入 `agent_status.json`。  
2. 中断、配额、设备问题后，续跑时应基于已有工作区状态继续，避免无意义从头重复。  
3. 若需类似「多实验 + 数值门槛」的流程，在计划里写清验收步骤，由 Agent 执行并自证；Runner 层面只识别 `completed` 终态。
