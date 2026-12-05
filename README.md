# Conflux

[![Tests](https://github.com/ningsishuzhuo/Conflux/actions/workflows/test.yml/badge.svg)](https://github.com/ningsishuzhuo/Conflux/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**状态：Alpha，当前版本 v0.7.1，接口可能调整。**

Conflux 是一个采用 MIT 许可的开源协作工具，由仅依赖 Python 标准库的轻量命令行工具（CLI）、共用协作规则和按需加载的技能组成。协调者可以用它依据五小时滚动窗口内的非缓存 token 与限流状态控制 Antigravity（AGY）派单，防止误用付费模型，并把已验收的任务交给新会话继续推进。Conflux 检查派单、记录成功回执和核验交接文件，任务执行与会话生命周期由 [Orca](https://github.com/stablyai/orca) 负责。

## 核心能力与适用场景

如果你已经在 Orca 中用多个客户端协作，需要让协调会话把工作交给合适的执行者，又希望每次派单和交接都有据可查，可以从 Conflux 的三项能力入手。

- **控制订阅消耗与付费准入**。为可用代理配置路由，检查 AGY 与 Codex 的非缓存 token 配比，并要求付费路由携带明确的本次授权。
- **按阶段分工**。协调者先和用户对齐方案，再把调研、实施和验收分给不同角色。所有执行者直接向协调者回报，避免多层派单。
- **跨会话续跑**。同一 Orca 工作区常规切会话优先使用 Orca 原生交接；需要长期归档、交接至 Orca 之外或锁定未授权的下一步时，可发布并核验交接单。

## 安装与配置

macOS、Linux 和 Windows Subsystem for Linux（WSL）需要 Python 3.10 或更新版本，以及已加入 `PATH` 的 Orca CLI。

```sh
git clone https://github.com/ningsishuzhuo/Conflux.git
cd Conflux
./install.sh --dry-run
./install.sh
./install.sh --check
```

`bin/conflux` 按 `python3`、`python3.14` 至 `python3.10` 的顺序选择首个版本不低于 3.10 的解释器。`--dry-run` 只检查依赖和软链冲突，不写文件。临时测试时可用 `--skip-orca-check` 跳过安装阶段的 Orca 检查，实际派单仍需要 Orca。`--check` 验证九个软链是否正确，无需写入。

安装脚本创建账本目录 `~/.local/state/conflux/`，并建立九个软链。软链直接指向克隆目录，请保留克隆目录及其位置。检测到失效或指向其他位置的软链时，先按提示移除冲突软链，再重跑 `./install.sh`。

| 软链 | 仓库内目标 |
| --- | --- |
| `~/.local/bin/conflux` | `bin/conflux` |
| `~/.agents/skills/conflux-dispatch` | `.agents/skills/dispatch/` |
| `~/.agents/skills/conflux-autonomy` | `.agents/skills/autonomy/` |
| `~/.gemini/skills/conflux-dispatch` | `.agents/skills/dispatch/` |
| `~/.gemini/skills/conflux-autonomy` | `.agents/skills/autonomy/` |
| `~/.gemini/config/skills/conflux-dispatch` | `.agents/skills/dispatch/` |
| `~/.gemini/config/skills/conflux-autonomy` | `.agents/skills/autonomy/` |
| `~/.claude/skills/conflux-dispatch` | `.agents/skills/dispatch/` |
| `~/.claude/skills/conflux-autonomy` | `.agents/skills/autonomy/` |

如果终端找不到 `conflux`，把下面的 `export` 行加入 `~/.zshrc` 或 `~/.bashrc`，重开终端后运行 `conflux usage` 验证。

```sh
export PATH="$HOME/.local/bin:$PATH"
conflux usage
```

首次安装时，脚本把仓库 [示例策略](policy.json) 中的 `"example"` 替换为 `"default"`，写入 `~/.config/conflux/policy.json`。已有策略会保留。顶层 `routes` 是路由数组，每条路由包含以下字段。

| 字段 | 含义 |
| --- | --- |
| `agent`、`profile`、`model` | 共同构成精确匹配的三元组。当前的 `profile` 是本地策略标签。 |
| `billing` | `subscription`、`low_cost` 或 `paid`。 |
| `keep_open_default` | 布尔值。为真时默认传入 Orca 的 `--keep-open`。 |

重复三元组、重复键或不符合结构的字段会使整个策略加载失败。安装入口支持以下环境变量，显式命令参数优先。

- `CONFLUX_POLICY` 指定策略文件，默认 `~/.config/conflux/policy.json`。
- `CONFLUX_LEDGER` 指定账本文件，默认 `~/.local/state/conflux/ledger.jsonl`。
- `CONFLUX_CODEX_DIR` 指定 Codex 会话目录，默认 `~/.codex/sessions`。
- `CONFLUX_FRICTION_FILE` 指定便利贴文件，默认 `~/.local/state/conflux/friction.md`。
- `CONFLUX_AGY_BRAIN_DIR` 指定 AGY 会话日志根目录，多个目录用系统路径分隔符分隔（macOS 为 `:`）。未设置或为空时会自动发现存在的 CLI 目录 `~/.gemini/antigravity-cli/brain` 和 Desktop 目录 `~/.gemini/antigravity/brain`。
- `CONFLUX_AGY_LOG_DIR` 指定 AGY 监控日志根目录，多个目录用系统路径分隔符分隔（macOS 为 `:`）。未设置或为空时会自动发现存在的 CLI 目录 `~/.gemini/antigravity-cli/log` 和 Desktop 目录 `~/.gemini/antigravity/log`。

<details>
<summary>原生 Windows</summary>

在仓库根目录打开 PowerShell，使用已安装的 Python。下面的 `PATH` 设置只对当前会话生效。原生 Windows 已通过持续集成（CI）测试，真实 Orca 会话仍待实测。

```powershell
New-Item -ItemType Directory -Force "$HOME/.config/conflux", "$HOME/.local/state/conflux" | Out-Null
$policy = "$HOME/.config/conflux/policy.json"
if (!(Test-Path $policy)) { [IO.File]::WriteAllText($policy, (Get-Content -Raw policy.json).Replace('"example"', '"default"'), [Text.UTF8Encoding]::new($false)) }
$env:PATH = "$(Join-Path (Get-Location) 'bin');$env:PATH"
conflux usage
```

</details>

## 日常怎么用

### 两个按需技能

技能为协调者 AI 提供工作流程和命令规范。CLI 执行准入硬校验、成功回执记账和交接核验，日常由 AI 自动调用。

- [`conflux-autonomy`](.agents/skills/autonomy/SKILL.md) 是日常主入口。在对话中触发 `/conflux-autonomy`，或直接用自然语言提出代码、文案、演示文稿或科研需求。协调者 AI 依次推进预检、打磨、冻结、实施与审写分离验收，最后办理交接。
- [`conflux-dispatch`](.agents/skills/dispatch/SKILL.md) 用于单次派单和查用量。释放、交接、发版和便利贴按需读 [dispatch 冷层](.agents/skills/dispatch/references/release-handoff.md)。例如，把一项已冻结的测试任务派给 Codex，再核对 Orca 回执。

技能入口位于 `.agents/skills/`，只在相应任务触发时加载。协调者按当前动作加载自主推进技能同级 `references/` 冷层中的场景化验收与异常处理说明。实施或验收派单前读 [审查清单](.agents/skills/autonomy/references/review-checklists.md)，涉及授权门、已覆盖的重试或交接异常时读 [边界情况](.agents/skills/autonomy/references/edge-cases.md)。所需段落无法读取时，停在相关动作并报告。

### 端到端工作流

1. **在对话中提需求**。触发 `/conflux-autonomy`，由协调者检查本机路由、依赖和工作区。
2. **在打磨期对齐方案**。和协调者明确目标、任务依赖、工作区和验收方式。需要查证时，由协调者派只读调研，再结合证据形成草案。
3. **确认完整契约后执行**。你明确拍板后，协调者按任务图派发执行，并安排审写分离验收。上下文达到 80K 时提示主动压缩；达到 120K 软提示或用户主动切会话时，可按 [dispatch 冷层](.agents/skills/dispatch/references/release-handoff.md) 执行一步全交接，收到交接回执后原协调者停止。
4. **随时查看用量**。手动运行 `conflux usage`，查看最近五小时的派单量、下一次 AGY 派单是否允许，以及可用的会话用量数据。
5. **在新会话续跑**。里程碑验收通过或同一问题连续两次无收敛时安排交接；同一 Orca 工作区常规切会话优先使用 Orca 原生交接。需要里程碑长期归档、交接至 Orca 之外或显式锁定未授权的 `Next` 边界时，按需发布并核验六行交接单，新会话读取交接单并按 `Next` 续跑。

### 协作模型

| 角色 | 职责与约束 |
| --- | --- |
| 协调者（AGY / Orca 内 Gemini） | 极轻全程协调：需求打磨、定契约、重大决策、派单调度与最终验收结案；独立审查由新上下文承担。 |
| 主力执行者（Codex） | 负责细节规划、实现、测试、调试、文档起草及回退独立审查。 |
| DSH（DeepSeek Harness） | 做只读调研和客观验收。冻结后也可在干净工作区做小范围机械改动，并附 `git status`。只给一次机会，证据不足或失败即转 Codex。 |
| Claude | 用于定点审查或重大裁决，默认拒绝。本轮明确点名 Claude、Claude Code 或 cc 且意图清晰时免二次确认，仍通过 `--authorize-paid` 记账。协调者主动提议或意图模糊时走 Orca 确认门。 |

工作区选型见 [权威规则](.agents/skills/autonomy/references/authoritative-rules.md)。

#### 打磨与冻结

打磨期先出草案，协调者保持零状态改动，包括禁止改文件和执行 `git fetch`、`git pull`、`git switch`。用户明确拍板前，只派 DSH 做只读调研，或由用户点名做只读评审。触发自主推进技能或说「按你的下一步来做」仍属于打磨期。

冻结需要四项齐备：含依赖关系和工作区的任务图、由协调者持有的验收标准、执行安全红线、按共用规则执行的 Claude 点名授权策略。冻结确认单须写明小修、中等或发版档位，冻结后协调者不得自行降档。涉及不可逆外写（push/PR/发版等）、权限与安全边界、付费闸门或核心规则大改时至少为中等，不得归为小修或跳过独立审查。实际发版须走发版档。小修仍须经 DSH 初筛，不安排独立审查须在冻结确认单写明原因。中等包含实施与一次独立语义审查，实施者自检与实测均通过后可并行派发 DSH 初筛与审查，初筛转红则审查作废。发版走全流程。

先判熔断。触及返工熔断条件时立即 `gate-create` 停机，不自动升级派单。熔断条件包括触及红线、同一指纹连续 2 次未消、已修指纹复现、旧指纹连续 2 轮未净减少、用尽总返工预算仍未通过。
独立审查和 AGY 门禁见 [权威规则](.agents/skills/autonomy/references/authoritative-rules.md)。
串行审查时，在审查单内联同一快照的 DSH 实测证据和改动清单。AGY / Claude 的只读审查单禁止传 `/tmp` 或工作区外证据路径。并行审查结论暂定，协调者核对同一快照的 DSH 回执后方可验收；DSH 缺证据或转红均不得验收，转红时该审查作废。
审查核对多退出路径与异步竞态的状态顺序、外部输入（含 JSON `null`）与类型边界，以及跨 2 处及以上文档与代码的规则一致性。AGY 一律以内联 `worker_done` 回报交付（≤10 行），由协调者按需保存详情。其他模型结论 ≤10 行时内联，>10 行时落文件，回报仅附摘要和路径。DSH 初筛文件保存实测输出。

具体要求见[审查清单](.agents/skills/autonomy/references/review-checklists.md)。

草案应为 `git push`、拉取请求（PR）、Issue（包括 `Refs` 和 `Closes`）及发版等外部写操作写明唯一默认值和执行者。所有未决项须在冻结前拍板，外部写默认值须经明确确认。已冻结的默认值仅在参数或目标变化时重批。冻结后，执行者按授权范围交付，协调者依据约定证据验收。派单采用单层结构，执行者禁止继续派生执行者。

#### 写保护与客户端入口

| 档位 | 做法 |
| --- | --- |
| 硬隔离 | Codex 协调端用 `-s read-only -a never`，也可用只读工作区或只读挂载。执行者按工作区选型规则使用可写工作区。 |
| 辅助检测 | Gemini CLI 可手工安装 `BeforeTool` 示例并保留 Orca hook。间接写入依靠工作区权限兜底。 |
| 软约束 | Antigravity、SSH 和 WSL 协调端遵守会话规则，能隔离时优先用硬隔离。 |

协调规则由 Skill 提供，目标仓库无需配备规则文件。Codex、Gemini CLI 和 Claude Code 可从各自安装路径读取 Skill。Antigravity 派单可显式提供 Skill 路径。入口参见 [AGENTS.md](AGENTS.md)、[CLAUDE.md](CLAUDE.md)、[GEMINI.md](GEMINI.md)。

## CLI 命令参考

日常派单与交接主要由 AI 自动调用 CLI。你可以随时运行 `conflux usage`，通常只在排查报错、验证策略或手工补做交接时查阅本节。

### `conflux dispatch` · 检查并派单

使用安装生成的默认策略，在 Orca 聊天会话中可派 Codex 到当前工作区运行测试。

```sh
conflux dispatch --agent codex --profile default --model default --cwd . -- \
  --spec "运行单测并报告结果" --worktree current --environment local --json
```

- `--model` 必填，和 `--agent`、`--profile` 一起精确匹配策略。匹配到 `model: default` 时，Conflux 省略传给 Orca 的 `--model`，由客户端选用默认模型。
- 付费路由须传 `--authorize-paid <reason>`，理由不能为空白。AGY 派单还要求账本并接受配比检查。
- `--cwd` 必须是已有目录，它设定 Orca 子进程的工作目录。工作区由 `--worktree` 等 Orca 参数指定。分隔符 `--` 后禁止出现 `--agent`、`--model`、`--profile`、`--cwd`，包括等号写法。准入检查不通过时返回退出码 2，不调用 Orca。
- Orca 托管会话或终端内省略 `--from`，由 Orca 自动识别调用方，靠原生 `worker_done` 唤醒。原生外部客户端必须在分隔符之后显式传专用 `--from <handle>`。未传入该参数且 Orca 失败并报告 `no_active_sender_terminal` 时，Conflux 在 stderr 追加锚点设置指引。
- 启用账本时用 `--json` 取得回执。仅当 Orca 退出码为 0 且回执包含有效 `dispatchId` 时才记账，同一个 ID 在全账本只记一次。

### `conflux usage` · 查看窗口内用量

```sh
conflux usage [--agy-log-dir <path> ...]
```

命令只读输出 JSON。窗口以协调世界时（UTC）计算，取 `now − 5h < ts ≤ now` 的记录，按 `dispatchId` 去重，重复时取窗口内最后一条。`--agy-log-dir` 可重复传入以指定 AGY 监控日志目录；安装入口未显式传入时按 `CONFLUX_AGY_LOG_DIR`（系统路径分隔符分隔）或自动发现的本机 AGY 日志目录读取，直接调用 Python 入口且未传目录时不输出 `agy_safety_monitor`。

| 输出 | 如何解读 |
| --- | --- |
| `window_hours`、`metric_kind` | 窗口长度为 5，指标类型为 `conflux_dispatch_proxy`。 |
| `agy_calls`、`codex_calls`、`other_calls` | 按代理归类的派单数。 |
| `agy_non_cache_tokens`、`codex_non_cache_tokens`、`rate_limit_429` | 五小时门禁使用的 AGY、Codex 非缓存 token 和限流次数；数据不可用时可为 `null`，`token_gate_status` 显示状态。 |
| `agy_allowed_next` | 依据五小时非缓存 token 配比与 429 状态判断是否允许 AGY 派单。 |
| `paid_calls`、`total_dispatches` | 付费派单数和全部派单数。 |
| `agy_coordinator` | 启用 AGY 日志读取时，额外展示协调会话数、轮次、各类 token 计数、`cache_hit_ratio`（缓存读取占输入与缓存读取总量的比例）、`non_cache_tokens`（输入加输出）及 `session_contexts`（会话 ID 到最新上下文 token 数的映射）。 |
| `cache_drops`、`same_model_cache_drops`、`model_switch_drops` | `cache_drops` 为窗口内缓存骤降总数，`same_model_cache_drops` 与 `model_switch_drops` 分别统计同模型或未知模型、跨模型的骤降。 |
| `agy_safety_monitor` | 传入 `--agy-log-dir` 时展示五小时窗口内的 `sir_flash_lite_calls`、`stage3_calls`、`stage3_trajectory_chars` 和日志中包含 HTTP 429 或 RESOURCE_EXHAUSTED 的行数 `rate_limit_429`；出现限流或 Stage 3 调用至少 5 次时设置 `safety_monitor_warning` 并向 stderr 输出软告警。 |
| `compact_suggested`、`handoff_recommended`、`high_burn_warning` | 位于 `agy_coordinator` 内，分别在适用上下文达到 80000、120000 及五小时非缓存用量达到 3000000 时出现。 |
| `pending_frictions` | 便利贴中非空且非标题行的数量；为零或文件不可读时省略。 |
| `codex_tokens` | 显式提供 `--codex-jsonl <path>` 时，展示该会话的窗口 token 用量或统计状态。 |

五小时内 AGY 非缓存 token 为输入加输出；Codex 非缓存 token 为输入减去缓存输入再加输出。缺少或无法读取数据源、数据损坏（包括日志头）、Codex 用量为零、遇到 429 或 AGY 非缓存 token 不严格小于 Codex 时，门禁按 fail-closed 拒绝 AGY 派单。实际订阅额度以服务商显示为准。

`conflux usage --session <id>` 接受非空白会话 ID。读取 AGY 日志时额外返回 `session` 和 `session_context_tokens`（未知 ID 为 0），仅按该会话判断交接。省略 `--session` 时沿用最大上下文 `max_turn_context_tokens`。适用上下文达到 `80000` 时返回 `compact_suggested: true`，低于阈值省略且不输出 stderr；达到 `120000` 时返回 `handoff_recommended: true` 并向 stderr 输出软提示。窗口内按会话统计 `cache_drops`。五小时输入加输出达到 `3000000` 时返回 `high_burn_warning: true` 并向 stderr 输出软告警。未读取 AGY 日志时省略 `agy_coordinator`。

### `conflux wait` · 从原生客户端等待 Orca 派单

原生外部客户端在本机按以下步骤派单和清理：

1. 创建专用锚点终端，记录 JSON 回执的 `result.terminal.handle`。将 `<dir>` 替换为目标工作区路径。

   ```sh
   orca terminal create --worktree "path:<dir>" --title "conflux-coord" --environment local --json
   ```

2. 派单时在分隔符 `--` 之后显式传专用 `--from <handle>`，并使用 `--worktree "path:<dir>" --environment local --json`。把派单回执的 `dispatchId` 存为 `DISPATCH`，在独立的后台任务中运行以下命令。多份派单复用同一个 `conflux-coord` 锚点。

   ```sh
   conflux wait --dispatch "$DISPATCH" --environment local --json
   ```

3. 运行时支持自动释放时，`worker_done` 后约 2 分钟释放，可用 `worker-show` 核对 `autoReleaseAt`。提前回收时显式调用 `worker-release`，保留终端时显式调用 `worker-keep-open`。不支持自动释放时，验收后手动释放一次性终端，保留工作树。原生外部客户端收尾时先核对各 Dispatch 的释放状态，按需执行 `worker-release`，再执行 `orca terminal close --terminal <handle> --environment local --json`。异常中断时按 `conflux-coord` 标题找到本次专用锚点，按同一顺序清理。

原生客户端的派单 spec 须要求 worker 遇阻时带原因发送 `worker_done`，禁止调用 `ask`。`wait` 只读查询派单和邮箱，发现已有待答问题时返回 `3`。发布 handoff 移交控制权前核对释放状态，须立即释放时执行 `worker-release`；未释放须在 `Next` 写明当前归属及释放责任。

### `conflux handoff` · 发布并核验交接单

需要里程碑长期归档、交接至 Orca 之外的环境或显式锁定未授权的 `Next` 边界时，可使用此命令。同一 Orca 工作区常规切会话优先使用 Orca 原生交接。使用此命令时，先写好交接单，再发布到已存在的目录并核验。源文件须为 UTF-8 编码的六行 Markdown，每行有非空内容并以换行符（LF）结尾，最后一行也需要 LF。

```markdown
# <Title>
ID: <id>
Run: <run>
Task: <task>
Dispatch: <dispatch>
Next: <next>
```

交接标识（ID）必须完全匹配 `^[A-Za-z0-9._-]+$`，且不能是 `.` 或 `..`。以下示例把 `handoff.md` 发布为 `handoffs/<ID>.md`，再按字节核验。

```sh
conflux handoff publish --dir handoffs --file handoff.md
conflux handoff verify --dir handoffs --file handoff.md
```

| 命令 | 退出码 |
| --- | --- |
| `publish` | `0` 新建，`10` 同名同内容，`11` 同名但内容冲突，`2` 输入无效或缺少所需文件、目录。 |
| `verify` | `0` 内容匹配，`11` 内容冲突，`2` 输入无效或缺少所需文件、目录。 |

`conflux --help` 的顶层列表只显示 `dispatch`，因为入口单独分流 `usage`、`wait`和 `handoff`。完整帮助请分别运行 `conflux dispatch --help`、`conflux usage --help`、`conflux wait --help`和 `conflux handoff --help`。参数和错误处理见 [CLI 契约](docs/cli-contract.md)。

### 便利贴

冻结执行期遇 gate 停机或第 3 次返工，在 `~/.local/state/conflux/friction.md` 追加 `- YYYY-MM-DD | 项目 | 症状 | 根因`。`conflux usage` 可选返回 `pending_frictions: N`，由用户按需审阅。规则或 Skill 改写须人工冻结，沉淀一行至 `docs/friction-log.md` 后删除对应便利贴行，改完运行 `./install.sh --check`。

## 术语速查

| 术语 | 含义 |
| --- | --- |
| AGY / Codex / DSH | AGY 全程协调，Codex 主力执行或回退独立审查，DSH 负责调研与客观验收。 |
| 五小时滚动窗口 | 从查询时间往前推五小时，左端点排除，右端点包含。 |
| `dispatchId` | Orca 派单回执中的唯一标识，用于账本去重和对照执行结果。 |
| `handoff` / `Next` | 记录跨会话接手信息的文件 / 接手后的具体下一步。 |
| 打磨期 / 冻结期 | 对齐方案并查证的阶段 / 用户拍板后按契约执行的阶段。 |
| `worker_done` | Orca 执行者主动送达的完成回报，协调者据此核对终态与验收证据。 |
| `keep-open` | 保留执行者终端所用的 Orca 选项。 |

## 项目结构与文档导航

| 路径 | 内容 |
| --- | --- |
| [`bin/conflux`](bin/conflux)、[`bin/conflux.cmd`](bin/conflux.cmd)、[`install.sh`](install.sh) | Unix 和 Windows 入口、Unix 安装脚本。 |
| [`conflux.py`](conflux.py)、[`conflux_usage.py`](conflux_usage.py)、[`conflux_token_gate.py`](conflux_token_gate.py)、[`conflux_safety_monitor.py`](conflux_safety_monitor.py)、[`conflux_handoff.py`](conflux_handoff.py)、[`conflux_wait.py`](conflux_wait.py) | 派单与入口分流、用量统计、token 门禁、安全监控、交接发布核验和等待派单。 |
| [`policy.json`](policy.json)、[`examples/`](examples/) | 路由示例与客户端配置示例。 |
| [`.agents/skills/`](.agents/skills/)、[`tests/`](tests/) | 按需技能与自动化测试。 |
| [`AGENTS.md`](AGENTS.md)、[`CLAUDE.md`](CLAUDE.md)、[`GEMINI.md`](GEMINI.md) | Conflux 项目说明及 Codex、Claude Code 和 Gemini CLI 的技能入口。 |

- **契约与设计**：[CLI 契约](docs/cli-contract.md)、[设计说明](docs/design.md)、[发布清单](docs/release-checklist.md)。
- **架构决策记录（ADR）**：[Orca 管理生命周期](docs/adr/0001-orca-owns-lifecycle.md)、[轻量 CLI 与五小时配额](docs/adr/0002-thin-cli-billing-and-5h-quota.md)、[客户端写保护与回退](docs/adr/0003-client-native-guards-and-fallbacks.md)、[共用规则与按需技能](docs/adr/0004-agents-md-and-ondemand-skills.md)。
- **前置调研**：维护工作区的 `docs/research` 有五份本地资料，发布树未收录。文件为 `01-local-to-vs-orca.md`、`02-oss-benchmark.md`、`03-spike-a-orca-lifecycle.md`、`04-spike-b1-guard-and-skills.md`、`05-spike-b2-billing-otel-dsh.md`。
- **实测记录**：[协作摩擦日志](docs/friction-log.md)。

## 边界、测试与版本演进

Conflux 负责派单准入、成功回执记账、只读统计及交接文件。Orca 管理 Run、Task、Worker 和 Dispatch 的状态、恢复与资源回收。客户端与工作区权限负责实际写保护。如果直接调用 Orca 绕过 Conflux 入口，则不会经过准入检查。

在仓库根目录运行测试。原生 Windows 将 `python3` 换成 `python`。

```sh
python3 -m unittest discover -s tests -v
```

- **v0.7.1** 修复 Windows CI 测试的 UTF-8 编码与跨平台假 `orca` 适配；TUI 首启卡滞时由协调者自主止损并转派。
- **v0.7.0** 引入 AGY 五小时非缓存 token 门禁与 429 安全监控，对损坏日志头等不可用数据执行严格 fail-closed；统一极轻全程协调和权威规则，精简 Skill，以 `friction.md` 便利贴取代 `conflux evolve`，加入 80K `compact_suggested` 与入口 Python ≥3.10 自动选择。
- **v0.1.0** 发布 Alpha，提供派单准入、五小时窗口和交接命令。
- **v0.2.0** 加入默认 DSH 路由和按需自主推进技能。**v0.2.1** 收紧派单与自主推进规则，并加入五小时 AGY 协调会话 token 统计。
- **v0.3.0** 精简共用协作规则，按动作加载验收与异常处理说明。**v0.3.1** 收紧执行边界与会话交接流程。**v0.3.2** 从用户视角重写 README，修复 Windows 和不同 Python 版本下的单测问题，精简升级技能入口以及审查和止损规则。
- **v0.4.0** 支持记录冻结执行中的停机与返工，并集中审阅改进提案。
- **v0.5.0** 改善交接报错提示和文档，完善自主推进的验收门禁与返工上限，让汇报更易读，并补充防止终端首次启动卡住的规则。
- **v0.5.1** 新增仅依赖 Python 标准库的只读命令 `conflux wait`，并补充与 AGY 等原生客户端双端互通的 Skill 分流约定。
- **v0.5.2** 新增覆盖 CLI 与 Desktop 的 `conflux usage` 和 80K 告警；`conflux wait` 支持快速失败及 Claude 400/401/403 降级；安装器新增 `install.sh --check` 和 `~/.gemini/skills/` 软链接管理；统一 Codex 与 AGY 协调者约定，允许直接读取至多 3 个已知文件。
- **v0.5.3** 落盘并同步语义审查分级与熔断规则。`conflux wait` 将非整型 `api_error_status` 归一为 `unknown`，防止前置畸形 transcript 块掩盖后续有效故障，并同步 CLI 契约的未结算派单说明。`install.sh` 支持探测 `python3.14`，安装测试通过 `shutil.which` 查找 `dirname`。
- **v0.6.0** Skill 可跨仓独立使用，统一 AGY / Orca 内 Gemini 打磨流程，允许协调者轻量只读直查。上下文交接改为 120K 软提示并增加 `cache_hit_ratio`。派单前预检 `--ledger` 与锁的可写性，安装新增 `~/.claude/skills/` 目录软链。只读审查内联证据并核对审批邮件副产物。中等及以上默认按额度优先安排 AGY 审查，不足时回退独立 Codex。
- **v0.6.1** 修复 Windows CI 的 UTF-8 文本读取问题，修复 Skill 指令漂移，并增强 AGY usage 诊断。

项目采用 [MIT License](LICENSE)。
