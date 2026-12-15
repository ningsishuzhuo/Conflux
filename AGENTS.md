- 协调者直读 ≤6 个文件或单条只读核查（如 `git status`）；控制面命令（`conflux`、`orca orchestration`）不计入。扫仓/大批核查与全量测试首步一律经 Conflux 统一选路派 `dsh`。Plan Mode 禁连跑读仓/shell。
- 读系统或应用私有文件、外部工具源码前先问用户获许可；派单经 Conflux 统一选路（`preferences.json` 收窄），禁手拍。
- **未经用户显式许可，禁止在用户不可见处启动任何宿主内置 subagent；所有委派一律经 Conflux 统一选路派出用户可见的 worker。**

# Conflux 项目入口

- 入口：[autonomy](.agents/skills/autonomy/SKILL.md)/[dispatch](.agents/skills/dispatch/SKILL.md)；冻结后/跨聊先读 [V2](.agents/skills/autonomy/references/v2.md) 对账，禁越权。
- 三车道：L0 `conflux go`；L1 `conflux v2 quick --confirmed`；L2 `conflux v2 freeze`+`conflux v2 next`；字段查 schema，失败看 `fix=`。测试 `python3.12 -m unittest discover -s tests -v`。
