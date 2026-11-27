"""Bounded Illustrator bridge protocol and conservative Tier 2 fallback."""

from __future__ import annotations

import math
import re
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from profiles.loader import StrictModel

MAGIC = b"AILB"
VERSION = 1
MAX_FRAME = 16 * 1024
HEADER = struct.Struct("<4sBBH")
LENGTH = struct.Struct("<I")
CAPABILITIES = struct.Struct("<HHIIIII")
STYLE = struct.Struct("<QHHH")
FIELD = struct.Struct("<BBHd")

COMMANDS = {
    "ping_capabilities": 1,
    "inspect_art_style": 2,
    "edit_art_style_layers": 3,
    "reorder_art_style": 4,
    "preserve_unknown_effects": 5,
    "dispatch_action_id": 6,
}
ACTION_IDS = {"outline_stroke": 1}
WRITES = frozenset({"edit_art_style_layers", "reorder_art_style", "dispatch_action_id"})
OK, INVALID, UNSUPPORTED, STALE, BUSY, SUSPECT, HOST_ERROR = range(7)


class NativeProfile(StrictModel):
    host_version: str
    sdk_major: int = 30
    pointer_bits: int = 64
    app_context_suite: int
    art_style_suite: int
    art_style_parser_suite: int
    evidence_id: str


class ProtocolError(ValueError):
    pass


class TransportError(RuntimeError):
    def __init__(self, message, *, sent):
        self.sent = sent
        super().__init__(message)


class HostStateSuspect(RuntimeError):
    code = "host_state_suspect"


class NativeCommandRejected(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Illustrator native command returned status {status}")


class NativeUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Reply:
    status: int
    payload: bytes


def _uint(value, minimum, maximum, field):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Invalid {field}")
    return value


def _request(command, arguments):
    if command not in COMMANDS:
        raise ValueError(f"Unsupported native command: {command!r}")
    fields = {
        "ping_capabilities": set(), "inspect_art_style": set(),
        "edit_art_style_layers": {"inspection_id", "layer_index", "stroke_width_pt"},
        "reorder_art_style": {"inspection_id", "from_index", "to_index"},
        "preserve_unknown_effects": {"inspection_id"},
        "dispatch_action_id": {"inspection_id", "action_id"},
    }
    if set(arguments) != fields[command]:
        raise ValueError(f"Invalid parameters for {command}")
    data = b""
    if "inspection_id" in arguments:
        data = struct.pack("<Q", _uint(arguments["inspection_id"], 1, (1 << 64) - 1, "inspection_id"))
    if command == "edit_art_style_layers":
        width = arguments["stroke_width_pt"]
        if type(width) not in (float, int) or not 0.001 <= width <= 1000 or not math.isfinite(width):
            raise ValueError("Invalid stroke_width_pt")
        data += struct.pack("<Hd", _uint(arguments["layer_index"], 0, 255, "layer_index"), width)
    elif command == "reorder_art_style":
        data += struct.pack("<HH", *(_uint(arguments[key], 0, 255, key) for key in ("from_index", "to_index")))
    elif command == "dispatch_action_id":
        if arguments["action_id"] not in ACTION_IDS:
            raise ValueError("Unregistered native action ID")
        data += struct.pack("<B", ACTION_IDS[arguments["action_id"]])
    return HEADER.pack(MAGIC, VERSION, COMMANDS[command], 0) + data


def _reply(command, body):
    if not isinstance(body, bytes) or not HEADER.size <= len(body) <= MAX_FRAME:
        raise ProtocolError("Native response exceeded the frame contract")
    magic, version, code, status = HEADER.unpack_from(body)
    if (magic, version, code) != (MAGIC, VERSION, COMMANDS[command]):
        raise ProtocolError("Native protocol version, magic or command mismatch")
    if status not in range(HOST_ERROR + 1) or (status != OK and len(body) != HEADER.size):
        raise ProtocolError("Invalid native response status")
    return Reply(status, body[HEADER.size:])


def _capabilities(payload):
    try:
        major, bits, context, style, parser, mask, pid = CAPABILITIES.unpack_from(payload)
        at = CAPABILITIES.size
        fields = []
        for _ in range(2):
            size = payload[at]
            value = payload[at + 1:at + 1 + size]
            if not 1 <= size <= 63 or len(value) != size:
                raise ProtocolError("Invalid ABI profile field length")
            fields.append(value.decode("ascii"))
            at += 1 + size
    except (struct.error, IndexError, UnicodeError) as error:
        raise ProtocolError("Malformed native capabilities") from error
    if (at != len(payload) or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", fields[0])
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+", fields[1]) or pid == 0 or mask & ~0x3F):
        raise ProtocolError("Invalid native ABI or capability fields")
    return {
        "profile": {"host_version": fields[0], "evidence_id": fields[1], "sdk_major": major, "pointer_bits": bits,
                    "app_context_suite": context, "art_style_suite": style, "art_style_parser_suite": parser},
        "server_pid": pid,
        "commands": [name for name, number in COMMANDS.items() if mask & (1 << (number - 1))],
    }


def _result(command, payload):
    if command in ("inspect_art_style", "edit_art_style_layers", "reorder_art_style"):
        if len(payload) < STYLE.size:
            raise ProtocolError("Incomplete paint stack")
        token, pre, post, count = STYLE.unpack_from(payload)
        if not token or count > 256 or len(payload) != STYLE.size + count * FIELD.size:
            raise ProtocolError("Invalid paint stack dimensions")
        layers = []
        for index, (kind, visible, effects, width) in enumerate(FIELD.iter_unpack(payload[STYLE.size:])):
            if kind > 2 or visible not in (0, 1) or not math.isfinite(width) or width < 0 or (kind != 2 and width != 0):
                raise ProtocolError("Invalid paint layer")
            layers.append({"index": index, "kind": ("other", "fill", "stroke")[kind], "visible": bool(visible),
                           "effect_count": effects, "stroke_width_pt": width if kind == 2 else None})
        return {"inspection_id": token, "pre_effects": pre, "post_effects": post, "layers": layers}
    if command == "preserve_unknown_effects":
        if len(payload) != 5:
            raise ProtocolError("Invalid effect preservation receipt")
        verified, before, after = struct.unpack("<BHH", payload)
        if verified not in (0, 1) or (verified and before != after):
            raise ProtocolError("Inconsistent effect preservation receipt")
        return {"preserved": bool(verified), "before_effects": before, "after_effects": after}
    if payload:
        raise ProtocolError("Unexpected native action response data")
    return {"applied": True}


class WindowsPipeTransport:
    """One bounded, overlapped stream exchange with a local pipe instance."""

    def __init__(self, pipe_name=None, *, expected_process=None, connect_ms=200, response_ms=3000):
        self.pipe_name = pipe_name
        self.expected_process = Path(expected_process) if expected_process is not None else None
        self.connect_ms = _uint(connect_ms, 1, 10000, "connect_ms")
        self.response_ms = _uint(response_ms, 1, 30000, "response_ms")
        if pipe_name is not None and not re.fullmatch(r"\\\\\.\\pipe\\[a-zA-Z0-9._-]{1,120}", pipe_name):
            raise ValueError("Use a local named pipe")

    @staticmethod
    def _io(handle, data, deadline):
        import pywintypes
        import win32event
        import win32file

        operation = pywintypes.OVERLAPPED()
        event = win32event.CreateEvent(None, True, False, None)
        operation.hEvent = event
        try:
            reading = type(data) is int
            if reading:
                buffer = win32file.AllocateReadBuffer(data)
                win32file.ReadFile(handle, buffer, operation)
            else:
                win32file.WriteFile(handle, data, operation)
            wait_ms = max(0, math.ceil((deadline - time.monotonic()) * 1000))
            if win32event.WaitForSingleObject(event, wait_ms) != win32event.WAIT_OBJECT_0:
                # This handle and all its overlapped work belong to this thread.
                win32file.CancelIo(handle)
                try:
                    win32file.GetOverlappedResult(handle, operation, True)
                except pywintypes.error:
                    pass
                raise TimeoutError("Illustrator native pipe deadline expired")
            count = win32file.GetOverlappedResult(handle, operation, False)
            if reading:
                return bytes(buffer[:count])
            if count != len(data):
                raise ProtocolError("Incomplete pipe write")
            return None
        finally:
            event.Close()

    @staticmethod
    def _read_exact(handle, size, deadline):
        data = bytearray()
        while len(data) < size:
            fragment = WindowsPipeTransport._io(handle, size - len(data), deadline)
            if not fragment:
                raise ProtocolError("Unexpected end of native pipe stream")
            data.extend(fragment)
        return bytes(data)

    def __call__(self, body):
        import ctypes
        import os
        from ctypes import wintypes

        if os.name != "nt":
            raise TransportError("Windows named pipes are unavailable", sent=False)
        import pywintypes
        import win32api
        import win32file
        import win32pipe

        if not HEADER.size <= len(body) <= MAX_FRAME:
            raise ProtocolError("Native request exceeds the frame limit")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        session_id = kernel.ProcessIdToSessionId
        session_id.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
        session_id.restype = wintypes.BOOL
        image_name = kernel.QueryFullProcessImageNameW
        image_name.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        image_name.restype = wintypes.BOOL

        def session_of(pid):
            result = wintypes.DWORD()
            if not session_id(pid, ctypes.byref(result)):
                raise ctypes.WinError(ctypes.get_last_error())
            return result.value

        sent = False
        handle = None
        try:
            session = session_of(os.getpid())
            name = self.pipe_name or rf"\\.\pipe\IllustratorLocalAgent.v1.{session}"
            win32pipe.WaitNamedPipe(name, self.connect_ms)
            # Individual data rights omit FILE_CREATE_PIPE_INSTANCE; identify-only
            # quality of service prevents the pipe server from impersonating us.
            handle = win32file.CreateFile(name, 0x00100003, 0, None, win32file.OPEN_EXISTING,
                                         win32file.FILE_FLAG_OVERLAPPED | 0x00110000, None)
            server_pid = win32pipe.GetNamedPipeServerProcessId(handle)
            if session_of(server_pid) != session:
                raise ProtocolError("Native pipe server is outside the current Windows session")
            if self.expected_process is not None:
                process = win32api.OpenProcess(0x1000, False, server_pid)
                try:
                    image = ctypes.create_unicode_buffer(32768)
                    capacity = wintypes.DWORD(len(image))
                    if not image_name(int(process), 0, image, ctypes.byref(capacity)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    actual = Path(image.value)
                    if actual.resolve() != self.expected_process.resolve():
                        raise ProtocolError("Native pipe server is not the configured Illustrator executable")
                finally:
                    process.Close()
            deadline = time.monotonic() + self.response_ms / 1000
            sent = True
            self._io(handle, LENGTH.pack(len(body)) + body, deadline)
            (size,) = LENGTH.unpack(self._read_exact(handle, LENGTH.size, deadline))
            if not HEADER.size <= size <= MAX_FRAME:
                raise ProtocolError("Native response length exceeds the frame limit")
            reply = self._read_exact(handle, size, deadline)
            try:
                self._io(handle, b"\x06", deadline)
            except (OSError, pywintypes.error, ProtocolError):
                # A complete reply remains valid if the peer closed during ACK.
                pass
            if (len(reply) >= HEADER.size + CAPABILITIES.size and body[5] == COMMANDS["ping_capabilities"]
                    and CAPABILITIES.unpack_from(reply, HEADER.size)[-1] != server_pid):
                raise ProtocolError("ABI profile PID differs from the Windows pipe server")
            return reply
        except (pywintypes.error, OSError, ProtocolError) as error:
            raise TransportError(str(error), sent=sent) from error
        finally:
            if handle is not None:
                handle.Close()


class NativeBridge:
    """Use Tier 1 only for an exact ABI profile. An uncertain write latches the session."""

    def __init__(self, transport, profile=None):
        self._transport = transport
        self._profile = profile
        self._lock = threading.RLock()
        self._suspect = None

    def _trip(self, detail):
        self._suspect = detail
        raise HostStateSuspect(f"host_state_suspect: {detail}")

    def assert_safe(self):
        with self._lock:
            if self._suspect:
                raise HostStateSuspect(f"host_state_suspect: {self._suspect}")

    def _exchange(self, command, body):
        response = _reply(command, self._transport(body))
        if response.status == SUSPECT:
            self._trip("the plug-in reported an SEH/unknown host outcome")
        return response

    def _probe(self, profile=None):
        self.assert_safe()
        try:
            reply = self._exchange("ping_capabilities", _request("ping_capabilities", {}))
            if reply.status != OK:
                return {"tier": 2, "reason": f"probe_rejected_{reply.status}"}
            found = _capabilities(reply.payload)
        except (ProtocolError, TransportError) as error:
            return {"tier": 2, "reason": "bridge_unavailable_or_protocol_mismatch", "detail": str(error)}
        expected = profile if profile is not None else self._profile
        if expected is None:
            return {"tier": 2, "reason": "no_verified_abi_profile", **found}
        actual = found["profile"]
        if (expected.model_dump() != actual or not actual["host_version"].startswith("30.")
                or actual["sdk_major"] != 30 or actual["pointer_bits"] != 64):
            return {"tier": 2, "reason": "abi_profile_mismatch", **found}
        return {"tier": 1, "reason": "verified_profile_match", **found}

    def status(self, profile=None):
        with self._lock:
            try:
                result = self._probe(profile)
            except HostStateSuspect:
                return {"tier": None, "host_state_suspect": True, "writes_blocked": True,
                        "reason": self._suspect}
            return {"host_state_suspect": False, "writes_blocked": False, **result}

    def execute(self, command, *, fallback=None, profile=None, **arguments):
        """Fallback is allowed only before an operation has mutated native state."""
        body = _request(command, arguments)
        if command == "ping_capabilities":
            return self.status(profile)
        with self._lock:
            status = self._probe(profile)
            if status["tier"] == 1 and command in status["commands"]:
                try:
                    reply = self._exchange(command, body)
                    if reply.status == OK:
                        return _result(command, reply.payload)
                    if reply.status != UNSUPPORTED:
                        if command in WRITES and reply.status == HOST_ERROR:
                            self._trip("the native command failed after possible mutation")
                        raise NativeCommandRejected(reply.status)
                except (TransportError, ProtocolError) as error:
                    if command in WRITES and (not isinstance(error, TransportError) or error.sent):
                        self._trip(f"the {command} result is unknown")
            if fallback is not None:
                return fallback()
            raise NativeUnavailable(f"No verified native capability for {command}")
