"""Task-scoped wrapper around the pinned MIT Illustrator MCP implementation."""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Literal

import pythoncom
import win32com.client
import win32con
from mcp.server import MCPServer
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PillowImage
from pydantic import BaseModel, ConfigDict, Field, model_validator
from illustrator_appearance import inspect_appearance, patch_appearance

from backends.batch_production import BatchRequest, batch_report, produce_native_variant, run_batch, submit_batch
from backends.design_tokens import recolor_changes
from backends.native_pipe import HostStateSuspect, NativeBridge, NativeProfile, WindowsPipeTransport
from backends.recipes import BLEND_ENVELOPE_ACTIONS, PATHFINDER_ACTIONS
from backends.reimport_cleaner import audit_pdf_reimport, clean_svg
from core.batch_jobs import BatchLedger
from core.handoff import read_handoff
from core.plan_jobs import CALLER_SCOPE, apply_plan_job, job_report
from core.session import DiskToken, RevisionConflictError
from core.wal import JobLedger
from ir.schema import VectorOpPlan
from ir.validator import validate_plan
from profiles.loader import PROFILE_IDS, load_profile
from scene.graph import RetainedScenes, SceneSelector
from verify.pdfx_checker import check_pdfx
from verify.pdfx_icc import embed_output_intent_icc
from verify.prepress_drc import check_pdf, check_scene
from verify.visual_lvs import compare_pdf_pages

ROOT = Path(__file__).resolve().parent
INSTALL = Path(os.environ.get("ILLUSTRATOR_INSTALL", "C:/Program Files/Adobe/Adobe Illustrator 2026"))
EXECUTABLE = INSTALL / "Support Files/Contents/Windows/Illustrator.exe"
TYPELIB = INSTALL / "Plug-ins/Extensions/ScriptingSupport.aip"
LOCK = threading.RLock()
LOCAL = threading.local()
SCENES = RetainedScenes()
NATIVE_BRIDGE = NativeBridge(WindowsPipeTransport(expected_process=EXECUTABLE))
READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
spec = importlib.util.spec_from_file_location("illustrator_upstream", ROOT / "vendor/illustrator/illustrator_mcp.py")
upstream = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(upstream)
ORIGINAL_RUN = upstream._run


def application_clsid() -> str:
    library = pythoncom.LoadTypeLib(str(TYPELIB))
    for index in range(library.GetTypeInfoCount()):
        info = library.GetTypeInfo(index)
        attributes = info.GetTypeAttr()
        if attributes.typekind == pythoncom.TKIND_COCLASS and info.GetDocumentation(-1)[0] == "Application":
            return str(attributes.iid)
    raise ToolError("Illustrator's installed type library has no Application class")


def launch_illustrator() -> None:
    """Start the interactive application from Explorer's desktop session."""
    # A stdio host may kill its whole Windows job when the tool session ends.
    # Keep the user's Illustrator window in Explorer's normal app lifecycle.
    windows = win32com.client.Dispatch("Shell.Application").Windows()
    hwnd = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    try:
        desktop = windows.FindWindowSW(0, 0, 8, hwnd, 1)  # SWC_DESKTOP, SWFO_NEEDDISPATCH
        desktop.Document.Application.ShellExecute(str(EXECUTABLE), "", str(EXECUTABLE.parent), "open", win32con.SW_SHOWNORMAL)
    except (AttributeError, pythoncom.com_error) as error:
        raise ToolError(f"Windows could not start Illustrator through Explorer: {error}") from error


def connect(launch: bool = True):
    clsid = application_clsid()
    try:
        app = win32com.client.GetActiveObject(clsid)
        app._FlagAsMethod("DoJavaScript")
        return app
    except pythoncom.com_error:
        if not launch:
            return None
    if not EXECUTABLE.is_file():
        raise ToolError("Illustrator executable not found: " + str(EXECUTABLE))
    launch_illustrator()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            app = win32com.client.GetActiveObject(clsid)
            app._FlagAsMethod("DoJavaScript")
            # The automation object can appear before the scripting engine is
            # ready to open a document after a cold launch.
            if str(app.DoJavaScript("app.version")):
                return app
        except pythoncom.com_error:
            pass
        time.sleep(0.2)
    raise ToolError("Illustrator did not become available. Inspect its startup window before repeating the operation.")


@contextmanager
def apartment():
    with LOCK:
        pythoncom.CoInitialize()
        try:
            yield
        except pythoncom.com_error as error:
            raise ToolError(f"Illustrator COM failed (HRESULT {error.hresult}): {error}") from error
        finally:
            pythoncom.CoUninitialize()


def run(code: str) -> str:
    with apartment():
        NATIVE_BRIDGE.assert_safe()
        target = getattr(LOCAL, "document", None)
        if target is not None:
            target = str(Path(target)) if Path(target).is_absolute() else target
            quoted = json.dumps(target, ensure_ascii=True)
            code = r"""
(function(){
var wanted = TARGET, matches = [], d;
for (var i=0;i<app.documents.length;i++) {
 d=app.documents[i];
 var full=''; try { full=d.fullName.fsName; } catch(e) {}
 if (d.name===wanted || full.toLowerCase()===wanted.toLowerCase()) matches.push(d);
}
if(matches.length!==1) throw Error('Expected exactly one document matching '+wanted+'; found '+matches.length);
matches[0].activate();
})()
""".replace("TARGET", quoted) + ";\n" + code
        result = ORIGINAL_RUN(code)
        if result.startswith("ERROR:"):
            raise ToolError(result)
        return result


@contextmanager
def target(document: str):
    if not document:
        raise ToolError("Supply the document's returned name or full saved path")
    previous = getattr(LOCAL, "document", None)
    LOCAL.document = document
    try:
        yield
    finally:
        LOCAL.document = previous


upstream._app = connect
upstream._run = run
mcp = MCPServer(
    "illustrator-local",
    instructions=(
        "Drive the local Illustrator through Windows COM and ExtendScript, without changing COM registration. "
        "Start with illustrator_status. Create/open returns a document name; save returns a new identity. "
        "Pass that exact name or full path on every editing/export call. "
        "Use named layers and editable text; save .ai and call illustrator_export_preview to inspect. "
        "Use illustrator_export_artboards for artboards or isolated named assets. "
        "For CSV templates, create native data sets and export variants from a private saved copy. "
        "List and apply existing graphic styles, or set Clip on known opacity-mask objects, then preview before saving. "
        "ExtendScript is ES3, not browser JavaScript. Units are points; new_document uses millimetres and y is negative below the top. "
        "run_jsx is a general scripting tool with file access; use it only within the authorized task. "
        "Do not repeat a timed-out write before inspecting the document and output."
    ),
)


@mcp.tool(annotations=READ)
def illustrator_status() -> dict:
    """Read installed Illustrator type-library and running application status; never launch."""
    with apartment():
        app = connect(launch=False)
        return {"installed": EXECUTABLE.is_file(), "type_library": str(TYPELIB), "application_clsid": application_clsid(), "running": app is not None, "version": str(app.Version) if app is not None else None, "document_count": int(app.Documents.Count) if app is not None else None}


@mcp.tool(annotations=READ)
def illustrator_document_info() -> str:
    """Inspect all open documents and the active document's editable structure."""
    return upstream.get_document_info()


@mcp.tool(annotations=WRITE)
def illustrator_create_document(width_mm: float = 210, height_mm: float = 297, color_mode: str = "RGB", name: str = "") -> str:
    """Create an editable Illustrator document; return its name for subsequent calls."""
    if not 0 < width_mm <= 5000 or not 0 < height_mm <= 5000 or color_mode not in ("RGB", "CMYK"):
        raise ToolError("Use positive dimensions up to 5000 mm and RGB or CMYK")
    return upstream.new_document(width_mm, height_mm, color_mode, name)


@mcp.tool(annotations=WRITE)
def illustrator_open_document(path: str) -> str:
    """Open an explicit local .ai/.pdf/.svg/.eps document and return its name."""
    file = Path(path)
    if not file.is_absolute() or not file.is_file():
        raise ToolError("Use an existing absolute document path")
    return upstream.open_document(str(file))


@mcp.tool(annotations={**WRITE, "destructiveHint": True})
def illustrator_run_jsx(document: str, code: str) -> str:
    """Execute task-authorized ExtendScript against an explicitly selected document."""
    with target(document):
        return run(code)


@mcp.tool(annotations=WRITE)
def illustrator_save_document(document: str, path: str, format: str = "ai", overwrite: bool = False) -> dict:
    """Save AI/PDF/SVG and return output_path plus the current document identity.

    Illustrator 2026 can change the document identity even after SVG export.
    Use the returned document field for the next operation.
    """
    file = Path(path)
    if not file.is_absolute() or format not in ("ai", "pdf", "svg") or file.suffix.lower() != "." + format:
        raise ToolError("Use an absolute path matching format ai, pdf or svg")
    if file.exists() and not overwrite:
        raise ToolError("Output exists; choose a new path or explicitly authorize overwrite")
    file.parent.mkdir(parents=True, exist_ok=True)
    bodies = {
        "ai": "var o=new IllustratorSaveOptions();o.pdfCompatible=true;d.saveAs(f,o);",
        "pdf": "var o=new PDFSaveOptions();o.preserveEditability=true;d.saveAs(f,o);",
        "svg": "var o=new ExportOptionsSVG();o.embedRasterImages=true;o.fontType=SVGFontType.OUTLINEFONT;d.exportFile(f,ExportType.SVG,o);",
    }
    with target(document):
        result = json.loads(run("(function(){var d=app.activeDocument;var f=new File(" + upstream._jsx_path(str(file)) + ");" + bodies[format] + "return {output_path:f.fsName,document:d.fullName.fsName,name:d.name};})()"))
    if not file.is_file() or file.stat().st_size == 0:
        raise ToolError("Illustrator did not create the requested output")
    return result


@mcp.tool(annotations=READ)
def illustrator_export_preview(document: str, artboard_index: int = -1, max_size_px: int = 1200) -> Image | str:
    """Render the selected document artboard as a PNG image for visual checking."""
    if max_size_px < 100 or max_size_px > 4096 or artboard_index < -1:
        raise ToolError("Use max_size_px 100..4096 and artboard_index -1 or greater")
    with target(document):
        return upstream.export_preview(artboard_index, max_size_px)


class ArtboardFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artboard_index: int | None = Field(default=None, ge=0, strict=True, description="Zero-based artboard index")
    asset_items: list[str] | None = Field(default=None, min_length=1, description="Unique named objects collected as one isolated asset")
    file_name: str = Field(description="New basename ending in .png, .jpg, .svg, .pdf, or .eps")
    scale_percent: float | None = Field(default=None, gt=0, le=400, allow_inf_nan=False)
    width_px: int | None = Field(default=None, ge=1, le=16384, strict=True)
    dataset: str | None = Field(default=None, min_length=1, description="Native data set in a saved AI copy")
    fit_item: str | None = Field(default=None, min_length=1, description="Fit the board to a uniquely named object's visible bounds")
    padding_pt: float = Field(default=0, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_export(self):
        suffix = Path(self.file_name).suffix.lower()
        if (self.artboard_index is None) == (self.asset_items is None):
            raise ValueError("Choose exactly one artboard_index or asset_items")
        if self.asset_items is not None:
            if suffix in {".pdf", ".eps"} or self.fit_item:
                raise ValueError("Isolated asset export supports PNG, JPEG and SVG; use an artboard for PDF, EPS or fit_item")
            if any(not name for name in self.asset_items) or len(set(self.asset_items)) != len(self.asset_items):
                raise ValueError("asset_items must be unique nonempty object names")
        if suffix not in {".png", ".jpg", ".jpeg", ".svg", ".pdf", ".eps"}:
            raise ValueError("Use PNG, JPEG, SVG, PDF or EPS")
        if self.scale_percent is not None and self.width_px is not None:
            raise ValueError("Supply either scale_percent or width_px; omitting both uses 100%")
        if suffix not in {".png", ".jpg", ".jpeg"} and (self.scale_percent is not None or self.width_px is not None):
            raise ValueError("Pixel sizes and raster scales apply to PNG and JPEG")
        if self.padding_pt and not self.fit_item:
            raise ValueError("Set fit_item when specifying padding_pt")
        return self


class ArtboardExportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: str
    output_dir: str = Field(description="Existing absolute output directory")
    exports: list[ArtboardFile] = Field(min_length=1, max_length=100)
    transparent: bool = True


NAMED_ITEM_JS = """
function uniqueNamed(items, name) {
    var found = null;
    for (var i=0;i<items.length;i++) if (items[i].name === name) {
        if (found) throw Error('More than one object named ' + name);
        found = items[i];
    }
    if (!found) throw Error('Object not found: ' + name);
    return found;
}
function findArtwork(doc, names) {
    var items = [];
    for (var i=0;i<names.length;i++) {
        var item = uniqueNamed(doc.pageItems, names[i]);
        if (item.locked || item.hidden) throw Error('Artwork is hidden or locked: '+item.name);
        items.push(item);
    }
    return items;
}
"""


@mcp.tool(annotations=READ)
def illustrator_print_preflight(document: str) -> dict:
    """Read artwork links, live text, document color space and installed PDF presets."""
    with target(document):
        return json.loads(run(r"""
(function() {
    var d = app.activeDocument, links = [], missing = 0, presets = app.PDFPresetsList, i;
    for (i=0;i<d.placedItems.length;i++) {
        var item = d.placedItems[i], path = null, exists = false;
        try { path = item.file.fsName; exists = item.file.exists; } catch(e) {}
        links.push({name:item.name, path:path, available:exists});
        if (!exists) missing++;
    }
    return {document:d.name, color_space:d.documentColorSpace === DocumentColorSpace.CMYK ? 'CMYK' : 'RGB',
            artboards:d.artboards.length, live_text_frames:d.textFrames.length, linked_files:links,
            missing_links:missing,
            pdf_presets:presets};
})()
"""))


ARTBOARD_SCRIPT = r"""
(function(cfg) {
    var src = app.activeDocument, d = src, copy = null, jobs = cfg.jobs, names = [];
    try {
        if (cfg.copy) { copy = app.open(new File(cfg.copy)); d = copy; }
        var boards = d.artboards, i, job, o, kind;
        for (i=0;i<jobs.length;i++) {
            job = jobs[i];
            if (job.index !== null && job.index >= boards.length)
                throw Error('Artboard index outside 0..' + (boards.length-1) + ': ' + job.index);
            if (job.dataset !== null) uniqueNamed(d.dataSets, job.dataset);
            if (job.fit !== null) uniqueNamed(d.pageItems, job.fit);
            if (job.assets !== null)
                for (var j=0;j<job.assets.length;j++) uniqueNamed(d.pageItems, job.assets[j]);
        }
        var selection = new ExportForScreensItemToExport();
        selection.document = false;
        for (i=0;i<jobs.length;i++) {
            job = jobs[i];
            var board = job.index === null ? null : boards[job.index];
            var rect = board === null ? null : board.artboardRect;
            names.push(board === null ? null : board.name);
            if (job.dataset !== null) { uniqueNamed(d.dataSets, job.dataset).display(); redraw(); }
            if (job.fit !== null) {
                var b = uniqueNamed(d.pageItems, job.fit).visibleBounds, p = job.padding;
                board.artboardRect = [b[0]-p, b[1]+p, b[2]+p, b[3]-p];
            }
            var asset = null;
            try {
                if (job.format === 'eps') {
                    o = new EPSSaveOptions();
                    o.saveMultipleArtboards = true;
                    o.artboardRange = String(job.index + 1);
                    o.embedAllFonts = true;
                    d.saveAs(new File(job.folder + '/export.eps'), o);
                } else {
                    if (job.format === 'png') {
                        o = new ExportForScreensOptionsPNG24();
                        o.transparency = cfg.transparent;
                        kind = ExportForScreensType.SE_PNG24;
                    } else if (job.format === 'jpg') {
                        o = new ExportForScreensOptionsJPEG();
                        kind = ExportForScreensType.SE_JPEG100;
                    } else if (job.format === 'svg') {
                        o = new ExportForScreensOptionsWebOptimizedSVG();
                        kind = ExportForScreensType.SE_SVG;
                    } else {
                        o = new ExportForScreensPDFOptions();
                        kind = ExportForScreensType.SE_PDF;
                    }
                    if (job.format === 'png' || job.format === 'jpg') {
                        o.scaleType = job.width !== null ? ExportForScreensScaleType.SCALEBYWIDTH : ExportForScreensScaleType.SCALEBYFACTOR;
                        o.scaleTypeValue = job.width !== null ? job.width : job.scale;
                    }
                    selection.artboards = board === null ? '' : String(job.index + 1);
                    if (job.assets !== null) {
                        d.selection = null;
                        for (var n=0;n<job.assets.length;n++) {
                            var selected = uniqueNamed(d.pageItems, job.assets[n]);
                            if (selected.hidden || selected.locked)
                                throw Error('Asset item is hidden or locked: ' + selected.name);
                            selected.selected = true;
                            if (!selected.selected) throw Error('Could not select asset item: ' + selected.name);
                        }
                        asset = d.assets.addFromSelection();
                        selection.assets = [asset.assetID];
                    } else selection.assets = [];
                    d.exportForScreens(new Folder(job.folder), kind, o, selection);
                }
            } finally {
                if (asset !== null) d.assets.remove(asset.assetID);
                if (job.fit !== null) board.artboardRect = rect;
            }
        }
        var identity = src.name;
        try { identity = src.fullName.fsName; } catch (e) {}
        return {document: identity, artboard_names: names};
    } finally {
        if (copy !== null) copy.close(SaveOptions.DONOTSAVECHANGES);
        src.activate();
    }
})(CONFIG)
"""


def export_details(path: Path, item: ArtboardFile) -> dict:
    suffix = path.suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg"}:
        with path.open("rb") as handle:
            head = handle.read(8192)
        postscript = head.startswith(b"%!PS-Adobe")
        if suffix == ".eps" and head.startswith(b"\xc5\xd0\xd3\xc6"):
            offset = int.from_bytes(head[4:8], "little")
            length = int.from_bytes(head[8:12], "little")
            if offset >= 30 and length >= 10 and offset + length <= path.stat().st_size:
                with path.open("rb") as handle:
                    handle.seek(offset)
                    postscript = handle.read(10) == b"%!PS-Adobe"
        valid = (
            (suffix == ".svg" and b"<svg" in head)
            or (suffix == ".pdf" and head.startswith(b"%PDF-"))
            or (suffix == ".eps" and postscript)
        )
        if not valid:
            raise ToolError(f"Invalid {suffix} output for {item.file_name}")
        return {}
    try:
        with PillowImage.open(path, formats=["PNG" if suffix == ".png" else "JPEG"]) as image:
            width, height = image.size
            image.verify()
    except (OSError, SyntaxError, PillowImage.DecompressionBombError) as error:
        raise ToolError(f"Illustrator did not produce a readable image for {item.file_name}: {error}") from error
    if item.width_px is not None and width != item.width_px:
        raise ToolError(f"Illustrator returned width {width} for {item.file_name}; expected {item.width_px}")
    size_request = ({"requested_width_px": item.width_px} if item.width_px is not None
                    else {"scale_percent": item.scale_percent or 100})
    return {"width_px": width, "height_px": height, **size_request}


@mcp.tool(annotations=WRITE)
def illustrator_export_artboards(params: ArtboardExportInput) -> dict:
    """Export named PNG/JPEG/SVG/PDF/EPS artboards or isolated PNG/JPEG/SVG assets.

    Ordinary screen exports use the live document. EPS, data-set selection and
    object-based exports use a saved, open AI copy. PNG and JPEG accept exact
    pixel widths.
    """
    directory = Path(params.output_dir)
    if not directory.is_absolute() or not directory.is_dir():
        raise ToolError("Use an existing absolute output directory")
    directory = directory.resolve()
    destinations, names = [], set()
    for item in params.exports:
        name = item.file_name
        if not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+\.(png|jpe?g|svg|pdf|eps)', name, re.IGNORECASE) or Path(name).is_reserved():
            raise ToolError("Use a valid output basename: " + name)
        destination = directory / name
        key = name.casefold()
        if key in names or destination.exists() or destination.is_symlink():
            raise ToolError("Output already exists or repeats: " + str(destination))
        names.add(key)
        destinations.append(destination)

    private = any(item.dataset or item.fit_item or item.asset_items or p.suffix.lower() == ".eps"
                  for item, p in zip(params.exports, destinations))
    with ExitStack() as stack:
        staging = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".illustrator-export-", dir=directory)))
        copy = None
        with target(params.document):
            if private:
                state = json.loads(run("(function(){var d=app.activeDocument;return {name:d.fullName.fsName,saved:d.saved};})()"))
                source = Path(state["name"])
                if not state["saved"] or source.suffix.lower() != ".ai" or not source.is_file():
                    raise ToolError("Save the source as AI before exporting EPS, data sets or isolated or fitted artwork")
                # A sibling copy retains the base directory for relative linked assets.
                with tempfile.NamedTemporaryFile(prefix=".illustrator-", suffix=".ai", dir=source.parent, delete=False) as handle:
                    copy = Path(handle.name)
                stack.callback(copy.unlink, missing_ok=True)
                shutil.copyfile(source, copy)
            folders = [staging / str(i) for i in range(len(destinations))]
            for folder in folders:
                folder.mkdir()
            jobs = []
            for item, path, folder in zip(params.exports, destinations, folders):
                fmt = path.suffix.lower().lstrip(".")
                jobs.append({"index": item.artboard_index, "format": "jpg" if fmt == "jpeg" else fmt,
                             "scale": (item.scale_percent or 100) / 100, "width": item.width_px,
                             "folder": folder.as_posix(), "dataset": item.dataset,
                             "fit": item.fit_item, "padding": item.padding_pt, "assets": item.asset_items})
            config = {"copy": copy.as_posix() if copy else None, "jobs": jobs, "transparent": params.transparent}
            result = json.loads(run(NAMED_ITEM_JS + ARTBOARD_SCRIPT.replace("CONFIG", json.dumps(config, ensure_ascii=True))))
        outputs, paths = [], []
        for job, item, name, folder, destination in zip(jobs, params.exports, result["artboard_names"], folders, destinations):
            allowed = {".jpg", ".jpeg"} if job["format"] == "jpg" else {"." + job["format"]}
            files = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in allowed]
            if len(files) != 1:
                raise ToolError(f"Illustrator exported {len(files)} matching files for {destination.name}; expected one")
            path = files[0]
            paths.append(path)
            outputs.append({"file_path": str(destination), "artboard_index": item.artboard_index,
                            "artboard_name": name, "dataset": item.dataset, "asset_items": item.asset_items,
                            **export_details(path, item)})
        published = []
        for path, destination in zip(paths, destinations):
            try:
                path.rename(destination)
            except OSError as error:
                raise ToolError(f"Could not publish {destination}. Already published: {published!r}. {error}") from error
            published.append(destination.name)
    return {"document": result["document"], "outputs": outputs}


class VariableBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str = Field(min_length=1)
    item_name: str = Field(min_length=1)
    kind: Literal["text", "visibility", "image"] = "text"


class DataSetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_path: str = Field(description="Saved local AI template with uniquely named objects")
    csv_path: str = Field(description="UTF-8 CSV with headers")
    name_column: str
    bindings: list[VariableBinding] = Field(min_length=1)
    output_path: str = Field(description="New editable .ai file, containing the native variables and data sets")


DATASET_BIND_SCRIPT = r"""
(function(cfg) {
    var d = null, i, j, b, item, v;
    try {
        d = app.open(new File(cfg.copy));
        if (d.variables.length || d.dataSets.length)
            throw Error('Template already contains variables or data sets; use it directly for export');
        for (i=0;i<cfg.bindings.length;i++) {
            b = cfg.bindings[i];
            item = uniqueNamed(d.pageItems, b.item_name);
            if (b.kind === 'text' && item.typename !== 'TextFrame') throw Error(b.item_name + ' is not a TextFrame');
            if (b.kind === 'image' && item.typename !== 'PlacedItem') throw Error(b.item_name + ' must be a linked PlacedItem');
            v = d.variables.add();
            v.name = b.variable;
            if (b.kind === 'visibility') { v.kind = VariableKind.VISIBILITY; item.visibilityVariable = v; }
            else if (b.kind === 'image') { v.kind = VariableKind.IMAGE; item.contentVariable = v; }
            else { v.kind = VariableKind.TEXTUAL; item.contentVariable = v; }
        }
        d.importVariables(new File(cfg.xml));
        var result = [];
        for (i=0;i<d.dataSets.length;i++) {
            d.dataSets[i].display(); redraw();
            var values = [];
            for (j=0;j<cfg.bindings.length;j++) {
                b = cfg.bindings[j];
                item = d.pageItems.getByName(b.item_name);
                if (b.kind === 'text') values.push(item.contents);
                else if (b.kind === 'visibility') values.push(!item.hidden);
                else values.push(item.file.fsName);
            }
            result.push({name:d.dataSets[i].name, values:values});
        }
        if (d.dataSets.length) d.dataSets[0].display();
        var save = new IllustratorSaveOptions(); save.pdfCompatible = true;
        d.saveAs(new File(cfg.output), save);
        return {dataset_count:d.dataSets.length, variable_count:d.variables.length, readback:result};
    } finally {
        if (d !== null) d.close(SaveOptions.DONOTSAVECHANGES);
    }
})(CONFIG)
"""


def write_variable_library(path: Path, bindings: list[dict], rows: list[dict]) -> None:
    """Write Illustrator's exported variable-library schema for local import."""
    variables_ns = "http://ns.adobe.com/Variables/1.0/"
    custom_ns = "http://ns.adobe.com/GenericCustomNamespace/1.0/"
    flow_ns = "http://ns.adobe.com/Flows/1.0/"
    svg = ET.Element("svg", xmlns="http://www.w3.org/2000/svg", version="1.1")
    libraries = ET.SubElement(svg, "variableSets", xmlns=variables_ns)
    library = ET.SubElement(libraries, "variableSet", varSetName="binding1", locked="none")
    variables = ET.SubElement(library, "variables")
    kinds = {"text": ("textcontent", flow_ns), "visibility": ("visibility", variables_ns),
             "image": ("fileref", variables_ns)}
    for binding in bindings:
        trait, category = kinds[binding["kind"]]
        ET.SubElement(variables, "variable", trait=trait, category=category, varName=binding["variable"])
    datasets = ET.SubElement(library, "v:sampleDataSets", {"xmlns": custom_ns, "xmlns:v": variables_ns})
    for row in rows:
        item = ET.SubElement(datasets, "v:sampleDataSet", dataSetName=row["name"])
        for binding, value in zip(bindings, row["values"]):
            variable = ET.SubElement(item, binding["variable"])
            kind = binding["kind"]
            if kind == "text":
                for paragraph in value.split("\r"):
                    ET.SubElement(variable, "p").text = paragraph
            elif kind == "visibility":
                variable.text = "true" if value else "false"
            else:
                variable.text = Path(value).as_uri()
    ET.ElementTree(svg).write(path, encoding="utf-8", xml_declaration=True)


def csv_datasets(csv_path: Path, name_column: str, bindings: list[dict]) -> list[dict]:
    rows, seen = [], set()
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        source = csv.DictReader(handle)
        headers = source.fieldnames or []
        required = {name_column, *(binding["column"] for binding in bindings)}
        if len(set(headers)) != len(headers) or not required.issubset(headers):
            raise ToolError("CSV headers must be unique and include: " + ", ".join(sorted(required)))
        for number, record in enumerate(source, 2):
            if None in record or any(v is None for v in record.values()):
                raise ToolError(f"Uneven CSV row {number}")
            name = record[name_column].strip()
            if not name or name in seen:
                raise ToolError(f"Data-set name on CSV row {number} is empty or repeated: {name}")
            values = []
            for binding in bindings:
                value = record[binding["column"]]
                if binding["kind"] == "visibility":
                    normalized = value.strip().lower()
                    if normalized not in {"1", "0", "true", "false", "yes", "no", "show", "hide"}:
                        raise ToolError(f"Invalid visibility value on CSV row {number}: {value}")
                    value = normalized in {"1", "true", "yes", "show"}
                elif binding["kind"] == "image":
                    image = (csv_path.parent / value).resolve()
                    if not image.is_file():
                        raise ToolError(f"Missing linked image on CSV row {number}: {image}")
                    value = str(image)
                else:
                    value = value.replace("\r\n", "\r").replace("\n", "\r")
                values.append(value)
            rows.append({"name": name, "values": values})
            seen.add(name)
    if not rows:
        raise ToolError("CSV has no data rows")
    return rows


@mcp.tool(annotations=WRITE)
def illustrator_create_datasets(params: DataSetInput) -> dict:
    """Bind CSV columns to named text, visibility or linked images and save native data sets.

    The UTF-8 CSV name column uniquely identifies each data set. Image paths are
    relative to the CSV directory or absolute local paths. The first set is shown.
    """
    source, csv_path, output = map(Path, (params.template_path, params.csv_path, params.output_path))
    if not all(p.is_absolute() for p in (source, csv_path, output)):
        raise ToolError("Use absolute local paths")
    source, csv_path, output = source.resolve(), csv_path.resolve(), output.resolve()
    if source.suffix.lower() != ".ai" or not source.is_file() or not csv_path.is_file():
        raise ToolError("Supply an existing saved AI template and UTF-8 CSV")
    if output.suffix.lower() != ".ai" or not output.parent.is_dir() or output.exists():
        raise ToolError("Use a new .ai destination in an existing directory")
    keys = [(b.item_name, b.kind == "visibility") for b in params.bindings]
    if len(set(keys)) != len(keys):
        raise ToolError("An object may have at most one content and one visibility binding")
    bindings = [{**b.model_dump(), "variable": f"AgentColumn{index}"}
                for index, b in enumerate(params.bindings, 1)]
    try:
        rows = csv_datasets(csv_path, params.name_column, bindings)
    except (csv.Error, UnicodeError, OSError) as error:
        raise ToolError(f"Could not read CSV: {error}") from error

    with ExitStack() as stack:
        with tempfile.NamedTemporaryFile(prefix=".illustrator-source-", suffix=".ai", dir=source.parent, delete=False) as handle:
            copy = Path(handle.name)
        stack.callback(copy.unlink, missing_ok=True)
        shutil.copyfile(source, copy)
        with tempfile.NamedTemporaryFile(prefix=".illustrator-datasets-", suffix=".ai", dir=output.parent, delete=False) as handle:
            candidate = Path(handle.name)
        candidate.unlink()
        stack.callback(candidate.unlink, missing_ok=True)
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".illustrator-variables-", dir=output.parent)))
        library = folder / "variables.xml"
        write_variable_library(library, bindings, rows)
        config = {"bindings": bindings, "xml": library.as_posix(), "copy": copy.as_posix(), "output": candidate.as_posix()}
        result = json.loads(run(NAMED_ITEM_JS + DATASET_BIND_SCRIPT.replace("CONFIG", json.dumps(config, ensure_ascii=True))))
        if result["readback"] != rows:
            for actual, expected in zip(result["readback"], rows):
                mismatches = [binding["column"] for binding, a, b in zip(bindings, actual["values"], expected["values"])
                              if (Path(a) != Path(b) if binding["kind"] == "image" else a != b)]
                if actual["name"] != expected["name"] or mismatches:
                    paths = [(Path(a).name, Path(b).name) for binding, a, b in zip(bindings, actual["values"], expected["values"])
                             if binding["kind"] == "image" and Path(a) != Path(b)]
                    raise ToolError(f"Illustrator readback did not match data set {expected['name']!r}, columns {mismatches}, linked filenames {paths}")
            if len(result["readback"]) != len(rows):
                raise ToolError("Illustrator did not create the requested number of data sets")
        if not candidate.is_file() or candidate.stat().st_size == 0:
            raise ToolError("Illustrator did not save the editable data-set file")
        candidate.rename(output)
    return {"file_path": str(output), "dataset_count": result["dataset_count"],
            "variable_count": result["variable_count"], "datasets": [row["name"] for row in rows]}



class InspectStylesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: str


class ApplyStyleInput(InspectStylesInput):
    item_names: list[str] = Field(min_length=1)
    style_name: str = Field(min_length=1)
    mode: Literal["replace", "merge"] = "replace"


@mcp.tool(annotations=READ)
def illustrator_list_graphic_styles(params: InspectStylesInput) -> dict:
    """List editable graphic styles already loaded into the selected AI document."""
    with target(params.document):
        styles = json.loads(run("(function(){var d=app.activeDocument,a=[];for(var i=0;i<d.graphicStyles.length;i++)a.push(d.graphicStyles[i].name);return a;})()"))
    return {"document": params.document, "styles": styles}


@mcp.tool(annotations={**WRITE, "destructiveHint": True})
def illustrator_apply_graphic_style(params: ApplyStyleInput) -> dict:
    """Apply or merge a named native graphic style to the specified editable artwork."""
    if len(set(params.item_names)) != len(params.item_names):
        raise ToolError("Style targets must be unique")
    config = json.dumps(params.model_dump(), ensure_ascii=True)
    script = r"""
(function(c) {
    var d = app.activeDocument, style = uniqueNamed(d.graphicStyles, c.style_name), items = findArtwork(d, c.item_names), i;
    for (i=0;i<items.length;i++) {
        if (c.mode === 'merge') style.mergeTo(items[i]); else style.applyTo(items[i]);
    }
    return {document:c.document,style:style.name,items:c.item_names,mode:c.mode};
})(CONFIG)
"""
    with target(params.document):
        return json.loads(run(NAMED_ITEM_JS + script.replace("CONFIG", config)))


class RoundCornersInput(InspectStylesInput):
    item_names: list[str] = Field(min_length=1)
    radius_pt: float = Field(gt=0, allow_inf_nan=False)


@mcp.tool(annotations={**WRITE, "destructiveHint": True})
def illustrator_add_round_corners_effect(params: RoundCornersInput) -> dict:
    """Add Illustrator's native, editable Round Corners effect using a radius in points."""
    if len(set(params.item_names)) != len(params.item_names):
        raise ToolError("Effect targets must be unique")
    config = json.dumps(params.model_dump(), ensure_ascii=True)
    script = r"""
(function(c) {
    var d = app.activeDocument, items = findArtwork(d, c.item_names), i;
    for (i=0;i<c.item_names.length;i++) {
        if (typeof items[i].applyEffect !== 'function') throw Error('Unsupported effect target: '+c.item_names[i]);
    }
    var effect = '<LiveEffect name="Adobe Round Corners"><Dict data="R radius ' + c.radius_pt + '"/></LiveEffect>';
    for (i=0;i<items.length;i++) {
        try { items[i].applyEffect(effect); }
        catch(e) {throw Error(e.message + '; already applied to: ' + c.item_names.slice(0,i).join(', '));}
    }
    return {document:c.document,items:c.item_names,effect:'round_corners',radius_pt:c.radius_pt};
})(CONFIG)
"""
    with target(params.document):
        return json.loads(run(NAMED_ITEM_JS + script.replace("CONFIG", config)))


class AppearanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    file_path: str
    item_name: str = Field(min_length=1)


class AppearanceEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layer_index: int = Field(ge=1)
    visible: bool | None = None
    width_pt: float | None = Field(default=None, gt=0, le=1000)
    radius_pt: float | None = Field(default=None, gt=0, le=1000)
    cmyk: tuple[float, float, float, float] | None = None
    opacity: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def check_edit(self):
        if self.cmyk is not None and not all(0 <= channel <= 1 for channel in self.cmyk):
            raise ValueError("CMYK channels must be between zero and one")
        if len(self.model_dump(exclude_none=True)) == 1:
            raise ValueError("Supply at least one editable property")
        return self


class WriteAppearanceInput(AppearanceInput):
    output_path: str
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    edits: list[AppearanceEdit] = Field(min_length=1, max_length=30)


def appearance_path(value: str, *, existing: bool) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.suffix.lower() != ".ai":
        raise ToolError("Use an absolute saved .ai path")
    path = path.resolve()
    if existing and not path.is_file():
        raise ToolError("Illustrator source does not exist: " + str(path))
    if not existing and (path.exists() or not path.parent.is_dir()):
        raise ToolError("Choose a new .ai path inside an existing directory")
    return path


def save_appearance_snapshot(source: Path, destination: Path, find_name: str, save_name: str,
                             style: str | None = None) -> dict:
    options = json.dumps({"source": str(source), "output": str(destination), "target": find_name, "name": save_name,
                          "style": style}, ensure_ascii=True)
    script = r"""
(function(c) {
    var d = null;
    try {
        d = app.open(new File(c.source));
        var item = findArtwork(d, [c.target])[0];
        if (item.typename !== 'PathItem' && item.typename !== 'CompoundPathItem' &&
            item.typename !== 'GroupItem' && item.typename !== 'TextFrame') {
            throw Error('Unsupported compound appearance target: ' + item.typename);
        }
        if (item.locked || item.hidden) throw Error('Unlock and show the target artwork before editing');
        if (c.style !== null) {
            var style = d.graphicStyles.getByName(c.style);
            // Applying a different style first makes Illustrator invalidate
            // the native paint cache read from the edited file.
            d.graphicStyles[0].applyTo(item);
            style.applyTo(item);
            app.redraw();
        }
        item.name = c.name;
        var o = new IllustratorSaveOptions();
        o.pdfCompatible = true;
        o.compressed = false;
        d.saveAs(new File(c.output), o);
        return {kind:item.typename, points:item.typename === 'PathItem' ? item.pathPoints.length : null,
                item_count:d.pageItems.length};
    } finally {
        if (d !== null) d.close(SaveOptions.DONOTSAVECHANGES);
    }
})(CONFIG)
"""
    return json.loads(run(NAMED_ITEM_JS + script.replace("CONFIG", options)))


def snapshot_appearance(source: Path, destination: Path, item_name: str, marker: str) -> dict:
    # The source copy and its linked artwork stay at the same directory depth.
    with tempfile.NamedTemporaryFile(prefix=".ai-copy-", suffix=".ai", dir=source.parent, delete=False) as handle:
        working = Path(handle.name)
    try:
        shutil.copy2(source, working)
        return save_appearance_snapshot(working, destination, item_name, marker)
    finally:
        working.unlink(missing_ok=True)


def same_layer_value(actual, expected):
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            same_layer_value(one, two) for one, two in zip(actual, expected)
        )
    if isinstance(expected, float):
        return isinstance(actual, (float, int)) and math.isclose(actual, expected, abs_tol=0.001)
    return actual == expected


@contextmanager
def appearance_working_files(parent: Path, *names):
    # Illustrator can retain the last Save As directory as the process cwd.
    # Use owned sibling files so cleanup never depends on removing that folder.
    prefix = ".ai-appearance-" + uuid.uuid4().hex
    files = tuple(parent / (prefix + "-" + name + ".ai") for name in names)
    if any(file.exists() for file in files):
        raise ToolError("Could not allocate private Illustrator working files")
    try:
        yield files
    finally:
        for file in files:
            file.unlink(missing_ok=True)


@mcp.tool(annotations=READ)
def illustrator_inspect_appearance(params: AppearanceInput) -> dict:
    """Read ordered native compound appearance layers on a named object in a saved AI."""
    source = appearance_path(params.file_path, existing=True)
    marker = "AgentObject" + uuid.uuid4().hex
    with LOCK, appearance_working_files(source.parent, "inspect") as (snapshot,):
        geometry = snapshot_appearance(source, snapshot, params.item_name, marker)
        return {"file_path": str(source), "item_name": params.item_name, **geometry,
                **inspect_appearance(snapshot, marker)}


@mcp.tool(annotations=WRITE)
def illustrator_edit_appearance(params: WriteAppearanceInput) -> dict:
    """Edit individual paint, opacity and Round Corners layers while preserving other objects."""
    source = appearance_path(params.file_path, existing=True)
    output = appearance_path(params.output_path, existing=False)
    marker = "AgentObject" + uuid.uuid4().hex
    style = "Agent Appearance " + uuid.uuid4().hex
    with LOCK, appearance_working_files(output.parent, "source", "patched", "result", "reopened") as work:
        snapshot, patched, result, reopened = work
        geometry = snapshot_appearance(source, snapshot, params.item_name, marker)
        checked = patch_appearance(snapshot, patched, marker, style, params.edits, params.expected_revision)
        save_appearance_snapshot(patched, result, marker, params.item_name, style)
        actual_geometry = save_appearance_snapshot(result, reopened, params.item_name, marker)
        actual = inspect_appearance(reopened, marker)
        target_layers = checked["expected"]["layers"]
        if actual_geometry != geometry or len(actual["layers"]) != len(target_layers):
            raise ToolError("Native reopening changed artwork structure or discarded an appearance layer")
        for row, expected in zip(actual["layers"], target_layers):
            if any(not same_layer_value(row.get(key), value) for key, value in expected.items() if key != "editable"):
                raise ToolError("Illustrator changed an appearance property on layer " + str(expected["index"]))
        result.rename(output)
    return {"file_path": str(output), "item_name": params.item_name, "graphic_style": style,
            "before": checked["before"]["layers"], **geometry, **actual}


class MaskClipInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: str
    item_names: list[str] = Field(min_length=1)
    clipped: bool


def _mask_action(set_name: str, action_name: str, clipped: bool) -> str:
    # Uses the native Transparency action event demonstrated in Sergey Osokin's
    # MIT-licensed OpacityMaskClip. Build only this event and unload it after use.
    return "\n".join((
        "/version 3", f"/name [ {len(set_name)}", set_name.encode().hex(), "]",
        "/isOpen 0", "/actionCount 1", "/action-1 {",
        f"/name [ {len(action_name)}", action_name.encode().hex(), "]",
        "/keyIndex 0", "/colorIndex 0", "/isOpen 0", "/eventCount 1", "/event-1 {",
        "/useRulersIn1stQuadrant 0", "/internalName (ai_plugin_transparency)",
        "/localizedName [ 12", "Transparency".encode().hex(), "]",
        "/isOpen 0", "/isOn 1", "/hasDialog 0", "/parameterCount 1", "/parameter-1 {",
        "/key 1668049264", "/showInPalette 4294967295", "/type (boolean)",
        f"/value {int(clipped)}", "}", "}", "}",
    ))


@mcp.tool(annotations={**WRITE, "destructiveHint": True})
def illustrator_set_opacity_mask_clip(params: MaskClipInput) -> dict:
    """Set Transparency > Clip on explicitly named objects with existing opacity masks.

    Supply only items already known to have an opacity mask. This native action
    sets Clip on the open document; preview the change before saving.
    """
    if len(set(params.item_names)) != len(params.item_names):
        raise ToolError("Opacity-mask targets must be unique")
    name, operation = "AgentMask" + uuid.uuid4().hex, "SetClip"
    script = r"""
(function(c) {
    var d = app.activeDocument, previous = d.selection, affected = [], i;
    if (previous && previous.typename === 'TextRange') throw Error('Exit text editing before changing opacity masks');
    var items = findArtwork(d, c.items);
    app.loadAction(new File(c.file));
    try {
        for (i=0;i<items.length;i++) {
            d.selection = [items[i]];
            if (d.selection.length !== 1 || d.selection[0] != items[i]) throw Error('Could not select mask target: '+c.items[i]);
            app.doScript(c.operation,c.set,false);
            affected.push(c.items[i]);
        }
    } catch(e) {
        throw Error(e.message + '; already applied to: ' + affected.join(', '));
    } finally {
        try { d.selection = previous; } finally { app.unloadAction(c.set,''); }
    }
    return {document:c.document,items:affected,clip_requested:c.clipped};
})(CONFIG)
"""
    with tempfile.TemporaryDirectory(prefix="illustrator-mask-") as folder:
        action = Path(folder) / "mask.aia"
        action.write_text(_mask_action(name, operation, params.clipped), encoding="ascii")
        config = {"file": action.as_posix(), "set": name, "operation": operation,
                  "items": params.item_names, "clipped": params.clipped, "document": params.document}
        with target(params.document):
            code = NAMED_ITEM_JS + script.replace("CONFIG", json.dumps(config, ensure_ascii=True))
            return json.loads(run(code))


@mcp.tool(annotations={**WRITE, "destructiveHint": True})
def illustrator_close_document(document: str, discard_changes: bool = False) -> str:
    """Close exactly one document. Dirty documents require explicit discard_changes."""
    with target(document):
        return run("(function(){var d=app.activeDocument;if(!d.saved && !" + ("true" if discard_changes else "false") + ")throw Error('Document has unsaved changes');var n=d.name;d.close(SaveOptions.DONOTSAVECHANGES);return n;})()")


def _job_ledger_path() -> Path:
    configured = os.environ.get("ILLUSTRATOR_JOB_LEDGER")
    if configured:
        return Path(configured).resolve()
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "illustrator-local-agent" / "phase1-jobs.sqlite3"


def _invoke_vector_plan(script: str) -> str:
    with apartment():
        NATIVE_BRIDGE.assert_safe()
        return str(connect().DoJavaScript(script))


@mcp.tool(annotations=READ, structured_output=True)
def ai_discover_ops(source_ai: str | None = None) -> dict[str, Any]:
    """Read the VectorOpPlan v1 schema and optionally fingerprint a saved .ai source without launching Illustrator."""
    from core.prepress_model import SceneSnapshot
    from scene.graph import GraphSnapshot

    result = {
        "schema_version": "1.0",
        "plan_schema": VectorOpPlan.model_json_schema(by_alias=True),
        "scene_schema": SceneSnapshot.model_json_schema(by_alias=True),
        "retained_scene_schema": GraphSnapshot.model_json_schema(by_alias=True),
        "action_recipes": {"boolean_pathfinder": sorted(PATHFINDER_ACTIONS),
                           "manage_blend_or_envelope": sorted(BLEND_ENVELOPE_ACTIONS)},
        "profiles": {profile: load_profile(profile).model_dump(mode="json") for profile in PROFILE_IDS},
        "coordinates": "Zero-based artboard, top-left origin, x right and y down. Matrix translation uses plan units. "
                       "Transform matrices are relative to each item's center. Stroke, type and effect sizes use points.",
        "identity": "Use a prior artwork step via $ref, or an agent_id stored on its own Note line as agent_id:<id>. "
                    "A UUID without a persistent alias requires the saved source's original live session.",
        "publication": "ai_apply_plan reads a saved .ai. It writes one new editable .ai, or one checked .pdf "
                       "when export_pdfx_preset is the final step.",
    }
    if source_ai is not None:
        source = Path(source_ai)
        if not source.is_absolute() or source.suffix.lower() != ".ai":
            raise ToolError("Supply the absolute path of a saved .ai file")
        token = DiskToken.capture(source)
        result["source"] = {"document_id": token.path, "expected_revision": token.sha256}
    return result


@mcp.tool(annotations=READ, structured_output=True)
def ai_plan_and_validate(plan: dict, profile: str = "offset_packaging_v1", scene: dict | None = None,
                         authorized_steps: list[str] | None = None) -> dict[str, Any]:
    """Dry-run a strict VectorOpPlan without COM or writes. Existing-item operations need a scene inventory."""
    return validate_plan(plan, profile=profile, scene=scene, authorized_steps=authorized_steps).report()


@mcp.tool(annotations={**WRITE, "idempotentHint": True}, structured_output=True)
async def ai_apply_plan(plan: dict, output_path: str, profile: str = "offset_packaging_v1",
                        scene: dict | None = None, authorized_steps: list[str] | None = None) -> dict[str, Any]:
    """Apply a revision-pinned plan to a private Illustrator copy and publish a new file through the job ledger.

    An existing-item scene must carry the plan's document_id and saved SHA-256 revision. A step can
    change confirmed tooling only when its step_id is explicitly listed in authorized_steps.
    Poll ai_job_status before retrying a write with an unknown outcome.
    """
    validated = validate_plan(plan, profile=profile, scene=scene, authorized_steps=authorized_steps)
    return await asyncio.to_thread(apply_plan_job, validated, output_path, _job_ledger_path(), _invoke_vector_plan, LOCK)


@mcp.tool(annotations=READ, structured_output=True)
def ai_prepress_drc(snapshot: dict | str | None = None, pdf_path: str | None = None,
                    profile: str = "offset_packaging_v1", proposed_changes: list[dict] | None = None,
                    authorized_steps: list[str] | None = None) -> dict[str, Any]:
    """Check a scene inventory or exported PDF against a versioned print work order."""
    if (snapshot is None) == (pdf_path is None):
        raise ToolError("Provide one scene snapshot or one exported PDF")
    if pdf_path is not None:
        if proposed_changes or authorized_steps:
            raise ToolError("Tooling edits can only be checked against the source snapshot")
        return check_pdf(pdf_path, profile)
    return check_scene(snapshot, profile, proposed_changes=proposed_changes, authorized_steps=authorized_steps)


@mcp.tool(annotations=READ, structured_output=True)
def ai_verify_deliverable(pdf_path: str, manifest_path: str | None = None, base_dir: str | None = None,
                          profile: str = "offset_packaging_v1") -> dict[str, Any]:
    """Verify PDF/X-4 structures, work-order DRC, and optionally a handoff manifest that covers the PDF."""
    if base_dir is not None and manifest_path is None:
        raise ToolError("base_dir is the artifact directory for a handoff manifest")
    work_order = load_profile(profile)
    token = DiskToken.capture(pdf_path)
    pdfx = check_pdfx(token.path, require_bleed=work_order.min_bleed_mm > 0, use_pdfium=True)
    readable = next((entry["passed"] for entry in pdfx["assertions"] if entry["id"] == "pdf.readable"), False)
    drc = check_pdf(token.path, work_order) if readable and pdfx["pages"] else None
    manifest = None
    if manifest_path is not None:
        base = Path(base_dir if base_dir is not None else Path(manifest_path).parent).resolve(strict=True)
        data = read_handoff(manifest_path, base)
        covered = any((base / entry["path"]).resolve(strict=True) == Path(token.path)
                      and (entry["sha256"], entry["size"]) == (token.sha256, token.size)
                      for entry in data["artifacts"])
        manifest = {"passed": covered, "manifest": data}
    if DiskToken.capture(pdf_path) != token:
        raise RevisionConflictError("the deliverable changed during verification")
    return {"passed": pdfx["passed"] and bool(drc and drc["passed"]) and (manifest is None or manifest["passed"]),
            "pdf_sha256": token.sha256, "pdfx": pdfx, "drc": drc, "handoff": manifest}


@mcp.tool(annotations=WRITE, structured_output=True)
def ai_embed_pdfx_icc(source_pdf: str, output_pdf: str, icc_profile: str, condition: str, condition_id: str,
                     registry_name: str = "http://www.color.org", require_bleed: bool = True) -> dict[str, Any]:
    """Embed a validated real ICC in a new PDF/X-4 file and independently check its decoded stream fingerprint."""
    return embed_output_intent_icc(source_pdf, output_pdf, icc_profile, condition, condition_id,
                                   registry_name, require_bleed=require_bleed)


@mcp.tool(annotations=READ, structured_output=True)
def ai_render_diff(reference_pdf: str, candidate_pdf: str, page_index: int = 0,
                   rect: tuple[float, float, float, float] | None = None, dpi: float = 72,
                   tolerance: int = 0) -> dict[str, Any]:
    """Render matching PDF pages or top-left-origin regions with PDFium and return RGB difference measurements."""
    return compare_pdf_pages(reference_pdf, candidate_pdf, page_index=page_index, rect=rect, dpi=dpi,
                             tolerance=tolerance)


@mcp.tool(annotations=READ, structured_output=True)
def ai_job_status(operation_key: str) -> dict[str, Any]:
    """Read a Phase 1 job and verify the current fingerprint of any published file."""
    path = _job_ledger_path()
    if BatchLedger.is_batch(path, operation_key):
        return batch_report(path, operation_key)
    try:
        job = JobLedger.inspect(path, CALLER_SCOPE, operation_key)
    except (FileNotFoundError, KeyError):
        return {"found": False, "operation_key": operation_key}
    return {"found": True, **job_report(job)}


@mcp.tool(annotations={**WRITE, "idempotentHint": True}, structured_output=True)
def ai_job_cancel(operation_key: str) -> dict[str, Any]:
    """Cancel queued work or request a stop after an in-flight Illustrator call returns."""
    path = _job_ledger_path()
    if BatchLedger.is_batch(path, operation_key):
        BatchLedger(path).cancel_batch(operation_key)
        return batch_report(path, operation_key)
    try:
        JobLedger.inspect(path, CALLER_SCOPE, operation_key)
    except (FileNotFoundError, KeyError):
        return {"found": False, "operation_key": operation_key}
    return {"found": True, **job_report(JobLedger(path).cancel(CALLER_SCOPE, operation_key))}


@mcp.tool(annotations=READ, structured_output=True)
def ai_query_scene(snapshot: dict | None = None, snapshot_path: str | None = None,
                   selector: SceneSelector | None = None, cursor: str | None = None,
                   limit: int = 50, revision_etag: str | None = None) -> dict[str, Any]:
    """Retain one saved scene snapshot and query paginated artwork, layer paths and bounds.

    Provide a snapshot object or a local JSON snapshot path once. Pass the returned
    revision_etag and next_cursor for subsequent pages with the same selector.
    Bounding boxes are final-size document points with y increasing downwards.
    """
    if snapshot is not None and snapshot_path is not None:
        raise ToolError("Provide one snapshot object or JSON file")
    if snapshot_path is not None:
        path = Path(snapshot_path)
        if not path.is_absolute() or path.suffix.lower() != ".json" or path.stat().st_size > 64 * 1024 * 1024:
            raise ToolError("Supply an absolute scene JSON path up to 64 MiB")
        snapshot = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(snapshot, dict):
            raise ToolError("A scene snapshot must be a JSON object")
    if snapshot is not None:
        graph = SCENES.retain(snapshot)
    elif revision_etag is not None:
        graph = SCENES.get(revision_etag)
    else:
        raise ToolError("Provide a scene snapshot or retained revision_etag")
    return graph.query(selector, cursor=cursor, limit=limit, revision_etag=revision_etag)


def _produce_variant(task):
    return produce_native_variant(task, _invoke_vector_plan)


@mcp.tool(annotations={**WRITE, "idempotentHint": True}, structured_output=True)
async def ai_batch_produce(params: BatchRequest | None = None, resume_batch: str | None = None,
                           queue_only: bool = False) -> dict[str, Any]:
    """Queue, produce or resume CSV/JSON work and publish a new supplier ZIP.

    Data rows contain variant_id and a native dataset_name by default. Direct
    bindings can instead map columns to a stable artwork ID and typed text,
    visibility or image edits. Cancel or read progress using the operation key.
    """
    if (params is None) == (resume_batch is None) or (queue_only and resume_batch is not None):
        raise ToolError("Submit a batch request or resume an existing operation key")
    path = _job_ledger_path()
    if resume_batch is not None:
        if not BatchLedger.is_batch(path, resume_batch):
            raise ToolError("No batch has that operation key")
        NATIVE_BRIDGE.assert_safe()
        return await asyncio.to_thread(run_batch, path, resume_batch, _produce_variant, resume=True, host_lock=LOCK)
    if not queue_only:
        NATIVE_BRIDGE.assert_safe()
    return await asyncio.to_thread(submit_batch, params, path, _produce_variant, queue_only=queue_only, host_lock=LOCK)


@mcp.tool(annotations=WRITE, structured_output=True)
def ai_clean_svg_or_audit_reimport(mode: Literal["clean_svg", "audit_pdf"], source_path: str,
                                 output_path: str | None = None, supplier_pdf: str | None = None,
                                 unit: Literal["pt", "mm"] = "pt") -> dict[str, Any]:
    """Clean SVG geometry and retain text, or audit two PDFs without changing them.

    SVG without an output path and audit_pdf are read-only. A supplied SVG output
    path publishes a new editable SVG. audit_pdf requires the reference and supplier PDF.
    """
    if mode == "clean_svg" and supplier_pdf is None:
        return clean_svg(source_path, output_path, unit=unit)
    if mode == "audit_pdf" and supplier_pdf is not None and output_path is None:
        return audit_pdf_reimport(source_path, supplier_pdf)
    raise ToolError("Use SVG with an optional new output, or two read-only PDFs")


@mcp.tool(annotations={**WRITE, "idempotentHint": True}, structured_output=True)
async def ai_recolor_from_tokens(source_ai: str, expected_revision: str, operation_key: str,
                                output_path: str, tokens: str | dict, mapping: dict[str, str],
                                global_spots: list[str] | None = None, profile: str = "offset_packaging_v1",
                                scene: dict | None = None, authorize_dieline_changes: bool = False,
                                artboard_index: int = 0) -> dict[str, Any]:
    """Apply JSON/CSS color tokens to named swatches on a saved private AI copy.

    Solid swatch replacements also change matching solid artwork paints. Explicit
    global spots retain their native spot identity and per-object tints.
    """
    changes = recolor_changes(tokens, mapping, global_spots or ())
    step = "recolor"
    plan = {"schema_version": "1.0", "document_id": source_ai, "expected_revision": expected_revision,
            "operation_key": operation_key, "unit": "pt", "artboard_index": artboard_index,
            "ops": [{"op": "recolor_swatches", "step_id": step, "changes": changes}]}
    validated = validate_plan(plan, profile=profile, scene=scene,
                              authorized_steps=[step] if authorize_dieline_changes else None)
    NATIVE_BRIDGE.assert_safe()
    return await asyncio.to_thread(apply_plan_job, validated, output_path, _job_ledger_path(), _invoke_vector_plan, LOCK)


@mcp.tool(annotations=READ, structured_output=True)
def ai_native_bridge_status() -> dict[str, Any]:
    """Probe the local .aip wire version, ABI evidence and Tier 2 fallback without launching Illustrator."""
    configured = os.environ.get("ILLUSTRATOR_NATIVE_PROFILE")
    profile = None
    invalid = False
    if configured:
        try:
            path = Path(configured)
            if not path.is_absolute() or path.stat().st_size > 65536:
                raise ValueError("Use a local ABI profile JSON file up to 64 KiB")
            profile = NativeProfile.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            invalid = True
    result = NATIVE_BRIDGE.status(profile)
    if invalid and not result["host_state_suspect"]:
        result["profile_error"] = "Configured ABI profile is invalid"
    result["compatibility_backend"] = "com_extendscript"
    return result


if __name__ == "__main__":
    mcp.run(transport="stdio")
