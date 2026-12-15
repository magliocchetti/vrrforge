"""Windows display plumbing: DisplayConfig API, registry EDIDs, EDID overrides, driver restart.

Read-only except for these functions:
  registry (need an elevated / admin process): write_edid_override, _write_override_blocks,
      restore_from_backup, remove_edid_override
  driver (admin): restart_display_driver, _setupdi_state_change
  files (user profile, %LOCALAPPDATA%\\vrrforge): backup_dir, backup_override_state, write_edid_override
"""
from __future__ import annotations

import ctypes as C
import ctypes.wintypes as W
import datetime as _dt
import json
import os
import re
import subprocess
import time
import winreg
from dataclasses import dataclass, field

user32 = C.WinDLL("user32", use_last_error=True)

QDC_ONLY_ACTIVE_PATHS = 0x2
DEVINFO_GET_TARGET_NAME = 2
DEVINFO_GET_ADVANCED_COLOR_INFO = 9
DEVINFO_GET_SDR_WHITE_LEVEL = 11
DEVINFO_GET_ADVANCED_COLOR_INFO_2 = 15

OUTPUT_TECH = {
    0xFFFFFFFF: "OTHER", 0: "HD15 (VGA)", 1: "S-Video", 2: "Composite", 3: "Component", 4: "DVI", 5: "HDMI", 6: "LVDS",
    8: "D-JPN", 9: "SDI", 10: "DisplayPort (external)", 11: "DisplayPort (embedded)", 12: "UDI (external)",
    13: "UDI (embedded)", 14: "SDTV dongle", 15: "Miracast", 16: "Indirect wired", 17: "Indirect virtual",
    18: "DisplayPort USB tunnel", 0x80000000: "INTERNAL",
}
COLOR_ENCODING = {0: "RGB", 1: "YCbCr444", 2: "YCbCr422", 3: "YCbCr420", 4: "Intensity"}
COLOR_MODE = {0: "SDR", 1: "WCG", 2: "HDR"}


class LUID(C.Structure):
    _fields_ = [("LowPart", W.DWORD), ("HighPart", W.LONG)]


class Rational(C.Structure):
    _fields_ = [("Numerator", C.c_uint32), ("Denominator", C.c_uint32)]


class PathSourceInfo(C.Structure):
    _fields_ = [("adapterId", LUID), ("id", C.c_uint32), ("modeInfoIdx", C.c_uint32), ("statusFlags", C.c_uint32)]


class PathTargetInfo(C.Structure):
    _fields_ = [("adapterId", LUID), ("id", C.c_uint32), ("modeInfoIdx", C.c_uint32),
                ("outputTechnology", C.c_int32), ("rotation", C.c_uint32), ("scaling", C.c_uint32),
                ("refreshRate", Rational), ("scanLineOrdering", C.c_uint32), ("targetAvailable", W.BOOL),
                ("statusFlags", C.c_uint32)]


class PathInfo(C.Structure):
    _fields_ = [("sourceInfo", PathSourceInfo), ("targetInfo", PathTargetInfo), ("flags", C.c_uint32)]


class Region(C.Structure):
    _fields_ = [("cx", C.c_uint32), ("cy", C.c_uint32)]


class VideoSignalInfo(C.Structure):
    _fields_ = [("pixelRate", C.c_uint64), ("hSyncFreq", Rational), ("vSyncFreq", Rational),
                ("activeSize", Region), ("totalSize", Region), ("videoStandard", C.c_uint32),
                ("scanLineOrdering", C.c_uint32)]


class ModeUnion(C.Union):
    _fields_ = [("targetVideoSignalInfo", VideoSignalInfo), ("_pad", C.c_byte * 48)]


class ModeInfo(C.Structure):
    _fields_ = [("infoType", C.c_uint32), ("id", C.c_uint32), ("adapterId", LUID), ("u", ModeUnion)]


class DevInfoHeader(C.Structure):
    _fields_ = [("type", C.c_int32), ("size", C.c_uint32), ("adapterId", LUID), ("id", C.c_uint32)]


class TargetDeviceName(C.Structure):
    _fields_ = [("header", DevInfoHeader), ("flags", C.c_uint32), ("outputTechnology", C.c_int32),
                ("edidManufactureId", C.c_uint16), ("edidProductCodeId", C.c_uint16),
                ("connectorInstance", C.c_uint32), ("monitorFriendlyDeviceName", C.c_wchar * 64),
                ("monitorDevicePath", C.c_wchar * 128)]


class AdvColorInfo(C.Structure):
    _fields_ = [("header", DevInfoHeader), ("value", C.c_uint32), ("colorEncoding", C.c_int32),
                ("bitsPerColorChannel", C.c_uint32)]


class AdvColorInfo2(C.Structure):
    _fields_ = [("header", DevInfoHeader), ("value", C.c_uint32), ("colorEncoding", C.c_int32),
                ("bitsPerColorChannel", C.c_uint32), ("activeColorMode", C.c_int32)]


class SdrWhite(C.Structure):
    _fields_ = [("header", DevInfoHeader), ("SDRWhiteLevel", C.c_uint32)]


@dataclass
class TargetPath:
    target_id: int
    adapter_luid: tuple
    output_technology: str
    friendly_name: str
    device_path: str
    instance_id: str | None
    refresh_hz: float
    active_mode: dict
    color: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _instance_from_path(path: str) -> str | None:
    # \\?\DISPLAY#AUS27D0#4&...&UID4165#{...}
    m = re.match(r"\\\\\?\\(DISPLAY)#([^#]+)#([^#]+)#", path)
    return f"{m.group(1)}\\{m.group(2)}\\{m.group(3)}" if m else None


def _get_info(struct_cls, info_type: int, adapter: LUID, target_id: int):
    s = struct_cls()
    s.header.type, s.header.size, s.header.adapterId, s.header.id = info_type, C.sizeof(struct_cls), adapter, target_id
    r = user32.DisplayConfigGetDeviceInfo(C.byref(s))
    return s if r == 0 else None


def query_paths() -> list[TargetPath]:
    n_paths, n_modes = C.c_uint32(), C.c_uint32()
    for _ in range(5):   # the topology can change between the two calls (hot-plug, MST re-enumeration)
        if user32.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, C.byref(n_paths), C.byref(n_modes)):
            return []
        paths = (PathInfo * n_paths.value)()
        modes = (ModeInfo * n_modes.value)()
        r = user32.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, C.byref(n_paths), paths, C.byref(n_modes), modes,
                                      None)
        if r == 0:
            break
        if r != 122:     # anything but ERROR_INSUFFICIENT_BUFFER is final
            return []
    else:
        return []
    out = []
    for p in paths[:n_paths.value]:
        t = p.targetInfo
        name = _get_info(TargetDeviceName, DEVINFO_GET_TARGET_NAME, t.adapterId, t.id)
        rr = t.refreshRate.Numerator / t.refreshRate.Denominator if t.refreshRate.Denominator else 0.0
        mode = {}
        if t.modeInfoIdx != 0xFFFFFFFF and t.modeInfoIdx < n_modes.value:
            v = modes[t.modeInfoIdx].u.targetVideoSignalInfo
            vs = v.vSyncFreq.Numerator / v.vSyncFreq.Denominator if v.vSyncFreq.Denominator else 0
            mode = {"active": f"{v.activeSize.cx}x{v.activeSize.cy}", "total": f"{v.totalSize.cx}x{v.totalSize.cy}",
                    "pixel_clock_mhz": round(v.pixelRate / 1e6, 3), "vsync_hz": round(vs, 3)}
        color = {}
        a2 = _get_info(AdvColorInfo2, DEVINFO_GET_ADVANCED_COLOR_INFO_2, t.adapterId, t.id)
        if a2:
            v = a2.value
            color = {"api": "ADVANCED_COLOR_INFO_2", "advanced_color_supported": bool(v & 1),
                     "advanced_color_active": bool(v & 2), "limited_by_policy": bool(v & 8),
                     "hdr_supported": bool(v & 16), "hdr_user_enabled": bool(v & 32),
                     "wcg_supported": bool(v & 64), "wcg_user_enabled": bool(v & 128),
                     "encoding": COLOR_ENCODING.get(a2.colorEncoding, a2.colorEncoding),
                     "bpc": a2.bitsPerColorChannel, "active_mode": COLOR_MODE.get(a2.activeColorMode)}
        else:
            a1 = _get_info(AdvColorInfo, DEVINFO_GET_ADVANCED_COLOR_INFO, t.adapterId, t.id)
            if a1:
                v = a1.value
                # Before Windows 11 24H2 "advanced color" means HDR unless wide color is enforced (ACM)
                color = {"api": "ADVANCED_COLOR_INFO", "advanced_color_supported": bool(v & 1),
                         "advanced_color_enabled": bool(v & 2), "wide_color_enforced": bool(v & 4),
                         "hdr_supported": bool(v & 1) and not bool(v & 4),
                         "hdr_user_enabled": bool(v & 2) and not bool(v & 4),
                         "wcg_user_enabled": bool(v & 2) and bool(v & 4),
                         "encoding": COLOR_ENCODING.get(a1.colorEncoding, a1.colorEncoding),
                         "bpc": a1.bitsPerColorChannel}
        sw = _get_info(SdrWhite, DEVINFO_GET_SDR_WHITE_LEVEL, t.adapterId, t.id)
        if sw:
            color["sdr_white_nits"] = round(sw.SDRWhiteLevel / 1000 * 80, 1)
        dev_path = name.monitorDevicePath if name else ""
        out.append(TargetPath(
            target_id=t.id, adapter_luid=(t.adapterId.HighPart, t.adapterId.LowPart),
            output_technology=OUTPUT_TECH.get(t.outputTechnology & 0xFFFFFFFF, str(t.outputTechnology)),
            friendly_name=name.monitorFriendlyDeviceName if name else "", device_path=dev_path,
            instance_id=_instance_from_path(dev_path), refresh_hz=round(rr, 3), active_mode=mode, color=color))
    return out


# ----------------------------------------------------------------------------- registry EDIDs
ENUM_DISPLAY = r"SYSTEM\CurrentControlSet\Enum\DISPLAY"


def _dp_key(instance_id: str) -> str:
    # DISPLAY\AUS27D0\4&...&UID4165 -> SYSTEM\...\Enum\DISPLAY\AUS27D0\4&...&UID4165\Device Parameters
    parts = instance_id.split("\\")
    return f"{ENUM_DISPLAY}\\{parts[1]}\\{parts[2]}\\Device Parameters"


def registry_edid(instance_id: str) -> bytes | None:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _dp_key(instance_id)) as k:
            v, _ = winreg.QueryValueEx(k, "EDID")
            return bytes(v)
    except OSError:
        return None


def registry_override_blocks(instance_id: str) -> dict[int, bytes]:
    """EDID_OVERRIDE values exactly as stored: {block number: 128 bytes}. Windows allows any subset."""
    blocks: dict[int, bytes] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _dp_key(instance_id) + "\\EDID_OVERRIDE") as k:
            i = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                if name.isdigit():
                    blocks[int(name)] = bytes(val)
                i += 1
    except OSError:
        pass
    return blocks


def registry_override(instance_id: str) -> bytes | None:
    """The override as one byte string, only when it covers blocks 0..n-1 without gaps (else None)."""
    blocks = registry_override_blocks(instance_id)
    if not blocks or sorted(blocks) != list(range(len(blocks))):
        return None
    return b"".join(blocks[n] for n in range(len(blocks)))


def has_override(instance_id: str) -> bool:
    return bool(registry_override_blocks(instance_id))


def effective_edid(instance_id: str) -> bytes | None:
    """What the driver sees: the monitor's EDID with each overridden block substituted at its number.

    Override blocks past the end of the monitor's EDID are appended when they follow on without a gap,
    and the result is trimmed to the extension count that the (possibly overridden) block 0 declares."""
    blocks = registry_override_blocks(instance_id)
    raw = bytearray(registry_edid(instance_id) or b"")
    if len(raw) % 128:
        raw = raw[:len(raw) - len(raw) % 128]
    for n in sorted(blocks):
        blk = blocks[n]
        if len(blk) != 128:
            continue
        if len(raw) >= 128 * (n + 1):
            raw[128 * n:128 * (n + 1)] = blk
        elif len(raw) == 128 * n:
            raw += blk
    if len(raw) >= 128 and raw[:8] == HEADER_BYTES:
        declared = 1 + raw[126]
        if len(raw) > 128 * declared and not _has_eeodb(raw):
            raw = raw[:128 * declared]
    return bytes(raw) or None


def _has_eeodb(raw: bytes) -> bool:
    """HDMI HF-EEODB: the real block count lives in the first CTA extension (see edid.EDID)."""
    return len(raw) >= 256 and raw[128] == 0x02 and raw[130] >= 7 and raw[132] >> 5 == 7 and raw[133] == 0x78


def canonical_instance(instance_id: str) -> str | None:
    """The registry's own spelling of a DISPLAY instance id (input matched case-insensitively)."""
    want = instance_id.replace("/", "\\").upper()
    return next((i for i in all_display_instances() if i.upper() == want), None)


def all_display_instances(pnp_id: str | None = None) -> list[str]:
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ENUM_DISPLAY) as root:
            i = 0
            while True:
                try:
                    model = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                if pnp_id and model.upper() != pnp_id.upper():
                    continue
                with winreg.OpenKey(root, model) as mk:
                    j = 0
                    while True:
                        try:
                            inst = winreg.EnumKey(mk, j)
                        except OSError:
                            break
                        j += 1
                        out.append(f"DISPLAY\\{model}\\{inst}")
    except OSError:
        pass
    return out


# ----------------------------------------------------------------------------- privileged ops
def is_admin() -> bool:
    try:
        return bool(C.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def backup_dir() -> str:
    d = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "vrrforge", "backups")
    os.makedirs(d, exist_ok=True)
    return d


def backup_override_state(instance_id: str) -> str:
    """Record the current state (EDID + any existing override, block by block). Changes nothing."""
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    bk = os.path.join(backup_dir(), f"{instance_id.replace(chr(92), '_')}-{stamp}.json")
    blocks = registry_override_blocks(instance_id)
    prev = registry_override(instance_id)
    tmp = bk + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"instance_id": instance_id, "edid": (registry_edid(instance_id) or b"").hex(),
                   "previous_override": prev.hex() if prev else None,
                   "previous_override_blocks": {str(n): v.hex() for n, v in sorted(blocks.items())} or None},
                  f, indent=1)
    os.replace(tmp, bk)
    return bk


def write_edid_override(instance_id: str, edid: bytes) -> str:
    """Write EDID_OVERRIDE (128-byte REG_BINARY values "0","1",...) like CRU does. Returns backup path.

    The backup is written and validated first; if it cannot be read back nothing is written."""
    if not edid or len(edid) % 128:
        raise ValueError("EDID length must be a non-zero multiple of 128")
    bk = backup_override_state(instance_id)
    try:
        read_backup(bk)
    except ValueError:
        os.remove(bk)
        raise
    _write_override_blocks(instance_id, edid)
    return bk


def _write_override_blocks(instance_id: str, edid: bytes | dict[int, bytes]) -> None:
    """Make EDID_OVERRIDE hold exactly these blocks: write in place (never delete first), then drop others.

    `edid` is a byte string (blocks 0..n-1) or an explicit {block number: 128 bytes} mapping."""
    if isinstance(edid, dict):
        blocks = dict(edid)
    else:
        if not edid or len(edid) % 128:
            raise ValueError("EDID length must be a non-zero multiple of 128")
        blocks = {n: edid[128 * n:128 * (n + 1)] for n in range(len(edid) // 128)}
    if not blocks or any(len(v) != 128 for v in blocks.values()):
        raise ValueError("override blocks must be 128 bytes each")
    key = _dp_key(instance_id) + "\\EDID_OVERRIDE"
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, key, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
        for n, v in sorted(blocks.items()):
            winreg.SetValueEx(k, str(n), 0, winreg.REG_BINARY, v)
        stale, i = [], 0
        while True:
            try:
                name = winreg.EnumValue(k, i)[0]
            except OSError:
                break
            i += 1
            if name.isdigit() and int(name) not in blocks:
                stale.append(name)
        for name in stale:
            winreg.DeleteValue(k, name)


def latest_backup(instance_id: str) -> str | None:
    prefix = instance_id.replace(chr(92), "_").upper() + "-"

    def stamp(f: str) -> tuple:       # "<prefix>-YYYYMMDD-HHMMSS[-ffffff].json" -> numeric, case-free order
        return tuple(int(x) for x in re.findall(r"\d+", f[len(prefix):]))

    files = sorted((f for f in os.listdir(backup_dir()) if f.upper().startswith(prefix) and f.endswith(".json")),
                   key=stamp)
    return os.path.join(backup_dir(), files[-1]) if files else None


HEADER_BYTES = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00])


def _backup_blocks(bk: dict) -> dict[int, bytes] | None:
    """The previous override recorded in a backup as {block: bytes}, or None if there was none."""
    if bk.get("previous_override_blocks"):
        return {int(n): bytes.fromhex(v) for n, v in bk["previous_override_blocks"].items()}
    if bk.get("previous_override"):                    # backups written before block numbers were kept
        raw = bytes.fromhex(bk["previous_override"])
        return {n: raw[128 * n:128 * (n + 1)] for n in range(len(raw) // 128)}
    return None


def read_backup(path: str) -> dict:
    """Load and validate a backup file. Raises ValueError if it is not a usable vrrforge backup."""
    try:
        with open(path, encoding="utf-8") as f:
            bk = json.load(f)
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read backup: {e}") from None
    if not isinstance(bk, dict) or not isinstance(bk.get("instance_id"), str):
        raise ValueError("no instance_id")
    if not re.fullmatch(r"(?i)DISPLAY\\[^\\]+\\[^\\]+", bk["instance_id"]):
        raise ValueError("instance_id is not a DISPLAY\\<model>\\<instance> id")
    blocks_raw, legacy = bk.get("previous_override_blocks"), bk.get("previous_override")
    try:
        if blocks_raw is not None:
            if not isinstance(blocks_raw, dict) or not blocks_raw:
                raise ValueError
            for n, v in blocks_raw.items():
                if not str(n).isdigit() or len(bytes.fromhex(v)) != 128:
                    raise ValueError
        elif legacy is not None:
            # Older backups flattened the override; only a complete EDID (block 0 first) can be put back
            # at the right block numbers. Partial overrides are recorded in previous_override_blocks.
            raw = bytes.fromhex(legacy)
            if not raw or len(raw) % 128 or raw[:8] != HEADER_BYTES:
                raise ValueError
            # Older builds joined the override blocks in order, so a gap (e.g. blocks 0 and 2) is lost.
            # Accept block 0 alone, or a complete EDID; anything in between is ambiguous.
            if len(raw) > 128 and len(raw) != 128 * (1 + raw[126]) and not _has_eeodb(raw):
                raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError("the recorded previous override is malformed") from None
    return bk


def restore_from_backup(path: str) -> tuple[str, str]:
    """Put back the state recorded in a backup file: the previous override (exact blocks), or none."""
    bk = read_backup(path)
    inst = canonical_instance(bk["instance_id"]) or bk["instance_id"]
    blocks = _backup_blocks(bk)
    if blocks:
        _write_override_blocks(inst, blocks)
        return inst, "previous override restored"
    remove_edid_override(inst, missing_ok=True)
    return inst, "override removed (there was none before)"


def remove_edid_override(instance_id: str, missing_ok: bool = False) -> bool:
    key = _dp_key(instance_id) + "\\EDID_OVERRIDE"
    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, key)
        return True
    except FileNotFoundError:
        if missing_ok:
            return False
        raise


def present_monitor_instances() -> set[str]:
    """Upper-cased instance ids of monitors that are physically present right now."""
    ps = "Get-PnpDevice -Class Monitor -PresentOnly | ForEach-Object { $_.InstanceId }"
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=60)
    return {x.strip().upper() for x in r.stdout.splitlines() if x.strip()}


def gpu_instance_ids(vendor: str | None = None) -> list[str]:
    """Present PCI display adapters; vendor is a PCI vendor id like "8086" or None for all."""
    ps = ("Get-PnpDevice -Class Display -PresentOnly | Where-Object { $_.InstanceId -like 'PCI\\VEN_%s*' } | "
          "ForEach-Object { $_.InstanceId }" % (vendor or ""))
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=60)
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]


class _GUID(C.Structure):
    _fields_ = [("Data1", C.c_uint32), ("Data2", C.c_uint16), ("Data3", C.c_uint16), ("Data4", C.c_ubyte * 8)]


class _SP_DEVINFO_DATA(C.Structure):
    _fields_ = [("cbSize", C.c_uint32), ("ClassGuid", _GUID), ("DevInst", C.c_uint32), ("Reserved", C.c_void_p)]


class _SP_PROPCHANGE_PARAMS(C.Structure):
    _fields_ = [("cbSize", C.c_uint32), ("InstallFunction", C.c_uint32), ("StateChange", C.c_uint32),
                ("Scope", C.c_uint32), ("HwProfile", C.c_uint32)]


class _SP_DEVINSTALL_PARAMS_W(C.Structure):
    _fields_ = [("cbSize", C.c_uint32), ("Flags", C.c_uint32), ("FlagsEx", C.c_uint32), ("hwndParent", C.c_void_p),
                ("InstallMsgHandler", C.c_void_p), ("InstallMsgHandlerContext", C.c_void_p),
                ("FileQueue", C.c_void_p), ("ClassInstallReserved", C.c_size_t), ("Reserved", C.c_uint32),
                ("DriverPath", C.c_wchar * 260)]


GUID_DEVCLASS_DISPLAY = _GUID(0x4D36E968, 0xE325, 0x11CE, (C.c_ubyte * 8)(0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18))
DIGCF_PRESENT, DIF_PROPERTYCHANGE = 0x2, 0x12
DICS_PROPCHANGE, DICS_FLAG_CONFIGSPECIFIC = 3, 2
DI_NEEDRESTART, DI_NEEDREBOOT = 0x80, 0x100


def _setupdi_state_change(instance_id: str, state: int) -> tuple[bool, str]:
    sa = C.WinDLL("setupapi", use_last_error=True)
    sa.SetupDiGetClassDevsW.restype = C.c_void_p
    sa.SetupDiGetClassDevsW.argtypes = [C.POINTER(_GUID), C.c_wchar_p, C.c_void_p, C.c_uint32]
    sa.SetupDiEnumDeviceInfo.argtypes = [C.c_void_p, C.c_uint32, C.POINTER(_SP_DEVINFO_DATA)]
    sa.SetupDiGetDeviceInstanceIdW.argtypes = [C.c_void_p, C.POINTER(_SP_DEVINFO_DATA), C.c_wchar_p, C.c_uint32,
                                               C.POINTER(C.c_uint32)]
    sa.SetupDiSetClassInstallParamsW.argtypes = [C.c_void_p, C.POINTER(_SP_DEVINFO_DATA), C.c_void_p, C.c_uint32]
    sa.SetupDiCallClassInstaller.argtypes = [C.c_uint32, C.c_void_p, C.POINTER(_SP_DEVINFO_DATA)]
    sa.SetupDiGetDeviceInstallParamsW.argtypes = [C.c_void_p, C.POINTER(_SP_DEVINFO_DATA),
                                                  C.POINTER(_SP_DEVINSTALL_PARAMS_W)]
    sa.SetupDiDestroyDeviceInfoList.argtypes = [C.c_void_p]
    h = sa.SetupDiGetClassDevsW(C.byref(GUID_DEVCLASS_DISPLAY), None, None, DIGCF_PRESENT)
    if h in (None, C.c_void_p(-1).value):
        return False, f"SetupDiGetClassDevs failed ({C.get_last_error()})"
    try:
        i = 0
        while True:
            dev = _SP_DEVINFO_DATA(cbSize=C.sizeof(_SP_DEVINFO_DATA))
            if not sa.SetupDiEnumDeviceInfo(h, i, C.byref(dev)):
                return False, "device not found"
            i += 1
            buf = C.create_unicode_buffer(512)
            if not sa.SetupDiGetDeviceInstanceIdW(h, C.byref(dev), buf, 512, None):
                continue
            if buf.value.upper() != instance_id.upper():
                continue
            p = _SP_PROPCHANGE_PARAMS(cbSize=8, InstallFunction=DIF_PROPERTYCHANGE, StateChange=state,
                                      Scope=DICS_FLAG_CONFIGSPECIFIC, HwProfile=0)
            if not sa.SetupDiSetClassInstallParamsW(h, C.byref(dev), C.byref(p), C.sizeof(p)):
                return False, f"SetClassInstallParams failed ({C.get_last_error()})"
            if not sa.SetupDiCallClassInstaller(DIF_PROPERTYCHANGE, h, C.byref(dev)):
                return False, f"CallClassInstaller failed ({C.get_last_error()})"
            ip = _SP_DEVINSTALL_PARAMS_W(cbSize=C.sizeof(_SP_DEVINSTALL_PARAMS_W))
            if sa.SetupDiGetDeviceInstallParamsW(h, C.byref(dev), C.byref(ip)) and ip.Flags & (DI_NEEDRESTART |
                                                                                                DI_NEEDREBOOT):
                return False, "reboot required"
            return True, "ok"
    finally:
        sa.SetupDiDestroyDeviceInfoList(h)


def restart_display_driver(vendor: str | None = None,
                           instances: list[str] | None = None) -> list[tuple[str, int, str]]:
    """Restart GPU driver(s) so EDID overrides are re-read (screens go black for a few seconds).

    Sends one DIF_PROPERTYCHANGE / DICS_PROPCHANGE request per adapter - the stop-and-restart that
    `devcon restart` issues. It never sets the persistent "disabled" flag, so if a screen does not come
    back, a reboot restores it. Not yet exercised on real hardware. Returns (instance, code, message):
    code 0 = restart reported done, 3010 = Windows asked for a reboot instead, 1 = failure.
    """
    res = []
    for inst in (gpu_instance_ids(vendor) if instances is None else instances):
        ok, msg = _setupdi_state_change(inst, DICS_PROPCHANGE)
        res.append((inst, 0 if ok else 3010 if msg == "reboot required" else 1, msg))
    return res
