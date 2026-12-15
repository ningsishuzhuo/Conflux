# Conflux CLI 契约

> **文档定位（人类参考）**：本文供人阅读与排障，不是协调者必读流程。协调者按 Skill 与三车道执行，字段查 `conflux v2 schema <op>`，失败看 stderr 的 `fix=` 一行；仅评审实现或排查疑难时回查本文。

## 策略文件

`policy.json` 的结构如下（`pool`/`unmetered` 及顶层 `pools` 为可选配置）。

```text
{"routes": [{"agent": str, "profile": str, "model": str,
             "billing": "subscription"|"low_cost"|"paid", "keep_open_default": bool,
             "pool"?: str, "unmetered"?: bool}]}
```

路由键为 `(agent, profile, model)`。`model` 支持通配符：仅 `model` 字段允许 `*`，合法字符集 `[a-z0-9*._-]`；`agent`/`profile` 禁止通配，`billing` 为 `paid` 或匹配 Claude/Opus 的通配符一律拒绝。含通配符的策略在加载时按 Orca 目录发现材料化为具体模型路由（目录不可用、过期、零匹配或命中付费模型均 fail-closed），字面路由与通配符展开结果同键时字面路由优先。重复元组、重复 JSON 键、缺失或额外字段、类型错误、空白路由字段和非法计费值均拒绝加载整个策略表。

## dispatch（内部/应急底层入口，仅未冻结）

本入口仅为内部/应急兼容底层通道，日常与冻结任务一律走 `conflux go` / `conflux v2 quick` / `conflux v2 freeze`+`conflux v2 next`，冻结期禁用。

```text
python3 conflux.py dispatch --policy <path> --agent <agent> --profile <profile>
    --model <model> --cwd <directory> [--authorize-paid <reason>]
    [--orca-bin <path>] [--ledger <path>] [--now <iso8601>] -- [Orca 原生参数...]
```

- `--orca-bin` 默认 `orca`。`--cwd` 必须为现有目录，并作为 Orca 子进程的工作目录。
- 付费路由（策略 `billing=paid`，或模型 `id`/`resolvedModel` 命中 Claude/Opus，或池含 `paid`/混合 `billing`）要求非空白理由：传 `--user-directive` 即免另传 `--authorize-paid`，两者均未传才拒绝（含 `--authorize-paid` 空白）。非 `default` 显式模型缺新鲜目录条目或目录过期时 fail-closed；本地策略显式字面非付费路由（含 `claude` 的 `subscription`/`low_cost`）仅在新鲜目录确认 `resolvedModel` 非 Claude/Opus 时保留旧兼容口径并据此判定。未知路由、非法策略、非法工作目录或透传冲突以状态码 2 拒绝，且不调用 Orca。
- `--user-directive <reason>` 或 `--authorize-paid <reason>` 表示用户本轮显式授权，具有最高优先级：免二次确认与不适用额度渠道的币种/金额上限追问，跳过 AGY 5h 配比门禁与 `avoid`/`restricted` 软偏好；`disabled` 与账本记账底线不可绕过。付费路由使用 `--user-directive` 时不再强绑 `--authorize-paid`；其余情况仍按原门禁 fail-closed。`--authorize-paid` 理由仅作授权记录，不当作模型名解析。
- 执行 `orca orchestration worker-start --agent <agent> --model <model>`，随后连接原生参数，保持其顺序和内容。匹配到 `model: default` 路由时，省略 Orca 的 `--model` 参数以跟随客户端默认模型。切片 1 的 `profile` 是本地策略标签，由调用者提供。Orca 的实际配置和工作区选择由 Orca 环境及原生参数决定。
- 原生参数禁止出现 `--agent`、`--model`、`--profile`、`--cwd`，包含 `--flag=val` 形式。匹配路由的 `keep_open_default` 为真且参数未含 `--keep-open` 时，在末尾追加一次。
- 透传 Orca 的 stdout、stderr 和退出码。启用账本时可传原生 `--json` 以获取 JSON 回执。只有退出码为 0 且顶层 `dispatchId` 或 `result.dispatchId` 为非空白字符串时才追加，账本全历史按 ID 去重。成功派单但缺少可解析的 ID 时向 stderr 告警。
- Antigravity 派单必须传入 `--ledger` 和三个数据源，按五小时非缓存 token 配比（默认严格 `agy_non_cache_tokens < 0.6 × codex_non_cache_tokens`，`CONFLUX_AGY_CODEX_RATIO` 可覆盖）及 429 判断；失败退出 2 且不调用 Orca。其他代理照常派单，成功回执落账时获取同目录 `<账本文件名>.lock` 的排他锁。
- `--now` 默认当前 UTC，可传 ISO 8601 固定时钟。账本不存在时视为空。不可解析的账本行会跳过并向 stderr 告警。账本追加失败时将原因写到 stderr，保留 Orca 退出码。

独立审查和 AGY 门禁见 [权威规则](../.agents/skills/autonomy/references/authoritative-rules.md)。

当前合格交互会话担任唯一协调者，独立审查须由新上下文 worker 承担。

工作区选型见 [权威规则](../.agents/skills/autonomy/references/authoritative-rules.md)。

Orca 托管聊天和终端可省略 `--from`。原生外部客户端须建立专用锚点并在 `--` 后传入 `--from <handle>`。若省略参数且 Orca 非零退出并在 stdout 或 stderr 报告 `no_active_sender_terminal`，Conflux 保留输出与退出码，并在 stderr 追加锚点指引。

传入 `--ledger` 时，在 AGY 配比检查之后、调用 Orca 之前创建父目录、尝试短暂获取并释放排他锁，并以追加模式验证已有账本可写。失败退出 2，stderr 提示 `cannot write ledger:`，不派单，也不提前创建空账本。

## usage

`--preflight` 校验策略并在 JSON 中增加原样 `policy_routes` 数组；路径依次为 `--policy`、`CONFLUX_POLICY`、`~/.config/conflux/policy.json`。缺失或无效时 stderr 报错并退出 2，不输出 JSON。`catalog_intersection` 默认只给 `discovered_unlisted_count`（未列管模型计数）；按需用 `--with-unlisted` 展开完整 `discovered_unlisted` 数组。`token_gate` 默认只给 `agy_brain_dirs_count`/`agy_log_dirs_count`；按需用 `--debug-sources` 展开目录路径数组。口径见 [V2 预检](#preflight-与目录预检)。

```text
python3 conflux.py usage --ledger <path> [--codex-sessions-dir <path>] [--codex-jsonl <path> ...] [--agy-brain-dir <path> ...] [--agy-log-dir <path> ...] [--session <id>] [--now <iso8601>] [--preflight] [--with-unlisted] [--debug-sources] [--policy <path>]
```

- 便利贴文件存在时可选输出 `pending_frictions: N`，供用户按需审阅；流程见 [便利贴](../README.md#便利贴)。
- 只读输出一个 JSON 对象，含 `window_hours`、`agy_calls`、`codex_calls`、`other_calls`、`agy_allowed_next` 和 `metric_kind`（`conflux_dispatch_proxy`）。
- `paid_calls` 统计 `billing == "paid"` 的派单，仅用于观测。 `total_dispatches` 统计全部派单。窗口为 `now - 5h < ts <= now`，按 dispatch ID 去重，重复 ID 取窗口内账本最后一条记录。
- 可重复指定 `--agy-brain-dir`，按解析后的目录路径去重，并扫描 `<dir>/*/.system_generated/logs/transcript.jsonl`，对 `created_at` 落在同一窗口的 `PLANNER_RESPONSE` 计量，跳过损坏行与非法时间。实时查询跳过 mtime 早于窗口的文件，固定 `--now` 查询读取历史文件。
- `agy_coordinator` 包含整数 `sessions`（活跃会话数）、`turns`、`input_tokens`、`cache_read_tokens`、`output_tokens`、`total_tokens`（三类 token 之和）和 `max_turn_context_tokens`（各活跃会话时间最新轮的 input + cache read 最大值）。跨目录累加会话、轮次和各类 token，并取最大上下文值。所有显式目录均无活跃轮或不存在时各计数为 0。`cache_hit_ratio` 按 `round(cache_read_tokens / (input_tokens + cache_read_tokens), 4)` 计算，零分母为 0.0。`non_cache_tokens` 为输入加输出，用于 AGY 门禁。`session_contexts` 以日志目录中的稳定会话 ID 为键，值为窗口内最新有效轮次的 input + cache read。同名会话跨目录按轮次时间戳取最新，文件修改时间仅用于实时模式剪枝。省略 `--session` 时沿用全局 `max_turn_context_tokens`。指定非空白 `--session <id>` 时，增加 `session` 和 `session_context_tokens`（未知 ID 为 0），并仅依据后者判断交接。空白 ID 退出码为 2，未读取 AGY 日志时也可指定会话，仍省略 `agy_coordinator`。适用的上下文达到 120000 时增加 `handoff_recommended: true` 并向 stderr 输出一行提示，stdout 仍为 JSON，退出码为 0。低于阈值时省略该字段和提示。
- `cache_drops` 按同一会话的窗口内时间顺序统计。上一轮 input + cache read 大于 20000、本轮 cache read 小于其一半且 input 大于 15000 时计一次，跨会话累加。`cache_drops` 保留总数，`same_model_cache_drops` 和 `model_switch_drops` 分别统计同模型或未知模型、跨模型的骤降。五小时 `non_cache_tokens >= 3000000` 时增加 `high_burn_warning: true` 并向 stderr 输出一行软告警。
- 直接调用 Python 入口且省略参数时省略 `agy_coordinator`。Unix 与 Windows 安装入口在无显式参数时尝试 `CONFLUX_AGY_BRAIN_DIR`，按平台路径分隔符拆分（Unix 为 `:`，Windows 为 `;`）。未设置或为空时自动发现用户目录下的 AGY CLI `.gemini/antigravity-cli/brain` 和 Desktop `.gemini/antigravity/brain`，只纳入存在的目录。
- 提供 Codex 会话 JSONL 时增加 `codex_tokens` 数组。同一路径只统计一次，每项含 `path` 和 `status`，成功时含 `total_tokens`。累计值使用窗口起点或之前的最后一条累计记录作基线，单独出现的 `last_token_usage` 按时间戳和总量去重。文件内最早事件晚于窗口起点时按基线 0 计算。若窗口起点或之前有事件、但没有 token_count 记录，窗口内的 token_count 返回 `missing_baseline`。缺基线或累计量回退时分别返回 `missing_baseline`、`counter_reset`。
- 可重复指定 `--agy-log-dir`，按解析后的目录路径去重，扫描 `acp-server-*.log` 中五小时窗口内的日志；调用次数按 LLM Monitor 事件统计。`agy_safety_monitor` 包含整数 `sir_flash_lite_calls`、`stage3_calls`、`stage3_trajectory_chars` 和日志中包含 HTTP 429 或 RESOURCE_EXHAUSTED 的行数 `rate_limit_429`；出现限流或 Stage 3 调用至少 5 次时增加 `safety_monitor_warning: true` 并向 stderr 输出软告警。直接调用 Python 入口且未传目录时省略 `agy_safety_monitor`。Unix 与 Windows 安装入口在无显式参数时尝试 `CONFLUX_AGY_LOG_DIR`，按平台路径分隔符拆分（Unix 为 `:`，Windows 为 `;`）；未设置或为空时自动发现用户目录下的 AGY CLI `.gemini/antigravity-cli/log` 和 Desktop `.gemini/antigravity/log`，只纳入存在的目录。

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


AGY 派单使用 `--agy-brain-dir`、`--agy-log-dir` 和 `--codex-sessions-dir` 作为数据源；wrapper 自动发现目录，环境变量 `CONFLUX_AGY_BRAIN_DIR`、`CONFLUX_AGY_LOG_DIR` 和 `CONFLUX_CODEX_DIR` 可覆盖。缺少或无法读取数据、Codex 非缓存用量为零、出现 429 或配比不满足（默认严格 `agy_non_cache_tokens < 0.6 × codex_non_cache_tokens`；`CONFLUX_AGY_CODEX_RATIO` 可覆盖默认 0.6，非法、负数或非有限值回落 0.6）时退出 2 且不调用 Orca。`usage` 输出 `agy_non_cache_tokens`、`codex_non_cache_tokens`、`rate_limit_429` 和 `agy_allowed_next`；数据不可用时字段为 null、允许值为 false。

数据源读取失败时 `usage` 的门禁字段均为 null、`agy_allowed_next` 为 false 且 `token_gate_status` 为 `unavailable`；无法读取的 `agy_coordinator` 或 `agy_safety_monitor` 单独为 null，其他成功的观察字段仍可用。显式 `--codex-jsonl` 文件无法读取时该项 `status` 为 `unavailable`，不会改变独立门禁结果；账本或无效观察数据仍按原规则报告错误。

上述交接和以下压缩字段仅是兼容提示，不触发自动操作。Skill 按 min(模型实际可用窗口, 可使用最高档) 判断。适用上下文达到 80000 时返回 `compact_suggested: true`，低于阈值省略；该提示不产生 stderr 输出。

## V2

本机协作模式，用 `conflux v2 <op> --input <file>`（简写 `-f`）读取单个 JSON 对象。推荐始终传 `--input <file>`；省略 `--input` 时 TTY 直接报错 `missing_input` 退出 2、非 TTY 管道等待首字节超时（`CONFLUX_V2_STDIN_TIMEOUT`，默认 5s，0 不限）、显式 `--input -` 强制读 stdin 无超时；未知 op 读 stdin 前即退出 2（`reason=unknown_op`）。退出 2 后查 status，已登记的未知尝试禁止重放。字段不确定先跑 `conflux v2 schema [op]`（无参数列全部 op，有参数给该 op 的 required/optional/example；读 stdin 前处理、不写状态），禁翻源码猜。以下示例只在用户冻结、资源已核实、当前目录为目标工作区时执行。最后的 dispatch 会真实启动 Orca。使用仓库自带 bin/conflux 或已安装的同版入口。

### 派单边界与预检

- 内部/应急底层 `conflux dispatch` 检查当前与目标目录的活跃冻结及本地 preferences.json。匹配 disabled、restricted 或 avoid 即拒绝，default 保守检查同代理所有模型。requirePaid 必须匹配付费策略；`--user-directive` 在未冻结底层入口同样豁免另传 `--authorize-paid`。
- 两种 preflight 均返回 `state_writability`（ledger、friction 的 writable 与修复提示）及 `orca_permissions`。AGY structured 继承父会话权限，不能凭代理名认定只读。
- 池内 `profiles[].costWeight` 是正数静态相对耗额权重，默认 1。同池同 agent/model 不得冲突。执行基础成本为 cost × costWeight，再扣缓存抵免、计失败恢复与返工，协调成本不乘权重。护栏自动成本校准可由请求 `costCalibrate:true`、池 `costCalibrate:true` 或 `CONFLUX_COST_CALIBRATE` 开启：至少 5 条同代理/模型/渠道的实测样本才按中位数调整，权重夹在 `[0.5, 2.0]×静态`，缺样本、无参考成本或异常一律回退静态值，结果在 selection/costs 中标记来源。
- 用户显式授权（`userDirective`，含冻结卡片或本次请求）为最高优先级，决策矩阵见 [授权决策矩阵](../.agents/skills/autonomy/references/authoritative-rules.md#授权决策矩阵)。`dsh` 通道口径以适配器与选路真实行为为准：无 `userDirective` 时 `dsh` 仅 `research`/`verify`/`make`/`design` 且风险 `low`/`medium`、`poolQualified=true`，禁 `review`/`operate`/`coordinate` 与 `high` 风险；有 `userDirective` 时跳过角色/风险/`poolQualified` 限制（任意风险可审），但 `review` 仍要求候选 `independent=true` 且卡 `permission=read`，且 `model="default"` 命中 `restricted` 时仍 fail-closed 拦截。用户点名精确模型时按实时目录解析 `id`/`resolvedModel` 并钉住匹配授权路由（字面或通配），未命中报 `directive_unmatched`；`disabled` 按模型/resolvedModel 硬拦截。其余通道（Claude/Antigravity Opus 等）免二次确认、免不适用额度渠道的币种/金额追问、跳过 AGY 5h 配比门禁及 `avoid`/`restricted` 软偏好；`disabled` 硬拦截与账本记账仍不可绕过，协调者提议或意图模糊不算授权。

### 冻结目录与实机核验

- 在目标 Orca 工作区根目录运行 freeze。快照绑定真实 cwd、设备号及 inode；dispatch、intent、claim 和附 retry 的 receipt 在原目录外拒绝。读取 status 或 progress 不改变绑定。旧快照缺绑定时先核清未决动作并重新冻结新 Run，不得手工修改快照。相同路径替换目录也须重核。
- 卡片 current 会传单个参数 `path:<冻结目录绝对路径>` 给 Orca 的 --worktree。原生 current 指协调者工作区，即使 CLI 在子仓运行也可能落到原仓。禁止请求覆盖 cwd、worktree、repo 或 baseBranch。
- new-child 仍由 Orca 在协调端工作区下创建。仅可使用同一绑定目录的本机专用终端 from。预留前及启动前，terminal show 返回的 handle、worktreeId 必须和指定终端、worktree show 的本地路径及 ID 对应，启动显式绑定 repo ID。托管聊天无可核实的终端、父级不符或元数据缺失均停止，不改成原地写。子工作区不保证携带未提交内容，依赖脏快照的测试不可在新子级替代同版测试。
- 实机检查先执行 `pwd -P` 和 `orca worktree show --environment local --worktree "path:$(pwd -P)" --json`，核对 result.worktree.path。按下例在同一目录冻结和派发只读核验，要求 worker 先报告 `pwd -P`、`git rev-parse --show-toplevel` 与 `shasum -a 256 conflux_routing.py tests/test_v2.py`，和冻结目录逐项比对后再跑测试。路径或指纹不一致立即停止，不能以测试数量代替身份核验。

### 自动派单示例

默认无需创建 routing.json。仅当未传 candidates、未设置 CONFLUX_ROUTING 且用户目录没有 routing.json 时，按现有 policy、本地 TTL 目录缓存与个人偏好对已核实资源池自动枚举候选。支持跨领域低风险 read、S/M 难度的调研、设计、只读制作与验证，不推定工具、独立资格、写权限、质量分或付费许可。此「自动枚举」语境特指无受信 routing.json、未传 candidates 且未设置 CONFLUX_ROUTING 时的默认枚举通道（见 `default_pool_allowed`）：自动枚举仅接受风险 `low`、权限 `read`、S/M 难度、无工具且非独立审查的节点；该通道对 `dsh` 只放行 `research`/`verify` 且仍须 `poolQualified=true`，不代表显式登记候选的全局规则（显式候选允许 `dsh` 承接 `make`/`design` 的 `low`/`medium` 风险任务）。若某代理已配置非 default 精确策略（支持同代理多个 profile），则按目录支持的 effort 自动枚举精确组合，优先精确且缺失/过期目录时 fail-closed，绝不降级 default 绕过禁用；未配置精确策略时仍兼容唯一非付费 default profile。默认渠道资格统一由适配器校验，无固定代理白名单，允许新增已授权非付费渠道并支持单池多代理/多配置混池（通过池内 `agents` 与 `profiles` 数组声明各 `model+effort` 独立估耗、时长、资格与 `trial: true`）；池信任只来自本地策略，绑定任何 `paid` 路由或混合 `billing` 的池一律不信任，且不能由池配置 `unmetered=true` 洗白，缺实测的付费/混合池按 `missing_measurement:<pool>.<field>` fail-closed（快速门禁也会排除）。available=true、cost、seconds 与余额均须实测或有保守依据，不能用示例代替实测。AGY 仍须通过实时门禁（默认严格 `< 0.6 × codex`）。显式配置错误、过期、无合格候选均停止，不回退。

在受控 scratch 准备三个文件，按实际任务替换示例值。freeze.json 只登记一次，预算按各池自身单位。卡片按拓扑顺序列出，可冻结 tools、minimum、deadline（可用秒数）、worktree（current 或 new-child）与指定 route。

```json
{"project":"demo","task":"deck","run":"r1","owner":"session1","confirmed":true,"title":"答辩","contract":"只读核对页数","budget":{"weekly":5},"decisions":["保留原口径"],"next":"核对页数","nodes":{"pages":{"role":"verify","domain":"ppt","difficulty":"M","goal":"页数","inputs":"v3","output":"核对记录","evidence":"逐页渲染","risk":"low","permission":"read","deps":[]}}}
```

key.json 用于查询。

```json
{"project":"demo","task":"deck","run":"r1"}
```

request.json 用于派单。spec 须替换为真实的规范绝对路径，内容为冻结的只读任务说明和回报要求。示例余额与 Unix 失效秒数须换成当前实测值。外部终端另传 from 专用锚点，Orca 托管内省略。

```json
{"project":"demo","task":"deck","run":"r1","owner":"session1","epoch":1,"version":1,"node":"pages","action":"verify-v3","target":"deck-v3","spec":"/absolute/scratch/pages.md","authorized":true,"pools":{"weekly":{"agent":"codex","available":true,"cost":2,"seconds":120,"balance":10,"closing":2,"expires":1800000000}}}
```

```sh
bin/conflux v2 freeze --input "$SCRATCH/freeze.json"
bin/conflux v2 dispatch --input "$SCRATCH/request.json"
bin/conflux v2 progress --input "$SCRATCH/key.json"
```

- 以 project、task、run 为键，使用稳定公开短标识。freeze 仅限明确冻结，contract 保存原文或结构化原件，decisions 含否决及理由，nodes 依赖先列（节点可附 `stage` 与 `scope`，顶层可附 `stageBudgets` 与 `coordPool`）。status 可省 run，private=true 仅供本机受控读取。所有更新另带当前 owner、epoch、version，初值 1，使用命令返回值继续。未变更不递增。声明均由受信协调者核实，不能抵抗同账户篡改。
- freeze 节点新字段：`inputs` 可为单行字符串或非空单行字符串数组（入库以 `；` 拼接为单行）；`unlock` 为 `"accept"`（默认）或 `"receipt"`，仅当下游角色为 research/design/make/verify 且依赖风险不构成高风险写时可用 `receipt`（见 [依赖解锁语义](#依赖解锁语义)）；`source` 为 `{kind: "remote-pr"|"local", url, headSha?}`（headSha 为可选 40 位 hex）。freeze 做静态资格预检：纯静态确定性死局以 `invalid_field:qualifications.node.<id>` 拒绝；无静态候选时不拦，仅在返回的 `warnings` 中提示（如 `qualifications:no_static_candidates`）。
- checkpoint 带 next、可选 blocker、decision、files（已定版原件的真实绝对路径数组，每版不同路径）与 untrackFiles（解绑已变化、已删除或不再跟踪的原件路径数组）。只有本次命名的文件跳过指纹校验：files 重新登记指纹，untrackFiles 移除绑定；未命名的变化原件仍以 `artifact_fingerprint_mismatch:<12hex>` 拒绝（后缀为路径摘要，不外泄路径）。`dispatch`/`intent` 可同样带 `untrackFiles` 豁免本次产物前置校验，命中的路径记入 attempt 的 `artifactSkips` 留痕；未点名项仍严格校验。记录类 op（receipt/settle/feedback/bind）与 close/archive 跳过产物前置校验，避免在途自锁。`source.kind="remote-pr"` 且 `role=review`、`permission=read` 的节点 dispatch/intent 自动豁免本地产物前置校验。close/archive 只带当前 owner/epoch/version，须在冻结目录执行，已定版产物变化不阻塞收口，但有未知/launching 在途尝试时默认 `inflight_attempt` 拒绝（显式 `force:true` 例外），收口后再写入返回 `already_closed`。
- claim 带 new 新会话、stopped 与 reconciled 均为 true，表示旧协调者已隔离、原生对账完成。文件变化拒绝写入。单个 runs.json 以 SHA-256 检查完整性，同目录排他锁、临时文件和原子替换保证跨 Run 预留串行。身份索引扫描快照，无单独数据库。损坏须人工恢复，勿删除锁。
- 脱敏原因码：v2 失败仅向 stderr 输出 `reason=<code>` 机器可读短码，路径、用户名和令牌样内容不外泄；进度表对模型、理由与执行者做公开值清洗，敏感或超长内容显示为隐藏/缺失，原文仅在受控 `status private` 内核对。完整对齐码见 [错误码](#错误码)。
- 特殊能力按需由协调者登记在 ~/.config/conflux/routing.json，或由 CONFLUX_ROUTING 指向文件，结构为 {"candidates":[...]}。每项含精确 route 三元组、pool、channel、ability 三元组、permissions、risks、tools、quality、cost、seconds 和 allowed、available、local。受信目录优先。
- v2 dispatch 在 V2 锁内按岗位、领域、难度、风险、权限、工具和本机可用性筛选。旧协议无目录时兼容内联 candidates。独立审阅要求 `permission=read` 和候选 `independent=true`，须新上下文（有无 `userDirective` 均不豁免此关）。DSH：无 `userDirective` 时仅 `research`/`verify`/`make`/`design` 且风险 `low`/`medium`、`poolQualified=true`，禁 `review`/`operate`/`coordinate` 与 `high`；有 `userDirective` 时跳过角色/风险/`poolQualified` 限制（任意风险、含 `review` 可审），但仍须过 `independent`/`permission=read` 关，且 `model="default"` 命中 `restricted` 时仍 fail-closed。用户点名精确模型时按实时目录解析并钉住授权路由（字面优先/通配授权），未命中报 `directive_unmatched`。AGY 实读原五小时门禁（默认 0.6 配比），禁止用外部布尔值替代。模型 default 省略 --model，不得指定 effort。同一节点同一代理连续失败 2 次触发连败降级：存在未冷却候选时优先切其他代理并在 `plan.selection.failureDowngrade` 记录、理由含“连败降级”；`pull_sync` 将 `worker-show` 终态失败记为 `failed`，失败尝试可重派（`operate` 除外，须升级车道）；`receipt` 支持 `result="failed"`。任务标题在 `plan.title` 与 Orca `--task-title` 强制单次 `[role] ` 前缀（幂等）。无合格候选时 stderr 另输 `rejected=<类>:<计数>,...` 淘汰计数（类如 route/capability/channel/catalog/pool），主码仍为 `no_eligible_candidate`。
- pools 以共享池为键（可选 `unmetered=true` 表示无服务商硬余额：跳过 `balance` 可用额与过期硬卡，但冻结 `budget` 上限仍硬卡，趋势走未知保守路径；订阅/无硬额度池置此位，禁填假 balance），可选 `sharedPool` 标识实际共享池（未设时以池键标识；`sharedPoolUnknown=true` 时未知池保守加罚但不锁死），按持久化 `sharedPool` 身份跨 Run 去重，异池同名不扣（`intent` 同样识别 `sharedPool` 与 `coordPool`）；`absent` 确认未发生且无 `actual` 时释放池占位与预算，未知状态仍锁定。跨池 `coordReserve` 独立记在 `coordPool`/`coordSharedPool`（缺失 `coordPool` 配置或别名信息时若需协调扣款则拒绝，绝不静默漏扣），并防重、按实测/未发生正确释放与计入预算。balance 为扣除已结算后的可用量，closing 为收尾预留，可选 `reserves`（`coordinate`/`review`/`recovery`/`closing`）、`coordReserves`（按 `id`/`node`/`role` 去重）、`coordPerWork` 与 `coordBurnRate`（仅在同单位且来源可信、`burnTrusted` 未置 false 且 `burnSamples >= 1` 时生效，按剩余工作/时间与在途负载及 `coordReserve` 去重计提动态沟通预留，绝不重复计提或虚构）；`frozen=true`、过期、`rateLimitUntil > now` 或 `rateLimit429 > 0` 停用。可选 `capacity`+`windowSeconds`+`resetAt` 或同单位 `burnRate` 计算消耗趋势（须单位一致且来源可信，缺失、冲突或 `free > capacity` 不虚构可信趋势，兼容旧单池）：趋势推算始终使用真实池余额，禁止使用 Run/阶段截断余额；额度偏快时施加跨池软避让，配合 `coordPool` 施加实际共享池同池软避让，明显优势仍可同池，未知或异单位趋势保守加罚但不锁死。可用额取扣除全部在途与去重预留后的余额、扣除本 Run 实耗和未结预留的冻结预算以及阶段预算（`stageBudgets`/`budget.stages`，同时受阶段 `cap` 与分池上限约束，禁止跨币种混加）三者较小值。双向增量成本分列协调成本（`coordCost`、`review`、`coldStart`、`handoff` 扣减 `coordCacheCredit`）与执行成本（`cost` 扣减 `cacheReuseCredit` 加 `failure × (recovery + rework)`），禁止跨币种混加；总耗时（`seconds + coordSeconds`）受 `deadline` 约束；`dispatch` 返回 `costs` 与 `credibility`（无实测标 `缺实测`/`估算`，绝不虚构）。排序按新增付费、Avoid 兜底层级、综合分（含消耗压力、同池软避让、偏好近距软优势与有限实绩调序）、总耗时与同模型保守档位顺序（S 选低档、M 选 `medium` 或保守低档，不把不同模型档位直接等价，平局绝不按字典序误选 `high`），无固定模型平局偏袒；偏好仅在资源相近时提供软优势而不压过池消耗压力，且不被历史实绩覆盖。paid 及 Claude/Opus（或个人偏好 `requirePaid=true`）必须精确 paid 策略和本次 paid 对象，含 authorized=true、route、channel、run、node、owner、epoch、version、purpose、currency、cap，币种与池一致；付费判定同时核对模型 `id` 与 `resolvedModel`（双字段任一命中即需付费），通配符策略同样拒绝付费模型；含 `paid` 路由或混合 `billing` 的池按 `paid` 处理且永不信任。请求禁止注入 `catalog` 字段；显式模型/档位在目录缺失、过期或失效时一律拒绝。
- 新增只读与运维子命令：`conflux v2 catalog`（只读调用 `orca agent models --json` 并按 TTL 缓存，返回与加载期材料化后 `policy.json` 路由的交集（含 `discovered_unlisted_count`；完整数组仅按需展开）、`verified`、`default_routes` 与 `missing_from_catalog`，绝不自动扩权）、`conflux v2 preflight`（合并策略、目录交集与个人偏好统计；可带可选 `{project, task, run}`，命中已冻结 Run 时回显 `coordPool` 并产出 `dispatchPoolsTemplate`（各池 `balance:null`、`closing:0`、`expires:null`、`unmetered:false` 占位）与 `measurementRequired`（待回填的 `pools.<pool>.balance/expires` 清单）；未命中时模板池为空。`conflux usage --preflight` 同样自动按 TTL 发现目录，默认只给计数：`discovered_unlisted_count`、`agy_brain_dirs_count`、`agy_log_dirs_count`，按需用 `--with-unlisted`/`--debug-sources` 展开）、`conflux v2 merge-prefs`（合并 `base` 与 `override` 个人偏好 JSON 到 stdout，不改写用户文件）、`conflux v2 perf`（查询或经 `confirmed=true` 解除 `suspended` 状态进入 `reverify`）、`conflux v2 schema [op]`（只读打印字段 schema，不读 stdin、不写状态；字段不确定先跑它）。
- 仓外个人偏好文件默认为 `~/.config/conflux/preferences.json`（可用 `CONFLUX_PREFERENCES` 指定），结构为 `{"version":1,"rules":[{"agent":str,"model"?:str,"effort"?:str,"tier":"preferred"|"normal"|"avoid"|"disabled"|"restricted","priority"?:int,"roles"?:[str],"domains"?:[str],"modes"?:["chat"|"terminal"],"requirePaid"?:bool}]}`；仅在加载期材料化的策略路由内收窄与排序，严格层级优先（`disabled > restricted > avoid > preferred > normal`）并合并 `modes`/`requirePaid` 约束：`disabled` 严格拒绝且禁止降级 `default` 绕过，`avoid` 仅作无其他合格候选时的兜底且禁止通过换档或 `default` 规避，`preferred` 仅在资源相近时优势且不被本地实绩覆盖。
- 已知多档的精确模型必须显式选档。命中 restricted 时，restrictedAuthorized 或 paid 须为对象，authorized 为 true 且 run、node、owner、epoch、version、route、channel、effort、environment、mode 全部精确匹配（无档位或模式填 null）。付费另验原有 paid 授权。禁止用 default 绕过 restricted。
- 本地实绩存 `~/.local/state/conflux/v2/perf.json`，按 `(agent, model, modelVersion, effort, environment, domain, role, difficulty[, mode])` 隔离。目录 resolvedModel 映射回请求路由，缺实测模型不计分。运行时模型、版本、档位、环境或指定模式漂移时清空目标单元旧样本，漂移尝试不参与重验计分。细粒度样本不足时分层池化：同版本先按 `(agent, model, version, effort, domain, role)` 汇合，再按去掉版本的核心维度汇合，至少 5 个有效样本才有限调序（±0.15）；同版本 `suspended` 仍阻断，`reverify` 只抑制加成而不借用旧历史；试用限低风险非付费且非 `default`/非独审操作节点，可通过显式 `candidates` 或池内 `profiles` 的 `trial: true` 接通真实派单，必须提供正数独立 `trialBudget`和有效 perf，排除 coordinate、review、operate 及独立任务。按 agent 与解析后模型共享冷启动试用额，`trialColdStartCount` 为 1–3 的整数，默认 N=3。冷启动仍计入累计预算与试用次数，耗尽后要求含本次的全局试用数不超过总派单数乘 `trialMaxRatio` 向下取整（比例始终须大于 0 且至多 0.05）；同一次 `attempt` 在 `receipt` 与 `accept` 间最多计 1 个有效样本；`receipt`/`accept` 传 `majorError=true` 立即暂停该单元；版本或实测模型漂移标 `reverify` 重验。`receipt` 可传 `actualModel`/`actualEffort`/`actualEnvironment`/`actualVersion`/`actualMode` 登记实际运行信息（存于 `observed`），与请求（`plan.requested`）严格区分，`default` 不传 `--effort` 且不冒充实测。`progress` 仅向 stdout 输出纯文本 Markdown 表格（含模型/档位与选路依据）并可附单行流程图，禁止生成展示文件；仅复杂多维矩阵或交互对照且支持 `ORCA_CHAT_SCRATCH_DIR` 时用 `orca-chat-visuals` 内联 HTML，不属于额外 `.md` 文件。
- v2 dispatch 自动生成 attempt，先持久化，再从当前目录调用 orca orchestration worker-start，成功时记账绑定 dispatch。失败先核对 request-show、inbox、worker-list 及产物。可用 bind 补 node、attempt、dispatch。非派单外写用 intent，带 node、action、target、attempt、pool、reserve、balance、closing、expires、authorized=true（可带 `untrackFiles`），禁止用它绕过托管派单。选路无果（`no_eligible_candidate`）后同一 Run 同一节点进入 300 秒冷却，重复派单返回 `dispatch_paused`；冷却签名由 epoch、池快照（balance/closing/expires/available/frozen/capacity/unit/currency/sharedPool/sharedPoolUnknown/windowSeconds/unmetered）、配置文件内容摘要（catalog 文件取路径+mtime+size）、difficulty 与 userDirective 有无共同构成，签名变化才可提前重新选路；禁止靠刷新时间戳绕过。收到两码立即暂停该节点并报告阻塞，条件确实变化后才重试。
- receipt 带 node、attempt、dispatch、message、result（done、failed 或已确认未发生的 absent）、stopped=true、evidence、可选 actual（及/或分列 `coordActual` 与 `execActual`，三者共存时须一致，缺项不虚构；非法值分别以 `invalid_field:coordActual`/`invalid_field:execActual` 拒绝）和实际回报的公开执行者短标识 executor。未回报执行者时进度表只标派单配置或未回报，时间按 UTC 展示。非 Orca 动作用目标回执与消息唯一号。迟到或重复拒绝，保留原生记录。未结算用 settle 带 node、attempt、bill 与 actual（或 `coordActual`+`execActual`）。确认未发生时在 receipt 附 retry 对象（新请求的 action、target、spec、authorized、pools 等），先保存 absent 再自动派一次不同池、渠道与执行配置的合格备用。备用未通过时原回执仍保存。亦可只对账，稍后按新版本调用 v2 dispatch 自动换路。不得修改动作、目标和 Spec 摘要。非派单外写仅一次 takeover=true（同样受 `stageBudgets` 与共享池去重约束）。退回重做须新动作号和 reworkConfirmed=true，第三轮 fresh=true。禁止借返工重复外写。
- accept 带 node、state、evidence。passed 可附 reviewDispatch（非空且不同于本节点全部历史派单）及 artifactFingerprint（64 位十六进制，可带 sha256: 前缀），随审查记录保存；远端 PR 审查可附 `externalRef: {url, headSha?}`（headSha 可选 40 位 hex，非法以 `invalid_field:externalRef.*` 拒绝）替代本地指纹绑定。passed 要求 screen=true、review=APPROVE、independent=true（缺 screen 以 `accept_screen_required` 拒绝）；防自审另核 reviewerOwner/reviewSession 不等于协调者、reviewDispatch 不等于实施派单，防打回未返工强收要求 REQUEST_CHANGES/returned 之后有更新的有效 done 尝试（或多于一次完成记录）。waived 要求 userConfirmed=true；传 `incremental=true` 时按风险校验（`low` 允许增量；`medium` 须带非空且未标 `scopeUncovered` 的 `scope` 并完整覆盖节点冻结 `scope`；`high` 与 `review`/`operate` 岗位须带 `fullVerified=true` 禁止仅增量放行）。returned、void 或 `invalidate=true` 沿依赖链作废已有尝试，若附 `changedScope` 则同时按风险作废 `scope` 重叠节点（可选 `invalidateHighRisk=true`），不误伤无关已通过低风险节点。下游未启动节点保持待核验，依赖恢复前不得启动。失效尝试的迟到回执只对账，不能通过或豁免。首跑、确认未发生后的接管、允许的返工均在预留成功后重新待核验，旧验收证据保留在 reviews，已完成的 operate 禁止重放。feedback 带 node、draft（当前快照版本）、state（pending/accepted/deferred/rejected）、reason、impact、可选 retest（高风险 `accepted` 且带 `retest` 或显式 `invalidate=true` 触发作废），追加历史。progress 仅向 stdout 输出精简纯文本 Markdown 表格（含 `协调成本`、`执行成本` 分列与 `可信度`，无实测禁止虚构，多币种实测分列不混加），不创建展示文件。由 worker 使用原生 task-update 被动登记，协调者按回执更新快照并在对话中贴表。标识只填公开短名称，敏感内容通过 private 核对。耗时截至快照时间，区间仅统计已完结尝试。handoff 带 node 导出六行并按最高节点风险校验（`medium`/`high` 核无 `pending` 反馈、已通过证据及产物指纹一致；`high` 另禁未解除阻塞、非 `highRiskConfirmed` 豁免及仅增量未全验通过），仍须走既有 publish 和 verify。
- replay 读取离线同输入配对结果，见 test_replay。登记版本、渠道、effort、工具及岗位领域难度，3–5 个 smoke 后锁 checker、隔离环境和隐藏反例，主观盲评分歧交人复核。每层预冻 minimum 和 tolerance，所有指标越低越好。quality.* 记录首轮失败、严重漏报、回归、来源错误及人工拒绝，pool.*、fee.* 按池及币种分别计入失败、返工和评测分摊。seconds 为端到端秒数，可加首成果、阻塞、恢复、启动延迟、提示词长度和配置量。violations 列授权越界、重复外写或错误放行。输出逐项、median、P95。质量不退且同一资源或速度逐例改善才可建议小流量试用，不证明等效，不改变默认。别名、工具或提示变化仅复测受影响组合。


### Preflight 与目录预检

- `conflux usage --preflight`：在用量 JSON 上增加 `policy_routes`、`catalog_intersection` 与目录诊断；默认只给计数 `discovered_unlisted_count`、`agy_brain_dirs_count`、`agy_log_dirs_count`，按需用 `--with-unlisted` 展开未列管模型数组、用 `--debug-sources` 展开 AGY 目录路径数组。
- `conflux v2 preflight`：合并策略、目录交集与个人偏好统计。可带可选 `{project, task, run}`：三者齐全且唯一命中已冻结 Run 时，回显该 Run 的 `coordPool` 并产出 `dispatchPoolsTemplate`（按冻结 budget 各池给 `balance:null`、`closing:0`、`expires:null`、`unmetered:false` 占位）与 `measurementRequired`（`pools.<pool>.balance`、`pools.<pool>.expires` 待回填清单）。未命中或未带三元组时模板池为空、仅给模板形状。模板是待回填结构，不是可直接提交的池快照：协调者照清单向服务商核数回填，仍不猜、不虚构；订阅/无硬额度池回填时置 `unmetered:true`，不要编造大额 balance。

### 依赖解锁语义

- `unlock:"accept"`（默认）：下游 dispatch/intent 要求每个 dep 已 `accept(passed/waived)`，accept 本节点 passed 前同样要求 deps 已通过；未满足以 `dep_not_accepted:<id>` 拒绝。
- `unlock:"receipt"`：下游仅要求每个 dep 最近一次 attempt 为未作废的 `done` 且 acceptance 非 returned/void；未满足以 `dep_not_done:<id>` 拒绝。`receipt` 模式仅允许下游角色 research/design/make/verify，且 dep 为高风险而下游非只读时 freeze 以 `invalid_field:nodes.unlock` 拒绝。阶段末统一审查 + 出口 handoff（全节点 passed/waived）不变。

### 错误码

| 码 | 语义 |
|---|---|
| `missing_input` | 省略 `--input` 且 TTY，或非 TTY 等待首字节超时；显式 `--input -` 无超时。修复：传 `--input <file>`。 |
| `missing_field:<name>` | 必填字段缺失；字段类型见 `conflux v2 schema <op>`。 |
| `invalid_field:coordActual` / `invalid_field:execActual` | receipt/settle 分列实测值非法。 |
| `invalid_field:nodes.unlock` | unlock 枚举非法，或 receipt 模式角色/风险约束不满足（见依赖解锁语义）。 |
| `invalid_field:nodes.source.*` / `invalid_field:externalRef.*` | source/externalRef 的 kind、url、headSha（40 hex）非法。 |
| `dep_not_accepted:<id>` | accept 模式 dep 未 passed/waived。 |
| `dep_not_done:<id>` | receipt 模式 dep 最近 attempt 非未作废 done。 |
| `accept_screen_required` | accept passed 缺 screen=true。 |
| `attempt_not_done` | accept 前无已完成 attempt。 |
| `rework_not_confirmed` | 返工 intent/dispatch 缺 reworkConfirmed=true。 |
| `spec_fingerprint_mismatch` | spec 文件身份/内容指纹不一致（路径非常规绝对路径或已变更）。 |
| `artifact_fingerprint_mismatch:<12hex>` | 已登记原件指纹漂移；后缀为路径摘要，对照 `status private` 定位。 |
| `dispatch_paused` | 同 Run 同节点 300 秒冷却内重复派单，签名未变化。 |
| `no_eligible_candidate`（+ stderr `rejected=...`） | 无合格候选；stderr 淘汰计数示例 `rejected=route:1,capability:2`。 |
| `directive_unmatched` | 用户点名精确模型未命中实时目录或授权策略路由；按 `fix=` 核对模型名或改用精确目录模型。 |
| `reason=unknown_op` | 未知 op（读 stdin 前退出 2）。 |

### V2.3 最小 JSON 样例（可整段复制）

以下四份从 `conflux v2 schema <op>` 的 example 同源整理，替换真实值后即可使用；`epoch`/`version` 每次用上一步返回值续跑。远端 PR 审查注意事项：`target` 只填短标识（如 `pr-123`，URL 含 `:`/`/` 不合 label 正则），完整 URL 与 headSha 放节点 `inputs`、`source.url`、本地 spec 文件与 accept 的 `externalRef`。

freeze.json：

```json
{"protocol":"2.3","project":"demo","task":"pr-review","run":"r1","owner":"session1","confirmed":true,"title":"审查 PR-123","contract":"只读审查远端 PR，结论须回引 headSha","decisions":["远端审走 source.remote-pr"],"next":"make","budget":{"main":100},"coordPool":"main","nodes":{"make":{"role":"make","domain":"code","difficulty":"M","goal":"产出改动","inputs":"本地工作区","output":"改动文件","evidence":"单测输出","risk":"medium","permission":"write","deps":[]},"review":{"role":"review","domain":"code","difficulty":"M","goal":"独立审查 PR-123","inputs":["https://example.invalid/pr/123"],"output":"审查结论","evidence":"回引 headSha 的结论","risk":"low","permission":"read","deps":["make"],"source":{"kind":"remote-pr","url":"https://example.invalid/pr/123"}}},"qualifications":[{"route":["codex","default","default"],"ability":["make","code","M"],"tools":["shell","file"],"permissions":["read","write"],"risks":["low","medium","high"],"allowed":true,"available":true,"local":true,"pool":"main","channel":"local","cost":1,"seconds":120,"quality":0.9},{"route":["codex","default","default"],"ability":["review","code","M"],"tools":["shell","file"],"permissions":["read"],"risks":["low"],"independent":true,"allowed":true,"available":true,"local":true,"pool":"main","channel":"local","cost":1,"seconds":120,"quality":0.9}]}
```

dispatch.json（request.json；spec 须为真实存在的本地绝对路径文件，含 PR URL、headSha 与审查指令）：

```json
{"project":"demo","task":"pr-review","run":"r1","owner":"session1","epoch":1,"version":1,"node":"review","action":"review-pr-123","target":"pr-123","spec":"/absolute/scratch/review-pr-123.md","authorized":true,"pools":{"main":{"balance":90,"closing":0,"expires":4000000000,"unmetered":false}}}
```

receipt.json：

```json
{"project":"demo","task":"pr-review","run":"r1","owner":"session1","epoch":1,"version":2,"node":"review","attempt":"review1","dispatch":"live1","message":"done","result":"done","evidence":"审查结论回引 headSha","stopped":true,"actual":1}
```

accept.json（passed 式；远端审可附 externalRef 替代本地 artifactFingerprint）：

```json
{"project":"demo","task":"pr-review","run":"r1","owner":"session1","epoch":1,"version":3,"node":"review","state":"passed","screen":true,"review":"APPROVE","independent":true,"evidence":"独立审查结论","externalRef":{"url":"https://example.invalid/pr/123"}}
```


## V2.3
新任务 freeze 默认 protocol="2.3"（完整可复制样例见 [V2.3 最小 JSON 样例](#v23-最小-json-样例可整段复制)），显式版本仅接受该字符串，每个逻辑任务一个 Run，节点按阶段登记。沿用可信资源池名称、单位与总预算，确认宿主实际订阅后传 coordPool，未知不猜、展示告警。跨 Run 仅用同 task 的 parentRun、parentVersion 续接，不重置预算、尝试及返工。新会话先对账 claim。
派单只描述要求并提供冻结预算各池实测快照，不内联候选。优先受信 routing.json，否则在冻结时用 qualifications 一次登记有证据的完整候选（含写入和独审资格），缺省只自动枚举合格低风险只读。唯一候选核对排除原因，连续同档重估成本及替代。用户点名才可冻结 route 和 userDirective。按每步影响、时限及工具重新估难度，变更时附 difficulty、difficultyReason，不降风险和验收。审写隔离。
同风险同目录的小改动核对净差异后合并，敏感操作拆开。重复审批先检查工具选择，不自动放行。仅报告阶段变化、阻塞和验收，按消息 ID 去重。可信 Conflux 仓库的确定性测试、差异检查由验证岗运行  python3.12 conflux_check.py tests 或 diff，失败才安排诊断。独审复用同快照可信证据，风险升高重跑，禁止重复派单跑同组测试。
协议字段为字符串 "2.3"。内部/应急底层入口不具备父预算约束。资格按 candidates 结构提供，受信目录存在时取代冻结资格，不混合。未核实写权限或独审能力时停止。selection.count 按路由、档位、环境、池去重。继承要求同 owner、同预算、同协调池，无未结操作，已有记录的卡不可替换，旧 Run 封存。协调者负责保持任务标识和资格真实。
本地 tests 仅对可信仓库使用。默认重跑；确认确定性且能提供外部依赖和环境指纹时设 CONFLUX_CHECK_DEPS，结合工作树、命令、进程环境指纹最多复用最近成功结果 300 秒。外部输入不明、风险升高时取消该变量。diff 不缓存。无额外展示文件。
