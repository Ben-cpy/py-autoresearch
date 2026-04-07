# 项目目录（用户配置）

在此目录下为**每个目标仓库**建立一个子文件夹，放入 `manifest.json` 与计划 Markdown（通常放在 `plans/` 下），即可用一条命令启动队列执行。

## 快速开始

1. 复制模板：

```bash
cp -r projects/_template projects/my_project
```

2. 编辑 `projects/my_project/manifest.json`：

- `workspace`：要改代码、跑实验的**目标仓库**绝对路径，或相对于本 `manifest.json` 所在目录的相对路径。
- `plans_dir`：包含 `*.md` 计划文件的目录（相对路径相对于 `manifest.json` 所在目录）。

3. 把计划文档放进 `plans/`（或你在 `manifest.json` 里配置的路径）。

4. 启动（在仓库根目录执行）：

```bash
uv run python -m autoresearch.project_runner --project projects/my_project
```

可选：仅覆盖路径而不改 manifest：

```bash
uv run python -m autoresearch.project_runner \
  --project projects/my_project \
  --workspace /other/path/to/repo \
  --plans-dir plans
```

## manifest.json 字段说明

| 字段 | 说明 |
|------|------|
| `workspace` | 目标工作区路径（必填） |
| `plans_dir` | 计划 Markdown 所在目录（必填） |
| `agent` | `codex` 或 `copilot`，默认 `codex` |
| `model` | 可选，传给 Agent 的模型名 |
| `reasoning_effort` | 可选，`low` / `medium` / `high` / `xhigh`（Copilot） |
| `retry_delay_seconds` | 重试间隔，默认 `10` |
| `poll_interval_seconds` | 队列为空时重新扫描间隔，默认 `15` |
| `max_attempts` | 每个计划外层最大尝试次数，`0` 表示不限制 |
| `codex_search` | 是否启用 Codex 联网搜索 |
| `full_agent_log` | 是否保存完整 Agent 日志 |
| `max_log_chars` | 摘要日志最大字符数 |
| `stop_on_blocked` | `agent_status=blocked` 时是否终止 |
| `exit_when_idle` | 无待执行计划时是否退出（否则一直轮询） |

队列状态与运行产物仍写在仓库根下的 `runs/queues/` 与 `runs/agents/`（见主 `README.md`）。

## 与模板 `_template`

`projects/_template/` 为可提交的示例；你自己的项目目录可复制后改名，并按需加入 `.gitignore`（默认 `projects/*` 下除 `README.md` 与 `_template` 外的内容可被忽略，见仓库根 `.gitignore`）。
