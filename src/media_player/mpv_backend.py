from __future__ import annotations

import ctypes
import locale
import logging
import os
import shutil
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from ctypes.util import find_library
from enum import IntEnum
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, ClassVar

from runtime_dlls import (
    configure_dll_search_path,
    machine_name,
    pe_imported_dlls,
    pe_machine,
    runtime_roots,
)

MPV_FORMAT_STRING = 1
MPV_FORMAT_FLAG = 3
MPV_FORMAT_INT64 = 4
MPV_FORMAT_DOUBLE = 5
MPV_FORMAT_NODE = 6
MPV_FORMAT_NODE_ARRAY = 7
MPV_FORMAT_NODE_MAP = 8

MPV_EVENT_NONE = 0
MPV_EVENT_SHUTDOWN = 1
MPV_EVENT_START_FILE = 6
MPV_EVENT_END_FILE = 7
MPV_EVENT_FILE_LOADED = 8

# mpv 0.38.0 (libmpv client API 2.3, 0x00020003) inserted an "index" argument
# into the ``loadfile`` command *before* the options map. Builds older than that
# (e.g. Ubuntu 24.04 ships mpv 0.37 / API 2.2) expect options in that slot, so
# the command shape must be chosen from the runtime API version. See _load_current.
MPV_LOADFILE_INDEX_API = 0x00020003

MPV_END_FILE_REASON_EOF = 0
MPV_END_FILE_REASON_STOP = 2
MPV_END_FILE_REASON_ERROR = 4
MPV_END_FILE_REASON_REDIRECT = 5


class State(IntEnum):
    NothingSpecial = 0
    Opening = 1
    Buffering = 2
    Playing = 3
    Paused = 4
    Stopped = 5
    Ended = 6
    Error = 7


class MPVError(RuntimeError):
    pass


def _ensure_numeric_locale() -> None:
    try:
        locale.setlocale(locale.LC_NUMERIC, "C")
    except locale.Error:
        pass


class MpvNode(ctypes.Structure):
    pass


class MpvNodeList(ctypes.Structure):
    pass


class MpvNodeUnion(ctypes.Union):
    _fields_: ClassVar[list] = [
        ("string", ctypes.c_char_p),
        ("flag", ctypes.c_int),
        ("int64", ctypes.c_int64),
        ("double_", ctypes.c_double),
        ("list", ctypes.POINTER(MpvNodeList)),
        ("ba", ctypes.c_void_p),
    ]


MpvNode._fields_ = [
    ("u", MpvNodeUnion),
    ("format", ctypes.c_int),
]

MpvNodeList._fields_ = [
    ("num", ctypes.c_int),
    ("values", ctypes.POINTER(MpvNode)),
    ("keys", ctypes.POINTER(ctypes.c_char_p)),
]


class MpvEventEndFile(ctypes.Structure):
    _fields_ = [
        ("reason", ctypes.c_int),
        ("error", ctypes.c_int),
        ("playlist_entry_id", ctypes.c_int64),
        ("playlist_insert_id", ctypes.c_int64),
        ("playlist_insert_num_entries", ctypes.c_int),
    ]


class MpvEvent(ctypes.Structure):
    _fields_ = [
        ("event_id", ctypes.c_int),
        ("error", ctypes.c_int),
        ("reply_userdata", ctypes.c_uint64),
        ("data", ctypes.c_void_p),
    ]


class MpvEndEvent:
    def __init__(
        self, reason: int, media: MpvMedia | None = None, error: int = 0
    ) -> None:
        self.reason = reason
        self.type = MPV_EVENT_END_FILE
        self.media = media
        self.error = error


class MpvMedia:
    def __init__(self, url: str, options: list[str] | None = None) -> None:
        self.url = url
        self.options = list(options or [])

    def add_option(self, option: str) -> None:
        self.options.append(option)


_mpv_lib: ctypes.CDLL | None = None
_mpv_lib_lock = threading.Lock()


def _bundle_root() -> Path:
    if hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


def _extract_mpv_dll(root: Path) -> Path | None:
    dll_path = root / "libmpv-2.dll"
    if dll_path.exists():
        return dll_path

    archive_path = root / "libmpv-2.dll.zip"
    if not archive_path.exists():
        return None

    temporary_path = None
    try:
        with zipfile.ZipFile(archive_path) as archive:
            member = next(
                (
                    name
                    for name in archive.namelist()
                    if Path(name).name.lower() == "libmpv-2.dll"
                ),
                None,
            )
            if member is None:
                raise MPVError("libmpv-2.dll.zip does not contain libmpv-2.dll.")
            with (
                archive.open(member) as source,
                NamedTemporaryFile(dir=root, suffix=".tmp", delete=False) as target,
            ):
                temporary_path = Path(target.name)
                shutil.copyfileobj(source, target)
        try:
            os.replace(temporary_path, dll_path)
        except PermissionError:
            # Another instance may have published and loaded the DLL first.
            if not dll_path.is_file():
                raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise MPVError("Unable to extract libmpv-2.dll from bundled archive.") from exc
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    return dll_path if dll_path.exists() else None


def _mpv_candidates() -> Iterator[Path]:
    for root in runtime_roots([_bundle_root()]):
        yield _extract_mpv_dll(root) or root / "libmpv-2.dll"


def _diagnose_dependencies(dll_path: Path) -> list[str]:
    """Explain why a bundled libmpv-2.dll refused to load, best-effort.

    Walks libmpv's PE import table and, for every dependency we actually ship
    next to it, checks the architecture matches. A 32-bit DLL sitting beside the
    64-bit libmpv-2.dll (e.g. a stray ``api-ms-win-*`` stub) is rejected by the
    Windows loader as a bad runtime dependency, which surfaces as the generic
    "could not load one of its runtime dependencies" error. Read-only; the
    caller is already on an error path, so this never raises.
    """
    problems: list[str] = []
    try:
        host_machine = pe_machine(dll_path)
        search_dirs = list(runtime_roots([dll_path.parent]))
        for dependency in pe_imported_dlls(dll_path):
            for directory in search_dirs:
                candidate = directory / dependency
                if not candidate.is_file():
                    continue
                dep_machine = pe_machine(candidate)
                if host_machine and dep_machine and dep_machine != host_machine:
                    problems.append(
                        f"bundled {dependency} is {machine_name(dep_machine)} "
                        f"but libmpv-2.dll is {machine_name(host_machine)}"
                    )
                break
    except Exception:
        pass
    return problems


def _load_mpv() -> ctypes.CDLL:
    global _mpv_lib
    with _mpv_lib_lock:
        if _mpv_lib is None:
            _mpv_lib = _initialize_mpv_library()
        return _mpv_lib


def _initialize_mpv_library() -> ctypes.CDLL:
    dll_path = (
        next((path for path in _mpv_candidates() if path.exists()), None)
        if sys.platform == "win32"
        else None
    )
    if sys.platform != "win32":
        library_name = find_library("mpv") or "libmpv.so.2"
        try:
            lib = ctypes.CDLL(library_name)
        except OSError as exc:
            raise MPVError(f"Unable to load system libmpv: {library_name}") from exc
    elif dll_path is None:
        dll_name = "libmpv-2.dll" if sys.platform == "win32" else "libmpv.so.2"
        try:
            lib = ctypes.CDLL(dll_name)
        except OSError as exc:
            raise MPVError("libmpv-2.dll was not found.") from exc
    else:
        configure_dll_search_path([dll_path.parent])
        try:
            lib = ctypes.CDLL(str(dll_path))
        except OSError as exc:
            lib = None
            if sys.platform == "win32":
                try:
                    lib = ctypes.CDLL(str(dll_path), winmode=0)
                except OSError:
                    lib = None
            if lib is None:
                missing_info = []
                if sys.platform == "win32":
                    missing_info.extend(_diagnose_dependencies(dll_path))
                extra = f" ({'; '.join(missing_info)})" if missing_info else ""
                raise MPVError(
                    f"Failed to load {dll_path}. The file exists, but Windows could "
                    f"not load one of its runtime dependencies{extra}. Original error: {exc}"
                ) from exc

    lib.mpv_create.restype = ctypes.c_void_p

    lib.mpv_initialize.argtypes = [ctypes.c_void_p]
    lib.mpv_initialize.restype = ctypes.c_int

    lib.mpv_set_option_string.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    lib.mpv_set_option_string.restype = ctypes.c_int

    lib.mpv_command.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p)]
    lib.mpv_command.restype = ctypes.c_int

    lib.mpv_command_node.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(MpvNode),
        ctypes.POINTER(MpvNode),
    ]
    lib.mpv_command_node.restype = ctypes.c_int

    lib.mpv_set_property.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_void_p,
    ]
    lib.mpv_set_property.restype = ctypes.c_int

    lib.mpv_set_property_string.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    lib.mpv_set_property_string.restype = ctypes.c_int

    lib.mpv_get_property.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_void_p,
    ]
    lib.mpv_get_property.restype = ctypes.c_int

    lib.mpv_get_property_string.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.mpv_get_property_string.restype = ctypes.c_void_p

    lib.mpv_free_node_contents.argtypes = [ctypes.POINTER(MpvNode)]
    lib.mpv_free_node_contents.restype = None

    lib.mpv_wait_event.argtypes = [ctypes.c_void_p, ctypes.c_double]
    lib.mpv_wait_event.restype = ctypes.POINTER(MpvEvent)

    lib.mpv_wakeup.argtypes = [ctypes.c_void_p]
    lib.mpv_wakeup.restype = None

    lib.mpv_terminate_destroy.argtypes = [ctypes.c_void_p]
    lib.mpv_terminate_destroy.restype = None

    lib.mpv_error_string.argtypes = [ctypes.c_int]
    lib.mpv_error_string.restype = ctypes.c_char_p

    lib.mpv_client_api_version.argtypes = []
    lib.mpv_client_api_version.restype = ctypes.c_ulong

    lib.mpv_free.argtypes = [ctypes.c_void_p]
    lib.mpv_free.restype = None

    return lib


def _encode(value: Any) -> bytes:
    return str(value).encode("utf-8")


def _decode_mpv_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _parse_node(node: MpvNode) -> Any:
    if node.format == MPV_FORMAT_STRING:
        return _decode_mpv_string(node.u.string)
    if node.format == MPV_FORMAT_FLAG:
        return bool(node.u.flag)
    if node.format == MPV_FORMAT_INT64:
        return int(node.u.int64)
    if node.format == MPV_FORMAT_DOUBLE:
        return float(node.u.double_)
    if node.format not in (MPV_FORMAT_NODE_ARRAY, MPV_FORMAT_NODE_MAP):
        return None

    node_list_ptr = node.u.list
    if not node_list_ptr:
        return {} if node.format == MPV_FORMAT_NODE_MAP else []

    node_list = node_list_ptr.contents
    if node.format == MPV_FORMAT_NODE_ARRAY:
        return [_parse_node(node_list.values[index]) for index in range(node_list.num)]

    values: dict[str, Any] = {}
    for index in range(node_list.num):
        if node_list.keys:
            key = _decode_mpv_string(node_list.keys[index])
        else:
            key = str(index)
        values[key] = _parse_node(node_list.values[index])
    return values


def _clean_option(option: str) -> tuple[str, str]:
    option = option.strip()
    while option.startswith((":", "-")):
        option = option[1:]
    if "=" in option:
        key, value = option.split("=", 1)
    else:
        key, value = option, "yes"
    return key, value


def parse_player_options(options: list[str] | None) -> dict[str, str]:
    mpv_options: dict[str, str] = {}
    for option in options or []:
        key, value = _clean_option(option)
        if key == "http-user-agent":
            mpv_options["user-agent"] = value
        elif key == "input-slave":
            mpv_options["audio-file"] = value
        elif key == "no-video":
            mpv_options["vid"] = "no"
        else:
            mpv_options[key] = value
    return mpv_options


class MpvMediaPlayer:
    def __init__(self, hwnd: int | None = None, end_callback=None) -> None:
        _ensure_numeric_locale()
        self._lib = _load_mpv()
        try:
            self._api_version = int(self._lib.mpv_client_api_version())
        except Exception:
            self._api_version = 0
        self._handle = self._lib.mpv_create()
        if not self._handle:
            raise MPVError("Unable to create an MPV handle.")

        self._lock = threading.RLock()
        self._closed = False
        self._loaded = False
        self._playlist_entries: range | tuple[int, ...] = ()
        self._started_current_entry = False
        self._state = State.NothingSpecial
        self._current_media: MpvMedia | None = None
        self._pending_position: float | None = None
        self._pending_time: float | None = None
        self._end_callback = end_callback

        self._event_thread: threading.Thread | None = None
        try:
            self._set_option("config", "no")
            self._set_option("terminal", "no")
            self._set_option("osc", "no")
            self._set_option("osd-level", "0")
            self._set_option("osd-on-seek", "no")
            self._set_option("input-default-bindings", "no")
            self._set_option("volume-max", "350")
            self._set_option("keep-open", "no")
            self._set_option("cache", "yes")
            if hwnd:
                self._set_option("wid", int(hwnd))

            self._check(self._lib.mpv_initialize(self._handle))
            with self._lock:
                event_thread = threading.Thread(target=self._event_loop, daemon=True)
                event_thread.start()
                self._event_thread = event_thread
        except Exception:
            self.close()
            raise

    def _check(self, result: int) -> None:
        if result < 0:
            error = self._lib.mpv_error_string(result)
            message = error.decode("utf-8", errors="replace") if error else result
            raise MPVError(f"MPV error: {message}")

    def _set_option(self, name: str, value: Any) -> None:
        self._check(
            self._lib.mpv_set_option_string(
                self._handle,
                _encode(name),
                _encode(value),
            )
        )

    def _command(self, *args: Any, check: bool = True) -> int:
        with self._lock:
            if self._closed:
                return -1
            encoded = [_encode(arg) for arg in args]
            c_args = (ctypes.c_char_p * (len(encoded) + 1))()
            for index, arg in enumerate(encoded):
                c_args[index] = arg
            c_args[len(encoded)] = None
            result = self._lib.mpv_command(self._handle, c_args)
            if check:
                self._check(result)
            return result

    def _string_node(self, value: Any, keepalive: list[bytes]) -> MpvNode:
        data = _encode(value)
        keepalive.append(data)
        node = MpvNode()
        node.format = MPV_FORMAT_STRING
        node.u.string = ctypes.c_char_p(data)
        return node

    def _load_current(self) -> None:
        if self._current_media is None:
            return

        options = parse_player_options(self._current_media.options)
        keepalive: list[bytes] = []

        # mpv >= 0.38 (API 2.3) takes: loadfile <url> <flags> <index> <options>.
        # Older builds (e.g. Ubuntu 24.04's mpv 0.37) omit <index> and read the
        # options map from that slot instead, so passing the newer 5-arg shape
        # makes them parse "-1" as options and reject the map -> MPV_ERROR
        # "invalid parameter", which aborts all playback on Linux. Choose the
        # command shape from the runtime API version.
        use_index = self._api_version >= MPV_LOADFILE_INDEX_API
        num_args = 5 if use_index else 4
        command_values = (MpvNode * num_args)()
        command_values[0] = self._string_node("loadfile", keepalive)
        command_values[1] = self._string_node(self._current_media.url, keepalive)
        command_values[2] = self._string_node("replace", keepalive)
        options_index = 3
        if use_index:
            command_values[3] = self._string_node("-1", keepalive)
            options_index = 4

        option_values = (MpvNode * len(options))()
        option_keys = (ctypes.c_char_p * len(options))()
        for index, (key, value) in enumerate(options.items()):
            key_bytes = _encode(key)
            keepalive.append(key_bytes)
            option_keys[index] = ctypes.c_char_p(key_bytes)
            option_values[index] = self._string_node(value, keepalive)

        option_list = MpvNodeList()
        option_list.num = len(options)
        option_list.values = option_values
        option_list.keys = option_keys

        option_node = MpvNode()
        option_node.format = MPV_FORMAT_NODE_MAP
        option_node.u.list = ctypes.pointer(option_list)
        command_values[options_index] = option_node

        command_list = MpvNodeList()
        command_list.num = num_args
        command_list.values = command_values
        command_list.keys = None

        root = MpvNode()
        root.format = MPV_FORMAT_NODE_ARRAY
        root.u.list = ctypes.pointer(command_list)

        result = MpvNode()
        self._check(
            self._lib.mpv_command_node(
                self._handle, ctypes.byref(root), ctypes.byref(result)
            )
        )
        try:
            response = _parse_node(result)
            entry_id = (
                response.get("playlist_entry_id")
                if isinstance(response, dict)
                else None
            )
            self._playlist_entries = (entry_id,) if entry_id is not None else ()
        finally:
            self._lib.mpv_free_node_contents(ctypes.byref(result))
        self._started_current_entry = False
        self._loaded = False
        self._state = State.Opening

    def _set_property_string(self, name: str, value: str, check: bool = False) -> int:
        with self._lock:
            if self._closed:
                return -1
            result = self._lib.mpv_set_property_string(
                self._handle,
                _encode(name),
                _encode(value),
            )
            if check:
                self._check(result)
            return result

    def _set_property_flag(self, name: str, value: bool) -> None:
        with self._lock:
            if self._closed:
                return
            flag = ctypes.c_int(1 if value else 0)
            self._check(
                self._lib.mpv_set_property(
                    self._handle,
                    _encode(name),
                    MPV_FORMAT_FLAG,
                    ctypes.byref(flag),
                )
            )

    def _set_property_double(self, name: str, value: float) -> None:
        with self._lock:
            if self._closed:
                return
            number = ctypes.c_double(float(value))
            self._check(
                self._lib.mpv_set_property(
                    self._handle,
                    _encode(name),
                    MPV_FORMAT_DOUBLE,
                    ctypes.byref(number),
                )
            )

    def _get_property_double(self, name: str) -> float | None:
        with self._lock:
            if self._closed:
                return None
            number = ctypes.c_double()
            result = self._lib.mpv_get_property(
                self._handle,
                _encode(name),
                MPV_FORMAT_DOUBLE,
                ctypes.byref(number),
            )
            if result < 0:
                return None
            return float(number.value)

    def _get_property_flag(self, name: str) -> bool | None:
        with self._lock:
            if self._closed:
                return None
            flag = ctypes.c_int()
            result = self._lib.mpv_get_property(
                self._handle,
                _encode(name),
                MPV_FORMAT_FLAG,
                ctypes.byref(flag),
            )
            if result < 0:
                return None
            return bool(flag.value)

    def _get_property_string(self, name: str) -> str | None:
        with self._lock:
            if self._closed:
                return None
            value = self._lib.mpv_get_property_string(self._handle, _encode(name))
            if not value:
                return None
            try:
                return ctypes.cast(value, ctypes.c_char_p).value.decode(
                    "utf-8", errors="replace"
                )
            finally:
                self._lib.mpv_free(value)

    def _get_property_node(self, name: str) -> Any:
        with self._lock:
            if self._closed:
                return None
            node = MpvNode()
            result = self._lib.mpv_get_property(
                self._handle,
                _encode(name),
                MPV_FORMAT_NODE,
                ctypes.byref(node),
            )
            if result < 0:
                return None
            try:
                return _parse_node(node)
            finally:
                self._lib.mpv_free_node_contents(ctypes.byref(node))

    def _event_loop(self) -> None:
        try:
            while not self._closed:
                event_ptr = self._lib.mpv_wait_event(self._handle, 0.1)
                if not event_ptr or event_ptr.contents.event_id == MPV_EVENT_NONE:
                    continue
                event = event_ptr.contents
                if event.event_id == MPV_EVENT_SHUTDOWN:
                    break
                with self._lock:
                    if self._closed:
                        break
                    end_event = self._handle_event(event)
                if end_event is not None and self._end_callback:
                    try:
                        self._end_callback(end_event)
                    except Exception:
                        logger.exception("MPV end-of-file callback failed")
        except Exception:
            logger.exception("MPV event loop failed")
        finally:
            with self._lock:
                if not self._closed:
                    self._state = State.Error
                self._closed = True
            self._destroy_handle()

    def _handle_event(self, event: MpvEvent) -> MpvEndEvent | None:
        if self._state in (
            State.NothingSpecial,
            State.Stopped,
            State.Ended,
            State.Error,
        ):
            return None
        if event.event_id == MPV_EVENT_START_FILE:
            entry_id = (
                ctypes.cast(event.data, ctypes.POINTER(ctypes.c_int64))[0]
                if event.data
                else None
            )
            self._started_current_entry = (
                not self._playlist_entries or entry_id in self._playlist_entries
            )
            if self._started_current_entry:
                self._state = State.Opening
        elif event.event_id == MPV_EVENT_FILE_LOADED and self._started_current_entry:
            self._loaded = True
            self._state = (
                State.Paused if self._get_property_flag("pause") else State.Playing
            )
            self._apply_pending_seek()
        elif event.event_id == MPV_EVENT_END_FILE:
            return self._handle_end_file(event)
        return None

    def _handle_end_file(self, event: MpvEvent) -> MpvEndEvent | None:
        reason = MPV_END_FILE_REASON_ERROR
        error = event.error
        if event.data:
            end_file = ctypes.cast(
                event.data,
                ctypes.POINTER(MpvEventEndFile),
            ).contents
            if (
                self._playlist_entries
                and end_file.playlist_entry_id not in self._playlist_entries
            ):
                return None
            reason = end_file.reason
            error = end_file.error
            if reason == MPV_END_FILE_REASON_REDIRECT:
                self._playlist_entries = range(
                    end_file.playlist_insert_id,
                    end_file.playlist_insert_id + end_file.playlist_insert_num_entries,
                )
        elif not self._started_current_entry:
            return None

        self._loaded = False
        self._started_current_entry = False
        if reason == MPV_END_FILE_REASON_EOF:
            self._state = State.Ended
            return MpvEndEvent(reason, self._current_media)
        elif reason == MPV_END_FILE_REASON_STOP:
            self._state = State.Stopped
        elif reason == MPV_END_FILE_REASON_REDIRECT:
            self._state = State.Opening
        else:
            self._state = State.Error
            return MpvEndEvent(MPV_END_FILE_REASON_ERROR, self._current_media, error)
        return None

    def _apply_pending_seek(self) -> None:
        if self._pending_time is not None:
            seconds = self._pending_time
            self._pending_time = None
            self._command("seek", seconds, "absolute", "exact", check=False)
        elif self._pending_position is not None:
            position = self._pending_position
            self._pending_position = None
            self.set_position(position)

    def set_media(self, media: MpvMedia) -> None:
        with self._lock:
            self._current_media = media
            self._loaded = False
            self._playlist_entries = ()
            self._started_current_entry = False
            self._pending_position = None
            self._pending_time = None
            self._state = State.NothingSpecial

    def get_media(self) -> MpvMedia | None:
        return self._current_media

    def set_hwnd(self, hwnd: int) -> None:
        if hwnd:
            self._set_property_string("wid", str(int(hwnd)))

    def play(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._current_media is None:
                return
            if not self._loaded and self._state != State.Opening:
                self._load_current()
            self._set_property_flag("pause", False)
            if self._state != State.Opening:
                self._state = State.Playing

    def pause(self, paused: bool | None = None) -> None:
        with self._lock:
            if paused is None:
                current_pause = self._get_property_flag("pause")
                if current_pause is None:
                    return
                paused = not current_pause
            self._set_property_flag("pause", paused)
            if self._loaded:
                self._state = State.Paused if paused else State.Playing

    def stop(self) -> None:
        with self._lock:
            self._command("stop", check=False)
            self._loaded = False
            self._playlist_entries = ()
            self._started_current_entry = False
            self._pending_position = None
            self._pending_time = None
            self._state = State.Stopped

    def get_length(self) -> int:
        duration = self._get_property_double("duration")
        if duration is None or duration <= 0:
            return -1
        return int(duration * 1000)

    def get_time(self) -> int:
        elapsed = self._get_property_double("time-pos")
        if elapsed is None:
            elapsed = self._get_property_double("playback-time")
        if elapsed is None or elapsed < 0:
            return -1
        return int(elapsed * 1000)

    def set_time(self, milliseconds: int) -> None:
        seconds = max(0.0, float(milliseconds) / 1000)
        with self._lock:
            if not self._loaded:
                self._pending_time = seconds
                self._pending_position = None
                return
            self._command("seek", seconds, "absolute", "exact", check=False)

    def get_position(self) -> float:
        percent = self._get_property_double("percent-pos")
        if percent is not None and percent >= 0:
            return max(0.0, min(1.0, percent / 100))

        length = self.get_length()
        elapsed = self.get_time()
        if length <= 0 or elapsed < 0:
            return -1
        return max(0.0, min(1.0, elapsed / length))

    def set_position(self, position: float) -> None:
        position = max(0.0, min(1.0, float(position)))
        with self._lock:
            if not self._loaded:
                self._pending_position = position
                self._pending_time = None
                return
            self._command(
                "seek", position * 100, "absolute-percent", "exact", check=False
            )

    def get_state(self) -> State:
        with self._lock:
            if self._state in (
                State.NothingSpecial,
                State.Opening,
                State.Error,
                State.Ended,
                State.Stopped,
            ):
                return self._state
            if self._get_property_flag("idle-active"):
                return State.Stopped
            paused = self._get_property_flag("pause")
            if paused is not None:
                return State.Paused if paused else State.Playing
            return self._state

    def get_rate(self) -> float:
        return self._get_property_double("speed") or 1.0

    def set_rate(self, rate: float) -> None:
        self._set_property_double("speed", max(0.1, float(rate)))

    def audio_set_volume(self, volume: float) -> None:
        self._set_property_double("volume", max(0.0, min(350.0, float(volume))))

    def get_audio_output_devices(self) -> list[dict[str, str]]:
        with self._lock:
            if self._closed:
                return []
            raw_devices = self._get_property_node("audio-device-list")

        devices: list[dict[str, str]] = []
        seen = set()
        if not isinstance(raw_devices, list):
            return devices

        for device in raw_devices:
            if not isinstance(device, dict):
                continue
            device_id = str(device.get("name") or device.get("id") or "")
            description = str(device.get("description") or device_id)
            if not device_id or device_id == "auto" or device_id in seen:
                continue
            devices.append({"id": device_id, "description": description})
            seen.add(device_id)
        return devices

    def get_audio_output_device(self) -> str:
        with self._lock:
            if self._closed:
                return ""
            device_id = self._get_property_string("audio-device")
        if not device_id or device_id == "auto":
            return ""
        return device_id

    def set_audio_output_device(self, device_id: str | None) -> bool:
        with self._lock:
            if self._closed:
                return False
            result = self._set_property_string("audio-device", device_id or "auto")
        return result >= 0

    def get_track_list(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                return []
            tracks = self._get_property_node("track-list")
        return tracks if isinstance(tracks, list) else []

    def get_audio_tracks(self) -> list[dict[str, Any]]:
        tracks = self.get_track_list()
        return [t for t in tracks if isinstance(t, dict) and t.get("type") == "audio"]

    def get_current_audio_track(self) -> str:
        with self._lock:
            if self._closed:
                return ""
            return self._get_property_string("aid") or ""

    def set_audio_track(self, track_id: int | str) -> bool:
        with self._lock:
            if self._closed:
                return False
            result = self._set_property_string("aid", str(track_id))
        return result >= 0

    def add_audio_track(
        self, url: str, select: bool = True, title: str = "", lang: str = ""
    ) -> bool:
        with self._lock:
            if self._closed:
                return False
            flag = "select" if select else "auto"
            args = ["audio-add", url, flag]
            if title:
                args.append(title)
                if lang:
                    args.append(lang)
            result = self._command(*args, check=False)
        return result == 0

    def set_equalizer(self, equalizer: Any) -> None:
        if hasattr(equalizer, "apply_to_mpv"):
            equalizer.apply_to_mpv(self)
        elif hasattr(equalizer, "preamp") and hasattr(equalizer, "bands"):
            self.apply_equalizer(equalizer.preamp, equalizer.bands)

    # Standard 15-band ISO (2/3-octave) graphic-equalizer center frequencies.
    _EQ_FREQUENCIES = (
        25,
        40,
        63,
        100,
        160,
        250,
        400,
        630,
        1000,
        1600,
        2500,
        4000,
        6300,
        10000,
        16000,
    )

    # The two extreme bands behave like a real graphic EQ's end sliders: the
    # lowest is a low-shelf and the highest is a high-shelf, so they lift/cut
    # *everything* below 25 Hz (sub-bass) or above 16 kHz (air) instead of only
    # a narrow peak around the center. A Butterworth-ish Q (0.7) gives a smooth
    # shelf with no ripple or overshoot. The 13 bands in between stay peaking.
    _SHELF_Q = 0.7

    def apply_equalizer(self, preamp: float, bands: list[float]) -> None:
        """Build an FFmpeg audio-filter chain from the preamp/band gains.

        A single leading ``volume`` stage applies the preamp. The lowest band is
        rendered as a low-shelf and the highest as a high-shelf; the bands in
        between are peaking biquads on the ISO graphic-EQ grid. Only a preamp or
        band that differs from 0 is emitted, and an empty chain clears ``af``.

        Runs under the backend lock and is a no-op once the handle is closed so
        it can be called safely from GUI callbacks while playback tears down.
        """
        try:
            preamp = float(preamp)
        except TypeError, ValueError:
            preamp = 0.0

        filters = []
        if abs(preamp) > 0.001:
            filters.append(f"volume={preamp:g}dB")
        # The 16 kHz band is always the high shelf, regardless of how many band
        # gains were supplied (a short list simply omits later bands).
        high_shelf_index = len(self._EQ_FREQUENCIES) - 1
        for index, (frequency, raw_gain) in enumerate(
            zip(self._EQ_FREQUENCIES, bands or [])
        ):
            try:
                gain = float(raw_gain)
            except TypeError, ValueError:
                continue
            if abs(gain) <= 0.001:
                continue
            if index == 0:
                filters.append(
                    f"lowshelf=f={frequency}:t=q:w={self._SHELF_Q:g}:g={gain:g}"
                )
            elif index == high_shelf_index:
                filters.append(
                    f"highshelf=f={frequency}:t=q:w={self._SHELF_Q:g}:g={gain:g}"
                )
            else:
                # Q=2 keeps 2/3-octave bands from overlapping into each other,
                # so the chain tracks the per-band gains like a real graphic EQ.
                filters.append(f"equalizer=f={frequency}:t=q:w=2:g={gain:g}")

        value = f"lavfi=[{','.join(filters)}]" if filters else ""
        with self._lock:
            if self._closed:
                return
            self._set_property_string("af", value)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            event_thread = self._event_thread
            if event_thread is not None:
                try:
                    self._lib.mpv_wakeup(self._handle)
                except Exception:
                    pass

        if event_thread is None:
            self._destroy_handle()
        elif threading.current_thread() is not event_thread:
            event_thread.join(timeout=1)

    def _destroy_handle(self) -> None:
        handle, self._handle = self._handle, None
        if handle:
            try:
                self._lib.mpv_terminate_destroy(handle)
            except Exception:
                logger.exception("Could not destroy MPV handle")

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


logger = logging.getLogger(__name__)

_audio_devices_cache: list[dict[str, str]] = []
_audio_devices_cache_time: float = 0.0
_audio_devices_lock = threading.Lock()


def get_available_audio_output_devices(
    force_refresh: bool = False,
) -> list[dict[str, str]]:
    global _audio_devices_cache, _audio_devices_cache_time
    now = time.time()
    with _audio_devices_lock:
        if (
            not force_refresh
            and _audio_devices_cache
            and (now - _audio_devices_cache_time < 15.0)
        ):
            return list(_audio_devices_cache)

        try:
            player = MpvMediaPlayer()
            try:
                devices = player.get_audio_output_devices()
                _audio_devices_cache = devices
                _audio_devices_cache_time = now
                return list(devices)
            finally:
                player.close()
        except Exception as exc:
            logger.debug(f"Failed to query MPV audio devices: {exc}")
            return list(_audio_devices_cache) if _audio_devices_cache else []
