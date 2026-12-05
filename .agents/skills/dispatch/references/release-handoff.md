# 释放、交接与进化记录

```sh
orca orchestration worker-release --environment local --dispatch "$DISPATCH" --json
orca orchestration worker-keep-open --environment local --dispatch "$DISPATCH" --json
conflux handoff publish --dir "$HANDOFF_DIR" --file "$HANDOFF_FILE"
conflux handoff verify --dir "$HANDOFF_DIR" --file "$HANDOFF_FILE"
```

- 运行时支持自动释放时，`worker_done` 后约 2 分钟释放，可用 `worker-show` 核对 `autoReleaseAt`。提前回收时显式调用 `worker-release`，保留终端时显式调用 `worker-keep-open`。不支持自动释放时，验收后手动释放一次性终端，保留工作树。 完成后用 `worker-read` 查看输出。
- 原生外部客户端收尾时先核对各 Dispatch 的释放状态，按需执行 `worker-release`，再执行 `orca terminal close --terminal <handle> --environment local --json`。异常中断时按 `conflux-coord` 标题找到本次专用锚点，按同一顺序清理。
- 发布 handoff 移交控制权前核对释放状态，须立即释放时执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。
- handoff 为 LF 结尾的 6 行 Markdown，字段依次为 `# <Title>` / `ID: <id>` / `Run: <run>` / `Task: <task>` / `Dispatch: <dispatch>` / `Next: <next>`。目录须已存在。`--file` 按当前 `cwd` 解析，优先传绝对路径。若存在未授权外写（push/PR/发版），`Next` 须写明需新授权或冻结新契约后执行。publish 为 0 新建、10 已存在且一致、11 冲突；verify 为 0 一致、11 冲突；缺文件或目录为 2。publish 返回 0 或 10 后继续 verify。

## AGY 按需一步全交接

120K 提示或用户主动切会话时，可选择一步全交接；AGY 与 Orca 内 Gemini 使用同一流程。参数以本机 Orca `--help` 为准。

- 默认原位接力：`orca agent launch --agent codex --worktree active --focus --prompt "<简短契约或路径>" --json`
工作区选型见 [权威规则](../../autonomy/references/authoritative-rules.md)。

上述接力命令无 `--prompt-file`。
   短单行契约可内联到 `--prompt`，长或多行契约先写入会话 scratch 文件，再以绝对路径作为 `--prompt` 参数，禁用 heredoc。
   确认交接回执为 `journaled` 或 `handed-to-terminal` 后，原 AGY 停止，控制权完全移交 Codex。
   这是单层协调者接力。

## 便利贴

按 [冻结执行期便利贴](../../autonomy/references/edge-cases.md) 记录和处理。
