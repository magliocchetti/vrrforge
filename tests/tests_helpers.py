"""Small EDID builders shared by the tests."""
from vrrforge.edid import fix_checksum


def cta(blocks, dtds=(), rev=3):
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


def with_exts(base, exts, count=None):
    b = bytearray(base[:128])
    b[126] = len(exts) if count is None else count
    return bytes(fix_checksum(b)) + b"".join(exts)
