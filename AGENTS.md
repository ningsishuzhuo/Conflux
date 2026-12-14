- 协调者仅直读 ≤6 个已知文件或执行单条轻量只读核查（如 `git status`）；控制面命令（`conflux`、`orca orchestration`）不计入。扫仓、联网、大批核查、长输出和全量测试首步一律经 Conflux 统一选路派 `dsh`（或合格低风险只读执行者）。Plan Mode 禁止借只读调查名义连跑多轮读仓或 shell。
- 跨出当前仓库读取系统或应用私有文件、外部工具源码前必须先问用户并获许可。
- 派单必经 Conflux 统一选路，禁止手拍绕过本地 `preferences.json`。
- **未经用户显式许可，禁止在用户不可见处启动任何宿主内置 subagent（无论轻重模型）；所有委派一律经 Conflux 统一选路派出用户可见的 worker。**

# Conflux 项目入口

- 自主推进读 [conflux-autonomy](.agents/skills/autonomy/SKILL.md)。
- 派单与交接读 [conflux-dispatch](.agents/skills/dispatch/SKILL.md)。
- 本机使用 `python3.12 -m unittest discover -s tests -v`。
- 冻结后或跨聊接续先读 [V2](.agents/skills/autonomy/references/v2.md)，核对任务、在途锁与会话授权；无合格候选时暂停该步骤，禁止越权替代。
- 冻结派单统一用 `conflux v2 dispatch` 自动选路，进度用 Orca task-update 与 `conflux v2 progress` 对话表格。
