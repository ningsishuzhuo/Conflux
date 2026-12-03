# Conflux CLI 契约

## 策略文件

`policy.json` 的结构如下。

```text
{"routes": [{"agent": str, "profile": str, "model": str,
             "billing": "subscription"|"low_cost"|"paid", "keep_open_default": bool}]}
```

精确匹配 `(agent, profile, model)` 元组。重复元组、重复 JSON 键、缺失或额外字段、类型错误、空白路由字段和非法计费值均拒绝加载整个策略表。

## dispatch

```text
python3 conflux.py dispatch --policy <path> --agent <agent> --profile <profile>
    --model <model> --cwd <directory> [--authorize-paid <reason>]
    [--orca-bin <path>] [--ledger <path>] [--now <iso8601>] -- [Orca 原生参数...]
```

- `--orca-bin` 默认 `orca`。`--cwd` 必须为现有目录，并作为 Orca 子进程的工作目录。
- 付费路由要求非空白理由。未知路由、非法策略、非法工作目录或透传冲突以状态码 2 拒绝，且不调用 Orca。
- 执行 `orca orchestration worker-start --agent <agent> --model <model>`，随后连接原生参数，保持其顺序和内容。匹配到 `model: default` 路由时，省略 Orca 的 `--model` 参数以跟随客户端默认模型。切片 1 的 `profile` 是本地策略标签，由调用者提供。Orca 的实际配置和工作区选择由 Orca 环境及原生参数决定。
- 原生参数禁止出现 `--agent`、`--model`、`--profile`、`--cwd`，包含 `--flag=val` 形式。匹配路由的 `keep_open_default` 为真且参数未含 `--keep-open` 时，在末尾追加一次。
- 透传 Orca 的 stdout、stderr 和退出码。启用账本时可传原生 `--json` 以获取 JSON 回执。只有退出码为 0 且顶层 `dispatchId` 或 `result.dispatchId` 为非空白字符串时才追加，账本全历史按 ID 去重。成功派单但缺少可解析的 ID 时向 stderr 告警。
- Antigravity 派单必须传入 `--ledger`。缺少该参数时退出码为 2，且不会调用 Orca。调用前只读检查 `now - 5h < ts <= now` 内去重派单。Antigravity 仅在 `2 * (agy_calls + 1) < codex_calls` 时放行，否则返回 2。其他代理照常派单，DSH、Claude 等只计审计。成功回执落账时重新获取同目录 `<账本文件名>.lock` 的排他锁。
- `--now` 默认当前 UTC，可传 ISO 8601 固定时钟。账本不存在时视为空。不可解析的账本行会跳过并向 stderr 告警。账本追加失败时将原因写到 stderr，保留 Orca 退出码。

冻结后 AGY 使用 [Orca 一步全交接](../.agents/skills/dispatch/references/release-handoff.md) 将协调权移交 Codex。中等及以上未触发熔断时，默认由 AGY 只读 worker 合并完成一次独立语义审查，实行审写分离。`conflux dispatch --agent antigravity` 须通过 5h 配比硬门禁：`agy_allowed_next: true` 且计入候选后 `2 × AGY_calls < Codex_calls`；门禁不满足时回退独立新上下文 Codex 只读审查。用户本轮点名 Claude 时按自主推进 Skill 的授权规则执行。

AGY 不承接长等待协调，且不同时承担协调与审查。冻结后协调权归 Codex。

工作区选型：默认使用 `--worktree current`，覆盖所有只读任务和单写者串行任务；协调者在 `current` 严格不写。仅当 ≥2 个可写 worker 并行修改同一 Git 仓，或当前工作区有未提交改动需隔离时，使用 `--worktree new-child`。日常禁用无父级的 `new-top-level` 和 `orca worktree create --no-parent`，除非用户显式要求跨仓或独立长期分支。

Orca 托管聊天和终端可省略 `--from`。原生外部客户端须建立专用锚点并在 `--` 后传入 `--from <handle>`。若省略参数且 Orca 非零退出并在 stdout 或 stderr 报告 `no_active_sender_terminal`，Conflux 保留输出与退出码，并在 stderr 追加锚点指引。

传入 `--ledger` 时，在 AGY 配比检查之后、调用 Orca 之前创建父目录、尝试短暂获取并释放排他锁，并以追加模式验证已有账本可写。失败退出 2，stderr 提示 `cannot write ledger:`，不派单，也不提前创建空账本。

## usage

```text
python3 conflux.py usage --ledger <path> [--codex-jsonl <path> ...] [--agy-brain-dir <path> ...] [--agy-log-dir <path> ...] [--session <id>] [--now <iso8601>]
```

- 只读输出一个 JSON 对象，含 `window_hours`、`agy_calls`、`codex_calls`、`other_calls`、`agy_allowed_next` 和 `metric_kind`（`conflux_dispatch_proxy`）。
- `paid_calls` 统计 `billing == "paid"` 的派单，仅用于观测。 `total_dispatches` 统计全部派单。窗口为 `now - 5h < ts <= now`，按 dispatch ID 去重，重复 ID 取窗口内账本最后一条记录。
- 可重复指定 `--agy-brain-dir`，按解析后的目录路径去重，并扫描 `<dir>/*/.system_generated/logs/transcript.jsonl`，对 `created_at` 落在同一窗口的 `PLANNER_RESPONSE` 计量，跳过损坏行与非法时间。实时查询跳过 mtime 早于窗口的文件，固定 `--now` 查询读取历史文件。
- `agy_coordinator` 包含整数 `sessions`（活跃会话数）、`turns`、`input_tokens`、`cache_read_tokens`、`output_tokens`、`total_tokens`（三类 token 之和）和 `max_turn_context_tokens`（各活跃会话时间最新轮的 input + cache read 最大值）。跨目录累加会话、轮次和各类 token，并取最大上下文值。所有显式目录均无活跃轮或不存在时各计数为 0。`cache_hit_ratio` 按 `round(cache_read_tokens / (input_tokens + cache_read_tokens), 4)` 计算，零分母为 0.0。`non_cache_tokens` 为输入加输出，仅用于观测。`session_contexts` 以日志目录中的稳定会话 ID 为键，值为窗口内最新有效轮次的 input + cache read。同名会话跨目录按轮次时间戳取最新，文件修改时间仅用于实时模式剪枝。省略 `--session` 时沿用全局 `max_turn_context_tokens`。指定非空白 `--session <id>` 时，增加 `session` 和 `session_context_tokens`（未知 ID 为 0），并仅依据后者判断交接。空白 ID 退出码为 2，未读取 AGY 日志时也可指定会话，仍省略 `agy_coordinator`。适用的上下文达到 120000 时增加 `handoff_recommended: true` 并向 stderr 输出一行提示，stdout 仍为 JSON，退出码为 0。低于阈值时省略该字段和提示。
- `cache_drops` 按同一会话的窗口内时间顺序统计。上一轮 input + cache read 大于 20000、本轮 cache read 小于其一半且 input 大于 15000 时计一次，跨会话累加。`cache_drops` 保留总数，`same_model_cache_drops` 和 `model_switch_drops` 分别统计同模型或未知模型、跨模型的骤降。五小时 `non_cache_tokens >= 3000000` 时增加 `high_burn_warning: true` 并向 stderr 输出一行软告警。
- 直接调用 Python 入口且省略参数时省略 `agy_coordinator`。Unix 与 Windows 安装入口在无显式参数时尝试 `CONFLUX_AGY_BRAIN_DIR`，按平台路径分隔符拆分（Unix 为 `:`，Windows 为 `;`）。未设置或为空时自动发现用户目录下的 AGY CLI `.gemini/antigravity-cli/brain` 和 Desktop `.gemini/antigravity/brain`，只纳入存在的目录。
- 提供 Codex 会话 JSONL 时增加 `codex_tokens` 数组。同一路径只统计一次，每项含 `path` 和 `status`，成功时含 `total_tokens`。累计值使用窗口起点或之前的最后一条累计记录作基线，单独出现的 `last_token_usage` 按时间戳和总量去重。文件内最早事件晚于窗口起点时按基线 0 计算。若窗口起点或之前有事件、但没有 token_count 记录，窗口内的 token_count 返回 `missing_baseline`。缺基线或累计量回退时分别返回 `missing_baseline`、`counter_reset`。
- 可重复指定 `--agy-log-dir`，按解析后的目录路径去重，扫描 `acp-server-*.log` 中五小时窗口内的 LLM Monitor 事件。`agy_safety_monitor` 包含整数 `sir_flash_lite_calls`、`stage3_calls`、`stage3_trajectory_chars` 和明确属于监控链路的 `rate_limit_429`；出现限流或 Stage 3 调用至少 5 次时增加 `safety_monitor_warning: true` 并向 stderr 输出软告警。直接调用 Python 入口且未传目录时省略 `agy_safety_monitor`。Unix 与 Windows 安装入口在无显式参数时尝试 `CONFLUX_AGY_LOG_DIR`，按平台路径分隔符拆分（Unix 为 `:`，Windows 为 `;`）；未设置或为空时自动发现用户目录下的 AGY CLI `.gemini/antigravity-cli/log` 和 Desktop `.gemini/antigravity/log`，只纳入存在的目录。

## wait

```sh
conflux wait --dispatch <dispatch_id> [--run <run_id>] [--environment local] [--interval 5] [--timeout 1800] [--json]
```

`--dispatch` 取派单回执的 `dispatchId`。默认从 `worker-show` 查询 Run，提供 `--run` 时校验归属。`--interval` 和 `--timeout` 以秒计，接受有限正数。总时限包括 Orca 查询时间。

每轮执行只读的 `orca orchestration worker-show --full --json` 和 `inbox --full --json`。按 Run 查询邮箱以同时看到提问和发往 worker 的回复。不会回复、确认已读、停止或释放 worker，也不会更新账本。

待答问题优先返回 3。随后检查 `worker-show` 的失败终态。对于未结算派单，若 `failureCount >= 1` 且出现 `lastFailure`、`lastError` 或 `stage: process_exited`，或 `attention.categories` 含 `failure` 或 `interruption`（忽略大小写），立即返回 4。

显式标记为 structured 的未结算 worker 在剩余时限内执行只读的 `worker-read --source transcript --limit 10 --json`。若记录的 `is_error` 为 true 且 `terminal_reason` 为 `api_error` 或整数 `api_error_status` ≥ 400，立即返回 4，`detail` 为 `api_error:<状态码>`（状态码缺省或非整数时为 `unknown`）。探测失败、响应无法解析或超时时继续按原总时限处理。

| 退出码 | 含义 |
|---|---|
| `0` | 没有待答问题，派单已结算成功，且 liveness 为 `live` 或 `exited`。 |
| `2` | 参数无效、Run 与派单不匹配或找不到 Orca CLI。 |
| `3` | 有关联的待答问题，即使派单已显示完成。 |
| `4` | 明确失败或停止，或连续三轮出现查询异常或 liveness 为 `unverifiable`、`lost` 或未知值。 |
| `124` | 达到总时限。 |

默认输出一条状态摘要。`--json` 输出一个对象，包含 `dispatchId` 和 `status`，待答时另含 `messageId` 和 `subject`（Orca 未提供的字段为 `null`），有诊断时另含 `detail`。参数解析错误由 CLI 输出到 stderr。

## handoff（切片 3）

`python3 conflux.py handoff publish|verify --dir <dir> --file <path>` 使用 UTF-8 六行 Markdown，字段固定如下。每个字段值为单行非空文本，行以 LF 结尾。`--file -` 从标准输入读取。

```markdown
# <Title>
ID: <id>
Run: <run>
Task: <task>
Dispatch: <dispatch>
Next: <next>
```

ID 必须完全匹配 `^[A-Za-z0-9._-]+$`且不能为 `.` 或 `..`。目标为 `<dir>/<ID>.md`，以同目录原子发布并按字节核验内容。发布结果为 `0`（created）、`10`（duplicate）、`11`（conflict）、`2`（invalid）。核验返回 `0` 表示匹配，`11` 表示内容冲突，`2` 表示输入无效或文件缺失。

内容校验失败时，退出码为 `2`，stderr 给出具体原因（如 CRLF、缺少末尾 LF、行数不符、字段前缀错误或空值）及上述六行模板。`handoff --help`、`handoff publish --help` 和 `handoff verify --help` 均展示六行 LF 格式。

## evolve

```sh
conflux evolve record --project PROJECT --run-id RUN --category gate_block --target TARGET --symptom SYMPTOM --root-cause CAUSE --evidence EVIDENCE --impact IMPACT
conflux evolve list --json --status open
conflux evolve resolve --id PROPOSAL_ID --status accepted
conflux evolve resolve --category gate_block --status superseded
```

- 三个子命令均支持 `--dir`，优先于 `CONFLUX_EVOLUTION_DIR`，默认目录为 `~/.local/state/conflux/evolution/`。
- `record` 的 `--evidence` 和 `--impact` 可省略。类别限 `routing_miss`、`checklist_gap`、`edge_case`、`rework`、`gate_block`、`doc_drift`、`friction`。非法类别以非零退出。
- `record` 新增事件到 `events.jsonl` 时输出 `recorded`。`target` 去除首尾空白，将反斜杠转为斜杠，去除前导 `./` 与冗余斜杠，保留大小写且不解析符号链接。归一后为空或 `.` 时退出码为 2。去重与聚合也使用历史事件归一后的目标。同一 `(project, run_id, category, target)` 重提时输出 `duplicate`，退出码为 0，事件保持原样。若先前已提交事件但提案写入失败，即使以空 `--impact` 重放，也会根据同类同目标已保存事件中的非空影响及触发条件补齐提案；已同步的提案保持原样。
- 本次影响为空白时仅记事件。本次影响非空时，同类同目标累计涉及至少两个项目、同一项目至少三个不同运行，或类别为 `gate_block`，任一条件满足即创建或更新 `proposals/<id>.md` 为 `open`。后续符合条件的新事件可重新打开 `accepted` 或 `superseded` 提案。`rejected` 提案保持原样，新事件照常记录。
- `list` 为只读，`--json` 返回含 `events` 与 `proposals` 数组的对象，`--status` 仅筛选提案。
- `resolve` 要求在 `--id` 和 `--category` 中二选一，只结案匹配的 `open` 提案。结案状态为 `accepted`、`rejected` 或 `superseded`，输出 `resolved: N`。改写规则或 Skill 须人工冻结。
- 退出码为 0 表示成功（含重复事件或零条匹配）；1 表示 I/O 或数据错误；2 表示参数错误，含空白的必填记录值。
