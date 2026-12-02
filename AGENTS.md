- 协调者仅直读 ≤6 个已知文件或执行单条轻量只读核查（如 `git status`）。
- 扫仓、联网、大批核查、长输出和全量测试首步一律派 DSH。Plan Mode 禁止借只读调查名义连跑多轮读仓或 shell。

# Conflux 项目入口

- 自主推进读 [conflux-autonomy](.agents/skills/autonomy/SKILL.md)。
- 派单与交接读 [conflux-dispatch](.agents/skills/dispatch/SKILL.md)。
- 本机使用 `python3.12 -m unittest discover -s tests -v`。
