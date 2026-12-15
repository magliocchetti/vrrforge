"""Verdict logic on synthetic facts (no hardware needed)."""
import copy
import os
import unittest

from vrrforge.diagnose import analyze

FX = os.path.join(os.path.dirname(__file__), "fixtures")


def _hex(name):
    with open(os.path.join(FX, name), "rb") as f:
        return f.read().hex()


def _display(target, tech, edid, intel, color=None, refresh=60.0, mode="1920x1080", clk=148.5):
    return {"path": {"target_id": target, "adapter_luid": [0, 1], "output_technology": tech, "friendly_name": "X",
                     "device_path": "", "instance_id": None, "refresh_hz": refresh,
                     "active_mode": {"active": mode, "pixel_clock_mhz": clk, "vsync_hz": refresh},
                     "color": color if color is not None else {"hdr_supported": False, "bpc": 8}},
            "intel": intel, "edid_raw": edid, "override_raw": None}


def _verdict(rep, feature):
    return next(v for v in rep.verdicts if v.feature == feature)


MST = {"type": "DisplayPort", "mux": "TYPE_C", "pcon_output": "HDMI", "features_supported": ["DSC"],
       "features_enabled": ["DSC"], "adapter_luid": [0, 1], "settings": {"quantization_range": "FULL"},
       "dpcd_raw": {"0x500": "90 cc 24", "0x0": "12 14 c2"},
       "dpcd": {"mst_capable": True, "msa_timing_par_ignored": False, "downstream_port_present": True,
                "branch": {"vendor": "Synaptics", "device_id": "SYNAS"}}}


class TestVerdicts(unittest.TestCase):
    def setUp(self):
        self.asus, self.panel = _hex("vy279hgr_mst_hub.bin"), _hex("lenovo_yoga_slim7_14ill10_panel.bin")

    def run_one(self, *displays):
        return analyze({"displays": list(displays), "intel_unused_outputs": []})

    def test_reference_hub_setup(self):
        a, b = self.run_one(_display(0x1045, "DisplayPort (external)", self.asus, copy.deepcopy(MST), refresh=119.98,
                                     clk=285.5),
                            _display(0x2145, "DisplayPort (external)", self.asus, copy.deepcopy(MST), refresh=119.98,
                                     clk=285.5))
        v = _verdict(a, "VRR")
        self.assertEqual(v.status, "no")
        self.assertIn("2 streams behind the same MST hub", v.reason)
        self.assertIn("hub/adapter reports MSA_TIMING_PAR_IGNORED=0", v.reason)
        self.assertEqual(_verdict(a, "HDR").status, "no")
        self.assertEqual(_verdict(a, "Bit depth").status, "no")
        self.assertIn("hub's link", _verdict(b, "Link").reason)

    def test_identical_hubs_on_different_ports_are_not_grouped(self):     # F9
        a, _ = self.run_one(_display(0x1045, "DisplayPort (external)", self.asus, copy.deepcopy(MST)),
                            _display(0x1046, "DisplayPort (external)", self.asus, copy.deepcopy(MST)))
        self.assertNotIn("streams behind the same MST hub", _verdict(a, "VRR").reason)
        self.assertNotIn("hub's link", _verdict(a, "Link").reason)        # F10

    def test_no_intel_data_is_unknown_not_no(self):                       # F2
        (r,) = self.run_one(_display(7, "DisplayPort (external)", self.asus, {}))
        v = _verdict(r, "VRR")
        self.assertEqual(v.status, "maybe")
        self.assertFalse(any("tune" in a for a in v.actions))

    def test_direct_dp_monitor_is_not_blamed_on_a_hub(self):              # F8
        intel = {"type": "DisplayPort", "mux": "NATIVE", "pcon_output": "INVALID", "features_supported": [],
                 "features_enabled": [], "dpcd": {"msa_timing_par_ignored": False, "mst_capable": False}}
        (r,) = self.run_one(_display(9, "DisplayPort (external)", self.asus, intel))
        self.assertIn("monitor/panel itself", _verdict(r, "VRR").reason)

    def test_hdr_verdict_follows_edid_when_windows_is_silent(self):       # F1 (diagnose) / F2 (windisplay)
        intel = {"type": "DisplayPort", "mux": "NATIVE", "pcon_output": "DisplayPort", "features_supported": [],
                 "features_enabled": [], "dpcd": {"msa_timing_par_ignored": True}}
        (r,) = self.run_one(_display(5, "INTERNAL", self.panel, intel, color={"bpc": 10}, mode="1920x1200"))
        v = _verdict(r, "HDR")
        self.assertEqual(v.status, "maybe")
        self.assertIn("EDID declares HDR", v.reason)
        (r,) = self.run_one(_display(5, "INTERNAL", self.panel, intel, color={"bpc": 10, "hdr_supported": False}))
        self.assertEqual(_verdict(r, "HDR").status, "maybe")
        (r,) = self.run_one(_display(5, "INTERNAL", self.panel, intel, color={"bpc": 10, "hdr_supported": True}))
        self.assertEqual(_verdict(r, "HDR").status, "yes")

    def test_suggested_range_tracks_real_refresh(self):                   # F5
        intel = {"type": "DisplayPort", "mux": "NATIVE", "pcon_output": "DisplayPort", "features_supported": [],
                 "features_enabled": [], "dpcd": {"msa_timing_par_ignored": True}}
        (r,) = self.run_one(_display(5, "INTERNAL", self.panel, intel, refresh=144.0, mode="1920x1200"))
        v = _verdict(r, "VRR")
        self.assertEqual(v.status, "experimental")
        self.assertIn("--range 72-144", v.actions[0])
        self.assertNotIn("--restart", v.actions[0].split("Revert")[0])
        (r,) = self.run_one(_display(5, "INTERNAL", self.panel, intel, refresh=60.0, mode="1920x1200"))
        self.assertIn("--range 40-60", _verdict(r, "VRR").actions[0])

    def test_bit_depth_unknown_and_dp(self):                              # F11
        (r,) = self.run_one(_display(7, "DisplayPort (external)", self.asus, copy.deepcopy(MST), color={}))
        v = _verdict(r, "Bit depth")
        self.assertEqual(v.status, "no")                 # capability: HDMI sink without Deep Color
        self.assertIn("unknown", v.reason)
        dp = {"type": "DisplayPort", "mux": "NATIVE", "pcon_output": "INVALID", "features_supported": [],
              "features_enabled": [], "dpcd": {"msa_timing_par_ignored": True}}
        (r,) = self.run_one(_display(9, "DisplayPort (external)", self.asus, dp))
        self.assertNotEqual(_verdict(r, "Bit depth").status, "no")   # HDMI VSDB must not decide a DP link


if __name__ == "__main__":
    unittest.main()
