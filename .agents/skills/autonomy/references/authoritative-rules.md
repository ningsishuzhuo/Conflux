# 权威规则

- [工作区选型](#工作区选型) · [AGY 独立审查门禁](#agy-独立审查门禁) · [只读审查与审批副产物](#只读审查与审批副产物) · [Antigravity `update_steps` 任务清单](#antigravity-update_steps-任务清单) · [付费渠道、用户显式授权与 Antigravity Opus 红线](#付费渠道用户显式授权与-antigravity-opus-红线)（含 [授权决策矩阵](#授权决策矩阵)） · [信息可视化分层](#信息可视化分层) · [Orca 原生能力速查](#orca-原生能力速查先探测当前版本支持情况)

## 工作区选型

冻结时在目标工作区根目录执行 freeze。卡片 current 适用于只读及串行单写，V2 传 `--worktree path:<冻结的真实 cwd>`，协调者严格不写。原生 `--worktree current` 指协调者工作区，冻结派单禁用。仅当 ≥2 个可写 worker 并行修改同一 Git 仓或当前工作区有未提交改动需隔离时，使用 `--worktree new-child`。父级由 Orca 协调端决定，仅支持经本机核对属于冻结目录的专用终端 from。无可验证父级、父级不符或依赖未提交改动而无法保证输入一致时停机，禁止降级原地写。日常禁用无父级 `new-top-level` 和 `orca worktree create --no-parent`；目标分支已有 live worker 时优先 `orca orchestration send` 复用。

## AGY 独立审查门禁

冻结后审写分离，独立只读审阅走 `conflux v2 dispatch` 进入 Orca，保留 dispatchId。选择 AGY 时须满足五小时 `agy_allowed_next: true`（默认严格 `agy_non_cache_tokens < 0.6 × codex_non_cache_tokens`，`CONFLUX_AGY_CODEX_RATIO` 可覆盖，且 `rate_limit_429 == 0`）；数据源缺失或 Codex 为零均拒绝。不满足则自动重筛其他独立新上下文合格候选，无合格者阻塞，使用同一产物快照与冻结验收标准。

## 只读审查与审批副产物

冻结后走 Orca 时，以 `worker_done` 内联回报，行数见 [派单规则](../../dispatch/SKILL.md)；Orca 的 `--spec-file` 路径按 dispatch 规则放会话 scratch 或临时目录。串行审查时内联同一快照的验证岗摘要与改动清单；并行审查时先内联改动清单与冻结验收标准，协调者合流时核对同一快照的验证岗回执，证据缺失不得验收，停审见下。AGY 及 Claude 只读审查均禁止传 `/tmp` 或工作区外证据路径；AGY 仅读工作区内文件，禁仓外路径。Claude 的 Orca 只读审查同样在 `--spec-file` 内联证据。

Task 已有正式 `worker_done` 且期间存在 `orchestration approve` 时，出现 `New messages` 或 `lost` 先核对 `inbox`。确认 `--reason` 邮件确属该审批副产物后先 `worker-stop` 再释放，原 `APPROVE` 继续有效。无对应审批的普通 `lost` 按真实失联处理。

中等任务实施者自检实测全绿后默认并行派客观初筛与独立审查；初筛转红立即 `orca orchestration worker-stop` 或终止 subagent，作废本轮审查。

## Antigravity `update_steps` 任务清单

- 仅冻结 ≥3 步 DAG 启用；1–2 步、问答与打磨期跳过。
- 对齐冻结 DAG 一级节点（3–8 步）；冻结后只改状态不改标题。
- 禁发空回合，始终与每步首条工具调用并行附带。
- 仅作进度镜像，不作验收证据；唯一凭证为实测与 `worker_done`。

## 付费渠道、用户显式授权与 Antigravity Opus 红线

**用户显式授权最高优先级**：用户本轮显式点名或授权某渠道/模型（统一涵盖 Claude、Claude Code、Antigravity Opus、`dsh` 等全部通道）时，免二次确认、免不适用额度渠道的币种/金额上限追问、跳过 AGY 5h 配比门禁及 `avoid`/`restricted` 软偏好；冻结派单用 `userDirective`，未冻结底层入口用 `--user-directive` 或 `--authorize-paid`（后者已豁免另传前者，单独提供同样算授权，且其理由不作模型名解析）。仅保留 `disabled` 硬拦截与账本记账底线；协调者主动提议或意图模糊不算授权。用户点名精确模型时按实时目录解析 `id`/`resolvedModel` 并钉住匹配授权路由，未命中报 `directive_unmatched`。本地策略显式字面非付费路由（含 `claude` 的 `subscription`/`low_cost`）仅在新鲜目录确认 `resolvedModel` 非 Claude/Opus 时保留旧兼容口径；缺/过期目录 fail-closed。各渠道放行边界以本矩阵为准（行为真源见 CLI 契约的通道硬校验）。

### 授权决策矩阵

| 渠道 | 无 `userDirective` | 有 `userDirective` | 仍不可绕过 |
| --- | --- | --- | --- |
| Claude / Antigravity Opus / 付费渠道 | 按 `paid` 授权：加载期材料化策略路由（模型通配符字面优先、`id`/`resolvedModel` 双字段核验）+ 本次 paid 对象（币种/上限/route 等） | 免二次确认与币种/金额追问 | `disabled`、账本记账 |
| `dsh` | 仅 `research`/`verify`/`make`/`design` 且风险 `low`/`medium`、`poolQualified=true`；禁 `review`/`operate`/`coordinate` 与 `high` | 跳过角色/风险/`poolQualified` 限制（任意风险、含 `review` 可审） | `review` 仍要求候选 `independent=true` 且卡 `permission=read`；`model="default"` 命中 `restricted` 时 fail-closed |
| AGY（Antigravity） | 五小时门禁（`agy_allowed_next` 等） | 跳过 AGY 5h 配比门禁 | `disabled`、数据源 fail-closed 的账本底线 |
| 其他/通用渠道 | 按岗位/权限/风险/工具硬筛与个人偏好 | 跳过 `avoid`/`restricted` 软偏好 | `disabled`、账本记账 |

注：`default_pool_allowed` 的 `dsh` 限调研/验证语境仅指无受信目录、无冻结资格时的自动枚举通道（仍仅低风险只读），不代表显式登记候选的全局规则。同一节点同一代理连续失败 2 次触发连败降级，存在未冷却候选时切其他代理；`operate` 失败不自动重派。

未获该授权时，全部付费代理与 Antigravity Claude/Opus 均按 `paid` 授权管理，冻结后经加载期材料化策略路由与适配器校验（付费模型 `id`/`resolvedModel` 双字段拒绝，含 `paid` 或混合绑定的池永不信任），逐渠道核对本次用途、明确授权、币种与费用上限，禁止继承许可。个人具体模型、档位与模式偏好（如优先、避让、仅 Chat、受限须 paid）配置于仓外 `~/.config/conflux/preferences.json`（或 `CONFLUX_PREFERENCES`），不写入公共规则与算法。
严禁其他池异常时擅自用 Opus 或付费渠道替补，或借 `model: default` 偷渡。

## 信息可视化分层

以让使用者一眼看懂任务和全流程为目标，禁止用长段嵌套圆点列表糊弄。常规草案/冻结确认单/进度/结案单默认用单行流程图（`A → B → [C ‖ D] → E`）加精简 Markdown 表格，零额外文件、全终端通用；仅复杂多维矩阵、数据图表或交互对照且环境支持 `ORCA_CHAT_SCRATCH_DIR` 时，优先用 Orca 内联 HTML（`orca-chat-visuals`）。它是聊天气泡内联富媒体，不属于被禁止的“额外 `.md` 展示文件”。

## Orca 原生能力速查（先探测当前版本支持情况）

- 冻结任务只用 v2 dispatch，禁止原生手工重派。停止状态未知则锁定对账，确认未发生后用 receipt 携带 retry 自动接管一次。
- 等待界面稳定用 `orca terminal wait --for tui-idle`。
- 读取输出用 `worker-read --source auto`。
- 消息查询可用 `check --wait --types ... --peek`。
- 长正文使用 `send --body-file`。
- 拒绝权限请求可用 `orchestration deny --prompt --reason`。
