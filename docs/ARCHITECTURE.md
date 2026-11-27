# Architecture and release verification / 架构与发布验收

The server runs from one checkout in a dedicated Windows Python environment. Its application tools expose locally saved Illustrator documents and independently inspectable delivery files through MCP stdio. See the installation steps and isolated client profiles before connecting an editing client. [English installation](../README.md) · [中文安装](../README.zh-CN.md) · [MCP client setup](MCP_CLIENTS.md)

服务在 Windows 专用虚拟环境中从独立仓库启动。MCP stdio 接收应用工具调用。原生编辑作用于本机 Illustrator，交付文件可由独立解析和渲染程序复检。

## Execution and verification / 执行与核验

~~~mermaid
flowchart LR
    MCP["MCP stdio"] --> IR["Typed plan and print profile"]
    IR --> WAL["SQLite WAL and source revision"]
    WAL --> Host["COM / ExtendScript private copy"]
    Host --> Stage["Staged AI or PDF"]
    Stage --> Verify["Byte, print and artifact checks"]
    Verify --> Publish["Atomic publication"]
    MCP --> Proof["Read-only preflight, PDFium and supplier audit"]
    MCP --> Capability["Optional .aip capability check"]
~~~

- `ir/` validates discriminated operations and serializes them into ExtendScript ES3. Work-order profiles bind units, protected tooling, minimum bleed, stroke, resolution and spot policies to a dry run. A scene inventory gives existing-item selectors their saved revision. `scene/` handles retained queries and pagination.
- `core/plan_jobs.py` binds an `operation_key` to a canonical request, pins the source SHA-256, opens a private draft and stages one new output. `core/wal.py` records the transitions `accepted → applying → staged → verified → published`. `needs_reconcile` preserves the last known state of a possibly executed write. Reconciliation checks the recorded candidate and destination before continuing.
- `backends/batch_production.py` freezes rows and bindings, checkpoints each variant and assembles a verified ZIP with editable AI, press PDF, link/font inventories and a screen proof. `core/handoff.py` binds each relative artifact path to a size and SHA-256. The configured journal belongs to one client process group.
- `verify/` parses with pypdf, measures aligned PDFium pixels and reports PDF/X-4 structures and work-order observations separately. ICC embedding preserves the existing declaration and content stream while replacing the PDF/X output profile. Release acceptance can use the print supplier's full conformance and color validation for its own press conditions.
- `backends/reimport_cleaner.py` inspects returned PDFs for observable text and plate changes. SVG cleanup works on a new output and preserves the stylesheet, animation and bounds-based clip guards. It rechecks groups promoted by a flatten operation so duplicate user-space clips reach a fixed point in one call.

IR 用已保存版本、工单与场景清单约束编辑。WAL 用 `operation_key`、源 SHA-256、暂存物和发布回执关联一次作业。原生后端在副本上操作，文件通过核验后原子发布。PDF/X-4 结构核验、工单 DRC 和 PDFium 像素差异各自产出可检查的证据。供应商返稿审计提供文字与专色变化证据。

## Native bridge / 原生桥

Build the optional `.aip` with an authorized Illustrator 30.x SDK and the matching x64 MSVC toolchain. The repository has the original bridge source and an SDK-independent C++20 protocol test. The production binary and PiPL resource come from the deployer's SDK build. Configure `ILLUSTRATOR_NATIVE_PROFILE` with a locally verified profile. Match the host executable version, pointer width, SDK family, suite versions, evidence ID and command mask before enabling the applicable Tier 1 commands.

可选 `.aip` 由使用者取得官方 Illustrator 30.x SDK 后在 x64 MSVC 环境构建。部署前按实际 Illustrator.exe 版本、位宽、SDK 族、suite 版本、证据 ID 与命令位图核对 ABI 档案。用 `ai_native_bridge_status` 查看状态。

Tier 2 is the COM/ExtendScript compatibility path. Missing capabilities, unavailable transport before dispatch and exact-profile mismatches can use a registered compatibility operation. A sent write with an unknown outcome latches `host_state_suspect`. Inspect the private draft and ledger before restarting the affected session. Follow the build, hash-checked installation and rollback instructions for a locally reviewed plugin. [Native bridge source and instructions](../native_plugin/README.md) · [Adobe Illustrator SDK](https://developer.adobe.com/illustrator/)

派发前检测到能力缺失或 ABI 不匹配，可执行登记的 COM/ExtendScript 兼容操作。已发送的写入结果不明时，`host_state_suspect` 会阻止继续写入。恢复前核对私有草稿、账本和已发布文件。

## Evidence by phase / 分阶段证据

| Phase | Verified surface / 验证面 | Release interpretation / 证据口径 |
| --- | --- | --- |
| P0 | Illustrator 30.0.0 host experiments are archived separately by the host operator. The probe entry point covers PDF/X save options and readback, object UUID persistence, and coordinate conversions with Large Canvas. Earlier host acceptance also covered selective multi-stroke and live Round Corners edits. | Use the desktop probe's per-experiment receipt for native claims. Phase 4 discovery, fixture scores and latency use separate measurements. |
| P1 | Tests exercise strict IR, protected tooling, press DRC, real ICC embedding, PDFium pixels, handoff hashes and WAL state transitions. | File and parser verification covers the sampled structures and work orders. Adobe export behavior has its own host evidence. |
| P2–P3 | Existing suites exercise scene pagination, ES3 host fixtures, variant orchestration with 300 rows, supplier reimport and Windows named-pipe framing. Native bridge tests include profile mismatch and uncertain-write behavior with fixture replies. | Producer and SDK interactions in those suites are simulated. A deployable SDK build needs acceptance in its target Illustrator release. |
| P4 | 25 fixed work orders, paired faults and clean controls, three metamorphic relations, a raw MCP `2026-07-28` stdio subprocess, and the installed venv inventory. | The report marks 19 tasks offline, 6 simulated and 0 Illustrator-native. The four client templates have individual operator checklists. |

P0 的 Illustrator 30.0.0 桌面实测由宿主操作者单独归档，以各探针回执为准。P1 的 PDF、ICC、SVG 和 WAL 由本地实现检查。P2–P3 的 300 变体与 ABI 测试包含明确的宿主替身。P4 的 stdio 是实际启动的 Python 服务，基准中的 6 题模拟使用真实文件或账本并标出替身所在的层。

For a native rerun from the authorized Windows desktop, run `tests/p0_probes/probe_illustrator_p0.py` using the dedicated interpreter and a new temporary `--output`. `--attach-only --pdfium` uses an existing COM-visible Illustrator instance and performs a PDFium cross-check. The receipt records the observed application version and individual outcomes.

## IllustratorProBench

The fixed public corpus and its executable pass criteria are in `benchmarks/cases.py` and `benchmarks/production_cases.py`. Each work order has an ID, generated inputs, a permitted evidence boundary and a readback oracle. The five groups cover ten domains. [Benchmark entry point](../benchmarks/illustrator_pro_bench.py)

| Group / 组别 | Domains and tasks / 领域与题目 |
| --- | --- |
| Packaging / 包装印前 | Tooling and ink. P01 protected UUID/ancestor. P02 dedicated CutContour. P03 spot white. P04 independent fill/stroke overprint. P05 TAC and effective DPI correction. |
| Appearance / 外观 | Appearance and effect recipes. P06 isolated stroke edit. P07 stale revision recovery. P08 Round Corners and Offset Path. P09 Shadow, Gaussian Blur and Feather. P10 Transform, Roughen and Zig Zag. |
| Geometry / 坐标与几何 | Coordinates and vector IR. P11 offset artboards. P12 rotated envelope. P13 10× Large Canvas scale. P14 Pathfinder intersection payload. P15 grid/radial/mirror repeat IR. |
| Delivery / 交付 | PDF/X-4 and PDFium LVS, plus supplier reimport. P16 decoded real ICC. P17 cropped pixel difference. P18 returned text and plate loss. P19 manifest/hash. P20 SVG fixpoint with retained live text. |
| Production / 生产 | Batch and WAL, plus concurrency and ABI. P21 12-variant resume from checkpoint. P22 process exit between file move and ledger commit. P23 independent disk/host token conflicts. P24 ABI drift fallback. P25 uncertain write latch. |

Use the venv's absolute Python path as shown in the README. Provide a legitimate Windows `JapanColor2001Coated.icc` installation or make that filename available in the working directory. A missing profile fails the affected tasks and keeps the denominator at 25. A failed case or failed verifier challenge gives the benchmark command a nonzero exit status.

基准必须对 25 题全量计分。缺少 ICC 时，受影响题目失败且仍计入分母。4 个预设恢复场景分别验证工单修正、外观版本刷新、批任务续跑和崩溃后的发布对账。预期的安全拒绝是其他防护用例的通过条件。

### Reference run / 实测记录

The Windows AMD64 reference run started at `2026-11-27T04:03:58+00:00` (Nov 26 Pacific time) with Python 3.12.3, pypdf 6.21.4 and PDFium `159.0.8149.0@sourcebuild-toolchained`. Each latency uses local wall-clock time for the task driver and checks, with nearest-rank percentiles. The total includes setup, verifier challenges and temporary file cleanup. Parent-process CPU time excludes the crash-test child.

| Measurement / 指标 | Observed / 实测 |
| --- | --- |
| First attempt / 首次通过 | **21/25** |
| After recovery / 恢复后通过 | **25/25** |
| Wall latency across 25 tasks / P50 and P95 | **4.23 ms / 284.45 ms** |
| Wall latency for 19 offline tasks / P50 and P95 | **3.25 ms / 284.45 ms** |
| Wall latency for 6 simulated tasks / P50 and P95 | **25.01 ms / 3,603.03 ms** |
| Runner wall time and parent CPU / 墙钟及父进程 CPU | **4.799 s / 2.266 s** |
| Model API calls and tokens / 模型请求和用量 | **0 / 0** |
| Faults detected / 植入故障检出 | **14/14** |
| False positives on clean controls / 合法对照误报 | **0/5** |
| WAL integrity / WAL 持久化完整性 | **2/2** scenarios, **0/15** corrupted or missing records |

P05, P07, P21 and P22 passed after the recovery steps declared by their work orders. WAL counts are read-back job, batch and variant-checkpoint records. Both databases returned `ok` from SQLite `PRAGMA quick_check`. The benchmark captures local compute and I/O time. Currency costs are outside that measurement.

With zero observed failures in 25, the exact one-sided 95% binomial upper bound on failure probability is `1 − 0.05^(1/25) = 0.112928`. The calculation assumes independent binomial trials. The corpus is fixed coverage, so use this number to understand the sample size. The metamorphic checks independently exercise coordinate round trips under rotation and scaling, SVG byte idempotence with the same units and output directory, and deterministic IR compilation. Paired DRC, PDF/X-4, LVS and manifest faults require the specific rejection or discrepancy signal alongside accepted controls.

恢复后 25/25 对应的二项分布失败率单侧 95% 上界为 **11.29%**，计算以独立二项试验为前提。固定工单体现覆盖范围。坐标往返、SVG 字节幂等、编译确定性与 14 个故障样本提供独立证据。WAL 的统计单位是读回并核对的持久化记录。价格和人工操作时间未估算。

## Inventory and reproduction / 依赖盘点与复现

`requirements.txt` supplies the seven exact direct pins. `scripts/generate_sbom.py` reconciles them with the invoked venv, evaluates active dependency markers and extras, and emits a CycloneDX 1.6 document for all 39 distributions in the reference environment. Licenses use SPDX expressions from wheel metadata and reviewed notices for older metadata. The script checks the installed declarations and wheel license notices for AGPL and checks package names for the PyMuPDF family. The reference result was zero in both checks. [CycloneDX 1.6 JSON format](https://cyclonedx.org/docs/1.6/json/)

The MIT attribution for the vendored server and mask action remains in `vendor/illustrator/`. Each installed component keeps its own license. The inventory records Python distributions and bundled wheel notices. For example, the pywin32 wheel ships an LGPL-2.1-or-later notice for `adodbapi`, and pypdfium2 carries its own wrapper licenses and the PDFium build notices. The Adobe executable and optional SDK are obtained by the deployer. [PDFium wrapper licensing](https://pypdfium2-team.github.io/pypdfium2/readme.html#licensing)

`SBOM.json` 记录验收 venv 的全部 39 个 Python 发行包，标明直接依赖、传递依赖和仅随验收环境安装的包。程序核对精确版本、有效依赖边、SPDX 表达式与轮包许可文件。上游项目的 MIT 署名与各依赖许可分别保留，Adobe 应用、SDK 和系统 ICC 按各自发行渠道取得。

On the reference Windows build, repeat the audit and test suites with the same Python environment. The audit tool uses `packaging` 24.2 or later, and the reference manifest includes the test tooling. The commands below use a local Python 3.12.3 installation and `uv` to reproduce the package inventory in a new venv. Regenerate the SBOM when auditing a different installed environment.

~~~powershell
py -3.12 -m venv --without-pip .venv-audit
$illustratorPython = (Resolve-Path .\.venv-audit\Scripts\python.exe).Path
$illustratorPins = @((Get-Content -Raw -Encoding utf8 SBOM.json | ConvertFrom-Json).components |
    ForEach-Object { "$($_.name)==$($_.version)" })
uv pip install --python $illustratorPython @illustratorPins
& $illustratorPython -B scripts/generate_sbom.py --check
& $illustratorPython -B -m pytest -q -p no:cacheprovider
& $illustratorPython -B -m unittest discover -s tests -p 'test_*.py' -v
~~~

Use `scripts/generate_sbom.py --output SBOM.json` when you intend to record a new venv inventory. Use the Python from the matching venv for the targeted SVG incident check listed in `.verify-checklist.json`.
