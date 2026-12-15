"""Thin ctypes wrapper over the Intel Graphics Control Library (ControlLib.dll).

ControlLib.dll ships with every modern Intel graphics driver (System32). The
declarations below are an independent description of the published IGCL API
(github.com/intel/drivers.gpu.control-library). The library and its header are
Copyright (C) Intel Corporation under the Intel Software License Agreement (see
THIRD_PARTY_NOTICES.md); vrrforge does not redistribute them. Intel platforms only.
Reads need no elevation. Some writes (AUX/I2C writes) need admin.
"""
from __future__ import annotations

import ctypes as C
import os
from dataclasses import dataclass, field

u8, u16, u32, u64, i8, i32, i64, f32 = (C.c_uint8, C.c_uint16, C.c_uint32, C.c_uint64, C.c_int8, C.c_int32,
                                        C.c_int64, C.c_float)


def MAKE_VERSION(major: int, minor: int) -> int:
    return (major << 16) | (minor & 0xFFFF)


RESULTS = {
    0x00000000: "SUCCESS", 0x40000001: "NOT_INITIALIZED", 0x40000003: "DEVICE_LOST",
    0x40000006: "INSUFFICIENT_PERMISSIONS", 0x40000007: "NOT_AVAILABLE", 0x40000009: "UNSUPPORTED_VERSION",
    0x4000000A: "UNSUPPORTED_FEATURE", 0x4000000B: "INVALID_ARGUMENT", 0x4000000F: "INVALID_SIZE",
    0x40000015: "NOT_IMPLEMENTED", 0x40000016: "OS_CALL", 0x40000017: "KMD_CALL",
    0x40000020: "PLATFORM_NOT_SUPPORTED", 0x40000024: "RESET_DEVICE_REQUIRED", 0x40000025: "FULL_REBOOT_REQUIRED",
    0x4000FFFF: "UNKNOWN", 0x40010000: "RETRY_OPERATION",
}


def result_name(r: int) -> str:
    r &= 0xFFFFFFFF
    return RESULTS.get(r, hex(r))


class IGCLError(RuntimeError):
    def __init__(self, fn: str, code: int):
        super().__init__(f"{fn} failed: {result_name(code)}")
        self.code = code


# ----------------------------------------------------------------------------- structs
class AppId(C.Structure):
    _fields_ = [("Data1", u32), ("Data2", u16), ("Data3", u16), ("Data4", u8 * 8)]


class InitArgs(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("AppVersion", u32), ("flags", u32),
                ("SupportedVersion", u32), ("ApplicationUID", AppId)]


class GenericVoid(C.Structure):
    _fields_ = [("pData", C.c_void_p), ("size", u32)]


class OsEncId(C.Union):
    _fields_ = [("WindowsDisplayEncoderID", u32), ("DisplayEncoderID", GenericVoid)]


class Revision(C.Structure):
    _fields_ = [("major", u8), ("minor", u8), ("rev", u8)]


class Timing(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("PixelClock", u64), ("HActive", u32), ("VActive", u32),
                ("HTotal", u32), ("VTotal", u32), ("HBlank", u32), ("VBlank", u32), ("HSync", u32),
                ("VSync", u32), ("RefreshRate", f32), ("SignalStandard", i32), ("VicId", u8)]


class DisplayProps(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("Os", OsEncId), ("Type", i32),
                ("AttachedDisplayMuxType", i32), ("ProtocolConverterOutput", i32),
                ("SupportedSpec", Revision), ("SupportedOutputBPCFlags", u32), ("ProtocolConverterType", u32),
                ("DisplayConfigFlags", u32), ("FeatureEnabledFlags", u32), ("FeatureSupportedFlags", u32),
                ("AdvancedFeatureEnabledFlags", u32), ("AdvancedFeatureSupportedFlags", u32),
                ("Timing", Timing), ("ReservedFields", u32 * 16)]


class AuxArgs(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("OpType", i32), ("Flags", u32), ("Address", u32),
                ("RAD", u64), ("PortID", u32), ("DataSize", u32), ("Data", u8 * 132)]


class ArcSyncMonitor(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("IsIntelArcSyncSupported", C.c_bool),
                ("MinimumRefreshRateInHz", f32), ("MaximumRefreshRateInHz", f32),
                ("MaxFrameTimeIncreaseInUs", u32), ("MaxFrameTimeDecreaseInUs", u32)]


class ArcSyncProfile(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("IntelArcSyncProfile", i32),
                ("MaxRefreshRateInHz", f32), ("MinRefreshRateInHz", f32),
                ("MaxFrameTimeIncreaseInUs", u32), ("MaxFrameTimeDecreaseInUs", u32)]


class DisplaySettings(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("Set", C.c_bool), ("SupportedFlags", u32),
                ("ControllableFlags", u32), ("ValidFlags", u32), ("LowLatency", i32), ("SourceTM", i32),
                ("ContentType", i32), ("QuantizationRange", i32), ("SupportedPictureAR", u32),
                ("PictureAR", u32), ("AudioSettings", i32), ("Reserved", u32 * 25)]


class WireFormat(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("ColorModel", i32), ("ColorDepth", u32)]


class WireFormatConfig(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("Operation", i32), ("SupportedWireFormat", WireFormat * 4),
                ("WireFormat", WireFormat)]


class PropBool(C.Structure):
    _fields_ = [("Enable", C.c_bool)]


class PropFloat(C.Structure):
    _fields_ = [("Enable", C.c_bool), ("Value", f32)]


class PropInt(C.Structure):
    _fields_ = [("Enable", C.c_bool), ("Value", i32)]


class PropEnum(C.Structure):
    _fields_ = [("EnableType", u32)]


class PropUInt(C.Structure):
    _fields_ = [("Enable", C.c_bool), ("Value", u32)]


class Property(C.Union):
    _fields_ = [("BoolType", PropBool), ("FloatType", PropFloat), ("IntType", PropInt),
                ("EnumType", PropEnum), ("UIntType", PropUInt)]


class Feature3DGetSet(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("FeatureType", i32), ("ApplicationName", C.c_char_p),
                ("ApplicationNameLength", i8), ("bSet", C.c_bool), ("ValueType", i32), ("Value", Property),
                ("CustomValueSize", i32), ("pCustomValue", C.c_void_p)]


class FirmwareVersion(C.Structure):
    _fields_ = [("major_version", u64), ("minor_version", u64), ("build_number", u64)]


class AdapterBdf(C.Structure):
    _fields_ = [("bus", u8), ("device", u8), ("function", u8)]


class AdapterProps(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("pDeviceID", C.c_void_p), ("device_id_size", u32),
                ("device_type", i32), ("supported_subfunction_flags", u32), ("driver_version", u64),
                ("firmware_version", FirmwareVersion), ("pci_vendor_id", u32), ("pci_device_id", u32),
                ("rev_id", u32), ("num_eus_per_sub_slice", u32), ("num_sub_slices_per_slice", u32),
                ("num_slices", u32), ("name", C.c_char * 100), ("graphics_adapter_properties", u32),
                ("Frequency", u32), ("pci_subsys_id", u16), ("pci_subsys_vendor_id", u16),
                ("adapter_bdf", AdapterBdf), ("num_xe_cores", u32), ("reserved", C.c_char * 108)]


class _LUID(C.Structure):
    _fields_ = [("LowPart", u32), ("HighPart", C.c_int32)]


class PowerCaps(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("SupportedFeatures", u32)]


class PowerLRR(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("SupportedLRRTypes", u32), ("CurrentLRRTypes", u32),
                ("bRequirePSRDisable", C.c_bool), ("LowRR", u16)]


class PowerPSR(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("PSRVersion", u8), ("FullFetchUpdate", C.c_bool)]


class PowerDPST(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("MinLevel", u8), ("MaxLevel", u8), ("Level", u8),
                ("SupportedFeatures", u32), ("EnabledFeatures", u32)]


class PowerFeatureInfo(C.Union):
    _fields_ = [("LRRInfo", PowerLRR), ("PSRInfo", PowerPSR), ("DPSTInfo", PowerDPST)]


class PowerSettings(C.Structure):
    _fields_ = [("Size", u32), ("Version", u8), ("PowerOptimizationPlan", i32), ("PowerOptimizationFeature", u32),
                ("Enable", C.c_bool), ("FeatureSpecificData", PowerFeatureInfo), ("PowerSource", i32)]


POWER_FEATURES = {0: "FBC", 1: "PSR", 2: "DPST", 3: "LRR", 4: "LACE", 5: "INTEL_SMART_HDR"}
DPST_FEATURES = {0: "BKLT", 1: "PANEL_CABC", 2: "OPST", 3: "ELP", 4: "EPSM", 5: "APD", 6: "PIXOPTIX"}


# ----------------------------------------------------------------------------- enums
OUTPUT_TYPES = {0: "INVALID", 1: "DisplayPort", 2: "HDMI", 3: "DVI", 4: "MIPI", 5: "CRT"}
MUX_TYPES = {0: "NATIVE", 1: "THUNDERBOLT", 2: "TYPE_C", 3: "USB4"}
STD_FEATURES = {0: "HDCP", 1: "HD_AUDIO", 2: "PSR", 3: "ADAPTIVESYNC_VRR", 4: "DSC", 5: "HDR", 6: "HDMI_QMS",
                7: "HDR10PLUS_CERTIFIED", 8: "VESA_HDR_CERTIFIED"}
INTEL_FEATURES = {0: "DPST", 1: "LACE", 2: "DRRS", 3: "ARC_ADAPTIVE_SYNC_CERTIFIED"}
CONFIG_FLAGS = {0: "ACTIVE", 1: "ATTACHED", 2: "DONGLE_OR_PCON", 3: "DITHERING_ENABLED"}
BPC_FLAGS = {0: 6, 1: 8, 2: 10, 3: 12}
PCON_LOCATION = {0: "ONBOARD", 1: "EXTERNAL_DONGLE"}
SIGNAL_STD = {0: "UNKNOWN", 1: "CUSTOM", 2: "DMT", 3: "GTF", 4: "CVT", 5: "CTA"}
ARC_SYNC_PROFILES = {0: "INVALID", 1: "RECOMMENDED", 2: "EXCELLENT", 3: "GOOD", 4: "COMPATIBLE", 5: "OFF",
                     6: "VESA", 7: "CUSTOM"}
QUANT_RANGES = {0: "DEFAULT", 1: "LIMITED", 2: "FULL"}
LOW_LATENCY = {0: "DEFAULT", 1: "DISABLED", 2: "ENABLED"}
COLOR_MODELS = {0: "RGB", 1: "YCbCr420", 2: "YCbCr422", 3: "YCbCr444"}
FLIP_MODES = {0: "APPLICATION_DEFAULT", 1: "VSYNC_OFF", 2: "VSYNC_ON", 3: "SMOOTH_SYNC", 4: "SPEED_FRAME",
              5: "CAPPED_FPS", 6: "VSYNC_OFF_IGNORE_ALLOW_LIST"}
FEATURE_3D_GAMING_FLIP_MODES = 9
FEATURE_3D_VRR_WINDOWED_BLT = 14
FEATURE_3D_LOW_LATENCY = 16
FEATURE_3D_FRAME_PACING = 0
FEATURE_3D_FRAME_LIMIT = 2
VALUE_TYPE_ENUM = 4


def bits(v: int, names: dict) -> list:
    return [n for b, n in names.items() if v & (1 << b)]


@dataclass
class OutputInfo:
    handle: int
    target_id: int
    type: str
    mux: str
    pcon_output: str
    pcon_location: list
    spec: str
    bpc_supported: list
    config: list
    features_supported: list
    features_enabled: list
    intel_supported: list
    intel_enabled: list
    timing: dict
    adapter_luid: tuple | None = None      # (HighPart, LowPart), matches DisplayConfig adapterId
    extra: dict = field(default_factory=dict)

    @property
    def attached(self) -> bool:
        return "ATTACHED" in self.config

    @property
    def active(self) -> bool:
        return "ACTIVE" in self.config

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d.pop("handle")
        d["adapter_luid"] = list(self.adapter_luid) if self.adapter_luid else None
        d["target_id_hex"] = hex(self.target_id)
        return d


class IGCL:
    DLL_PATH = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "ControlLib.dll")

    def __init__(self, dll_path: str | None = None):
        self.dll = C.CDLL(dll_path or self.DLL_PATH)
        for name in ("ctlInit", "ctlClose", "ctlEnumerateDevices", "ctlEnumerateDisplayOutputs",
                     "ctlGetDisplayProperties", "ctlAUXAccess", "ctlGetIntelArcSyncInfoForMonitor",
                     "ctlGetIntelArcSyncProfile", "ctlSetIntelArcSyncProfile", "ctlGetSetDisplaySettings",
                     "ctlGetSetWireFormat", "ctlGetSet3DFeature"):
            fn = getattr(self.dll, name, None)
            if fn is not None:
                fn.restype = u32
        args = InitArgs(Size=C.sizeof(InitArgs), Version=0, AppVersion=MAKE_VERSION(1, 1), flags=0)
        self.api = C.c_void_p()
        r = self.dll.ctlInit(C.byref(args), C.byref(self.api))
        if r:
            raise IGCLError("ctlInit", r)
        self.impl_version = f"{args.SupportedVersion >> 16}.{args.SupportedVersion & 0xFFFF}"
        n = u32(0)
        r = self.dll.ctlEnumerateDevices(self.api, C.byref(n), None)
        if r or not n.value:
            self.close()
            raise IGCLError("ctlEnumerateDevices (no Intel graphics adapter found)", r or 0x40000007)
        self.devices = (C.c_void_p * n.value)()
        r = self.dll.ctlEnumerateDevices(self.api, C.byref(n), self.devices)
        if r:
            self.close()
            raise IGCLError("ctlEnumerateDevices", r)
        self.device_luids = [self._adapter_luid(d) for d in self.devices]

    def _adapter_luid(self, dev: int) -> tuple | None:
        fn = getattr(self.dll, "ctlGetDeviceProperties", None)
        if fn is None:
            return None
        fn.restype = u32
        luid = _LUID()
        p = AdapterProps(Size=C.sizeof(AdapterProps), Version=0, pDeviceID=C.addressof(luid),
                         device_id_size=C.sizeof(_LUID))
        if fn(C.c_void_p(dev), C.byref(p)):
            return None
        return (luid.HighPart, luid.LowPart)

    def close(self) -> None:
        if self.api:
            self.dll.ctlClose(self.api)
            self.api = C.c_void_p()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # ------------------------------------------------------------------ discovery
    def outputs(self, attached_only: bool = True) -> list[OutputInfo]:
        out = []
        for dev, luid in zip(self.devices, self.device_luids):
            cnt = u32(0)
            self.dll.ctlEnumerateDisplayOutputs(C.c_void_p(dev), C.byref(cnt), None)
            hs = (C.c_void_p * cnt.value)()
            self.dll.ctlEnumerateDisplayOutputs(C.c_void_p(dev), C.byref(cnt), hs)
            for h in hs:
                p = DisplayProps(Size=C.sizeof(DisplayProps), Version=0)
                p.Timing.Size = C.sizeof(Timing)
                if self.dll.ctlGetDisplayProperties(C.c_void_p(h), C.byref(p)):
                    continue
                info = OutputInfo(
                    handle=h, target_id=p.Os.WindowsDisplayEncoderID,
                    type=OUTPUT_TYPES.get(p.Type, str(p.Type)),
                    mux=MUX_TYPES.get(p.AttachedDisplayMuxType, str(p.AttachedDisplayMuxType)),
                    pcon_output=OUTPUT_TYPES.get(p.ProtocolConverterOutput, str(p.ProtocolConverterOutput)),
                    pcon_location=bits(p.ProtocolConverterType, PCON_LOCATION),
                    spec=f"{p.SupportedSpec.major}.{p.SupportedSpec.minor}.{p.SupportedSpec.rev}",
                    bpc_supported=bits(p.SupportedOutputBPCFlags, BPC_FLAGS),
                    config=bits(p.DisplayConfigFlags, CONFIG_FLAGS),
                    features_supported=bits(p.FeatureSupportedFlags, STD_FEATURES),
                    features_enabled=bits(p.FeatureEnabledFlags, STD_FEATURES),
                    intel_supported=bits(p.AdvancedFeatureSupportedFlags, INTEL_FEATURES),
                    intel_enabled=bits(p.AdvancedFeatureEnabledFlags, INTEL_FEATURES),
                    timing={"pixel_clock_mhz": round(p.Timing.PixelClock / 1e6, 3), "h": p.Timing.HActive,
                            "v": p.Timing.VActive, "h_total": p.Timing.HTotal, "v_total": p.Timing.VTotal,
                            "refresh_hz": round(p.Timing.RefreshRate, 3),
                            "standard": SIGNAL_STD.get(p.Timing.SignalStandard, str(p.Timing.SignalStandard)),
                            "vic": p.Timing.VicId},
                    adapter_luid=luid,
                )
                if info.attached or not attached_only:
                    out.append(info)
        return out

    # ------------------------------------------------------------------ AUX / DPCD
    def dpcd_read(self, handle: int, address: int, size: int = 16) -> bytes:
        a = AuxArgs(Size=C.sizeof(AuxArgs), Version=0, OpType=1, Flags=1, Address=address, RAD=0, PortID=0,
                    DataSize=size)
        r = self.dll.ctlAUXAccess(C.c_void_p(handle), C.byref(a))
        if r:
            raise IGCLError("ctlAUXAccess", r)
        return bytes(a.Data[:size])

    def dpcd_snapshot(self, handle: int) -> dict[int, bytes]:
        snap = {}
        for base in (0x0000, 0x0010, 0x0020, 0x0060, 0x0070, 0x0080, 0x0090, 0x0400, 0x0500, 0x2200, 0x2210):
            try:
                snap[base] = self.dpcd_read(handle, base, 16)
            except IGCLError:
                pass
        return snap

    # ------------------------------------------------------------------ Arc Sync (VRR)
    def arc_sync_info(self, handle: int) -> dict:
        m = ArcSyncMonitor(Size=C.sizeof(ArcSyncMonitor), Version=0)
        r = self.dll.ctlGetIntelArcSyncInfoForMonitor(C.c_void_p(handle), C.byref(m))
        return {"result": result_name(r), "supported": bool(m.IsIntelArcSyncSupported),
                "min_hz": round(m.MinimumRefreshRateInHz, 3), "max_hz": round(m.MaximumRefreshRateInHz, 3),
                "max_frame_time_increase_us": m.MaxFrameTimeIncreaseInUs,
                "max_frame_time_decrease_us": m.MaxFrameTimeDecreaseInUs}

    def arc_sync_profile(self, handle: int) -> dict:
        p = ArcSyncProfile(Size=C.sizeof(ArcSyncProfile), Version=0)
        r = self.dll.ctlGetIntelArcSyncProfile(C.c_void_p(handle), C.byref(p))
        return {"result": result_name(r), "profile": ARC_SYNC_PROFILES.get(p.IntelArcSyncProfile),
                "min_hz": round(p.MinRefreshRateInHz, 3), "max_hz": round(p.MaxRefreshRateInHz, 3)}

    def set_arc_sync_profile(self, handle: int, profile: str, min_hz: float = 0, max_hz: float = 0) -> str:
        code = {v: k for k, v in ARC_SYNC_PROFILES.items()}[profile.upper()]
        p = ArcSyncProfile(Size=C.sizeof(ArcSyncProfile), Version=0, IntelArcSyncProfile=code,
                           MinRefreshRateInHz=min_hz, MaxRefreshRateInHz=max_hz)
        return result_name(self.dll.ctlSetIntelArcSyncProfile(C.c_void_p(handle), C.byref(p)))

    # ------------------------------------------------------------------ display settings
    def display_settings(self, handle: int) -> dict:
        s = DisplaySettings(Size=C.sizeof(DisplaySettings), Version=0, Set=False)
        r = self.dll.ctlGetSetDisplaySettings(C.c_void_p(handle), C.byref(s))
        names = {0: "LOW_LATENCY", 1: "SOURCE_TM", 2: "CONTENT_TYPE", 3: "QUANTIZATION_RANGE", 4: "PICTURE_AR",
                 5: "AUDIO"}
        return {"result": result_name(r), "supported": bits(s.SupportedFlags, names),
                "controllable": bits(s.ControllableFlags, names),
                "quantization_range": QUANT_RANGES.get(s.QuantizationRange, s.QuantizationRange),
                "low_latency": LOW_LATENCY.get(s.LowLatency, s.LowLatency)}

    def set_quantization_range(self, handle: int, rng: str) -> str:
        code = {v: k for k, v in QUANT_RANGES.items()}[rng.upper()]
        s = DisplaySettings(Size=C.sizeof(DisplaySettings), Version=0, Set=True, ValidFlags=1 << 3,
                            QuantizationRange=code)
        return result_name(self.dll.ctlGetSetDisplaySettings(C.c_void_p(handle), C.byref(s)))

    def wire_format(self, handle: int) -> dict:
        w = WireFormatConfig(Size=C.sizeof(WireFormatConfig), Version=0, Operation=0)
        w.WireFormat.Size = C.sizeof(WireFormat)
        for k in range(4):
            w.SupportedWireFormat[k].Size = C.sizeof(WireFormat)
        r = self.dll.ctlGetSetWireFormat(C.c_void_p(handle), C.byref(w))
        sup = [{"model": COLOR_MODELS.get(f.ColorModel, f.ColorModel), "bpc": bits(f.ColorDepth, BPC_FLAGS)}
               for f in w.SupportedWireFormat if f.ColorDepth]
        return {"result": result_name(r), "current": {"model": COLOR_MODELS.get(w.WireFormat.ColorModel),
                                                       "bpc": bits(w.WireFormat.ColorDepth, BPC_FLAGS)},
                "supported": sup}

    # ------------------------------------------------------------------ global 3D features
    # 3D settings are per adapter. Getters read adapter `device` (index into self.devices); setters write
    # one adapter when `device` is given and every Intel adapter when it is None.
    def get_3d_enum(self, feature: int, device: int = 0) -> dict:
        f = Feature3DGetSet(Size=C.sizeof(Feature3DGetSet), Version=0, FeatureType=feature, ApplicationName=None,
                            ApplicationNameLength=0, bSet=False, ValueType=VALUE_TYPE_ENUM)
        r = self.dll.ctlGetSet3DFeature(C.c_void_p(self.devices[device]), C.byref(f))
        return {"result": result_name(r), "value": f.Value.EnumType.EnableType}

    def _set(self, f: "Feature3DGetSet", device: int | None) -> str:
        """Apply a 3D setting to one adapter, or to every Intel adapter; report the first failure."""
        targets = list(self.devices) if device is None else [self.devices[device]]
        results = [result_name(self.dll.ctlGetSet3DFeature(C.c_void_p(d), C.byref(f))) for d in targets]
        return next((x for x in results if x != "SUCCESS"), "SUCCESS")

    def set_3d_enum(self, feature: int, value: int, device: int | None = None) -> str:
        f = Feature3DGetSet(Size=C.sizeof(Feature3DGetSet), Version=0, FeatureType=feature, ApplicationName=None,
                            ApplicationNameLength=0, bSet=True, ValueType=VALUE_TYPE_ENUM)
        f.Value.EnumType.EnableType = value
        return self._set(f, device)

    def supported_3d_features(self, device: int = 0) -> dict:
        """{feature_id: {"value_type", "per_app", "supported_mask"|"range"}} for one adapter."""

        class RangeI(C.Structure):
            _fields_ = [("min", i32), ("max", i32), ("step", i32), ("default", i32)]

        class InfoInt(C.Structure):
            _fields_ = [("DefaultEnable", C.c_bool), ("RangeInfo", RangeI)]

        class InfoFloat(C.Structure):
            _fields_ = [("DefaultEnable", C.c_bool), ("RangeInfo", f32 * 4)]

        class InfoEnum(C.Structure):
            _fields_ = [("SupportedTypes", u64), ("DefaultType", u32)]

        class InfoU(C.Union):
            _fields_ = [("FloatType", InfoFloat), ("IntType", InfoInt), ("EnumType", InfoEnum)]

        class Det(C.Structure):
            _fields_ = [("FeatureType", i32), ("ValueType", i32), ("Value", InfoU), ("CustomValueSize", i32),
                        ("pCustomValue", C.c_void_p), ("PerAppSupport", C.c_bool), ("ConflictingFeatures", i64),
                        ("FeatureMiscSupport", C.c_int16), ("R0", C.c_int16), ("R1", C.c_int16),
                        ("R2", C.c_int16)]

        class Caps(C.Structure):
            _fields_ = [("Size", u32), ("Version", u8), ("NumSupportedFeatures", u32),
                        ("pFeatureDetails", C.POINTER(Det))]

        fn = getattr(self.dll, "ctlGetSupported3DCapabilities", None)
        if fn is None:
            return {}
        fn.restype = u32
        caps = Caps(Size=C.sizeof(Caps), Version=0, NumSupportedFeatures=0, pFeatureDetails=None)
        if fn(C.c_void_p(self.devices[device]), C.byref(caps)) or not caps.NumSupportedFeatures:
            return {}
        arr = (Det * caps.NumSupportedFeatures)()
        caps.pFeatureDetails = C.cast(arr, C.POINTER(Det))
        if fn(C.c_void_p(self.devices[device]), C.byref(caps)):
            return {}
        out = {}
        for d in arr:
            rec = {"value_type": d.ValueType, "per_app": bool(d.PerAppSupport)}
            if d.ValueType == VALUE_TYPE_ENUM:
                rec["supported_mask"] = d.Value.EnumType.SupportedTypes
            elif d.ValueType in (2, 3):
                rec["range"] = (d.Value.IntType.RangeInfo.min, d.Value.IntType.RangeInfo.max)
            out[d.FeatureType] = rec
        return out

    def get_frame_limit(self, app: str | None = None, device: int = 0) -> dict:
        f = self._f3d(FEATURE_3D_FRAME_LIMIT, False, 2, app)
        r = self.dll.ctlGetSet3DFeature(C.c_void_p(self.devices[device]), C.byref(f))
        return {"result": result_name(r), "enabled": bool(f.Value.IntType.Enable), "fps": f.Value.IntType.Value}

    def set_frame_limit(self, fps: int | None, app: str | None = None, stored_value: int | None = None,
                        device: int | None = None) -> str:
        """fps=None disables the limiter; stored_value keeps the driver's remembered fps while disabled."""
        f = self._f3d(FEATURE_3D_FRAME_LIMIT, True, 2, app)
        f.Value.IntType.Enable = fps is not None
        f.Value.IntType.Value = int(fps if fps is not None else (stored_value or 0))
        return self._set(f, device)

    def _f3d(self, feature: int, set_: bool, vtype: int, app: str | None) -> Feature3DGetSet:
        name = app.encode() if app else None
        self._keep = name  # keep the buffer alive during the call
        return Feature3DGetSet(Size=C.sizeof(Feature3DGetSet), Version=0, FeatureType=feature,
                               ApplicationName=name, ApplicationNameLength=len(name) if name else 0, bSet=set_,
                               ValueType=vtype)

    # ------------------------------------------------------------------ display power savings
    def power_caps(self, handle: int) -> list:
        c = PowerCaps(Size=C.sizeof(PowerCaps), Version=0)
        fn = self.dll.ctlGetPowerOptimizationCaps
        fn.restype = u32
        if fn(C.c_void_p(handle), C.byref(c)):
            return []
        return bits(c.SupportedFeatures, POWER_FEATURES)

    def power_setting(self, handle: int, feature: str, source: str = "AC") -> dict:
        code = {v: k for k, v in POWER_FEATURES.items()}[feature]
        s = PowerSettings(Size=C.sizeof(PowerSettings), Version=0, PowerOptimizationFeature=1 << code,
                          PowerSource=0 if source == "AC" else 1)
        s.FeatureSpecificData.DPSTInfo.Size = C.sizeof(PowerDPST)
        fn = self.dll.ctlGetPowerOptimizationSetting
        fn.restype = u32
        r = fn(C.c_void_p(handle), C.byref(s))
        out = {"result": result_name(r), "enabled": bool(s.Enable), "plan": s.PowerOptimizationPlan}
        if feature == "DPST":
            d = s.FeatureSpecificData.DPSTInfo
            out.update({"level": d.Level, "min": d.MinLevel, "max": d.MaxLevel,
                        "supported": bits(d.SupportedFeatures, DPST_FEATURES),
                        "active": bits(d.EnabledFeatures, DPST_FEATURES)})
        return out

    def set_power_feature(self, handle: int, feature: str, enable: bool, source: str = "AC") -> str:
        """Toggle a display power-saving feature for one power source, keeping its other parameters."""
        code = {v: k for k, v in POWER_FEATURES.items()}[feature]
        s = PowerSettings(Size=C.sizeof(PowerSettings), Version=0, PowerOptimizationFeature=1 << code,
                          PowerSource=0 if source == "AC" else 1)
        s.FeatureSpecificData.DPSTInfo.Size = C.sizeof(PowerDPST)
        get, put = self.dll.ctlGetPowerOptimizationSetting, self.dll.ctlSetPowerOptimizationSetting
        get.restype = put.restype = u32
        r = get(C.c_void_p(handle), C.byref(s))
        if r:
            return result_name(r)
        s.Enable = enable
        return result_name(put(C.c_void_p(handle), C.byref(s)))

    def set_3d_enum_app(self, feature: int, value: int, app: str, device: int | None = None) -> str:
        f = self._f3d(feature, True, VALUE_TYPE_ENUM, app)
        f.Value.EnumType.EnableType = value
        return self._set(f, device)

    def get_3d_enum_app(self, feature: int, app: str, device: int = 0) -> dict:
        f = self._f3d(feature, False, VALUE_TYPE_ENUM, app)
        r = self.dll.ctlGetSet3DFeature(C.c_void_p(self.devices[device]), C.byref(f))
        return {"result": result_name(r), "value": f.Value.EnumType.EnableType}

    def gaming_flip_mode(self, device: int = 0) -> dict:
        r = self.get_3d_enum(FEATURE_3D_GAMING_FLIP_MODES, device)
        r["modes"] = bits(r["value"], FLIP_MODES)
        return r

    def set_gaming_flip_mode(self, mode: str, device: int | None = None) -> str:
        bit = {v: k for k, v in FLIP_MODES.items()}[mode.upper()]
        return self.set_3d_enum(FEATURE_3D_GAMING_FLIP_MODES, 1 << bit, device)
