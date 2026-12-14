---
name: conflux-dispatch
description: "派发 Orca worker 并核对回执与五小时窗口，用于派单、查用量或恢复任务。"
---

```sh
conflux v2 preflight --input "$PREFLIGHT_REQ"
conflux v2 dispatch --input "$REQUEST"
conflux v2 progress --input "$RUN_KEY"
conflux usage --preflight
orca orchestration inbox --environment local --terminal "run:$RUN" --full --json
orca orchestration worker-list --environment local --run "$RUN" --full --json
orca orchestration worker-stop --environment local --dispatch "$DISPATCH" --json
```

冻结后按 [V2](../autonomy/references/v2.md) 核资格、代次和预留，统一由 v2 dispatch 按策略和实测池自动派单，能力目录可选，旧 `conflux dispatch` 受本地 `preferences.json` 和活跃冻结拦截，用户无需选模型，禁止回退手工派单。工作区选型见 [权威规则](../autonomy/references/authoritative-rules.md)。字段不确定先跑 `conflux v2 schema <op>`，禁翻源码猜；新字段（`nodes.unlock`、`nodes.source`、`accept.externalRef`、`pools.unmetered`、`untrackFiles`/`artifactSkips`）与新错误码（`missing_input`、`dep_not_accepted:<id>`、`dep_not_done:<id>`、`accept_screen_required`、`attempt_not_done`、`rework_not_confirmed`、`spec_fingerprint_mismatch`、`artifact_fingerprint_mismatch:<12hex>` 及 `no_eligible_candidate` 的 `rejected=...` 计数）见 [CLI 契约错误码](../../../docs/cli-contract.md#错误码)；`usage --preflight`/`v2 preflight` 默认只给计数（`discovered_unlisted_count`、`agy_brain_dirs_count`、`agy_log_dirs_count`），`--with-unlisted`/`--debug-sources` 按需展开，`v2 preflight` 带 `{project,task,run}` 回显 `coordPool`/`dispatchPoolsTemplate`/`measurementRequired`，见 [CLI 契约预检](../../../docs/cli-contract.md#preflight-与目录预检)。最小 JSON 样例见 [V2.3 最小 JSON 样例](../../../docs/cli-contract.md#v23-最小-json-样例可整段复制)。
- `--environment local` 固定本机，远端参照 Orca placement 指南。所有路由的 `--model` 精确匹配策略中 agent/profile；`--json` 必填，退出 0 且有 `dispatchId` 才记账。
- 由 Orca 启动并托管的聊天或终端内省略 `--from`（即使没有终端环境变量也一样，以免触发 `consumer_fenced`），由 Orca 自动识别调用方，worker 按本次原生回执指定的 --from 回报。
   Antigravity Desktop、独立终端等非 Orca 宿主先用 `orca terminal create --worktree path:<dir> --title "conflux-coord" --environment local --json` 取 `result.terminal.handle`，在请求的 from 字段填专用 handle，取派单回执的 `dispatchId` 后在后台运行 `conflux wait`。
   多份派单复用同一 `conflux-coord` 锚点。
- `--spec-file` 放会话 scratch 或临时目录，禁写入未冻结的业务仓库，禁 heredoc。
   长正文优先 `send --body-file`；spec 精简为 4 段：目标、文件范围、验收命令、汇报上限（默认 ≤10 行，独立审查 ≤20 行）；阶段及权限边界纳入目标或文件范围。固定复用会话 scratch 下 1–2 个文件路径。
   收尾必带 `--task-id` 发 `worker_done`。
   Orca 托管 worker 遇可答问题走原生 `ask/reply`，仅外部无人锚点禁 `ask`，遇阻带原因发 `worker_done`。
- Orca 原生参数见 `orca skills get orchestration` 与 `orca skills get orca-cli`。
- 回执未知先查 `request-show`；止损使用对应 Dispatch ID。释放、交接、发版和便利贴按需读 [冷层](references/release-handoff.md)。
- 沙箱中的 `conflux v2 dispatch` 的 `ledger.jsonl` 和便利贴 `friction.md` 写操作需要 `~/.local/state/conflux/` 写权限，必要时提权。
- 策略为 `model: default` 时，调用 Orca 省略 `--model`，避免 `modelUnavailable`。
- AGY 派单门禁见 [权威规则](../autonomy/references/authoritative-rules.md)。
- AGY 的 `run_command` 禁写 `&&`、`|`、`;` 或重定向链式 shell。非 Orca 宿主运行 `conflux wait` 等长后台命令时传 `IsDaemon=true`。

- **`worker_done --outcome succeeded`：有阶段交付或已跑实测即成功，剩余待办/缺陷写进 `--body`（首行标 `[partial|permission|env|test_fail]`）；`--outcome failed`：仅用于无法访问仓库或彻底无法推进的阻断。**
- 单张 Spec 只承载 1 个闭环子目标；浏览器视觉实测、`git commit`、写 `.git/index.lock` 和 `./install.sh --check` 等沙箱外动作由具备授权与工具的执行者完成。
- `--worktree new-child` 只支持核实父级为冻结目录的专用 from 终端，普通托管聊天不得猜父级或改用 current。派单不依赖协调者 scratch 绝对路径，必要摘要内联 Spec。工具直做、在途复用（`orca orchestration send --to dispatch:<id>`，禁借 resumable 重开已结束尝试且禁切模型/effort）、新派委派与并行按双向增量成本与时限比较，不以减少派单为目标；隔离故障、审写分离或按 edge-cases 换人时通过 v2 dispatch 新建独立 worker。
- Orca 托管会话省略 `conflux wait`，依靠原生 `worker_done` 唤醒；仅外部客户端锚点场景后台运行 `conflux wait`。
- 池内 profiles 的 `costWeight` 是静态相对耗额权重。每新模型默认固定 N=3 冷启动试用额，仍需独立预算，耗尽后走全局比例门禁。
- AGY structured 继承父会话权限，派前核实读写边界，不能凭代理名推断只读。
- `conflux v2 progress` 见 [V2 进度规则](../autonomy/references/v2.md#progress)，禁止生成额外展示文件。
