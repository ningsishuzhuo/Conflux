# 权威规则

## 工作区选型

默认 `--worktree current`，覆盖所有只读任务和单写者串行任务；协调者在 `current` 严格不写。仅当 ≥2 个可写 worker 并行修改同一 Git 仓或当前工作区有未提交改动需隔离时，使用 `--worktree new-child`。日常禁用无父级 `new-top-level` 和 `orca worktree create --no-parent`；目标分支已有 live worker 时优先 `orca orchestration send` 复用。

## AGY 独立审查门禁

中等及以上未触发熔断时默认独立新上下文 AGY 只读审查，审写分离。须满足五小时 `agy_allowed_next: true`（`agy_non_cache_tokens < codex_non_cache_tokens` 且 `rate_limit_429 == 0`）；数据源缺失或 Codex 为零均拒绝。不满足则回退独立新上下文 Codex，使用同一产物快照与冻结验收标准。

## 只读审查与审批副产物

AGY / Claude 只读审查的 `--spec-file` 内联同一快照的 DSH 摘要与改动清单。禁止传 `/tmp` 或工作区外证据路径。AGY 仅用原生 `read_file` 读取工作区内文件。

Task 已有正式 `worker_done` 且期间存在 `orchestration approve` 时，出现 `New messages` 或 `lost` 先核对 `inbox`。确认 `--reason` 邮件确属该审批副产物后先 `worker-stop` 再释放，原 `APPROVE` 继续有效。无对应审批的普通 `lost` 按真实失联处理。
