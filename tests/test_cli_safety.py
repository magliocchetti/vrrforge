"""Safety behaviour of privileged CLI flows, with every system-changing call mocked."""
import io
import os
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

from vrrforge import cli, windisplay
from vrrforge.edid import EDID, patch_edid

FX = os.path.join(os.path.dirname(__file__), "fixtures")
with open(os.path.join(FX, "lenovo_yoga_slim7_14ill10_panel.bin"), "rb") as _f:
    PANEL = _f.read()
with open(os.path.join(FX, "vy279hgr_mst_hub.bin"), "rb") as _f:
    ASUS = _f.read()


def _args(**kw):
    base = dict(target=5, instance=None, model=None, vendor=None, from_raw=False, freesync=None, hdmi_vrr=None,
                range=(40, 60), drop_dtds=False, elevate=False, _log=None, restart=False, all=False, backup=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


class TryHarness:
    """Runs cmd_override_try with all side effects recorded instead of executed."""

    def __init__(self, vrr_states, restart_codes=(0,), interrupt_in_poll=False, interrupt_in_restart=False,
                 interrupt_in_reload=False):
        self.calls = []
        self.states = list(vrr_states)
        self.restart_codes = list(restart_codes)
        self.interrupt_poll = interrupt_in_poll
        self.interrupt_restart = interrupt_in_restart
        self.interrupt_reload = interrupt_in_reload
        self.tmp = tempfile.mkdtemp()
        self.bk = os.path.join(self.tmp, "bk.json")

    def _vrr_state(self, target, timeout_s=25.0):
        self.calls.append("poll")
        if self.interrupt_poll and self.calls.count("poll") == 2:
            raise KeyboardInterrupt
        return self.states.pop(0) if self.states else None

    def _backup(self, inst):
        self.calls.append("backup")
        with open(self.bk, "w") as f:
            f.write('{"instance_id": "DISPLAY\\\\X\\\\UID5", "previous_override": null}')
        return self.bk

    def _write(self, inst, edid):
        self.calls.append("write")

    def _restore(self, path):
        self.calls.append("restore")
        self.backup_present_at_restore = os.path.exists(self.bk)
        return "X", "override removed (there was none before)"

    def _restart(self, vendor=None, instances=None):
        self.calls.append("restart")
        n = self.calls.count("restart")
        if (self.interrupt_restart and n == 1) or (self.interrupt_reload and n == 2):
            raise KeyboardInterrupt
        code = self.restart_codes.pop(0) if self.restart_codes else 0
        return [("PCI\\VEN_8086", code, "ok" if code == 0 else "reboot required")]

    def run(self, args=None):
        out = io.StringIO()
        with mock.patch.object(cli, "_need_admin", return_value=None), \
                mock.patch.object(cli, "_resolve_instances", return_value=["DISPLAY\\X\\UID5"]), \
                mock.patch.object(cli, "_vrr_state", side_effect=self._vrr_state), \
                mock.patch.object(cli, "_base_for_patch", return_value=PANEL), \
                mock.patch.object(windisplay, "gpu_instance_ids", return_value=["PCI\\VEN_8086"]), \
                mock.patch.object(windisplay, "backup_override_state", side_effect=self._backup), \
                mock.patch.object(windisplay, "_write_override_blocks", side_effect=self._write), \
                mock.patch.object(windisplay, "restore_from_backup", side_effect=self._restore), \
                mock.patch.object(windisplay, "restart_display_driver", side_effect=self._restart), \
                redirect_stdout(out):
            try:
                rc = cli.cmd_override_try(args or _args(), [])
            except KeyboardInterrupt:
                rc = "interrupted"
        return rc, out.getvalue()

    def steps(self):
        return [c for c in self.calls if c != "poll"]


NO_VRR = {"vrr_supported": False, "vrr_enabled": False}
VRR = {"vrr_supported": True, "vrr_enabled": False}


class TestOverrideTry(unittest.TestCase):
    def test_kept_only_when_driver_reports_vrr(self):
        h = TryHarness([NO_VRR, VRR])
        rc, out = h.run()
        self.assertEqual(rc, 0)
        self.assertNotIn("restore", h.calls)
        self.assertTrue(os.path.exists(h.bk))                       # kept for a later undo
        self.assertIn("Override KEPT", out)

    def test_reverted_and_driver_reloaded_when_no_vrr(self):
        h = TryHarness([NO_VRR, NO_VRR, NO_VRR])
        rc, out = h.run()
        self.assertEqual(rc, 1)
        self.assertEqual(h.steps(), ["backup", "write", "restart", "restore", "restart"])
        self.assertTrue(h.backup_present_at_restore)
        self.assertFalse(os.path.exists(h.bk))                      # dropped only after the reload

    def test_reverted_when_windows_refuses_the_restart(self):
        h = TryHarness([NO_VRR], restart_codes=[3010, 3010])
        rc, out = h.run()
        self.assertEqual(rc, 1)
        self.assertEqual(h.steps(), ["backup", "write", "restart", "restore", "restart"])
        self.assertIn("cannot be verified", out)

    def test_reverted_on_ctrl_c_while_polling(self):
        h = TryHarness([NO_VRR], interrupt_in_poll=True)
        rc, out = h.run()
        self.assertEqual(rc, "interrupted")
        self.assertEqual(h.steps(), ["backup", "write", "restart", "restore", "restart"])

    def test_driver_reloaded_when_ctrl_c_lands_inside_the_first_restart(self):
        h = TryHarness([NO_VRR], interrupt_in_restart=True)
        rc, out = h.run()
        self.assertEqual(rc, "interrupted")
        self.assertEqual(h.steps(), ["backup", "write", "restart", "restore", "restart"])
        self.assertFalse(os.path.exists(h.bk))

    def test_interrupted_reload_keeps_backup_and_says_registry_is_reverted(self):
        h = TryHarness([NO_VRR, NO_VRR], interrupt_in_reload=True)
        rc, out = h.run()
        self.assertEqual(rc, "interrupted")
        self.assertTrue(os.path.exists(h.bk))
        self.assertIn("registry was reverted", out)
        self.assertNotIn("remove --all", out)
        self.assertNotIn("REVERT FAILED", out)

    def test_failed_reload_after_revert_is_reported(self):
        h = TryHarness([NO_VRR, NO_VRR], restart_codes=[0, 3010])
        rc, out = h.run()
        self.assertEqual(rc, 1)
        self.assertIn("driver was not reloaded", out)
        self.assertTrue(os.path.exists(h.bk))                       # kept: the revert is not complete

    def test_nothing_written_when_patch_is_refused(self):
        h = TryHarness([NO_VRR])
        rc, out = h.run(_args(range=None, hdmi_vrr=(48, 60)))      # panel has no HDMI VSDB
        self.assertEqual(rc, 1)
        self.assertEqual(h.steps(), [])
        self.assertIn("not patched", out)


class TestRestore(unittest.TestCase):
    def test_child_argv_gets_one_absolute_backup(self):
        f = cli._argv_with_backup
        self.assertEqual(f(["override", "restore", "--backup", "b.json", "--elevate"], "C:\\x\\b.json"),
                         ["override", "restore", "--elevate", "--backup", "C:\\x\\b.json"])
        self.assertEqual(f(["override", "restore", "--backup=b.json"], "C:\\x\\b.json"),
                         ["override", "restore", "--backup", "C:\\x\\b.json"])
        self.assertEqual(f(["override", "restore", "--target", "5", "--backup", "5"], "C:\\x\\5"),
                         ["override", "restore", "--target", "5", "--backup", "C:\\x\\5"])

    def test_abbreviated_options_are_rejected(self):
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()):
            cli.build_parser().parse_args(["override", "restore", "--back", "x.json"])

    def _run_restore(self, path, own_dir):
        out = io.StringIO()
        with mock.patch.object(cli, "_need_admin", return_value=None), \
                mock.patch.object(windisplay, "backup_dir", return_value=own_dir), \
                mock.patch.object(windisplay, "restore_from_backup", return_value=("X", "previous override restored")), \
                redirect_stdout(out):
            rc = cli.cmd_override_restore(_args(backup=path), ["override", "restore", "--backup", path])
        return rc, out.getvalue()

    def test_only_files_in_the_backup_folder_are_consumed(self):
        own, other = tempfile.mkdtemp(), tempfile.mkdtemp()
        for d in (own, other):
            with open(os.path.join(d, "b.json"), "w") as f:
                f.write('{"instance_id": "DISPLAY\\\\A\\\\B", "previous_override": null}')
        self._run_restore(os.path.join(other, "b.json"), own)
        self.assertTrue(os.path.exists(os.path.join(other, "b.json")))     # the user's own copy survives
        self._run_restore(os.path.join(own, "b.json"), own)
        self.assertFalse(os.path.exists(os.path.join(own, "b.json")))

    def test_bad_backup_rejected_before_elevation(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "b.json")
        for content in ("5", '["instance_id"]', '{"instance_id": "X"}',
                        '{"instance_id": "DISPLAY\\\\A\\\\B", "previous_override": "00"}'):
            with open(p, "w") as f:
                f.write(content)
            with mock.patch.object(cli, "_need_admin", side_effect=AssertionError("must not elevate")):
                with self.assertRaises(SystemExit):
                    cli.cmd_override_restore(_args(backup=p), ["override", "restore", "--backup", p])


class FakeIGCL:
    """In-memory stand-in for the Intel driver's 3D settings (flip mode, low latency, frame limit)."""
    FLIP, LL = 9, 16

    def __init__(self, n=1, ll=True, limiter=True, strict_apps=False):
        self.devices = list(range(n))
        self.device_luids = [(0, d) for d in range(n)]
        self.ll, self.limiter = ll, limiter
        self.strict_apps = strict_apps   # like the real driver: per-app reads fail until something is written
        self.unsupported_on = set()      # adapters whose capability query returns nothing
        self.state = {}       # (device, app, key) -> value

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _get(self, d, app, key, default):
        return self.state.get((d, app, key), default)

    def supported_3d_features(self, device=0):
        if device in self.unsupported_on:
            return {}
        sup = {9: {"supported_mask": 0x2D}}
        if self.ll:
            sup[16] = {"supported_mask": 3}
        if self.limiter:
            sup[2] = {"range": (30, 300)}
        return sup

    def get_3d_enum(self, feature, device=0):
        return {"result": "SUCCESS", "value": self._get(device, None, feature, 1 if feature == 9 else 0)}

    def get_3d_enum_app(self, feature, app, device=0):
        if self.strict_apps and (device, app, feature) not in self.state:
            return {"result": "0x40000014", "value": 0}
        return {"result": "SUCCESS", "value": self._get(device, app, feature, 1 if feature == 9 else 0)}

    def set_3d_enum(self, feature, value, device=None):
        for d in (self.devices if device is None else [device]):
            self.state[(d, None, feature)] = value
        return "SUCCESS"

    def set_3d_enum_app(self, feature, value, app, device=None):
        for d in (self.devices if device is None else [device]):
            self.state[(d, app, feature)] = value
        return "SUCCESS"

    def get_frame_limit(self, app=None, device=0):
        if app and self.strict_apps and (device, app, "fl") not in self.state:
            return {"result": "0x40000014", "enabled": False, "fps": 0}
        en, fps = self._get(device, app, "fl", (False, 60))
        return {"result": "SUCCESS", "enabled": en, "fps": fps}

    def set_frame_limit(self, fps, app=None, stored_value=None, device=None):
        for d in (self.devices if device is None else [device]):
            self.state[(d, app, "fl")] = (fps is not None, fps if fps is not None else (stored_value or 0))
        return "SUCCESS"


class TestTune(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "tune-previous.json")

    def tune(self, g, profile, **kw):
        from vrrforge import igcl
        args = types.SimpleNamespace(profile=profile, fps=kw.get("fps"), app=kw.get("app"),
                                     all_apps=kw.get("all_apps", False))
        out = io.StringIO()
        with mock.patch.object(igcl, "IGCL", return_value=g), \
                mock.patch.object(cli, "_tune_state_path", return_value=self.path), \
                mock.patch.object(cli, "_refresh_divisors", return_value=(120.0, [120, 60, 40, 30])), \
                redirect_stdout(out):
            rc = cli.cmd_tune(args, [])
        return rc, out.getvalue()

    def test_two_profiles_then_restore_returns_to_the_original(self):
        g = FakeIGCL(n=2)
        g.set_3d_enum(9, 4, device=1)                       # adapter 1 starts on VSYNC_ON
        before = dict(g.state)
        self.tune(g, "responsive")
        self.tune(g, "tearfree")
        rc, _ = self.tune(g, "restore")
        self.assertEqual(rc, 0)
        self.assertEqual(g.get_3d_enum(9, 0)["value"], 1)
        self.assertEqual(g.get_3d_enum(9, 1)["value"], 4)   # per-adapter state, not adapter 0's
        self.assertEqual(g.get_3d_enum(16, 0)["value"], 0)
        self.assertFalse(os.path.exists(self.path))         # baseline consumed
        self.assertEqual(before[(1, None, 9)], g.state[(1, None, 9)])

    def test_unsupported_features_do_not_block_consuming_the_baseline(self):
        g = FakeIGCL(ll=False, limiter=False)
        self.tune(g, "responsive")
        self.assertEqual(self.tune(g, "restore")[0], 0)
        self.assertFalse(os.path.exists(self.path))

    def test_old_flat_baseline_is_applied_to_every_adapter(self):
        import json
        g = FakeIGCL(n=2)
        g.set_3d_enum(9, 8)
        with open(self.path, "w") as f:
            json.dump({"flip": {"value": 1}, "low_latency": {"value": 0},
                       "frame_limit": {"enabled": False, "fps": 60}}, f)
        self.assertEqual(self.tune(g, "restore")[0], 0)
        self.assertEqual([g.get_3d_enum(9, d)["value"] for d in (0, 1)], [1, 1])

    def test_adapter_count_mismatch_keeps_the_baseline(self):
        g1 = FakeIGCL(n=1)
        self.tune(g1, "responsive")
        g2 = FakeIGCL(n=2)
        rc, out = self.tune(g2, "restore")
        self.assertEqual(rc, 1)
        self.assertTrue(os.path.exists(self.path))

    def test_per_app_profile_is_undone_exactly_including_a_user_cap(self):
        g = FakeIGCL()
        g.set_frame_limit(60, "game.exe")                   # the user's own cap
        self.tune(g, "paced", app="game.exe", fps=40)
        self.assertEqual(g.get_frame_limit("game.exe")["fps"], 40)
        rc, out = self.tune(g, "restore", app="game.exe")
        self.assertEqual(rc, 0)
        self.assertEqual(g.get_frame_limit("game.exe"), {"result": "SUCCESS", "enabled": True, "fps": 60})
        self.assertEqual(g.get_3d_enum_app(9, "game.exe")["value"], 1)
        self.assertEqual(self.tune(g, "restore", app="game.exe")[0], 1)      # nothing left to undo

    def test_per_app_undo_for_an_app_without_previous_settings(self):
        g = FakeIGCL(strict_apps=True)
        self.tune(g, "paced", app="game.exe", fps=40)
        rc, out = self.tune(g, "restore", app="game.exe")
        self.assertEqual(rc, 0)
        self.assertIn("had no per-app Intel settings before", out)
        self.assertEqual(g.get_3d_enum_app(9, "game.exe")["value"], 1)        # APPLICATION_DEFAULT, not 0
        self.assertEqual(g.get_3d_enum_app(16, "game.exe")["value"], 0)
        self.assertFalse(g.get_frame_limit("game.exe")["enabled"])
        self.assertFalse(os.path.exists(self.path))

    def test_legacy_flat_file_keeps_new_per_app_baselines(self):
        import json
        g = FakeIGCL()
        with open(self.path, "w") as f:
            json.dump({"flip": {"value": 1}, "low_latency": {"value": 0},
                       "frame_limit": {"enabled": False, "fps": 60}}, f)
        self.tune(g, "paced", app="game.exe", fps=40)
        with open(self.path) as f:
            saved = json.load(f)
        self.assertIn("game.exe", saved["apps"])
        self.assertIsNotNone(saved["flat"])
        self.assertEqual(self.tune(g, "restore", app="game.exe")[0], 0)
        self.assertEqual(self.tune(g, "restore")[0], 0)
        self.assertFalse(os.path.exists(self.path))

    def test_adapter_losing_support_keeps_the_baseline(self):
        g = FakeIGCL(n=2)
        self.tune(g, "responsive")
        g.unsupported_on = {1}
        rc, out = self.tune(g, "restore")
        self.assertEqual(rc, 1)
        self.assertIn("NO LONGER SUPPORTED", out)
        self.assertTrue(os.path.exists(self.path))

    def test_damaged_state_file_gives_a_clear_message(self):
        with open(self.path, "w") as f:
            f.write("{trunc")
        with self.assertRaises(SystemExit) as cm:
            self.tune(FakeIGCL(), "responsive")
        self.assertIn("damaged", str(cm.exception))

    def test_default_leaves_a_frame_cap_alone(self):
        g = FakeIGCL()
        g.set_frame_limit(60)
        self.tune(g, "default")
        self.assertEqual(g.get_frame_limit()["enabled"], True)

    def test_disabling_the_cap_keeps_the_remembered_fps(self):
        g = FakeIGCL()
        self.tune(g, "responsive", fps=0)
        self.assertEqual(g.get_frame_limit(), {"result": "SUCCESS", "enabled": False, "fps": 60})


class TestSelectors(unittest.TestCase):
    INSTS = ["DISPLAY\\AUS27D0\\4&x&0&UID4165", "DISPLAY\\SAM0B63\\4&x&0&UID4165", "DISPLAY\\LEN1\\4&x&0&UID9"]

    def _resolve(self, allow_all=False, overrides=(), **kw):
        with mock.patch.object(windisplay, "query_paths", return_value=[]), \
                mock.patch.object(windisplay, "all_display_instances",
                                  side_effect=lambda m=None: [i for i in self.INSTS if not m or f"\\{m}\\" in i]), \
                mock.patch.object(windisplay, "has_override", side_effect=lambda i: i in overrides):
            return cli._resolve_instances(_args(**kw), allow_all=allow_all)

    def test_inactive_target_never_fans_out(self):
        with self.assertRaises(SystemExit):
            self._resolve(target=4165)
        self.assertEqual(self._resolve(target=9), [self.INSTS[2]])

    def test_remove_narrows_to_instances_with_overrides(self):
        self.assertEqual(self._resolve(allow_all=True, overrides=[self.INSTS[1]], target=4165), [self.INSTS[1]])
        with self.assertRaises(SystemExit):
            self._resolve(allow_all=True, overrides=self.INSTS[:2], target=4165)

    def test_empty_selector_is_an_error(self):
        with self.assertRaises(SystemExit):
            self._resolve(target=None)
        with self.assertRaises(SystemExit):
            self._resolve(target=None, model="NOPE")


class TestEdidRefusals(unittest.TestCase):
    def test_range_insert_refused_with_displayid_extension(self):
        from vrrforge.edid import fix_checksum
        did = bytearray(128)
        did[0] = 0x70
        base = bytearray(PANEL[:128])
        base[126] = 2
        src = bytes(fix_checksum(base)) + PANEL[128:256] + bytes(fix_checksum(did))
        with self.assertRaises(ValueError):
            patch_edid(src, range_limits=(48, 60))
        self.assertEqual(EDID(patch_edid(PANEL, range_limits=(48, 60))).range_limits.v_max, 60)

    def test_malformed_hf_scdb_is_not_edited(self):
        from tests_helpers import cta, with_exts
        src = with_exts(ASUS, [cta([bytes.fromhex("67030c001000003c"), bytes.fromhex("e179")])])
        with self.assertRaises(ValueError):
            patch_edid(src, hdmi_vrr=(48, 120))



class TestReleaseGateRound4(unittest.TestCase):
    """Regressions for the final release gate (anonymization, legacy backups, partial overrides)."""

    def test_probe_json_has_no_device_tree_hash(self):
        import json
        from vrrforge import diagnose
        inst = "DISPLAY\\AUS27D0\\4&deadbeef&0&UID4165"
        dev = "\\\\?\\DISPLAY#AUS27D0#4&deadbeef&0&UID4165#{e6f07b5f-ee97-4a90-b076-33f57bf4eaa7}"
        facts = {"system": {"os": "x", "admin": False}, "intel_globals": {}, "igcl_error": None,
                 "intel_unused_outputs": [],
                 "displays": [{"path": {"target_id": 4165, "adapter_luid": [0, 1],
                                        "output_technology": "DisplayPort (external)", "friendly_name": "VY279HGR",
                                        "device_path": dev, "instance_id": inst, "refresh_hz": 120.0,
                                        "active_mode": {"active": "1920x1080"}, "color": {"bpc": 8}},
                               "intel": {}, "edid_raw": _with_serial(ASUS).hex(), "override_raw": None}]}
        for raw, expect_hash in ((False, False), (True, True)):
            out = io.StringIO()
            with mock.patch.object(diagnose, "collect", return_value=facts), redirect_stdout(out):
                cli.cmd_probe(types.SimpleNamespace(json=True, save=None, raw=raw), [])
            text = out.getvalue()
            self.assertEqual("deadbeef" in text, expect_hash)
            self.assertEqual("SERIAL12345" in bytes.fromhex(json.loads(text)["facts"]["displays"][0]["edid_raw"])
                             .decode("latin-1"), raw)
            if not raw:
                self.assertIn("...&UID4165", text)

    def test_legacy_backup_without_edid_header_is_refused(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "b.json")
        with open(p, "w") as f:
            f.write('{"instance_id": "DISPLAY\\\\A\\\\B", "previous_override": "%s"}' % ASUS[128:256].hex())
        with self.assertRaises(ValueError):
            windisplay.read_backup(p)
        with open(p, "w") as f:
            f.write('{"instance_id": "DISPLAY\\\\A\\\\B", "previous_override_blocks": {"1": "%s"}}'
                    % ASUS[128:256].hex())
        self.assertEqual(windisplay._backup_blocks(windisplay.read_backup(p)), {1: ASUS[128:256]})

    def test_effective_edid_substitutes_blocks_into_the_monitor_edid(self):
        new0 = bytearray(ASUS[:128])
        new0[0x52] ^= 0x01
        from vrrforge.edid import fix_checksum
        new0 = bytes(fix_checksum(new0))
        with mock.patch.object(windisplay, "registry_edid", return_value=ASUS), \
                mock.patch.object(windisplay, "registry_override_blocks", return_value={0: new0}):
            eff = windisplay.effective_edid("DISPLAY\\A\\B")
        self.assertEqual(eff, new0 + ASUS[128:256])                       # CTA block kept
        with mock.patch.object(windisplay, "registry_edid", return_value=ASUS), \
                mock.patch.object(windisplay, "registry_override_blocks", return_value={1: ASUS[128:256]}):
            self.assertEqual(windisplay.effective_edid("DISPLAY\\A\\B"), ASUS)

    def test_latest_backup_uses_timestamps_not_case(self):
        d = tempfile.mkdtemp()
        for name in ("display_aus27d0_x-20261101-120000.json", "DISPLAY_AUS27D0_x-20261215-010203-000001.json",
                     "DISPLAY_AUS27D0_x-20261215-010203.json"):
            open(os.path.join(d, name), "w").close()
        with mock.patch.object(windisplay, "backup_dir", return_value=d):
            got = windisplay.latest_backup("DISPLAY\\AUS27D0\\x")
        self.assertTrue(got.endswith("20261215-010203-000001.json"))

    def test_override_try_rejects_other_selectors(self):
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", io.StringIO()):
            cli.build_parser().parse_args(["override", "try", "--target", "1", "--model", "X", "--range", "40-60"])
        a = cli.build_parser().parse_args(["override", "try", "--target", "1", "--range", "40-60"])
        self.assertEqual((a.vendor, a.model, a.instance), ("8086", None, None))


def _with_serial(edid: bytes) -> bytes:
    """Copy of an EDID with a fake serial number in bytes 12-15 and in a 0xFF descriptor."""
    from vrrforge.edid import fix_checksum
    b = bytearray(edid[:128])
    b[12:16] = b"\x12\x34\x56\x78"
    for k in range(4):
        o = 54 + 18 * k
        if b[o] == 0 and b[o + 1] == 0 and b[o + 3] == 0xFF:
            b[o + 5:o + 18] = b"SERIAL12345\n "
    return bytes(fix_checksum(b)) + edid[128:]


class TestPublishCheckNotes(unittest.TestCase):
    def test_anonymized_keeps_checksum_validity(self):
        good = _with_serial(ASUS)
        bad = bytearray(good)
        bad[127] ^= 0xFF
        from vrrforge.edid import checksum_ok
        self.assertTrue(checksum_ok(EDID(good).anonymized()[:128]))
        self.assertFalse(checksum_ok(EDID(bytes(bad)).anonymized()[:128]))
        self.assertNotIn(b"SERIAL12345", EDID(good).anonymized())

    def test_remove_refusal_returns_1_and_does_not_restart(self):
        d = tempfile.mkdtemp()
        out = io.StringIO()
        with mock.patch.object(cli, "_need_admin", return_value=None), \
                mock.patch.object(cli, "_resolve_instances", return_value=["DISPLAY\\X\\UID5"]), \
                mock.patch.object(windisplay, "has_override", return_value=True), \
                mock.patch.object(windisplay, "backup_dir", return_value=d), \
                mock.patch.object(windisplay, "registry_edid", return_value=ASUS), \
                mock.patch.object(windisplay, "registry_override", return_value=None), \
                mock.patch.object(windisplay, "registry_override_blocks", return_value={1: b"x" * 72}), \
                mock.patch.object(windisplay, "remove_edid_override", side_effect=AssertionError("must not remove")), \
                mock.patch.object(cli, "_restart", side_effect=AssertionError("must not restart")), \
                redirect_stdout(out):
            rc = cli.cmd_override_remove(_args(restart=True), [])
        self.assertEqual(rc, 1)
        self.assertIn("NOT removed", out.getvalue())
        self.assertEqual(os.listdir(d), [])

    def test_apply_reports_unbackupable_state_per_instance(self):
        d = tempfile.mkdtemp()
        out = io.StringIO()
        with mock.patch.object(cli, "_need_admin", return_value=None), \
                mock.patch.object(cli, "_resolve_instances", return_value=["DISPLAY\\X\\UID5"]), \
                mock.patch.object(cli, "_base_for_patch", return_value=PANEL), \
                mock.patch.object(windisplay, "backup_dir", return_value=d), \
                mock.patch.object(windisplay, "registry_edid", return_value=PANEL), \
                mock.patch.object(windisplay, "registry_override", return_value=None), \
                mock.patch.object(windisplay, "registry_override_blocks", return_value={0: b"x" * 256}), \
                mock.patch.object(windisplay, "_write_override_blocks", side_effect=AssertionError("must not write")), \
                redirect_stdout(out):
            rc = cli.cmd_override_apply(_args(range=(40, 60)), [])
        self.assertEqual(rc, 1)
        self.assertIn("cannot be backed up exactly", out.getvalue())
        self.assertEqual(os.listdir(d), [])

    def test_try_needs_something_to_try(self):
        out = io.StringIO()
        with mock.patch.object(cli, "_need_admin", side_effect=AssertionError("must not elevate")), \
                redirect_stdout(out):
            self.assertEqual(cli.cmd_override_try(_args(range=None), []), 2)

    def test_legacy_flattened_override_with_a_gap_is_refused(self):
        dd = tempfile.mkdtemp()
        p = os.path.join(dd, "b.json")
        three = bytearray(ASUS[:128])
        three[126] = 2                                   # block 0 declares two extensions ...
        from vrrforge.edid import fix_checksum
        blob = bytes(fix_checksum(three)) + ASUS[128:256]  # ... but only one was stored (a {0,2} override)
        with open(p, "w") as f:
            f.write('{"instance_id": "DISPLAY\\\\A\\\\B", "previous_override": "%s"}' % blob.hex())
        with self.assertRaises(ValueError):
            windisplay.read_backup(p)
        with open(p, "w") as f:                          # block 0 alone stays restorable
            f.write('{"instance_id": "DISPLAY\\\\A\\\\B", "previous_override": "%s"}' % ASUS[:128].hex())
        self.assertEqual(sorted(windisplay._backup_blocks(windisplay.read_backup(p))), [0])

    def test_effective_edid_append_and_trim(self):
        from vrrforge.edid import fix_checksum
        two = bytearray(ASUS[:128])
        two[126] = 2
        two = bytes(fix_checksum(two))
        with mock.patch.object(windisplay, "registry_edid", return_value=ASUS), \
                mock.patch.object(windisplay, "registry_override_blocks",
                                  return_value={0: two, 2: ASUS[128:256]}):
            self.assertEqual(len(windisplay.effective_edid("DISPLAY\\A\\B")), 384)     # appended
        zero = bytearray(ASUS[:128])
        zero[126] = 0
        zero = bytes(fix_checksum(zero))
        with mock.patch.object(windisplay, "registry_edid", return_value=ASUS), \
                mock.patch.object(windisplay, "registry_override_blocks", return_value={0: zero}):
            self.assertEqual(windisplay.effective_edid("DISPLAY\\A\\B"), zero)          # trimmed

    def test_corrupt_edid_does_not_crash_the_diagnosis(self):
        from vrrforge.diagnose import analyze
        facts = {"displays": [{"path": {"target_id": 1, "adapter_luid": [0, 1], "output_technology": "HDMI",
                                         "friendly_name": "X", "device_path": "", "instance_id": None,
                                         "refresh_hz": 60.0, "active_mode": {}, "color": {}},
                                "intel": {}, "edid_raw": "00" * 128, "override_raw": None}],
                 "intel_unused_outputs": []}
        (r,) = analyze(facts)
        self.assertIn("could not be parsed", next(v for v in r.verdicts if v.feature == "HDR").reason)


if __name__ == "__main__":
    unittest.main()
