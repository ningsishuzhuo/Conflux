# Conflux

[![Tests](https://github.com/ningsishuzhuo/Conflux/actions/workflows/test.yml/badge.svg)](https://github.com/ningsishuzhuo/Conflux/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**状态：Alpha，当前版本 v0.8.2（发行版），接口可能调整。**

- **v0.8.2**：路由再平衡（DSH 低/中风险拓宽与自动枚举收窄、AGY 默认 0.6 配比、同代理连败 2 次换路）、策略模型通配符材料化、用户点名模型目录解析与 `--user-directive` 豁免 `--authorize-paid`。
- **v0.8.1**：新增 go/quick/next 三车道，完善 V2.3 状态护栏与零参数只读命令、`fix=` 修复提示；瘦身 Skill 入口并补多 Run E2E 与 AST 守卫。
- **v0.8.0**：统一用户显式授权底线，补齐收口、解绑、防自审等强约束与进度可视化。
- **v0.7.1**：修复 Windows CI 编码与跨平台适配；TUI 首启卡滞可止损转派。
- 完整版本历史（倒序）见 [CHANGELOG.md](CHANGELOG.md)。

## 30 秒看懂 Conflux 是什么

Conflux 是给 Orca 多 Agent 协作用的轻量调度工具：你说清需求，协调 AI 按拍板后的计划把调研、实施和独立审查分给合适的执行者。它守住三条底线：不误用付费模型、不重复外写、不在验收未过时强行收尾，每次派单与回执都可查。任务执行与会话生命周期仍由 [Orca](https://github.com/stablyai/orca) 负责，Conflux 只管派单准入、记账与交接核验，装好后默认零配置即可日常使用。

它集中做好三件事：

- **派得合适**：按你拍板的计划派单，清楚谁做、做什么、如何验收。
- **收得干净**：实施与审查分开，验收未过不收尾，返工有预算与停机线。
- **续得下去**：换会话时按交接单接着跑，不重复派已在途的任务。

## 3 步安装与验证

需要 Python 3.10 或更新版本与已加入 `PATH` 的 Orca CLI（macOS、Linux、WSL）。

1. 克隆并进入仓库：

   ```sh
   git clone https://github.com/ningsishuzhuo/Conflux.git
   cd Conflux
   ```

2. 安装（先检查可加 `--dry-run`，只检查不写文件）：`./install.sh`
3. 验证：`./install.sh --check` 看软链，再跑 `conflux usage` 确认入口可用。

请保留克隆目录（软链直接指向它）。终端找不到 `conflux` 时，把 `export PATH="$HOME/.local/bin:$PATH"` 加进 `~/.zshrc` 或 `~/.bashrc` 后重开终端。软链冲突、Windows 与更多配置见下方折叠区。

## 日常怎么用：你只用管两个入口

**人类入口只有两个**，其余命令都由协调 AI 自动调用：

- **协作推进**：在对话里发 `/conflux-autonomy`（或直接说需求），由协调 AI 对齐方案，你拍板后实施并安排独立验收。
- **查额度**：需要时跑 `conflux usage`，看最近五小时的派单与下一次是否允许。

`~/.config/conflux/preferences.json` 和 `routing.json` **均可选，默认零配置即可用**；只有想固定个人偏好或登记特殊能力时才需要建。

| 场景 | 默认行为 |
| --- | --- |
| 订阅/免费渠道的日常任务 | 协调 AI 自动选合适的执行者，你不用手选模型 |
| 低成本渠道 | 资源相近时优先更省的，仍受可用性与门禁约束 |
| DSH 低成本通道 | 无指令可承接调研/验证/制作/设计且低/中风险（须池受信）；自动枚举仍只放行低风险只读调研/验证 |
| 付费渠道（含 Claude 等） | 默认拒绝；协调者主动提议或意图模糊时先向你确认 |
| 你本轮显式点名/授权某渠道或模型 | 用户显式授权最高优先级，冻结时用 `userDirective` 直通；边界见 [授权决策矩阵](.agents/skills/autonomy/references/authoritative-rules.md#授权决策矩阵)，仅 `disabled` 与账本记账不可绕过 |

日常节奏：提需求 → 对齐方案 → 你拍板 → 实施与独立验收 → 看回执收尾。同一工作区常规切会话优先用 Orca 原生交接，需要长期归档时再用交接单。工作区选型见 [权威规则](.agents/skills/autonomy/references/authoritative-rules.md)。

> **AI 底层协议（你无需手写）**：协调者按三车道推进——L0 只读一步派（`conflux go`）、L1 单写独审（`conflux v2 quick`）、L2 冻结后由 `conflux v2 next` 自动派发并拉取回执。底层状态机细节下沉到 CLI 与 [V2 参考](.agents/skills/autonomy/references/v2.md)；[CLI 契约](docs/cli-contract.md) 仅供人类查阅。你只需在对话里拍板，协调 AI 会自动预检、派单、等待回执与交接。

## 文档导航

- **入门与日常**：[自主推进 Skill](.agents/skills/autonomy/SKILL.md)（主入口）、[派单 Skill](.agents/skills/dispatch/SKILL.md)（单次派单与查用量）。
- **契约与设计**：[CLI 契约](docs/cli-contract.md)、[V2 参考](.agents/skills/autonomy/references/v2.md)、[设计说明](docs/design.md)、[发布清单](docs/release-checklist.md)、[策略示例](policy.json)、[客户端示例](examples/)。
- **决策记录（ADR）**：[0001 Orca 管理生命周期](docs/adr/0001-orca-owns-lifecycle.md)、[0002 轻量 CLI 与五小时配额](docs/adr/0002-thin-cli-billing-and-5h-quota.md)、[0003 客户端写保护与回退](docs/adr/0003-client-native-guards-and-fallbacks.md)、[0004 共用规则与按需技能](docs/adr/0004-agents-md-and-ondemand-skills.md)、[0005 V2 状态与路由内核](docs/adr/0005-v2-stateful-guardrails-and-routing-kernel.md)。
- **记录与调研**：[更新日志](CHANGELOG.md)、[协作摩擦日志](docs/friction-log.md)；维护工作区的 `docs/research` 有 **6 份**本地资料（发布树未收录）：`01-local-to-vs-orca.md`、`02-oss-benchmark.md`、`03-spike-a-orca-lifecycle.md`、`04-native-client-anchor.md`、`04-spike-b1-guard-and-skills.md`、`05-spike-b2-billing-otel-dsh.md`。
- **项目入口**：`bin/conflux`、`install.sh` 在仓库根目录；[AGENTS.md](AGENTS.md)、[CLAUDE.md](CLAUDE.md)、[GEMINI.md](GEMINI.md) 是各客户端的技能入口。

<details>
<summary>进阶配置、内部/应急底层入口与排错（按需展开）</summary>

### 版本号：发行版 v0.8.2 与内部冻结协议 V2.3

`v0.8.2` 是对外发布的发行版号（对应 [CHANGELOG.md](CHANGELOG.md) 的版本条目）；`V2.3` 是内部冻结协议版本（新 Run 默认 `protocol: "2.3"`），两者不是同一计数体系。日常使用无需区分，排查冻结派单问题时以 [V2 参考](.agents/skills/autonomy/references/v2.md) 与 [CLI 契约](docs/cli-contract.md) 为准。

### 便利贴

冻结执行期遇到 gate 停机或第 3 次返工时会追加便利贴，`conflux usage` 显示 `pending_frictions: N` 时由用户按需审阅；规则或 Skill 的改写须另经人工冻结，见 [异常与收口](.agents/skills/autonomy/references/edge-cases.md#冻结执行期便利贴)。

### 环境变量（显式命令参数优先）

| 变量 | 默认值 / 说明 |
| --- | --- |
| `CONFLUX_POLICY` | 策略文件，默认 `~/.config/conflux/policy.json` |
| `CONFLUX_LEDGER` | 账本文件，默认 `~/.local/state/conflux/ledger.jsonl` |
| `CONFLUX_PREFERENCES` | 个人偏好，默认 `~/.config/conflux/preferences.json`，可选、零配置可用 |
| `CONFLUX_ROUTING` | 能力登记，默认 `~/.config/conflux/routing.json`，可选、默认无需创建 |
| `CONFLUX_COST_CALIBRATE` | `1`/`true`/`yes` 开启护栏成本自动校准，样本不足时回落静态权重 |
| `CONFLUX_CHECK_DEPS` | 确定性本地测试的依赖指纹；设置后可复用 300 秒内的成功结果，diff 不缓存 |
| `CONFLUX_CODEX_DIR` | Codex 会话目录，默认 `~/.codex/sessions` |
| `CONFLUX_AGY_CODEX_RATIO` | AGY 五小时非缓存 token 配比上限，默认 `0.6`（严格小于）；非法、负数或非有限值回落 `0.6` |
| `CONFLUX_FRICTION_FILE` | 便利贴文件，默认 `~/.local/state/conflux/friction.md` |
| `CONFLUX_AGY_BRAIN_DIR` | AGY 会话日志根目录（多目录以系统路径分隔符分隔），未设置时自动发现 |
| `CONFLUX_AGY_LOG_DIR` | AGY 监控日志根目录（多目录以系统路径分隔符分隔），未设置时自动发现 |

首次安装会把 [示例策略](policy.json) 中的 `"example"` 替换为 `"default"` 写入 `~/.config/conflux/policy.json`，已有策略保留。路由由 `(agent, profile, model)` 匹配，`model` 支持目录通配符（仅 `model` 可含 `*`，字面规则优先，`paid` 禁通配；目录不可用、过期或零匹配 fail-closed），付费模型按 `id` 与 `resolvedModel` 双字段判定；`billing` 为 `subscription`/`low_cost`/`paid`，`keep_open_default` 控制默认保留终端；重复或非法字段会使整个策略加载失败。

### 冻结派单与内部/应急底层入口 `conflux dispatch`

冻结任务由协调 AI 自动调用，推荐始终传 `--input <file>`（不要用 stdin 重定向代替）：

```sh
conflux v2 dispatch --input "$REQUEST"
conflux v2 progress --input "$RUN_KEY"
```

省略 `--input` 时：TTY 直接报错 `missing_input` 退出 2；非 TTY 管道等待首字节，超时（`CONFLUX_V2_STDIN_TIMEOUT`，默认 5s，0 不限）同样报错退出 2；显式 `--input -` 强制读 stdin 且无超时。字段不确定先跑 `conflux v2 schema <op>` 查字段，禁翻源码猜。

`conflux dispatch` 收口为内部/应急底层入口（仅未冻结可用，冻结任务禁用；日常与冻结任务走 `go` / `v2 quick` / `v2 freeze`+`next`）。`--user-directive` 必须写在 `--` 分隔符之前，内容为用户本轮显式授权的原话；付费路由传 `--user-directive` 即免另传 `--authorize-paid`，两者均未传才拒绝。

```sh
conflux dispatch --agent codex --profile default --model default --cwd . \
  --user-directive "用户本轮显式点名该渠道" \
  -- --spec "运行单测并报告结果" --worktree current --environment local --json
```

- `--model` 必填，与 `--agent`、`--profile` 一起匹配加载期材料化后的具体策略路由（通配符已按目录展开，字面路由优先）；匹配到 `model: default` 时省略传给 Orca 的 `--model`。
- `--cwd` 必须是已有目录；`--` 后禁止出现 `--agent`、`--model`、`--profile`、`--cwd`（含等号写法）。准入不通过返回退出码 2 且不调用 Orca。
- Orca 托管会话内可省略 `--from`，由 Orca 自动识别；原生外部客户端须在 `--` 后显式传专用 `--from <handle>`。启用账本时用 `--json` 取回执，仅在 Orca 退出码为 0 且含有效 `dispatchId` 时记账，同 ID 只记一次。

### 帮助分流

`conflux --help` 的顶层列表只显示 `dispatch`，因为入口单独分流 `usage`、`wait`、`handoff` 和 `v2`。完整帮助分别运行 `conflux dispatch --help`、`conflux usage --help`、`conflux wait --help`、`conflux handoff --help` 和 `conflux v2 --help`。参数与错误处理见 [CLI 契约](docs/cli-contract.md)。

### 用量与排错要点

- `conflux usage` 只读输出 JSON，按五小时窗口统计（`--preflight` 同时返回 `policy_routes`）；AGY 门禁默认要求 `agy_non_cache_tokens < 0.6 × codex_non_cache_tokens`（`CONFLUX_AGY_CODEX_RATIO` 可覆盖），数据源不可用、遇到 429 或配比不满足时按 fail-closed 拒绝，实际订阅额度以服务商显示为准。
- 找不到 `conflux`：检查 `PATH` 后重开终端。软链失效或冲突：先按安装脚本提示移除冲突软链，再重跑 `./install.sh`，并保留克隆目录及其位置。
- 策略非法或路由未命中：退出码 2，先核对 `~/.config/conflux/policy.json` 的三元组与职责字段（`billing`、`keep_open_default`）。
- 冻结后查状态再续跑：已登记的未知尝试禁止重派，先用 `conflux v2 status` 对账。直接调用 Orca 绕过 Conflux 入口不会经过准入检查与记账。
- 原生 Windows：在仓库根目录用 PowerShell 建 `~/.config/conflux` 和 `~/.local/state/conflux`、写入默认 policy、临时把仓库 `bin` 加入 `PATH`，再运行 `conflux usage`（CI 已测，真实 Orca 会话仍待实测）。
- 跑全量测试：在仓库根目录运行 `python3 -m unittest discover -s tests -v`（原生 Windows 将 `python3` 换成 `python`）。
- 边界：Conflux 负责派单准入、成功回执记账、只读统计及交接文件；Orca 管理任务状态、恢复与资源回收；客户端与工作区权限负责实际写保护。

</details>

项目采用 [MIT License](LICENSE)。
