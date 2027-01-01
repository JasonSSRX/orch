# 贡献指南

感谢你愿意改进 orch。提交改动前，请先阅读 `README.md`、`VISION.md` 与 `AGENTS.md`，并确保改动符合产品的长期边界。任务 prompt 使用 [`prompts/task-context-packet.md`](prompts/task-context-packet.md) 投递上下文，复述关键硬约束和验收命令。

## 环境准备

- Windows 10/11
- Python 3.11+
- Git（在 `PATH` 中可用）
- PowerShell 7（`pwsh`，用于运行开发、门禁与发布验证脚本）

orch 仅使用 Python 标准库，不需要 `pip install` 即可运行：

```powershell
bin\orch.cmd --version
bin\orch.cmd doctor
```

## 本地门禁

提交前运行快速检查：

```powershell
pwsh -NoProfile -File scripts/check.ps1 -ChangedOnly -SkipTests -SkipE2E
```

合并前必须通过全量检查（lint + unittest + E2E，期望 `GATE PASSED`）：

```powershell
pwsh -NoProfile -File scripts/check.ps1
```

实现轮只运行任务相关的定向测试和快速检查。最终全量门禁由验收方在最终 tree 运行一次。同一 tree 复用已有完整门禁结果，tree 发生变化后旧结果失效。

MainAgent 统一回收长期记忆，子 Agent 只读并回传候选。预算耗尽或无效重复时停下报告。`CLAUDE.md` 保持指针用途，WorkBuddy、OpenCode、DSH、Trae 的专用指针先验证再添加。

仓库默认测试入口已按回退口径切回 `python -m unittest discover -s tests -v`。并行 runner `python scripts/run_tests_parallel.py` 保留为可选工具（默认 6 个 worker，`--workers N` 接受 1–8，失败不自动重试），但在时序抖动解决前不再作为默认入口。若重新启用，时间抖动先串行复跑失败 ID 作诊断，串行通过就把该 ID 加入独占清单；独占后仍抖动，或 runner 出现漏测、重复、错误退出码、孤儿进程或卡死，立即回退到 `python -m unittest discover -s tests -v`，不再尝试第二轮并行。

如果改动涉及发布脚本、打包文件、入口或安装行为，还需运行：

```powershell
pwsh -NoProfile -File scripts/build_release.ps1 -OutDir <预览目录>
pwsh -NoProfile -File scripts/verify_install.ps1 -Package <预览目录>\orch-v0.2.7-win64.zip
```

发布构建先输出到预览目录，不要覆盖 `dist` 中已有的正式发布产物；正式发布才写入 `dist`。

- 不要修改 `scripts/check.ps1` 来放宽门禁。
- 不要删除、跳过或弱化失败测试；不要为了让测试通过而修改断言。
- `*.py` 单文件不超过 500 行。
- 不提交 `orch-data/`、`state.db`、`runs/`、`worktrees/`、`dist/`、缓存、日志或 `.env*`。
- 仓库边界由 `tests/test_repo_guards.py` 自动检查（核心层不绑定具体内置 agent、禁止自动 push、版本/文档/链接/发布白名单等），随 `scripts/check.ps1` 执行。

## 提交与 PR 约定

- 保持改动小而聚焦；一个提交只解决一个明确问题，不顺手做无关重构。
- 提交信息使用清晰的前缀与祈使句，例如 `docs: ...`、`fix: ...`、`test: ...`。
- PR 描述请写清：问题/目标、实现要点、明确不做的内容、测试与验证证据、文档同步项。
- 行为变化必须附带测试或 E2E 证据；发布相关变化附带构建/安装验证结果。
- CI 在 `windows-latest` 上覆盖 Python 3.11 / 3.12 / 3.13；本地请至少在当前 Python 版本跑通全量 `scripts/check.ps1`。
- 推送 `v*` tag 时 `.github/workflows/release.yml` 会自动发布：校验 tag 与 `orch/__init__.py` 的 `__version__` 一致（例如 `0.2.7` ↔ `v0.2.7`），运行全量 `scripts/check.ps1`，构建并验证 `orch-v<ver>-win64.zip`，再创建或更新 GitHub Release 附件（`orch-v<ver>-win64.zip` + `SHA256SUMS`）；发布前请确保 tag 与代码版本一致。

## 文档同步

以下变化必须在同一 PR 同步更新对应文档：

- 功能、CLI 命令/参数、配置项、错误码、权限/隔离/清理/保留边界：`README.md`
- 适配器字段、generic/插件契约或适配器错误码：`docs/ADAPTERS.md`
- 产品目标、非目标或长期禁区：`VISION.md`
- 开发流程、门禁或协作规则：`AGENTS.md`、`CONTRIBUTING.md`
- MainAgent 入口/手册/bootstrap/CLAUDE 指针：`README.md`、`AGENTS.md`、`docs/MAIN_AGENT.md`、`prompts/mainagent-bootstrap.md`、`CLAUDE.md`（如有必要）
- 仓库守卫规则/适配器核心边界：`AGENTS.md`、`CONTRIBUTING.md`、`tests/test_repo_guards.py`
- 安全支持范围或漏洞报告方式：`SECURITY.md`
- 用户可见版本变更：`CHANGELOG.md`

`tests/test_repo_guards.py` 会自动检查上述文档同步与仓库边界；未同步文档的改动不能合并。

## 测试与新增适配器

- 单元测试位于 `tests/`，使用 `unittest`，用例按职责分文件；真实入口端到端测试为 `e2e/run_e2e.py`，公共常量与辅助函数位于 `e2e/e2e_support.py`。
- `orch_flow/` 配套工具测试使用 `tests/test_orch_flow_*.py` 与 `tests/orch_flow_support.py`，真实入口 E2E 为 `e2e/orch_flow_e2e.py`，行为文档为 `docs/ORCH_FLOW.md`。
- 测试必须使用临时 `ORCH_HOME`、临时 `LOCALAPPDATA` 与临时 git 仓库，不触碰真实项目、真实用户目录或真实外部 agent。
- 测试只可使用假密钥值验证脱敏；不要读取或回显真实 API Key。
- 新增内置或 `generic` 适配器时，补齐字段校验、输出解析、权限映射与错误处理测试。
- 新增本地插件适配器时，遵循 `ADAPTER_API_VERSION = 1` 与 `ADAPTER_CLASS` 契约，并确保只从 `ORCH_HOME/adapters/` 按需加载。
- 完整适配器字段、占位符规则、输出模式、插件示例与错误码见 [`docs/ADAPTERS.md`](docs/ADAPTERS.md)。

## 安全与隐私

- 不要在代码、测试、文档、日志或 Issue 中提交密钥、token、账户信息、私有邮箱或本机私有路径。
- 不要为了让适配器工作而修改真实 agent 的全局配置；适配器只应通过命令行参数与子进程环境工作。
- 本地插件属于可信代码，评审时重点检查其来源、导入行为、环境变量读取与子进程调用。
- 发现安全问题时，请按 [`SECURITY.md`](SECURITY.md) 的方式私下联系维护者，不要在公开 Issue 中披露漏洞细节或密钥。
