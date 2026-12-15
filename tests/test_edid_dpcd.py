import json
import os
import unittest

from vrrforge.dpcd import decode
from vrrforge.edid import EDID, OUI_AMD, OUI_HDMI_FORUM, checksum_ok, patch_edid

FX = os.path.join(os.path.dirname(__file__), "fixtures")


def fx(name: str) -> bytes:
    with open(os.path.join(FX, name), "rb") as f:
        return f.read()


AMD_BLOCK_IN_PUBLIC_DUMPS = bytes.fromhex("681a0000010130 78f0".replace(" ", ""))


class TestVY279HGR(unittest.TestCase):
    def setUp(self):
        self.raw = fx("vy279hgr_mst_hub.bin")
        self.e = EDID(self.raw)

    def test_identity(self):
        self.assertEqual(self.e.pnp_id, "AUS27D0")
        self.assertEqual(self.e.name, "VY279HGR")
        self.assertEqual(self.e.version, "1.3")
        self.assertTrue(all(checksum_ok(b) for b in [self.e.base, *self.e.extensions]))

    def test_capabilities_as_seen_through_hub(self):
        rl = self.e.range_limits
        self.assertEqual((rl.v_min, rl.v_max, rl.max_pixel_clock_mhz), (48, 120, 300))
        self.assertIsNone(self.e.amd_freesync)
        self.assertIsNone(self.e.hdmi_forum)
        self.assertIsNone(self.e.hdr_static)
        hv = self.e.hdmi_vsdb
        self.assertEqual(hv["max_tmds_mhz"], 300)
        self.assertFalse(hv["dc_30bit"])
        best = max(self.e.all_dtds(), key=lambda t: t.refresh_hz)
        self.assertAlmostEqual(best.refresh_hz, 119.982, places=2)
        self.assertIn((63, True), self.e.vics())

    def test_patch_adds_blocks_and_keeps_everything_else(self):
        out = EDID(patch_edid(self.raw, freesync=(48, 120), hdmi_vrr=(48, 120)))
        self.assertTrue(all(checksum_ok(b) for b in [out.base, *out.extensions]))
        self.assertEqual((out.amd_freesync["min_hz"], out.amd_freesync["max_hz"]), (48, 120))
        hf = out.hdmi_forum
        self.assertEqual((hf["vrr_min_hz"], hf["vrr_max_hz"]), (48, 120))
        self.assertFalse(hf["scdc_present"])
        self.assertEqual([t.to_dict() for t in out.all_dtds()], [t.to_dict() for t in self.e.all_dtds()])
        self.assertEqual(out.vics(), self.e.vics())
        self.assertEqual(out.base, self.e.base)
        names = [db.name for c in out.cta_blocks() for db in c.data_blocks]
        # HF-VSDB must directly follow the HDMI 1.x VSDB
        self.assertEqual(names.index("HDMI Forum VSDB (HF-VSDB)"), names.index("HDMI VSDB (HDMI 1.x)") + 1)

    def test_patch_is_idempotent(self):
        once = patch_edid(self.raw, freesync=(48, 120), hdmi_vrr=(48, 120))
        twice = patch_edid(once, freesync=(48, 120), hdmi_vrr=(48, 120))
        self.assertEqual(once, twice)
        ouis = [db.oui for c in EDID(twice).cta_blocks() for db in c.data_blocks]
        self.assertEqual(ouis.count(OUI_AMD), 1)
        self.assertEqual(ouis.count(OUI_HDMI_FORUM), 1)

    def test_hdmi_vrr_10bit_max(self):
        out = EDID(patch_edid(self.raw, hdmi_vrr=(40, 300)))
        self.assertEqual((out.hdmi_forum["vrr_min_hz"], out.hdmi_forum["vrr_max_hz"]), (40, 300))

    def test_invalid_ranges(self):
        with self.assertRaises(ValueError):
            patch_edid(self.raw, hdmi_vrr=(64, 120))   # VRRmin is 6 bits
        with self.assertRaises(ValueError):
            patch_edid(self.raw, freesync=(120, 48))

    def test_freesync_on_variant_matches_public_dumps(self):
        """Public linuxhw dumps of this model carry `68 1a 00 00 01 01 30 78 f0` right after the VCDB."""
        out = EDID(patch_edid(self.raw, freesync=(48, 120)))
        self.assertEqual(out.amd_freesync["raw"].replace(" ", "")[:16], AMD_BLOCK_IN_PUBLIC_DUMPS.hex()[:16])

    def test_range_limits_patch(self):
        out = EDID(patch_edid(self.raw, range_limits=(40, 120)))
        self.assertEqual(out.range_limits.v_min, 40)
        self.assertTrue(checksum_ok(out.base))

    def test_anonymized(self):
        self.assertEqual(self.e.serial_text, "0000000000")


class TestLaptopPanel(unittest.TestCase):
    def test_hdr_panel(self):
        e = EDID(fx("lenovo_yoga_slim7_14ill10_panel.bin"))
        hdr = e.hdr_static
        self.assertTrue(hdr["eotf_pq_st2084"])
        self.assertGreater(hdr["max_luminance_cd_m2"], 600)
        self.assertTrue(e.colorimetry["BT2020RGB"])
        self.assertEqual(e.bpc_from_base, 10)
        self.assertIsNone(e.range_limits)


class TestDPCD(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(FX, "dpcd_snapshots.json")) as f:
            raw = json.load(f)
        self.snaps = {k: {int(a, 16): bytes.fromhex(v) for a, v in s.items()} for k, s in raw.items()}

    def test_synaptics_hub(self):
        d = decode(self.snaps["synaptics_mst_hub"])
        self.assertFalse(d["msa_timing_par_ignored"])
        self.assertTrue(d["mst_capable"])
        self.assertTrue(d["dsc_decompression"])
        self.assertEqual(d["branch"]["oui"], "90-CC-24")
        self.assertEqual(d["downstream_port_count"], 2)
        self.assertEqual(len(d["downstream_ports"]), 2)
        self.assertEqual(d["max_link_rate"], "HBR3 8.1")

    def test_internal_panel(self):
        d = decode(self.snaps["internal_edp_panel"])
        self.assertTrue(d["msa_timing_par_ignored"])
        self.assertFalse(d["mst_capable"])
        self.assertEqual(d["downstream_ports"], [])


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------------------------------------- review regressions
def _cta(blocks: list[bytes], dtds: list[bytes] = (), rev: int = 3) -> bytes:
    from vrrforge.edid import fix_checksum
    b = bytearray(128)
    b[0], b[1], b[3] = 0x02, rev, 0x00
    i = 4
    for raw in blocks:
        b[i:i + len(raw)] = raw
        i += len(raw)
    b[2] = i
    for d in dtds:
        b[i:i + 18] = d
        i += 18
    return bytes(fix_checksum(b))


def _with_exts(base: bytes, exts: list[bytes], count: int | None = None) -> bytes:
    from vrrforge.edid import fix_checksum
    b = bytearray(base[:128])
    b[126] = len(exts) if count is None else count
    return bytes(fix_checksum(b)) + b"".join(exts)


HDMI_VSDB = bytes.fromhex("67030c001000003c")
HF_FULL = bytes.fromhex("6cd85dc4017880336000000080")   # 600 MHz, SCDC, FRL 3, QMS... + DSC byte
VIDEO = bytes.fromhex("4110")


class TestReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.raw = fx("vy279hgr_mst_hub.bin")
        self.panel = fx("lenovo_yoga_slim7_14ill10_panel.bin")

    def test_hf_flag_map_allm_fva_qms(self):            # EDID-1
        hf = bytes.fromhex("6ad85dc40100000046" "3078")  # x[4]=0x46: QMS, FVA, ALLM
        e = EDID(_with_exts(self.raw, [_cta([HDMI_VSDB, hf])]))
        f = e.hdmi_forum
        self.assertTrue(f["allm"] and f["fast_vactive"] and f["qms"])
        self.assertFalse(f["cinema_vrr"] or f["neg_mvrr"] or f["m_delta"])
        self.assertEqual((f["vrr_min_hz"], f["vrr_max_hz"]), (48, 120))

    def test_builder_sets_allm_bit1(self):
        from vrrforge.edid import make_hdmi_forum_vrr_block
        self.assertEqual(make_hdmi_forum_vrr_block(48, 120, allm=True).payload[7], 0x02)

    def test_existing_hf_block_is_edited_in_place(self):  # EDID-2
        src = _with_exts(self.raw, [_cta([VIDEO, HDMI_VSDB, HF_FULL])])
        before = EDID(src).hdmi_forum
        after = EDID(patch_edid(src, hdmi_vrr=(48, 120))).hdmi_forum
        self.assertEqual((after["vrr_min_hz"], after["vrr_max_hz"]), (48, 120))
        for k in ("max_tmds_mhz", "scdc_present", "max_frl_rate", "dsc_1p2", "allm"):
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(before["max_tmds_mhz"], 600)

    def test_all_cta_blocks_processed(self):             # EDID-3
        amd_old = bytes.fromhex("681a00000101304b00")
        src = _with_exts(self.raw, [_cta([VIDEO, HDMI_VSDB]), _cta([amd_old, HF_FULL])])
        out = EDID(patch_edid(src, freesync=(48, 120), hdmi_vrr=(48, 120)))
        blocks = [db for c in out.cta_blocks() for db in c.data_blocks]
        self.assertEqual(sum(db.oui == OUI_AMD for db in blocks), 1)
        self.assertEqual(sum(db.oui == OUI_HDMI_FORUM for db in blocks), 1)
        self.assertEqual(out.amd_freesync["max_hz"], 120)
        self.assertEqual(out.hdmi_forum["max_tmds_mhz"], 600)

    def test_hf_eeodb_extension_count(self):             # EDID-4
        eeodb = bytes.fromhex("e27803")
        amd = bytes.fromhex("681a00000101309000")
        src = _with_exts(self.raw, [_cta([eeodb, HDMI_VSDB]), _cta([amd]), _cta([VIDEO])], count=1)
        e = EDID(src)
        self.assertEqual(len(e.extensions), 3)
        self.assertEqual(e.amd_freesync["max_hz"], 144)
        out = patch_edid(src, range_limits=(40, 120))
        self.assertEqual(len(out), len(src))
        self.assertEqual(out[128:], src[128:])

    def test_unparsed_blocks_carried_through(self):
        src = _with_exts(self.raw, [_cta([HDMI_VSDB])]) + bytes(128)
        self.assertEqual(len(patch_edid(src, freesync=(48, 120))), len(src))

    def test_cta_with_zero_offset_has_no_blocks(self):   # EDID-5
        from vrrforge.edid import CTABlock, fix_checksum
        b = bytearray(128)
        b[0], b[1] = 0x02, 0x03
        c = CTABlock.parse(bytes(fix_checksum(b)))
        self.assertEqual(c.data_blocks, [])
        self.assertGreater(c.free_bytes(), 100)

    def test_block_order_hf_follows_hdmi_vsdb(self):     # EDID-6
        src = _with_exts(self.raw, [_cta([VIDEO, HDMI_VSDB, HF_FULL])])
        names = [db.name for c in EDID(patch_edid(src, freesync=(48, 120))).cta_blocks() for db in c.data_blocks]
        self.assertEqual(names.index("HDMI Forum VSDB (HF-VSDB)"), names.index("HDMI VSDB (HDMI 1.x)") + 1)
        self.assertEqual(names[-1], "AMD FreeSync VSDB")

    def test_ext_tag_names(self):                        # EDID-7
        from vrrforge.edid import EXT_TAG_NAMES
        self.assertEqual((EXT_TAG_NAMES[18], EXT_TAG_NAMES[19], EXT_TAG_NAMES[20]),
                         ("HDMI Audio", "Room Configuration", "Speaker Location"))

    def test_range_insert_only_for_dtd_only_edids(self):  # EDID-8 / EDID-9
        out = EDID(patch_edid(self.panel, range_limits=(48, 60)))
        rl = out.range_limits
        self.assertEqual((rl.v_min, rl.v_max, rl.h_min_khz, rl.h_max_khz, rl.max_pixel_clock_mhz),
                         (48, 60, 74, 75, 160))
        self.assertTrue(out.base[0x18] & 1)
        # an EDID with VICs but no range descriptor must be refused, not given made-up limits
        base = bytearray(self.raw[:128])
        o = next(54 + 18 * k for k in range(4) if base[54 + 18 * k + 3] == 0xFD and base[54 + 18 * k] == 0)
        base[o + 3] = 0x10
        with self.assertRaises(ValueError):
            patch_edid(_with_exts(bytes(base), [self.raw[128:]]), range_limits=(48, 120))

    def test_truncated_vsdb_does_not_crash(self):        # EDID-10
        e = EDID(_with_exts(self.raw, [_cta([bytes([0x60]), HDMI_VSDB])]))
        self.assertIn("Vendor-Specific (truncated, no OUI)", e.summary()["cta_data_blocks"])

    def test_hdmi_vrr_requires_hdmi_vsdb(self):          # EDID-11
        with self.assertRaises(ValueError):
            patch_edid(self.panel, hdmi_vrr=(48, 60))
        with self.assertRaises(ValueError):
            patch_edid(_with_exts(self.raw, [_cta([VIDEO])]), hdmi_vrr=(48, 120))
