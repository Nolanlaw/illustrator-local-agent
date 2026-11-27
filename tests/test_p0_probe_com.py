import unittest
from types import SimpleNamespace

from p0_probes.probe_illustrator_p0 import Host, rectangle, uuid_evidence


METHOD, PROPERTYGET, PROPERTYPUT = 1, 2, 4
MEMBERS = {
    "_Application": {"Open": (101, METHOD), "DoJavaScript": (102, METHOD), "Version": (104, PROPERTYGET)},
    "Documents": {"Add": (201, METHOD)},
    "Document": {"Close": (301, METHOD), "SaveAs": (302, METHOD),
                 "GetPageItemFromUuid": (303, METHOD), "ConvertCoordinate": (304, METHOD)},
    "Artboards": {"Item": (0, PROPERTYGET), "Add": (402, METHOD), "SetActiveArtboardIndex": (403, METHOD)},
    "PathItems": {"Rectangle": (501, METHOD)},
    "PathItem": {"Duplicate": (601, METHOD), "Rotate": (602, METHOD), "Opacity": (603, PROPERTYPUT)},
    "PageItems": {"Item": (0, PROPERTYGET)},
    "PathPoints": {"Item": (0, PROPERTYGET)},
}


class FakeOle:
    def __init__(self, interface, calls, *, returns=None, **properties):
        self.interface = interface
        self.calls = calls
        self.returns = returns or {}
        self.properties = properties

    def Invoke(self, dispid, lcid, flags, result_wanted, *args):
        expected = {(identifier, kind): name for name, (identifier, kind) in MEMBERS[self.interface].items()}
        name = expected[dispid, flags]
        if lcid != 0 or not result_wanted:
            raise AssertionError((lcid, result_wanted))
        if any(isinstance(argument, FakeDispatch) for argument in args):
            raise AssertionError("A dynamic wrapper reached the raw COM call")
        self.calls.append((self.interface, name, dispid, flags, args))
        return self.returns.get(name, lambda *_: None)(*args)


class FakeDispatch:
    def __init__(self, raw):
        self._oleobj_ = raw

    def __getattr__(self, name):
        try:
            return self._oleobj_.properties[name]
        except KeyError:
            raise AssertionError(f"Unexpected dynamic member read: {self._oleobj_.interface}.{name}") from None


def type_info(name, kind, *, functions=(), variables=()):
    names = {memid: (member,) for member, memid, *_ in (*functions, *variables)}
    return SimpleNamespace(
        GetTypeAttr=lambda: SimpleNamespace(typekind=kind, iid=name, cFuncs=len(functions), cVars=len(variables)),
        GetDocumentation=lambda _: (name,),
        GetNames=names.__getitem__,
        GetFuncDesc=lambda index: SimpleNamespace(memid=functions[index][1], invkind=functions[index][2],
                                                  args=(object(),) if functions[index][0] == "Item" else ()),
        GetVarDesc=lambda index: SimpleNamespace(memid=variables[index][1], value=variables[index][2]),
    )


class ProbeDispatchTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        infos = [type_info("Application", 5), type_info("AiOptions", 0, variables=(
            ("aiDocumentCMYKColor", 1, 2), ("aiDoNotSaveChanges", 2, 2),
        ))]
        infos.extend(type_info(interface, 4, functions=tuple((name, *signature) for name, signature in members.items()))
                     for interface, members in MEMBERS.items())
        library = SimpleNamespace(GetTypeInfoCount=lambda: len(infos), GetTypeInfo=infos.__getitem__)
        self.com = SimpleNamespace(
            IID_IDispatch="IDispatch", TypeIIDs={"IDispatch": FakeOle}, LoadTypeLib=lambda _: library,
            TKIND_COCLASS=5, TKIND_ENUM=0, TKIND_DISPATCH=4, DISPATCH_METHOD=METHOD,
            DISPATCH_PROPERTYGET=PROPERTYGET, com_error=RuntimeError,
        )
        self.host = Host(self.com, FakeDispatch, "fake-illustrator.aip")
        self.item = self.object("PathItem", Uuid="test-uuid", Name="test item", Opacity=61)
        self.board = self.object("Artboard", ArtboardRect=(0, 0, 360, -240))
        self.boards = self.object("Artboards", Count=2, returns={"Item": {1: self.board, 2: self.board}.__getitem__})
        self.document = self.object(
            "Document", Artboards=FakeDispatch(self.boards),
            PathItems=FakeDispatch(self.object("PathItems", returns={"Rectangle": lambda *_: self.item})),
            returns={"GetPageItemFromUuid": {"test-uuid": self.item}.__getitem__},
        )
        app = self.object(
            "_Application", Version="30.0.0",
            Documents=FakeDispatch(self.object("Documents", returns={"Add": lambda *_: self.document})),
            returns={"Open": lambda _: self.document, "DoJavaScript": lambda _: '{"worked":true}'},
        )
        self.com.GetActiveObject = lambda _: SimpleNamespace(QueryInterface=lambda _: app)
        self.host.connect(True, {})

    def object(self, name, **properties):
        return FakeOle(name, self.calls, **properties)

    def test_document_lifecycle_uses_methods_and_closes_on_error(self):
        self.assertEqual(self.host.app.Version, "30.0.0")
        with self.host.document(width=48, height=32) as document:
            self.assertIs(document._oleobj_, self.document)
        with self.assertRaisesRegex(ValueError, "fixture failure"):
            with self.host.document(reopen="owned.ai") as document:
                self.assertIs(document._oleobj_, self.document)
                raise ValueError("fixture failure")
        self.assertEqual(self.calls, [
            ("Documents", "Add", 201, METHOD, (2, 48, 32)),
            ("Document", "Close", 301, METHOD, (2,)),
            ("_Application", "Open", 101, METHOD, ("owned.ai",)),
            ("Document", "Close", 301, METHOD, (2,)),
        ])

    def test_rectangle_and_uuid_use_indexed_property_and_method(self):
        document = FakeDispatch(self.document)
        item = rectangle(self.host, document)
        evidence = uuid_evidence(self.host, document, item, "test revision")
        self.assertEqual(evidence["lookup"], "native")
        self.assertIs(item._oleobj_, self.item)
        self.assertEqual(self.calls, [
            ("Artboards", "Item", 0, PROPERTYGET, (1,)),
            ("PathItems", "Rectangle", 501, METHOD, (-20.0, 20.0, 70.0, 40.0, False)),
            ("Document", "GetPageItemFromUuid", 303, METHOD, ("test-uuid",)),
        ])

    def test_drawing_calls_pass_variants_and_unwrap_dispatch_arguments(self):
        document, item, boards = map(FakeDispatch, (self.document, self.item, self.boards))
        options = self.object("PDFSaveOptions", PDFXStandard=6)
        for receiver, interface, name, args in (
            (document, "Document", "SaveAs", ("owned.pdf", FakeDispatch(options))),
            (document, "Document", "SaveAs", ("owned.ai",)),
            (boards, "Artboards", "Add", ((0, 0, 360, -240),)),
            (boards, "Artboards", "SetActiveArtboardIndex", (0,)),
            (item, "PathItem", "Duplicate", (item, 4)),
            (item, "PathItem", "Rotate", (31.0, True, False, False, False, 6)),
            (document, "Document", "ConvertCoordinate", ((1, 2), 1, 0)),
        ):
            self.host.invoke(receiver, interface, name, *args)
        self.assertEqual(self.calls, [
            ("Document", "SaveAs", 302, METHOD, ("owned.pdf", options)),
            ("Document", "SaveAs", 302, METHOD, ("owned.ai",)),
            ("Artboards", "Add", 402, METHOD, ((0, 0, 360, -240),)),
            ("Artboards", "SetActiveArtboardIndex", 403, METHOD, (0,)),
            ("PathItem", "Duplicate", 601, METHOD, (self.item, 4)),
            ("PathItem", "Rotate", 602, METHOD, (31.0, True, False, False, False, 6)),
            ("Document", "ConvertCoordinate", 304, METHOD, ((1, 2), 1, 0)),
        ])

    def test_collection_indices_and_javascript_use_explicit_invoke(self):
        for interface in ("Artboards", "PageItems", "PathPoints"):
            collection = self.object(interface, Count=2, returns={"Item": lambda index: index})
            self.assertEqual(list(self.host.items(FakeDispatch(collection), interface)), [1, 2])
            self.assertEqual(self.calls[-2:], [(interface, "Item", 0, PROPERTYGET, (i,)) for i in (1, 2)])
        self.assertEqual(self.host.javascript("({worked:true})"), {"worked": True})
        self.assertEqual(self.calls[-1][:4], ("_Application", "DoJavaScript", 102, METHOD))
        self.assertTrue(self.calls[-1][4][0].endswith("__toJSON(({worked:true}));"))
        self.assertNotIn(("_Application", "Version"), self.host.members)
        self.assertNotIn(("PathItem", "Opacity"), self.host.members)


if __name__ == "__main__":
    unittest.main()
