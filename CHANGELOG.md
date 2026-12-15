# 更新日志

按版本倒序记录 Conflux 的主要变化。当前发行版为 `v0.8.2`；`V2.3` 是内部冻结协议版本，与发行版号不是同一计数体系，区别见 [README.md](README.md) 折叠区。

## v0.8.2 — 2026-12-16

- 路由再平衡：DSH 无 `userDirective` 时放宽到 `research`/`verify`/`make`/`design` 且 `low`/`medium` 风险（仍须 `poolQualified=true`，`review`/`operate`/`coordinate` 与 `high` 仍拒），自动枚举仍只放行低风险只读 `research`/`verify`；AGY 五小时配比默认严格 `< 0.6 × codex` 并支持 `CONFLUX_AGY_CODEX_RATIO`；`pull_sync` 记录 `worker-show` 终态失败，同一节点同一代理连续失败 2 次触发连败降级（`operate` 除外）。
- 策略与目录材料化：`policy.json` 的 `model` 支持目录通配符（仅 `model` 可通配、字面路由优先、`paid` 不可通配、目录不可用/过期/零匹配 fail-closed）；付费模型按 `id` 与 `resolvedModel` 双字段拒绝，`paid` 或混合计费池永不信任且不能由 `unmetered=true` 洗白；用户点名精确模型按目录解析并钉住授权路由，未命中报 `directive_unmatched`。
- 入口与文档收口：未冻结 `conflux dispatch` 标注为内部/应急底层入口，`--user-directive` 豁免另传 `--authorize-paid`；任务标题强制单次 `[role] ` 前缀；同步全仓文档、Skill 规则与回归测试，明确 DSH 放宽、AGY 0.6 配比、通配符材料化与失败换路口径。

## v0.8.1 — 2026-12-15

- 三车道入口：新增 `conflux go`（L0 只读一步派）、`conflux v2 quick`（L1 单写独审）、`conflux v2 next`（L2 冻结后自动派发）组合，完善 V2.3 状态护栏；`v2` 只读命令支持零参数调用。
- 修复与提示：`already_frozen` 与 `next` 失败给出 `fix=` 修复提示；修复跨 Run 目标串扰、`go --user-directive` 传参；分级 perf 池测量回落；陈旧运行（stale run）处理；429 后按 profile 冷却切换；修复 Windows CI 失败。
- Skill 与测试：热入口 Skill 瘦身为薄单入口；新增 E2E 多 Run 测试、AST 裸 `require` 守卫与 Skill 行数预算检查。

## v0.8.0

定位为“热层轻量 + 底层强约束多 Agent 协作调度内核”：统一用户显式授权最高优先级（仅留 `disabled` 与账本底线），补 `v2 close`/`archive` 收口、`checkpoint` 的 `files`/`untrackFiles` 解绑、锁外 launch、脱敏原因码、分层 perf 池化、护栏成本自动校准、防自审/防打回未返工强收与信息可视化分层原则；新增 ADR 0005 记录从极简薄 CLI 到 V2 状态与路由内核的转向。

## v0.7.1

修复 Windows CI 测试的 UTF-8 编码与跨平台假 `orca` 适配；TUI 首启卡滞时由协调者自主止损并转派。

## v0.7.0

引入 AGY 五小时非缓存 token 门禁与 429 安全监控，对损坏日志头等不可用数据执行严格 fail-closed；统一极轻全程协调和权威规则，精简 Skill，以 `friction.md` 便利贴取代 `conflux evolve`，加入 80K `compact_suggested` 与入口 Python ≥3.10 自动选择。

## v0.6.1

修复 Windows CI 的 UTF-8 文本读取问题，修复 Skill 指令漂移，并增强 AGY usage 诊断。

## v0.6.0

Skill 可跨仓独立使用，统一 AGY / Orca 内 Gemini 打磨流程，允许协调者轻量只读直查。上下文交接改为 120K 软提示并增加 `cache_hit_ratio`。派单前预检 `--ledger` 与锁的可写性，安装新增 `~/.claude/skills/` 目录软链。只读审查内联证据并核对审批邮件副产物。独立审查按策略与五小时门禁择优安排新上下文合格候选。

## v0.5.3

落盘并同步语义审查分级与熔断规则。`conflux wait` 将非整型 `api_error_status` 归一为 `unknown`，防止前置畸形 transcript 块掩盖后续有效故障，并同步 CLI 契约的未结算派单说明。`install.sh` 支持探测 `python3.14`，安装测试通过 `shutil.which` 查找 `dirname`。

## v0.5.2

新增覆盖 CLI 与 Desktop 的 `conflux usage` 和 80K 告警；`conflux wait` 支持快速失败及 Claude 400/401/403 降级；安装器新增 `install.sh --check` 和 `~/.gemini/skills/` 软链接管理；统一 Codex 与 AGY 协调者约定，允许直接读取至多 3 个已知文件。

## v0.5.1

新增仅依赖 Python 标准库的只读命令 `conflux wait`，并补充与 AGY 等原生客户端双端互通的 Skill 分流约定。

## v0.5.0

改善交接报错提示和文档，完善自主推进的验收门禁与返工上限，让汇报更易读，并补充防止终端首次启动卡住的规则。

## v0.4.0

支持记录冻结执行中的停机与返工，并集中审阅改进提案。

## v0.3.2

从用户视角重写 README，修复 Windows 和不同 Python 版本下的单测问题，精简升级技能入口以及审查和止损规则。

## v0.3.1

收紧执行边界与会话交接流程。

## v0.3.0

精简共用协作规则，按动作加载验收与异常处理说明。

## v0.2.1

收紧派单与自主推进规则，并加入五小时 AGY 协调会话 token 统计。

## v0.2.0

加入默认 DSH 路由和按需自主推进技能。

## v0.1.0

发布 Alpha，提供派单准入、五小时窗口和交接命令。
