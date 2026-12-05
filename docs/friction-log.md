# 摩擦日志

| 实战摩擦 | 影响 | 处理 |
| --- | --- | --- |
| 固定长度硬截断派单契约 | 长契约可能丢失约束或验收细节 | 保留完整契约，可引用工作区文档路径。 |
| 协调者险些越权揽活 | 协调消耗执行额度，角色权限失焦 | 根规则明确协调职责，实施留给 Codex，配合原生权限。 |
| Orca 插件启动 Hook 调用传空 env | 授权标记无法稳定传给插件 | 由薄 CLI 显式校验本次付费授权。 |
| 真机试跑将 `--model default` 传给采用 `follow-client` 的 Orca 客户端 | 派单返回 `modelUnavailable` | 策略仍精确匹配 `default`，调用 Orca 时省略 `--model`。 |

| Codex Spec 过重、含沙箱外验收且未对齐 Orca outcome | 27/28 自报 failed | 拆分闭环并按原生语义报告。 |
| 审查矩阵未冻结范围 | 多轮扩项停机 | 冻结审查范围，新增项经确认或另起单。 |
| 跨仓只读及联网任务漏派 DSH | 浪费订阅额度 | 按规则优先派 DSH。 |
| `dsh-tui` 首启停在菜单页，活跃 dispatch 调用 `gate-create` 返回 `task_not_startable` | 首启卡滞且无法建立 gate | 协调者自主停止 worker，确认停止后直转 Codex。 |
