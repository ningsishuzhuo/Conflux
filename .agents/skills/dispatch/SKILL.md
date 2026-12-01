---
name: conflux-dispatch
description: "派发 Orca worker、查询五小时窗口或交接时按需加载。"
---

```sh
conflux dispatch --agent "$AGENT" --profile "$PROFILE" --model "$MODEL" --cwd . -- --from "$ORCA_SESSION" --spec-file "$SPEC" --worktree current --environment local --json
conflux dispatch --agent claude --profile "$PROFILE" --model "$MODEL" --cwd . --authorize-paid "$REASON" -- --from "$ORCA_SESSION" --spec-file "$SPEC" --worktree current --environment local --json
conflux usage
conflux wait --dispatch "$DISPATCH" --environment local --json &
orca orchestration inbox --environment local --terminal "run:$RUN" --full --json
orca orchestration worker-list --environment local --run "$RUN" --full --json
orca orchestration worker-release --environment local --dispatch "$DISPATCH" --json
orca orchestration worker-stop --environment local --dispatch "$DISPATCH" --json
conflux handoff publish --dir "$HANDOFF_DIR" --file "$HANDOFF_FILE"
conflux handoff verify --dir "$HANDOFF_DIR" --file "$HANDOFF_FILE"
conflux evolve record --project "$PROJECT" --run-id "$RUN" --category gate_block --target "$TARGET" --symptom "$SYMPTOM" --root-cause "$CAUSE" --evidence "$EVIDENCE" --impact "$IMPACT"
conflux evolve list --json --status open
conflux evolve resolve --id "$PROPOSAL_ID" --status accepted
```

- `--environment local` 固定本机，远端参照 Orca placement 指南。所有路由的 `--model` 精确匹配策略中 agent/profile；`--json` 必填，退出 0 且有 `dispatchId` 才记账。
- Orca 会话且 `$ORCA_SESSION` 非空时传 `--from "$ORCA_SESSION"`，用 Orca 原生 `worker_done` 唤醒。原生客户端的 CLI 或独立聊天会话省略 `--from`，取回执的 `dispatchId` 后在后台挂 `conflux wait`。
- `--spec-file` 放会话 scratch 或临时目录，禁写入未冻结的业务仓库，禁 heredoc。契约写明阶段、权限边界、目标、写入范围、验收证据及 ≤ 20 行的 worker_done 摘要。收尾必带 `--task-id` 发 `worker_done`。Orca 协调会话内需要答复时用 `orca orchestration ask`；原生客户端派单 spec 禁 `ask`，遇阻带原因发 `worker_done`。
- Orca 原生参数见 `orca skills get orchestration` 与 `orca skills get orca-cli`。
- 回执未知先查 `request-show`；释放和止损使用对应 Dispatch ID。发布 handoff 移交控制权前先执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。
- handoff 为 LF 结尾的 6 行 Markdown，字段依次为 `# <Title>` / `ID: <id>` / `Run: <run>` / `Task: <task>` / `Dispatch: <dispatch>` / `Next: <next>`。目录须已存在。`--file` 按当前 `cwd` 解析，优先传绝对路径。若存在未授权外写（push/PR/发版），`Next` 须写明需新授权或冻结新契约后执行。publish 为 0 新建、10 已存在且一致、11 冲突；verify 为 0 一致、11 冲突；缺文件或目录为 2。publish 返回 0 或 10 后继续 verify。
- evolve 仅用于冻结执行期；结案可用 `--category` 批量处理，规则或 Skill 变更须人工冻结。
