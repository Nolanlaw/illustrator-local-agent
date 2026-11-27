"""Inventory the exact Python distributions and license evidence in a local venv."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import platform
import re
import sys
import sysconfig
from pathlib import Path
from urllib.parse import quote

from packaging.licenses import canonicalize_license_expression
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


ROOT = Path(__file__).resolve().parents[1]
APPLICATION = "illustrator-local-agent"
DISALLOWED_PACKAGES = {"pymupdf", "pymupdfb", "pymupdf-b", "fitz"}
AGPL_DECLARATION = re.compile(r"\b(?:AGPL(?:v[123])?|Affero General Public License)\b", re.IGNORECASE)
AGPL_NOTICE = re.compile(r"(?im)^\s*(?:GNU AFFERO GENERAL PUBLIC LICENSE\s*$|"
                         r"SPDX-License-Identifier:\s*[^\r\n]*\bAGPL\b)")

# These versions use old, missing, or imprecise License fields. The expressions
# describe the named upstream code. Bundled wheel notices are inventoried below.
LEGACY_LICENSES = {
    ("colorama", "0.4.6"): ("BSD-3-Clause", ("LICENSE.txt",)),
    ("pypdfium2", "5.15.2"): ("Apache-2.0 OR BSD-3-Clause", ("LICENSES/Apache-2.0.txt", "LICENSES/BSD-3-Clause.txt")),
    ("pywin32", "312"): ("BSD-3-Clause", ("win32/License.txt", "com/License.txt")),
}
BUNDLE_NOTES = {
    "lxml": "LICENSES.txt lists portions copied under PSF-2.0 and other source/build notices.",
    "pypdfium2": "The expression covers the Python wrapper. PDFium and its dependencies have separate BUILD_LICENSES notices.",
    "pywin32": "The expression covers win32 and COM. Notices include adodbapi under LGPL-2.1-or-later, "
               "Python/IDLE, Scintilla and the MIT MAPI Stub Library.",
}


def property_value(name, value):
    return {"name": "illustrator:sbom:" + name, "value": value}


def read_pins(text):
    direct = {}
    for row in text.splitlines():
        line = row.partition("#")[0].strip()
        if not line:
            continue
        req = Requirement(line)
        specs = list(req.specifier)
        if req.extras or req.marker or len(specs) != 1 or specs[0].operator != "==" or "*" in specs[0].version:
            raise ValueError(f"Expected an exact direct pin: {line}")
        name = canonicalize_name(req.name)
        if name in direct or name in DISALLOWED_PACKAGES:
            raise ValueError(f"Duplicate or prohibited direct requirement: {name}")
        direct[name] = specs[0].version
    if not direct:
        raise ValueError("requirements.txt has no direct pins")
    return direct


def venv_inventory():
    if sys.prefix == sys.base_prefix:
        raise ValueError("Run this audit with the isolated venv's Python executable")
    paths = sorted({sysconfig.get_path("purelib"), sysconfig.get_path("platlib")})
    inventory = {}
    for dist in metadata.distributions(path=paths):
        name = canonicalize_name(dist.metadata["Name"])
        if name in DISALLOWED_PACKAGES or name in inventory:
            raise ValueError(f"Prohibited or duplicated venv distribution: {name}")
        inventory[name] = dist
    return inventory


def dependency_graph(inventory, roots):
    """Evaluate wheel requirements and enabled extras for this interpreter."""
    edges = {name: set() for name in inventory}
    todo = [(name, "") for name in roots]
    visited = set()
    while todo:
        name, extra = todo.pop()
        if (name, extra) in visited:
            continue
        visited.add((name, extra))
        for raw in inventory[name].requires or ():
            req = Requirement(raw)
            if req.marker and not req.marker.evaluate({"extra": extra}):
                continue
            dep = canonicalize_name(req.name)
            if dep not in inventory or not req.specifier.contains(inventory[dep].version, prereleases=True):
                raise ValueError(f"{name} requires {raw}, which the installed venv does not satisfy")
            edges[name].add(dep)
            todo.extend((dep, enabled) for enabled in ("", *sorted(req.extras)))
    return edges, {name for name, _ in visited}


def license_evidence(name, dist):
    fields = dist.metadata
    declarations = [fields.get("License-Expression"), fields.get("License"),
                    *(item for item in fields.get_all("Classifier", []) if item.startswith("License ::"))]
    if any(AGPL_DECLARATION.search(text) for text in declarations if text):
        raise ValueError(f"AGPL declaration in {name}")
    notices = {}
    for file in dist.files or ():
        relative = file.as_posix()
        if ".dist-info/licenses/" in relative:
            short = relative.split(".dist-info/licenses/", 1)[1]
            notices[short] = file
    for short, file in notices.items():
        contents = dist.locate_file(file).read_text(encoding="utf-8", errors="replace")
        if AGPL_NOTICE.search(contents):
            raise ValueError(f"AGPL notice in {name} ({short})")

    legacy = LEGACY_LICENSES.get((name, dist.version))
    if fields.get("License-Expression"):
        expression, basis = fields["License-Expression"], "METADATA License-Expression"
    elif legacy:
        expression, reviewed = legacy
        if any(notice not in notices for notice in reviewed):
            raise ValueError(f"Expected license evidence missing for {name} {dist.version}")
        basis = "Wheel notices " + ", ".join(reviewed)
    else:
        expression, basis = fields.get("License"), "METADATA License normalized to SPDX"
    if not expression:
        raise ValueError(f"Review license metadata for {name} {dist.version}")
    return canonicalize_license_expression(expression), basis, sorted(notices)


def build_sbom():
    requirements_text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    pins = read_pins(requirements_text)
    inventory = venv_inventory()
    for name, pinned in pins.items():
        observed = inventory[name].version if name in inventory else None
        if observed != pinned:
            raise ValueError(f"requirements.txt pins {name}=={pinned}, observed {observed!r}")

    runtime_graph, runtime = dependency_graph(inventory, pins)
    installed_graph, _ = dependency_graph(inventory, inventory)
    refs = {name: f"pkg:pypi/{name}@{quote(dist.version, safe='')}" for name, dist in inventory.items()}
    components = []
    for name, dist in sorted(inventory.items()):
        expression, basis, notices = license_evidence(name, dist)
        role = "direct" if name in pins else "transitive" if name in runtime else "venv-only"
        properties = [property_value("role", role), property_value("license-evidence", basis)]
        properties.extend(property_value("license-file", notice) for notice in notices)
        if name in BUNDLE_NOTES:
            properties.append(property_value("bundled-license-scope", BUNDLE_NOTES[name]))
        components.append({"type": "library", "name": dist.metadata["Name"], "version": dist.version, "purl": refs[name],
                           "bom-ref": refs[name], "scope": "required" if name in runtime else "optional",
                           "licenses": [{"expression": expression}], "properties": properties})
    return {
        "$schema": "https://cyclonedx.org/schema/bom-1.6.schema.json", "bomFormat": "CycloneDX",
        "specVersion": "1.6", "version": 1,
        "metadata": {
            "component": {"type": "application", "name": APPLICATION, "bom-ref": APPLICATION},
            "properties": [
                property_value("inventory-scope", "Python distributions in the invoked virtual environment"),
                property_value("python", platform.python_version()), property_value("platform", sys.platform),
                property_value("requirements-sha256-normalized-newlines",
                               hashlib.sha256(requirements_text.encode("utf-8")).hexdigest()),
                property_value("agpl-findings", "0"), property_value("pymupdf-family-distributions", "0"),
            ],
        },
        "components": components,
        "dependencies": [{"ref": APPLICATION, "dependsOn": [refs[name] for name in sorted(pins)]}] + [
            {"ref": refs[name], "dependsOn": [refs[dep] for dep in sorted(runtime_graph[name] | installed_graph[name])]}
            for name in sorted(inventory)
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "SBOM.json", help="SBOM path")
    parser.add_argument("--check", action="store_true", help="Compare with the target without writing")
    args = parser.parse_args()
    try:
        sbom = build_sbom()
        serialized = json.dumps(sbom, ensure_ascii=False, indent=2) + "\n"
        if args.check:
            if args.output.read_text(encoding="utf-8") != serialized:
                raise ValueError("SBOM differs from the invoked venv. Reproduce its inventory or regenerate it.")
        else:
            args.output.write_text(serialized, encoding="utf-8", newline="\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"SBOM audit failed: {error}\n")
    print(f"{'Verified' if args.check else 'Wrote'} {args.output} with {len(sbom['components'])} distributions. "
          "AGPL findings 0. PyMuPDF-family distributions 0.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
