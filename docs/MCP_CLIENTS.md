# MCP client setup / MCP 客户端接入

These examples launch a local stdio process. Use a client build that supports MCP `2026-07-28` over stdio. Replace the example root with your checkout and create one venv and one ledger directory per client. The four clients can still share one Illustrator desktop, so assign a single writer for each document or output. When changing clients during an active job, retain the originating ledger and `operation_key` so the owner can reconcile it.

以下示例在本机以 stdio 启动。使用支持 MCP `2026-07-28` stdio 的客户端版本，将示例路径换成自己的仓库，为四个客户端分别建立 venv 和账本目录。同一桌面上的 Illustrator 仍是共享宿主，同一个文档或输出由一个客户端负责写入。切换客户端时保留原作业的账本和 `operation_key`，便于对账。

~~~powershell
$illustratorRoot = 'C:/IllustratorLocalAgent'
$illustratorRepo = "$illustratorRoot/source"
foreach ($illustratorClient in 'claude', 'codex', 'antigravity', 'cursor') {
    $illustratorVenv = "$illustratorRoot/envs/$illustratorClient"
    py -3.12 -m venv $illustratorVenv
    if ($LASTEXITCODE -ne 0) { throw "Could not create $illustratorVenv" }
    & "$illustratorVenv/Scripts/python.exe" -m pip install -r "$illustratorRepo/requirements.txt"
    if ($LASTEXITCODE -ne 0) { throw "Could not install $illustratorClient" }
    New-Item -ItemType Directory -Force -Path "$illustratorRoot/state/$illustratorClient" | Out-Null
}
~~~

Set `ILLUSTRATOR_INSTALL` in the server environment if the host uses a custom install directory. For a native smoke test, start Illustrator in the same Windows desktop session and integrity level as the local client. For the protocol-only checks below, the stdio server can run without opening a document.

如使用自定义 Illustrator 安装目录，在服务环境变量中增加 `ILLUSTRATOR_INSTALL`。原生试运行应使用与客户端同一 Windows 桌面会话和完整性级别的 Illustrator。下方纯协议测试可以在未打开图稿时执行。

## Claude Code

Place this entry in the project-root `.mcp.json`. After approval, run `claude mcp list` and use `/mcp` in a fresh session to check the tool list. 将配置加入项目根目录的 `.mcp.json`，批准项目配置后在新会话中验证连接。 [Claude Code MCP documentation](https://code.claude.com/docs/en/mcp)

~~~json
{
  "mcpServers": {
    "illustrator-claude": {
      "type": "stdio",
      "command": "C:/IllustratorLocalAgent/envs/claude/Scripts/python.exe",
      "args": ["-X", "utf8", "-B", "C:/IllustratorLocalAgent/source/illustrator_mcp.py"],
      "env": {
        "ILLUSTRATOR_JOB_LEDGER": "C:/IllustratorLocalAgent/state/claude/jobs.sqlite"
      }
    }
  }
}
~~~

## Codex

Add the server to `~/.codex/config.toml` or to an approved project's `.codex/config.toml`. Start a new local session and check `codex mcp list` and `/mcp`. 将代码块合并到 Codex 配置，在新本机线程中查看服务和工具。 [Codex MCP documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

~~~toml
[mcp_servers.illustrator-codex]
command = "C:/IllustratorLocalAgent/envs/codex/Scripts/python.exe"
args = ["-X", "utf8", "-B", "C:/IllustratorLocalAgent/source/illustrator_mcp.py"]
cwd = "C:/IllustratorLocalAgent/source"

[mcp_servers.illustrator-codex.env]
ILLUSTRATOR_JOB_LEDGER = "C:/IllustratorLocalAgent/state/codex/jobs.sqlite"
~~~

## Antigravity

In Antigravity IDE use **MCP Servers → Manage MCP Servers → View raw config**. The documented workspace file is `.agents/mcp_config.json`. Reload the server and check that its tools are enabled. 在 IDE 中打开 MCP 管理页，合并配置后刷新并确认工具启用。 [Antigravity MCP documentation](https://antigravity.google/docs/mcp)

~~~json
{
  "mcpServers": {
    "illustrator-antigravity": {
      "command": "C:/IllustratorLocalAgent/envs/antigravity/Scripts/python.exe",
      "args": ["-X", "utf8", "-B", "C:/IllustratorLocalAgent/source/illustrator_mcp.py"],
      "env": {
        "ILLUSTRATOR_JOB_LEDGER": "C:/IllustratorLocalAgent/state/antigravity/jobs.sqlite"
      }
    }
  }
}
~~~

## Cursor

Place this entry in `.cursor/mcp.json` for a local project. In **Customize → MCP**, enable the server and open an Agent session to view the tool catalog. 在本机项目中配置并启用服务，再从 Agent 查看工具。 [Cursor MCP documentation](https://cursor.com/docs/mcp)

~~~json
{
  "mcpServers": {
    "illustrator-cursor": {
      "type": "stdio",
      "command": "C:/IllustratorLocalAgent/envs/cursor/Scripts/python.exe",
      "args": ["-X", "utf8", "-B", "C:/IllustratorLocalAgent/source/illustrator_mcp.py"],
      "env": {
        "ILLUSTRATOR_JOB_LEDGER": "C:/IllustratorLocalAgent/state/cursor/jobs.sqlite"
      }
    }
  }
}
~~~

## Manual checklist / 四端手测清单

Run the same checks in a fresh session of each client. The automatic Phase 4 coverage uses the pinned `mcp 2.3.0` Python host and raw stdio frames. Each UI check below is an operator smoke test.

在四个客户端分别开启新会话并勾选。Phase 4 自动测试使用固定版本的 Python MCP 服务和原始 stdio 消息。下表供安装后在各客户端复测。

| Check / 检查 | Claude Code | Codex | Antigravity | Cursor |
| --- | --- | --- | --- | --- |
| The local transport connects. 全量目录可见 31 个工具。 | ☐ | ☐ | ☐ | ☐ |
| `ai_discover_ops` returns `plan_schema`. Verify `additionalProperties: false` and the `op` discriminator inside it. | ☐ | ☐ | ☐ | ☐ |
| A `create_rect` plan passes. Add an extra property inside the plan and observe `issues[].check_id = schema`. | ☐ | ☐ | ☐ | ☐ |
| Submit process white with fill overprint to `ai_prepress_drc`. Apply the returned knockout action and retest. | ☐ | ☐ | ☐ | ☐ |
| `ai_job_status` for a new key returns `found: false`. After restarting, query an existing key against the same ledger. | ☐ | ☐ | ☐ | ☐ |
| Optional native check. Use `illustrator_status`, then save and reopen an authorized test copy through the tool workflow. | ☐ | ☐ | ☐ | ☐ |

## Wire behavior / 线路行为

The real stdio server accepted `tools/list` as the first request on a fresh connection and advertised `2026-07-28` in `server/discover`. Each modern request carries its version and capability object in `params._meta`. The catalog contains the 17 historical tools and 14 Phase 1–3 tools. The historical catalog digest is checked by `tests/test_mcp_compat.py`. [Versioning and compatibility](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)

实测的新连接可直接发 `tools/list`，`server/discover` 公告 `2026-07-28`。现代请求逐条传递版本与能力，应用账本独立于连接。总目录有 31 个工具，既有 17 个工具通过原目录摘要校验。

The strict boundary is the schema from `ai_discover_ops`. It closes the plan and each typed branch, with discriminators such as `op` and effect `name`. The SDK-generated outer `ai_plan_and_validate` tool arguments wrapper accepts and ignores unrecognized keys in the tested version. Put required validation fields inside `plan` and construct the outer tool arguments from the catalog.

严格验证发生在 `plan` 及其内部区分联合。实测 SDK 生成的 `ai_plan_and_validate` 外层参数包装会接受并忽略未知键。按目录构造外层参数，将须验证的字段放在已公布的 `plan_schema` 中。

| Observable / 可观察结果 | Recovery / 恢复动作 |
| --- | --- |
| JSON-RPC `-32602` for a missing required `_meta` capability key | Supply `io.modelcontextprotocol/protocolVersion` and `io.modelcontextprotocol/clientCapabilities` on the request. 补齐请求元数据。 |
| JSON-RPC `-32022` for an unsupported version | Read `error.data.supported` and resend with a supported modern version. 从返回列表选择版本。 |
| JSON-RPC `-32601` for `tasks/get` | Poll `ai_job_status` using the saved `operation_key`. |
| Tool `isError: true` for a bad call shape | Read the tool message. `ai_prepress_drc` expects one scene snapshot or one PDF path. |
| Dry run `passed: false` or DRC finding | Follow `issues[].location` for schema failures or `checks[].recovery_action` for print checks. |
| `REVISION_CONFLICT`, `IDEMPOTENCY_CONFLICT`, or `needs_reconcile` | Inspect the saved file, job receipt and output fingerprint. Keep the same key for an identical request and use a new key only for a new validated request. |

## Job ledger and Tasks extension / 作业账本与 Tasks 扩展

Use `operation_key` as the application's explicit handle. `ai_job_status` reads the SQLite WAL in any new server process configured for that ledger, and `ai_job_cancel` requests cancellation. An in-flight host call can remain in `awaiting_host`. Poll and inspect the receipt before deciding whether the next write is safe.

应用层句柄是 `operation_key`。使用同一账本的新 stdio 进程可以恢复查询。运行中的 Illustrator 调用可能暂留 `awaiting_host`，此时应查账本、私有草稿和已发布文件后再决定如何恢复。

The following table describes a possible adapter to the opt-in `io.modelcontextprotocol/tasks` extension. Current discovery leaves that extension unadvertised, and the stdio tests exercise the equivalent operations through the application tools. [MCP Tasks extension](https://tasks.extensions.modelcontextprotocol.io/specification/2026-07-28/tasks)

| Local state or action / 本地状态 | Extension adapter mapping / 可选适配 |
| --- | --- |
| `operation_key` and local caller scope | Persist a mapping from an opaque `taskId` to the ledger record. The server creates the task only when the request advertises the extension. |
| `accepted`, `applying`, `staged`, `verified` | `tasks/get` can report `working` with the phase and polling interval. |
| `published` and valid output fingerprint | `completed` with the final tool result. |
| `queued_cancelled` or `stopped_between_steps` | `cancelled` after the durable cancellation checkpoint. |
| `awaiting_host` or `needs_reconcile` | Continue polling while automatic reconciliation is possible. Preserve operator recovery context for uncertain outcomes. |
| `ai_job_cancel` | An adapter could route `tasks/cancel` to the ledger. `tasks/update` belongs to extension-defined input responses and has no equivalent job tool here. |
