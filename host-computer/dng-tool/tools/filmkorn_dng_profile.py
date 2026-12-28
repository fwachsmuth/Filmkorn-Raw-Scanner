"""Header checks and byte edits shared by capture and legacy conversion."""

import struct

PROFILE = "Filmkorn Technical RGB v1"
CAMERA_MODEL = "RaspberryPi imx477"
MATRIX = (3240970, -1537383, -498611, -969244, 1875968, 41555, 55630, -203977, 1056972)
EDITS = {
    50721: b"".join(struct.pack("<ii", n, 1000000) for n in MATRIX),
    50728: struct.pack("<II", 1, 1) * 3,
    50936: PROFILE.encode("ascii") + b"\0",
}
# Single raw IFD emitted by the supported 2K/4K PiDNG writer.
LAYOUT = {
    254: (4, 1), 256: (4, 1), 257: (4, 1), 258: (3, 1), 259: (3, 1), 262: (3, 1),
    271: (2, 12), 272: (2, 7), 273: (4, 1), 274: (3, 1), 277: (3, 1), 279: (4, 1),
    305: (2, 6), 339: (3, 1), 33421: (3, 2), 33422: (1, 4), 33434: (5, 1), 34855: (3, 1),
    50706: (1, 4), 50707: (1, 4), 50713: (3, 2), 50714: (3, 4), 50717: (3, 1),
    50721: (10, 9), 50723: (10, 9), 50724: (10, 9), 50728: (5, 3), 50730: (10, 1),
    50778: (3, 1), 50781: (1, None), 50936: (2, 26), 50941: (4, 1),
}
UNITS = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 10: 8}
IDENTITY = b"".join(struct.pack("<ii", int(i in (0, 4, 8)), 1) for i in range(9))
EXPECTED = {
    254: bytes(4), 258: struct.pack("<H", 12), 259: struct.pack("<H", 1),
    262: struct.pack("<H", 32803), 271: b"RaspberryPi\0", 272: b"imx477\0",
    274: b"\x01\0", 277: b"\x01\0", 305: b"PiDNG\0", 339: b"\x01\0",
    33421: b"\x02\0\x02\0", 33422: b"\x01\0\x02\x01",
    50706: b"\x01\x04\0\0", 50707: b"\x01\0\0\0", 50713: b"\x02\0\x02\0",
    50714: struct.pack("<4H", 256, 256, 256, 256), 50717: struct.pack("<H", 4095),
    50723: IDENTITY, 50724: IDENTITY, 50730: struct.pack("<ii", 1, 1),
    50778: struct.pack("<H", 21), 50936: b"PiDNG / PiCamera2 Profile\0",
}


def inspect(header, size, *, capture=False):
    if header[:4] != b"II\x2a\0" or len(header) < 10:
        raise ValueError("expected little-endian classic TIFF")
    ifd, = struct.unpack_from("<I", header, 4)
    if not 8 <= ifd <= len(header)-2:
        raise ValueError("unsupported IFD location")
    count, = struct.unpack_from("<H", header, ifd)
    end = ifd + 2 + count*12 + 4
    if end > len(header) or header[end-4:end] != bytes(4):
        raise ValueError("unsupported or incomplete IFD chain")
    layout = LAYOUT
    if capture:
        layout = {**LAYOUT, 50708: (2, len(CAMERA_MODEL) + 1), 50781: (1, 16)}
    fields, locations = {}, {}
    spans = [(0, 8), (ifd, end)]
    for i in range(count):
        entry = ifd + 2 + i*12
        tag, kind, n, pointer = struct.unpack_from("<HHII", header, entry)
        if tag == 700:
            raise ValueError("embedded XMP requires separate review")
        if tag in fields:
            raise ValueError(f"duplicate TIFF tag {tag}")
        if tag not in layout:
            raise ValueError(f"unsupported TIFF tag {tag} (0x{tag:04x})")
        expected_kind, expected_n = layout[tag]
        count_ok = n == expected_n if expected_n is not None else 1 <= n <= 16
        if kind != expected_kind or not count_ok:
            raise ValueError(f"unsupported encoding for tag {tag}")
        length = n*UNITS[kind]
        pos = pointer if length > 4 else entry+8
        if pos+length > len(header):
            raise ValueError(f"tag {tag} outside supported header")
        if length > 4:
            spans.append((pos, pos+length))
        fields[tag] = header[pos:pos+length]
        locations[tag] = pos
    if fields.keys() != layout.keys():
        raise ValueError(f"missing TIFF tags {sorted(layout.keys()-fields.keys())}")
    if capture and fields[50708] != CAMERA_MODEL.encode("ascii") + b"\0":
        raise ValueError("unexpected UniqueCameraModel")
    for tag, value in EXPECTED.items():
        if fields[tag] != value:
            raise ValueError(f"unsupported value for tag {tag}")
    for tag, fmt in ((50721, "<ii"), (50728, "<II"), (33434, "<II")):
        for a, b in struct.iter_unpack(fmt, fields[tag]):
            if b <= 0 or (tag == 50728 and a == 0):
                raise ValueError(f"invalid rational in tag {tag}")
    width, height, strip, length = (int.from_bytes(fields[t], "little") for t in (256, 257, 273, 279))
    if (width, height) not in ((4056, 3040), (2028, 1520)) or length != width*height*3//2:
        raise ValueError("unsupported geometry or raw strip size")
    spans.sort()
    if any(b > c for (_, b), (c, _) in zip(spans, spans[1:])) or spans[-1][1] > strip:
        raise ValueError("overlapping TIFF fields or raw strip")
    if strip > len(header) or strip + length != size:
        raise ValueError("raw strip does not cover the expected file extent")
    return (width, height), strip, {tag: locations[tag] for tag in EDITS}
