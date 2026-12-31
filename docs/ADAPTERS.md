# orch 适配器指南

相关文档：`README.md`（安装与 CLI 速查）、`docs/MAIN_AGENT.md`（MainAgent 完整手册）、`CONTRIBUTING.md`（开发与提交约定）、`SECURITY.md`（密钥与插件安全边界）。

orch 通过适配器（adapter）调用编码 agent。当前支持三层适配器，优先级从高到低：

1. **内置适配器**：`codex`、`trae`、`opencode`、`dsh`、`mock`（`kind` 与内置类绑定，无需额外插件文件；但除自动生成的 `mock` 外，仍需 `agents/<id>.toml` 配置）。
2. **generic 配置型适配器**：`kind = "generic"`，只写 TOML，不写 Python；适合任何非交互式 CLI。
3. **本地插件适配器**：`ORCH_HOME/adapters/<kind>.py`，需要写 Python，受 `ADAPTER_API_VERSION` 约束。

内置与 generic 永远优先：即使 `ORCH_HOME/adapters/codex.py` 或 `generic.py` 存在，也不会覆盖内置实现。

## 配置与命令发现

- 默认 `ORCH_HOME`：`ORCH_HOME` 环境变量 → `%LOCALAPPDATA%\orch-data`（`LOCALAPPDATA` 存在时）→ `~/.orch-data`。
- 首次运行只自动生成 `agents/mock.toml`；`examples/agents/` 目前有 `codex.toml`、`generic.toml`、`claude.toml` 与 `workbuddy.toml` 四个示例。`codex`、`generic`、`claude`（generic 示例）与 `workbuddy` 可从该目录复制到 `ORCH_HOME/agents/<id>.toml`；`trae` / `opencode` / `dsh` 是内置 `kind`，没有示例文件，需由用户按字段手工创建 `ORCH_HOME/agents/<id>.toml`（至少包含 `id`、`kind`、`command`、`enabled`、`capabilities`，可选 `env_allowlist`；`dsh` 可用 `permission_map`）。已有 `agents/*.toml` 不覆盖、不迁移。
- 命令发现（读取配置后解析，不写回配置文件）：
  1. 环境变量 `ORCH_<ID>_CMD`（id 大写，`-`/`.` 转 `_`），再看 `ORCH_<KIND>_CMD`；非空时替换 `command` 的可执行部分（list 替换第 0 项并保留其余参数；str 整体替换）。
  2. 无环境变量覆盖时，若 `command` 第 0 项是裸命令名（不含 `/`、`\`），用 `shutil.which()` 解析为完整路径；解析不到保留原名，不会变成 `config_invalid`。后续由 generic `probe`、或内置/generic 的 `task submit` 预检报 `command_not_found`（本地插件不走该预检）。

## generic 适配器

### 完整字段表

| 字段 | 必填 | 类型 | 说明 |
| --- | --- | --- | --- |
| `id` / `kind` | 是 | string | `kind` 必须为 `"generic"`；`id` 与文件名一致（`agents/<id>.toml`）。 |
| `command` | 是 | string 或非空 list[str] | 可执行文件 + 固定前缀参数；不得包含任何 `{identifier}` 形式占位符（如 `{cwd}`/`{permission}`/`{session_id}`/`{unknown}`）；固定 JSON 大括号（如 `{"a":1}`）允许。 |
| `prompt_mode` | 否 | string | 省略或 `"stdin"`（默认）；`"arg"` / `"file"` 等其他值报 `config_invalid`。prompt 只通过 stdin 传入，绝不进入 argv。 |
| `capabilities` | 是 | list[str] | 必须包含 `exec_json`；只允许 `exec_json`、`resume`、`read_only`、`workspace_write`、`full_access` 子集，未知能力报错。 |
| `args_new` | 是 | list[str]（可为 `[]`） | 首轮执行参数；占位符仅允许 `{cwd}`、`{permission}`。 |
| `args_resume` | 条件必填 | list[str] | 声明 `resume` 能力时必填，且至少一项包含 `{session_id}`；占位符允许 `{cwd}`、`{permission}`、`{session_id}`。 |
| `permission_map` | 条件必填 | table | key 仅允许 `read-only`、`workspace-write`、`full-access`；value 为非空 string 或非空 list[str]；必须与 `capabilities` 中的权限能力一一对应（缺/多均报 `config_invalid`）。 |
| `probe_args` | 否 | list[str] | 可用性探测参数，缺省 `["--version"]`；显式 `[]` 表示不执行探测，只检查可执行存在（available=true、version=null）。 |
| `output_mode` | 否 | string | `"jsonl"`（默认）\| `"json"` \| `"text"`；其他值报错。 |
| `session_id_json` | 否 | string | 点号路径（如 `"session.id"`、`"data.0.id"`），从 JSON 输出提取 session id。 |
| `final_message_json` | 否 | string | 点号路径，从 JSON 输出提取最终回答。 |
| `session_id_regex` | 否 | string | 合法正则字符串；从行/文本中用 `re.search` 提取 session id。 |
| `env_allowlist` | 否 | list[str] | 子进程额外继承的环境变量名（只写变量名，不写值）；沿用现有校验。 |
| `enabled` | 否 | bool | 默认 `true`；`false` 时不可提交任务。 |

`resume` 能力一致性：声明 `resume` 必须同时满足（1）`args_resume` 存在且含 `{session_id}`；（2）`session_id_json` 或 `session_id_regex` 至少一个非空，否则 `config_invalid`。

### 占位符规则

- 只做字面**一次**替换（不使用 `str.format`），替换进去的值不会再次被当作占位符展开。
- 未知的 `\{[A-Za-z_][A-Za-z0-9_]*\}` 占位符报 `config_invalid`（`args_new` 不允许 `{session_id}`）。
- `{cwd}` / `{session_id}` 直接替换为字符串（值可为空字符串）。
- `{permission}`：
  - 当前 argv 项**恰好**是 `{permission}`：若 `permission_map` 值为 list，则展开拼接为多个 argv 项；否则替换为字符串。
  - `{permission}` 嵌入在字符串中（如 `--mode={permission}`）：映射值必须是 string；若映射值是 list 则 `config_invalid`。
- `permission_map` 值必须是已声明权限能力的 key；`map_permissions` 返回列表副本，避免调用方修改配置。

### 输出模式与 session 提取

- `jsonl`（默认）：逐行解析 JSON；默认沿用 `AgentAdapter.parse_stream` 的 `final_message`/`session_id` 规则。设置 `final_message_json` 时，从**最后一个可解析的 JSON 对象**按点号路径取字符串作为 `final_message`；设置 `session_id_json` 时，从**第一个可解析且路径非空**的 JSON 对象取值作为 `session_id`。路径无值时若设置了 `session_id_regex`，逐行 `re.search`，取 `group(1)` 或 `group(0)`。
- `json`：把全部非空行拼成整体做 `json.loads`；`session_id_json` / `final_message_json` 按路径提取；未设置路径时 `final_message` 沿用 base 的 JSON 文本遍历规则。整体解析失败时退回 base 逐行解析（不报错），逐行解析出的 JSON 对象仍会应用 `session_id_json` / `session_id_regex` 等提取器（配置了提取器但未匹配/非法时为 `None`，不回退 base session；未配置提取器时保持合法默认解析）。
- `text`：`final_message = "\n".join(原始行).strip()`（多行整段保留，不只取最后一行）；`raw_text` 同 `final_message`；`events` 至少含 `{"event": "message", "text": final_message}`（非空时）；`session_id` 用 `session_id_regex` 对整个文本 `search`，否则为 `None`。
- 提取到的 `session_id` 必须满足 base 的 `validate_session_id`（`^[A-Za-z0-9._:-]{1,200}$`）；不合法时**忽略并置为 `None`**，不会让任务失败。
- base 适配器的 `parse_stream` 与 `extract_session_id` 会 DFS 扫描候选并跳过非法值，继续寻找后续合法值。worker 会再次校验插件返回值，非法值只写固定的 `invalid_session_id_ignored` 日志，不记录原值，并重建唯一合法 session 事件。落盘前逐行解析 JSON 并递归删除非法的字符串或非字符串 session 字段，清理嵌套事件和文本日志中的非法原值，事件与日志统一使用 UTF-8/LF。
- session id 权威性：generic 只以自身配置的 `session_id_json` / `session_id_regex`（以及未配置提取器时的合法 base 默认解析）为准；`GenericAdapter.extract_session_id()` 固定返回 `None`，**不会**从 `events` 回退提取。`parse_stream` 返回的 `events` 会清除原始 session 事件，避免未选中/非法值泄漏或冲突；合法最终 session 由 worker 写入规范 session event。非法或未匹配一律为 `None`。

### 支持边界

- 仅支持**非交互式 CLI**（启动后通过 stdin 读完 prompt、输出结果后退出）；不支持需要 TTY/交互确认的 agent。
- prompt **只能**通过 stdin 传入；`prompt_mode` 只允许 `"stdin"`，prompt 永不进入 argv。
- 输出只支持 `jsonl` / `json` / `text` 三种模式；不提供任意输出解析插件逻辑（需要时改用本地插件适配器）。
- `command` 支持字符串或 `[可执行文件, ...固定前缀参数]`；拒绝 `{identifier}` 形式占位符（`{cwd}`/`{permission}`/`{session_id}`/`{unknown}` 等）；固定 JSON 大括号（如 `{"a":1}`）允许。
- `probe_args = []` 只检查可执行文件存在（路径存在或 `shutil.which`），不执行任何子进程。

## 本地插件适配器契约

插件文件位于 `ORCH_HOME/adapters/<kind>.py`（`kind` 必须匹配 `^[A-Za-z0-9_.-]+$` 且不含 `..`）。**绝不从当前工作目录加载**：`home` 为 `None` 或空字符串时回退 `orch_home()`；`home` 解析后等于当前工作目录（如 `Path("")` / `Path(".")` / cwd）时直接拒绝加载。

插件是**可信代码**：orch 会在需要该 `kind` 时以当前用户权限直接执行插件模块顶层代码。只放你自己信任的插件，不要执行来源不明的 `adapters/*.py`。

- **懒加载**：只加载当前请求的 `kind`，不扫描/执行其他插件文件；`agent list` 只看文件是否存在，不 import 插件，也不会被未请求的坏插件影响。
- **submit 预检不适用于插件**：`task submit` 的 `command` 存在性预检只针对使用配置 `command` 的内置/generic 适配器。插件可自行实现 `build_new`/`probe` 而不消费 `command`，配置中未使用的 `command` 不会导致 probe/submit 被拒。
- 模块加载名：`orch_plugin_adapter_<safe_kind>_<sha1(path) 前 10 位>`（`importlib.util.spec_from_file_location`；`exec_module` 前注册进 `sys.modules`，加载失败时清理；因此 `@dataclass` 等依赖 `sys.modules` 的写法可用，不同路径的同名插件也不会互相冲突）。
- 必需导出：
  - `ADAPTER_API_VERSION = 1`（整数，必须等于 `orch.adapters.base.ADAPTER_API_VERSION`）。
  - `ADAPTER_CLASS`：`orch.adapters.base.AgentAdapter` 的子类。
- `kind` 一致性：适配器的 `kind`（类属性，或未定义时的实例 `config["kind"]`）必须等于请求的 `kind`，否则 `adapter_error`。
- 需要实现的方法：
  - `map_permissions(permission)`（必需，按你的 CLI 映射权限）。
  - `build_new(task, turn, prompt, cwd)`（必需，返回 `self._spec(argv, stdin=prompt)`）。
  - 可选：`build_resume(task, turn, prompt, cwd, session_id)`、`probe()`、`parse_stream(raw_lines)`、`validate_resume(task)`；未实现时沿用 `AgentAdapter` 默认行为。
- 错误包装：
  - 导入/实例化异常 → `adapter_error`（含 `SystemExit`；`KeyboardInterrupt` 不吞），消息为 `failed to load plugin adapter <kind>: <ExcType>: <脱敏消息>`。
  - `ADAPTER_API_VERSION` 缺失/非整数/不匹配 → `adapter_api_incompatible`。
  - `ADAPTER_CLASS` 非法或 `kind` 不匹配 → `adapter_error`。

最小示例：

```python
import sys

from orch.adapters.base import AgentAdapter

ADAPTER_API_VERSION = 1


class MyCliAdapter(AgentAdapter):
    kind = "mycli"

    def map_permissions(self, permission):
        return permission

    def build_new(self, task, turn, prompt, cwd):
        return self._spec([sys.executable, "-m", "mycli", "--cwd", cwd], stdin=prompt)

    def parse_stream(self, raw_lines):
        text = "\n".join(raw_lines).strip()
        return {
            "events": [{"event": "message", "text": text}],
            "session_id": None,
            "final_message": text,
            "raw_text": text,
        }


ADAPTER_CLASS = MyCliAdapter
```

同时需要在 `ORCH_HOME/agents/mycli.toml` 写对应配置（`id = "mycli"`、`kind = "mycli"`、`command = ...`、`capabilities` 等）。插件若不消费配置 `command`，该字段只需满足非空配置校验，不会被 `task submit` 预检。

## codex 示例

1. 复制示例配置：

   ```powershell
   $orchHome = if ($env:ORCH_HOME) {
     $env:ORCH_HOME
   } elseif ($env:LOCALAPPDATA) {
     Join-Path $env:LOCALAPPDATA 'orch-data'
   } else {
     Join-Path $HOME '.orch-data'
   }
   New-Item -ItemType Directory -Force "$orchHome\agents" | Out-Null
   Copy-Item examples\agents\codex.toml "$orchHome\agents\codex.toml"
   ```

   优先级与 `orch_home()` 一致：`ORCH_HOME` → `%LOCALAPPDATA%\orch-data` → `~/.orch-data`（注意：PowerShell 的 `$HOME` 是只读自动变量，不要用 `$home` 命名自定义变量）。
2. 若 `codex` 不在 PATH 中，设置 `ORCH_CODEX_CMD` 为完整可执行路径（不会改写配置文件）：

   ```powershell
   $env:ORCH_CODEX_CMD = "C:\path\to\codex.cmd"
   ```

   `examples/agents/codex.toml` 中 `env_allowlist` 只列变量名（含 `DEEPSEEK_API_KEY`、`OPENAI_API_KEY` 与代理/证书变量），不写任何值。

## Claude Code generic 示例

`examples/agents/claude.toml` 提供 Claude Code CLI 的 `generic` 适配器示例，不涉及新 `kind` 或新字段：

1. 复制为 `ORCH_HOME/agents/claude.toml`（文件名与 `id = "claude"` 一致）：

   ```powershell
   Copy-Item examples\agents\claude.toml "$orchHome\agents\claude.toml"
   ```

   其中 `$orchHome` 的解析方式与上面 codex 示例相同（`ORCH_HOME` → `%LOCALAPPDATA%\orch-data` → `~/.orch-data`）。
2. 关键字段：`kind = "generic"`、`command = "claude"`、`prompt_mode = "stdin"`、`output_mode = "json"`、`session_id_json = "session_id"`、`final_message_json = "result"`、`probe_args = ["--version"]`；`capabilities = ["exec_json", "resume", "read_only", "workspace_write", "full_access"]`。
3. 参数：
   - `args_new = ["-p", "--output-format", "json", "--permission-mode", "{permission}"]`
   - `args_resume = ["-p", "--output-format", "json", "--permission-mode", "{permission}", "--resume", "{session_id}"]`
4. 权限映射：`read-only = "plan"`、`workspace-write = "acceptEdits"`、`full-access = "bypassPermissions"`。`full-access` 对应 `bypassPermissions`，会跳过权限确认，风险高，请仅在可信环境中使用。
5. `env_allowlist` 只列变量名：`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`、`CLAUDE_CODE_OAUTH_TOKEN`、`CLAUDE_CONFIG_DIR` 与代理/证书变量，不写任何值。使用自定义网关或 OAuth 登录时，可按需追加相应变量名。
6. 已知限制与验证：
   - orch 不捆绑 Claude Code CLI 与凭据，需用户自行安装并登录/配置 Claude Code CLI。
   - `claude` 不在 `PATH` 时，设置 `ORCH_CLAUDE_CMD` 为完整可执行路径，或修改配置中的 `command`；不会改写配置文件。
   - 示例仅通过静态加载与参数展开测试，未调用真实 `claude` CLI；不同 Claude Code 版本的参数与 JSON 输出字段可能变化，接入后请先运行 `bin\orch.cmd agent probe claude --json`，再用真实小任务（`task submit` + `task wait` / `task result`，以及 `task continue` 验证续聊）确认行为。

## WorkBuddy generic 示例

`examples/agents/workbuddy.toml` 提供腾讯 WorkBuddy 底层 CodeBuddy Code CLI 的 `generic` 适配器示例。`workbuddy` 是 orch 的 agent id 和配置文件名，不是可执行文件名；底层命令是 `codebuddy` 或 `cbc`，对应 npm 包 `@tencent-ai/codebuddy-code`。

1. 安装 CodeBuddy Code CLI 并完成登录/配置由用户负责，orch 不捆绑 CLI 或凭据。复制配置：

   ```powershell
   Copy-Item examples\agents\workbuddy.toml "$orchHome\agents\workbuddy.toml"
   ```

   其中 `$orchHome` 的解析方式与上面 codex 示例相同（`ORCH_HOME` → `%LOCALAPPDATA%\orch-data` → `~/.orch-data`）。
2. 关键字段：`id = "workbuddy"`、`kind = "generic"`、`command = "codebuddy"`、`prompt_mode = "stdin"`、`probe_args = ["--version"]`、`output_mode = "json"`、`session_id_json = "session_id"`、`session_id_regex = '"session_id"\s*:\s*"([^"]+)"'`、`final_message_json = "result"`；能力为 `exec_json`、`resume`、`read_only`、`workspace_write`、`full_access`。
3. 参数：
   - `args_new = ["-p", "--output-format", "json", "{permission}"]`
   - `args_resume = ["-p", "--output-format", "json", "{permission}", "--resume", "{session_id}"]`
4. 权限映射使用整项列表展开：`read-only = ["--permission-mode", "plan"]`、`workspace-write = ["--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read"]`、`full-access = ["--permission-mode", "bypassPermissions"]`。headless `-p` 下 `acceptEdits` 不会自动放行 Bash，因此 workspace-write 额外用 `--allowedTools "Bash,Read"` 预授权。Bash 是广泛授权，不是文件沙箱，仅可信任务使用。`plan` 会委托给进入 plan 前的模式，直接以 `--permission-mode plan` 启动时基线通常为 `default`，并额外允许写当前会话的计划文件。`-p` 下未预批准的 Bash 和对非计划文件的 Edit 会被拒绝，不能把 `plan` 当作严格只读保证。`full-access`/`bypassPermissions` 会跳过绝大多数审批，`deny`/`ask` 规则仍可拦截，但危险命令的交互式确认在 `-p` 下不生效，不能依赖其兜底。风险很高，仅限可信或隔离环境使用。
5. `env_allowlist` 只列变量名：`CODEBUDDY_API_KEY`、`CODEBUDDY_AUTH_TOKEN`、`CODEBUDDY_BASE_URL`、`CODEBUDDY_CONFIG_DIR`、`CODEBUDDY_MODEL`、`CODEBUDDY_BIG_SLOW_MODEL`、`CODEBUDDY_SMALL_FAST_MODEL`、`CODEBUDDY_INTERNET_ENVIRONMENT`、`HTTP_PROXY`、`HTTPS_PROXY`、`NO_PROXY`、`ALL_PROXY`、`SSL_CERT_FILE`、`SSL_CERT_DIR`、`NODE_EXTRA_CA_CERTS`，不写任何值，也不包含 `CODEBUDDY_IS_SANDBOX`。
6. 命令覆盖与已知限制：
   - `codebuddy` 不在 `PATH` 时，设置 `ORCH_WORKBUDDY_CMD` 或修改配置中的 `command`。generic 命令发现先看 `ORCH_WORKBUDDY_CMD`，没有时回退到 `ORCH_GENERIC_CMD`；`ORCH_CODEBUDDY_CMD` 对这个 id 不生效，也不会改写配置文件。
   - orch 不调用 `codebuddy`/`cbc` 的交互终端，只通过 stdin 发送 prompt。`session_id_json` 与 `session_id_regex` 是双保险，兼容对象 JSON 和数组 JSON。示例只测试静态加载、参数展开和解析单测，尚未完成真实 CLI 登录验证。不同 CLI 版本的参数和 JSON 输出字段可能变化。
7. 验证：先运行 `bin\orch.cmd agent probe workbuddy --json`，再用真实小任务验证 JSON、`resume` 与权限，例如 `task submit` + `task wait` / `task result` 后使用 `task continue`。首次接入必须用真实小任务确认这些行为，不要把示例单测当作真实 CLI 已验证通过。

## 验证步骤

- 查看发现结果（静态，不跑子进程）：`bin\orch.cmd agent list --json`（含 `source`: `builtin` / `generic` / `plugin` / `unknown`）。
- 探测可用性：`bin\orch.cmd agent probe <agent_id> --json`；不可用时返回 `hint` 提示安装或设置 `ORCH_<ID>_CMD`。
- 冒烟：`bin\orch.cmd agent smoke <agent_id> --json`（read-only 最小任务，不创建项目/任务记录）。
- 真实任务：`bin\orch.cmd task submit --project <proj_id> --title "..." --agent <agent_id> --prompt-file prompt.md`，再 `task status` / `task result`；续聊用 `task continue`。

## 常见错误码

| 错误码 | 含义 |
| --- | --- |
| `adapter_error` | 未知 `kind`、插件导入/实例化失败、`ADAPTER_CLASS` 非 `AgentAdapter` 子类或 `kind` 不匹配。 |
| `adapter_api_incompatible` | 本地插件缺少整数 `ADAPTER_API_VERSION` 或版本与 `base.ADAPTER_API_VERSION` 不一致。 |
| `command_not_found` | builtin/generic `task submit` 预检发现配置的 `command` 可执行文件不存在（含首项为空/纯空白），或 generic `probe` 找不到 `command[0]`；本地插件不检查未使用的 `command`。 |
| `config_invalid` | agent 配置字段非法（generic schema 校验失败等）；`doctor` 的 `agent_configs` 会报告并使整体失败。 |
| `unsupported_permission` | 请求的权限不在 `permission_map` 或未声明对应能力。 |
| `session_missing` | `task continue` 需要续聊但任务没有 session id（例如 generic 未提取到合法 session id）。 |
