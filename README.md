# Illustrator Local Agent

[简体中文](README.zh-CN.md)

A local Windows MCP server for Adobe Illustrator. Use its tools to inspect saved artwork, plan revision-pinned edits, produce variants, and verify print deliverables. The compatibility backend uses Windows COM and ExtendScript. An optional Illustrator SDK bridge exposes additional native appearance operations on verified builds.

## Install in a dedicated environment

Use 64-bit Python 3.12 and a working Adobe Illustrator installation for native artwork edits. From the repository root in PowerShell, create a dedicated environment.

~~~powershell
py -3.12 -m venv .venv
$illustratorPython = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $illustratorPython -m pip install -r requirements.txt
~~~

Configure the MCP client to launch the absolute Python path with the arguments `-X utf8 -B C:/path/illustrator-local-agent/illustrator_mcp.py`. Set `ILLUSTRATOR_INSTALL` when Illustrator uses a custom installation directory. The client guide has separate environment and ledger paths for Claude Code, Codex, Antigravity, and Cursor. [MCP configuration and manual checks](docs/MCP_CLIENTS.md)

## Workflows

- Start with `illustrator_status` and open an authorized copy with `illustrator_open_document`. Pass the returned document identity to edits and exports. Use the updated identity after saving and inspect a preview or reopen the saved copy.
- Inspect a named object with `illustrator_inspect_appearance`. Pass its `revision` and layer indices to `illustrator_edit_appearance` to change supported stroke widths, CMYK colors, visibility, opacity, or a live Round Corners radius. Graphic style, data set, opacity-mask clip and artboard export tools remain available.
- Discover the typed `VectorOpPlan` with `ai_discover_ops`. Dry-run edits with `ai_plan_and_validate`. Pin a saved source SHA-256 and use a unique `operation_key` with `ai_apply_plan` or `ai_batch_produce`. On an interrupted request, read `ai_job_status` before taking the next write action.
- Use `ai_prepress_drc` for work-order checks. Complete an existing PDF/X-4 export with an approved CMYK ICC using `ai_embed_pdfx_icc`, then validate the published PDF and manifest with `ai_verify_deliverable`. `ai_render_diff` measures PDFium pixel changes. `ai_clean_svg_or_audit_reimport` handles supplier SVG normalization and PDF structure comparisons.

The earlier Illustrator 30.0.0 desktop acceptance covered selective multi-stroke and live Round Corners edits, separate saved outputs, reopen, and checks on sibling artwork. Consult the evidence matrix for the API, file and application surfaces verified at each phase. [Architecture and evidence matrix](docs/ARCHITECTURE.md)

## Run IllustratorProBench

The public suite uses 25 fixed work orders across five groups. Run it on Windows with the installed `JapanColor2001Coated.icc` profile available in the Windows color directory or the working directory. The runner creates disposable input and output files in a temporary directory.

~~~powershell
$illustratorReport = Join-Path $env:TEMP ("IllustratorProBench-" + [guid]::NewGuid().ToString("n") + ".json")
& $illustratorPython -B benchmarks/illustrator_pro_bench.py --output $illustratorReport
~~~

The JSON includes passed counts out of 25, first-attempt and recovery results, local P50/P95 wall time, Python process CPU time, WAL integrity checks, and the separate fault-injection results. It labels each task's offline or simulated evidence. The Illustrator 30.0.0 desktop probes have their own evidence record. [Benchmark inputs and interpretation](docs/ARCHITECTURE.md#illustratorprobench)

## Licenses and native SDK

The vendored Illustrator MCP and opacity-mask action retain their MIT notices. `SBOM.json` records the exact installed Python distributions, SPDX expressions, and wheel notices used for the Phase 4 audit. The runtime audit found zero AGPL declarations and zero PyMuPDF-family distributions. Several packages have their own licenses, including BSD, Apache and the LGPL notice for the `adodbapi` component bundled by pywin32. [Upstream attribution](vendor/illustrator/) · [Python SBOM](SBOM.json)

Build the optional `.aip` with your own official Adobe SDK. Tier 1 requires an exact approved ABI profile. Unavailable or mismatched capabilities select the compatibility backend before dispatch. A possibly executed write requires host-state inspection before further writes. [SDK build and restore instructions](native_plugin/README.md)
