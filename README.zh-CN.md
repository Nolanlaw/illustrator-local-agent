<div align="center">

# Illustrator Local Agent

**面向生产级印前与矢量工程的 Windows Adobe Illustrator 本地 MCP 服务器** —— 包装印前 DRC、真实 PDF/X-4 CMYK ICC 嵌入、类型化 `VectorOpPlan` IR、300 变体断点续跑批产，以及可选 C++20 `.aip` 原生插件桥。

[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6?logo=windows&logoColor=white)](#快速开始)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](#快速开始)
[![MCP](https://img.shields.io/badge/MCP-2026--07--28%20%7C%202025--11--25-111111)](docs/MCP_CLIENTS.md)
[![License](https://img.shields.io/badge/License-Apache--2.0-2EA44F)](LICENSE)
[![Zero AGPL](https://img.shields.io/badge/Dependencies-Zero%20AGPL%20%2F%200%20PyMuPDF-0E8A16)](SBOM.json)
[![IllustratorProBench](https://img.shields.io/badge/IllustratorProBench-25%2F25%20恢复后全通-blue)](#公开基准与真机实测)

[**English**](README.md) · [**快速开始**](#快速开始) · [**架构与证据矩阵**](docs/ARCHITECTURE.md) · [**四端接入指南**](docs/MCP_CLIENTS.md) · [**C++20 `.aip` 原生桥**](native_plugin/README.md) · [**SBOM 账单**](SBOM.json)

</div>

---

## 为什么选择 Illustrator Local Agent？

市面上大多数桌面 Illustrator MCP 只是把裸 JavaScript 字符串通过 COM 丢给软件、祈祷原稿别写花。**Illustrator Local Agent** 把矢量编辑与印前出稿做成了**带事务日志、有机械反证器、可断电续跑**的工程流水线：

| 维度 | 普通薄 COM / 脚本包装器 | Illustrator Local Agent (`v2.0.1`) |
| --- | --- | --- |
| **印前与 PDF/X-4** | 直接调 COM 导出 PDF/X-4（Illustrator 30.0 实测**不会写入 `/DestOutputProfile` ICC**） | 包装工单级 DRC（刀线专色、白墨垫底、填充/描边独立叠印、出血）+ **真本机 CMYK ICC 嵌入**（`JapanColor2001Coated.icc` / `CoatedFOGRA39.icc`）并通过 `check_pdfx` 验真 |
| **编辑与事务安全** | 拼裸 ExtendScript；原位修改易损坏原稿；异常中断丢状态 | 类型化 **`VectorOpPlan v1` IR → ES3 编译器**（Windows `cscript.exe` 验真）、源文件 SHA-256 + 双令牌会话锁、SQLite WAL 日志、暂存→验真→发布 |
| **大规模批产与清理** | 大稿件全量读 DOM 超时；供应商 SVG 残留冗余裁剪组 | **1,002 节点确定性分页场景图**、**300 变体可取消/崩溃续跑批产引擎**、不动点幂等 **SVG / 供应商 PDF 清理器**、PDFium 像素 **LVS 对比** |
| **原生 SDK 天花板** | 受限于 ExtendScript 盲区（如第三方实时效果字典） | 可选 **C++20 `.aip` 原生插件**，走加固 Windows Named Pipe（`0x0012019B` Logon-SID DACL + SEH `host_state_suspect` 熔断）——**已在真机 Illustrator `30.0.0.123` 实测达成 Tier 1** |
| **依赖与许可合规** | 常见强绑 AGPL `PyMuPDF`（`fitz`） | **零 AGPL / 零 `PyMuPDF`**（`pypdf` + `pypdfium2` + `lxml` + `Pillow`），附可复现 CycloneDX 1.6 [SBOM.json](SBOM.json) |

---

## 分层架构

```mermaid
flowchart LR
    Client["MCP 客户端<br/>Claude Code · Cursor · Antigravity · Codex"] -->|"Stdio (MCP 2026-07-28 / 2025-11-25)"| Server["illustrator_mcp.py<br/>31 个强类型工具"]
    Server --> Guard["核心安全层<br/>WAL 作业日志 · 双令牌会话锁 · 大画布坐标换算"]
    Guard --> Engines["领域引擎<br/>VectorOpPlan IR/ES3 · 印前 DRC 与 ICC<br/>场景图分页 · 300 变体批产 · SVG 清理"]
    Engines -->|"Tier 1（能力档案严格匹配）"| Native["可选 C++20 .aip 原生插件<br/>Windows Named Pipe + SEH 熔断保护"]
    Engines -->|"Tier 2（兼容回退通道）"| COM["Windows COM / ExtendScript<br/>Adobe Illustrator 30.x"]
    Native --> Verifier["机械反证器<br/>PDF/X-4 ICC 结构审计 · 视觉 LVS 像素差<br/>交接清单 SHA-256 核验"]
    COM --> Verifier
```

---

## 核心能力矩阵（31 个 MCP 工具）

| 专业场景 | 核心能力 | 入口工具 |
| --- | --- | --- |
| **包装与印前 DRC** | 检查出血、Trim/MediaBox、专色分版（`CutContour`、`White Ink`）、填充/描边独立叠印，并向 PDF/X-4 补嵌真实本机 CMYK ICC 配置文件。 | `ai_prepress_drc`, `ai_embed_pdfx_icc`, `ai_verify_deliverable`, `illustrator_print_preflight` |
| **类型化 IR 与外观精修** | 查询 `VectorOpPlan v1` 契约、干跑校验、编译 ES3；按 `revision` 锁精细修改多描边外观堆栈与实时圆角，或按设计令牌批量换色。 | `ai_discover_ops`, `ai_plan_and_validate`, `ai_apply_plan`, `illustrator_inspect_appearance`, `illustrator_edit_appearance`, `ai_recolor_from_tokens` |
| **场景图与 300 变体批产** | 对千级节点矢量稿做稳定游标分页；结合 CSV/数据集批量出图（支持中途取消、崩溃续跑与内存看门狗）；多格式画板/资产导出。 | `ai_query_scene`, `ai_batch_produce`, `ai_job_status`, `ai_job_cancel`, `illustrator_create_datasets`, `illustrator_export_artboards` |
| **供应商文件清理与 LVS** | 对供应商 SVG 执行不动点幂等清理（折叠无属性组与重复裁剪组同时保留样式/动画），对比重导入 PDF 结构与 PDFium 像素差异。 | `ai_clean_svg_or_audit_reimport`, `ai_render_diff`, `illustrator_export_preview` |
| **可选 C++20 `.aip` 桥** | 查询实机 `.aip` ABI 能力档案、Suite 版本与熔断状态，未匹配或未安装时自动回退至 COM 通道。 | `ai_native_bridge_status` |

<details>
<summary><strong>展开查看全部 31 个已注册 MCP 工具</strong></summary>

- **向后兼容基础工具（17 个，完整保留 v0.1.0 工具目录哈希）**：`illustrator_status`, `illustrator_document_info`, `illustrator_create_document`, `illustrator_open_document`, `illustrator_run_jsx`, `illustrator_save_document`, `illustrator_export_preview`, `illustrator_print_preflight`, `illustrator_export_artboards`, `illustrator_create_datasets`, `illustrator_list_graphic_styles`, `illustrator_apply_graphic_style`, `illustrator_add_round_corners_effect`, `illustrator_inspect_appearance`, `illustrator_edit_appearance`, `illustrator_set_opacity_mask_clip`, `illustrator_close_document`
- **v2.0 深度引擎与验真工具（14 个）**：`ai_discover_ops`, `ai_plan_and_validate`, `ai_apply_plan`, `ai_prepress_drc`, `ai_verify_deliverable`, `ai_embed_pdfx_icc`, `ai_render_diff`, `ai_job_status`, `ai_job_cancel`, `ai_query_scene`, `ai_batch_produce`, `ai_clean_svg_or_audit_reimport`, `ai_recolor_from_tokens`, `ai_native_bridge_status`

</details>

---

## 快速开始

### 1. 在独立 Python 3.12（64 位）环境中安装

```powershell
git clone https://github.com/Nolanlaw/illustrator-local-agent.git
cd illustrator-local-agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 接入你的 MCP 客户端

将以下配置粘贴到 Claude Code（`.mcp.json`）、Cursor（`~/.cursor/mcp.json`）或 Antigravity（`~/.gemini/config/mcp_config.json`），将路径替换为你的绝对路径（Codex TOML 与联调核对表见 [docs/MCP_CLIENTS.md](docs/MCP_CLIENTS.md)）：

```json
{
  "mcpServers": {
    "illustrator-local": {
      "command": "C:/path/to/illustrator-local-agent/.venv/Scripts/python.exe",
      "args": [
        "-X", "utf8", "-B",
        "C:/path/to/illustrator-local-agent/illustrator_mcp.py"
      ],
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

> **可选环境变量**：
> - `ILLUSTRATOR_INSTALL`：当本机 Illustrator 不在默认安装目录时指定路径；
> - `ILLUSTRATOR_NATIVE_PROFILE`：启用可选 `.aip` 原生插件时，指向经审核的 Tier 1 ABI 能力档案 JSON 绝对路径。

---

## 试试这样对你的 Agent 说

- *“检查 `packaging_box.ai` 的包装印前规范：核对 `CutContour` 专色刀线叠印和 3 mm 出血，给导出的 PDF/X-4 补嵌 `JapanColor2001Coated.icc` 并输出交付验真报告。”*
- *“用 `ai_clean_svg_or_audit_reimport` 清理供应商发来的 `supplier_logo.svg`，去掉多余嵌套裁剪组并做一次 PDFium 像素 LVS 对比确认画面零偏移。”*
- *“按 `skus.csv` 用 `ai_batch_produce` 批量生成 50 个多语言包装标签变体，带可断点续跑的 `operation_key`，并核对所有产物的 SHA-256 交接清单。”*

---

## 公开基准与真机实测

`IllustratorProBench` 包含 **25 道固定专业工单**（5 大分组）与 **19 项校验器抗作弊挑战**（14 项植入故障 + 5 项合法对照）：

| 验证接触面 | 实测结果 | 口径与说明 |
| --- | --- | --- |
| **IllustratorProBench（25 题）** | 首次 **`21/25`** · 恢复后 **`25/25`**（`100%`） | 含 4 项显式故障恢复场景（工单修正、外观版本刷新、批任务续跑、崩溃发布对账）；P50 `2.17 ms` / P95 `209.65 ms`；19 离线 + 6 模拟 |
| **校验器抗作弊挑战** | **`14/14`** 故障检出 · **`0/5`** 误报 | 覆盖伪造 ICC 标签/通道数、出血缩进裁切框、篡改交接清单 SHA-256、重复 Schema 键 |
| **WAL 事务完整性** | **`2/2`** 场景（`15/15` 持久记录完好） | 崩溃恢复演练中零损坏、零丢失记录 |
| **全量自动化回归** | **`78/78`** `pytest`（`154` 子测）· **`78/78`** `unittest` | 含 SVG 嵌套裁剪不动点幂等回归（`.verify-checklist.json`）与真实 stdio 协议验收 |
| **真机宿主验收（`Illustrator.exe 30.0.0.123`）** | **`.aip` Tier 1 `verified_profile_match`** + P0 COM 探针 | 实机加载 `AIAppContextSuite v10`、`AIArtStyleSuite v8`、`AIArtStyleParserSuite v9`，经 `0x0012019B` Logon-SID 管道握手通过；大画布 `ScaleFactor=10.0` 旋转误差 `< 3e-6 pt` |

<details>
<summary><strong>复现 ProBench、全量测试与 SBOM 核验</strong></summary>

```powershell
$py = '.\.venv\Scripts\python.exe'
$report = Join-Path $env:TEMP ("IllustratorProBench-" + [guid]::NewGuid().ToString("n") + ".json")
& $py -B benchmarks/illustrator_pro_bench.py --output $report
& $py -B scripts/generate_sbom.py --check
& $py -B -m pytest -q -p no:cacheprovider
& $py -B -m unittest discover -s tests -p "test_*.py" -v
```

</details>

<details>
<summary><strong>进阶：自行编译并安装 C++20 <code>IllustratorLocalAgent.aip</code> 原生插件</strong></summary>

需要 **Windows x64 MSVC（VS 2022 生成工具）**、**CMake 3.24+** 以及你自行从 [Adobe Developer Console](https://developer.adobe.com/console/) 获取的官方 **Adobe Illustrator 30.x C++ SDK**（本仓库不包含也不分发任何 Adobe SDK 文件）。

```powershell
cmake -S native_plugin -B build-aip -G Ninja -DCMAKE_BUILD_TYPE=Release `
  -DILLUSTRATOR_BUILD_AIP=ON `
  -DILLUSTRATOR_SDK_ROOT="C:/sdk/Adobe Illustrator 2026 SDK"
cmake --build build-aip
ctest --test-dir build-aip --output-on-failure
```

随后可使用 `native_plugin/scripts/install_aip.ps1` 按 SHA-256 原子安装与回滚；完整二进制协议与能力档案说明见 [native_plugin/README.md](native_plugin/README.md)。

</details>

---

## 开源协议与合规声明

- **仓库协议**：采用 **[Apache License 2.0](LICENSE)**（详见 [NOTICE](NOTICE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
- **零 AGPL / 零 `PyMuPDF`**：由 CycloneDX 1.6 [SBOM.json](SBOM.json) 精确记录（39 个发行包、0 条 AGPL 声明、0 个 PyMuPDF 族依赖）；`vendor/illustrator/` 保留上游 MIT 许可声明。
- **商标免责**：本项目为独立第三方本地工具，与 Adobe Inc. 无隶属、赞助或官方背书关系。

---

> **同系列独立仓库** *(三个仓库 100% 物理与依赖隔离，无共享运行时、无跨仓导入)*：
> [`acrobat-local-agent`](https://github.com/Nolanlaw/acrobat-local-agent)（Adobe Acrobat 与取证级 PDF MCP）· [`wps-local-agent`](https://github.com/Nolanlaw/wps-local-agent)（零 AGPL 净室 WPS Writer/ET/WPP/OFD MCP）
