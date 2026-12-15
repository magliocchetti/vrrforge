"""Collect everything (Windows + Intel driver + DPCD + EDID) and turn it into verdicts.

Verdict wording is deliberately conservative: "blocked" only when a hard fact
(DPCD bit, EDID field, bandwidth) rules a feature out; "experimental" when only
an EDID override could change the driver's decision.
"""
from __future__ import annotations

import platform
from dataclasses import dataclass, field

from . import dpcd as dpcd_mod
from .edid import EDID, patch_edid
from . import windisplay

YES, NO, MAYBE, EXPERIMENTAL = "yes", "no", "maybe", "experimental"


@dataclass
class Verdict:
    feature: str
    status: str
    reason: str
    actions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class DisplayReport:
    target_id: int
    name: str
    instance_id: str | None
    windows: dict
    intel: dict
    dpcd: dict
    edid: dict
    edid_override: dict | None
    verdicts: list[Verdict] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["verdicts"] = [v.to_dict() for v in self.verdicts]
        return d


def collect() -> dict:
    """Gather raw facts. Works without admin. Intel parts are skipped on non-Intel systems."""
    paths = windisplay.query_paths()
    intel_outputs, intel_globals, igcl_error = {}, {}, None   # keyed by (adapter LUID | None, target id)
    try:
        from .igcl import IGCL
        with IGCL() as g:
            intel_globals = {"igcl_version": g.impl_version, "gaming_flip_mode": g.gaming_flip_mode(),
                             "low_latency_3d": g.get_3d_enum(16)}
            for o in g.outputs(attached_only=False):
                rec = o.to_dict()
                key = (o.adapter_luid, o.target_id)
                if not o.attached:
                    intel_outputs[key] = rec   # free connector: record its type only
                    continue
                rec["arc_sync"] = g.arc_sync_info(o.handle)
                rec["settings"] = g.display_settings(o.handle)
                rec["wire_format"] = g.wire_format(o.handle)
                if o.type == "DisplayPort":
                    snap = g.dpcd_snapshot(o.handle)
                    rec["dpcd_raw"] = {hex(k): v.hex(" ") for k, v in snap.items()}
                    rec["dpcd"] = dpcd_mod.decode(snap)
                intel_outputs[key] = rec
    except OSError as e:  # ControlLib.dll missing -> not an Intel system
        igcl_error = f"IGCL unavailable: {e}"
    except Exception as e:  # noqa: BLE001 - report, don't crash a diagnostic tool
        igcl_error = f"IGCL error: {e}"

    displays, matched = [], set()
    for p in paths:
        # target ids are only unique per adapter, so join on (adapter LUID, target id)
        key = (tuple(p.adapter_luid), p.target_id)
        if key not in intel_outputs:
            key = (None, p.target_id)       # IGCL could not report the adapter LUID
        intel = intel_outputs.get(key, {})
        if intel:
            matched.add(key)
        raw = windisplay.registry_edid(p.instance_id) if p.instance_id else None
        ov = (windisplay.effective_edid(p.instance_id)
              if p.instance_id and windisplay.has_override(p.instance_id) else None)
        displays.append({"path": p.to_dict(), "intel": intel,
                         "edid_raw": raw.hex() if raw else None, "override_raw": ov.hex() if ov else None})
    unused_intel = [o for k, o in intel_outputs.items() if k not in matched]
    return {"system": {"os": platform.platform(), "python": platform.python_version(),
                       "admin": windisplay.is_admin()},
            "intel_globals": intel_globals, "igcl_error": igcl_error, "displays": displays,
            "intel_unused_outputs": unused_intel}


def _shared_branch_groups(displays: list[dict]) -> dict[int, list[int]]:
    """Targets that appear to be MST streams of one hub.

    DPCD content alone cannot tell two identical hubs apart, so the key also includes the adapter and
    the low byte of the Intel target id, which encodes the physical port (streams of one port share it).
    """
    groups: dict[tuple, list[int]] = {}
    for d in displays:
        i = d["intel"]
        dp = i.get("dpcd") or {}
        if dp.get("mst_capable") and i.get("dpcd_raw"):
            t = d["path"]["target_id"]
            key = (tuple(i.get("adapter_luid") or ()), t & 0xFF, i.get("mux", ""),
                   i["dpcd_raw"].get("0x500", ""), i["dpcd_raw"].get("0x0", ""))
            groups.setdefault(key, []).append(t)
    out = {}
    for members in groups.values():
        for t in members:
            out[t] = members
    return out


def _suggest_range(eff: dict, p: dict) -> tuple[int, int] | None:
    """A cautious VRR range to try on a sink whose EDID has none: max = its real top refresh rate."""
    mode = (p.get("active_mode") or {}).get("active")
    rates = [t["refresh_hz"] for t in eff.get("dtds", []) if t["mode"] == mode] + [p.get("refresh_hz") or 0]
    vmax = round(max(rates))
    vmin = max(-(-vmax // 2), 40)
    return (vmin, vmax) if vmax - vmin > 10 else None


def analyze(facts: dict) -> list[DisplayReport]:
    reports = []
    mst_groups = _shared_branch_groups(facts["displays"])
    for d in facts["displays"]:
        p, i = d["path"], d["intel"]
        edid_error = None
        try:
            e = EDID(bytes.fromhex(d["edid_raw"])) if d["edid_raw"] else None
            es = e.summary() if e else {}
        except ValueError as ex:          # corrupt EDID in the registry: report it, don't crash
            e, es, edid_error = None, {}, str(ex)
        try:
            ov = EDID(bytes.fromhex(d["override_raw"])).summary() if d["override_raw"] else None
        except ValueError as ex:
            ov, edid_error = None, f"override: {ex}"
        eff = ov or es   # what the driver should be seeing
        dp = i.get("dpcd") or {}
        color = p.get("color", {})
        t = p["target_id"]
        internal = p["output_technology"] in ("INTERNAL", "DisplayPort (embedded)")
        pcon = i.get("pcon_output") not in (None, "INVALID", "DisplayPort")
        in_mst = len(mst_groups.get(t, [])) > 1
        branch = dp.get("branch") or {}
        behind_device = bool(pcon or in_mst or dp.get("downstream_port_present"))
        sink_kind = (i.get("pcon_output") if pcon else i.get("type")) if i else (
            "HDMI" if p["output_technology"] == "HDMI" else None)
        rep = DisplayReport(t, p["friendly_name"] or es.get("name") or "?", p["instance_id"],
                            p, {k: v for k, v in i.items() if k not in ("dpcd", "dpcd_raw")}, dp, es, ov)

        # ------------------------------------------------------------------ VRR
        rl = eff.get("range_limits") or {}
        fs, hf = eff.get("amd_freesync"), eff.get("hdmi_forum") or {}
        if not i:
            hints = []
            if fs:
                hints.append(f"FreeSync {fs['min_hz']}-{fs['max_hz']} Hz")
            if hf.get("vrr_max_hz"):
                hints.append(f"HDMI 2.1 VRR {hf.get('vrr_min_hz')}-{hf.get('vrr_max_hz')} Hz")
            if rl:
                hints.append(f"range limits {rl.get('v_min')}-{rl.get('v_max')} Hz")
            rep.verdicts.append(Verdict(
                "VRR", MAYBE, "No Intel driver data for this output (it is not driven by an Intel GPU, or IGCL is "
                              "unavailable), so the driver's VRR state is unknown. EDID advertises: "
                              + (", ".join(hints) or "no VRR-related information") + ".",
                ["Check Settings > System > Display > Advanced display and the GPU vendor's control panel"]))
        elif "ADAPTIVESYNC_VRR" in i.get("features_supported", []):
            on = "ADAPTIVESYNC_VRR" in i.get("features_enabled", [])
            rep.verdicts.append(Verdict("VRR", YES, f"Driver reports Adaptive-Sync/HDMI VRR supported"
                                        f" ({'active' if on else 'not currently active'}); Arc Sync range "
                                        f"{i.get('arc_sync', {}).get('min_hz')}-{i.get('arc_sync', {}).get('max_hz')} Hz.",
                                        ["Windows: Settings > Display > Graphics > 'Variable refresh rate' ON",
                                         "Cap FPS ~3 below max refresh for tear-free, lowest-latency VRR"]))
        else:
            reasons, actions, status = [], [], NO
            if i.get("type") == "DisplayPort":
                if in_mst:
                    reasons.append(f"Display appears to be one of {len(mst_groups[t])} streams behind the same "
                                   f"MST hub ({branch.get('vendor', 'unknown')} '{branch.get('device_id', '')}').")
                if dp and not dp.get("msa_timing_par_ignored"):
                    if behind_device:
                        reasons.append("The hub/adapter reports MSA_TIMING_PAR_IGNORED=0 (DPCD 0x0007 bit6): it "
                                       "regenerates fixed timing and cannot pass variable refresh. No software "
                                       "can change this capability bit.")
                    else:
                        reasons.append("The monitor/panel itself reports MSA_TIMING_PAR_IGNORED=0 (DPCD 0x0007 "
                                       "bit6): it does not support DisplayPort Adaptive-Sync.")
                if pcon or dp.get("downstream_port_present"):
                    reasons.append("Intel's Linux driver refuses VRR on every DP branch device / protocol "
                                   "converter; on Windows, VRR through a converter is only documented for HDMI 2.1 "
                                   "VRR sinks (on-board PCONs of Arc cards), not HDMI 1.x/2.0 FreeSync monitors.")
                rng = _suggest_range(eff, p)
                if dp.get("msa_timing_par_ignored") and not rl and not behind_device:
                    reasons.append("The sink itself CAN ignore MSA timing, but its EDID has no Display Range "
                                   "Limits, so the driver has no VRR range to use.")
                    blocker = None
                    raw_hex = d["override_raw"] or d["edid_raw"]
                    if rng and not raw_hex:
                        blocker = "no EDID is available for this display"
                    elif rng:                  # only suggest what the patcher will actually accept
                        try:
                            patch_edid(bytes.fromhex(raw_hex), range_limits=rng)
                        except (ValueError, TypeError) as ex:
                            blocker = str(ex)
                    if blocker:
                        reasons.append(f"An EDID override cannot add a range here: {blocker}.")
                    elif rng:
                        status = EXPERIMENTAL
                        lo, hi = rng
                        how = (f"'vrrforge override apply --target {t} --range {lo}-{hi} --elevate', reboot, "
                               "then 'vrrforge probe'" if internal else
                               f"'vrrforge override try --target {t} --range {lo}-{hi} --elevate' "
                               "(restarts the driver, keeps the override only if VRR appears)")
                        actions.append(f"Experimental: add a range-limits descriptor via EDID override: {how}. "
                                       f"The {lo} Hz minimum is a guess - the panel may flicker or blank below its "
                                       "real limit; the driver may also require a firmware (VBT) flag for internal "
                                       f"panels. Revert (returns to the state before the override): 'vrrforge "
                                       f"override restore --target {t} --elevate', then reboot.")
            elif i.get("type") == "HDMI":
                if not hf.get("max_frl_rate"):
                    reasons.append("Native HDMI, but the sink is TMDS-only (no FRL in HF-VSDB); Intel lists HDMI "
                                   "Adaptive-Sync only for FRL (HDMI 2.1) links.")
                elif not hf.get("vrr_max_hz"):
                    reasons.append("HDMI 2.1 FRL sink without an HDMI Forum VRR range.")
                else:
                    reasons.append("HDMI 2.1 VRR advertised but the driver still refuses it.")
            if sink_kind == "HDMI" and fs:
                reasons.append(f"The monitor speaks AMD FreeSync-over-HDMI ({fs['min_hz']}-{fs['max_hz']} Hz), "
                               "an AMD-proprietary protocol Intel GPUs never emit.")
            elif sink_kind == "HDMI" and not hf.get("vrr_max_hz") and e is not None:
                reasons.append("The EDID seen through this path has no FreeSync/HDMI-VRR block at all (monitor "
                               "OSD Adaptive-Sync off, Motion Sync on, or stripped by the hub).")
            if not internal:
                actions.append("For games on a fixed-refresh display: 'vrrforge tune responsive' (Smooth Sync + "
                               "low latency; undo: 'vrrforge tune restore') or 'vrrforge tune paced --fps N --app "
                               "game.exe' (undo: 'vrrforge tune restore --app game.exe').")
                if sink_kind == "HDMI":
                    actions.append("Real VRR on Intel needs a monitor with a DisplayPort/USB-C input + "
                                   "VESA Adaptive-Sync, connected without HDMI conversion (USB-C->DP cable, or a "
                                   "Thunderbolt dock with DP outputs).")
            rep.verdicts.append(Verdict("VRR", status, " ".join(reasons) or "Driver reports VRR unsupported.",
                                        actions))

        # ------------------------------------------------------------------ HDR
        hdr = eff.get("hdr_static_metadata") or {}
        edid_hdr = bool(hdr.get("eotf_pq_st2084") or hdr.get("eotf_hlg"))
        win_hdr = color.get("hdr_supported")          # True / False / None (unknown on old Windows)
        acm = (["Optional: Settings > Display > Color profile > 'Automatically manage color for apps' "
                "(Windows ACM/WCG) for color-managed SDR"] if color.get("wcg_supported") and
               not color.get("wcg_user_enabled") else [])
        if win_hdr:
            rep.verdicts.append(Verdict(
                "HDR", YES, f"Windows reports HDR supported (EDID: PQ={hdr.get('eotf_pq_st2084')}, peak "
                            f"{hdr.get('max_luminance_cd_m2')} nits, frame-avg {hdr.get('max_frame_avg_cd_m2')} nits); "
                            f"currently {'ON' if color.get('hdr_user_enabled') else 'OFF'}.",
                ["Settings > System > Display > HDR > 'Use HDR' ON, or press Win+Alt+B",
                 "Run the 'Windows HDR Calibration' app afterwards"] if not color.get("hdr_user_enabled") else []))
        elif edid_hdr:
            why = ("Windows' HDR state could not be read on this Windows version" if win_hdr is None else
                   "Windows does not offer HDR on this path" +
                   (" (limited by policy)" if color.get("limited_by_policy") else
                    " (driver, link bandwidth, or a hub/adapter in between)"))
            rep.verdicts.append(Verdict(
                "HDR", MAYBE, f"The EDID declares HDR (PQ={hdr.get('eotf_pq_st2084')}, HLG={hdr.get('eotf_hlg')}, "
                              f"peak {hdr.get('max_luminance_cd_m2')} nits), but {why}.",
                ["Check Settings > System > Display > HDR; try a direct connection without hubs/adapters"]))
        elif e is None:
            why = f"The EDID could not be parsed ({edid_error})" if edid_error else "No EDID available for this display"
            rep.verdicts.append(Verdict("HDR", MAYBE, f"{why}; HDR capability unknown.", []))
        else:
            rep.verdicts.append(Verdict(
                "HDR", NO, "The monitor's EDID has no HDR Static Metadata block (no PQ/HLG EOTF), i.e. the panel/"
                           "scaler cannot decode an HDR10 signal. Faking the block via EDID override would make "
                           "Windows send PQ-encoded video the monitor displays wrongly (washed out/dim).", acm))

        # ------------------------------------------------------------------ bit depth
        bpc = color.get("bpc")
        cur = f"Current {bpc} bpc." if bpc else "Current bit depth unknown."
        hv = eff.get("hdmi_vsdb") or {}
        mode = p.get("active_mode", {})
        clk = mode.get("pixel_clock_mhz") or 0
        if sink_kind == "HDMI" and hv:
            deep = hv.get("dc_30bit") or hv.get("dc_36bit") or hv.get("dc_48bit")
            if not deep:
                why = "HDMI VSDB declares no Deep Color (DC_30bit=0): the monitor only accepts 8 bpc over HDMI."
                if hv.get("max_tmds_mhz") and clk and clk * 1.25 > hv["max_tmds_mhz"]:
                    why += (f" Even if it did, 10-bit at {mode.get('vsync_hz')} Hz needs a {clk * 1.25:.0f} MHz "
                            f"TMDS clock vs the monitor's {hv['max_tmds_mhz']} MHz limit.")
                dith = ("The Intel driver reports dithering enabled on this output." if "DITHERING_ENABLED"
                        in i.get("config", []) else "")
                rep.verdicts.append(Verdict("Bit depth", NO, f"{cur} {why} {dith}".strip(), []))
            else:
                rep.verdicts.append(Verdict("Bit depth", YES if (bpc or 0) >= 10 else MAYBE,
                                            f"{cur} The monitor accepts HDMI Deep Color (10 bpc or more) where "
                                            "the link bandwidth allows.", []))
        else:
            declared = eff.get("bpc_declared_base")
            if not bpc:
                st = MAYBE
            elif declared and bpc < declared:
                st = MAYBE
            else:
                st = YES
            rep.verdicts.append(Verdict("Bit depth", st, f"{cur} EDID declares "
                                                         f"{declared or 'no'} bpc for this display.", []))

        # ------------------------------------------------------------------ refresh
        best = max((x["refresh_hz"] for x in eff.get("dtds", []) if x["mode"] == mode.get("active")), default=None)
        cur_hz = p.get("refresh_hz")
        if best and cur_hz and cur_hz + 0.5 < best:
            rep.verdicts.append(Verdict("Refresh rate", MAYBE, f"Running {cur_hz} Hz but the monitor offers "
                                                               f"{best} Hz.",
                                        [f"Settings > Display > Advanced display > choose {best} Hz"]))
        else:
            rep.verdicts.append(Verdict("Refresh rate", YES, f"Running {cur_hz} Hz (max advertised for this "
                                                             f"resolution: {best} Hz).", []))

        # ------------------------------------------------------------------ range / path quality
        q = (i.get("settings") or {}).get("quantization_range")
        if q:
            rep.verdicts.append(Verdict("RGB range", YES if q in ("FULL", "DEFAULT") else MAYBE,
                                        f"Quantization range: {q}.", [] if q != "LIMITED" else
                                        ["vrrforge intel quant --target %d FULL" % t]))
        if "DSC" in i.get("features_enabled", []) and not internal:
            if in_mst:
                txt = ("DSC compression is active: the hub's link cannot carry all its streams uncompressed. "
                       "Visually lossless; moving one monitor to another port removes it.")
            else:
                txt = ("DSC compression is active: this mode needs more bandwidth than the link carries "
                       "uncompressed. Visually lossless.")
            rep.verdicts.append(Verdict("Link", MAYBE, txt, []))
        reports.append(rep)
    return reports
