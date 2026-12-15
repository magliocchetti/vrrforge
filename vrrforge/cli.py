"""vrrforge command line."""
from __future__ import annotations

import argparse
import ctypes as C
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from . import __version__
from .edid import EDID, patch_edid

ICON = {"yes": "[ OK ]", "no": "[ NO ]", "maybe": "[ ?? ]", "experimental": "[EXP ]"}


def _range(s: str) -> tuple[int, int]:
    a, b = s.replace(" ", "").split("-")
    return int(a), int(b)


# ----------------------------------------------------------------------------- elevation
def _relaunch_elevated(argv: list[str]) -> int:
    """Re-run this command elevated (UAC prompt), wait, and stream its log back."""
    log = os.path.join(tempfile.gettempdir(), f"vrrforge-elevated-{os.getpid()}.log")
    args = ["-m", "vrrforge", *argv, "--_log", log]
    params = subprocess.list2cmdline(args)

    class SEI(C.Structure):
        _fields_ = [("cbSize", C.c_uint32), ("fMask", C.c_ulong), ("hwnd", C.c_void_p), ("lpVerb", C.c_wchar_p),
                    ("lpFile", C.c_wchar_p), ("lpParameters", C.c_wchar_p), ("lpDirectory", C.c_wchar_p),
                    ("nShow", C.c_int), ("hInstApp", C.c_void_p), ("lpIDList", C.c_void_p),
                    ("lpClass", C.c_wchar_p), ("hkeyClass", C.c_void_p), ("dwHotKey", C.c_uint32),
                    ("hIcon", C.c_void_p), ("hProcess", C.c_void_p)]

    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sei = SEI(cbSize=C.sizeof(SEI), fMask=0x40, lpVerb="runas", lpFile=sys.executable, lpParameters=params,
              lpDirectory=pkg_root, nShow=0)
    if not C.windll.shell32.ShellExecuteExW(C.byref(sei)):
        print("Elevation was cancelled or failed.", file=sys.stderr)
        return 1
    C.windll.kernel32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)
    code = C.c_ulong()
    C.windll.kernel32.GetExitCodeProcess(sei.hProcess, C.byref(code))
    time.sleep(0.2)
    if os.path.exists(log):
        with open(log, encoding="utf-8") as f:
            sys.stdout.write(f.read())
        os.remove(log)
    return code.value


def _need_admin(args, argv) -> int | None:
    from .windisplay import is_admin
    if is_admin():
        return None
    if getattr(args, "elevate", False):
        return _relaunch_elevated([a for a in argv if a != "--elevate"])
    print("This command needs administrator rights. Re-run with --elevate (UAC prompt) or from an admin shell.",
          file=sys.stderr)
    return 2


# ----------------------------------------------------------------------------- commands
_DEVTREE = re.compile(r"(?i)(DISPLAY[\\#][^\\#]+[\\#])[^\\#]*?(UID\d+)")


def _scrub(obj):
    """Recursively blank machine-specific PnP device-tree hashes in any string."""
    if isinstance(obj, str):
        return _DEVTREE.sub(r"\1...&\2", obj)
    if isinstance(obj, list):
        return [_scrub(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()}
    return obj


def _anonymize_facts(facts: dict) -> dict:
    """Blank EDID serial numbers and machine-specific instance paths before JSON leaves the machine."""
    import copy
    out = copy.deepcopy(facts)
    for d in out.get("displays", []):
        for key in ("edid_raw", "override_raw"):
            if d.get(key):
                try:
                    d[key] = EDID(bytes.fromhex(d[key])).anonymized().hex()
                except ValueError:
                    d[key] = None
    return _scrub(out)


def cmd_probe(args, argv) -> int:
    from .diagnose import analyze, collect
    facts = collect()
    reports = analyze(facts)               # diagnose from the real data ...
    if not args.raw:
        facts = _anonymize_facts(facts)    # ... and anonymize only what is output (payload is scrubbed below)
    payload = {"facts": facts, "reports": [r.to_dict() for r in reports]}
    if not args.raw:
        payload = _scrub(payload)
    if args.save:
        with open(args.save, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1, default=str)
    if args.json:
        print(json.dumps(payload, indent=1, default=str))
        return 0
    g = facts.get("intel_globals") or {}
    print(f"vrrforge {__version__} | {facts['system']['os']} | admin={facts['system']['admin']}")
    if facts.get("igcl_error"):
        print(f"  ! {facts['igcl_error']}")
    elif g:
        print(f"  Intel IGCL {g.get('igcl_version')} | global flip mode: "
              f"{', '.join(g.get('gaming_flip_mode', {}).get('modes', [])) or '?'}")
    for r in reports:
        i, dp = r.intel, r.dpcd
        print()
        print(f"== {r.name}  (target {r.target_id} / {hex(r.target_id)})  {r.windows['output_technology']}")
        path = [i.get("type", "?")]
        if i.get("mux") and i.get("mux") != "NATIVE":
            path.append(f"via {i['mux']}")
        if i.get("pcon_output") not in (None, "INVALID", "DisplayPort"):
            path.append(f"-> converted to {i['pcon_output']}")
        if dp.get("branch"):
            path.append(f"[{dp['branch']['vendor']} '{dp['branch']['device_id']}'"
                        f"{', MST hub' if dp.get('mst_capable') else ''}]")
        m = r.windows.get("active_mode", {})
        print(f"   path: {' '.join(path)}")
        print(f"   mode: {m.get('active')} @ {r.windows.get('refresh_hz')} Hz, {m.get('pixel_clock_mhz')} MHz | "
              f"{r.windows.get('color', {}).get('bpc')} bpc {r.windows.get('color', {}).get('encoding')} "
              f"{r.windows.get('color', {}).get('active_mode')}")
        if r.edid:
            fs, hf, rl = r.edid.get("amd_freesync"), r.edid.get("hdmi_forum"), r.edid.get("range_limits")
            print(f"   EDID: {r.edid.get('pnp_id')} v{r.edid.get('edid_version')} | range "
                  f"{(rl or {}).get('v_min')}-{(rl or {}).get('v_max')} Hz | FreeSync "
                  f"{'%d-%d' % (fs['min_hz'], fs['max_hz']) if fs else '-'} | HDMI-VRR "
                  f"{'%s-%s' % (hf.get('vrr_min_hz'), hf.get('vrr_max_hz')) if hf and hf.get('vrr_max_hz') else '-'}"
                  f" | HDR {'yes' if r.edid.get('hdr_static_metadata') else 'no'}")
        if r.edid_override:
            print("   EDID OVERRIDE ACTIVE (registry)")
        for v in r.verdicts:
            print(f"   {ICON.get(v.status, v.status)} {v.feature}: {v.reason}")
            for a in v.actions:
                print(f"          -> {a}")
    unused = [o for o in facts.get("intel_unused_outputs", []) if o.get("type") == "HDMI"]
    if unused:
        print("\nFree native HDMI output(s) on the GPU: " + ", ".join(hex(o["target_id"]) for o in unused))
    return 0


def cmd_edid_decode(args, argv) -> int:
    if args.instance:
        from .windisplay import registry_edid
        data = registry_edid(args.instance)
    else:
        with open(args.file, "rb") as f:
            data = f.read()
        if data[:1] != b"\x00":  # hex text
            data = bytes.fromhex(data.decode().replace("\n", " ").replace(" ", ""))
    print(json.dumps(EDID(data).summary(), indent=1))
    return 0


def cmd_edid_patch(args, argv) -> int:
    with open(args.input, "rb") as f:
        data = f.read()
    out = patch_edid(data, freesync=args.freesync, hdmi_vrr=args.hdmi_vrr, range_limits=args.range,
                     drop_dtds=args.drop_dtds)
    with open(args.output, "wb") as f:
        f.write(out)
    print(json.dumps(EDID(out).summary(), indent=1))
    return 0


def _resolve_instances(args, allow_all: bool = False) -> list[str]:
    """Registry instance ids selected by --instance / --model / --target (/ --all). Never returns []."""
    from .windisplay import all_display_instances, canonical_instance, has_override, query_paths
    if getattr(args, "instance", None):
        inst = canonical_instance(args.instance)
        if not inst:
            raise SystemExit(f"no display instance '{args.instance}' in the registry (see 'vrrforge override list')")
        return [inst]
    if getattr(args, "model", None):
        found = all_display_instances(args.model)
        if not found:
            raise SystemExit(f"no display instance with PnP id '{args.model}' (see 'vrrforge override list' / "
                             "'vrrforge probe')")
        return found
    if getattr(args, "target", None) is not None:
        active = {p.target_id: p.instance_id for p in query_paths() if p.instance_id}
        if args.target in active:
            return [active[args.target]]
        # Not an active path (display switched off / unplugged). The target id names the PORT, so several
        # monitor models may have used it: only accept an unambiguous match, never fan out.
        found = [i for i in all_display_instances() if i.upper().endswith(f"UID{args.target}")]
        if allow_all:                       # remove: only instances that actually carry an override
            found = [i for i in found if has_override(i)]
        if len(found) == 1:
            return found
        if found:
            raise SystemExit(f"--target {args.target} is not active and matches several monitors that used that "
                             "port:\n  " + "\n  ".join(found) + "\nPick one with --instance \"<id>\" (or --model).")
        raise SystemExit(f"no display instance matches --target {args.target}; active targets: "
                         f"{sorted(active) or 'none'}")
    if allow_all and getattr(args, "all", False):
        found = [i for i in all_display_instances() if has_override(i)]
        if not found:
            raise SystemExit("No EDID overrides present.")
        return found
    raise SystemExit("specify --model PNPID, --instance ID or --target N" + (" (or --all)" if allow_all else ""))


def _log_to(args):
    if getattr(args, "_log", None):
        sys.stdout = open(args._log, "w", encoding="utf-8")
        sys.stderr = sys.stdout


def _restart(args, instances: list[str] | None = None) -> tuple[bool, bool]:
    """Restart display driver(s). Returns (every adapter restarted, at least one adapter restarted)."""
    from .windisplay import restart_display_driver
    results = restart_display_driver(getattr(args, "vendor", None), instances)
    if not results:
        print("driver restart: no matching display adapter found - nothing was restarted. Reboot to apply.")
        return False, False
    ok, some = True, False
    for inst, code, out in results:
        note = {0: "restarted", 3010: "Windows requires a reboot instead (not restarted)"}.get(code, "FAILED")
        print(f"driver restart {inst}: {note} ({out[:160]})")
        ok &= code == 0
        some |= code == 0
    return ok, some


def _base_for_patch(inst: str, from_raw: bool) -> bytes | None:
    """Patch on top of an existing override (keeps e.g. CRU custom modes) unless --from-raw is given."""
    from .windisplay import effective_edid, has_override, registry_edid
    if not from_raw and has_override(inst):
        print(f"{inst}: an EDID override already exists - patching on top of it (use --from-raw to start from "
              "the monitor's own EDID). The previous override is saved in the backup.")
        return effective_edid(inst)
    return registry_edid(inst)


def cmd_override_apply(args, argv) -> int:
    insts = _resolve_instances(args)          # validate the selector before asking for elevation
    if (r := _need_admin(args, argv)) is not None:
        return r
    _log_to(args)
    from .windisplay import write_edid_override
    written = 0
    for inst in insts:
        base = _base_for_patch(inst, args.from_raw)
        if not base:
            print(f"{inst}: no EDID in registry, skipped")
            continue
        try:
            new = patch_edid(base, freesync=args.freesync, hdmi_vrr=args.hdmi_vrr, range_limits=args.range,
                             drop_dtds=args.drop_dtds)
        except ValueError as e:
            print(f"{inst}: not patched - {e}")
            continue
        try:
            bk = write_edid_override(inst, new)
        except ValueError as e:
            print(f"{inst}: not patched - the existing state cannot be backed up exactly ({e})")
            continue
        written += 1
        s = EDID(new).summary()
        print(f"{inst}: override written (backup {bk}); FreeSync={s['amd_freesync'] and (s['amd_freesync']['min_hz'], s['amd_freesync']['max_hz'])} "
              f"HDMI-VRR={s['hdmi_forum'] and (s['hdmi_forum'].get('vrr_min_hz'), s['hdmi_forum'].get('vrr_max_hz'))} "
              f"range={s['range_limits'] and (s['range_limits']['v_min'], s['range_limits']['v_max'])}")
        print(f"   undo: vrrforge override restore --backup \"{bk}\" --elevate")
    if not written:
        print("Nothing was written.")
        return 1
    if args.restart:
        _restart(args)
    else:
        print("Reboot (or 'vrrforge restart-driver --elevate') to apply.")
    return 0


def _vrr_state(target: int, timeout_s: float = 25.0) -> dict | None:
    """Poll the Intel driver (fresh IGCL session) until `target` is back after a driver restart."""
    from .igcl import IGCL
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(2.0)
        try:
            with IGCL() as g:
                for o in g.outputs():
                    if o.target_id == target and o.active:
                        return {"vrr_supported": "ADAPTIVESYNC_VRR" in o.features_supported,
                                "vrr_enabled": "ADAPTIVESYNC_VRR" in o.features_enabled,
                                "arc_sync": g.arc_sync_info(o.handle), "timing": o.timing}
        except Exception:  # noqa: BLE001 - driver still coming back
            pass
    return None


def cmd_override_try(args, argv) -> int:
    """Apply an override, restart the driver, keep it only if the (Intel) driver now reports VRR."""
    if args.target is None:
        print("override try needs --target N (see 'vrrforge probe')")
        return 2
    if not (args.range or args.hdmi_vrr or args.freesync):
        print("override try needs something to try: --range, --hdmi-vrr and/or --freesync")
        return 2
    inst = _resolve_instances(args)[0]
    if (r := _need_admin(args, argv)) is not None:
        return r
    _log_to(args)
    from .windisplay import _write_override_blocks, backup_override_state, gpu_instance_ids, read_backup
    before = _vrr_state(args.target, 4)
    if before is None:
        print("This display is not an active Intel output; 'override try' can only verify Intel displays.")
        return 2
    print(f"before: {json.dumps(before)}")
    # 'try' verifies through the Intel driver, so only Intel adapters are restarted. Resolve them, build
    # the patch and record the backup BEFORE the first registry write.
    adapters = gpu_instance_ids(args.vendor or "8086")
    if not adapters:
        print("No Intel display adapter found to restart; nothing was changed.")
        return 2
    base = _base_for_patch(inst, args.from_raw)
    try:
        new = patch_edid(base, freesync=args.freesync, hdmi_vrr=args.hdmi_vrr, range_limits=args.range,
                         drop_dtds=args.drop_dtds)
    except (ValueError, TypeError) as e:
        print(f"not patched - {e}")
        return 1
    bk = backup_override_state(inst)
    try:
        read_backup(bk)                       # never write anything we could not undo
    except ValueError as e:
        os.remove(bk)
        print(f"not patched - the backup could not be validated ({e})")
        return 1
    keep, restart_attempted = False, False
    try:
        _write_override_blocks(inst, new)
        print(f"override written for {inst} (backup {bk})")
        restart_attempted = True              # set first: an interrupt may surface inside the restart
        ok, _ = _restart(args, adapters)
        if not ok:
            print("RESULT: the driver was not (fully) restarted, so the override cannot be verified now.")
            print("To test across a reboot instead: 'vrrforge override apply ... --elevate', reboot, "
                  "'vrrforge probe'.")
            return 1
        after = _vrr_state(args.target)
        print(f"after: {json.dumps(after)}")
        if after and after["vrr_supported"]:
            keep = True
            print("RESULT: driver now reports VRR on this display. Override KEPT.")
            print(f"Undo any time: vrrforge override restore --backup \"{bk}\" --restart --elevate")
            return 0
        print("RESULT: " + ("display did not come back" if after is None else "driver still reports no VRR"))
        return 1
    finally:
        if not keep:                          # also runs on Ctrl+C or any unexpected error
            _revert_try(args, bk, adapters, restart_attempted)


def _revert_try(args, bk: str, adapters: list[str], restart_attempted: bool) -> None:
    """Undo an unverified override: registry first, then reload the driver, and only then drop the backup."""
    from .windisplay import restore_from_backup
    inst = None
    try:
        inst, what = restore_from_backup(bk)
        print(f"reverting: {what}")
    except BaseException as e:                # noqa: BLE001 - say exactly what is left behind, then re-raise
        print(f"!! REVERT FAILED ({e!r}). An unverified EDID override may still be present. Run: "
              f"vrrforge override restore --backup \"{bk}\" --elevate   - or, if that fails: "
              f"vrrforge override remove --target {args.target} --elevate (removes any override on it)")
        raise
    reloaded = not restart_attempted
    try:
        if restart_attempted:                 # the running driver may have loaded the override
            reloaded, _ = _restart(args, adapters)
            if reloaded:
                print(f"restored: {json.dumps(_vrr_state(args.target))}")
    except BaseException:                     # noqa: BLE001
        reloaded = False
        raise
    finally:
        if not reloaded:
            print("!! The registry was reverted, but the driver was not reloaded, so it may still use the "
                  "unverified EDID. Run 'vrrforge restart-driver --elevate' or reboot to complete the revert. "
                  f"Backup kept: {bk}")
    if not reloaded:
        return                                # keep the backup until the revert is really complete
    try:
        os.remove(bk)                         # this backup described a state that is now back in place
    except OSError as e:
        print(f"note: the backup file could not be deleted ({e}); it is harmless: {bk}")


def cmd_override_remove(args, argv) -> int:
    insts = _resolve_instances(args, allow_all=True)
    if (r := _need_admin(args, argv)) is not None:
        return r
    _log_to(args)
    from .windisplay import backup_override_state, has_override, read_backup, remove_edid_override
    removed = 0
    for inst in insts:
        if not has_override(inst):
            print(f"{inst}: no override present")
            continue
        bk = backup_override_state(inst)   # 'remove' is undoable too
        try:
            read_backup(bk)
        except ValueError as e:
            os.remove(bk)
            print(f"{inst}: NOT removed - its override cannot be backed up exactly ({e}). Remove it with CRU "
                  "or regedit if you are sure.")
            continue
        remove_edid_override(inst, missing_ok=True)
        removed += 1
        print(f"{inst}: removed (backup {bk}; undo: override restore --backup \"{bk}\" --elevate)")
    if not removed:
        print("Nothing was removed.")
        return 1
    if args.restart:
        _restart(args)
    else:
        print("Reboot (or 'vrrforge restart-driver --elevate') to apply.")
    return 0


def _argv_with_backup(argv: list[str], path: str) -> list[str]:
    """argv for the elevated child with every form of --backup replaced by one absolute path."""
    out, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif a == "--backup":
            skip = True
        elif not a.startswith("--backup="):
            out.append(a)
    return out + ["--backup", path]


def cmd_override_restore(args, argv) -> int:
    """Go back to the state recorded in a backup: the previous override, or none."""
    from .windisplay import backup_dir, latest_backup, read_backup, restore_from_backup
    if args.backup:  # noqa: SIM108
        path = os.path.abspath(args.backup)
        try:
            read_backup(path)
        except ValueError as e:
            raise SystemExit(f"not a usable vrrforge backup file: {path} ({e})")
        argv = _argv_with_backup(argv, path)   # the elevated child starts in another directory
        files = [path]
    else:
        files = [b for b in (latest_backup(i) for i in _resolve_instances(args)) if b]
        if not files:
            raise SystemExit("no backup found for that display (see %LOCALAPPDATA%\\vrrforge\\backups)")
    if (r := _need_admin(args, argv)) is not None:
        return r
    _log_to(args)
    own = os.path.normcase(os.path.abspath(backup_dir()))
    for f in files:
        try:
            inst, what = restore_from_backup(f)
        except ValueError as e:
            print(f"{f}: not restored - {e}")
            continue
        if os.path.normcase(os.path.dirname(os.path.abspath(f))) == own:
            os.remove(f)   # consumed: the next 'restore' steps one change further back
            print(f"{inst}: {what} (from {f}, now consumed)")
        else:
            print(f"{inst}: {what} (from {f}; your file was left in place)")
    if args.restart:
        _restart(args)
    else:
        print("Reboot (or 'vrrforge restart-driver --elevate') to apply.")
    return 0


def cmd_override_list(args, argv) -> int:
    from .windisplay import all_display_instances, effective_edid, registry_override_blocks
    found = False
    for inst in all_display_instances():
        blocks = registry_override_blocks(inst)
        if not blocks:
            continue
        found = True
        try:
            s = EDID(effective_edid(inst)).summary()
            info = (f"FreeSync {s['amd_freesync'] and (s['amd_freesync']['min_hz'], s['amd_freesync']['max_hz'])} "
                    f"| HDMI-VRR {s['hdmi_forum'] and (s['hdmi_forum'].get('vrr_min_hz'), s['hdmi_forum'].get('vrr_max_hz'))} "
                    f"| range {s['range_limits'] and (s['range_limits']['v_min'], s['range_limits']['v_max'])}")
        except (ValueError, TypeError) as e:
            info = f"(cannot decode: {e})"
        print(f"{inst}: override blocks {sorted(blocks)} | {info}")
    if not found:
        print("No EDID overrides present.")
    return 0


def _selftest_candidates() -> list[str]:
    """Display instances that are NOT connected, have a sane EDID and no override: safe test targets."""
    from .windisplay import all_display_instances, has_override, present_monitor_instances, query_paths, \
        registry_edid
    busy = {p.instance_id.upper() for p in query_paths() if p.instance_id} | present_monitor_instances()
    busy_models = {i.split("\\")[1] for i in busy}
    out = []
    for i in all_display_instances():
        e = registry_edid(i)
        if (i.upper() not in busy and i.split("\\")[1].upper() not in busy_models and e and len(e) >= 128
                and len(e) % 128 == 0 and not has_override(i)):
            out.append(i)
    return out


def cmd_selftest(args, argv) -> int:
    """Round-trip the registry override code on a disconnected display. No visible effect; always cleans up."""
    cands = _selftest_candidates()
    if not cands:
        print("selftest needs a display that was connected in the past but is not connected now (and has no "
              "override). None found - nothing was changed.")
        return 2
    if (r := _need_admin(args, argv)) is not None:
        return r
    _log_to(args)
    from .windisplay import _write_override_blocks, backup_override_state, read_backup, registry_edid, \
        registry_override, registry_override_blocks, remove_edid_override, restore_from_backup
    inst = cands[0]
    edid = registry_edid(inst)
    print(f"selftest target (not connected): {inst}, EDID {len(edid)} bytes")
    results, bk = [], None

    def check(name: str, ok: bool) -> None:
        results.append(ok)
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")

    bk = backup_override_state(inst)                               # recorded before anything is written
    try:
        read_backup(bk)
        _write_override_blocks(inst, edid)                          # identity override: same bytes as the EDID
        check("write override + read back", registry_override(inst) == edid)
        _write_override_blocks(inst, edid + edid[-128:])           # one extra block ...
        check("grow override by one block", registry_override(inst) == edid + edid[-128:])
        _write_override_blocks(inst, edid)                         # ... which must disappear again
        check("shrink override (stale block removed)", registry_override(inst) == edid)
        _, what = restore_from_backup(bk)
        check(f"restore from backup -> {what}", registry_override(inst) is None)
        _write_override_blocks(inst, edid)
        _write_override_blocks(inst, {1: edid[128:256] if len(edid) >= 256 else edid[:128]})
        check("partial override keeps its block number", sorted(registry_override_blocks(inst)) == [1])
        check("remove override", remove_edid_override(inst, missing_ok=True) and not registry_override_blocks(inst))
    finally:
        try:                                                        # the instance had no override before
            remove_edid_override(inst, missing_ok=True)
        finally:
            if os.path.exists(bk):
                os.remove(bk)
    check("left exactly as found (no override)", not registry_override_blocks(inst))
    print("SELFTEST " + ("PASSED" if all(results) else "FAILED"))
    return 0 if all(results) else 1


def cmd_restart(args, argv) -> int:
    if (r := _need_admin(args, argv)) is not None:
        return r
    _log_to(args)
    return 0 if _restart(args)[0] else 1


def cmd_intel(args, argv) -> int:
    from .igcl import FLIP_MODES, IGCL
    with IGCL() as g:
        if args.intel_cmd == "flipmode":
            if args.mode:
                print("before:", json.dumps(g.gaming_flip_mode()))
                print("set:", g.set_gaming_flip_mode(args.mode))
            print(json.dumps(g.gaming_flip_mode()))
            print("modes:", ", ".join(FLIP_MODES.values()))
        elif args.intel_cmd == "arcsync":
            for o in g.outputs():
                if args.target is None or o.target_id == args.target:
                    if args.profile:
                        print(o.target_id, "before:", json.dumps(g.arc_sync_profile(o.handle)))
                        print(o.target_id, "set:", g.set_arc_sync_profile(o.handle, args.profile, args.min or 0,
                                                                         args.max or 0))
                    print(o.target_id, json.dumps(g.arc_sync_info(o.handle)), json.dumps(g.arc_sync_profile(o.handle)))
        elif args.intel_cmd == "quant":
            for o in g.outputs():
                if args.target is None or o.target_id == args.target:
                    if args.range:
                        print(o.target_id, "before:", json.dumps(g.display_settings(o.handle)))
                        print(o.target_id, "set:", g.set_quantization_range(o.handle, args.range))
                    print(o.target_id, json.dumps(g.display_settings(o.handle)))
        elif args.intel_cmd == "power":
            for o in g.outputs():
                if args.target is None or o.target_id == args.target:
                    if args.feature and args.state:
                        print(o.target_id, f"before {args.feature} ({args.source}):",
                              json.dumps(g.power_setting(o.handle, args.feature.upper(), args.source)))
                        print(o.target_id, f"set {args.feature} {args.state} ({args.source}):",
                              g.set_power_feature(o.handle, args.feature.upper(), args.state == "on", args.source))
                    for f in g.power_caps(o.handle):
                        for src in ("AC", "DC"):
                            print(o.target_id, f, src, json.dumps(g.power_setting(o.handle, f, src)))
        elif args.intel_cmd == "dpcd":
            from .dpcd import decode
            for o in g.outputs():
                if o.type == "DisplayPort" and (args.target is None or o.target_id == args.target):
                    snap = g.dpcd_snapshot(o.handle)
                    print(o.target_id, json.dumps(decode(snap), indent=1))
                    for k, v in snap.items():
                        print(f"  {k:#06x}: {v.hex(' ')}")
    return 0


TUNE_PROFILES = {
    # name: (flip mode, low latency on?, description)
    "responsive": ("SMOOTH_SYNC", True, "VSync-off games keep lowest latency; Intel blurs the tear line "
                                        "(Smooth Sync). Best substitute for VRR on fixed-refresh displays."),
    "tearfree": ("VSYNC_ON", True, "Force VSync everywhere + driver low-latency queue. Zero tearing; stutters "
                                   "if a game can't hold the full refresh rate."),
    "capped": ("CAPPED_FPS", True, "Cap every game at the panel refresh rate + low latency."),
    "paced": ("VSYNC_ON", True, "VSync + driver frame cap at an even divisor of the refresh rate (e.g. 60 or 40 "
                                "fps on 120 Hz): every frame is shown for exactly the same time - the judder-free "
                                "cadence VRR would give at that frame rate. Use with --app game.exe."),
    "default": ("APPLICATION_DEFAULT", False, "Intel defaults for flip mode and low latency: the game decides. "
                                              "Leaves any frame cap alone unless --fps is given."),
}


def _refresh_divisors() -> tuple[float, list[int]]:
    """Highest active refresh rate and the frame rates that divide it evenly (>= 30 fps)."""
    from .windisplay import query_paths
    hz = max((p.refresh_hz for p in query_paths()), default=60.0)
    return hz, [round(hz / n) for n in range(1, 9) if hz / n >= 29.5]


def _tune_state_path() -> str:
    from .windisplay import backup_dir
    return os.path.join(os.path.dirname(backup_dir()), "tune-previous.json")


def _tune_supported(sup: dict) -> dict:
    from .igcl import FEATURE_3D_FRAME_LIMIT, FEATURE_3D_GAMING_FLIP_MODES, FEATURE_3D_LOW_LATENCY
    return {"flip_mask": sup.get(FEATURE_3D_GAMING_FLIP_MODES, {}).get("supported_mask", 0),
            "low_latency": bool(sup.get(FEATURE_3D_LOW_LATENCY, {}).get("supported_mask", 0) & 0b10),
            "frame_limit": sup.get(FEATURE_3D_FRAME_LIMIT, {}).get("range")}


def _tune_load() -> dict:
    """{"adapters": [...] | None, "flat": {...} | None (record from an early single-adapter build),
    "apps": {exe: [...]}}. A damaged file stops the command with a clear message instead of a traceback."""
    path = _tune_state_path()
    st = {"adapters": None, "flat": None, "apps": {}}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            raise SystemExit(f"The saved tune state {path} is damaged ({e}). Check your Intel settings, then "
                             "delete that file and run the command again.")
        if "flip" in raw:                       # legacy flat file: one record that applied to every adapter
            st["flat"] = raw
        else:
            st["flat"], st["adapters"], st["apps"] = raw.get("flat"), raw.get("adapters"), raw.get("apps") or {}
    return st


def _tune_save(st: dict) -> None:
    """Write the state atomically, always in the current shape (flat + adapters + apps)."""
    path = _tune_state_path()
    if not st["adapters"] and not st["flat"] and not st["apps"]:
        if os.path.exists(path):
            os.remove(path)                     # nothing left to undo
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"flat": st["flat"], "adapters": st["adapters"], "apps": st["apps"]}, f, indent=1)
    os.replace(tmp, path)


def _read_ok(r: dict) -> bool:
    return r.get("result") == "SUCCESS"


def _tune_snapshot(g, n: int, app: str | None = None) -> list[dict]:
    """Per-adapter settings plus what the adapter supports. A setting the driver could not read (e.g. no
    per-app value stored yet) is recorded as unset, so restoring writes the default instead of zeros."""
    from .igcl import FEATURE_3D_GAMING_FLIP_MODES as FLIP, FEATURE_3D_LOW_LATENCY as LL
    get = (lambda feat, d: g.get_3d_enum_app(feat, app, d)) if app else g.get_3d_enum
    out = []
    for d in range(n):
        sp = _tune_supported(g.supported_3d_features(d))
        flip, ll, fl = get(FLIP, d), get(LL, d), g.get_frame_limit(app, device=d)
        out.append({"luid": list(g.device_luids[d]) if g.device_luids[d] else None,
                    "supported": {"flip": bool(sp["flip_mask"]), "low_latency": sp["low_latency"],
                                  "frame_limit": bool(sp["frame_limit"])},
                    "flip": flip if _read_ok(flip) else {"unset": True},
                    "low_latency": ll if _read_ok(ll) else {"unset": True},
                    "frame_limit": fl if _read_ok(fl) else {"unset": True}})
    return out


def _tune_restore(g, sups: list[dict], saved, app: str | None = None) -> bool:
    """Write a snapshot back. `saved` is a per-adapter list, or one legacy flat record for every adapter.
    Returns True only if every adapter was restored and every setting that was supported when the snapshot
    was taken is still supported and was written back with SUCCESS."""
    from .igcl import FEATURE_3D_GAMING_FLIP_MODES as FLIP, FEATURE_3D_LOW_LATENCY as LL
    flat = isinstance(saved, dict)
    complete = flat or len(saved) == len(sups)
    results = []
    for d, sp in enumerate(sups):
        if not flat and d >= len(saved):
            break
        pv = saved if flat else saved[d]
        want = pv.get("supported") or {"flip": True, "low_latency": True, "frame_limit": True}
        now = {"flip": bool(sp["flip_mask"]), "low_latency": sp["low_latency"], "frame_limit": bool(sp["frame_limit"])}
        set_enum = (lambda feat, val, d=d: g.set_3d_enum_app(feat, val, app, d)) if app else \
            (lambda feat, val, d=d: g.set_3d_enum(feat, val, d))
        for key in ("flip", "low_latency", "frame_limit"):
            if not now[key]:
                if want.get(key) and "supported" in pv:
                    results.append((key, d, "NO LONGER SUPPORTED - not restored"))
                continue
            rec = pv.get(key) or {"unset": True}
            if key == "flip":
                val = 1 if rec.get("unset") else rec["value"]          # 1 = APPLICATION_DEFAULT
                results.append(("flip", d, set_enum(FLIP, val)))
            elif key == "low_latency":
                results.append(("low latency", d, set_enum(LL, 0 if rec.get("unset") else rec["value"])))
            else:
                if rec.get("unset"):
                    results.append(("frame limit", d, g.set_frame_limit(None, app, device=d)))
                else:
                    results.append(("frame limit", d, g.set_frame_limit(rec["fps"] if rec["enabled"] else None,
                                                                        app, stored_value=rec["fps"], device=d)))
    for name, d, r in results:
        print(f"adapter {d} {name}: {r}")
    if not complete:
        print("The saved state covers a different number of Intel adapters than are present now.")
    return bool(results) and complete and all(r == "SUCCESS" for _, _, r in results)


def cmd_tune(args, argv) -> int:
    """Intel frame-delivery profiles. Settings are per adapter, so every Intel adapter is handled."""
    from .igcl import FEATURE_3D_GAMING_FLIP_MODES as FLIP, FEATURE_3D_LOW_LATENCY as LL, FLIP_MODES, IGCL
    with IGCL() as g:
        n = len(g.devices)
        sups = [_tune_supported(g.supported_3d_features(d)) for d in range(n)]
        if args.profile == "status":
            snap = _tune_snapshot(g, n, args.app)
            if args.app and all(a[k].get("unset") for a in snap for k in ("flip", "low_latency", "frame_limit")):
                print(f"No per-app Intel settings are stored for {args.app}; it follows the global settings.")
            print(json.dumps({"adapters": snap}, indent=1))
            for d, sp in enumerate(sups):
                print(f"adapter {d}: flip modes accepted:",
                      ", ".join(v for k, v in FLIP_MODES.items() if sp["flip_mask"] & (1 << k)) or "none",
                      "| low latency:", "yes" if sp["low_latency"] else "no",
                      "| frame limiter:", "%d-%d fps" % tuple(sp["frame_limit"]) if sp["frame_limit"] else "no")
            return 0
        st = _tune_load()
        if args.profile == "restore":
            if args.app:
                if args.app not in st["apps"]:
                    print(f"No saved state for {args.app} (vrrforge did not change its settings).")
                    return 1
                saved_app = st["apps"][args.app]
                if not _tune_restore(g, sups, saved_app, args.app):
                    print("Not everything could be restored; the saved state was kept.")
                    return 1
                if all(a.get(k, {}).get("unset") for a in saved_app for k in ("flip", "low_latency", "frame_limit")):
                    print(f"note: {args.app} had no per-app Intel settings before. IGCL cannot delete a per-app "
                          "profile, so it now holds the driver defaults (application-chosen flip mode, low latency "
                          "off, no frame cap) and will not follow later global changes. Remove the profile in "
                          "Intel Graphics Software if you want it to follow the global settings again.")
                del st["apps"][args.app]
            else:
                saved = st["flat"] or st["adapters"]
                if not saved:
                    print("No saved state to restore (global settings were not changed by vrrforge).")
                    return 1
                if not _tune_restore(g, sups, saved):
                    print("Not everything could be restored; the saved state was kept.")
                    return 1
                st["flat"] = st["adapters"] = None   # baseline consumed; the next profile records a new one
            _tune_save(st)
            return 0
        flip, ll, desc = TUNE_PROFILES[args.profile]
        if args.profile == "paced":
            hz, divs = _refresh_divisors()
            if args.fps is None:
                args.fps = divs[1] if len(divs) > 1 else divs[0]
            if args.fps not in divs:
                print(f"{args.fps} fps does not divide {hz} Hz evenly; pick one of {divs}.")
                return 1
            if not args.app and not args.all_apps:
                print("A global frame cap would also throttle browsers and video players. Use --app game.exe "
                      "(recommended) or add --all-apps to really cap everything.")
                return 1
            print(f"pacing: {args.fps} fps on {hz} Hz = each frame shown for {round(hz / args.fps)} refreshes")
        bit = {v: k for k, v in FLIP_MODES.items()}[flip]
        if not any(sp["flip_mask"] & (1 << bit) for sp in sups):
            print(f"This driver does not accept flip mode {flip}.")
            return 1
        # Record the state from before vrrforge's first change (global, or per app) so it can be put back.
        if args.app:
            st["apps"].setdefault(args.app, _tune_snapshot(g, n, args.app))
        elif not st["flat"] and not st["adapters"]:
            st["adapters"] = _tune_snapshot(g, n)
        _tune_save(st)
        print(f"profile '{args.profile}': {desc}")
        for d, sp in enumerate(sups):
            tag = f"  adapter {d}:" if n > 1 else " "
            if sp["flip_mask"] & (1 << bit):
                print(tag, "flip mode ->", flip, g.set_3d_enum(FLIP, 1 << bit, d) if not args.app else
                      g.set_3d_enum_app(FLIP, 1 << bit, args.app, d))
            if sp["low_latency"]:
                print(tag, "low latency ->", "ON" if ll else "OFF",
                      g.set_3d_enum(LL, 1 if ll else 0, d) if not args.app else
                      g.set_3d_enum_app(LL, 1 if ll else 0, args.app, d))
            if args.fps is not None and sp["frame_limit"]:
                cur = g.get_frame_limit(args.app, device=d)
                print(tag, "frame limit ->", args.fps or "off",
                      g.set_frame_limit(args.fps or None, args.app, stored_value=cur["fps"], device=d))
        print("  undo: vrrforge tune restore" + (f" --app {args.app}" if args.app else ""))
    return 0


class _Parser(argparse.ArgumentParser):
    """ArgumentParser without option abbreviations (sub-parsers inherit this class)."""

    def __init__(self, *a, **k):
        k.setdefault("allow_abbrev", False)
        super().__init__(*a, **k)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="vrrforge", description="Diagnose and unlock VRR / HDR / bit depth on Windows.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="full read-only diagnosis of every active display")
    p.add_argument("--json", action="store_true")
    p.add_argument("--save", metavar="FILE", help="also save the facts + verdicts as JSON")
    p.add_argument("--raw", action="store_true",
                   help="keep EDID serial numbers and device paths in --json/--save output (default: blanked)")
    p.set_defaults(fn=cmd_probe)

    e = sub.add_parser("edid", help="EDID tools").add_subparsers(dest="edid_cmd", required=True)
    d = e.add_parser("decode")
    d.add_argument("file", nargs="?")
    d.add_argument("--instance", help=r"registry instance, e.g. DISPLAY\AUS27D0\4&...&UID4165")
    d.set_defaults(fn=cmd_edid_decode)
    pt = e.add_parser("patch")
    pt.add_argument("input")
    pt.add_argument("output")
    for x in (pt,):
        x.add_argument("--freesync", type=_range, metavar="MIN-MAX")
        x.add_argument("--hdmi-vrr", type=_range, metavar="MIN-MAX")
        x.add_argument("--range", type=_range, metavar="MIN-MAX", help="patch base-block range limits")
        x.add_argument("--drop-dtds", action="store_true")
    pt.set_defaults(fn=cmd_edid_patch)

    o = sub.add_parser("override", help="registry EDID overrides (admin)").add_subparsers(dest="ov_cmd", required=True)
    t = o.add_parser("try", help="apply, restart the Intel driver, keep the override only if VRR appears (admin)")
    t.add_argument("--target", type=int, required=True, help="target id of an active Intel display ('vrrforge probe')")
    t.add_argument("--vendor", default="8086", help="PCI vendor id of the adapters to restart (default: 8086 = Intel)")
    t.add_argument("--elevate", action="store_true", help="trigger a UAC prompt if not admin")
    t.add_argument("--_log", help=argparse.SUPPRESS)
    t.add_argument("--freesync", type=_range, metavar="MIN-MAX")
    t.add_argument("--hdmi-vrr", type=_range, metavar="MIN-MAX")
    t.add_argument("--range", type=_range, metavar="MIN-MAX")
    t.add_argument("--drop-dtds", action="store_true")
    t.add_argument("--from-raw", action="store_true",
                   help="patch the monitor's own EDID even if an override already exists")
    t.set_defaults(fn=cmd_override_try, model=None, instance=None, restart=False, all=False)
    for name, fn in (("apply", cmd_override_apply), ("remove", cmd_override_remove),
                     ("restore", cmd_override_restore)):
        x = o.add_parser(name)
        x.add_argument("--model", help="PnP ID, e.g. AUS27D0 (all instances)")
        x.add_argument("--instance")
        x.add_argument("--target", type=int, help="target id from 'vrrforge probe' (works for inactive displays too)")
        x.add_argument("--restart", action="store_true", help="restart the GPU driver afterwards")
        x.add_argument("--vendor", help="only restart adapters of this PCI vendor id (e.g. 8086); default: all")
        x.add_argument("--elevate", action="store_true", help="trigger a UAC prompt if not admin")
        x.add_argument("--_log", help=argparse.SUPPRESS)
        if name == "apply":
            x.add_argument("--freesync", type=_range, metavar="MIN-MAX")
            x.add_argument("--hdmi-vrr", type=_range, metavar="MIN-MAX")
            x.add_argument("--range", type=_range, metavar="MIN-MAX")
            x.add_argument("--drop-dtds", action="store_true")
            x.add_argument("--from-raw", action="store_true",
                           help="patch the monitor's own EDID even if an override already exists")
        if name == "remove":
            x.add_argument("--all", action="store_true", help="remove every EDID override on this PC")
        if name == "restore":
            x.add_argument("--backup", metavar="FILE", help="backup JSON written by 'override apply'")
        x.set_defaults(fn=fn)
    ls = o.add_parser("list")
    ls.set_defaults(fn=cmd_override_list)

    st = sub.add_parser("selftest", help="verify override write/restore/remove on a disconnected display (admin)")
    st.add_argument("--elevate", action="store_true")
    st.add_argument("--_log", help=argparse.SUPPRESS)
    st.set_defaults(fn=cmd_selftest)

    r = sub.add_parser("restart-driver", help="restart the display driver (admin)")
    r.add_argument("--vendor", help="PCI vendor id, e.g. 8086 (default: all display adapters)")
    r.add_argument("--elevate", action="store_true")
    r.add_argument("--_log", help=argparse.SUPPRESS)
    r.set_defaults(fn=cmd_restart)

    tu = sub.add_parser("tune", help="best frame delivery when VRR is impossible (Intel, no admin needed)")
    tu.add_argument("profile", choices=["status", *TUNE_PROFILES, "restore"])
    tu.add_argument("--fps", type=int, help="also set the driver frame limiter (0 = off)")
    tu.add_argument("--app", help="apply to one game exe instead of globally, e.g. game.exe")
    tu.add_argument("--all-apps", action="store_true", help="allow a global frame cap with 'paced'")
    tu.set_defaults(fn=cmd_tune)

    it = sub.add_parser("intel", help="Intel driver controls via IGCL").add_subparsers(dest="intel_cmd", required=True)
    f = it.add_parser("flipmode", help="global gaming flip mode (SMOOTH_SYNC, SPEED_FRAME, ...)")
    f.add_argument("mode", nargs="?")
    a = it.add_parser("arcsync", help="Intel Arc Sync (VRR) info/profile")
    a.add_argument("--target", type=int)
    a.add_argument("--profile", help="RECOMMENDED|EXCELLENT|GOOD|COMPATIBLE|OFF|VESA|CUSTOM")
    a.add_argument("--min", type=float)
    a.add_argument("--max", type=float)
    q = it.add_parser("quant", help="RGB quantization range")
    q.add_argument("--target", type=int)
    q.add_argument("range", nargs="?", help="DEFAULT|LIMITED|FULL")
    pw = it.add_parser("power", help="display power savings (FBC/PSR/DPST) per power source")
    pw.add_argument("--target", type=int)
    pw.add_argument("feature", nargs="?", help="DPST|PSR|FBC")
    pw.add_argument("state", nargs="?", choices=["on", "off"])
    pw.add_argument("--source", choices=["AC", "DC"], default="AC")
    dp = it.add_parser("dpcd", help="dump + decode DPCD of DP outputs")
    dp.add_argument("--target", type=int)
    for x in (f, a, q, pw, dp):
        x.set_defaults(fn=cmd_intel)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)
    if args.fn in (cmd_intel, cmd_tune):
        from .igcl import IGCLError
        try:
            return args.fn(args, argv) or 0
        except (OSError, IGCLError) as e:
            print(f"This command needs an Intel graphics driver with ControlLib.dll (IGCL): {e}", file=sys.stderr)
            return 3
    return args.fn(args, argv) or 0


if __name__ == "__main__":
    sys.exit(main())
