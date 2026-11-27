<div align="center">

# Illustrator Local Agent

**Production-grade Windows MCP server for Adobe Illustrator** — prepress DRC, real PDF/X-4 ICC embedding, typed `VectorOpPlan` IR, 300-variant resumable batch production, and an optional C++20 `.aip` native bridge.

[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6?logo=windows&logoColor=white)](#quickstart)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](#quickstart)
[![MCP](https://img.shields.io/badge/MCP-2026--07--28%20%7C%202025--11--25-111111)](docs/MCP_CLIENTS.md)
[![License](https://img.shields.io/badge/License-Apache--2.0-2EA44F)](LICENSE)
[![Zero AGPL](https://img.shields.io/badge/Dependencies-Zero%20AGPL%20%2F%200%20PyMuPDF-0E8A16)](SBOM.json)
[![IllustratorProBench](https://img.shields.io/badge/IllustratorProBench-25%2F25%20Post--Recovery-blue)](#benchmark--live-evidence)

[**简体中文**](README.zh-CN.md) · [**Quickstart**](#quickstart) · [**Architecture**](docs/ARCHITECTURE.md) · [**MCP Clients**](docs/MCP_CLIENTS.md) · [**C++20 `.aip` Bridge**](native_plugin/README.md) · [**SBOM**](SBOM.json)

</div>

---

## Why Illustrator Local Agent?

Most desktop Illustrator MCP servers are thin wrappers that send unvalidated JavaScript strings over COM and hope the document survives. **Illustrator Local Agent** treats vector production as a transactional, mechanically verified pipeline:

| Dimension | Typical Thin COM / JSX Wrappers | Illustrator Local Agent (`v2.0.1`) |
| --- | --- | --- |
| **Prepress & PDF/X-4** | Exports PDF/X-4 via COM (which **omits** `/DestOutputProfile` ICC on Illustrator 30.0) | Packaging job-ticket DRC (spot die-lines, overprint, white underbase, bleed) + **real local CMYK ICC embedding** (`JapanColor2001Coated.icc` / `CoatedFOGRA39.icc`) verified by `check_pdfx` |
| **Editing Safety** | Raw ExtendScript strings; mutates active file in place; loses context on crash | Typed **`VectorOpPlan v1` IR → ES3 compiler** (verified in Windows `cscript.exe`), source SHA-256 + dual-token session guard, SQLite WAL ledger, Stage → Verify → Publish |
| **Scale & Reimports** | Single-shot DOM dumps time out on large artwork; supplier SVGs leave clipped trash | **1,002-node paginated scene graph**, **300-variant crash/cancel/resume batch producer**, fixed-point idempotent **SVG & supplier-PDF cleaner**, PDFium pixel **LVS diff** |
| **Native SDK Ceiling** | Stuck behind ExtendScript blind spots (opaque third-party live effects) | Optional **C++20 `.aip` native plugin** over hardened Windows Named Pipe (`0x0012019B` Logon-SID DACL, SEH `host_state_suspect` latch) — **verified live at Tier 1 on Illustrator `30.0.0.123`** |
| **License Hygiene** | Frequently pulls AGPL `PyMuPDF` (`fitz`) | **Zero AGPL / Zero `PyMuPDF`** (`pypdf` + `pypdfium2` + `lxml` + `Pillow`), audited by reproducible CycloneDX 1.6 [SBOM.json](SBOM.json) |

---

## Architecture

```mermaid
flowchart LR
    Client["MCP Client<br/>Claude Code · Cursor · Antigravity · Codex"] -->|"Stdio (MCP 2026-07-28 / 2025-11-25)"| Server["illustrator_mcp.py<br/>31 Typed Tools"]
    Server --> Guard["Core Safety Layer<br/>WAL · Dual-Token Session · Coords/Large-Canvas"]
    Guard --> Engines["Domain Engines<br/>VectorOpPlan IR/ES3 · Prepress DRC & ICC<br/>Scene Graph · 300-Variant Batch · SVG Cleaner"]
    Engines -->|"Tier 1 (Verified ABI Profile)"| Native["Optional C++20 .aip Plugin<br/>Windows Named Pipe + SEH Fault Latch"]
    Engines -->|"Tier 2 (Compatibility Fallback)"| COM["Windows COM / ExtendScript<br/>Adobe Illustrator 30.x"]
    Native --> Verifier["Mechanical Verifiers<br/>PDF/X-4 ICC Audit · Visual LVS Diff<br/>Handoff Manifest SHA-256"]
    COM --> Verifier
```

---

## Core Capabilities (31 MCP Tools)

| Workflow | What You Can Do | Key Tools |
| --- | --- | --- |
| **Prepress & Packaging DRC** | Audit bleed, trim/media boxes, spot ink separations (`CutContour`, `White Ink`), independent fill/stroke overprint flags, and embed real CMYK ICC profiles into PDF/X-4 deliverables. | `ai_prepress_drc`, `ai_embed_pdfx_icc`, `ai_verify_deliverable`, `illustrator_print_preflight` |
| **Typed Vector IR & Appearance** | Discover schemas, dry-run `VectorOpPlan v1` edits, compile strict ES3, inspect/edit multi-stroke appearance stacks & live Round Corners with revision pinning, and recolor from design tokens. | `ai_discover_ops`, `ai_plan_and_validate`, `ai_apply_plan`, `illustrator_inspect_appearance`, `illustrator_edit_appearance`, `ai_recolor_from_tokens` |
| **Scale, Batch & Scene Graph** | Paginate 1,000+ node artwork deterministically, generate up to 300+ CSV/dataset variants with crash/cancel/resume WAL checkpoints, and isolate artboards/assets. | `ai_query_scene`, `ai_batch_produce`, `ai_job_status`, `ai_job_cancel`, `illustrator_create_datasets`, `illustrator_export_artboards` |
| **Supplier Cleanup & Visual LVS** | Normalize messy supplier SVGs to a fixed-point idempotent tree, audit reimported PDFs, and run PDFium-rendered pixel diff checks before sign-off. | `ai_clean_svg_or_audit_reimport`, `ai_render_diff`, `illustrator_export_preview` |
| **Optional Native C++ `.aip` Bridge** | Inspect paint stacks & dispatch native `AIArtStyleParserSuite` operations via a verified Tier-1 ABI profile with automatic Tier-2 COM fallback. | `ai_native_bridge_status` |

<details>
<summary><strong>View all 31 registered MCP tools</strong></summary>

- **Legacy-Compatible Core (17 tools — original v0.1.0 schema hashes preserved):** `illustrator_status`, `illustrator_document_info`, `illustrator_create_document`, `illustrator_open_document`, `illustrator_run_jsx`, `illustrator_save_document`, `illustrator_export_preview`, `illustrator_print_preflight`, `illustrator_export_artboards`, `illustrator_create_datasets`, `illustrator_list_graphic_styles`, `illustrator_apply_graphic_style`, `illustrator_add_round_corners_effect`, `illustrator_inspect_appearance`, `illustrator_edit_appearance`, `illustrator_set_opacity_mask_clip`, `illustrator_close_document`
- **v2.0 Deep Engine & Verification Tools (14 tools):** `ai_discover_ops`, `ai_plan_and_validate`, `ai_apply_plan`, `ai_prepress_drc`, `ai_verify_deliverable`, `ai_embed_pdfx_icc`, `ai_render_diff`, `ai_job_status`, `ai_job_cancel`, `ai_query_scene`, `ai_batch_produce`, `ai_clean_svg_or_audit_reimport`, `ai_recolor_from_tokens`, `ai_native_bridge_status`

</details>

---

## Quickstart

### 1. Install in a dedicated Python 3.12 (x64) environment

```powershell
git clone https://github.com/Nolanlaw/illustrator-local-agent.git
cd illustrator-local-agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. Add to your MCP client

Drop this into Claude Code (`.mcp.json`), Cursor (`~/.cursor/mcp.json`), or Antigravity (`~/.gemini/config/mcp_config.json`) — replace `C:/path/to/illustrator-local-agent` with your absolute checkout path (see [docs/MCP_CLIENTS.md](docs/MCP_CLIENTS.md) for Codex TOML and verification checklists):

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

> **Optional environment variables:**
> - `ILLUSTRATOR_INSTALL`: custom Adobe Illustrator installation directory if not under the default `Program Files`.
> - `ILLUSTRATOR_NATIVE_PROFILE`: absolute path to your verified Tier-1 ABI profile JSON when using the optional `.aip` native plugin.

---

## Try Asking Your Agent

- *"Inspect `packaging_box.ai`, run prepress DRC to verify the `CutContour` spot stroke overprint and 3 mm bleed, embed `JapanColor2001Coated.icc` into the exported PDF/X-4, and verify the deliverable."*
- *"Clean `supplier_logo.svg` to collapse redundant clip groups without losing styles, then run a pixel LVS diff against the original."*
- *"Generate 50 localized SKU label variants from `skus.csv` using `ai_batch_produce` with a resumable `operation_key` and verify every output digest."*

---

## Benchmark & Live Evidence

`IllustratorProBench` runs **25 fixed professional work orders** across 5 groups plus **19 adversarial verifier challenges** (14 injected faults + 5 clean controls):

| Verification Surface | Observed Result | Scope & Notes |
| --- | --- | --- |
| **IllustratorProBench (25 tasks)** | First-attempt **`21/25`** · After recovery **`25/25`** (`100%`) | 4 explicit recovery scenarios (ticket repair, appearance revision refresh, batch resume, crash publish reconciliation); P50 `2.17 ms` / P95 `209.65 ms`; `19` offline + `6` simulated |
| **Verifier Anti-Cheating Challenges** | **`14/14`** faults caught · **`0/5`** false positives | Malformed ICC tags/channels, bleed inside trim, tampered SHA-256 handoff manifests, duplicate schema keys |
| **WAL Integrity** | **`2/2`** scenarios (`15/15` persisted records intact) | Zero corrupt or missing journal records under simulated crash recovery |
| **Automated Test Suites** | **`78/78`** `pytest` (`154` subtests) · **`78/78`** `unittest` | Includes fixed-point SVG idempotence regression (`.verify-checklist.json`) and real stdio MCP checks |
| **Live Desktop Host (`Illustrator.exe 30.0.0.123`)** | **Tier 1 `.aip` `verified_profile_match`** + P0 COM probes | Acquired `AIAppContextSuite v10`, `AIArtStyleSuite v8`, `AIArtStyleParserSuite v9` live over Windows Named Pipe (`0x0012019B` Logon-SID DACL); Large Canvas `ScaleFactor=10.0` rotation error `< 3e-6 pt` |

<details>
<summary><strong>Reproduce ProBench, Tests & SBOM Audit</strong></summary>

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
<summary><strong>Optional: Build & Install the C++20 <code>IllustratorLocalAgent.aip</code> Native Plugin</strong></summary>

Requires **Windows x64 MSVC (VS 2022 Build Tools)**, **CMake 3.24+**, and the official **Adobe Illustrator 30.x C++ SDK** obtained directly from [Adobe Developer Console](https://developer.adobe.com/console/) (no Adobe SDK files are bundled in this repo).

```powershell
cmake -S native_plugin -B build-aip -G Ninja -DCMAKE_BUILD_TYPE=Release `
  -DILLUSTRATOR_BUILD_AIP=ON `
  -DILLUSTRATOR_SDK_ROOT="C:/sdk/Adobe Illustrator 2026 SDK"
cmake --build build-aip
ctest --test-dir build-aip --output-on-failure
```

Install atomically with SHA-256 verification using `native_plugin/scripts/install_aip.ps1`. Full protocol, SEH fault latching, and profile instructions live in [native_plugin/README.md](native_plugin/README.md).

</details>

---

## License & Compliance

- **Repository License**: Licensed under the **[Apache License, Version 2.0](LICENSE)** (see [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
- **Zero AGPL / Zero `PyMuPDF`**: Audited via CycloneDX 1.6 [SBOM.json](SBOM.json) (`39` runtime distributions, `0` AGPL declarations, `0` PyMuPDF-family packages). Vendored MIT helpers under `vendor/illustrator/` retain their upstream MIT notices.
- **Disclaimer**: Independent project — not affiliated with, endorsed by, or sponsored by Adobe Inc.

---

> **Related Independent Projects** *(100% separate repositories with zero shared runtime or cross-repo imports)*:
> [`acrobat-local-agent`](https://github.com/Nolanlaw/acrobat-local-agent) (Adobe Acrobat & forensic PDF MCP) · [`wps-local-agent`](https://github.com/Nolanlaw/wps-local-agent) (Zero-AGPL WPS Office Writer/ET/WPP/OFD MCP)
