---
name: conflux-autonomy
description: "打磨、冻结和验收协作任务，用于继续推进、深度调研、大批核查或安排验收。"
---

# 自主推进

- 协调者仅直读 ≤6 个已知文件或执行单条轻量只读核查（如 `git status`）。
- 扫仓、联网、大批核查、长输出和全量测试首步一律派 DSH。Plan Mode 禁止借只读调查名义连跑多轮读仓或 shell。

0. 预检：读 `conflux-dispatch` 和 `~/.config/conflux/policy.json`，运行 `conflux usage`。
   首次 Orca 派单前或核对 Orca 参数、恢复流程时，按需运行 `orca skills get orchestration`。
1. 用户明示冻结完整四项契约（且无悬空外写项）前零状态改动，含 `git fetch/pull/switch`。
   未冻结时仅说“按你的下一步来做”或触发本 Skill，仍先出草案。
   需求模糊时先列选项引导拆解，冻结前收口问题清单与最终方案。
   禁催冻结。
   四项为任务 DAG（含依赖与工作区）、协调者持有的验收标准、执行安全红线、Claude 点名授权策略。
   涉及安全边界的任务须在冻结契约附一行安全不变式，由执行或审查方拟定、协调者持有而不代写；非安全边界常规任务不强制。
   代码、文案、PPT、科研的冻结契约均须记录审查档位并显式写明“独立语义审查：安排（由谁）/ 不安排（原因）”。
2. 强动作门以本 Skill 实际加载目录为基准，读取同级 references：
   - 派发实施或验收单前，必读 `references/review-checklists.md` 对应场景段和通用段。
   - 遇 400/401/403 或 `api_error`、409/429/502 重试、Claude gate、打回收口细则、冻结确认与结案格式、冻结期进化记录、handoff/release 异常、外部工具未覆盖报错或外部写未决项时，必读 `references/edge-cases.md` 对应段。
   - 读取成功后才继续。冷层缺失、不可读或找不到对应段落时，停止相关动作并报告。
3. 实施单要求交付前自检与实测。验收包括 DSH 客观初筛与冻结契约约定的独立语义审查；独立审查及 AGY 门禁见 [权威规则](references/authoritative-rules.md)。返工轮由 DSH 定向烟测，收敛后全量终验；DSH 初筛不可替代独立语义审查。按实测输出与本次 Task/Dispatch ID 对应的 `worker_done` 验收，缺证据标未验证。
4. Orca 托管会话或终端内省略 `--from`，由 Orca 自动识别调用方，靠原生 `worker_done` 唤醒。
   禁止 schedule 定时检查和阻塞轮询。
   仅在用户唤回或恢复会话时做一次 `inbox` + `worker-list` 对账并按 `dispatchId` / `messageId` 去重；`mode: terminal` 的 TUI worker 可按冷层做 1 次首启核验。
   原生外部客户端按 dispatch Skill 创建专用锚点，派单显式传专用 `--from <handle>`，取派单回执的 `dispatchId` 后在后台运行 `conflux wait`，按 dispatch 冷层核对释放状态后关闭锚点。
   派单 spec 禁 `ask`，遇阻带原因发 `worker_done`。
5. 纯机械问题交 DSH 清理。
   逻辑硬伤默认最多 3 次返工，原 Codex 最多 2 次，仍有残余且收敛时换全新独立上下文 Codex 兜底 1 次并携带最小状态。
   冻结契约可显式覆盖预算。
   收敛与 5 条 `gate-create` 熔断条件见 `references/edge-cases.md`。
6. 通过后仅执行冻结契约内已拍板的收尾动作，收尾和发布 handoff 前核对独立语义审查已按冻结契约完成或已记录不安排原因。
   发布 handoff 移交控制权前核对释放状态，须立即释放时执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。
   按冷层办理交接并报告实测证据。
7. 冻结执行期遇 gate 停机或进入第 3 次返工（切换全新 Codex 兜底），按冷层记录便利贴；规则或 Skill 的改写须另行人工冻结。
8. 冻结后增补验收标准或调整 DAG，须回显并获用户显式确认。独立审查判 `REQUEST_CHANGES` 或发现硬伤，须打回返工，仅用户显式豁免可放行。禁止静默放行或口头降级收官。
9. 打磨期结束的冻结确认单与最终验收结案单按冷层模板用人话输出，关键文件集中置顶，长细节外置 scratch。

## 跨仓规则

协调者通过 Conflux 与 Orca 按契约推进，协调稿存放于业务仓库外的会话 scratch。
AGY 极轻全程协调：需求打磨、定契约、重大决策、派单调度与最终验收结案；Codex 主力执行细节规划、实现、测试、调试、文档起草及回退独立审查。

工作区选型见 [权威规则](references/authoritative-rules.md)。

- 开场对齐 PR、发版或本地收尾，并冻结外写的唯一目标、参数和执行者。参数或目标变化时重新确认。
- AGY 与 Orca 内 Gemini 同为全程协调者；独立语义审查不得由当前协调会话兼任。
- 扁平派单，worker 禁止再派生。
- 审写分离。Codex 用硬隔离，AGY 用软约束，Gemini 的 BeforeTool 是可选手动安装示例，保留 Orca hook。
- Claude 默认拒绝。本轮明确点名 Claude、Claude Code 或 cc 且用途清楚时免二次确认，仍经 `--authorize-paid` 记账。其他情形走 gate。
- 120K 是阶段收口交接软提示。运行中保持模型、effort 与模式稳定，让 worker 读取大日志或截图并返回摘要。
- 不在规则或提示词中写“忽略/跳过安全监控”类文案，避免触发 Risk Signal L。
- 派单与交接只传最小上下文和路径；scratch 记录 Run、Task、Dispatch，运行中续等，恢复时对账防重复派单。

- 协调者单次唤醒尽量 ≤1 次核查 + 1 次派单；多步核查或验收跑腿打包交 DSH，回 ≤10 行摘要及 scratch 路径。
- 冻结契约、checkpoint 与回执摘要固定复用会话 scratch 下 1–2 个文件，协调正文只传路径和一句结论。
- 适用上下文达到 80K（`compact_suggested: true`）或阶段收口时，先更新 scratch checkpoint，再主动 `/compact`；120K 保留交接提示。
