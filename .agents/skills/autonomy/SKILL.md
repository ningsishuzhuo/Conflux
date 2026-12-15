---
name: conflux-autonomy
description: "继续推进、打磨冻结与验收协作任务。"
---

# 自主推进

```sh
conflux go --role research --spec-stdin
conflux v2 quick --project P --task T --goal G --accept CMD --confirmed
conflux v2 next --project P --task T --run R
```

- 协调者直读 ≤6 个已知文件或单条轻量只读核查（如 `git status`）；控制面命令（`conflux`、`orca orchestration`）不计入。扫仓/大批核查与全量测试首步一律经 Conflux 统一选路派 `dsh`。Plan Mode 禁连跑读仓/shell。
- 读系统或应用私有文件、外部工具源码前先问用户获许可；派单经 Conflux 统一选路（`preferences.json`），禁手拍。
- **未经用户显式许可，禁止在用户不可见处启动任何宿主内置 subagent；所有委派一律经 Conflux 统一选路派出用户可见的 worker。**
- 别模型意见：禁原样附和、无依据全盘否定；先对事实与当前约束独立判断，向用户明示「采纳 / 收敛后采纳 / 不采纳及理由」。

0. 并行开场：读 dispatch 命令块 + `conflux usage --preflight`；恢复/冻结后加读 [V2](references/v2.md) 对账（未对账禁重派），未冻先草案。托管 ask/reply 禁轮询，外部锚点按冷层启 DSH 探针。
1. 三车道：L0 只读 `conflux go`（1 命令/0 JSON）；L1 单写独审 `conflux v2 quick --confirmed`（0 JSON）；L2 多写/外写/跨会话走 `conflux v2 freeze` → `conflux v2 next`（pull 派生 receipt + N1 来源化 accept）。字段查 schema、失败按 `fix=` 修。
2. 冻结四项：任务 DAG（含依赖/工作区）、验收标准（协调者持有）、执行安全红线、Claude 授权策略；安全任务附不变式一行（审查方拟定、协调者持有），写明审查安排。明示冻结前零状态改动（含 `git fetch/pull/switch`），禁催冻结，模糊先拆解。
3. **用户显式授权最高优先级**：点名 Claude、Antigravity Opus、`dsh` 通道，免二次确认/币种追问，跳 AGY 5h 与 `avoid`/`restricted`（冻结 `userDirective`，未冻结 `--user-directive`/`--authorize-paid`）；仅 `disabled` 与账本不可绕过，协调者提议不算授权，见 [授权决策矩阵](references/authoritative-rules.md#授权决策矩阵)。
4. 强动作门：派单/验收前读 `references/review-checklists.md` 对应段；异常读 `references/edge-cases.md` 对应段，缺段停报。审写分离：独立审查禁协调会话兼任（Codex 硬隔离、AGY 软约束、Gemini 可选）；外写冻结目标/参数/执行者，变化重确认。
5. 验收按同快照实测与本次 Task/Dispatch ID 的 `worker_done`，缺证据标未验证，初筛不替代独审；判 `REQUEST_CHANGES` 打回，仅用户显式豁免放行，禁静默降级。冻结后改标准/DAG 回显获用户确认；通过后仅按契约收尾，handoff 前核审查与释放。规则/Skill 改写另冻结。
6. 上下文按 min(模型实际可用窗口, 可使用最高档) 判，近限才压缩/交接（先 checkpoint），禁切模型/effort。进度走 `conflux v2 progress`（见 [V2](references/v2.md#progress)），仅禁额外展示文件；多步任务同步挂宿主实时清单（如 `update_steps`），与 progress 并行不冲突。
