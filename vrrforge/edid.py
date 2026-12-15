"""EDID / CTA-861 / DisplayID parser and patcher.

Pure Python, no dependencies. Focused on the parts that decide VRR, HDR and
bit depth: range limits, AMD FreeSync VSDB, HDMI Forum VSDB/SCDB (HDMI 2.1 VRR),
HDMI 1.x VSDB (deep color, max TMDS), HDR static metadata, colorimetry and
DisplayID Adaptive-Sync blocks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

HEADER = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00])

OUI_HDMI_LLC = 0x000C03      # HDMI 1.x VSDB
OUI_HDMI_FORUM = 0xC45DD8    # HF-VSDB (HDMI 2.x)
OUI_AMD = 0x00001A           # AMD FreeSync VSDB
OUI_DOLBY = 0x00D046
OUI_HDR10PLUS = 0x90848B

TAG_AUDIO, TAG_VIDEO, TAG_VENDOR, TAG_SPEAKER, TAG_VESA_DTC, TAG_EXT = 1, 2, 3, 4, 5, 7

EXT_TAG_NAMES = {
    0: "Video Capability", 1: "Vendor-Specific Video", 2: "VESA Display Device", 3: "VESA Video Timing",
    5: "Colorimetry", 6: "HDR Static Metadata", 7: "HDR Dynamic Metadata", 8: "Native Video Resolution",
    13: "Video Format Preference", 14: "YCbCr 4:2:0 Video", 15: "YCbCr 4:2:0 Capability Map",
    17: "Vendor-Specific Audio", 18: "HDMI Audio", 19: "Room Configuration", 20: "Speaker Location",
    32: "InfoFrame",
    34: "DisplayID Type VII Timing", 35: "DisplayID Type VIII Timing", 42: "DisplayID Type X Timing",
    120: "HDMI Forum EDID Extension Override", 121: "HDMI Forum Sink Capability (HF-SCDB)",
}


def checksum_ok(block: bytes) -> bool:
    return len(block) == 128 and sum(block) % 256 == 0


def fix_checksum(block: bytearray) -> bytearray:
    block[127] = (256 - (sum(block[:127]) % 256)) % 256
    return block


def _oui(b: bytes) -> int:
    # OUIs are stored little-endian in CTA vendor-specific blocks
    return b[0] | (b[1] << 8) | (b[2] << 16)


def oui_bytes(oui: int) -> bytes:
    return bytes([oui & 0xFF, (oui >> 8) & 0xFF, (oui >> 16) & 0xFF])


@dataclass
class Timing:
    pixel_clock_hz: int
    h_active: int
    v_active: int
    h_blank: int
    v_blank: int
    h_front: int = 0
    h_sync: int = 0
    v_front: int = 0
    v_sync: int = 0
    interlaced: bool = False

    @property
    def h_total(self) -> int:
        return self.h_active + self.h_blank

    @property
    def v_total(self) -> int:
        return self.v_active + self.v_blank

    @property
    def refresh_hz(self) -> float:
        return self.pixel_clock_hz / (self.h_total * self.v_total) if self.h_total and self.v_total else 0.0

    def describe(self) -> str:
        return (f"{self.h_active}x{self.v_active}{'i' if self.interlaced else ''} @ {self.refresh_hz:.3f} Hz "
                f"({self.pixel_clock_hz / 1e6:.2f} MHz, total {self.h_total}x{self.v_total})")

    def to_dict(self) -> dict:
        return {"mode": f"{self.h_active}x{self.v_active}", "refresh_hz": round(self.refresh_hz, 3),
                "pixel_clock_mhz": round(self.pixel_clock_hz / 1e6, 3), "h_total": self.h_total,
                "v_total": self.v_total, "interlaced": self.interlaced}


def parse_dtd(d: bytes) -> Timing | None:
    clk = (d[0] | (d[1] << 8)) * 10_000
    if clk == 0:
        return None
    h_act = d[2] | ((d[4] & 0xF0) << 4)
    h_blk = d[3] | ((d[4] & 0x0F) << 8)
    v_act = d[5] | ((d[7] & 0xF0) << 4)
    v_blk = d[6] | ((d[7] & 0x0F) << 8)
    h_fp = d[8] | ((d[11] & 0xC0) << 2)
    h_sw = d[9] | ((d[11] & 0x30) << 4)
    v_fp = (d[10] >> 4) | ((d[11] & 0x0C) << 2)
    v_sw = (d[10] & 0x0F) | ((d[11] & 0x03) << 4)
    return Timing(clk, h_act, v_act, h_blk, v_blk, h_fp, h_sw, v_fp, v_sw, bool(d[17] & 0x80))


@dataclass
class DataBlock:
    tag: int
    payload: bytes          # bytes after the header byte
    ext_tag: int | None = None

    @property
    def raw(self) -> bytes:
        return bytes([(self.tag << 5) | len(self.payload)]) + self.payload

    @property
    def oui(self) -> int | None:
        return _oui(self.payload[:3]) if self.tag == TAG_VENDOR and len(self.payload) >= 3 else None

    @property
    def name(self) -> str:
        if self.tag == TAG_VENDOR:
            if self.oui is None:
                return "Vendor-Specific (truncated, no OUI)"
            return {OUI_HDMI_LLC: "HDMI VSDB (HDMI 1.x)", OUI_HDMI_FORUM: "HDMI Forum VSDB (HF-VSDB)",
                    OUI_AMD: "AMD FreeSync VSDB", OUI_DOLBY: "Dolby Vision VSDB",
                    OUI_HDR10PLUS: "HDR10+ VSDB"}.get(self.oui, f"Vendor-Specific OUI {self.oui:06X}")
        if self.tag == TAG_EXT:
            return EXT_TAG_NAMES.get(self.ext_tag, f"Extended tag {self.ext_tag}")
        return {TAG_AUDIO: "Audio", TAG_VIDEO: "Video", TAG_SPEAKER: "Speaker Allocation",
                TAG_VESA_DTC: "VESA DTC"}.get(self.tag, f"Tag {self.tag}")


@dataclass
class CTABlock:
    revision: int
    flags: int
    data_blocks: list[DataBlock] = field(default_factory=list)
    dtds: list[bytes] = field(default_factory=list)

    @classmethod
    def parse(cls, blk: bytes) -> "CTABlock":
        rev, dtd_off, flags = blk[1], blk[2], blk[3]
        out = cls(rev, flags)
        i = 4
        # byte 2 == 0: no data block collection and no DTDs; data blocks only exist from revision 3
        end = min(dtd_off, 127) if (dtd_off >= 4 and rev >= 3) else 4
        while i < end:
            hdr = blk[i]
            tag, length = hdr >> 5, hdr & 0x1F
            payload = bytes(blk[i + 1:min(i + 1 + length, end)])
            ext = payload[0] if tag == TAG_EXT and payload else None
            out.data_blocks.append(DataBlock(tag, payload, ext))
            i += 1 + length
        if dtd_off >= 4:
            j = dtd_off
            while j + 18 <= 127:
                d = bytes(blk[j:j + 18])
                if d[0] == 0 and d[1] == 0:
                    break
                out.dtds.append(d)
                j += 18
        return out

    def build(self) -> bytearray:
        blk = bytearray(128)
        blk[0], blk[1], blk[3] = 0x02, self.revision, self.flags
        i = 4
        for db in self.data_blocks:
            raw = db.raw
            blk[i:i + len(raw)] = raw
            i += len(raw)
        blk[2] = i if (self.dtds or i > 4) else 0
        for d in self.dtds:
            if i + 18 > 127:
                raise ValueError("CTA block overflow: not enough room for data blocks + DTDs "
                                 "(use drop_dtds to remove detailed timings from the extension)")
            blk[i:i + 18] = d
            i += 18
        return fix_checksum(blk)

    def free_bytes(self) -> int:
        used = 4 + sum(len(db.raw) for db in self.data_blocks) + 18 * len(self.dtds)
        return 127 - used

    def find_vendor(self, oui: int) -> DataBlock | None:
        return next((db for db in self.data_blocks if db.oui == oui), None)

    def find_ext(self, ext_tag: int) -> DataBlock | None:
        return next((db for db in self.data_blocks if db.tag == TAG_EXT and db.ext_tag == ext_tag), None)


@dataclass
class RangeLimits:
    v_min: int
    v_max: int
    h_min_khz: int
    h_max_khz: int
    max_pixel_clock_mhz: int
    timing_support: int   # byte 10: 0 default GTF, 1 range limits only, 2 secondary GTF, 4 CVT


class EDID:
    def __init__(self, data: bytes):
        if len(data) < 128 or data[:8] != HEADER:
            raise ValueError("not an EDID (bad header or too short)")
        self.data = bytes(data)
        self.base = self.data[:128]
        available = len(self.data) // 128 - 1
        n_ext = self.base[126]
        # HDMI 2.1 HF-EEODB (extended tag 0x78, first data block of the first CTA extension) overrides
        # the base-block extension count, which then stays at 1.
        if available >= 1 and self.data[128] == 0x02 and self.data[130] >= 7:
            hdr = self.data[132]
            if hdr >> 5 == TAG_EXT and (hdr & 0x1F) >= 2 and self.data[133] == 0x78:
                n_ext = max(n_ext, self.data[134])
        n_ext = min(n_ext, available)
        self.extensions = [self.data[128 * (k + 1):128 * (k + 2)] for k in range(n_ext)]
        # anything we do not parse is carried through unchanged by the patcher
        self.trailing = self.data[128 * (1 + n_ext):]

    # ---------------- base block ----------------
    @property
    def manufacturer(self) -> str:
        v = (self.base[8] << 8) | self.base[9]
        return "".join(chr(((v >> s) & 0x1F) + 64) for s in (10, 5, 0))

    @property
    def product_code(self) -> int:
        return self.base[10] | (self.base[11] << 8)

    @property
    def pnp_id(self) -> str:
        return f"{self.manufacturer}{self.product_code:04X}"

    @property
    def version(self) -> str:
        return f"{self.base[18]}.{self.base[19]}"

    @property
    def digital(self) -> bool:
        return bool(self.base[20] & 0x80)

    @property
    def bpc_from_base(self) -> int | None:
        if self.base[18] == 1 and self.base[19] >= 4 and self.digital:
            return {1: 6, 2: 8, 3: 10, 4: 12, 5: 14, 6: 16}.get((self.base[20] >> 4) & 7)
        return None

    def _descriptors(self) -> Iterable[bytes]:
        for k in range(4):
            yield self.base[54 + 18 * k:72 + 18 * k]

    def _text_descriptor(self, tag: int) -> str | None:
        for d in self._descriptors():
            if d[0] == 0 and d[1] == 0 and d[3] == tag:
                return d[5:18].split(b"\x0a")[0].decode("ascii", "replace").strip()
        return None

    @property
    def name(self) -> str | None:
        return self._text_descriptor(0xFC)

    @property
    def serial_text(self) -> str | None:
        return self._text_descriptor(0xFF)

    @property
    def manufacture_year(self) -> int:
        return self.base[17] + 1990

    @property
    def manufacture_week(self) -> int:
        return self.base[16]

    @property
    def range_limits(self) -> RangeLimits | None:
        for d in self._descriptors():
            if d[0] == 0 and d[1] == 0 and d[3] == 0xFD:
                off = d[4]
                vmin = d[5] + (255 if off & 0x01 else 0)
                vmax = d[6] + (255 if off & 0x02 else 0)
                hmin = d[7] + (255 if off & 0x04 else 0)
                hmax = d[8] + (255 if off & 0x08 else 0)
                return RangeLimits(vmin, vmax, hmin, hmax, d[9] * 10, d[10])
        return None

    def base_dtds(self) -> list[Timing]:
        return [t for d in self._descriptors() if (t := parse_dtd(d))]

    # ---------------- extensions ----------------
    def cta_blocks(self) -> list[CTABlock]:
        return [CTABlock.parse(b) for b in self.extensions if b and b[0] == 0x02]

    def displayid_blocks(self) -> list[bytes]:
        return [b for b in self.extensions if b and b[0] == 0x70]

    def all_dtds(self) -> list[Timing]:
        out = self.base_dtds()
        for c in self.cta_blocks():
            out += [t for d in c.dtds if (t := parse_dtd(d))]
        return out

    def vics(self) -> list[tuple[int, bool]]:
        out = []
        for c in self.cta_blocks():
            for db in c.data_blocks:
                if db.tag == TAG_VIDEO:
                    for b in db.payload:
                        if 129 <= b <= 192:
                            out.append((b & 0x7F, True))
                        elif b:
                            out.append((b, False))
        return out

    def _first_vendor(self, oui: int) -> DataBlock | None:
        for c in self.cta_blocks():
            if (db := c.find_vendor(oui)):
                return db
        return None

    def _first_ext(self, ext_tag: int) -> DataBlock | None:
        for c in self.cta_blocks():
            if (db := c.find_ext(ext_tag)):
                return db
        return None

    @property
    def amd_freesync(self) -> dict | None:
        db = self._first_vendor(OUI_AMD)
        if not db or len(db.payload) < 7:
            return None
        p = db.payload
        return {"version": f"{p[3]}.{p[4]}" if len(p) > 4 else str(p[3]), "min_hz": p[5], "max_hz": p[6],
                "flags": p[7] if len(p) > 7 else None, "raw": db.raw.hex(" ")}

    @property
    def hdmi_vsdb(self) -> dict | None:
        db = self._first_vendor(OUI_HDMI_LLC)
        if not db:
            return None
        p = db.payload
        out = {"physical_address": ".".join(str(x) for x in ((p[3] >> 4), p[3] & 15, p[4] >> 4, p[4] & 15))
               if len(p) >= 5 else None}
        if len(p) >= 6:
            f = p[5]
            out.update({"supports_ai": bool(f & 0x80), "dc_48bit": bool(f & 0x40), "dc_36bit": bool(f & 0x20),
                        "dc_30bit": bool(f & 0x10), "dc_y444": bool(f & 0x08), "dvi_dual": bool(f & 0x01)})
        if len(p) >= 7:
            out["max_tmds_mhz"] = p[6] * 5
        return out

    def _hf_payload(self) -> tuple[str, bytes] | None:
        db = self._first_vendor(OUI_HDMI_FORUM)
        if db:
            return "HF-VSDB", db.payload[3:]
        db = self._first_ext(121)
        if db:
            return "HF-SCDB", db.payload[3:]     # ext tag + 2 reserved bytes
        return None

    @property
    def hdmi_forum(self) -> dict | None:
        r = self._hf_payload()
        if not r:
            return None
        kind, x = r
        out: dict = {"block": kind, "version": x[0] if x else None}
        if len(x) >= 2:
            out["max_tmds_mhz"] = x[1] * 5
        if len(x) >= 3:
            out.update({"scdc_present": bool(x[2] & 0x80), "rr_capable": bool(x[2] & 0x40),
                        "lte_340mcsc_scramble": bool(x[2] & 0x08)})
        if len(x) >= 4:
            out.update({"max_frl_rate": x[3] >> 4, "dc_30bit_420": bool(x[3] & 0x01),
                        "dc_36bit_420": bool(x[3] & 0x02), "dc_48bit_420": bool(x[3] & 0x04)})
        if len(x) >= 5:
            # HDMI 2.1a HF-VSDB byte 8 (same layout edid-decode uses)
            out.update({"fapa_end_extended": bool(x[4] & 0x80), "qms": bool(x[4] & 0x40),
                        "m_delta": bool(x[4] & 0x20), "cinema_vrr": bool(x[4] & 0x10),
                        "neg_mvrr": bool(x[4] & 0x08), "fast_vactive": bool(x[4] & 0x04),
                        "allm": bool(x[4] & 0x02), "fapa_start_location": bool(x[4] & 0x01)})
        if len(x) >= 7:
            vmin = x[5] & 0x3F
            vmax = ((x[5] & 0xC0) << 2) | x[6]
            out.update({"vrr_min_hz": vmin, "vrr_max_hz": vmax})
        if len(x) >= 8:
            out.update({"dsc_1p2": bool(x[7] & 0x80), "qms_tfrmax": bool(x[7] & 0x20),
                        "qms_tfrmin": bool(x[7] & 0x10)})
        return out

    @property
    def hdr_static(self) -> dict | None:
        db = self._first_ext(6)
        if not db:
            return None
        p = db.payload[1:]
        e = p[0] if p else 0
        out = {"eotf_sdr": bool(e & 1), "eotf_hdr_traditional": bool(e & 2), "eotf_pq_st2084": bool(e & 4),
               "eotf_hlg": bool(e & 8)}
        if len(p) >= 3:
            out["max_luminance_cd_m2"] = round(50 * 2 ** (p[2] / 32), 1) if p[2] else None
        if len(p) >= 4:
            out["max_frame_avg_cd_m2"] = round(50 * 2 ** (p[3] / 32), 1) if p[3] else None
        if len(p) >= 5 and len(p) >= 3 and p[2]:
            out["min_luminance_cd_m2"] = round(out["max_luminance_cd_m2"] * (p[4] / 255) ** 2 / 100, 4)
        return out

    @property
    def colorimetry(self) -> dict | None:
        db = self._first_ext(5)
        if not db:
            return None
        p = db.payload[1:]
        a = p[0] if p else 0
        b = p[1] if len(p) > 1 else 0
        return {"xvYCC601": bool(a & 1), "xvYCC709": bool(a & 2), "sYCC601": bool(a & 4), "opYCC601": bool(a & 8),
                "opRGB": bool(a & 16), "BT2020cYCC": bool(a & 32), "BT2020YCC": bool(a & 64),
                "BT2020RGB": bool(a & 128), "DCI-P3": bool(b & 0x80)}

    @property
    def video_capability(self) -> dict | None:
        db = self._first_ext(0)
        if not db or len(db.payload) < 2:
            return None
        v = db.payload[1]
        return {"qy_ycc_quant_selectable": bool(v & 0x80), "qs_rgb_quant_selectable": bool(v & 0x40)}

    @property
    def displayid_adaptive_sync(self) -> list[dict]:
        """DisplayID 2.x Adaptive-Sync data block (tag 0x2B) descriptors."""
        out = []
        for blk in self.displayid_blocks():
            i = 5  # 0x70, version, bytes, prim use, ext count
            end = min(5 + blk[2], 127)
            while i + 3 <= end:
                tag, rev, ln = blk[i], blk[i + 1], blk[i + 2]
                body = blk[i + 3:i + 3 + ln]
                if tag == 0x2B:
                    n = ((rev >> 4) & 7) + 6  # descriptor size
                    for k in range(0, len(body) - n + 1, n):
                        d = body[k:k + n]
                        out.append({"min_hz": d[2], "max_hz": (d[3] | ((d[4] & 3) << 8)) + 1,
                                    "raw": d.hex(" ")})
                if tag == 0 and ln == 0:
                    break
                i += 3 + ln
        return out

    # ---------------- summary ----------------
    def summary(self) -> dict:
        rl = self.range_limits
        ctas = self.cta_blocks()
        return {
            "pnp_id": self.pnp_id, "name": self.name, "edid_version": self.version,
            "manufactured": f"week {self.manufacture_week} {self.manufacture_year}",
            "checksums_ok": [checksum_ok(self.base)] + [checksum_ok(b) for b in self.extensions],
            "extensions": [hex(b[0]) for b in self.extensions],
            "range_limits": rl.__dict__ if rl else None,
            "bpc_declared_base": self.bpc_from_base,
            "dtds": [t.to_dict() for t in self.all_dtds()],
            "vics": [f"{v}{'*' if n else ''}" for v, n in self.vics()],
            "cta_data_blocks": [db.name for c in ctas for db in c.data_blocks],
            "cta_free_bytes": [c.free_bytes() for c in ctas],
            "amd_freesync": self.amd_freesync,
            "hdmi_vsdb": self.hdmi_vsdb,
            "hdmi_forum": self.hdmi_forum,
            "hdr_static_metadata": self.hdr_static,
            "colorimetry": self.colorimetry,
            "video_capability": self.video_capability,
            "displayid_adaptive_sync": self.displayid_adaptive_sync,
        }

    def anonymized(self) -> bytes:
        """Copy with serial number + serial text descriptor blanked (checksums fixed)."""
        base = bytearray(self.base)
        base[12:16] = b"\x01\x01\x01\x01"
        for k in range(4):
            o = 54 + 18 * k
            if base[o] == 0 and base[o + 1] == 0 and base[o + 3] == 0xFF:
                base[o + 5:o + 18] = b"0000000000\x0a  "
        # keep the block's checksum exactly as valid (or invalid) as it was
        base[127] = (self.base[127] - (sum(base[:127]) - sum(self.base[:127]))) % 256
        return bytes(base) + b"".join(self.extensions) + self.trailing


# ---------------------------------------------------------------------------
# Patching
# ---------------------------------------------------------------------------

def make_amd_freesync_block(vmin: int, vmax: int, flags: int = 0x00) -> DataBlock:
    """AMD FreeSync VSDB v1 (same layout monitors use: OUI, 1, 1, min, max, flags)."""
    if not (1 <= vmin < vmax <= 255):
        raise ValueError("FreeSync VSDB range must satisfy 1 <= min < max <= 255")
    return DataBlock(TAG_VENDOR, oui_bytes(OUI_AMD) + bytes([1, 1, vmin, vmax, flags]))


def make_hdmi_forum_vrr_block(vmin: int, vmax: int, max_tmds_mhz: int = 0, allm: bool = False) -> DataBlock:
    """HF-VSDB carrying an HDMI 2.1 VRR range (VRRmin 6 bits, VRRmax 10 bits).

    max_tmds_mhz=0 means "<= 340 MHz" (no SCDC / scrambling claimed), which keeps
    the link exactly as the monitor already accepts it.
    """
    if not (1 <= vmin <= 63):
        raise ValueError("HDMI VRRmin must be 1..63 Hz (6-bit field)")
    if not (vmin < vmax <= 1023):
        raise ValueError("HDMI VRRmax must be > VRRmin and <= 1023")
    payload = oui_bytes(OUI_HDMI_FORUM) + bytes([
        0x01,                          # version
        max_tmds_mhz // 5 if max_tmds_mhz > 340 else 0,
        0x00,                          # no SCDC / scrambling claims
        0x00,                          # no FRL, no 4:2:0 deep color
        0x02 if allm else 0x00,        # byte 8: ALLM is bit 1
        ((vmax >> 2) & 0xC0) | (vmin & 0x3F),
        vmax & 0xFF,
    ])
    return DataBlock(TAG_VENDOR, payload)


def _has_non_dtd_timings(e: "EDID") -> bool:
    """True when the EDID advertises timings other than plain detailed timing descriptors.

    Those (established/standard timings, CVT codes, CTA VICs and timing blocks, DisplayID timings)
    are not enumerated here, so limits derived from the DTDs alone could exclude them.
    """
    b = e.base
    if any(b[35:38]):
        return True
    if any(b[38 + 2 * k:40 + 2 * k] != b"\x01\x01" for k in range(8)):
        return True
    for k in range(4):                       # extra standard timings / CVT codes / established timings III
        o = 54 + 18 * k
        if b[o] == 0 and b[o + 1] == 0 and b[o + 3] in (0xFA, 0xF8, 0xF7):
            return True
    if any(x and x[0] != 0x02 for x in e.extensions) or e.trailing:
        return True                          # DisplayID or any extension we do not fully understand
    timing_ext_tags = {0x03, 0x0E, 0x0F, 0x22, 0x23, 0x2A}
    if any(db.tag == TAG_EXT and db.ext_tag in timing_ext_tags for c in e.cta_blocks() for db in c.data_blocks):
        return True
    return bool(e.vics())


def _set_v_range(base: bytearray, o: int, vmin: int, vmax: int) -> None:
    """Write the vertical limits of the range descriptor at offset o (EDID 1.4 +255 Hz offsets if needed)."""
    v14 = base[18] == 1 and base[19] >= 4
    if vmax > 255 and not v14:
        raise ValueError("vertical limits above 255 Hz need EDID 1.4 offset flags; this EDID is 1.3")
    if vmax > 510 or vmin > 255:
        raise ValueError("vertical range out of what a range-limits descriptor can express")
    flags = base[o + 4] & ~0x03
    if vmax > 255:
        flags |= 0x02
        vmax -= 255
    base[o + 4], base[o + 5], base[o + 6] = flags, vmin, vmax


def _insert_range_descriptor(e: "EDID", base: bytearray, vmin: int, vmax: int) -> None:
    """Add a Display Range Limits descriptor to a base block that has none.

    Uses a dummy descriptor (tag 0x10) if present, otherwise replaces a detailed timing that exactly
    duplicates an earlier one (common on laptop panels). Horizontal limits and the maximum pixel clock
    are derived from every detailed timing in the base and CTA blocks. EDIDs that advertise timings in
    any other form (established/standard timings, CVT codes, CTA VICs or timing blocks, DisplayID or
    unknown extensions) are refused: limits derived from the DTDs alone could exclude those modes, and
    such EDIDs normally already carry a range descriptor that `range_limits` can patch in place.
    """
    if _has_non_dtd_timings(e):
        raise ValueError("this EDID lists timings beyond plain detailed timings (established/standard/VIC/"
                         "DisplayID) but has no range-limits descriptor; refusing to synthesize one because the "
                         "limits could exclude advertised modes")
    slots = [54 + 18 * k for k in range(4)]
    target = next((o for o in slots if base[o] == 0 and base[o + 1] == 0 and base[o + 3] == 0x10), None)
    if target is None:
        seen = []
        for o in slots:
            d = bytes(base[o:o + 18])
            if d[0] or d[1]:
                if d in seen:
                    target = o
                    break
                seen.append(d)
    if target is None:
        raise ValueError("no free descriptor slot (no dummy descriptor or duplicate DTD) for range limits")
    timings = [t for o in slots if o != target and (t := parse_dtd(bytes(base[o:o + 18])))]
    for c in e.cta_blocks():
        timings += [t for d in c.dtds if (t := parse_dtd(d))]
    if not timings:
        raise ValueError("no detailed timing to derive horizontal limits from")
    hz = [t.pixel_clock_hz / t.h_total / 1000 for t in timings]
    hmin, hmax = max(1, int(min(hz))), int(max(hz)) + 1
    clk = (max(t.pixel_clock_hz for t in timings) + 9_999_999) // 10_000_000
    v14 = base[18] == 1 and base[19] >= 4
    flags = 0
    if hmax > 255:
        if not v14 or hmax > 510:
            raise ValueError("horizontal rate above 255 kHz needs EDID 1.4 offset flags")
        flags |= 0x08
        hmax -= 255
        if hmin > 255:
            flags |= 0x04
            hmin -= 255
    if clk > 255:
        raise ValueError("pixel clock above 2550 MHz cannot be expressed in a range-limits descriptor")
    desc = bytearray([0, 0, 0, 0xFD, flags, 0, 0, hmin, hmax, clk, 0x01 if v14 else 0x00,
                      0x0A, 0x20, 0x20, 0x20, 0x20, 0x20, 0x20])
    base[target:target + 18] = desc
    _set_v_range(base, target, vmin, vmax)
    if v14:
        base[0x18] |= 0x01  # continuous frequency


def _hf_block_set_vrr(db: DataBlock, vmin: int, vmax: int) -> DataBlock:
    """Rewrite only the VRRmin/VRRmax fields of an existing HF-VSDB or HF-SCDB, keeping everything else."""
    if len(db.payload) < 3:
        raise ValueError("malformed HDMI Forum data block (shorter than its 3-byte prefix); not editing it")
    prefix, x = db.payload[:3], bytearray(db.payload[3:])   # OUI, or ext tag + 2 reserved bytes
    if not x:
        x = bytearray([0x01])                               # version
    x += bytes(max(0, 7 - len(x)))
    x[5] = ((vmax >> 2) & 0xC0) | (vmin & 0x3F)
    x[6] = vmax & 0xFF
    return DataBlock(db.tag, bytes(prefix) + bytes(x), db.ext_tag)


def _is_hf(db: DataBlock) -> bool:
    return db.oui == OUI_HDMI_FORUM or (db.tag == TAG_EXT and db.ext_tag == 121)


def patch_edid(data: bytes, *, freesync: tuple[int, int] | None = None, hdmi_vrr: tuple[int, int] | None = None,
               range_limits: tuple[int, int] | None = None, remove_ouis: Iterable[int] = (),
               drop_dtds: bool = False, freesync_flags: int = 0x00) -> bytes:
    """Return a patched EDID.

    * range_limits: patch (or, for DTD-only EDIDs, insert) the base-block vertical range.
    * hdmi_vrr: set an HDMI Forum VRR range. An existing HF-VSDB / HF-SCDB is edited in place (all its other
      capabilities are preserved); otherwise a minimal HF-VSDB is added right after the HDMI 1.x VSDB.
    * freesync: replace/add the AMD FreeSync VSDB (appended at the end of the data block collection).
    Every CTA extension is processed, so nothing is duplicated; unparsed blocks are carried through.
    """
    e = EDID(data)
    base = bytearray(e.base)
    if range_limits:
        vmin, vmax = range_limits
        if not (1 <= vmin < vmax):
            raise ValueError("range limits must satisfy 1 <= min < max")
        for k in range(4):
            o = 54 + 18 * k
            if base[o] == 0 and base[o + 1] == 0 and base[o + 3] == 0xFD:
                _set_v_range(base, o, vmin, vmax)
                break
        else:
            _insert_range_descriptor(e, base, vmin, vmax)
    if hdmi_vrr:
        make_hdmi_forum_vrr_block(*hdmi_vrr)   # validates the range early
    if freesync:
        make_amd_freesync_block(*freesync)

    exts = [bytes(b) for b in e.extensions]
    ctas = {i: CTABlock.parse(b) for i, b in enumerate(exts) if b and b[0] == 0x02}
    touched: set[int] = set()
    if freesync or hdmi_vrr or remove_ouis:
        drop = set(remove_ouis)
        if freesync:
            drop.add(OUI_AMD)
        for i, c in ctas.items():
            kept = [db for db in c.data_blocks if db.oui is None or db.oui not in drop]
            if len(kept) != len(c.data_blocks):
                c.data_blocks = kept
                touched.add(i)
        has_hdmi = any(c.find_vendor(OUI_HDMI_LLC) for c in ctas.values())
        if hdmi_vrr:
            if not has_hdmi:
                raise ValueError("this EDID has no HDMI VSDB (OUI 00-0C-03): the sink is not an HDMI sink, so an "
                                 "HDMI Forum VRR range would be ignored")
            edited = False
            for i, c in ctas.items():
                for n, db in enumerate(c.data_blocks):
                    if _is_hf(db):
                        c.data_blocks[n] = _hf_block_set_vrr(db, *hdmi_vrr)
                        touched.add(i)
                        edited = True
            if not edited:
                i, c = next((i, c) for i, c in ctas.items() if c.find_vendor(OUI_HDMI_LLC))
                pos = next(n for n, db in enumerate(c.data_blocks) if db.oui == OUI_HDMI_LLC) + 1
                c.data_blocks.insert(pos, make_hdmi_forum_vrr_block(*hdmi_vrr))
                touched.add(i)
        if freesync:
            if not ctas:
                ctas[len(exts)] = CTABlock(3, 0x00)
                exts.append(b"")
                if not e.trailing:
                    base[126] = len(exts)
                else:
                    raise ValueError("cannot add a CTA block to an EDID with unparsed trailing blocks")
            i = next((i for i, c in ctas.items() if c.find_vendor(OUI_HDMI_LLC)), min(ctas))
            ctas[i].data_blocks.append(make_amd_freesync_block(*freesync, flags=freesync_flags))
            touched.add(i)
        for i in sorted(touched):
            c = ctas[i]
            c.revision = max(c.revision, 3)   # data blocks require CTA extension revision 3
            while drop_dtds and c.dtds and c.free_bytes() < 0:
                c.dtds.pop()
            if c.free_bytes() < 0:
                raise ValueError(f"not enough room in CTA block ({-c.free_bytes()} bytes short); "
                                 "retry with drop_dtds=True")
            exts[i] = bytes(c.build())
    fix_checksum(base)
    return bytes(base) + b"".join(exts) + e.trailing
