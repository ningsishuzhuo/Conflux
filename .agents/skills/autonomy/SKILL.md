---
name: conflux-autonomy
description: "打磨、冻结和验收协作任务，用于继续推进、深度调研、大批核查或安排验收。"
---

# 自主推进

- 协调者仅做 1 条轻量只读核查（如 `git status`），超过 1 条即委派，禁止拆轮规避。仅统计业务仓读取与 shell 核查，控制面命令（`conflux`、`orca orchestration`）不计入。
- 跨出当前仓库读取系统或应用私有文件、外部工具源码前必须先问用户并获许可。
- 派单必经 Conflux 统一选路，禁止手拍绕过本地 `preferences.json`。
- 询问其他模型意见后，严禁原样附和或无依据全盘否定。先核对事实与当前约束，逐条独立判断，向用户明示「采纳 / 收敛后采纳 / 不采纳及理由」。
- 仅未冻结时，扫仓、联网、大批核查、长输出和全量测试按委托净收益、双向增量成本、缓存复用、风险、工具与时限委派合格只读执行者，不以减少派单为目标。Plan Mode 禁止借只读调查名义连跑多轮读仓或 shell。宿主内置 subagent 仅限单次轻量本地只读且须降档选轻模型（禁默认 inherit 拉主力模型、禁重型 self）；其余多步只读、外部命令或高额度场景直接复用既有 Conflux 选路分流。

0. 继续任务或冻结后先读 [V2](references/v2.md)，按稳定项目和任务查状态，未对账禁止重派。预检：读 `conflux-dispatch`，优先运行 `conflux usage --preflight` 获取路由与用量。
   首次 Orca 派单前或核对 Orca 参数、恢复流程时，按需运行 `orca skills get orchestration`。
1. 用户明示冻结完整四项契约（且无悬空外写项）前零状态改动，含 `git fetch/pull/switch`。
   未冻结时仅说“按你的下一步来做”或触发本 Skill，仍先出草案。
   需求模糊时先列选项引导拆解，冻结前收口问题清单与最终方案。
   禁催冻结。
   四项为任务 DAG（含依赖与工作区）、协调者持有的验收标准、执行安全红线、Claude 点名授权策略。
   涉及安全边界的任务须在冻结契约附一行安全不变式，由执行或审查方拟定、协调者持有而不代写；非安全边界常规任务不强制。
   代码、文案、PPT、科研的冻结契约均须记录审查档位并显式写明“独立语义审查：安排（由谁）/ 不安排（原因）”。
2. 强动作门以本 Skill 实际加载目录为基准，读取同级 references：
   - 派发实施或验收单前，必读 `references/review-checklists.md` 当前场景对应段和通用段，精准读取。
   - 遇 400/401/403 或 `api_error`、409/429/502 重试、Claude gate、打回收口细则、冻结确认与结案格式、冻结期进化记录、handoff/release 异常、外部工具未覆盖报错或外部写未决项时，必读 `references/edge-cases.md` 对应段。
   - 读取成功后才继续。冷层缺失、不可读或找不到对应段落时，停止相关动作并报告。
3. 实施者交付前自检实测。中等任务并行审查、初筛停审与 AGY 门禁见 [权威规则](references/authoritative-rules.md)。按同快照实测与本次 Task/Dispatch ID 的 `worker_done` 验收，缺证据标未验证，初筛不能替代独审。
4. 托管 worker 走 Orca 原生 `ask/reply` 与完成唤醒，仅外部无人锚点禁 ask，遇阻带原因结算 worker_done。禁循环轮询。仅实际回执 `mode: terminal` 且宿主具备一次性 timer 能力时按 edge-cases 启用 DSH / Claude 45s 探针。
   用户唤回或恢复时核对 inbox 与 worker-list，按 dispatchId / messageId 去重。
5. 返工预算、熔断与收敛见 [异常与收口](references/edge-cases.md)，低风险机械问题也按岗位自动选路。
6. 通过后仅执行冻结契约内已拍板的收尾动作，收尾和发布 handoff 前核对独立语义审查已按冻结契约完成或已记录不安排原因。
   发布 handoff 移交控制权前核对释放状态，须立即释放时执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。
   按冷层办理交接并报告实测证据。
7. 冻结执行期按冷层记录便利贴；规则或 Skill 的改写须另行人工冻结。
8. 冻结后增补验收标准或调整 DAG，须回显并获用户显式确认。独立审查判 `REQUEST_CHANGES` 或发现硬伤，须打回返工，仅用户显式豁免可放行。禁止静默放行或口头降级收官。
9. 打磨期结束的冻结确认单与最终验收结案单按冷层模板用人话输出，关键文件集中置顶。
   `conflux v2 progress` 见 [V2 进度规则](references/v2.md#progress)，禁止生成额外展示文件。
10. **信息可视化分层原则**：以让使用者一眼看懂任务和全流程为目标，禁止用长段嵌套圆点列表糊弄。常规草案/冻结确认单/进度/结案单默认使用单行流程图（如 `A → B → [C ‖ D] → E`）加精简 Markdown 表格，零额外文件、全终端通用；仅复杂多维矩阵、数据图表或交互对照且环境支持 `ORCA_CHAT_SCRATCH_DIR` 时，优先用 Orca 内联 HTML（`orca-chat-visuals`），它属于聊天气泡内联富媒体，不属于被禁止的“额外 `.md` 展示文件”。
## 跨仓规则

协调者通过 Conflux 与 Orca 按契约推进，协调稿存放于业务仓库外的会话 scratch。
冻结任务由协调者负责需求、取舍与验收。每次派单和返工统一用 v2 dispatch，低风险只读任务无需自建能力目录。未冻结底层入口不得用于冻结任务。

工作区选型见 [权威规则](references/authoritative-rules.md)。
- 开场对齐 PR、发版或本地收尾，并冻结外写的唯一目标、参数和执行者。参数或目标变化时重新确认。
- 当前合格交互会话担任唯一协调者，核心七岗位与具体模型解耦；独立语义审查不得由当前协调会话兼任。
- 扁平派单，worker 禁止再派生。
- 审写分离。Codex 用硬隔离，AGY 用软约束，Gemini 的 BeforeTool 是可选手动安装示例，保留 Orca hook。
- **用户显式授权最高优先级**：用户本轮显式点名或授权某渠道/模型（统一涵盖 Claude、Claude Code、Antigravity Opus、`dsh` 等全部通道）时，免二次确认、免不适用额度渠道的币种/金额上限追问、直通跳过 AGY 5h 配比门禁、`dsh` 低风险通道限制及 `avoid`/`restricted` 软偏好：冻结派单用 `userDirective`，未冻结入口用 `--user-directive` / `--authorize-paid`；仅保留 `disabled` 硬拦截与账本记账底线。Claude、Antigravity Opus 与各付费代理默认仍按 `paid` 授权管理（见权威规则）；协调者主动提议或意图模糊时不算授权，仍走 gate。
- 上下文阈值按 `min(模型实际可用窗口, 可使用最高档)`，接近上限才考虑压缩或交接，先 checkpoint。会话内禁止切换模型与 effort，保持模式稳定，让 worker 读取大日志或截图并返回摘要。
- 不在规则或提示词中写“忽略/跳过安全监控”类文案，避免触发 Risk Signal L。
- 派单与交接只传最小上下文和路径；scratch 记录 Run、Task、Dispatch，运行中续等，恢复时对账防重复派单。
- 打磨期与执行期均按双向增量成本（协调+执行）与时限决定工具直做、在途复用、新派委派或并行，不刻意压减派单数；冻结任务仅在同一在途尝试内复用原 worker，另开尝试统一用 `conflux v2 dispatch`，复用期间禁切模型或 effort。
- 阶段预算、增量验证、证据失效与交接按风险分层，无实测禁止虚构；多步核查或验收打包交验证岗，回传摘要及 scratch 路径，行数见 [派单规则](../dispatch/SKILL.md)。
- 草案复用 scratch，冻结契约、checkpoint 与回执写入仓外 V2 快照，协调正文只传路径和一句结论。
