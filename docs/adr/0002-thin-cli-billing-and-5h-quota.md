# ADR 0002 · 薄 CLI、计费准入与五小时配比

状态：历史决策，仅适用内部/应急底层未冻结入口。冻结任务的派单与记账流程已被 V2 状态机取代，Orca 仍负责原生生命周期。

按 `(agent, profile, model)` 匹配加载期材料化的策略路由（`model` 支持目录通配符并字面优先，`paid` 路由禁通配），另校验 cwd。未知或歧义路由拒绝，付费判定同时核对策略与模型 `id`/`resolvedModel`，`--user-directive` 作为本次显式授权可豁免另传 `--authorize-paid`。通过后原样透传已校验的 Orca 参数。真实启动 Hook 调用传入空 env，准入放在 CLI。[CLI 契约](../cli-contract.md)

UTC 窗口 `now − 5h < ts ≤ now` 的派单次数仅作展示。AGY 门禁要求 `agy_non_cache_tokens < 0.6 × codex_non_cache_tokens`（默认严格小于，`CONFLUX_AGY_CODEX_RATIO` 可覆盖，非法/负/非有限值回落 0.6）且 `rate_limit_429 == 0`；AGY 非缓存用量为输入加输出，Codex 非缓存用量为输入减缓存输入加输出。数据源缺失或不可读、Codex 为零以及统计错误均拒绝派单。

先检查策略和五小时 token 数据，再在锁外调用 Orca。只有成功取得 `dispatchId` 才短暂加锁去重并原子追加一行。并行检查可见同一份账本快照。失败或未知结果原样透传 Orca 退出码及输出，交 Orca 原生 `request-show` 或 `--retry-request` 恢复。CLI 无预记、冻结和重放状态。

只读统计展示派单次数与门禁所用非缓存 token。DSH 无 `userDirective` 时仅承接 `research`/`verify`/`make`/`design` 且低/中风险任务（须 `poolQualified=true`，禁 `review`/`operate`/`coordinate` 与高风险，叶节点禁止再派生）；自动枚举通道仍仅放行低风险只读 `research`/`verify`。具体选路、策略通配符材料化、混合/付费池不信任与失败换路由（同节点同代理连续失败 2 次切其他候选，`operate` 除外）由 V2 自动完成，无固定渠道回退硬绑。默认不保留终端，按需显式透传 `--keep-open`。生产代码门禁为 `conflux.py` 非空非注释行 ≤ 200 行，排除 `tests/` 与 `policy.json`，从切片 1 起由单测校验。
