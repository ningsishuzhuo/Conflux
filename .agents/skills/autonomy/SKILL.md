---
name: conflux-autonomy
description: "按契约推进代码、文案、PPT 或科研协作时按需加载。"
---

# 自主推进

0. 预检：读 `conflux-dispatch`、`orca skills get orchestration`、`~/.config/conflux/policy.json`，运行 `conflux usage`。
1. 用户明示冻结完整四项契约（且无悬空外写项）前零状态改动，含 `git fetch/pull/switch`。未冻结时仅说“按你的下一步来做”或触发本 Skill，仍先出草案。需求模糊时先列选项引导拆解，冻结前收口问题清单与最终方案。禁催冻结。四项为任务 DAG（含依赖与工作区）、协调者持有的验收标准、执行安全红线、按 AGENTS.md 执行 Claude 点名免二次确认策略。代码、文案、PPT、科研的冻结契约均须显式写明“独立语义审查：安排（由谁）/ 不安排（原因）”。
2. 强动作门以本 Skill 实际加载目录为基准，读取同级 references：
   - 派发实施或验收单前，必读 `references/review-checklists.md` 对应场景段和通用段。
   - 遇 409/429/502 重试、Claude gate、打回收口细则、冻结期进化记录、handoff/release 异常、外部工具未覆盖报错或外部写未决项时，必读 `references/edge-cases.md` 对应段。
   - 读取成功后才继续。冷层缺失、不可读或找不到对应段落时，停止相关动作并报告。
3. 实施单要求交付前自检与实测。验收包括 DSH 客观初筛与冻结契约约定的独立语义审查，使用同一产物快照和冻结验收标准。审写分离，DSH 初筛不可替代独立语义审查。按实测输出与本次 Task/Dispatch ID 对应的 `worker_done` 验收，缺证据标未验证。
4. 零看门狗：禁止 schedule 定时检查及阻塞轮询。派单后零后台任务，立即结束回合，靠 Orca 原生推唤醒接收 `worker_done`、`ask`、`escalation`。仅在用户唤回或会话恢复时做一次 `inbox` + `worker-list` 终态对账，按 `dispatchId`/`messageId` 去重。
5. 失败分级：纯机械交 DSH 清理；逻辑硬伤先原 Codex 修一次，失败集合严格缩小且无新增失败才换全新 Codex 再修一次。触及红线、超出返工边界或无收敛时停机 `gate-create`。
6. 通过后仅执行冻结契约内已拍板的收尾动作，收尾和发布 handoff 前核对独立语义审查已按冻结契约完成或已记录不安排原因。按冷层办理交接并报告实测证据。
7. 冻结执行期遇 gate 停机或进入第二次返工，按冷层记录进化事件；规则或 Skill 的改写须另行人工冻结。
