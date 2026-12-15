# Third-party notices

This project's own code is licensed under the Apache License 2.0 (`LICENSE`, `NOTICE`). vrrforge has
no runtime dependencies beyond the Python standard library and ships no third-party code. The one
third-party *interface* it describes is listed below. The Linux kernel's i915/xe display driver
(GPL-2.0) was read for facts, and `edid-decode` is used as an external test oracle during
development; no code from either is used.

| Component | Licence | Where it ends up |
|---|---|---|
| Intel Graphics Control Library (IGCL): header and `ControlLib.dll` | Intel Software License Agreement | **not included**; `vrrforge/igcl.py` calls the DLL installed with the Intel driver |

`vrrforge/igcl.py` itself is original vrrforge code under Apache-2.0 and contains no Intel source text.
Intel's licence governs Intel's header and `ControlLib.dll`, which are not part of this repository.

## Intel Graphics Control Library (IGCL) - Intel Software License Agreement

- Source of the interface: <https://github.com/intel/drivers.gpu.control-library> (`include/igcl_api.h`).
- Use: `vrrforge/igcl.py` contains independently written Python `ctypes` declarations (structure
  layouts, enumeration values, function names) for the parts of the published IGCL API that vrrforge
  calls. Intel's header and library are **never committed or redistributed**. The matching runtime,
  `ControlLib.dll`, comes with the Intel graphics driver and is loaded by absolute path from
  `System32`.
- Licence: the header and library are under Intel's own licence, not an open-source one. Its terms
  are reproduced in [`licenses/Intel-Software-License-Agreement-IGCL.txt`](licenses/Intel-Software-License-Agreement-IGCL.txt).
  In particular the IGCL software may be used solely on Intel platforms, which is the only place the
  IGCL-based features of vrrforge work.

```text
Copyright (C) 2025 Intel Corporation
```

## Data and references (not code)

- EDID and DPCD fixtures under `tests/fixtures/` were captured from the author's own hardware, with
  serial numbers blanked.
- The public EDID database <https://github.com/linuxhw/EDID> (CC BY 4.0) is cited in
  `docs/findings.md`. No EDID dump from it is included; one 9-byte FreeSync data block seen in its
  `AUS27D0` dumps is quoted in `docs/findings.md` and `tests/test_edid_dpcd.py`.
