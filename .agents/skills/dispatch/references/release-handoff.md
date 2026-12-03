# 释放、交接与进化记录

```sh
orca orchestration worker-release --environment local --dispatch "$DISPATCH" --json
orca orchestration worker-keep-open --environment local --dispatch "$DISPATCH" --json
conflux handoff publish --dir "$HANDOFF_DIR" --file "$HANDOFF_FILE"
conflux handoff verify --dir "$HANDOFF_DIR" --file "$HANDOFF_FILE"
conflux evolve record --project "$PROJECT" --run-id "$RUN" --category gate_block --target "$TARGET" --symptom "$SYMPTOM" --root-cause "$CAUSE" --evidence "$EVIDENCE" --impact "$IMPACT"
conflux evolve list --json --status open
conflux evolve resolve --id "$PROPOSAL_ID" --status accepted
```

- 运行时支持自动释放时，`worker_done` 后约 2 分钟释放，可用 `worker-show` 核对 `autoReleaseAt`。提前回收时显式调用 `worker-release`，保留终端时显式调用 `worker-keep-open`。不支持自动释放时，验收后手动释放一次性终端，保留工作树。 完成后用 `worker-read` 查看输出。
- 原生外部客户端收尾时先核对各 Dispatch 的释放状态，按需执行 `worker-release`，再执行 `orca terminal close --terminal <handle> --environment local --json`。异常中断时按 `conflux-coord` 标题找到本次专用锚点，按同一顺序清理。
- 发布 handoff 移交控制权前核对释放状态，须立即释放时执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。
- handoff 为 LF 结尾的 6 行 Markdown，字段依次为 `# <Title>` / `ID: <id>` / `Run: <run>` / `Task: <task>` / `Dispatch: <dispatch>` / `Next: <next>`。目录须已存在。`--file` 按当前 `cwd` 解析，优先传绝对路径。若存在未授权外写（push/PR/发版），`Next` 须写明需新授权或冻结新契约后执行。publish 为 0 新建、10 已存在且一致、11 冲突；verify 为 0 一致、11 冲突；缺文件或目录为 2。publish 返回 0 或 10 后继续 verify。
- evolve 主要用于冻结执行期（打磨期持续消耗按冷层记为 `friction`，须收尾时经用户明确确认且不改业务仓库）；结案可用 `--category` 批量处理，规则或 Skill 变更须人工冻结。

## AGY 冻结后一步全交接

AGY 与 Orca 内 Gemini 使用同一流程。参数以本机 Orca `--help` 为准。

- 默认原位接力：`orca agent launch --agent codex --worktree active --focus --prompt "<简短契约或路径>" --json`
- 默认使用 `--worktree current`，覆盖所有只读任务和单写者串行任务；协调者在 `current` 严格不写。仅当 ≥2 个可写 worker 并行修改同一 Git 仓，或当前工作区有未提交改动需隔离时，使用 `--worktree new-child`。日常禁用无父级的 `new-top-level` 和 `orca worktree create --no-parent`，除非用户显式要求跨仓或独立长期分支。

上述接力命令无 `--prompt-file`。
   短单行契约可内联到 `--prompt`，长或多行契约先写入会话 scratch 文件，再以绝对路径作为 `--prompt` 参数，禁用 heredoc。
   确认交接回执为 `journaled` 或 `handed-to-terminal` 后，原 AGY 停止，控制权完全移交 Codex。
   这是单层协调者接力。

## 进化事件

- `routing_miss`：路由或角色遗漏导致错误派单。
- `checklist_gap`：漏掉必要验收项。
- `edge_case`：实测异常缺少处理路径。
- `rework`：进入第 3 次返工。
- `gate_block`：冻结执行触发 gate 并停机。
- `doc_drift`：文档偏离规则或实测。
- `friction`：重试或等待超时等持续消耗。250K 提示本身无需记账。
