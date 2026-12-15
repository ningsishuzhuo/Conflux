---
name: conflux-dispatch
description: "派发 worker、核回执与用量。"
---

```sh
conflux v2 next --project P --task T --run R
conflux v2 quick --confirmed
conflux v2 progress --input "$RUN_KEY"
conflux v2 preflight --input "$REQ"
conflux v2 dispatch --input "$REQ"
```

- L2 默认零 JSON `conflux v2 next`（免 `spec_*.md`/`dispatch_*.json`），仅手工 `dispatch`/`go` 用 `--spec-file`；资格/代次见 [V2](../autonomy/references/v2.md)，freeze 池配 `policy.json`，省 `qualifications` 自生成；采集用 `conflux usage --collect-measurement POOL=JSON`（禁裸参）。禁绕 `preferences.json`/回退。字段查 `conflux v2 schema <op>`（仅单目标），报错按 `fix=` 修，不翻源码。门禁见 [权威规则](../autonomy/references/authoritative-rules.md)。
- `--spec-file` 放会话 scratch，禁写未冻结仓/禁 heredoc；spec 四段：目标、范围、验收、汇报上限（默认 ≤10 行，独立审查 ≤20 行），复用 1–2 路。托管省 `--from`；外部锚点 `conflux wait`。
- 回执：托管 ask/reply+`worker_done` 唤醒省 `conflux wait`；在途走 `dispatch:<id>`（禁借 resumable 重开/切模型），新尝试重派，外部无人锚点禁 ask；遇阻发 `worker_done`。
- **`worker_done --outcome succeeded`**：有交付/实测即成功，`--body` 首行标 `[partial|permission|env|test_fail]`；`--outcome failed` 仅阻断。单 Spec 1 个闭环子目标，沙箱外动作交授权者。
- 池快照由 CLI 独裁，LLM 禁填/覆盖；AGY 会话权限继承父会话，禁凭代理名推断。沙箱写 `ledger.jsonl`/`friction.md` 需写权时提权。进度/可视化走 [V2 progress](../autonomy/references/v2.md#progress)，禁止生成额外展示文件；见 [冷层](references/release-handoff.md)。
