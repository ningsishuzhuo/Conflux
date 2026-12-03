# 异常与收口

## TUI 终端首启防卡死
- 按实际派发回执判断。
   回执为 `mode: "terminal"` 的 worker（包括该模式下的 Claude、DSH）可做首启检查。
   仅确认回执为 `mode: "structured"` 的 worker 严格零 timer、零轮询。
   原生外部客户端在后台运行 `conflux wait` 时，禁止叠加 45s `schedule` timer。
- 派发后仅允许挂 1 个一次性 45s timer（`TimerCondition: any`），收到消息即取消。禁止循环轮询或重设第二个 timer。
- 触发后先运行 `orca orchestration worker-show --dispatch <id> --full --json` 核对状态，禁用 `orca terminal read --json`。完成后用 `worker-read` 查看输出。
1. `observation.agentWait` 为非空对象表示仅人能回答，立即 `gate-create` 由协调者向用户确认；获用户取消指示后执行 `worker-stop`。停止自动等待，禁止让 worker 调用 `ask`。
2. 若 terminal 模式的 Claude 在 `worker-show` 仍显示 `working` 且无进展，仅补跑一次纯文本 `orca terminal read --terminal <handle> --screen`（不带 `--json`）。
   出现 `429`、`5xx` 或 `retrying` 立即执行下节 API 重试止损。
   已确认运行且无人工等待信号时结束本轮检查，由原生消息唤醒，禁止轮询或重设 timer。
   若状态不明，当场仅复查一次 `worker-show`，仍不明即 `gate-create`，禁止继续轮询或擅自停止、重派。
3. 仅当完整回执的 `worker.state` 为 `failed` 且 `worker.lastError` 或 `worker.effects` 明确证明任务输入未提交时，确认未起跑。`worker.stage: input_accepted` 只证明输入已接收，缺活动证据或 `liveness: unverifiable` 均不足以确认未起跑。
   已确认未起跑时，禁止调用 `orca terminal send` 向其他 agent 终端输入。
   直接执行 `orca orchestration worker-stop`，确认已停止后，DSH 按 自主推进 Skill「只给 1 次机会」直转 Codex；停止未确认或非 DSH 场景执行 `gate-create`。

## API 重试止损
Claude 审查或点名咨询出现 `modelWait: retrying`（含 409/429/502/其他 5xx）、400/401/403、模型不可用、网关拒收，或首轮 `is_error: true` / `api_error` 致命错误时，立即 `worker-stop`。
   若本轮 Claude 用于 Codex 熔断救场，或替补不可用，停止并 `gate-create` 叫人。
   其余情况直接切全新独立上下文 Codex（免再追问），并在 `worker_done`/交付首行标注 `已自动降级为 Codex（原因：API 重试止损）`。

## Claude gate 与内联审查
按 自主推进 Skill 判断本次授权；需要确认时以 `gate-create` 绑定本次任务与用途。内联 DSH 摘要，标明审阅对象及其版本，禁业务/仓库 shell 与扫仓，仅放行最后的 `worker_done`，总输出 ≤ 25 行，回执摘要 ≤ 20 行。

## 打回与软伤收口
失败指纹采用稳定测试 ID 或稳定清单条目，行号仅用于定位。
   回执和打回单原样带指纹，计次直读 `worker-list` 与 `inbox` 的既有记录。
   独立审查判 `REQUEST_CHANGES` 或发现硬伤时，打回返工或按熔断条件停机，只有用户显式豁免才可放行。
   未升级的机制仍按旧硬伤指纹净减少 ≥ 1 判定收敛，允许暴露无关的下游新错。
   逻辑硬伤默认最多返工 3 次，原 Codex 最多 2 次，仍有残余且收敛时由全新独立上下文 Codex 兜底 1 次，随单携带已验证约束、未解决指纹及证据路径。
   冻结契约可显式覆盖预算。
   触及以下任一条件立即 `gate-create`：① 触及红线；② 同一指纹连续 2 次未消；③ 已修指纹复现；④ 旧指纹连续 2 轮未净减少；⑤ 用尽总返工预算仍未通过。
   先判上述熔断。同一故障机制第二次造成阻断时（例如同一状态机、取消或收尾链路、生命周期或并发共享资源），即使触发条件或指纹不同，也须在发下一轮打回单前列出该机制受影响的状态与退出路径矩阵。按故障链路辨认机制，独立的下游故障仍走原指纹规则。
   升级后，实施、DSH 初筛和独立语义审查共用第 4 行的矩阵。逐项记录预期结果及同一快照的实测证据，全部用例实测通过才判该机制收敛。矩阵仍有失败或缺少实测时，该机制继续按矩阵验收。单项指纹继续用于缺陷追踪和上述 5 条熔断，升级不增加默认 3 次总返工预算或重置计次。
   打回单固定四行：
1. 快照、Task/Dispatch ID 和本轮次数。
2. 硬伤及原样指纹、实测证据。
3. 软伤及原样指纹，独立列出，软伤不阻塞硬伤结论。
4. 可写范围、冻结复验方法和停止条件。同机制二次阻断时，本行附三方共用的状态与退出路径矩阵（可引用同一份清单）。
无硬伤但有可修软伤时自动收口一次，仅限已在 diff 内的文件；非 git 目录改前先 `cp -a` 快照，并按冻结改动文件清单限制范围。
   按原标准复验；变红时先核对无并发修改，只回退本次清理变更，恢复并复验清理前绿版本。
   发现并发修改则停机报告。
   收口一次后若仍残留或新出现软伤，直接汇总呈报用户拍板（继续精修或按现状收官），禁止静默重复打回。

## 工具异常停机
遇 `conflux`、`orca` 等外部工具报错，先核对对应 Skill 与 CLI `--help`。仍未覆盖就停机，原样报告命令与报错。禁止跨工作区翻源码或自行改外部工具。

## 外部写未决项门控
涉及 `git push`、PR/Issue（含 `Refs`/`Closes`）、发版等外部写操作，冻结草案须写死唯一默认值与执行归属。草案含未决选项且用户未明确选择时，禁止自行拍板或代跑，执行前必二次确认。已拍板动作仅在参数或目标变化时重批。

## 收尾、handoff 与 release 异常
运行时支持自动释放时，`worker_done` 后约 2 分钟释放，可用 `worker-show` 核对 `autoReleaseAt`。提前回收时显式调用 `worker-release`，保留终端时显式调用 `worker-keep-open`。不支持自动释放时，验收后手动释放一次性终端，保留工作树。 释放失败先查本次回执与终态，按 Orca 原生 release 恢复指南处理，未知时报告。按下节判断是否使用 `conflux handoff`。发布时须核验 6 行交接单，冲突保留原件，报告绝对路径与冲突内容，按约定用独立 ID 再发布。交付附绝对路径及可复制的续跑指令。

## 里程碑切新会话交接
里程碑验收通过或同一问题连续 2 次无收敛时，安排交接。达到 250K 软提示阈值时，`conflux usage` 返回 `handoff_recommended: true` 并向 stderr 输出一行提示。同一 Orca 工作区常规切会话优先用 Orca 原生交接。`conflux handoff` 按需用于里程碑长期归档、交接至 Orca 之外的环境或显式锁定未授权的 `Next` 边界。使用时发布并核验 6 行 handoff，可附 `<id>-notes.md` 并确认可读。仅在使用 `conflux handoff` 时输出可复制的新会话续跑首句：“读取已核验的 handoff（绝对路径）及随附摘要（如有），按 Next 续跑。”

## 冻结执行期进化记录
- 反复重试或等待超时等持续消耗，以 `--category friction` 记录。打磨期的此类事件仅在会话收尾且经用户明确确认后写入 `~/.local/state/conflux/evolution/`，业务仓库保持原样。
- 人工冻结并修改规则或 Skill 后，须运行 `./install.sh --check` 核验本地 Skill 链接无漂移。
- 按 dispatch 冷层执行。协调者在 gate 停机时以 `gate_block`、进入第 3 次返工（切换全新 Codex 兜底）时以 `rework` 调用 `conflux evolve record`，填写项目、运行 ID、类别、稳定目标、症状、根因和可核验证据。影响可说明时填写 `--impact`，无明确影响时留空。
- 同类同目标单次 gate 停机、跨两个项目或同项目三个不同运行，且本次影响非空时生成或更新提案。按 `conflux evolve list --status open` 审阅。
- `resolve` 仅登记结论。改写规则或 Skill 须提交变更范围与验收标准，待用户人工冻结后执行。
- 人工冻结采纳提案并改写规则或 Skill 时，须附 1 个未参与拟定规则的留出样例，优先使用真实旧失败或反例，验证改写不会误伤正常工作流。
- 参数、目标归一与提案状态详见 各子命令 `--help`。

## 冻结确认单与结案单格式
- 冻结确认单最多一屏。先用 1–2 句人话写目标，紧接着集中列出改动文件，列明审查档位，再用每项 1–2 行概述四项契约，最后列待拍板项。没有未决项时明示。长调研外置 scratch，仅留链接。
- 结案单首行用一句话说明完成事项、验收是否通过、有无遗留或降级。紧接着集中列出关键文件，每个附可点击链接和一句用途。随后简述测了什么及结果，按需附下一步或交接。长细节外置 scratch，内部 Run/Task/Dispatch ID 放末尾脚注或外置 notes。

## 只读审查与审批副产物

AGY / Claude 只读审查的 `--spec-file` 内联同一快照的 DSH 摘要与改动清单。
禁止传 `/tmp` 或工作区外证据路径。AGY 仅用原生 `read_file` 读取工作区内文件。

Task 已有正式 `worker_done` 且期间存在 `orchestration approve` 时，出现 `New messages` 或 `lost` 先核对 `inbox`。
确认 `--reason` 邮件确属该审批副产物后先 `worker-stop` 再释放，原 `APPROVE` 继续有效。
无对应审批的普通 `lost` 按真实失联处理。
