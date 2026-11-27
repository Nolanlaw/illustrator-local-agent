# Third-Party Notices & Compliance Boundaries

`illustrator-local-agent` is licensed under the **Apache License, Version 2.0** (see [LICENSE](LICENSE)).

## 1. Trademark & Non-Affiliation Notice

This repository is an independent local integration project. It is **not** affiliated with, endorsed by, or sponsored by **Adobe Inc.** Adobe, Adobe Illustrator, ExtendScript, and PostScript are registered trademarks or trademarks of Adobe Inc.

## 2. Adobe Illustrator C++ SDK Non-Redistribution

- Original C++20 bridge source files under `native_plugin/` are licensed under Apache-2.0.
- **No Adobe Illustrator SDK headers, libraries, PiPL tools, or compiled binaries are redistributed in this repository.**
- Building the optional `IllustratorLocalAgent.aip` native plugin requires obtaining the official Adobe Illustrator C++ SDK directly from [Adobe Developer Console](https://developer.adobe.com/console/) under Adobe's developer terms.

## 3. Vendored Upstream Components

- `vendor/illustrator/`: Retains the vendored MIT-licensed upstream Illustrator MCP helper and opacity-mask action (`kahrcitect/illustrator-mcp`, pinned commit `e32a3ee3d30c8a9bbd6c68b1da15a83dc389dc12`) with its original MIT license intact.

## 4. Runtime Dependencies & Zero-AGPL Inventory

- The complete, reproducible Windows Python dependency closure and per-wheel license notices are inventoried in [SBOM.json](SBOM.json) (CycloneDX 1.6, verified via `python -B scripts/generate_sbom.py --check`).
- **Zero AGPL / Zero PyMuPDF**: Neither `PyMuPDF` nor `fitz` is required, installed, or imported.
- Individual third-party wheels retain their upstream licenses (MIT, BSD-3-Clause, Apache-2.0, PSF-2.0, and the LGPL-2.1-or-later notice for the `adodbapi` sub-component bundled inside `pywin32`, as recorded in `SBOM.json`).
