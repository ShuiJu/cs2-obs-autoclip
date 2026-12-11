"""Best-effort Windows tuning for the current process only."""

from __future__ import annotations

import ctypes as C
import struct
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterator, Literal

if TYPE_CHECKING:
    from .config import SystemConfig

_Status = Literal["disabled", "unavailable", "ready", "applied", "failed"]
_DWORD = C.c_uint32
_WORD = C.c_uint16
_HANDLE = C.c_void_p
_BOOL = C.c_int32
_DWORD_PTR = C.c_size_t
_RELATION_PROCESSOR_CORE = 0
_ERROR_INSUFFICIENT_BUFFER = 122
_BELOW_NORMAL_PRIORITY_CLASS = 0x4000
_PROCESS_POWER_THROTTLING = 4
_PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
_PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 1


@dataclass(frozen=True)
class TuningAction:
    status: _Status
    detail: str

    @property
    def applied(self) -> bool:
        return self.status == "applied"


@dataclass(frozen=True)
class TuningReport:
    priority: TuningAction
    affinity: TuningAction
    eco_qos: TuningAction


def _entries(data: bytes, *, size_first: bool = False) -> Iterator[tuple[int, int, int]]:
    """Iterate Win32 records with a two-DWORD size/type header."""
    offset = 0
    while offset < len(data):
        if len(data) - offset < 8:
            raise ValueError("Truncated Win32 topology header")
        a, b = struct.unpack_from("<II", data, offset)
        size, kind = (a, b) if size_first else (b, a)
        if size < 8 or size > len(data) - offset:
            raise ValueError("Invalid Win32 topology entry size")
        yield kind, offset, size
        offset += size


def _parse_processor_cores(data: bytes) -> dict[int, dict[int, int]]:
    """Return efficiency class -> group -> logical processor mask (64-bit ABI)."""
    classes: dict[int, dict[int, int]] = {}
    for relationship, offset, size in _entries(data):
        if relationship != _RELATION_PROCESSOR_CORE:
            continue
        # 8-byte outer header, then Flags, EfficiencyClass, 20 bytes (reserved
        # or relative performance/efficiency), and WORD GroupCount at offset 30.
        # GROUP_AFFINITY begins at 32: KAFFINITY mask, WORD group, WORD reserved[3].
        if size < 48:
            raise ValueError("Truncated processor core entry")
        group_count = struct.unpack_from("<H", data, offset + 30)[0]
        if not group_count or size < 32 + group_count * 16:
            raise ValueError("Invalid processor core group count")
        for index in range(group_count):
            mask, group = struct.unpack_from("<QH", data, offset + 32 + index * 16)
            if mask:
                masks = classes.setdefault(data[offset + 9], {})
                masks[group] = masks.get(group, 0) | mask
    return classes


def _eligible_cpu_sets(data: bytes, masks: dict[int, int]) -> list[int]:
    ids: set[int] = set()
    for kind, offset, size in _entries(data, size_first=True):
        if kind != 0:  # CpuSetInformation
            continue
        if size < 32:
            raise ValueError("Truncated CPU Set entry")
        cpu_set_id, group, bit = struct.unpack_from("<IHB", data, offset + 8)
        flags = data[offset + 19]
        # CPU Sets assigned exclusively to another process are unavailable.
        if flags & 0x02 and not flags & 0x04:
            continue
        if bit < 64 and masks.get(group, 0) & (1 << bit):
            ids.add(cpu_set_id)
    return sorted(ids)


def _api(kernel, name: str, restype, *argtypes):
    function = getattr(kernel, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


def _api_error(name: str) -> OSError:
    return OSError(f"{name} (Win32 error {C.get_last_error()})")


def _query_buffer(call: Callable, name: str) -> bytes:
    size = _DWORD()
    if call(None, 0, C.byref(size)):
        return b""
    if C.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or not size.value:
        raise _api_error(name)
    # Retry if CPU hotplug grows the result between the size probe and query.
    for _ in range(3):
        capacity = size.value
        data = C.create_string_buffer(capacity)
        if call(data, capacity, C.byref(size)):
            if size.value > capacity:
                raise ValueError(f"Invalid result length from {name}")
            return data[:size.value]
        if C.get_last_error() != _ERROR_INSUFFICIENT_BUFFER or size.value <= capacity:
            break
    raise _api_error(name)


def _topology(kernel) -> dict[int, dict[int, int]]:
    name = "GetLogicalProcessorInformationEx"
    api = _api(kernel, name, _BOOL, _DWORD, C.c_void_p, C.POINTER(_DWORD))

    def query(buffer, capacity, size):
        return api(_RELATION_PROCESSOR_CORE, buffer, size)

    return _parse_processor_cores(_query_buffer(query, name))


class _GroupAffinity(C.Structure):
    _fields_ = [("mask", _DWORD_PTR), ("group", _WORD), ("reserved", _WORD * 3)]


def _process_in_group(kernel, process, group: int, system_groups: set[int]) -> bool:
    if system_groups == {group}:
        return True
    # The process group must match, and Windows 11 can report the calling
    # thread's primary group when querying the current process's mask.
    group_query = _api(
        kernel, "GetProcessGroupAffinity", _BOOL, _HANDLE, C.POINTER(_WORD), C.POINTER(_WORD)
    )
    count = _WORD(len(system_groups))
    groups = (_WORD * count.value)()
    if not group_query(process, C.byref(count), groups) or count.value != 1 or groups[0] != group:
        return False
    current_thread = _api(kernel, "GetCurrentThread", _HANDLE)
    thread_query = _api(kernel, "GetThreadGroupAffinity", _BOOL, _HANDLE, C.POINTER(_GroupAffinity))
    thread = _GroupAffinity()
    return bool(thread_query(current_thread(), C.byref(thread)) and thread.group == group)


def _set_priority(kernel, process, apply: bool) -> TuningAction:
    name = "SetPriorityClass"
    setter = _api(kernel, name, _BOOL, _HANDLE, _DWORD)
    if not apply:
        return TuningAction("ready", "Below-normal process priority")
    if not setter(process, _BELOW_NORMAL_PRIORITY_CLASS):
        raise _api_error(name)
    return TuningAction("applied", "Below-normal process priority")


def _set_cpu_sets(kernel, process, masks: dict[int, int], apply: bool) -> TuningAction:
    name = "GetSystemCpuSetInformation"
    query = _api(kernel, name, _BOOL, C.c_void_p, _DWORD, C.POINTER(_DWORD), _HANDLE, _DWORD)
    setter_name = "SetProcessDefaultCpuSets"
    setter = _api(kernel, setter_name, _BOOL, _HANDLE, C.POINTER(_DWORD), _DWORD)
    data = _query_buffer(lambda buffer, capacity, size: query(buffer, capacity, size, process, 0), name)
    ids = _eligible_cpu_sets(data, masks)
    if not ids:
        return TuningAction("unavailable", "No eligible efficiency-core CPU Sets")
    detail = f"{len(ids)} efficiency-core CPU Set(s) as process defaults (soft affinity)"
    if not apply:
        return TuningAction("ready", detail)
    if not setter(process, (_DWORD * len(ids))(*ids), len(ids)):
        raise _api_error(setter_name)
    return TuningAction("applied", detail)


def _set_affinity(kernel, process, apply: bool) -> TuningAction:
    if C.sizeof(_DWORD_PTR) != 8:
        return TuningAction("unavailable", "Processor topology detection needs 64-bit Python")
    classes = _topology(kernel)
    if len(classes) < 2:
        return TuningAction("unavailable", "No distinct efficiency-core class detected")
    performance_class = max(classes)
    masks: dict[int, int] = {}
    for efficiency_class, group_masks in classes.items():
        if efficiency_class < performance_class:
            for group, mask in group_masks.items():
                masks[group] = masks.get(group, 0) | mask
    if len(masks) == 1:
        group, mask = next(iter(masks.items()))
        system_groups = {g for group_masks in classes.values() for g in group_masks}
        if _process_in_group(kernel, process, group, system_groups):
            name = "GetProcessAffinityMask"
            query = _api(kernel, name, _BOOL, _HANDLE, C.POINTER(_DWORD_PTR), C.POINTER(_DWORD_PTR))
            process_mask, system_mask = _DWORD_PTR(), _DWORD_PTR()
            if not query(process, C.byref(process_mask), C.byref(system_mask)):
                raise _api_error(name)
            if process_mask.value and system_mask.value:
                allowed = mask & process_mask.value & system_mask.value
                if not allowed:
                    return TuningAction("unavailable", "Process affinity excludes all efficiency cores")
                name = "SetProcessAffinityMask"
                setter = _api(kernel, name, _BOOL, _HANDLE, _DWORD_PTR)
                detail = f"Efficiency cores in group {group}, mask {allowed:#x}"
                if not apply:
                    return TuningAction("ready", detail)
                if not setter(process, allowed):
                    raise _api_error(name)
                return TuningAction("applied", detail)
    return _set_cpu_sets(kernel, process, masks, apply)


class _PowerThrottlingState(C.Structure):
    _fields_ = [("version", _DWORD), ("control_mask", _DWORD), ("state_mask", _DWORD)]


def _set_eco_qos(kernel, process, apply: bool) -> TuningAction:
    name = "SetProcessInformation"
    setter = _api(kernel, name, _BOOL, _HANDLE, _DWORD, C.c_void_p, _DWORD)
    detail = "EcoQoS execution-speed throttling"
    if not apply:
        return TuningAction("ready", detail)
    state = _PowerThrottlingState(
        _PROCESS_POWER_THROTTLING_CURRENT_VERSION,
        _PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
        _PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
    )
    if not setter(process, _PROCESS_POWER_THROTTLING, C.byref(state), C.sizeof(state)):
        raise _api_error(name)
    return TuningAction("applied", detail)


def tune_process(config: SystemConfig, *, apply: bool = True) -> TuningReport:
    """Apply enabled tuning actions independently; apply=False is read-only."""
    disabled = TuningAction("disabled", "Disabled by configuration")
    requested = config.below_normal_priority, config.bind_to_ecores, config.eco_qos
    if not any(requested):
        return TuningReport(disabled, disabled, disabled)
    if sys.platform != "win32":
        unavailable = TuningAction("unavailable", "Windows only")
        return TuningReport(*(unavailable if enabled else disabled for enabled in requested))
    try:
        kernel = C.WinDLL("kernel32", use_last_error=True)
        process = _api(kernel, "GetCurrentProcess", _HANDLE)()
    except (OSError, AttributeError) as error:
        unavailable = TuningAction("unavailable", str(error))
        return TuningReport(*(unavailable if enabled else disabled for enabled in requested))

    def action(enabled: bool, run: Callable) -> TuningAction:
        if not enabled:
            return disabled
        try:
            return run(kernel, process, apply)
        except AttributeError as error:
            return TuningAction("unavailable", str(error))
        except (OSError, ValueError) as error:
            return TuningAction("failed", str(error))

    return TuningReport(
        action(config.below_normal_priority, _set_priority),
        action(config.bind_to_ecores, _set_affinity),
        action(config.eco_qos, _set_eco_qos),
    )
