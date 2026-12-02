# A1 · 原生客户端锚点终端门禁

## 环境

2026-12-02，macOS 本机，Orca 1.4.285，Conflux 命令指向当前仓库。所有实测命令通过以下包装器调用。干净环境的 `env` 输出只有 `PATH`、`HOME`、`USER`、`LANG` 四个键，无 `ORCA_*` 变量。

```sh
clean() { env -i PATH="$PATH" HOME="$HOME" USER="$USER" LANG=en_US.UTF-8 "$@"; }
DIR=/Users/mkj/Code/Conflux
```

`$SPEC` 位于 `/tmp`，内容为「只读，不改任何文件，立刻带 --task-id 发 worker_done，摘要 ok。」以下 `$HANDLE` 为本次创建的锚点，`$ID1`、`$ID2`、`$ID3` 分别代表单发与两次并发的派单 ID。

## 实测结果

| 项目 | 命令或操作 | 退出码与关键回执 | 判定 |
| --- | --- | --- | --- |
| 前置复现 | `clean orca orchestration worker-start --environment local --worktree "path:$DIR" --agent dsh --spec-file "$SPEC" --json` | 退出 1，`ok:false`，`error.code:no_active_sender_terminal`。 | 已复现 |
| ① 单发 | `clean orca terminal create --worktree "path:$DIR" --title "conflux-coord" --environment local --json`，再执行下方 `dispatch`。 | 两条命令均退出 0。创建回执 `ok:true`、`result.terminal.handle`、`title:conflux-coord`、`executionHostId:local`。派单回执 `ok:true`、`dispatchId:$ID1`、`state:ready`、`mode:terminal`。 | PASS |
| ② 并发 | 在同一 shell 用后台任务同时调用下方 `dispatch` 两次，复用 `$HANDLE`。 | 两次均退出 0，回执 `ok:true`、`state:ready`、`mode:terminal`，产生不同的 `dispatchId`。三单共享同一 `runId`，均收到 `worker_done`。 | PASS |
| ③ 等待 | 对三个 ID 分别执行 `clean conflux wait --dispatch "$ID" --environment local --timeout 180 --json`。 | 三次均退出 0，各返回对应 `dispatchId` 和 `status:succeeded`。`orca orchestration inbox --terminal "run:$RUN" --environment local --full --json` 独立确认三条 `type:worker_done`、`subject:ok`，payload 含对应 `taskId`、`dispatchId` 和 `outcome:succeeded`。 | PASS |
| ④ 清理 | `clean orca terminal close --terminal "$HANDLE" --environment local --json`，再查终端与 worker 列表。 | 关闭退出 0，`ok:true`、`ptyKilled:true`。关闭后的第一次查询仍匹配锚点标题和三个 worker 终端，三个 worker 均为 `succeeded/live/reclaimable`。`orca terminal close` 不会代释放 worker，须配合 `worker-release`。两项操作均执行后，终端列表匹配 0 条，锚点与 worker 终端全清，worker 列表仅保留 3 条正常的 `released` 历史审计记录。 | PASS |

```sh
dispatch() {
  clean conflux dispatch --agent dsh --profile default --model default --cwd "$DIR" -- \
    --from "$HANDLE" --spec-file "$SPEC" --worktree "path:$DIR" --environment local --json
}
dispatch
dispatch & first=$!
dispatch & second=$!
wait "$first"
wait "$second"
```

## 清理与结论

对三个测试 ID 逐个执行 `clean orca orchestration worker-release --dispatch "$ID" --environment local --json`。三个回执均为 `ok:true`、`state:released`、`processAction:closed_agent_terminal`。随后执行 `clean orca terminal list --environment local --json` 与 `clean orca orchestration worker-list --environment local --json`，确认锚点标题和本次全部终端 handle 均已从终端列表消失，三个 worker 记录为 `state:succeeded`、`liveness:exited`、`terminalState:released`。测试临时目录已删除。

门禁①–④通过，采纳 A1 锚点终端流程。原生外部客户端创建专用锚点、显式传 `--from <handle>` 并在后台等待。标准收尾顺序为先对每个已结算的 Dispatch 执行 `worker-release`，再执行 `orca terminal close` 关闭锚点。首轮先关闭锚点、再显式释放 worker。返工补测按标准顺序执行，结果如下。

## 标准清理顺序补测

同一 Orca 版本与本机工作区，使用上文的 `clean` 包装器和同样内容的临时 ping spec。环境变量名仅有 `PATH`、`HOME`、`USER`、`LANG`。下表中的 `$HANDLE`、`$ID` 均来自本次回执。

| 顺序 | 命令 | 回执与证据 |
| --- | --- | --- |
| 1 | `clean orca terminal create --worktree "path:$DIR" --title "conflux-coord" --environment local --json` | 返回 `result.terminal.handle`，用作 `$HANDLE`。 |
| 2 | 调用上文 `dispatch` 一次 | `ok:true`、`state:ready`、`mode:terminal`，返回 `dispatchId` 与 worker 终端 handle。 |
| 3 | `clean conflux wait --dispatch "$ID" --environment local --timeout 180 --json` | 退出 0，返回对应 `dispatchId` 和 `status:succeeded`。 |
| 4 | `clean orca orchestration worker-release --dispatch "$ID" --environment local --json` | 退出 0，`ok:true`、`state:released`、`processAction:closed_agent_terminal`。 |
| 5 | `clean orca terminal close --terminal "$HANDLE" --environment local --json` | 在释放命令返回后执行。退出 0，`ok:true`、`ptyKilled:true`。 |
| 6 | `clean orca terminal list --environment local --json` 与 `clean orca orchestration worker-list --environment local --json` | 两条回执均为 `ok:true`。终端按标题及两个 handle 筛选匹配 0 条，worker 按本次 Dispatch 筛选仅匹配一条历史记录，字段为 `state:succeeded`、`liveness:exited`、`terminalState:released`。 |

门禁④的标准顺序补测通过，临时 spec 及回执目录已删除。
