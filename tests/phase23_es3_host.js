/* Minimal Illustrator object model for Windows Script Host conformance tests. */
var events = [], serial = 0, saved = {}, rejectPathfinder = false;
var SaveOptions = {DONOTSAVECHANGES: 0}, CoordinateSystem = {DOCUMENTCOORDINATESYSTEM: 1};
var UserInteractionLevel = {DONTDISPLAYALERTS: 1}, DocumentColorSpace = {CMYK: 1, RGB: 2};
var ElementPlacement = {PLACEBEFORE: 1, PLACEATEND: 2, PLACEATBEGINNING: 3};
var Transformation = {CENTER: 0}, PDFXStandard = {PDFX42007: 7}, ColorModel = {SPOT: 1};
var Justification = {LEFT: 1, CENTER: 2, RIGHT: 3, FULLJUSTIFY: 4};

function File(path) { this.fsName = path; this.exists = true; }
function IllustratorSaveOptions() { this.pdfCompatible = false; }
function PDFSaveOptions() {}
function CMYKColor() { this.typename = "CMYKColor"; this.cyan = this.magenta = this.yellow = this.black = 0; }
function RGBColor() { this.typename = "RGBColor"; this.red = this.green = this.blue = 0; }
function GrayColor() { this.typename = "GrayColor"; this.gray = 0; }
function NoColor() { this.typename = "NoColor"; }
function SpotColor() { this.typename = "SpotColor"; }

function detach(item) {
    var items = item.parent.pageItems;
    for (var index = 0; index < items.length; index++) {
        if (items[index] === item) { items.splice(index, 1); return; }
    }
}

function refresh(doc) {
    doc.pageItems.length = doc.placedItems.length = doc.textFrames.length = 0;
    function visit(parent) {
        for (var i = 0; i < parent.pageItems.length; i++) {
            var child = parent.pageItems[i];
            child.zOrderPosition = i;
            doc.pageItems.push(child);
            if (child.typename === "PlacedItem") doc.placedItems.push(child);
            if (child.typename === "TextFrame") doc.textFrames.push(child);
            if (child.pageItems) visit(child);
        }
    }
    for (var j = 0; j < doc.layers.length; j++) visit(doc.layers[j]);
}

function installCollections(container, doc) {
    container.pageItems = [];
    container.groupItems = {add: function () { return makeArt("GroupItem", container, doc); }};
    container.pathItems = [];
}

function makeArt(kind, parent, doc) {
    var item = {typename: kind, name: "", uuid: "uuid-" + (++serial), note: "", parent: parent,
                geometricBounds: [20, -20, 40, -40], opacity: 100, hidden: false, locked: false,
                editable: true, selected: false};
    item.move = function (dest, place) {
        detach(item);
        var parent = place === ElementPlacement.PLACEBEFORE ? dest.parent : dest, index;
        item.parent = parent;
        if (place === ElementPlacement.PLACEBEFORE) {
            for (index = 0; index < parent.pageItems.length; index++) if (parent.pageItems[index] === dest) break;
            parent.pageItems.splice(index, 0, item);
        } else if (place === ElementPlacement.PLACEATBEGINNING) parent.pageItems.unshift(item);
        else parent.pageItems.push(item);
        refresh(doc);
        return item;
    };
    item.remove = function () { detach(item); refresh(doc); };
    item.duplicate = function (dest, place) {
        var clone = makeArt(kind, dest, doc);
        clone.note = item.note;
        clone.name = item.name;
        clone.geometricBounds = item.geometricBounds.slice(0);
        if (kind === "PathItem") {
            clone.filled = item.filled; clone.stroked = item.stroked;
            clone.fillColor = item.fillColor; clone.strokeColor = item.strokeColor;
            clone.fillOverprint = item.fillOverprint; clone.strokeOverprint = item.strokeOverprint;
            clone.strokeWidth = item.strokeWidth;
        } else if (kind === "TextFrame") clone.contents = item.contents;
        else if (kind === "PlacedItem") clone.file = item.file;
        for (var i = 0; item.pageItems && i < item.pageItems.length; i++) item.pageItems[i].duplicate(clone, place);
        clone.move(dest, place);
        return clone;
    };
    item.translate = function (x, y) {
        var b = item.geometricBounds;
        item.geometricBounds = [b[0] + x, b[1] + y, b[2] + x, b[3] + y];
        events.push("translate");
    };
    item.resize = function (x, y) { events.push("resize:" + x + "," + y); };
    item.rotate = function (values) { events.push("rotate:" + values); };
    item.applyEffect = function (xml) { events.push("effect:" + xml); };
    if (kind === "PathItem") {
        var ink = new CMYKColor();
        ink.cyan = 30;
        item.filled = true; item.stroked = true; item.closed = true; item.clipping = false;
        item.fillColor = ink; item.strokeColor = ink; item.strokeWidth = 2.5;
        item.fillOverprint = item.strokeOverprint = false;
        item.pathPoints = [0, 1, 2, 3];
    } else if (kind === "GroupItem") {
        installCollections(item, doc);
    } else if (kind === "TextFrame") {
        var attributes = {textFont: {name: "ExampleFont"}, size: 14, fillColor: new GrayColor(),
                          strokeColor: new NoColor(), overprintFill: false, overprintStroke: false};
        item.contents = "Editable text";
        item.textRange = {characterAttributes: attributes, paragraphAttributes: {},
                          characters: [{characterAttributes: attributes}]};
        item.createOutline = function () {
            var outlined = makeArt("GroupItem", item.parent, doc);
            makeArt("PathItem", outlined, doc);
            item.remove();
            events.push("outline");
            return outlined;
        };
    } else if (kind === "PlacedItem") {
        item.file = new File("C:/fixture/old.png");
        item.relink = function (file) { item.file = file; events.push("relink:" + file.fsName); };
        item.embed = function () {
            makeArt("RasterItem", item.parent, doc);
            item.remove();
            events.push("embed");
        };
    }
    if (kind === "PlacedItem" || kind === "RasterItem") {
        item.trace = function () {
            var plugin = makeArt("PluginItem", item.parent, doc);
            item.remove();
            plugin.tracing = {
                tracingOptions: {loadFromPreset: function (name) { events.push("preset:" + name); return true; }},
                expandTracing: function () {
                    var expanded = makeArt("GroupItem", plugin.parent, doc);
                    makeArt("PathItem", expanded, doc);
                    plugin.remove();
                    events.push("expand-tracing");
                    return expanded;
                }
            };
            return plugin;
        };
    }
    parent.pageItems.push(item);
    refresh(doc);
    return item;
}

function makeDocument(file) {
    var doc = {typename: "Document", fullName: file, saved: true, documentColorSpace: DocumentColorSpace.CMYK,
               artboards: [{artboardRect: [0, 0, 144, -144]}], scaleFactor: 1, layers: [],
               pageItems: [], placedItems: [], textFrames: [], graphicStyles: [], paragraphStyles: [],
               characterStyles: [], dataSets: [], spots: [], swatches: []};
    doc.artboards.setActiveArtboardIndex = function (index) {};
    doc.layers.add = function () {
        var layer = {typename: "Layer", name: "Mock layer", parent: doc, visible: true, locked: false, printable: true};
        installCollections(layer, doc);
        layer.pathItems = {rectangle: function () { return makeArt("PathItem", layer, doc); },
                           ellipse: function () { return makeArt("PathItem", layer, doc); }};
        doc.layers.push(layer);
        return layer;
    };
    doc.textFrames.pointText = function () { return makeArt("TextFrame", doc.activeLayer, doc); };
    doc.textFrames.areaText = function (path) { return makeArt("TextFrame", doc.activeLayer, doc); };
    doc.saveAs = function (output, options) {
        doc.fullName = output;
        saved[output.fsName] = doc;
        events.push("save:" + output.fsName);
    };
    doc.close = function () { app.documents.length = 0; app.activeDocument = null; events.push("close"); };
    doc.activeLayer = doc.layers.add();
    var kinds = {"p1": "PathItem", "p2": "PathItem", "repeat": "PathItem", "width": "PathItem",
                 "link": "PlacedItem", "raster": "RasterItem", "label": "TextFrame"};
    for (var id in kinds) {
        if (!Object.prototype.hasOwnProperty.call(kinds, id)) continue;
        var art = makeArt(kinds[id], doc.activeLayer, doc);
        art.note = "agent_id:" + id;
        art.name = id;
    }
    doc.swatches.push({name: "Old Ink", color: doc.pageItems[0].fillColor});
    var spot = {name: "Brand Spot", color: doc.pageItems[0].fillColor, colorType: ColorModel.SPOT};
    var spotPaint = new SpotColor();
    spotPaint.spot = spot; spotPaint.tint = 40;
    doc.pageItems[0].fillColor = spotPaint;
    doc.spots.push(spot);
    doc.graphicStyles.push({name: "Width Profile Carrier", applyTo: function (target) {
        events.push("width-profile:" + target.name);
    }});
    doc.paragraphStyles.push({name: "Print Heading", applyTo: function () { events.push("paragraph-style"); }});
    doc.characterStyles.push({name: "Print Text", applyTo: function () { events.push("character-style"); }});
    doc.dataSets.push({name: "SKU001", display: function () { events.push("dataset"); }});
    return doc;
}

var app = {
    documents: [], activeDocument: null, version: "mock-30.1", PDFPresetsList: ["[PDF/X-4:2008 (Japan)]"],
    coordinateSystem: 0, userInteractionLevel: 0, textFonts: {getByName: function (name) { return {name: name}; }},
    redraw: function () {},
    open: function (file) {
        var doc = saved[file.fsName] || makeDocument(file);
        this.activeDocument = doc;
        this.documents = [doc];
        events.push("open:" + file.fsName);
        return doc;
    },
    executeMenuCommand: function (command) {
        events.push("command:" + command);
        var doc = this.activeDocument, items = [], i;
        for (i = 0; i < doc.pageItems.length; i++) if (doc.pageItems[i].selected) items.push(doc.pageItems[i]);
        if (command.indexOf("Live Pathfinder ") === 0) {
            if (!rejectPathfinder) items[0].pathfinder = true;
        } else if (command === "expandStyle") {
            if (items[0].pathfinder) items[0].pageItems[0].remove();
        } else if (command === "Path Blend Make" || command === "Make Envelope") {
            var native = makeArt("PluginItem", items[0].parent, doc);
            for (i = 0; i < items.length; i++) items[i].remove();
        } else if (command === "Path Blend Expand" || command === "Path Blend Release" ||
                   command === "Expand Envelope" || command === "Release Envelope") {
            var expanded = makeArt("PathItem", items[0].parent, doc);
            items[0].remove();
        } else throw Error("Unexpected scripted action");
        for (i = 0; i < doc.pageItems.length; i++) doc.pageItems[i].selected = false;
    }
};
