# Conflux 极简设计

## 定位

Conflux 是 MIT 许可的开源项目，由 Orca 原生执行底座、Python 标准库薄策略 CLI、跨仓自包含的按需技能（热层 ≤120 行，冷层 ≤150 行）及薄入口组成。面向单人维护，生产代码以非空非注释行计数，由单测校验 `conflux_policy.py` ≤ 50 行、`conflux.py` ≤ 200 行、`conflux_handoff.py` ≤ 90 行、`conflux_usage.py` ≤ 150 行、`conflux_safety_monitor.py` ≤ 150 行、`conflux_token_gate.py` ≤ 150 行。`conflux_usage.py`、`conflux_wait.py` 和 `conflux_handoff.py` 已近行数上限。路径由调用方传入或从运行环境解析，禁止硬编码个人路径或密钥。

## 七岗位解耦与渠道适配

核心七岗位（`coordinate`、`research`、`design`、`make`、`verify`、`review`、`operate`）与具体模型/客户端解耦：

| 岗位/层级 | 职责与约束 |
| --- | --- |
| 唯一协调者（当前合格交互会话） | 以沟通决策为主，长上下文/独立批量工作主动委派；按双向增量成本（协调+执行）与时限比较工具直做、在途复用、委派与并行，不以减少派单为目标；独立审查须由新上下文 worker 承担。 |
| 通用执行与审查岗位 | 调研、设计、制作、验证、独立审阅与外部操作均通过 `conflux v2 dispatch` 在加载期材料化的 `policy.json` 路由（`model` 支持目录通配符，字面规则优先）内联合选择模型、effort、渠道与环境，无固定模型硬绑或平局偏袒。 |
| 渠道适配器（`conflux_adapter.py`） | 隔离各渠道与默认池硬约束（允许新增已授权渠道并兼容混池，如 DSH 无指令仅 `research`/`verify`/`make`/`design` 且低/中风险、禁 `review`/`operate`/`coordinate` 与高风险，自动枚举仍仅 `research`/`verify` 低风险只读；AGY 五小时非缓存 token（默认严格 `< 0.6 × codex`）与 429 门禁；Claude/Opus 付费门禁按 `id` 与 `resolvedModel` 双字段核对；`default` 禁传 effort）。 |
| 仓外个人偏好（`preferences.json`） | 可选配置优先、避让、仅 Chat 或受限须付费规则，仅在加载期材料化的策略路由内收窄与排序，绝不写入公共算法，也不被本地实绩自动覆盖。 |

UTC 滚动窗口为 `now − 5h < ts ≤ now`。账本中成功派单次数只作展示。AGY 门禁按非缓存 token 判断：AGY 输入加输出，Codex 输入减缓存输入加输出；默认须满足 `agy_non_cache_tokens < 0.6 × codex_non_cache_tokens`（`CONFLUX_AGY_CODEX_RATIO` 可覆盖，严格小于）且无 429。缺少或无法读取数据源、Codex 为零或统计失败均拒绝。AGY 缓存骤降和 300 万 token 另作软告警。

独立审查和 AGY 门禁见 [权威规则](../.agents/skills/autonomy/references/authoritative-rules.md)。

Unix 安装器管理九条软链，包括 Antigravity Desktop 的两条 `~/.gemini/config/skills/` 技能目录软链。只读检查拒绝失效或指向仓库外副本的软链。Orca 托管会话可省略 `--from`，外部客户端使用专用锚点，派单失败的特定 Orca 诊断由 CLI 补充指引。

## 派单与交接

- 冻结后唯一派单入口为 `v2 dispatch`。策略加载时展开 `model` 通配符（目录不可用、过期、零匹配或命中付费模型均 fail-closed，字面路由优先，付费模型按 `id` 与 `resolvedModel` 双字段拒绝），绑定 `paid` 或混合计费的池永不信任；缺省目录不存在时仅对低风险只读节点按实测池和策略生成保守候选。持 V2 状态锁完成双向增量成本与时限选路（协调/执行成本分列并报告可信度，无实测不虚构）、基于可信同单位趋势与剩余时间/工作及负载去重的动态沟通预留、实际共享池跨池软偏好（未知保守不锁死、明显优势可同池）、原子预留（受池余额、Run 预算与阶段预算约束）、Orca 启动及回执绑定，90 秒超时保留未知锁。增量验证、证据失效与 `handoff` 均按风险分层。进度仅输出精简纯文本对话 Markdown 表格。
- 内部/应急底层 `dispatch` 依次执行策略加载与前置检查、原样派发 Orca、成功回执记账。精确匹配 `(agent, profile, model)`（通配已材料化，字面优先），验证工作目录，付费路由（策略 `paid` 或模型 `id`/`resolvedModel` 命中）须有本次显式授权，`--user-directive` 即免另传 `--authorize-paid`，`disabled` 硬拦截与账本记账仍不可绕过；拒绝透传参数覆盖已校验的字段。启动映射和透传边界见 [CLI 契约](cli-contract.md)。授权理由与日志均禁止携带密钥。
- 选路与回执补充：用户点名精确模型按实时目录解析（`id`/`resolvedModel`），未命中报 `directive_unmatched`；同一节点同一代理连续失败 2 次触发连败降级（有未冷却候选时切其他代理），`pull_sync` 记录 `worker-show` 终态失败，失败尝试可重派（`operate` 除外）；派发任务标题强制单次 `[role] ` 前缀。
- 仅未冻结底层入口的切片 2 用已落账记录检查窗口。Orca 调用在锁外执行，派单前短暂获取并释放锁，成功拿到 `dispatchId` 后再次加锁，按该 ID 去重并原子追加一行。并行准入可能看到同一账本快照，比例检查按各次准入可见的已完成记录执行。失败或未知原样返回 Orca 输出与退出码，由操作者通过 Orca 原生 `request-show` 与 `--retry-request` 恢复，Conflux 不预记、不冻结、不重放。
- Orca 独占 Run、Task、Worker、Dispatch 状态、终态、事件和资源回收。协调者以 `worker_done` 主动送达为准，从 Orca 核验终态。同一 runtime 的普通 Run 用 `run-use` 交权，原 owner 先停写，新 owner 回读 owner 和 generation。跨 runtime 固定原 owner，由接手方承接具体 Task。
- `usage` 只读输出窗口计数和实际比例，并可从指定 Codex JSONL 读取 `token_count`。按会话累计值的变化去重取增量，保留窗前基线，基线缺失或计数回退时标记缺失。Antigravity 从五小时内有效轮次统计输入、缓存读取和输出，并报告缓存命中比例与 120K 上下文交接软提示。可重复传入 `--agy-log-dir`，wrapper 默认使用 `CONFLUX_AGY_LOG_DIR`（按系统路径分隔符分隔）或自动发现本机 AGY 日志目录；直接调用未传目录时省略 `agy_safety_monitor`。该字段统计五小时窗口内 `sir_flash_lite_calls`、`stage3_calls`、`stage3_trajectory_chars` 和日志中包含 HTTP 429 或 RESOURCE_EXHAUSTED 的行数 `rate_limit_429`；出现限流或 Stage 3 调用至少 5 次时设置 `safety_monitor_warning` 并向 stderr 输出软告警。`cache_drops` 保留总数，`same_model_cache_drops` 和 `model_switch_drops` 分别统计同模型或未知模型、跨模型的骤降。
- `handoff publish|verify` 接收六行 Markdown，字段依次为标题、ID、Run、Task、Dispatch、Next。按 ID 生成最终文件，限制 ID 为安全文件名。在同目录创建独占临时文件，写入并 flush、fsync，再以 `os.link` 发布，清理临时文件。核验仅消费最终文件并比对字节。同 ID 同内容返回 duplicate，异内容返回 conflict。
- 以本机 Orca CLI 帮助为准，既有回归支持普通本机 Run 和已知请求重放。真实断连、跨身份、legacy、paired server 和终端跨创建者存活列入升级回归。若必须镜像 Orca 生命周期才能支持某个场景，停在原生可确认的边界。

当前合格交互会话担任唯一协调者，独立审查须由新上下文 worker 承担。

工作区选型见 [权威规则](../.agents/skills/autonomy/references/authoritative-rules.md)。

## 客户端边界

- Codex 协调者用 `-s read-only -a never`，本机已实测写入硬阻断。执行者按工作区选型规则使用可写工作区。
- Gemini CLI 可手工在 `hooks.BeforeTool` 追加独立 deny 条目，保留 Orca hook。匹配的写工具返回 `{"decision":"deny","reason":"read-only"}`。用工作区权限覆盖 shell 等写入面。实测已核对判定逻辑，合并后链路需验收。
- Claude Code 使用原生工具权限与工作区隔离，弃用旧启发式 Guard。Antigravity、SSH 和 WSL 的协调约束按软约束处理，执行端通过工作区权限或只读挂载回退。
- 付费准入和配比在薄 CLI 内执行。Orca 插件启动调用点传入空 env，恢复会话及绕过入口启动也超出 CLI 准入覆盖。

根 `AGENTS.md` 只放技能索引和本仓特例。角色权限与派单条件随 Skill 跨仓加载。热层保留命令或通用流程，按动作加载 autonomy 冷层中的验收清单和异常规则。Codex 从 `.agents/skills/` 发现，Claude 和 Gemini 从安装软链或薄入口发现同一份技能。Antigravity 派单显式给路径。

## 垂直切片

每片先写失败用例，再以最小改动通过。测试使用临时目录、固定 UTC 时钟和假 Orca，真机复验使用隔离本机普通 Run，无付费授权时禁止启动付费会话。

| 切片与目标 | 变更文件 | TDD 验收命令与用例 | 依赖 |
| --- | --- | --- | --- |
| 1 · 静态准入并原样派发 | `conflux.py`、`policy.json`、`tests/test_dispatch.py` | `python3 -m unittest discover -s tests -p test_dispatch.py`。覆盖静态准入、argv 原样透传、Orca 退出码和生产代码行数门禁。 | 无 |
| 2 · 五小时窗口与只读统计 | `conflux.py`、`tests/test_usage.py` | `python3 -m unittest discover -s tests -p test_usage.py`。覆盖严格比例、窗口端点、零 Codex、并发去重追加、失败及未知回执透传、JSONL 跨窗基线。 | 1 |
| 3 · 六行交接 | `conflux_handoff.py`、`tests/test_handoff.py` | `python3 -m unittest discover -s tests -p test_handoff.py`。覆盖格式、路径逃逸、读回、并发发布、相同重复和冲突保留。 | 1，共用 CLI 入口 |
| 4 · 协调写保护与按需技能 | `AGENTS.md`、`CLAUDE.md`、`GEMINI.md`、`.agents/skills/dispatch/SKILL.md`、`examples/gemini-before-tool.json`、`tests/test_client_rules.py` | `python3 -m unittest discover -s tests -p test_client_rules.py`。覆盖入口引用、技能触发描述、Gemini 追加示例保留 Orca 条目。 | 1 的派单契约 |
| 5 · 开源与切换验收 | `README.md`、`LICENSE`、`docs/release-checklist.md`、`tests/test_release.py` | `python3 -m unittest discover -s tests`。检查 MIT 文件、`conflux.py` ≤ 200 行、`conflux_handoff.py` ≤ 90 行、`conflux_usage.py` ≤ 150 行、`conflux_safety_monitor.py` ≤ 150 行及发布文件脱敏，执行下列真机清单与切换演练。 | 2、3、4 |

切片 4 手工验收清单：按照 B1 在真机复验各客户端协调写保护及按需技能入口。该清单独立于 `unittest`。

切片 5 以本机 Orca CLI 帮助为升级对照，复查单次派单、事件与终态、终端保留及回收、已知请求重放、断连 pending 与回执丢失、跨身份、交权围栏、legacy 和 paired server 权限、交接冲突及三端写保护。记录版本、命令和观测结果，审查发布树中的个人路径、密钥、原始日志和会话标识。

升级时在独立 Orca Run 中隔离试跑，验收后再切换入口。回滚时停止新派单，保留已启动的 Run，由原 owner 收尾并恢复先前入口。

便利贴与 `conflux usage` 的可选 `pending_frictions` 字段见 [便利贴流程](../README.md#便利贴)。
