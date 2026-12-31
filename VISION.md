# orch — 产品边界（VISION）

> 一页以内。只写长期不变的目标、边界和验收原则，不写实现细节，不记录踩坑流水账。

## 目标

- 做 Windows 优先的本地多智能体控制层：统一登记项目，以异步任务方式调度已有编码 agent，保留任务产物、diff、续聊、并行 group 集成结果与 Advisor 决策记录。
- 为已有编码 agent 提供隔离的本地执行环境：git 独立 worktree、folder 只读快照、只读 fail-closed 校验、清理与 retention。
- 提供可配置、可扩展且边界清晰的接入层：内置适配器、`generic` 配置型适配器与受版本约束的本地插件适配器。
- 提供对 MainAgent 友好的规则入口（README 推荐豆包工作、`AGENTS.md` 精简规则、`docs/MAIN_AGENT.md` 完整手册、`prompts/mainagent-bootstrap.md` 可粘贴启用）。
- 随 orch 发布独立的 `orch-flow` 配套 CLI，提供 precheck、review、显式 dispatch 与受控 land 工作流，不改变 orch 核心调度边界。
- 保持解压即用、仅标准库运行、数据与用户现有 agent 配置隔离。

## 非目标

- 不做 GUI、常驻 daemon、跨平台进程层（v0.1 首发仅支持 Windows）。
- 不做自动合并主分支、自动 push、自动冲突解决、自动修复或模型训练。
- `orch-flow` 不自动改派显式指定的 agent；`land` 默认 dry-run，显式 `--apply` 只做本地 ff-only 合并，永不 push。
- 不替代已有编码 agent，不接管其登录、更新、全局配置或凭据。
- 不修改其他工程、系统/用户 `PATH`、计划任务或启动项。
- 不发布到 PyPI；发布形态为源码仓库与 Windows 发布 ZIP。

## 长期不变的边界（禁区）

- 不自动合并主分支，不自动 push；group 集成冲突与 verify 失败必须保留现场并由人工处理。
- 不存密钥、token 或账户信息；不把密钥写入 prompt、仓库、日志或导出文件；不读取或回显真实 API Key。
- 不修改真实 agent 的全局配置；适配器只通过命令行参数与子进程环境工作。
- 不提交运行数据、缓存、临时快照、一次性脚本或本机私有配置。
- 原始数据和历史版本只读，不覆盖；需要更新时新建版本目录或新产物。
- 未经批准，不做与当前任务无关的重构，不修改禁止路径或冻结文件。
- 任何功能、CLI 命令/参数、配置项、错误码、权限/隔离/清理/保留边界或禁止行为变化，必须同步更新 `README.md` 及受影响的 `VISION.md`、`AGENTS.md`、`CONTRIBUTING.md`、`SECURITY.md`、`docs/ADAPTERS.md`、`CHANGELOG.md`；未同步文档不算完成。
- 发布包只按显式白名单构建，必须排除运行数据、缓存、密钥与私有路径，并能通过干净安装验证。
- 仓库关键产品边界必须由 `tests/test_repo_guards.py` 与 CI 自动检查；核心层不得绑定具体内置 agent 名称或直接导入具体适配器模块。

## 验收北极星

- 真实入口 E2E 通过：通过 `bin\orch.cmd` 验证真实 CLI 流程，而不是只调用内部函数。
- 全量确定性门禁通过：lint、行数/禁止路径检查、unittest 与 E2E 均通过，不放宽测试或门禁。
- 发布改动通过构建与干净安装验证，临时环境不污染真实用户目录。
- 独立审查通过；改动范围能用 `git diff` 看清并回滚；文档同步项与代码行为一致。
