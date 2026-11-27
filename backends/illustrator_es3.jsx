/* One Illustrator transaction against a disposable copy of a saved source. */
(function (cfg) {
    function owns(object, key) {
        return Object.prototype.hasOwnProperty.call(object, key);
    }

    function quote(value) {
        return '"' + value.replace(/["\\\x00-\x1f\x7f-\uffff]/g, function (character) {
            return "\\u" + ("0000" + character.charCodeAt(0).toString(16)).slice(-4);
        }) + '"';
    }

    function encode(value) {
        if (value == null) return "null";
        if (typeof value === "string") return quote(value);
        if (typeof value === "boolean" || typeof value === "number") return String(value);
        var parts = [], key, i;
        if (Object.prototype.toString.call(value) === "[object Array]") {
            for (i = 0; i < value.length; i++) parts.push(encode(value[i]));
            return "[" + parts.join(",") + "]";
        }
        for (key in value) {
            if (owns(value, key)) parts.push(quote(key) + ":" + encode(value[key]));
        }
        return "{" + parts.join(",") + "}";
    }

    function contains(values, value) {
        for (var i = 0; i < values.length; i++) if (values[i] === value) return true;
        return false;
    }

    function errorMessage(error) {
        return String(error && (error.message || error.description) || error);
    }

    function sameItem(left, right) {
        return left === right || (left && right && left.uuid && left.uuid === right.uuid);
    }

    function normalizedSpot(name) {
        return name.replace(/^\s+|\s+$/g, "").toLowerCase();
    }

    function noteValue(item, key) {
        var lines = String(item.note || "").split(/\r\n|\r|\n/), prefix = key + ":", value = null, i;
        for (i = 0; i < lines.length; i++) {
            if (lines[i].indexOf(prefix) !== 0) continue;
            if (value !== null) throw Error("Duplicate metadata marker " + key);
            value = lines[i].slice(prefix.length);
        }
        return value;
    }

    function setNoteValue(item, key, value) {
        var note = String(item.note || ""), pattern = new RegExp("(^|\\r\\n|\\r|\\n)" + key + ":[^\\r\\n]*");
        if (noteValue(item, key) !== null) {
            note = note.replace(pattern, function (line, newline) { return newline + key + ":" + value; });
        } else {
            note += (note && !/[\r\n]$/.test(note) ? "\n" : "") + key + ":" + value;
        }
        item.note = note;
        if (noteValue(item, key) !== value) throw Error("Illustrator did not retain metadata " + key);
    }

    function findNamed(collection, name) {
        var result = null, i;
        for (i = 0; i < collection.length; i++) {
            if (collection[i].name !== name) continue;
            if (result) throw Error("Ambiguous name " + name);
            result = collection[i];
        }
        return result;
    }

    var draft = null, ownsDraft = false, source = null, outputs = {}, resolved = {}, protections = [];
    var savedSteps = [], savedNotes = {};
    var board, scale, stepName = "prepare", report, i;
    var oldCoordinates = app.coordinateSystem, oldInteraction = app.userInteractionLevel;

    function findAgentId(agentId) {
        var match = null, item, j;
        for (j = 0; j < draft.pageItems.length; j++) {
            item = draft.pageItems[j];
            if (noteValue(item, "agent_id") !== agentId) continue;
            if (match) throw Error("Ambiguous agent_id " + agentId);
            match = item;
        }
        return match;
    }

    function stamp(item) {
        var path = [], bounds = item.geometricBounds, node = item, i, rounded = [];
        for (i = 0; i < 4; i++) rounded.push(Math.round(bounds[i] * 100000));
        while (node && node.typename !== "Document") {
            path.push([String(node.typename), String(node.name || ""), Number(node.zOrderPosition || 0)]);
            node = node.parent;
        }
        return encode([path, rounded, String(item.note || ""), item.typename === "TextFrame" ? item.contents : ""]);
    }

    function resolve(selector) {
        var item, signature, result = null, j;
        if (owns(selector, "$ref")) {
            result = outputs["$" + selector.$ref];
            if (!result) throw Error("Step did not produce artwork " + selector.$ref);
            return result;
        }
        var key = owns(selector, "agent_id") ? "agent:" + selector.agent_id : "uuid:" + selector.item_uuid;
        if (owns(resolved, key)) return resolved[key];
        if (owns(selector, "agent_id")) {
            result = findAgentId(selector.agent_id);
            if (!result) throw Error("No item has agent_id " + selector.agent_id);
        } else {
            if (!source) throw Error("UUID needs the original saved document's live session or a persistent agent_id");
            item = source.getPageItemFromUuid(selector.item_uuid);
            if (!item || String(item.uuid).toLowerCase() !== selector.item_uuid.toLowerCase()) {
                throw Error("UUID is stale " + selector.item_uuid);
            }
            // Match the saved artwork's hierarchy and geometry, never the reopened UUID.
            signature = stamp(item);
            for (j = 0; j < draft.pageItems.length; j++) {
                if (stamp(draft.pageItems[j]) !== signature) continue;
                if (result) throw Error("UUID cannot be matched uniquely in the saved copy");
                result = draft.pageItems[j];
            }
            if (!result) throw Error("UUID's live artwork does not match the saved copy");
        }
        resolved[key] = result;
        return result;
    }

    function ancestorsContain(item, ancestor) {
        while (item && item.typename !== "Document") {
            if (sameItem(item, ancestor)) return true;
            item = item.parent;
        }
        return false;
    }

    function eachPaintedItem(item, callback) {
        var i, characters;
        if (item.typename === "PathItem") callback(item, false);
        if (item.typename === "CompoundPathItem") {
            for (i = 0; i < item.pathItems.length; i++) callback(item.pathItems[i], false);
        }
        if (item.typename === "TextFrame") {
            characters = item.textRange.characters;
            for (i = 0; i < characters.length; i++) callback(characters[i].characterAttributes, true);
        }
    }

    function paint(attrs, isText, role) {
        if (!isText && !attrs[role === "fill" ? "filled" : "stroked"]) return null;
        var value = attrs[role + "Color"];
        return value && value.typename !== "NoColor" ? value : null;
    }

    function overprintKey(role, isText) {
        return isText ? (role === "fill" ? "overprintFill" : "overprintStroke") : role + "Overprint";
    }

    function protectedInk(color) {
        return color && color.typename === "SpotColor" && contains(cfg.protected_spots, normalizedSpot(color.spot.name));
    }

    function directlyProtected(item) {
        if (noteValue(item, "dieline_locked") === "1") return true;
        for (var j = 0; j < protections.length; j++) {
            if (sameItem(protections[j], item)) return true;
        }
        if (cfg.protected_spots.length === 0) return false;
        var protectedSpot = false;
        eachPaintedItem(item, function (attrs, isText) {
            if (protectedInk(paint(attrs, isText, "fill")) || protectedInk(paint(attrs, isText, "stroke"))) {
                protectedSpot = true;
            }
        });
        return protectedSpot;
    }

    function guard(item) {
        if (contains(cfg.authorized_steps, stepName)) return;
        for (var j = 0; j < draft.pageItems.length; j++) {
            var observed = draft.pageItems[j];
            if ((!item || ancestorsContain(item, observed) || ancestorsContain(observed, item)) &&
                    directlyProtected(observed)) throw Error("Dieline lock blocks " + stepName);
        }
    }

    function cmyk(channels) {
        var value = new CMYKColor();
        value.cyan = channels[0]; value.magenta = channels[1];
        value.yellow = channels[2]; value.black = channels[3];
        return value;
    }

    function nativeColor(spec) {
        if (spec === null) return new NoColor();
        var value, spot;
        if (spec.space === "CMYK") {
            if (draft.documentColorSpace !== DocumentColorSpace.CMYK) throw Error("CMYK requires a CMYK document");
            return cmyk(spec.channels);
        }
        if (spec.space === "RGB") {
            if (draft.documentColorSpace !== DocumentColorSpace.RGB) throw Error("RGB requires an RGB document");
            value = new RGBColor();
            value.red = spec.channels[0]; value.green = spec.channels[1]; value.blue = spec.channels[2];
            return value;
        }
        if (spec.space === "GRAY") {
            value = new GrayColor();
            value.gray = spec.black_percent;
            return value;
        }
        spot = findNamed(draft.spots, spec.name);
        if (!spot) {
            if (!spec.alternate_cmyk || draft.documentColorSpace !== DocumentColorSpace.CMYK) {
                throw Error("New spot requires a CMYK document and alternate_cmyk: " + spec.name);
            }
            spot = draft.spots.add();
            spot.name = spec.name;
            spot.colorType = ColorModel.SPOT;
            spot.color = cmyk(spec.alternate_cmyk);
        }
        if (spot.colorType !== ColorModel.SPOT || spot.name !== spec.name) throw Error("Expected a real spot: " + spec.name);
        if (spec.alternate_cmyk) {
            var alt = spot.color, values = [alt.cyan, alt.magenta, alt.yellow, alt.black];
            if (alt.typename !== "CMYKColor") throw Error("Existing spot has another alternate color space: " + spec.name);
            for (var i = 0; i < 4; i++) {
                if (Math.abs(values[i] - spec.alternate_cmyk[i]) > 0.001) {
                    throw Error("Existing spot has a different CMYK alternate: " + spec.name);
                }
            }
        }
        value = new SpotColor();
        value.spot = spot;
        value.tint = spec.tint_percent;
        return value;
    }

    function verifyPaint(attrs, isText, role, patch) {
        var color = paint(attrs, isText, role), flag = role + "_overprint";
        var overprint = attrs[overprintKey(role, isText)] === true, white = false, space, tac, rule, name;
        if (owns(patch, flag) && color && overprint !== patch[flag]) throw Error("Native " + role + " overprint mismatch");
        if (!color) {
            if (patch[flag] === true || (owns(patch, role) && patch[role] !== null)) {
                throw Error("Expected painted " + role);
            }
            return;
        }
        if (owns(patch, role) && patch[role] === null) throw Error("Native " + role + " removal mismatch");
        switch (color.typename) {
        case "CMYKColor":
            space = "CMYK";
            tac = color.cyan + color.magenta + color.yellow + color.black;
            white = tac === 0;
            if (cfg.max_tac_percent !== null && tac > cfg.max_tac_percent + 0.000001) throw Error("TAC exceeds work order");
            break;
        case "RGBColor":
            space = "RGB";
            white = color.red === 255 && color.green === 255 && color.blue === 255;
            break;
        case "GrayColor":
            space = "GRAY";
            white = color.gray === 0;
            break;
        case "SpotColor":
            space = "SPOT";
            name = normalizedSpot(color.spot.name);
            rule = cfg.spot_rules["$" + name];
            if (rule && (rule.overprint !== overprint || (rule.stroke_only && role !== "stroke"))) {
                throw Error("Spot violates work-order overprint rule: " + color.spot.name);
            }
            break;
        default:
            throw Error("Unsupported native paint on edited " + role + ": " + color.typename);
        }
        if (!contains(cfg.color_spaces, space)) throw Error("Native " + space + " is outside the work order");
        if (cfg.forbid_white_overprint && white && overprint) throw Error("Process white cannot overprint");
        if (role === "stroke") {
            var width = Number(isText ? attrs.strokeWeight : attrs.strokeWidth) * scale;
            if (!(width + 0.000001 >= cfg.min_stroke_pt)) throw Error("Native stroke is below work-order width");
        }
    }

    function applyStyle(item, patch) {
        var isText, attrs, j, role, flag, shapeFlag, ink, hasPaintPatch = false;
        if (owns(patch, "opacity_percent")) item.opacity = patch.opacity_percent;
        for (var key in patch) {
            if (owns(patch, key) && key !== "opacity_percent") hasPaintPatch = true;
        }
        if (!hasPaintPatch) return;
        isText = item.typename === "TextFrame";
        if (!isText && item.typename !== "PathItem" && item.typename !== "CompoundPathItem") {
            throw Error("Paint requires a path or text frame");
        }
        attrs = isText ? item.textRange.characterAttributes :
            (item.typename === "CompoundPathItem" ? item.pathItems[0] : item);
        if (owns(patch, "stroke_width_pt")) {
            attrs[isText ? "strokeWeight" : "strokeWidth"] = patch.stroke_width_pt / scale;
        }
        for (j = 0; j < 2; j++) {
            role = j === 0 ? "fill" : "stroke";
            flag = role + "_overprint";
            shapeFlag = role === "fill" ? "filled" : "stroked";
            if (owns(patch, role)) {
                ink = patch[role];
                attrs[role + "Color"] = nativeColor(ink);
                if (!isText) attrs[shapeFlag] = ink !== null;
                if (ink === null) attrs[overprintKey(role, isText)] = false;
            }
            if (owns(patch, flag)) attrs[overprintKey(role, isText)] = patch[flag];
        }
        eachPaintedItem(item, function (part, textAttributes) {
            verifyPaint(part, textAttributes, "fill", patch);
            verifyPaint(part, textAttributes, "stroke", patch);
        });
    }

    function positioned(step) {
        return [board[0] + step.position_pt[0] / scale, board[1] + step.position_pt[1] / scale];
    }

    function shape(step, ellipse) {
        var origin = positioned(step), width = step.size_pt[0] / scale, height = step.size_pt[1] / scale;
        var items = draft.activeLayer.pathItems;
        var result = ellipse ? items.ellipse(origin[1], origin[0], width, height) :
            items.rectangle(origin[1], origin[0], width, height);
        result.filled = false;
        result.stroked = false;
        return result;
    }

    /* PHASE23_FUNCTIONS */

    function edit(step) {
        var item = step.target ? resolve(step.target) : null, result = item, group, mask, o, j, attrs;
        if (item) guard(item);
        switch (step.op) {
        case "create_rect":
        case "create_ellipse":
            result = shape(step, step.op === "create_ellipse");
            if (step.style) applyStyle(result, step.style);
            break;
        case "create_text":
            result = step.size_pt ? draft.textFrames.areaText(shape(step, false)) : draft.textFrames.pointText(positioned(step));
            result.contents = step.contents.replace(/\r\n|\n/g, "\r");
            attrs = result.textRange.characterAttributes;
            if (step.font_name) {
                attrs.textFont = app.textFonts.getByName(step.font_name);
                if (attrs.textFont.name !== step.font_name) throw Error("Requested font was not applied");
            }
            attrs.size = step.font_size_pt / scale;
            o = {"fill": {"space": "GRAY", "black_percent": 100}};
            for (var prop in step.style || {}) if (owns(step.style, prop)) o[prop] = step.style[prop];
            applyStyle(result, o);
            break;
        case "set_style":
            applyStyle(item, step.style);
            break;
        case "set_overprint":
            o = {};
            if (step.fill !== null) o.fill_overprint = step.fill;
            if (step.stroke !== null) o.stroke_overprint = step.stroke;
            applyStyle(item, o);
            break;
        case "set_dieline_lock":
            if (step.dieline_style) applyStyle(item, step.dieline_style);
            setNoteValue(item, "dieline_locked", step.locked ? "1" : "0");
            break;
        case "apply_live_effect":
            item.applyEffect(step.effect_xml[String(scale)]);
            break;
        case "transform_item":
            var m = app.getIdentityMatrix(), values = step.matrix, unit = cfg.points_per_unit / scale;
            m.mValueA = values[0]; m.mValueB = -values[1]; m.mValueC = -values[2]; m.mValueD = values[3];
            m.mValueTX = values[4] * unit; m.mValueTY = -values[5] * unit;
            item.transform(m, true, true, true, true, step.stroke_scale_percent, Transformation.CENTER);
            if (step.stroke_scale_percent !== 100) {
                for (j = 0; j < draft.pageItems.length; j++) {
                    var member = draft.pageItems[j];
                    if (ancestorsContain(member, item)) eachPaintedItem(member, function (attrs, isText) {
                        verifyPaint(attrs, isText, "stroke", {});
                    });
                }
            }
            break;
        case "group_items":
            var members = [], parent;
            for (j = 0; j < step.items.length; j++) {
                item = resolve(step.items[j]);
                guard(item);
                if (j === 0) parent = item.parent;
                if (!sameItem(item.parent, parent)) throw Error("Group members must share their direct parent");
                for (var k = 0; k < members.length; k++) {
                    if (sameItem(item, members[k])) throw Error("Duplicate native group member");
                }
                members.push(item);
            }
            result = parent.groupItems.add();
            result.move(members[0], ElementPlacement.PLACEBEFORE);
            for (j = 0; j < members.length; j++) members[j].move(result, ElementPlacement.PLACEATEND);
            break;
        case "set_clip_mask":
            group = resolve(step.group); mask = resolve(step.mask);
            guard(group); guard(mask);
            if (group.typename !== "GroupItem" || mask.typename !== "PathItem" ||
                    !sameItem(mask.parent, group) || !mask.closed) throw Error("Mask must be a closed direct child path");
            for (j = 0; j < group.pathItems.length; j++) {
                var child = group.pathItems[j];
                if (sameItem(child.parent, group) && child.clipping && !sameItem(child, mask)) {
                    throw Error("Another path already clips this group");
                }
            }
            if (!step.enabled && !mask.clipping) throw Error("The supplied path is not the current mask");
            if (step.enabled) mask.move(group, ElementPlacement.PLACEATBEGINNING);
            mask.clipping = step.enabled;
            group.clipped = step.enabled;
            if (mask.clipping !== step.enabled || group.clipped !== step.enabled) throw Error("Clipping readback failed");
            result = group;
            break;
        case "apply_dataset_row":
            guard(null);
            o = findNamed(draft.dataSets, step.dataset_name);
            if (!o) throw Error("No native dataset named " + step.dataset_name);
            o.display();
            break;
        case "export_pdfx_preset":
            break;
        default:
            if (typeof phase23Edit !== "function") throw Error("Unknown compiled operation");
            result = phase23Edit(step, item);
            break;
        }
        if (result) {
            if (step.name != null) result.name = step.name;
            if (owns(cfg.agent_ids, stepName)) {
                var id = cfg.agent_ids[stepName], existing = findAgentId(id);
                if (existing && !sameItem(existing, result)) throw Error("agent_id already in use " + id);
                var currentId = noteValue(result, "agent_id");
                if (currentId !== null && currentId !== id) throw Error("The source already has another agent_id");
                setNoteValue(result, "agent_id", id);
            }
            outputs["$" + stepName] = result;
        }
        var agentId = result ? noteValue(result, "agent_id") : null;
        var lock = result ? noteValue(result, "dieline_locked") : null;
        if (agentId !== null) savedNotes["$" + agentId] = lock;
        savedSteps.push({"step_id": stepName, "agent_id": agentId, "dieline_locked": lock === "1"});
    }

    function prebind(selector) {
        for (var stepId in cfg.agent_ids) {
            if (owns(cfg.agent_ids, stepId) && cfg.agent_ids[stepId] === selector.agent_id) return;
        }
        if (!owns(selector, "$ref")) resolve(selector);
    }

    function verifyLinks() {
        for (var j = 0; j < draft.placedItems.length; j++) {
            var link = draft.placedItems[j].file;
            if (!link || !link.exists) throw Error("Missing linked artwork in the private copy");
        }
    }

    function openDraft(path) {
        var file = new File(path);
        draft = app.open(file);
        if (sameItem(draft, source) || draft.fullName.fsName.toLowerCase() !== file.fsName.toLowerCase()) {
            throw Error("Illustrator did not open the expected private file");
        }
        ownsDraft = true;
    }

    function saveDraft(pdf, outputPath) {
        var options, bleed;
        if (pdf) {
            if (!contains(app.PDFPresetsList, pdf.preset)) throw Error("PDF preset is not installed: " + pdf.preset);
            options = new PDFSaveOptions();
            options.pDFPreset = pdf.preset;
            options.pDFXStandard = PDFXStandard.PDFX42007;
            options.outputCondition = pdf.condition;
            options.outputConditionID = pdf.condition_id;
            options.bleedLink = false;
            bleed = pdf.bleed_pt / scale;
            options.bleedOffsetRect = [bleed, bleed, bleed, bleed];
            options.artboardRange = String(cfg.artboard_index + 1);
            options.preserveEditability = false;
            options.viewAfterSaving = false;
        } else {
            options = new IllustratorSaveOptions();
            options.pdfCompatible = true;
        }
        draft.saveAs(new File(outputPath || cfg.output), options);
    }

    try {
        app.userInteractionLevel = UserInteractionLevel.DONTDISPLAYALERTS;
        app.coordinateSystem = CoordinateSystem.DOCUMENTCOORDINATESYSTEM;
        var original = new File(cfg.source).fsName.toLowerCase();
        for (i = 0; i < app.documents.length; i++) {
            var opened = app.documents[i], openedPath = null;
            try { openedPath = opened.fullName.fsName.toLowerCase(); } catch (ignore) {}
            if (openedPath === original) {
                if (source) throw Error("Multiple open documents share the source path");
                source = opened;
            }
        }
        if (source && source.saved !== true) throw Error("Open source has unsaved changes");
        openDraft(cfg.draft);
        if (cfg.artboard_index >= draft.artboards.length) throw Error("Artboard index outside the document");
        var colorSpace = draft.documentColorSpace === DocumentColorSpace.CMYK ? "CMYK" : "RGB";
        if (!contains(cfg.color_spaces, colorSpace)) throw Error("Document color mode is outside the work order");
        draft.artboards.setActiveArtboardIndex(cfg.artboard_index);
        board = draft.artboards[cfg.artboard_index].artboardRect;
        scale = Number(draft.scaleFactor || 1);
        if (scale !== 1 && scale !== 10) throw Error("Unsupported Illustrator canvas scale " + scale);
        for (i = 0; i < cfg.protected_items.length; i++) protections.push(resolve(cfg.protected_items[i]));
        for (i = 0; i < cfg.steps.length; i++) {
            var step = cfg.steps[i], j;
            stepName = step.step_id;
            if (step.target) prebind(step.target);
            if (step.group) { prebind(step.group); prebind(step.mask); }
            if (step.items) for (j = 0; j < step.items.length; j++) prebind(step.items[j]);
            if (step.bindings) for (j = 0; j < step.bindings.length; j++) prebind(step.bindings[j].target);
        }
        for (i = 0; i < cfg.steps.length; i++) {
            stepName = cfg.steps[i].step_id;
            edit(cfg.steps[i]);
        }
        stepName = "save";
        verifyLinks();
        var pdf = cfg.steps[cfg.steps.length - 1].pdf;
        saveDraft(pdf);
        if (!pdf) {
            stepName = "reopen";
            draft.close(SaveOptions.DONOTSAVECHANGES);
            draft = null;
            ownsDraft = false;
            openDraft(cfg.output);
            verifyLinks();
            for (var noteKey in savedNotes) {
                if (!owns(savedNotes, noteKey)) continue;
                var savedItem = findAgentId(noteKey.slice(1));
                if (!savedItem || noteValue(savedItem, "dieline_locked") !== savedNotes[noteKey]) {
                    throw Error("Persistent artwork metadata was lost on reopen: " + noteKey.slice(1));
                }
            }
        }
        var delivery = null;
        if (cfg.batch_pdf) {
            stepName = "read_back_variant";
            delivery = batchInventory();
            stepName = "export_print_pdf";
            saveDraft(cfg.batch_pdf, cfg.batch_pdf.path);
        }
        report = {"ok": true, "steps": savedSteps, "reopened_ai": !pdf,
                  "scale_factor": scale, "illustrator_version": String(app.version)};
        if (delivery) {
            report.links = delivery.links;
            report.fonts = delivery.fonts;
        }
    } catch (error) {
        report = {"ok": false, "failed_step": stepName, "error": errorMessage(error), "rolled_back": !draft || ownsDraft};
    } finally {
        try {
            if (ownsDraft) draft.close(SaveOptions.DONOTSAVECHANGES);
        } catch (closeError) {
            report = {"ok": false, "failed_step": stepName, "error": errorMessage(closeError), "rolled_back": false};
        }
        try {
            app.coordinateSystem = oldCoordinates;
            app.userInteractionLevel = oldInteraction;
        } catch (restoreError) {
            report = {"ok": false, "failed_step": stepName, "error": errorMessage(restoreError), "rolled_back": false};
        }
    }
    return encode(report);
})(__VECTOR_OP_PLAN_CONFIG__)
