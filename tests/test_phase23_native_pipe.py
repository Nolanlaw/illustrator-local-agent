import os
import re
import struct
import threading
import unittest
import uuid
from pathlib import Path

from backends.native_pipe import (
    CAPABILITIES, COMMANDS, FIELD, HEADER, LENGTH, MAGIC, MAX_FRAME, OK, STALE, STYLE, SUSPECT, VERSION,
    HostStateSuspect, NativeBridge, NativeCommandRejected, NativeProfile, TransportError, WindowsPipeTransport,
)

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "native_plugin"
PROFILE = NativeProfile(host_version="30.1.0.123", app_context_suite=3, art_style_suite=12,
                        art_style_parser_suite=9, evidence_id="accept-fixture")


def file_version_reply(profile=PROFILE, *, mask=63, version=VERSION):
    payload = CAPABILITIES.pack(profile.sdk_major, profile.pointer_bits, profile.app_context_suite,
                                profile.art_style_suite, profile.art_style_parser_suite, mask, os.getpid())
    for text in (profile.host_version, profile.evidence_id):
        encoded = text.encode("ascii")
        payload += bytes([len(encoded)]) + encoded
    return HEADER.pack(MAGIC, version, 1, OK) + payload


def style_reply(number=2):
    payload = STYLE.pack(777, 1, 0, 2) + FIELD.pack(1, 1, 0, 0) + FIELD.pack(2, 1, 1, 2.5)
    return HEADER.pack(MAGIC, VERSION, number, OK) + payload


class BridgeContractTests(unittest.TestCase):
    def test_fixed_table_and_typed_encodings(self):
        calls = []

        def stub(request):
            magic, revision, code, reserved = struct.unpack_from("<4sBBH", request)
            self.assertEqual((magic, revision, reserved), (b"AILB", 1, 0))
            body = request[8:]
            calls.append((code, body))
            if code == 1:
                return file_version_reply()
            if code in (2, 3, 4):
                return style_reply(code)
            if code == 5:
                return HEADER.pack(MAGIC, VERSION, code, OK) + struct.pack("<BHH", 1, 5, 5)
            if code == 6:
                return HEADER.pack(MAGIC, VERSION, code, OK)
            self.fail("Unrecognized request reached the mock")

        bridge = NativeBridge(stub, PROFILE)
        self.assertEqual(bridge.status()["tier"], 1)
        style = bridge.execute("inspect_art_style")
        self.assertEqual(style["pre_effects"], 1)
        self.assertEqual(style["layers"][1]["stroke_width_pt"], 2.5)
        args = {"inspection_id": style["inspection_id"]}
        bridge.execute("edit_art_style_layers", **args, layer_index=1, stroke_width_pt=4.125)
        self.assertEqual(calls[-1], (3, struct.pack("<QHd", 777, 1, 4.125)))
        bridge.execute("reorder_art_style", **args, from_index=1, to_index=0)
        self.assertEqual(calls[-1], (4, struct.pack("<QHH", 777, 1, 0)))
        self.assertTrue(bridge.execute("preserve_unknown_effects", **args)["preserved"])
        self.assertTrue(bridge.execute("dispatch_action_id", **args, action_id="outline_stroke")["applied"])
        self.assertEqual(calls[-1], (6, struct.pack("<QB", 777, 1)))
        before = len(calls)
        for command, invalid in [
            ("call_suite", {"name": "anything"}), ("dispatch_action_id", {**args, "action_id": "raw_action"}),
            ("inspect_art_style", {"document": "unexpected"}),
            ("edit_art_style_layers", {**args, "layer_index": True, "stroke_width_pt": 4}),
            ("edit_art_style_layers", {**args, "layer_index": 0, "stroke_width_pt": float("nan")}),
        ]:
            with self.subTest(command=command, invalid=invalid), self.assertRaises(ValueError):
                bridge.execute(command, **invalid, fallback=lambda: self.fail("Invalid command reached fallback"))
        self.assertEqual(len(calls), before)

    def test_abi_drift_missing_pipe_and_absent_evidence_use_fallback(self):
        for reply, profile, reason in [
            (file_version_reply(PROFILE.model_copy(update={"art_style_suite": 13})), PROFILE, "abi_profile_mismatch"),
            (file_version_reply(PROFILE.model_copy(update={"pointer_bits": 32})), PROFILE, "abi_profile_mismatch"),
            (file_version_reply(), None, "no_verified_abi_profile"),
            (file_version_reply(version=2), PROFILE, "bridge_unavailable_or_protocol_mismatch"),
        ]:
            contacted = []
            bridge = NativeBridge(lambda request: contacted.append(request[5]) or reply, profile)
            self.assertEqual(bridge.status()["reason"], reason)
            self.assertEqual(bridge.execute("inspect_art_style", fallback=lambda: "COM"), "COM")
            self.assertEqual(contacted, [1, 1])
        unavailable = WindowsPipeTransport(r"\\.\pipe\IllustratorLocalAgent.test." + uuid.uuid4().hex)
        self.assertEqual(NativeBridge(unavailable, PROFILE).execute("inspect_art_style", fallback=lambda: "COM"), "COM")

    def test_seh_latches_and_prevents_all_blind_writes_and_fallback(self):
        sent = []

        def stub(request):
            code = request[5]
            sent.append(code)
            return file_version_reply() if code == 1 else HEADER.pack(MAGIC, VERSION, code, SUSPECT)

        bridge = NativeBridge(stub, PROFILE)
        with self.assertRaisesRegex(HostStateSuspect, "host_state_suspect"):
            bridge.execute("edit_art_style_layers", inspection_id=9, layer_index=0, stroke_width_pt=1,
                           fallback=lambda: self.fail("Fallback attempted after SEH"))
        self.assertTrue(bridge.status()["writes_blocked"])
        with self.assertRaises(HostStateSuspect):
            bridge.assert_safe()
        with self.assertRaises(HostStateSuspect):
            bridge.execute("dispatch_action_id", inspection_id=9, action_id="outline_stroke")
        self.assertEqual(sent, [1, 3])

    def test_only_pre_send_disconnect_permits_a_write_fallback(self):
        for did_send in (False, True):
            def failed(request):
                if request[5] == 1:
                    return file_version_reply()
                raise TransportError("disconnected", sent=did_send)

            bridge = NativeBridge(failed, PROFILE)
            opts = {"inspection_id": 1, "from_index": 0, "to_index": 1}
            if did_send:
                with self.assertRaises(HostStateSuspect):
                    bridge.execute("reorder_art_style", **opts, fallback=lambda: self.fail("duplicate write"))
            else:
                self.assertEqual(bridge.execute("reorder_art_style", **opts, fallback=lambda: "COM"), "COM")
        bridge = NativeBridge(lambda request: file_version_reply() if request[5] == 1 else
                              HEADER.pack(MAGIC, VERSION, request[5], STALE), PROFILE)
        with self.assertRaises(NativeCommandRejected):
            bridge.execute("reorder_art_style", inspection_id=1, from_index=0, to_index=1,
                           fallback=lambda: self.fail("A stale selection cannot be applied in another backend"))

    @unittest.skipUnless(os.name == "nt", "Windows named pipe")
    def test_local_windows_named_pipe_framing_and_size_limit(self):
        import pywintypes
        import win32file
        import win32pipe

        for oversize in (False, True):
            with self.subTest(oversize=oversize):
                pipe_name = r"\\.\pipe\IllustratorLocalAgent.test." + uuid.uuid4().hex
                pipe = win32pipe.CreateNamedPipe(pipe_name, win32pipe.PIPE_ACCESS_DUPLEX, 8, 1, 16384, 16384, 500, None)
                errors = []
                observed = []

                def server():
                    try:
                        try:
                            win32pipe.ConnectNamedPipe(pipe, None)
                        except pywintypes.error as error:
                            if error.winerror != 535:  # Client arrived before ConnectNamedPipe.
                                raise
                        _, raw_size = win32file.ReadFile(pipe, LENGTH.size)
                        _, request = win32file.ReadFile(pipe, LENGTH.unpack(raw_size)[0])
                        observed.append(request)
                        if oversize:
                            win32file.WriteFile(pipe, LENGTH.pack(MAX_FRAME + 1))
                        else:
                            reply = file_version_reply()
                            win32file.WriteFile(pipe, LENGTH.pack(len(reply)) + reply)
                            _, ack = win32file.ReadFile(pipe, 1)
                            observed.append(ack)
                    except Exception as error:
                        errors.append(error)

                thread = threading.Thread(target=server, daemon=True)
                thread.start()
                try:
                    bridge = NativeBridge(WindowsPipeTransport(pipe_name, response_ms=1500), PROFILE)
                    status = bridge.status()
                    self.assertEqual(status["tier"], 2 if oversize else 1, status)
                    if oversize:
                        self.assertIn("frame limit", status["detail"])
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                    self.assertFalse(errors, errors)
                    self.assertEqual(observed[0], HEADER.pack(MAGIC, VERSION, 1, 0))
                    if not oversize:
                        self.assertEqual(observed[1], b"\x06")
                finally:
                    pipe.Close()

    def test_native_source_uses_fixed_dispatch_in_the_sdk_context(self):
        pipe = (PLUGIN / "src/PipeServer.cpp").read_text(encoding="utf-8")
        self.assertIn("PIPE_REJECT_REMOTE_CLIENTS", pipe)
        self.assertIn("TokenLogonSid", pipe)
        self.assertIn("GetNamedPipeClientSessionId", pipe)
        self.assertIn("FILE_FLAG_FIRST_PIPE_INSTANCE", pipe)
        self.assertIn("0x0012019B", pipe)
        self.assertNotIn("0x00100003", pipe)
        self.assertIn("decode_request", pipe)
        self.assertNotIn("PushAppContext", pipe)
        dispatcher = (PLUGIN / "src/AppContextDispatcher.cpp").read_text(encoding="utf-8")
        self.assertLess(dispatcher.index("->PushAppContext"), dispatcher.index("commands_.execute"))
        self.assertLess(dispatcher.index("commands_.execute"), dispatcher.index("->PopAppContext"))
        for marker in ("__except", "Status::host_state_suspect", "GetCurrentThreadId()", "ILA_VERIFIED_MASK"):
            self.assertIn(marker, dispatcher)
        style = (PLUGIN / "src/ArtStyleCommands.cpp").read_text(encoding="utf-8")
        self.assertRegex(style, r"GetCommandIDFromName\(\"OffsetPath v22\",")
        self.assertIn("CompareStyles", style)
        self.assertNotRegex(style, r"SetLiveEffectParams|SetPaintLiveEffectInfo|RemoveAllEffects")
        allowed_assets = {".txt", ".md", ".hpp", ".cpp", ".in", ".ps1"}
        self.assertTrue(all(path.suffix in allowed_assets for path in PLUGIN.rglob("*") if path.is_file()))
        wire = (PLUGIN / "include/BridgeProtocol.hpp").read_text(encoding="utf-8")
        order = re.search(r"enum class Command : .*?\{([^}]+)\}", wire, re.S)[1]
        self.assertEqual([part.strip().split()[0] for part in order.split(",")], list(COMMANDS))
