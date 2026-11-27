# Illustrator Local Agent

[English](README.md)

这是一个在 Windows 本机运行的 Adobe Illustrator MCP 服务。可通过独立工具检查已保存的图稿、按版本执行编辑、批量生产变体和核对印前交付。兼容后端使用 Windows COM 与 ExtendScript。具备匹配验收记录的 Illustrator SDK 构建可启用更多原生外观命令。

## 独立安装

使用 64 位 Python 3.12。原生图稿编辑还需要本机已正常运行的 Adobe Illustrator。在仓库根目录打开 PowerShell，建立专用虚拟环境。

~~~powershell
py -3.12 -m venv .venv
$illustratorPython = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $illustratorPython -m pip install -r requirements.txt
~~~

客户端启动命令填写此 Python 的绝对路径，参数依次为 `-X utf8 -B C:/path/illustrator-local-agent/illustrator_mcp.py`。Illustrator 安装在自定义目录时，通过 `ILLUSTRATOR_INSTALL` 指定。Claude Code、Codex、Antigravity 与 Cursor 的配置示例使用各自的 venv 和作业账本。 [四客户端配置与手测](docs/MCP_CLIENTS.md)

## 常用工作流

- 先用 `illustrator_status` 检查应用，再用 `illustrator_open_document` 打开已授权的副本。编辑、另存和导出时传入返回的文档标识。另存后使用新标识，预览或重开文件核对结果。
- 用 `illustrator_inspect_appearance` 读取命名对象的外观栈，再将返回的 `revision` 和层号传给 `illustrator_edit_appearance`。支持编辑部分描边宽度、CMYK 颜色、显隐、不透明度及实时圆角半径。也可调用图形样式、原生数据集、不透明蒙版 Clip 与画板导出工具。
- 用 `ai_discover_ops` 获取 `VectorOpPlan` 输入结构，用 `ai_plan_and_validate` 预检。调用 `ai_apply_plan` 或 `ai_batch_produce` 时固定保存源的 SHA-256 并使用唯一 `operation_key`。写入中断后先查 `ai_job_status`，再按账本状态处理。
- 用 `ai_prepress_drc` 核对印前工单。对已声明 PDF/X-4 的导出，用 `ai_embed_pdfx_icc` 嵌入批准的 CMYK ICC，再用 `ai_verify_deliverable` 核对 PDF 与交接清单。`ai_render_diff` 测量 PDFium 像素差异。`ai_clean_svg_or_audit_reimport` 清理供应商 SVG 或检查返稿 PDF 的文字和专色变化。

前期已在 Illustrator 30.0.0 桌面会话验证逐层描边和实时圆角编辑，覆盖另存、重开和相邻图稿核对。各阶段的实机、文件与接口证据见架构文档。 [架构与证据](docs/ARCHITECTURE.md)

## 运行 IllustratorProBench

公开题集包含五组共 25 道固定工单。在 Windows 色彩配置目录或当前工作目录提供合法取得的 `JapanColor2001Coated.icc`。输入和成品均在临时目录构造，运行后自动清理。

~~~powershell
$illustratorReport = Join-Path $env:TEMP ("IllustratorProBench-" + [guid]::NewGuid().ToString("n") + ".json")
& $illustratorPython -B benchmarks/illustrator_pro_bench.py --output $illustratorReport
~~~

JSON 报告给出首次和恢复后的 `通过数 / 25`、P50/P95 实测墙钟时间、Python 进程 CPU 时间、WAL 持久化核验及植入故障结果。每题标明离线或模拟范围。Illustrator 30.0.0 桌面探针使用独立的原生证据记录。 [题集与统计口径](docs/ARCHITECTURE.md#illustratorprobench)

## 许可与原生 SDK

仓库保留上游 Illustrator MCP 与透明度蒙版动作的 MIT 声明。`SBOM.json` 记录 Phase 4 验收 venv 的精确安装版本、SPDX 表达式及轮包内的许可文件。审计结果为 0 个 AGPL 声明、0 个 PyMuPDF 系列发行包。依赖各自适用 BSD、Apache 等许可，pywin32 轮包中的 `adodbapi` 附有 LGPL 许可。 [上游署名](vendor/illustrator/) · [Python SBOM](SBOM.json)

使用从 Adobe 合法取得的专用 SDK 构建可选 `.aip`。Tier 1 只有在 ABI 与验证档案完全匹配时才启用。能力缺失或 ABI 漂移时，命令派发前进入兼容路径。遇到已发出且结果未知的写入，应核对宿主状态和私有草稿后再继续。 [SDK 构建与回滚](native_plugin/README.md)
