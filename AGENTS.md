- 协调者仅做 1 条轻量只读核查（如 `git status`），超过 1 条即委派（硬上限），禁止拆轮规避。仅统计业务仓读取与 shell 核查，控制面命令（`conflux`、`orca orchestration`）不计入。
- 跨出当前仓库读取系统或应用私有文件、外部工具源码前必须先问用户并获许可。
- 派单必经 Conflux 统一选路，禁止手拍绕过本地 `preferences.json`。
- 仅未冻结时，扫仓、联网、大批核查、长输出和全量测试按委托净收益、双向增量成本、缓存复用、风险、工具与时限委派合格只读执行者，不以减少派单为目标，避免为省派单硬扛应委派的核查；与第 1 条“超过 1 条核查必须委派（硬上限）”互补，前者管限内取舍，后者管越限硬停。Plan Mode 禁止借只读调查名义连跑多轮读仓或 shell。

# Conflux 项目入口

- 自主推进读 [conflux-autonomy](.agents/skills/autonomy/SKILL.md)。
- 派单与交接读 [conflux-dispatch](.agents/skills/dispatch/SKILL.md)。
- 本机使用 `python3.12 -m unittest discover -s tests -v`。
- 冻结后或跨聊接续先读 [V2](.agents/skills/autonomy/references/v2.md)，核对任务、在途锁与会话授权；无合格候选时暂停该步骤，禁止越权替代。
- 冻结派单统一用 `conflux v2 dispatch` 自动选路，进度用 Orca task-update 与 `conflux v2 progress` 对话表格。
