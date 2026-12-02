---
name: conflux-autonomy
description: "按契约推进代码、文案、PPT 或科研协作时按需加载。"
---

# 自主推进

0. 预检：读 `conflux-dispatch` 和 `~/.config/conflux/policy.json`，运行 `conflux usage`。首次 Orca 派单前或核对 Orca 参数、恢复流程时，按需运行 `orca skills get orchestration`。
1. 用户明示冻结完整四项契约（且无悬空外写项）前零状态改动，含 `git fetch/pull/switch`。未冻结时仅说“按你的下一步来做”或触发本 Skill，仍先出草案。需求模糊时先列选项引导拆解，冻结前收口问题清单与最终方案。禁催冻结。四项为任务 DAG（含依赖与工作区）、协调者持有的验收标准、执行安全红线、按 AGENTS.md 执行 Claude 点名免二次确认策略。代码、文案、PPT、科研的冻结契约均须显式写明“独立语义审查：安排（由谁）/ 不安排（原因）”。
2. 强动作门以本 Skill 实际加载目录为基准，读取同级 references：
   - 派发实施或验收单前，必读 `references/review-checklists.md` 对应场景段和通用段。
   - 遇 400/401/403 或 `api_error`、409/429/502 重试、Claude gate、打回收口细则、冻结确认与结案格式、冻结期进化记录、handoff/release 异常、外部工具未覆盖报错或外部写未决项时，必读 `references/edge-cases.md` 对应段。
   - 读取成功后才继续。冷层缺失、不可读或找不到对应段落时，停止相关动作并报告。
3. 实施单要求交付前自检与实测。验收包括 DSH 客观初筛与冻结契约约定的独立语义审查，使用同一产物快照和冻结验收标准。审写分离，DSH 初筛不可替代独立语义审查。按实测输出与本次 Task/Dispatch ID 对应的 `worker_done` 验收，缺证据标未验证。
4. Orca 托管会话或终端内省略 `--from`，由 Orca 自动识别调用方，靠原生 `worker_done` 唤醒。禁止 schedule 定时检查和阻塞轮询。仅在用户唤回或恢复会话时做一次 `inbox` + `worker-list` 对账并按 `dispatchId` / `messageId` 去重；`mode: terminal` 的 TUI worker 可按冷层做 1 次首启核验。原生外部客户端按 dispatch Skill 创建专用锚点，派单显式传专用 `--from <handle>`，取派单回执的 `dispatchId` 后在后台运行 `conflux wait`，收尾先 `worker-release` 再 `orca terminal close`。派单 spec 禁 `ask`，遇阻带原因发 `worker_done`。
5. 纯机械问题交 DSH 清理。逻辑硬伤默认最多 3 次返工，原 Codex 最多 2 次，仍有残余且收敛时换全新独立上下文 Codex 兜底 1 次并携带最小状态。冻结契约可显式覆盖预算。收敛与 5 条 `gate-create` 熔断条件见 `references/edge-cases.md`。
6. 通过后仅执行冻结契约内已拍板的收尾动作，收尾和发布 handoff 前核对独立语义审查已按冻结契约完成或已记录不安排原因。发布 handoff 移交控制权前先执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。按冷层办理交接并报告实测证据。
7. 冻结执行期遇 gate 停机或进入第 3 次返工（切换全新 Codex 兜底），按冷层记录进化事件；持续消耗按冷层记为 `friction`；规则或 Skill 的改写须另行人工冻结。
8. 冻结后增补验收标准或调整 DAG，须回显并获用户显式确认。独立审查判 `REQUEST_CHANGES` 或发现硬伤，须打回返工，仅用户显式豁免可放行。禁止静默放行或口头降级收官。
9. 打磨期结束的冻结确认单与最终验收结案单按冷层模板用人话输出，关键文件集中置顶，长细节外置 scratch。
