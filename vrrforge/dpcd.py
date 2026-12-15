"""DisplayPort DPCD decoding for the registers that decide Adaptive-Sync / HDR / DSC / MST."""
from __future__ import annotations

# Branch/sink IEEE OUIs seen in DPCD 0x0400/0x0500 (byte order as stored in DPCD: big-endian).
# Sources: Linux drm_dp_helper.c quirk table + IEEE registry.
OUI_VENDORS = {
    "90CC24": "Synaptics (VMM-series MST hub / PCON)",
    "001CF8": "Parade Technologies",
    "00E04C": "Realtek",
    "0022B9": "Analogix",
    "0060AD": "MegaChips",
    "0080E1": "STMicroelectronics",
    "0010FA": "Apple",
    "000CE7": "MediaTek",
    "001A00": "Kinetic? (unverified)",
}

LINK_RATES = {0x06: "RBR 1.62", 0x0A: "HBR 2.7", 0x14: "HBR2 5.4", 0x1E: "HBR3 8.1"}
DFP_TYPES = {0: "DisplayPort", 1: "VGA", 2: "DVI", 3: "HDMI", 4: "Other (no EDID)", 5: "DP++", 6: "Wireless",
             7: "Reserved"}
DFP_PRESENT_TYPES = {0: "DisplayPort", 1: "Analog VGA", 2: "DVI/HDMI/DP++", 3: "Other"}


def decode(snap: dict[int, bytes]) -> dict:
    """Decode a {base_address: 16 bytes} snapshot (as returned by IGCL.dpcd_snapshot)."""

    def b(addr: int) -> int | None:
        base = addr & ~0xF
        blk = snap.get(base)
        return blk[addr - base] if blk and len(blk) > addr - base else None

    out: dict = {}
    rev = b(0x0000)
    if rev is None:
        return {"error": "no DPCD"}
    ext_present = bool((b(0x000E) or 0) & 0x80)
    rev_ext = b(0x2200) if ext_present else None
    out["dpcd_rev"] = f"{rev >> 4}.{rev & 0xF}"
    if rev_ext:
        out["dpcd_rev_extended"] = f"{rev_ext >> 4}.{rev_ext & 0xF}"
    mlr = b(0x2201) if ext_present and b(0x2201) else b(0x0001)
    out["max_link_rate"] = LINK_RATES.get(mlr, hex(mlr or 0))
    lanes = b(0x0002) or 0
    out["max_lanes"] = lanes & 0x1F
    if mlr in (0x06, 0x0A, 0x14, 0x1E):
        gbps = {0x06: 1.62, 0x0A: 2.7, 0x14: 5.4, 0x1E: 8.1}[mlr] * (lanes & 0x1F) * 0.8
        out["max_payload_gbps"] = round(gbps, 2)
    dsp = b(0x0005) or 0
    out["downstream_port_present"] = bool(dsp & 1)
    out["downstream_port_type"] = DFP_PRESENT_TYPES[(dsp >> 1) & 3] if dsp & 1 else None
    out["format_conversion"] = bool(dsp & 0x08)
    dpc = b(0x0007) or 0
    out["downstream_port_count"] = dpc & 0x0F
    out["msa_timing_par_ignored"] = bool(dpc & 0x40)  # the Adaptive-Sync gate on DP
    out["mst_capable"] = bool((b(0x0021) or 0) & 1)
    out["dsc_decompression"] = bool((b(0x0060) or 0) & 1)
    out["dsc_passthrough"] = bool((b(0x0060) or 0) & 2)
    if b(0x0061) is not None and out["dsc_decompression"]:
        v = b(0x0061)
        out["dsc_version"] = f"{v & 0xF}.{v >> 4}"
    out["fec_capable"] = bool((b(0x0090) or 0) & 1)
    dprx = b(0x2210) or 0
    out["vsc_sdp_colorimetry"] = bool(dprx & 0x08)   # needed for BT.2020 / HDR signalling over DP
    out["adaptive_sync_sdp"] = bool((b(0x2214) or 0) & 1)
    dfps = []
    detailed = bool(dsp & 0x10)
    n_ports = (dpc & 0x0F) if dsp & 1 else 0
    for k in range(min(n_ports, 4 if detailed else 16)):
        t = b(0x0080 + (4 * k if detailed else k))
        if t is None:
            break
        if not detailed:
            dfps.append({"type": DFP_TYPES[t & 7], "hpd_aware": bool(t & 0x08)})
            continue
        entry = {"type": DFP_TYPES[t & 7], "hpd_aware": bool(t & 0x08)}
        if (t & 7) == 3:  # HDMI
            entry["max_tmds_mhz"] = (b(0x0081 + 4 * k) or 0) * 2.5
            entry["max_bpc"] = {0: 8, 1: 10, 2: 12, 3: 16}[(b(0x0082 + 4 * k) or 0) & 3]
            c = b(0x0083 + 4 * k) or 0
            entry["ycbcr422_passthrough"] = bool(c & 0x02)
            entry["ycbcr420_passthrough"] = bool(c & 0x04)
        dfps.append(entry)
    out["downstream_ports"] = dfps

    def oui(base: int):
        blk = snap.get(base)
        if not blk:
            return None
        o = blk[:3].hex().upper()
        if o == "000000":
            return None
        ident = blk[3:9].split(b"\x00")[0].decode("ascii", "replace").strip()
        return {"oui": "-".join(o[i:i + 2] for i in range(0, 6, 2)), "vendor": OUI_VENDORS.get(o, "unknown"),
                "device_id": ident, "hw_rev": blk[9], "fw": f"{blk[10]}.{blk[11]}"}

    out["sink"] = oui(0x0400)
    out["branch"] = oui(0x0500)
    return out
