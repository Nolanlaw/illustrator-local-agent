"""Run three Illustrator 30.0.0 COM experiments with disposable documents."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.coords import Affine, ArtboardCoordinates
from core.identity import capture_identity, resolve_identity
from verify.pdfx_checker import check_pdfx


TARGET_VERSION = "30.0.0"
DEFAULT_INSTALL = Path("C:/Program Files/Adobe/Adobe Illustrator 2026")
TOLERANCE_PT = 1e-6
PDFX_FIELDS = ("PDFXStandard", "OutputIntentProfile", "OutputCondition", "OutputConditionID")


def error_detail(error):
    detail = {"type": type(error).__name__, "message": str(error)}
    hresult = getattr(error, "hresult", None)
    if hresult is not None:
        detail["hresult"] = f"0x{hresult & 0xFFFFFFFF:08X}"
    return detail


class Host:
    def __init__(self, pythoncom, dispatch, typelib):
        self.com = pythoncom
        self.dispatch = dispatch
        self.classes, self.constants = {}, {}
        self.members = {}
        self.dispatch_type = self.com.TypeIIDs[self.com.IID_IDispatch]
        library = self.com.LoadTypeLib(str(typelib))
        for index in range(library.GetTypeInfoCount()):
            info = library.GetTypeInfo(index)
            attributes = info.GetTypeAttr()
            interface = info.GetDocumentation(-1)[0]
            if attributes.typekind == self.com.TKIND_COCLASS:
                self.classes[interface] = attributes.iid
            elif attributes.typekind == self.com.TKIND_ENUM:
                for member in range(attributes.cVars):
                    constant = info.GetVarDesc(member)
                    self.constants[info.GetNames(constant.memid)[0]] = constant.value
            elif attributes.typekind == self.com.TKIND_DISPATCH:
                for member in range(attributes.cFuncs):
                    function = info.GetFuncDesc(member)
                    if function.invkind == self.com.DISPATCH_METHOD or (
                        function.invkind == self.com.DISPATCH_PROPERTYGET and function.args
                    ):
                        name = info.GetNames(function.memid)[0]
                        self.members[interface, name] = function.memid, function.invkind

    def invoke(self, receiver, interface, name, *args):
        """Dispatch a method or indexed property with its declared flags and arguments."""
        dispid, flags = self.members[interface, name]
        values = (getattr(argument, "_oleobj_", argument) for argument in args)
        value = receiver._oleobj_.Invoke(dispid, 0, flags, True, *values)
        return self.dispatch(value) if isinstance(value, self.dispatch_type) else value

    def items(self, collection, interface):
        for index in range(1, int(collection.Count) + 1):
            yield self.invoke(collection, interface, "Item", index)

    def connect(self, attach_only, observation):
        clsid = self.classes["Application"]
        try:
            instance = self.com.GetActiveObject(clsid).QueryInterface(self.com.IID_IDispatch)
        except self.com.com_error as error:
            observation["active_object_error"] = error_detail(error)
            if attach_only:
                raise
            observation["connection_route"] = "CoCreateInstance"
            instance = self.com.CoCreateInstance(clsid, None, self.com.CLSCTX_LOCAL_SERVER, self.com.IID_IDispatch)
        else:
            observation["connection_route"] = "GetActiveObject"
        self.app = self.dispatch(instance)

    def create(self, class_name):
        # Dynamic dispatch avoids generating wrappers in the shared runtime.
        instance = self.com.CoCreateInstance(
            self.classes[class_name], None, self.com.CLSCTX_LOCAL_SERVER | self.com.CLSCTX_INPROC_SERVER,
            self.com.IID_IDispatch,
        )
        return self.dispatch(instance)

    def javascript(self, expression):
        from illustrator_mcp import upstream

        script = upstream.JSX_HELPERS + "__toJSON(" + expression + ");"
        return json.loads(str(self.invoke(self.app, "_Application", "DoJavaScript", script)))

    @contextmanager
    def setting(self, name, value):
        previous = getattr(self.app, name)
        setattr(self.app, name, value)
        try:
            yield
        finally:
            setattr(self.app, name, previous)

    @contextmanager
    def document(self, *, width=360, height=240, reopen=None):
        if reopen is None:
            document = self.invoke(self.app.Documents, "Documents", "Add",
                                   self.constants["aiDocumentCMYKColor"], width, height)
        else:
            document = self.invoke(self.app, "_Application", "Open", str(reopen))
        try:
            yield document
        finally:
            self.invoke(document, "Document", "Close", self.constants["aiDoNotSaveChanges"])


def configure_options(options, values):
    observations = {name: {"requested": requested, "matched": False} for name, requested in values.items()}
    for name, requested in values.items():
        try:
            setattr(options, name, requested)
        except Exception as error:
            observations[name]["error"] = error_detail(error)
    for name, requested in values.items():
        observation = observations[name]
        try:
            readback = getattr(options, name)
            observation.update(readback=readback, matched=readback == requested and "error" not in observation)
        except Exception as error:
            observation["read_error"] = error_detail(error)
    return observations


def rectangle(host, document):
    board = host.invoke(document.Artboards, "Artboards", "Item", 1)
    left, top, _, _ = board.ArtboardRect
    return host.invoke(document.PathItems, "PathItems", "Rectangle", top - 20.0, left + 20.0, 70.0, 40.0, False)


def export_pdfx_jsx(host, output, args):
    """Measure the scripting bridge separately when the COM coclass cannot be created."""
    config = json.dumps({
        "path": output.as_posix(), "profile": args.icc_profile,
        "condition": args.output_condition, "identifier": args.output_condition_id,
    }, ensure_ascii=True)
    script = """
    (function (c) {
        var d = app.documents.add(DocumentColorSpace.CMYK, 360, 240);
        try {
            var r = d.artboards[0].artboardRect;
            var item = d.pathItems.rectangle(r[1] - 20, r[0] + 20, 70, 40);
            var ink = new CMYKColor();
            ink.cyan = 30;
            ink.magenta = 10;
            item.fillColor = ink;
            item.filled = true;
            item.stroked = false;
            var o = new PDFSaveOptions(), report = {};
            var fields = [
                ["PDFXStandard", "pDFXStandard", PDFXStandard.PDFX42007],
                ["OutputIntentProfile", "outputIntentProfile", c.profile],
                ["OutputCondition", "outputCondition", c.condition],
                ["OutputConditionID", "outputConditionID", c.identifier],
                ["BleedLink", "bleedLink", false],
                ["BleedOffsetRect", "bleedOffsetRect", [9, 9, 9, 9]],
                ["PreserveEditability", "preserveEditability", false],
                ["ViewAfterSaving", "viewAfterSaving", false]
            ];
            var i, f, actual;
            for (i = 0; i < fields.length; i++) {
                f = fields[i];
                report[f[0]] = {requested: String(f[2]), matched: false};
                try {o[f[1]] = f[2];}
                catch (e) {report[f[0]].error = String(e);}
            }
            for (i = 0; i < fields.length; i++) {
                f = fields[i];
                try {
                    actual = String(o[f[1]]);
                    report[f[0]].readback = actual;
                    report[f[0]].matched = !report[f[0]].error && actual === String(f[2]);
                } catch (e) {report[f[0]].read_error = String(e);}
            }
            try {d.saveAs(new File(c.path), o);}
            catch (e) {return {options: report, save_error: String(e)};}
            return {options: report};
        } finally {
            d.close(SaveOptions.DONOTSAVECHANGES);
        }
    })(CONFIG)
    """
    return host.javascript(script.replace("CONFIG", config))


def probe_pdfx(host, directory, args, result):
    output = directory / "probe-pdfx.pdf"
    try:
        options = host.create("PDFSaveOptions")
    except host.com.com_error as error:
        result.update(direct_com_option_error=error_detail(error), save_route="extendscript_via_com")
        result.update(export_pdfx_jsx(host, output, args))
        if "save_error" in result:
            raise RuntimeError(result["save_error"])
    else:
        result["save_route"] = "direct_com"
        with host.document() as document:
            item = rectangle(host, document)
            item.Filled = True
            item.Stroked = False
            result["options"] = configure_options(options, {
                "PDFXStandard": host.constants["aiPDFX42007"],
                "OutputIntentProfile": args.icc_profile,
                "OutputCondition": args.output_condition,
                "OutputConditionID": args.output_condition_id,
                "BleedLink": False,
                "BleedOffsetRect": (9.0, 9.0, 9.0, 9.0),
                "PreserveEditability": False,
                "ViewAfterSaving": False,
            })
            host.invoke(document, "Document", "SaveAs", str(output), options)
    result["pdf_bytes"] = output.stat().st_size
    result["verification"] = check_pdfx(output, use_pdfium=args.pdfium)
    result["checks"] = {
        "direct_com_options": result["save_route"] == "direct_com",
        "pdfx_option_readback": all(result["options"][field]["matched"] for field in PDFX_FIELDS),
        "saved_pdf_structure": result["verification"]["passed"],
        "output_condition_id_written": any(
            intent["condition_id"] == args.output_condition_id
            for intent in result["verification"]["output_intents"]
        ),
    }


def uuid_evidence(host, document, item, revision):
    identity = capture_identity("uuid-probe-document", revision, item, str(item.Name))
    lookup_document = SimpleNamespace(
        GetPageItemFromUuid=lambda uuid: host.invoke(document, "Document", "GetPageItemFromUuid", uuid)
    )
    lookup = resolve_identity(lookup_document, identity, document_id=identity.document_id, revision=revision)
    return {"uuid": identity.item_uuid, "capture": identity.uuid_status, "lookup": lookup.status,
            "lookup_detail": lookup.detail, "name": identity.human_name, "opacity": float(item.Opacity)}


def probe_uuid(host, directory, _args, result):
    output = directory / "probe-uuid.ai"
    with host.document() as document:
        item = rectangle(host, document)
        item.Name = "P0 UUID target"
        result["before"] = uuid_evidence(host, document, item, "before")
        item.Name = "P0 UUID renamed"
        item.Opacity = 61.0
        result["after_edit"] = uuid_evidence(host, document, item, "edited")
        duplicate = host.invoke(item, "PathItem", "Duplicate", item, host.constants["aiPlaceAfter"])
        duplicate.Name = item.Name
        result["duplicate"] = uuid_evidence(host, document, duplicate, "duplicated")
        result["after_duplicate"] = uuid_evidence(host, document, item, "duplicated")
        try:
            options = host.create("IllustratorSaveOptions")
        except host.com.com_error as error:
            result.update(save_route="direct_com_default_ai_options", ai_options_error=error_detail(error))
            host.invoke(document, "Document", "SaveAs", str(output))
        else:
            result["save_route"] = "direct_com_explicit_ai_options"
            options.PDFCompatible = True
            options.Compressed = False
            host.invoke(document, "Document", "SaveAs", str(output), options)
        result["saved_original"] = uuid_evidence(host, document, item, "saved")
        result["saved_duplicate"] = uuid_evidence(host, document, duplicate, "saved")
    result["ai_bytes"] = output.stat().st_size
    with host.document(reopen=output) as document:
        result["reopened"] = {}
        for key in ("saved_original", "saved_duplicate"):
            uuid = result[key]["uuid"]
            if uuid:
                try:
                    item = host.invoke(document, "Document", "GetPageItemFromUuid", uuid)
                    result["reopened"][key] = uuid_evidence(host, document, item, "reopened")
                except Exception as error:
                    result["reopened"][key] = {"error": error_detail(error)}
        result["reopened_items"] = [
            {"name": str(item.Name), "uuid": capture_identity("uuid-probe-document", "reopened", item).item_uuid}
            for item in host.items(document.PageItems, "PageItems")
        ]
    phases = ("before", "after_edit", "after_duplicate", "duplicate", "saved_original", "saved_duplicate")
    result["checks"] = {
        "native_lookup_before_save": all(result[key]["lookup"] == "native" for key in phases),
        "original_uuid_stable": result["before"]["uuid"] is not None and len({
            result[key]["uuid"] for key in ("before", "after_edit", "after_duplicate", "saved_original")
        }) == 1,
        "duplicate_distinct_with_same_name": result["duplicate"]["uuid"] is not None
        and result["duplicate"]["uuid"] != result["after_duplicate"]["uuid"]
        and result["duplicate"]["name"] == result["after_duplicate"]["name"],
        "duplicate_uuid_stable_after_save": result["duplicate"]["uuid"] == result["saved_duplicate"]["uuid"],
        "both_uuids_persist_after_close_reopen": all(
            (reopened := result["reopened"].get(key, {})).get("lookup") == "native"
            and reopened.get("uuid") == result[key]["uuid"]
            and reopened.get("opacity") == result[key]["opacity"]
            for key in ("saved_original", "saved_duplicate")
        ),
    }


def vector(value):
    coordinates = tuple(float(component) for component in value)
    if not all(math.isfinite(component) for component in coordinates):
        raise ValueError(f"Illustrator returned non-finite coordinates: {coordinates}")
    return coordinates


def error_pt(one, two, *, scale=1.0):
    return max(abs(a - b) * scale for a, b in zip(one, two, strict=True))


def probe_canvas(host, width, expected_scale, result):
    native = host.constants["aiDocumentCoordinateSystem"]
    artboard = host.constants["aiArtboardCoordinateSystem"]
    with host.document(width=width, height=300) as document:
        scale = float(document.ScaleFactor)
        result.update(scale_factor=scale, expected_scale_factor=expected_scale, page_origin=vector(document.PageOrigin),
                      document_ruler_origin=vector(document.RulerOrigin))
        boards = document.Artboards
        first = host.invoke(boards, "Artboards", "Item", 1)
        _, top, right, _ = vector(first.ArtboardRect)
        host.invoke(boards, "Artboards", "Add", (right + 32.0, top - 20.0, right + 192.0, top - 140.0))
        result["artboards"] = []
        frames = []
        for index, board in enumerate(host.items(boards, "Artboards")):
            host.invoke(boards, "Artboards", "SetActiveArtboardIndex", index)
            rect = vector(board.ArtboardRect)
            ruler = vector(board.RulerOrigin)
            frame = ArtboardCoordinates(rect, ruler_origin=ruler, scale_factor=scale)
            samples = []
            for point in ((0.0, 0.0), (25.125 * scale, 37.25 * scale)):
                predicted = frame.to_native(point)
                compact_point = (point[0] / scale, point[1] / scale)
                from_host = vector(host.invoke(document, "Document", "ConvertCoordinate", compact_point, artboard, native))
                host_return = vector(host.invoke(document, "Document", "ConvertCoordinate", predicted, native, artboard))
                samples.append({
                    "user_pt": point, "predicted_native": predicted, "com_native": from_host,
                    "com_artboard_return": host_return,
                    "roundtrip_error_pt": error_pt(frame.to_user(predicted), point),
                    "host_forward_error_pt": error_pt(predicted, from_host, scale=scale),
                    "host_inverse_error_pt": error_pt(host_return, compact_point, scale=scale),
                })
            frames.append(frame)
            result["artboards"].append({"index": index, "rect": rect, "ruler_origin": ruler, "samples": samples})

        frame = frames[-1]
        bounds = tuple(value * scale for value in (26.0, 33.0, 88.0, 59.0))
        x, y, right, bottom = frame.bounds_to_native(bounds)
        item = host.invoke(document.PathItems, "PathItems", "Rectangle", y, x, right - x, y - bottom, False)
        before = vector(item.GeometricBounds)
        degrees = 31.0
        host.invoke(item, "PathItem", "Rotate", degrees, True, False, False, False, host.constants["aiTransformCenter"])
        actual = vector(item.GeometricBounds)
        anchors = [vector(point.Anchor) for point in host.items(item.PathPoints, "PathPoints")]
        ax, ay = zip(*anchors)
        center = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
        rotated = ArtboardCoordinates(frame.artboard_rect, ruler_origin=frame.ruler_origin, scale_factor=scale,
                                      affine=Affine.rotation(-degrees, center))
        predicted = rotated.bounds_to_native(bounds)
        result["rotated_item"] = {
            "original_native_bounds": before, "predicted_native_bounds": predicted,
            "native_bounds": actual, "native_anchors": anchors,
            "original_bounds_error_pt": error_pt(before, (x, y, right, bottom), scale=scale),
            "anchor_envelope_error_pt": error_pt((min(ax), max(ay), max(ax), min(ay)), actual, scale=scale),
            "rotated_bounds_error_pt": error_pt(predicted, actual, scale=scale),
        }
    samples = [sample for board in result["artboards"] for sample in board["samples"]]
    checks = {
        "scale_factor": scale == expected_scale,
        "two_artboards": len(result["artboards"]) == 2,
        "model_roundtrip": all(sample["roundtrip_error_pt"] < TOLERANCE_PT for sample in samples),
        "com_conversion": all(max(sample["host_forward_error_pt"], sample["host_inverse_error_pt"]) < TOLERANCE_PT
                              for sample in samples),
        "rotated_envelope": all(result["rotated_item"][key] < TOLERANCE_PT for key in (
            "original_bounds_error_pt", "anchor_envelope_error_pt", "rotated_bounds_error_pt",
        )),
    }
    result.update(checks=checks, passed=all(checks.values()))


def probe_coords(host, _directory, _args, result):
    result["tolerance_pt"] = TOLERANCE_PT
    for name, width, scale in (("normal", 360, 1.0), ("large_canvas", 18000, 10.0)):
        result[name] = {}
        try:
            probe_canvas(host, width, scale, result[name])
        except Exception as error:
            result[name].update(passed=False, error=error_detail(error))
    result["checks"] = {name: result[name]["passed"] for name in ("normal", "large_canvas")}


EXPERIMENTS = {"AI-P0-1": probe_pdfx, "AI-P0-2": probe_uuid, "AI-P0-3": probe_coords}


def run_probes(args, report):
    if sys.platform != "win32":
        raise RuntimeError("Illustrator COM probing requires Windows")
    import pythoncom
    from win32com.client.dynamic import Dispatch

    typelib = args.install / "Plug-ins/Extensions/ScriptingSupport.aip"
    report["host"]["type_library"] = str(typelib)
    pythoncom.CoInitialize()
    try:
        host = Host(pythoncom, Dispatch, typelib)
        host.connect(args.attach_only, report["host"])
        version = str(host.app.Version)
        report["host"]["version"] = version
        if version != TARGET_VERSION:
            raise RuntimeError(f"Expected Illustrator {TARGET_VERSION}, observed {version}")
        with ExitStack() as stack:
            workspace = Path(stack.enter_context(tempfile.TemporaryDirectory(
                prefix="illustrator-p0-", ignore_cleanup_errors=True,
            )))
            stack.enter_context(host.setting("UserInteractionLevel", host.constants["aiDontDisplayAlerts"]))
            stack.enter_context(host.setting("CoordinateSystem", host.constants["aiDocumentCoordinateSystem"]))
            for experiment, probe in EXPERIMENTS.items():
                outcome = report["experiments"][experiment]
                try:
                    probe(host, workspace, args, outcome)
                    outcome["status"] = "passed" if all(outcome["checks"].values()) else "failed"
                except Exception as error:
                    outcome.update(status="error", error=error_detail(error))
        report["temporary_workspace_removed"] = not workspace.exists()
        if workspace.exists():
            report["retained_temporary_workspace"] = str(workspace)
    finally:
        pythoncom.CoUninitialize()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New JSON report path")
    parser.add_argument("--install", type=Path, default=Path(os.environ.get("ILLUSTRATOR_INSTALL", DEFAULT_INSTALL)))
    parser.add_argument("--attach-only", action="store_true", help="Use a running Illustrator COM object")
    parser.add_argument("--icc-profile", default="U.S. Web Coated (SWOP) v2")
    parser.add_argument("--output-condition", default="P0 SWOP coated test")
    parser.add_argument("--output-condition-id", default="CGATS TR 001")
    parser.add_argument("--pdfium", action="store_true", help="Cross-check the saved PDF page count")
    args = parser.parse_args()
    report = {"host": {"expected_version": TARGET_VERSION, "attach_only": args.attach_only},
              "experiments": {name: {"status": "not_run"} for name in EXPERIMENTS}}
    try:
        output = args.output.open("x", encoding="utf-8")
    except OSError as error:
        parser.exit(2, f"Could not create the report: {error}\n")
    with output:
        try:
            run_probes(args, report)
        except Exception as error:
            report["host"]["error"] = error_detail(error)
            code = 2
        else:
            code = 0 if all(experiment["status"] == "passed" for experiment in report["experiments"].values()) else 1
        report["exit_code"] = code
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    print(f"Illustrator P0 report: {args.output.resolve()} (exit {code})")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
