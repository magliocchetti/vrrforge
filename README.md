# vrrforge

**Find out exactly why Windows says "Variable refresh rate: Not supported", and unlock everything your display chain can really do.**

`vrrforge` is a zero-dependency Python tool for Windows that reads the *actual* hardware facts the graphics driver uses to decide on VRR, HDR and bit depth — the monitor's EDID, the DisplayPort DPCD registers of every hub/adapter in the path, and the Intel driver's own view via the Intel Graphics Control Library (IGCL) — and turns them into a per-display verdict with the reason and the fix.

It was built while debugging a very common setup: **Intel Lunar Lake laptop (Arc 140V) + cheap "Adaptive-Sync" HDMI monitors + a USB-C dual-HDMI hub.** It should run on any Windows 10/11 PC (the Intel-specific features light up when `ControlLib.dll` is present), but only that reference system has been tested on real hardware - see [Status](#status-what-has-been-verified).

```
== VY279HGR  (target 4165 / 0x1045)  DisplayPort (external)
   path: DisplayPort via TYPE_C -> converted to HDMI [Synaptics (VMM-series MST hub / PCON) 'SYNAS', MST hub]
   mode: 1920x1080 @ 119.982 Hz, 285.5 MHz | 8 bpc RGB SDR
   EDID: AUS27D0 v1.3 | range 48-120 Hz | FreeSync - | HDMI-VRR - | HDR no
   [ NO ] VRR: Display appears to be one of 2 streams behind the same MST hub (Synaptics ... 'SYNAS'). The
          hub/adapter reports MSA_TIMING_PAR_IGNORED=0 (DPCD 0x0007 bit6): it regenerates fixed timing and
          cannot pass variable refresh. ...
          -> For games on a fixed-refresh display: 'vrrforge tune responsive' ...
   [ NO ] HDR: The monitor's EDID has no HDR Static Metadata block (no PQ/HLG EOTF) ...
   [ NO ] Bit depth: Current 8 bpc. HDMI VSDB declares no Deep Color (DC_30bit=0) ... 10-bit at 119.982 Hz
          needs a 357 MHz TMDS clock vs the monitor's 300 MHz limit.
   [ OK ] Refresh rate: Running 119.982 Hz (max advertised for this resolution: 119.982 Hz).
   [ OK ] RGB range: Quantization range: FULL.
   [ ?? ] Link: DSC compression is active: the hub's link cannot carry all its streams uncompressed. ...
```

## Install / run

Requires Windows 10/11 and Python 3.10+. No packages needed.

```powershell
pip install git+https://github.com/magliocchetti/vrrforge   # installs the `vrrforge` command
vrrforge probe                                               # full read-only diagnosis (no admin needed)
```

Or from a clone without installing: `git clone https://github.com/magliocchetti/vrrforge`, `cd vrrforge`, then run every command below as `python -m vrrforge ...` instead of `vrrforge ...`.

## Commands

| Command | What it does | Admin |
|---|---|---|
| `probe [--json] [--save f.json] [--raw]` | Diagnose every active display: path (native / Type-C / MST hub / protocol converter), EDID capabilities, DPCD bits, Intel driver flags, HDR/WCG state, verdicts + fixes. JSON output has the base-block EDID serial numbers and the machine-specific part of device paths blanked unless `--raw` | no |
| `tune status\|responsive\|tearfree\|capped\|paced\|default\|restore [--fps N] [--app game.exe] [--all-apps]` | Best frame delivery when VRR is impossible: Intel Smooth Sync / forced VSync / capped FPS, driver low-latency mode, driver frame limiter (global or per game). `paced` locks a game to an even divisor of the refresh rate (60/40/30 fps on 120 Hz) for VRR-like even frame times; it needs `--app game.exe` (or `--all-apps` for a global cap). The state before vrrforge's first change is saved; `restore` (or `restore --app game.exe`) puts it back. Intel offers no way to delete a per-app profile, so an app that had none ends up with explicit default values (the command says so) | no |
| `intel flipmode [MODE]` | Show / set the global Intel flip mode (`APPLICATION_DEFAULT`, `VSYNC_ON`, `SMOOTH_SYNC`, `CAPPED_FPS`, ...) | no |
| `intel power [DPST\|PSR\|FBC on\|off] [--source AC\|DC] [--target N]` | Show / toggle Intel display power-saving features per power source (e.g. DPST off on AC for a stable picture) | no |
| `intel dpcd [--target N]` | Dump + decode DPCD of DP outputs: branch chip OUI/ID, MST, DSC, `MSA_TIMING_PAR_IGNORED`, Adaptive-Sync SDP, downstream ports | no |
| `intel arcsync [--target N] [--profile P] [--min HZ] [--max HZ]` | Intel Arc Sync (VRR) monitor info / profile | no |
| `intel quant [--target N] [FULL\|LIMITED\|DEFAULT]` | RGB quantization range per display | no |
| `edid decode FILE \| --instance ID` | Decode an EDID (FreeSync VSDB, HDMI Forum VRR, HDR metadata, deep color, range limits, DisplayID Adaptive-Sync...) | no |
| `edid patch IN OUT [--freesync 48-120] [--hdmi-vrr 48-120] [--range 48-120] [--drop-dtds]` | Produce a patched EDID file (checksums fixed; existing blocks edited or replaced, never duplicated) | no |
| `override apply --target N \| --model ID \| --instance ID  [--range ...] [--hdmi-vrr ...] [--freesync ...] [--drop-dtds] [--from-raw] [--restart [--vendor ID]] --elevate` | Write a registry EDID override (same mechanism as CRU), with a backup first. Builds on an existing override unless `--from-raw` | yes (UAC) |
| `override try --target N [--range MIN-MAX] [--hdmi-vrr MIN-MAX] [--freesync MIN-MAX] [--drop-dtds] [--from-raw] [--vendor 8086] --elevate` (at least one of range / hdmi-vrr / freesync) | Apply, restart the Intel driver, and keep the override **only if** the driver then reports VRR; otherwise it reverts, and tells you exactly what is left if the revert itself fails | yes |
| `override restore --target N \| --model ID \| --instance ID \| --backup FILE [--restart] --elevate` | Undo: return to the state recorded in a backup (the previous override, or none) | yes |
| `override remove --target N \| --model ID \| --instance ID \| --all [--restart] --elevate` | Delete overrides (a backup is written first, so `restore` can bring them back). `--all` also deletes overrides made by other tools such as CRU | yes |
| `override list` | Show active overrides | no |
| `selftest --elevate` | Checks that override write / restore / remove work on this PC, using a display that is **not connected** (no visible effect, cleans up after itself) | yes |
| `restart-driver [--vendor 8086] --elevate` | GPU driver restart in one request (screens blink). If Windows asks for a reboot instead, it reports that | yes |

## How VRR is decided on Intel graphics (what the tool checks)

Intel GPUs do VRR in exactly two ways:

1. **DisplayPort / eDP VESA Adaptive-Sync** — the sink must set `MSA_TIMING_PAR_IGNORED` (DPCD `0x0007` bit 6) and publish a refresh range in its EDID. **Every** DP hub or adapter in between is the "sink" the GPU talks to: if it doesn't set that bit, VRR is impossible no matter what the monitor supports. Intel's Linux driver also refuses VRR on DP branch devices / protocol converters; on Windows, VRR through a converter is documented only for HDMI 2.1 VRR sinks behind the on-board converters of Arc cards.
2. **HDMI 2.1 VRR** — Lunar Lake lists HDMI Adaptive-Sync only for FRL (HDMI 2.1) links; TMDS (HDMI 1.4/2.0) sinks don't qualify.

What Intel never does: **AMD FreeSync-over-HDMI** (the `00-00-1A` vendor block that most cheap "Adaptive-Sync" HDMI-only monitors actually use). Adding a FreeSync range with CRU is an AMD-only trick.

So for an HDMI-only FreeSync monitor on Intel there is **no VRR path at all** — natively, through an adapter, or through a hub. `vrrforge tune` then gives you the best fixed-refresh alternative.

See [docs/findings.md](docs/findings.md) for the full evidence (datasheets, Intel KBs, Linux driver source, EDID databases).

## What *can* be unlocked

- **HDR on HDR-capable panels that Windows already supports** (the tool tells you; e.g. many laptop panels have PQ + 400-600 nit metadata but ship with HDR off).
- **VRR on DP/eDP sinks whose EDID lacks a range** but whose DPCD says they can ignore MSA timing — experimental EDID override (`override apply --range`). Still subject to the driver's own policy (e.g. VBT flags for internal panels).
- **Hidden Intel driver frame-delivery modes** exposed by IGCL but not always shown in Intel Graphics Software (`tune`).
- **Correct RGB range**, refresh rate and link diagnostics (DSC on MST hubs, converter chips).

What it will never do: fake HDR on an SDR monitor (Windows would send PQ-encoded video the panel can't decode), or claim bandwidth the link doesn't have.

## Safety

- `probe`, `edid` and the read-only `intel` sub-commands change nothing. `tune` writes Intel driver 3D settings (the same ones Intel Graphics Software changes) and saves the state from before its first change so `tune restore` can put it back.
- The setters of `intel` (`flipmode MODE`, `power ... on|off`, `quant RANGE`, `arcsync --profile`) print the current value and then change it, **without** saving it anywhere: keep that "before" line if you may want to go back. Without `--target`, `quant`, `power` and `arcsync` change every display.
- Overrides are written to `HKLM\SYSTEM\CurrentControlSet\Enum\DISPLAY\<id>\<instance>\Device Parameters\EDID_OVERRIDE`, exactly like CRU. A JSON backup of the previous state (including any previous override, block by block) is written to `%LOCALAPPDATA%\vrrforge\backups` *before* anything is changed.
- Recovery if a display stays black: from any working screen run `vrrforge override restore --target N --elevate` (or `python -m vrrforge ...` from a clone) and reboot. `vrrforge override remove --all --elevate` removes every override, including ones made by other tools such as CRU. CRU's `reset-all.exe` and Safe Mode work too.
- The driver restart is one stop-and-restart request, the same one `devcon restart` issues. It has not yet been exercised on real hardware. It never sets the persistent "disabled" flag, so a reboot always brings the driver back; if a new override is what blanks the screen, the override survives the reboot, so run `override restore` (see above). Save your work first.
- vrrforge never touches firmware, boot configuration, driver binaries or undocumented driver settings.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Fixtures are anonymized (serial numbers blanked). Patched EDIDs are cross-checked with `edid-decode`.

## Status: what has been verified

vrrforge is young. Be clear-eyed about what "tested" means here:

| Area | Verified how |
|---|---|
| EDID parsing and patching | Unit tests + cross-checked against `edid-decode` on real and synthetic EDIDs |
| `probe`, `intel dpcd`, `tune`, `intel power` | Exercised on real hardware (Lenovo Yoga Slim 7 14ILL10, Arc 140V, driver 32.0.101.8860, Windows 11) |
| Verdict logic for other setups (non-Intel GPUs, older Windows, direct DP monitors) | Unit tests on synthetic facts only |
| Registry override write / restore / remove | `vrrforge selftest --elevate` round-trips them on a *disconnected* display instance |
| `override try` control flow (revert on failure, Ctrl+C, refused restart) | Unit tests with every system call mocked |
| Live GPU driver restart (`restart-driver`, `--restart`) | **Not yet exercised on real hardware.** It issues the same stop-and-restart request as `devcon restart`; if Windows asks for a reboot instead it reports that. Rebooting always works instead |

Bug reports with the output of `vrrforge probe --json` are very welcome. That output already has the base-block EDID serial numbers and the machine-specific part of device paths blanked; do not use `--raw` for public reports. EDID extension blocks are kept as they are, so if your monitor has a DisplayID extension, check it for a serial number before posting.

## Licence

- **Code:** Apache License 2.0 ([`LICENSE`](LICENSE)). Redistributions must keep the attribution in
  [`NOTICE`](NOTICE).
- **Documentation** (`docs/`, `README.md` and the other Markdown files): Creative Commons
  Attribution 4.0 International (CC BY 4.0), except where noted; reuse with credit. Test fixtures
  are part of the code (Apache-2.0).
- **Citing:** [`CITATION.cff`](CITATION.cff) (GitHub shows it as "Cite this repository").
- **Third-party interfaces:** [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). `vrrforge/igcl.py`
  is original vrrforge code (Apache-2.0) that calls the Intel Graphics Control Library; Intel's library
  and headers are not included and stay under Intel's own licence.

Copyright 2026 Giovanni Magliocchetti
([github.com/magliocchetti](https://github.com/magliocchetti)).
Intel, Arc, ASUS, AMD, FreeSync, Lenovo, Microsoft, Windows, HDMI and DisplayPort are trademarks of
their respective owners; this project is not affiliated with or endorsed by them.
