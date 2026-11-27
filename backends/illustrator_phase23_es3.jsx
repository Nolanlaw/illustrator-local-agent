    /* Injected inside the revision-pinned plan transaction. ExtendScript ES3. */
    function directItems(container) {
        var result = [], i;
        for (i = 0; i < container.pageItems.length; i++) {
            var child = container.pageItems[i];
            if (sameItem(child.parent, container)) result.push(child);
        }
        return result;
    }

    function stripAgentIds(item) {
        var children, i;
        item.note = String(item.note || "").replace(/(^|\r\n|\r|\n)agent_id:[^\r\n]*/g, "");
        if (item.typename === "GroupItem" || item.typename === "CompoundPathItem") {
            children = item.typename === "GroupItem" ? directItems(item) : item.pathItems;
            for (i = 0; i < children.length; i++) stripAgentIds(children[i]);
        }
    }

    function cloneInto(item, group) {
        var copy = item.duplicate(group, ElementPlacement.PLACEATEND);
        stripAgentIds(copy);
        return copy;
    }

    function consumeItem(item) {
        for (var i = 0; i < draft.pageItems.length; i++) {
            var child = draft.pageItems[i];
            if (ancestorsContain(child, item)) {
                var id = noteValue(child, "agent_id");
                if (id !== null) delete savedNotes["$" + id];
            }
        }
    }

    function replacement(item, result, metadata) {
        var key;
        result.note = metadata.note;
        result.name = metadata.name;
        for (key in resolved) if (owns(resolved, key) && resolved[key] === item) resolved[key] = result;
        for (key in outputs) if (owns(outputs, key) && outputs[key] === item) outputs[key] = result;
        for (var i = 0; i < protections.length; i++) if (protections[i] === item) protections[i] = result;
        return result;
    }

    function metadata(item) {
        return {note: String(item.note || ""), name: String(item.name || "")};
    }

    function groupAt(item) {
        var result = item.parent.groupItems.add();
        result.move(item, ElementPlacement.PLACEBEFORE);
        return result;
    }

    function actionOperands(selectors) {
        var selected = [], i, j, siblings, result = [], item, parent;
        for (i = 0; i < selectors.length; i++) {
            item = resolve(selectors[i]);
            guard(item);
            if (item.locked || item.hidden || item.editable === false) throw Error("Native action needs editable artwork");
            if (i === 0) parent = item.parent;
            if (!sameItem(parent, item.parent)) throw Error("Native action operands must share their parent");
            for (j = 0; j < selected.length; j++) if (sameItem(selected[j], item)) throw Error("Repeated action operand");
            selected.push(item);
        }
        siblings = directItems(parent);
        for (i = 0; i < siblings.length; i++) {
            for (j = 0; j < selected.length; j++) if (sameItem(siblings[i], selected[j])) result.push(siblings[i]);
        }
        if (result.length !== selected.length) throw Error("Could not confirm native stacking order");
        return result;
    }

    function selectAndRun(items, command) {
        draft.selection = null;
        for (var i = 0; i < items.length; i++) items[i].selected = true;
        app.executeMenuCommand(command);
        if (app.activeDocument && !sameItem(app.activeDocument, draft)) throw Error("Action changed the active document");
    }

    function artworkSignature(container) {
        var list = directItems(container), values = [], i, child;
        for (i = 0; i < list.length; i++) {
            child = list[i];
            values.push([child.typename, String(child.uuid || ""), String(child.geometricBounds),
                         child.typename === "GroupItem" ? artworkSignature(child) :
                         (child.typename === "PathItem" ? child.pathPoints.length : 0)]);
        }
        return encode(values);
    }

    function verifySubtree(item) {
        for (var i = 0; i < draft.pageItems.length; i++) {
            var entry = draft.pageItems[i];
            if (!ancestorsContain(entry, item)) continue;
            eachPaintedItem(entry, function (attrs, isText) {
                verifyPaint(attrs, isText, "fill", {});
                verifyPaint(attrs, isText, "stroke", {});
                if (isText && cfg.min_font_pt !== null && Number(attrs.size) * scale + 0.000001 < cfg.min_font_pt) {
                    throw Error("Applied text style is below work-order type size");
                }
            });
        }
    }

    function pathfinder(step) {
        var members = actionOperands(step.items), wrapper = groupAt(members[0]), work = wrapper.groupItems.add(), i;
        for (i = 0; i < members.length; i++) {
            if ((members[i].typename !== "PathItem" || !members[i].closed || members[i].clipping)
                    && members[i].typename !== "CompoundPathItem") throw Error("Pathfinder needs closed, unclipped paths");
            cloneInto(members[i], work);
        }
        var before = artworkSignature(wrapper);
        selectAndRun([work], step.action);
        selectAndRun(directItems(wrapper), "expandStyle");
        var changed = directItems(wrapper);
        if (!changed.length || artworkSignature(wrapper) === before) throw Error("No expanded Pathfinder result");
        verifySubtree(wrapper);
        if (!step.keep_originals) {
            for (i = 0; i < members.length; i++) {
                consumeItem(members[i]);
                members[i].remove();
            }
        }
        return wrapper;
    }

    function repeatArtwork(step, item) {
        var repeat = step.repeat, ratio = cfg.points_per_unit / scale, wrapper = groupAt(item);
        var bounds = item.geometricBounds, x = (bounds[0] + bounds[2]) / 2, y = (bounds[1] + bounds[3]) / 2;
        var i, j, copy, centerX, centerY, degrees, radians, count;
        item.move(wrapper, ElementPlacement.PLACEATBEGINNING);
        if (repeat.mode === "grid") {
            count = repeat.rows * repeat.columns;
            for (i = 0; i < repeat.rows; i++) for (j = 0; j < repeat.columns; j++) {
                if (i || j) cloneInto(item, wrapper).translate(j * repeat.step_x * ratio, -i * repeat.step_y * ratio);
            }
        } else if (repeat.mode === "radial") {
            count = repeat.copies;
            centerX = board[0] + repeat.center_x * ratio;
            centerY = board[1] - repeat.center_y * ratio;
            if (Math.abs(x - centerX) + Math.abs(y - centerY) < 0.000001) throw Error("Radial repeat needs a nonzero radius");
            for (i = 1; i < count; i++) {
                degrees = -repeat.sweep_degrees * i / (repeat.sweep_degrees === 360 ? count : count - 1);
                radians = degrees * Math.PI / 180;
                copy = cloneInto(item, wrapper);
                if (repeat.rotate_items) copy.rotate(degrees, true, true, true, true, Transformation.CENTER);
                copy.translate(centerX + (x - centerX) * Math.cos(radians) - (y - centerY) * Math.sin(radians) - x,
                               centerY + (x - centerX) * Math.sin(radians) + (y - centerY) * Math.cos(radians) - y);
            }
        } else {
            count = 2;
            var vertical = repeat.axis === "vertical";
            copy = cloneInto(item, wrapper);
            copy.resize(vertical ? -100 : 100, vertical ? 100 : -100, true, true, true, true, 100, Transformation.CENTER);
            copy.translate(vertical ? 2 * (board[0] + repeat.position * ratio - x) : 0,
                           vertical ? 0 : 2 * (board[1] - repeat.position * ratio - y));
        }
        if (directItems(wrapper).length !== count) throw Error("Native repeat count differs from the plan");
        verifySubtree(wrapper);
        return wrapper;
    }

    function colorKey(value) {
        if (!value || value.typename === "NoColor") return "";
        switch (value.typename) {
        case "CMYKColor": return encode(["CMYK", value.cyan, value.magenta, value.yellow, value.black]);
        case "RGBColor": return encode(["RGB", value.red, value.green, value.blue]);
        case "GrayColor": return encode(["GRAY", value.gray]);
        case "SpotColor": return encode(["SPOT", normalizedSpot(value.spot.name), value.tint]);
        }
        return null;
    }

    function variableWidth(item, step) {
        if (item.typename !== "PathItem" || !item.stroked) throw Error("A variable-width style needs a stroked path");
        var style = findNamed(draft.graphicStyles, step.graphic_style);
        if (!style) throw Error("Missing authored variable-width graphic style: " + step.graphic_style);
        var before = encode([colorKey(paint(item, false, "fill")), colorKey(paint(item, false, "stroke")),
                             item.strokeWidth, item.fillOverprint, item.strokeOverprint, item.opacity]);
        style.applyTo(item);
        var after = encode([colorKey(paint(item, false, "fill")), colorKey(paint(item, false, "stroke")),
                            item.strokeWidth, item.fillOverprint, item.strokeOverprint, item.opacity]);
        if (after !== before) throw Error("Width-profile carrier changed basic paint, stroke weight or opacity");
        verifySubtree(item);
        return item;
    }

    function assignObserved(object, property, value) {
        object[property] = value;
        var observed = object[property];
        if (typeof value === "number" ? Math.abs(Number(observed) - value) > 0.001 || !isFinite(Number(observed))
                                      : observed !== value) throw Error("Native readback failed for " + property);
    }

    function textStyle(item, step) {
        if (item.typename !== "TextFrame") throw Error("ATE style edits need a text frame");
        var range = item.textRange, character = step.character, paragraph = step.paragraph, style, attrs;
        if (paragraph) {
            if (paragraph.style_name !== null) {
                style = findNamed(draft.paragraphStyles, paragraph.style_name);
                if (!style) throw Error("Missing paragraph style: " + paragraph.style_name);
                style.applyTo(range, false);
            }
            attrs = range.paragraphAttributes;
            if (paragraph.justification !== null) {
                var alignments = {left: Justification.LEFT, center: Justification.CENTER,
                                  right: Justification.RIGHT, full: Justification.FULLJUSTIFY};
                assignObserved(attrs, "justification", alignments[paragraph.justification]);
            }
            if (paragraph.kinsoku !== null) assignObserved(attrs, "kinsoku", paragraph.kinsoku);
            if (paragraph.mojikumi !== null) assignObserved(attrs, "mojikumi", paragraph.mojikumi);
            if (paragraph.no_hyphenation !== null) assignObserved(attrs, "hyphenation", !paragraph.no_hyphenation);
        }
        if (character) {
            if (character.style_name !== null) {
                style = findNamed(draft.characterStyles, character.style_name);
                if (!style) throw Error("Missing character style: " + character.style_name);
                style.applyTo(range, false);
            }
            attrs = range.characterAttributes;
            if (character.font_name !== null) {
                attrs.textFont = app.textFonts.getByName(character.font_name);
                if (attrs.textFont.name !== character.font_name) throw Error("Native font readback failed");
            }
            if (character.size_pt !== null) assignObserved(attrs, "size", character.size_pt / scale);
            if (character.tracking !== null) assignObserved(attrs, "tracking", character.tracking);
            if (character.leading_pt !== null) {
                attrs.autoLeading = false;
                assignObserved(attrs, "leading", character.leading_pt / scale);
            }
        }
        verifySubtree(item);
        if (!step.outline) return item;
        if (item.nextFrame || item.previousFrame) throw Error("Outline threaded text only after separating its story");
        var info = metadata(item), layer = findNamed(draft.layers, step.backup_layer);
        if (layer && (layer.visible || !layer.locked || layer.printable)) throw Error("Backup layer name is in use");
        if (!layer) {
            layer = draft.layers.add();
            layer.name = step.backup_layer;
            layer.printable = false;
        }
        layer.locked = false;
        layer.visible = true;
        var backup = cloneInto(item, layer);
        if (String(backup.contents) !== String(item.contents)) throw Error("Editable text backup was incomplete");
        layer.visible = false;
        layer.locked = true;
        var outlines = item.createOutline();
        if (!outlines || outlines.typename !== "GroupItem") throw Error("No native text outline result");
        return replacement(item, outlines, info);
    }

    function recolor(step) {
        var updates = [], paintUpdates = {}, j, k, item, change, swatch, oldColor, key, target, alternate;
        for (j = 0; j < step.changes.length; j++) {
            change = step.changes[j];
            if (change.mode === "global_spot") {
                swatch = findNamed(draft.spots, change.name);
                if (!swatch || swatch.colorType !== ColorModel.SPOT) throw Error("Missing real spot: " + change.name);
                alternate = cmyk(change.color.space === "SPOT" ? change.color.alternate_cmyk : change.color.channels);
                var newName = change.color.space === "SPOT" ? change.color.name : change.name;
                var collision = findNamed(draft.spots, newName);
                if (collision && newName !== change.name) throw Error("Replacement spot name already exists");
                updates.push({spot: swatch, name: newName, color: alternate});
                paintUpdates["spot:" + normalizedSpot(change.name)] = swatch;
            } else {
                swatch = findNamed(draft.swatches, change.name);
                if (!swatch) throw Error("Missing swatch: " + change.name);
                oldColor = swatch.color;
                key = colorKey(oldColor);
                if (!key || oldColor.typename === "SpotColor" || owns(paintUpdates, "solid:" + key)) {
                    throw Error("Use distinct solid swatches or the global_spot recipe");
                }
                target = nativeColor(change.color);
                updates.push({swatch: swatch, color: target});
                paintUpdates["solid:" + key] = target;
            }
        }
        var affected = [];
        for (j = 0; j < draft.pageItems.length; j++) {
            item = draft.pageItems[j];
            eachPaintedItem(item, function (attrs, isText) {
                var roles = ["fill", "stroke"];
                for (var r = 0; r < roles.length; r++) {
                    var role = roles[r], ink = paint(attrs, isText, role);
                    if (!ink) continue;
                    var sourceKey = ink.typename === "SpotColor" ? "spot:" + normalizedSpot(ink.spot.name) :
                                    "solid:" + colorKey(ink);
                    if (!owns(paintUpdates, sourceKey)) continue;
                    guard(item);
                    affected.push({attrs: attrs, isText: isText, role: role,
                                   replace: ink.typename !== "SpotColor", target: paintUpdates[sourceKey]});
                }
            });
        }
        for (k = 0; k < updates.length; k++) {
            var update = updates[k], native = update.spot || update.swatch;
            native.color = update.color;
            if (update.spot) native.name = update.name;
            if (colorKey(native.color) !== colorKey(update.color) || (update.spot && native.name !== update.name)) {
                throw Error("Swatch readback failed");
            }
        }
        for (k = 0; k < affected.length; k++) {
            var entry = affected[k];
            if (entry.replace) entry.attrs[entry.role + "Color"] = entry.target;
            verifyPaint(entry.attrs, entry.isText, entry.role, {});
            if (entry.replace && colorKey(paint(entry.attrs, entry.isText, entry.role)) !== colorKey(entry.target)) {
                throw Error("Recolored artwork did not retain the requested paint");
            }
        }
    }

    function relink(item, path) {
        var file = new File(path);
        if (!file.exists || item.typename !== "PlacedItem") throw Error("Relink requires an existing file and a placed image");
        item.relink(file);
        if (!item.file || item.file.fsName.toLowerCase() !== file.fsName.toLowerCase()) throw Error("Relink readback failed");
    }

    function linkOrEmbed(item, step) {
        if (item.typename !== "PlacedItem") throw Error("Only a placed image can be relinked or embedded");
        if (step.path !== null) relink(item, step.path);
        if (step.mode === "relink") return item;
        var info = metadata(item), wrapper = groupAt(item);
        item.move(wrapper, ElementPlacement.PLACEATBEGINNING);
        item.embed();
        var items = directItems(wrapper);
        if (!items.length) throw Error("Embed did not create artwork");
        for (var i = 0; i < items.length; i++) {
            if (items[i].typename === "PlacedItem") throw Error("Embed left the image linked");
            stripAgentIds(items[i]);
        }
        return replacement(item, wrapper, info);
    }

    function vectorize(item, step) {
        if (item.typename !== "PlacedItem" && item.typename !== "RasterItem") throw Error("Image Trace needs an image");
        var info = metadata(item), parent = item.parent, wrapper = groupAt(item), input = item;
        if (step.keep_source) {
            input = cloneInto(item, wrapper);
            // The editable source stays in a hidden sibling layer/group.
            item.hidden = true;
            stripAgentIds(item);
        } else input.move(wrapper, ElementPlacement.PLACEATBEGINNING);
        var plugin = input.trace();
        app.redraw();
        if (!plugin || !plugin.tracing || !plugin.tracing.tracingOptions.loadFromPreset(step.preset)) {
            throw Error("Missing or inapplicable Image Trace preset: " + step.preset);
        }
        app.redraw();
        var expanded = plugin.tracing.expandTracing(false);
        if (!expanded || expanded.typename !== "GroupItem" || !directItems(expanded).length) {
            throw Error("Image Trace did not expand into editable vectors");
        }
        if (!sameItem(expanded.parent, wrapper)) expanded.move(wrapper, ElementPlacement.PLACEATEND);
        stripAgentIds(expanded);
        verifySubtree(wrapper);
        return replacement(item, wrapper, info);
    }

    function blendEnvelope(step) {
        var items = actionOperands(step.items), making = step.mode === "blend_make" || step.mode === "envelope_make_top_object";
        var i, container = groupAt(items[0]), result;
        if (making) {
            for (i = 0; i < items.length; i++) {
                consumeItem(items[i]);
                items[i].move(container, ElementPlacement.PLACEATEND);
                stripAgentIds(items[i]);
            }
        } else {
            var live = items[0], children;
            if (live.typename === "GroupItem") {
                children = directItems(live);
                if (children.length !== 1) throw Error("Expected one live blend/envelope inside the group");
                live = children[0];
            }
            if (live.typename !== "PluginItem") throw Error("Expand/release needs a native live blend or envelope");
            consumeItem(items[0]);
            live.move(container, ElementPlacement.PLACEATEND);
            if (items[0] !== live) items[0].remove();
            stripAgentIds(live);
            items = [live];
        }
        var before = artworkSignature(container);
        selectAndRun(items, step.action);
        result = directItems(container);
        if (!result.length || artworkSignature(container) === before) throw Error("Native blend/envelope action produced no change");
        if (making && (result.length !== 1 || result[0].typename !== "PluginItem")) {
            throw Error("No native live blend/envelope was observed");
        }
        verifySubtree(container);
        return container;
    }

    var batchReadback = [];

    function applyVariant(step) {
        var i, entry, item, expected;
        if (step.dataset !== null) {
            guard(null);
            var dataset = findNamed(draft.dataSets, step.dataset);
            if (!dataset) throw Error("No native dataset named " + step.dataset);
            dataset.display();
        } else {
            for (i = 0; i < step.bindings.length; i++) {
                entry = step.bindings[i];
                item = resolve(entry.target);
                guard(item);
                if (entry.kind === "text") {
                    if (item.typename !== "TextFrame") throw Error("Text binding needs a text frame");
                    item.contents = entry.value;
                } else if (entry.kind === "visibility") {
                    item.hidden = !entry.value;
                } else {
                    relink(item, entry.value);
                }
                verifySubtree(item);
            }
            for (i = 0; i < step.bindings.length; i++) {
                entry = step.bindings[i];
                expected = entry.kind === "image" ? new File(entry.value).fsName : entry.value;
                batchReadback.push({signature: stamp(resolve(entry.target)), kind: entry.kind, expected: expected});
            }
        }
    }

    function batchInventory() {
        var i, j, item, entry, match, actual, links = [], fonts = [];
        for (i = 0; i < batchReadback.length; i++) {
            entry = batchReadback[i];
            match = null;
            for (j = 0; j < draft.pageItems.length; j++) {
                item = draft.pageItems[j];
                if (stamp(item) !== entry.signature) continue;
                if (match) throw Error("Ambiguous batch binding on reopen");
                match = item;
            }
            if (!match) throw Error("Batch binding was lost on reopen");
            actual = entry.kind === "image" ? match.file.fsName : (entry.kind === "text" ? match.contents : !match.hidden);
            if (actual !== entry.expected) throw Error("Reopened batch binding differs from the requested value");
        }
        for (i = 0; i < draft.placedItems.length; i++) links.push(String(draft.placedItems[i].file.fsName));
        for (i = 0; i < draft.textFrames.length; i++) {
            eachPaintedItem(draft.textFrames[i], function (attrs) {
                if (attrs.textFont && !contains(fonts, attrs.textFont.name)) fonts.push(String(attrs.textFont.name));
            });
        }
        return {links: links, fonts: fonts};
    }

    function phase23Edit(step, item) {
        switch (step.op) {
        case "boolean_pathfinder": return pathfinder(step);
        case "offset_path": item.applyEffect(step.effect_xml[String(scale)]); return item;
        case "create_repeat": return repeatArtwork(step, item);
        case "apply_variable_stroke_profile": return variableWidth(item, step);
        case "edit_text_style_ate": return textStyle(item, step);
        case "recolor_swatches": recolor(step); return null;
        case "relink_or_embed_image": return linkOrEmbed(item, step);
        case "image_trace_expand": return vectorize(item, step);
        case "manage_blend_or_envelope": return blendEnvelope(step);
        case "batch_variant": applyVariant(step); return null;
        default: throw Error("Unknown compiled operation");
        }
    }
