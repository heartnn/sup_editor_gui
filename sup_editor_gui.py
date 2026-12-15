from datetime import datetime
import re
import struct
import threading
import tkinter as tk
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

PG_MAGIC = b"PG"
SEG_PDS = 0x14
SEG_ODS = 0x15
SEG_PCS = 0x16
SEG_WDS = 0x17
SEG_END = 0x80


@dataclass
class Segment:
    pts: int
    dts: int
    seg_type: int
    payload: bytes

    def to_bytes(self) -> bytes:
        header = (
            PG_MAGIC
            + struct.pack(
                ">IIBH",
                self.pts & 0xFFFFFFFF,
                self.dts & 0xFFFFFFFF,
                self.seg_type,
                len(self.payload),
            )
        )
        return header + self.payload


@dataclass
class CompObject:
    object_id: int
    window_id: int
    cropped_flag: int
    x: int
    y: int


@dataclass
class SubtitleLineEntry:
    index: int
    ds_index: int
    pts: int
    width: int
    height: int
    palette_id: int
    state_byte: int
    comp_objects: list[CompObject]

    @property
    def object_ids(self) -> list[int]:
        return [c.object_id for c in self.comp_objects]


@dataclass
class TargetSelector:
    line_index: int
    object_id: int | None


@dataclass
class ReplaceSpec:
    line_index: int
    object_id: int | None
    png_path: Path


def parse_sup(data: bytes) -> list[Segment]:
    segments: list[Segment] = []
    pos = 0
    total = len(data)
    while pos < total:
        if pos + 13 > total:
            raise ValueError(f"文件尾部截断，偏移量: {pos}")
        if data[pos : pos + 2] != PG_MAGIC:
            raise ValueError(
                f"无效的 PGS 段头魔数，偏移量: {pos}，字节: {data[pos:pos+2]!r}"
            )
        pts, dts, seg_type, size = struct.unpack(">IIBH", data[pos + 2 : pos + 13])
        end = pos + 13 + size
        if end > total:
            raise ValueError(
                f"段载荷超出文件大小，偏移量: {pos}，需要 {size} 字节"
            )
        segments.append(
            Segment(pts=pts, dts=dts, seg_type=seg_type, payload=data[pos + 13 : end])
        )
        pos = end
    return segments


def pts_to_ms(pts: int) -> int:
    return (pts * 1000) // 90000


def pts_to_str(pts: int) -> str:
    total_ms = pts_to_ms(pts)
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    sec = total_sec % 60
    total_min = total_sec // 60
    minute = total_min % 60
    hour = total_min // 60
    return f"{hour:02d}:{minute:02d}:{sec:02d}.{ms:03d}"


def parse_ts_to_ms(ts: str) -> int:
    s = ts.strip().replace(",", ".")
    m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:\.(\d{1,3}))?", s)
    if not m:
        raise ValueError(f"无法识别的时间码格式: {ts!r}（示例: 00:01:10.000 或 01:10）")
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    millis = int((m.group(4) or "0").ljust(3, "0")[:3])
    return ((hours * 3600 + minutes * 60 + seconds) * 1000) + millis


def parse_line_indices(expr: str) -> set[int]:
    result: set[int] = set()
    for part in re.split(r"[,\r\n]+", expr):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_s, b_s = part.split("-", 1)
            a, b = int(a_s), int(b_s)
            if a > b or a < 1:
                raise ValueError(f"无效行号区间: {part}")
            result.update(range(a, b + 1))
        else:
            val = int(part)
            if val < 1:
                raise ValueError(f"行号必须 >= 1: {val}")
            result.add(val)
    return result


def parse_target_selectors(expr: str) -> list[TargetSelector]:
    selectors: list[TargetSelector] = []
    seen: set[tuple[int, int | None]] = set()

    for raw_item in re.split(r"[,\r\n]+", expr):
        item = raw_item.strip()
        if not item:
            continue
        if ":" not in item:
            if "-" in item:
                a_s, b_s = item.split("-", 1)
                a, b = int(a_s), int(b_s)
                if a < 1 or b < 1 or a > b:
                    raise ValueError(f"无效行号区间: {item!r}")
                for line_idx in range(a, b + 1):
                    key = (line_idx, None)
                    if key not in seen:
                        seen.add(key)
                        selectors.append(TargetSelector(line_index=line_idx, object_id=None))
            else:
                line_idx = int(item)
                if line_idx < 1:
                    raise ValueError(f"行号必须 >= 1: {line_idx}")
                key = (line_idx, None)
                if key not in seen:
                    seen.add(key)
                    selectors.append(TargetSelector(line_index=line_idx, object_id=None))
        else:
            line_s, obj_s = item.split(":", 1)
            line_idx = int(line_s.strip())
            if line_idx < 1:
                raise ValueError(f"行号必须 >= 1: {line_idx}")
            obj_s = obj_s.strip()
            if "-" in obj_s:
                a_s, b_s = obj_s.split("-", 1)
                a, b = int(a_s), int(b_s)
                if a < 0 or b < 0 or a > b:
                    raise ValueError(f"无效 objid 区间: {item!r}")
                for oid in range(a, b + 1):
                    key = (line_idx, oid)
                    if key not in seen:
                        seen.add(key)
                        selectors.append(TargetSelector(line_index=line_idx, object_id=oid))
            else:
                oid = int(obj_s)
                if oid < 0:
                    raise ValueError(f"objid 必须 >= 0: {oid}")
                key = (line_idx, oid)
                if key not in seen:
                    seen.add(key)
                    selectors.append(TargetSelector(line_index=line_idx, object_id=oid))

    return selectors


def parse_replace_target(expr: str) -> tuple[int, int | None]:
    s = expr.strip()
    if ":" not in s:
        line_idx = int(s)
        if line_idx < 1:
            raise ValueError("行号必须 >= 1")
        return line_idx, None
    line_s, obj_s = s.split(":", 1)
    line_idx = int(line_s.strip())
    obj_id = int(obj_s.strip())
    if line_idx < 1 or obj_id < 0:
        raise ValueError("行号必须 >= 1，objid 必须 >= 0")
    return line_idx, obj_id


def extract_pcs_detail(payload: bytes) -> tuple[int, int, int, int, list[CompObject]]:
    if len(payload) < 11:
        return 0, 0, 0, 0, []
    width, height = struct.unpack(">HH", payload[:4])
    state_byte = payload[6]
    palette_id = payload[8]
    num_objs = payload[10]

    objs: list[CompObject] = []
    offset = 11
    for _ in range(num_objs):
        if offset + 8 > len(payload):
            break
        obj_id, win_id, cropped, x, y = struct.unpack(
            ">HBBHH", payload[offset : offset + 8]
        )
        objs.append(
            CompObject(
                object_id=obj_id,
                window_id=win_id,
                cropped_flag=cropped,
                x=x,
                y=y,
            )
        )
        offset += 8
    return width, height, palette_id, state_byte, objs


def rebuild_pcs_with_removed_objs(payload: bytes, removed_oids: set[int]) -> bytes:
    if len(payload) < 11 or not removed_oids:
        return payload
    header_11 = bytearray(payload[:11])
    num_objs = header_11[10]
    kept_objs: list[bytes] = []
    offset = 11
    for _ in range(num_objs):
        if offset + 8 > len(payload):
            break
        chunk = payload[offset : offset + 8]
        oid = struct.unpack(">H", chunk[:2])[0]
        if oid not in removed_oids:
            kept_objs.append(chunk)
        offset += 8
    header_11[10] = len(kept_objs) & 0xFF
    tail = payload[offset:] if offset < len(payload) else b""
    return bytes(header_11) + b"".join(kept_objs) + tail


def is_1x1_ods_segment(seg: Segment) -> tuple[bool, int]:
    if seg.seg_type != SEG_ODS or len(seg.payload) < 11:
        return False, -1
    obj_id, _ver, seq_flag = struct.unpack(">HBB", seg.payload[:4])
    if not (seq_flag & 0x80):
        return False, obj_id
    w, h = struct.unpack(">HH", seg.payload[7:11])
    return (w == 1 and h == 1), obj_id


def iter_display_sets(segments: list[Segment]) -> list[list[Segment]]:
    ds_list: list[list[Segment]] = []
    current: list[Segment] = []
    for seg in segments:
        current.append(seg)
        if seg.seg_type == SEG_END:
            ds_list.append(current)
            current = []
    if current:
        ds_list.append(current)
    return ds_list


def purge_1x1_transparent_objects(segments: list[Segment]) -> tuple[list[Segment], int, int]:
    ds_list = iter_display_sets(segments)
    removed_ods_total = 0
    modified_pcs_total = 0
    out_segments: list[Segment] = []

    for ds in ds_list:
        removed_oids_in_ds: set[int] = set()
        for seg in ds:
            is_1x1, oid = is_1x1_ods_segment(seg)
            if is_1x1:
                removed_oids_in_ds.add(oid)

        if not removed_oids_in_ds:
            out_segments.extend(ds)
            continue

        for seg in ds:
            if seg.seg_type == SEG_ODS:
                is_1x1, oid = is_1x1_ods_segment(seg)
                if is_1x1 and oid in removed_oids_in_ds:
                    removed_ods_total += 1
                    continue
            elif seg.seg_type == SEG_PCS:
                new_pcs_payload = rebuild_pcs_with_removed_objs(
                    seg.payload, removed_oids_in_ds
                )
                if new_pcs_payload != seg.payload:
                    modified_pcs_total += 1
                    out_segments.append(
                        Segment(
                            pts=seg.pts,
                            dts=seg.dts,
                            seg_type=seg.seg_type,
                            payload=new_pcs_payload,
                        )
                    )
                    continue
            out_segments.append(seg)

    return out_segments, removed_ods_total, modified_pcs_total


def scan_lines(ds_list: list[list[Segment]]) -> list[SubtitleLineEntry]:
    entries: list[SubtitleLineEntry] = []
    line_idx = 0
    for ds_idx, ds in enumerate(ds_list):
        for seg in ds:
            if seg.seg_type == SEG_PCS:
                w, h, pal_id, state_byte, objs = extract_pcs_detail(seg.payload)
                if objs:
                    line_idx += 1
                    entries.append(
                        SubtitleLineEntry(
                            index=line_idx,
                            ds_index=ds_idx,
                            pts=seg.pts,
                            width=w,
                            height=h,
                            palette_id=pal_id,
                            state_byte=state_byte,
                            comp_objects=objs,
                        )
                    )
    return entries


# ---------------- 色彩与 PGS RLE / PNG 编解码 ----------------


def ycbcr_to_rgba(y: int, cr: int, cb: int, alpha: int) -> tuple[int, int, int, int]:
    c = y - 16
    d = cb - 128
    e = cr - 128
    r = max(0, min(255, (298 * c + 409 * e + 128) >> 8))
    g = max(0, min(255, (298 * c - 100 * d - 208 * e + 128) >> 8))
    b = max(0, min(255, (298 * c + 516 * d + 128) >> 8))
    return (r, g, b, alpha)


def rgba_to_ycbcr(r: int, g: int, b: int, a: int) -> tuple[int, int, int, int]:
    y = max(16, min(235, ((66 * r + 129 * g + 25 * b + 128) >> 8) + 16))
    cb = max(16, min(240, ((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128))
    cr = max(16, min(240, ((112 * r - 94 * g - 18 * b + 128) >> 8) + 128))
    return (y, cr, cb, a)


def parse_pds_palette(payload: bytes) -> dict[int, tuple[int, int, int, int]]:
    palette: dict[int, tuple[int, int, int, int]] = {0: (0, 0, 0, 0)}
    if len(payload) < 2:
        return palette
    pos = 2
    while pos + 5 <= len(payload):
        entry_id, y, cr, cb, alpha = payload[pos : pos + 5]
        palette[entry_id] = ycbcr_to_rgba(y, cr, cb, alpha)
        pos += 5
    return palette


def build_pds_payload(
    palette_id: int, rgba_table: dict[int, tuple[int, int, int, int]]
) -> bytes:
    out = bytearray([palette_id & 0xFF, 0x00])
    for idx in sorted(rgba_table.keys()):
        if idx == 0:
            continue
        r, g, b, a = rgba_table[idx]
        y, cr, cb, al = rgba_to_ycbcr(r, g, b, a)
        out.extend((idx & 0xFF, y, cr, cb, al))
    return bytes(out)


def decode_pgs_rle(rle_data: bytes, width: int, height: int) -> list[list[int]]:
    grid = [[0] * width for _ in range(height)]
    pos = 0
    n = len(rle_data)
    x = 0
    y = 0

    def put_run(color: int, count: int) -> None:
        nonlocal x, y
        rem = count
        while rem > 0 and y < height:
            avail = width - x
            if avail <= 0:
                x = 0
                y += 1
                continue
            step = min(rem, avail)
            if color != 0:
                row = grid[y]
                for i in range(x, x + step):
                    row[i] = color
            x += step
            rem -= step

    while pos < n and y < height:
        b = rle_data[pos]
        pos += 1
        if b != 0:
            put_run(b, 1)
            continue

        if pos >= n:
            break
        flag = rle_data[pos]
        pos += 1

        if flag == 0x00:
            x = 0
            y += 1
        elif (flag & 0xC0) == 0x00:
            run_len = flag & 0x3F
            put_run(0, run_len)
        elif (flag & 0xC0) == 0x40:
            if pos >= n:
                break
            run_len = ((flag & 0x3F) << 8) | rle_data[pos]
            pos += 1
            put_run(0, run_len)
        elif (flag & 0xC0) == 0x80:
            run_len = flag & 0x3F
            if pos >= n:
                break
            color = rle_data[pos]
            pos += 1
            put_run(color, run_len)
        else:
            if pos + 1 >= n:
                break
            run_len = ((flag & 0x3F) << 8) | rle_data[pos]
            color = rle_data[pos + 1]
            pos += 2
            put_run(color, run_len)

    return grid


def encode_pgs_rle(idx_grid: list[list[int]], width: int, height: int) -> bytes:
    out = bytearray()
    for y in range(height):
        row = idx_grid[y]
        x = 0
        while x < width:
            c = row[x]
            run = 1
            while x + run < width and row[x + run] == c and run < 16383:
                run += 1

            if c == 0:
                rem = run
                while rem > 0:
                    chunk = min(rem, 16383)
                    if chunk <= 63:
                        out.extend((0x00, chunk & 0x3F))
                    else:
                        out.extend((0x00, 0x40 | ((chunk >> 8) & 0x3F), chunk & 0xFF))
                    rem -= chunk
            else:
                rem = run
                while rem > 0:
                    chunk = min(rem, 16383)
                    if chunk == 1:
                        out.append(c & 0xFF)
                    elif chunk <= 63:
                        out.extend((0x00, 0x80 | (chunk & 0x3F), c & 0xFF))
                    else:
                        out.extend(
                            (0x00, 0xC0 | ((chunk >> 8) & 0x3F), chunk & 0xFF, c & 0xFF)
                        )
                    rem -= chunk
            x += run
        out.extend((0x00, 0x00))
    return bytes(out)


def build_ods_from_grid(
    object_id: int, width: int, height: int, idx_grid: list[list[int]]
) -> bytes:
    rle_data = encode_pgs_rle(idx_grid, width, height)
    obj_data_len = len(rle_data) + 4
    header = struct.pack(">HBB", object_id, 0x00, 0xC0)
    size_field = (obj_data_len & 0x00FFFFFF).to_bytes(3, "big")
    dims = struct.pack(">HH", width, height)
    return header + size_field + dims + rle_data


def build_transparent_1x1_ods(object_id: int) -> bytes:
    return build_ods_from_grid(object_id, 1, 1, [[0]])


def write_png_rgba(
    path: Path, width: int, height: int, rgba_rows: list[list[tuple[int, int, int, int]]]
) -> None:
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for r, g, b, a in rgba_rows[y]:
            raw.extend((r, g, b, a))

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png_bytes)


def read_png_rgba(path: Path) -> tuple[int, int, list[list[tuple[int, int, int, int]]]]:
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"不是有效的 PNG 文件: {path}")

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []

    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length

        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", cdata
            )
            if bit_depth != 8 or interlace != 0:
                raise ValueError("仅支持 8-bit 非隔行扫描 PNG")
            if color_type not in (2, 6):
                raise ValueError(f"暂不支持的 PNG color_type={color_type}")
        elif ctype == b"IDAT":
            idat_chunks.append(cdata)
        elif ctype == b"IEND":
            break

    raw = zlib.decompress(b"".join(idat_chunks))
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp

    def paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        if pb <= pc:
            return b
        return c

    recon: list[bytearray] = []
    idx = 0
    for y in range(height):
        filter_type = raw[idx]
        idx += 1
        scan = bytearray(raw[idx : idx + stride])
        idx += stride
        prev = recon[y - 1] if y > 0 else bytearray(stride)
        cur = bytearray(stride)

        for i in range(stride):
            left = cur[i - bpp] if i >= bpp else 0
            up = prev[i]
            up_left = prev[i - bpp] if (i >= bpp and y > 0) else 0

            if filter_type == 0:
                val = scan[i]
            elif filter_type == 1:
                val = (scan[i] + left) & 0xFF
            elif filter_type == 2:
                val = (scan[i] + up) & 0xFF
            elif filter_type == 3:
                val = (scan[i] + ((left + up) >> 1)) & 0xFF
            elif filter_type == 4:
                val = (scan[i] + paeth(left, up, up_left)) & 0xFF
            else:
                raise ValueError(f"不支持的 PNG 滤镜: {filter_type}")
            cur[i] = val
        recon.append(cur)

    rows: list[list[tuple[int, int, int, int]]] = []
    for y in range(height):
        row_px: list[tuple[int, int, int, int]] = []
        cur = recon[y]
        for x in range(width):
            base = x * bpp
            if bpp == 4:
                row_px.append((cur[base], cur[base + 1], cur[base + 2], cur[base + 3]))
            else:
                row_px.append((cur[base], cur[base + 1], cur[base + 2], 255))
        rows.append(row_px)

    return width, height, rows


def quantize_to_pgs_palette(
    rgba_rows: list[list[tuple[int, int, int, int]]], width: int, height: int
) -> tuple[dict[int, tuple[int, int, int, int]], list[list[int]]]:
    color_counts: dict[tuple[int, int, int, int], int] = {}
    for y in range(height):
        for x in range(width):
            r, g, b, a = rgba_rows[y][x]
            if a < 16:
                continue
            key = (r, g, b, a)
            color_counts[key] = color_counts.get(key, 0) + 1

    sorted_colors = sorted(color_counts.items(), key=lambda kv: kv[1], reverse=True)
    top_colors = [c for c, _ in sorted_colors[:254]]

    palette_rgba: dict[int, tuple[int, int, int, int]] = {0: (0, 0, 0, 0)}
    color_to_idx: dict[tuple[int, int, int, int], int] = {}
    for i, rgba in enumerate(top_colors, start=1):
        palette_rgba[i] = rgba
        color_to_idx[rgba] = i

    def nearest_idx(rgba: tuple[int, int, int, int]) -> int:
        if rgba in color_to_idx:
            return color_to_idx[rgba]
        if not top_colors:
            return 0
        r1, g1, b1, a1 = rgba
        best_i = 1
        best_d = 10**18
        for idx_i, (r2, g2, b2, a2) in palette_rgba.items():
            if idx_i == 0:
                continue
            d = (r1 - r2) ** 2 + (g1 - g2) ** 2 + (b1 - b2) ** 2 + ((a1 - a2) * 2) ** 2
            if d < best_d:
                best_d = d
                best_i = idx_i
        color_to_idx[rgba] = best_i
        return best_i

    grid: list[list[int]] = []
    for y in range(height):
        row_ids: list[int] = []
        for x in range(width):
            r, g, b, a = rgba_rows[y][x]
            if a < 16:
                row_ids.append(0)
            else:
                row_ids.append(nearest_idx((r, g, b, a)))
        grid.append(row_ids)

    return palette_rgba, grid


def collect_ods_in_ds(ds: list[Segment]) -> dict[int, tuple[int, int, bytes]]:
    parts: dict[int, bytearray] = {}
    dims: dict[int, tuple[int, int]] = {}

    for seg in ds:
        if seg.seg_type == SEG_ODS and len(seg.payload) >= 4:
            obj_id, _ver, seq_flag = struct.unpack(">HBB", seg.payload[:4])
            is_first = bool(seq_flag & 0x80)
            if is_first and len(seg.payload) >= 11:
                obj_len = int.from_bytes(seg.payload[4:7], "big")
                w, h = struct.unpack(">HH", seg.payload[7:11])
                rle_chunk = seg.payload[11 : 7 + obj_len]
                dims[obj_id] = (w, h)
                parts[obj_id] = bytearray(rle_chunk)
            elif obj_id in parts and len(seg.payload) >= 4:
                parts[obj_id].extend(seg.payload[4:])

    result: dict[int, tuple[int, int, bytes]] = {}
    for oid, (w, h) in dims.items():
        if oid in parts:
            result[oid] = (w, h, bytes(parts[oid]))
    return result


def export_visual_package(
    ds_list: list[list[Segment]],
    entries: list[SubtitleLineEntry],
    out_dir: Path,
    sup_name: str,
) -> tuple[int, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    root = ET.Element(
        "SupVisualExport", attrib={"source": sup_name, "count": str(len(entries))}
    )

    exported_files = 0
    for entry in entries:
        ds = ds_list[entry.ds_index]
        palettes: dict[int, dict[int, tuple[int, int, int, int]]] = {}
        for seg in ds:
            if seg.seg_type == SEG_PDS and len(seg.payload) >= 2:
                pid = seg.payload[0]
                palettes[pid] = parse_pds_palette(seg.payload)

        ods_map = collect_ods_in_ds(ds)
        pal = palettes.get(entry.palette_id) or next(
            iter(palettes.values()), {0: (0, 0, 0, 0)}
        )

        ev_elem = ET.SubElement(
            root,
            "Line",
            attrib={
                "index": str(entry.index),
                "ds": str(entry.ds_index),
                "pts": pts_to_str(entry.pts),
                "canvas": f"{entry.width}x{entry.height}",
            },
        )

        for cobj in entry.comp_objects:
            obj_elem = ET.SubElement(
                ev_elem,
                "Object",
                attrib={
                    "target": f"{entry.index}:{cobj.object_id}",
                    "object_id": str(cobj.object_id),
                    "x": str(cobj.x),
                    "y": str(cobj.y),
                },
            )
            if cobj.object_id not in ods_map:
                obj_elem.set("missing_ods", "true")
                continue

            ow, oh, rle_data = ods_map[cobj.object_id]
            idx_grid = decode_pgs_rle(rle_data, ow, oh)
            rgba_rows: list[list[tuple[int, int, int, int]]] = []
            for y in range(oh):
                row_px: list[tuple[int, int, int, int]] = []
                for x in range(ow):
                    pid_val = idx_grid[y][x]
                    row_px.append(pal.get(pid_val, (0, 0, 0, 0)))
                rgba_rows.append(row_px)

            png_name = f"line_{entry.index:04d}_obj_{cobj.object_id}.png"
            png_path = out_dir / png_name
            write_png_rgba(png_path, ow, oh, rgba_rows)
            obj_elem.set("png", png_name)
            obj_elem.set("size", f"{ow}x{oh}")
            exported_files += 1

    xml_path = out_dir / f"{Path(sup_name).stem}_reference.xml"
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(xml_path, encoding="utf-8", xml_declaration=True)
    return exported_files, xml_path


def resolve_object_ids_for_entry(
    entry: SubtitleLineEntry, object_id: int | None
) -> list[int]:
    if object_id is None:
        return list(entry.object_ids)
    if object_id not in entry.object_ids:
        raise ValueError(
            f"第 {entry.index} 行不包含 objid={object_id}（该行包含: {entry.object_ids}）"
        )
    return [object_id]


def apply_edits_to_sup(
    segments: list[Segment],
    ds_list: list[list[Segment]],
    entries: list[SubtitleLineEntry],
    delete_selectors: list[TargetSelector],
    hard_delete_ds: bool,
    replace_specs: list[ReplaceSpec],
) -> tuple[list[Segment], int, int, int]:
    entry_by_idx = {e.index: e for e in entries}

    removed_ds_indices: set[int] = set()
    clear_ds_objs: set[tuple[int, int]] = set()

    for sel in delete_selectors:
        e = entry_by_idx.get(sel.line_index)
        if not e:
            raise ValueError(f"找不到行号: {sel.line_index}")
        target_oids = resolve_object_ids_for_entry(e, sel.object_id)

        if hard_delete_ds:
            if sel.object_id is None or len(e.object_ids) <= 1:
                removed_ds_indices.add(e.ds_index)
            else:
                for oid in target_oids:
                    clear_ds_objs.add((e.ds_index, oid))
        else:
            for oid in target_oids:
                clear_ds_objs.add((e.ds_index, oid))

    ods_replacements: dict[tuple[int, int], bytes] = {}
    pds_updates: dict[int, tuple[int, dict[int, tuple[int, int, int, int]]]] = {}

    for spec in replace_specs:
        e = entry_by_idx.get(spec.line_index)
        if not e:
            raise ValueError(f"找不到行号: {spec.line_index}")
        target_oids = resolve_object_ids_for_entry(e, spec.object_id)

        pw, ph, rgba_rows = read_png_rgba(spec.png_path)
        pal_rgba, idx_grid = quantize_to_pgs_palette(rgba_rows, pw, ph)
        for oid in target_oids:
            ods_replacements[(e.ds_index, oid)] = build_ods_from_grid(
                oid, pw, ph, idx_grid
            )
        pds_updates[e.ds_index] = (e.palette_id, pal_rgba)

    removed_ds_cnt = 0
    cleared_ods_cnt = 0
    replaced_ods_cnt = 0
    new_segments: list[Segment] = []

    for ds_idx, ds in enumerate(ds_list):
        if ds_idx in removed_ds_indices:
            removed_ds_cnt += 1
            continue

        has_pds = any(s.seg_type == SEG_PDS for s in ds)
        pds_done = False

        for seg in ds:
            if seg.seg_type == SEG_PDS and ds_idx in pds_updates:
                pid, pal_rgba = pds_updates[ds_idx]
                new_segments.append(
                    Segment(
                        pts=seg.pts,
                        dts=seg.dts,
                        seg_type=seg.seg_type,
                        payload=build_pds_payload(pid, pal_rgba),
                    )
                )
                pds_done = True
                continue

            if seg.seg_type == SEG_ODS and len(seg.payload) >= 2:
                obj_id = struct.unpack(">H", seg.payload[:2])[0]
                if (ds_idx, obj_id) in ods_replacements:
                    new_segments.append(
                        Segment(
                            pts=seg.pts,
                            dts=seg.dts,
                            seg_type=seg.seg_type,
                            payload=ods_replacements[(ds_idx, obj_id)],
                        )
                    )
                    replaced_ods_cnt += 1
                    continue
                if (ds_idx, obj_id) in clear_ds_objs:
                    new_segments.append(
                        Segment(
                            pts=seg.pts,
                            dts=seg.dts,
                            seg_type=seg.seg_type,
                            payload=build_transparent_1x1_ods(obj_id),
                        )
                    )
                    cleared_ods_cnt += 1
                    continue

            if (
                seg.seg_type == SEG_PCS
                and ds_idx in pds_updates
                and not has_pds
                and not pds_done
            ):
                new_segments.append(seg)
                pid, pal_rgba = pds_updates[ds_idx]
                new_segments.append(
                    Segment(
                        pts=seg.pts,
                        dts=seg.dts,
                        seg_type=SEG_PDS,
                        payload=build_pds_payload(pid, pal_rgba),
                    )
                )
                pds_done = True
                continue

            new_segments.append(seg)

    return new_segments, removed_ds_cnt, cleared_ods_cnt, replaced_ods_cnt


# ---------------- Tkinter 图形界面 ----------------


class SupEditorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PGS / BD-SUP 字幕编辑工具（支持整行或 行号:objid · 不重编码）")
        self.root.geometry("960x680")
        self.root.minsize(820, 540)

        self.sup_path: Path | None = None
        self.segments: list[Segment] = []
        self.ds_list: list[list[Segment]] = []
        self.entries: list[SubtitleLineEntry] = []
        self.filtered_entries: list[SubtitleLineEntry] = []
        self.replace_specs: list[ReplaceSpec] = []

        self._build_ui()

    def _get_remove_text(self) -> str:
        return self.remove_text.get("1.0", "end-1c").strip()

    def _set_remove_text(self, value: str) -> None:
        self.remove_text.delete("1.0", "end")
        if value:
            self.remove_text.insert("1.0", value)

    def _build_ui(self) -> None:
        pad = {"padx": 6, "pady": 4}

        # 1. 选择 SUP 文件
        top_frame = ttk.LabelFrame(self.root, text="1. 选择 SUP 文件")
        top_frame.pack(fill="x", **pad)

        self.sup_var = tk.StringVar()
        ttk.Entry(top_frame, textvariable=self.sup_var).pack(
            side="left", fill="x", expand=True, padx=(6, 4), pady=4
        )
        ttk.Button(top_frame, text="浏览...", command=self.choose_sup).pack(
            side="left", padx=(0, 4), pady=4
        )
        ttk.Button(top_frame, text="加载并扫描", command=self.load_sup).pack(
            side="left", padx=(0, 6), pady=4
        )

        # 2. 筛选与导出 XML/PNG
        filter_frame = ttk.LabelFrame(
            self.root, text="2. 筛选条目 & 导出可视化 XML / PNG"
        )
        filter_frame.pack(fill="x", **pad)

        row1 = ttk.Frame(filter_frame)
        row1.pack(fill="x", padx=6, pady=(4, 2))

        ttk.Label(row1, text="行号:").pack(side="left")
        self.lines_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.lines_var, width=15).pack(
            side="left", padx=(3, 10)
        )

        ttk.Label(row1, text="起始时间:").pack(side="left")
        self.from_ts_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.from_ts_var, width=13).pack(
            side="left", padx=(3, 10)
        )

        ttk.Label(row1, text="结束时间:").pack(side="left")
        self.to_ts_var = tk.StringVar()
        ttk.Entry(row1, textvariable=self.to_ts_var, width=13).pack(
            side="left", padx=(3, 10)
        )

        ttk.Button(row1, text="应用筛选", command=self.apply_filter).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(row1, text="重置显示全部", command=self.reset_filter).pack(
            side="left"
        )

        row2 = ttk.Frame(filter_frame)
        row2.pack(fill="x", padx=6, pady=(2, 4))

        ttk.Label(row2, text="导出目录:").pack(side="left")
        self.export_dir_var = tk.StringVar()
        ttk.Entry(row2, textvariable=self.export_dir_var).pack(
            side="left", fill="x", expand=True, padx=(3, 4)
        )
        ttk.Button(row2, text="选目录...", command=self.choose_export_dir).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(
            row2, text="导出选中/筛选的 XML+PNG", command=self.export_selected_or_filtered
        ).pack(side="left")

        # 3. 条目列表（窗口缩放时优先压缩此区域，不设固定最小行数）
        list_frame = ttk.LabelFrame(
            self.root,
            text="3. 字幕/画面条目列表（双击某行可填入“行号”，多 objid 时可按需改为 行号 或 行号:指定objid）",
        )
        list_frame.pack(fill="both", expand=True, **pad)

        tree_wrap = ttk.Frame(list_frame)
        tree_wrap.pack(fill="both", expand=True, padx=6, pady=4)

        cols = ("index", "ds", "pts", "canvas", "palette", "objs", "replace_png")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=4)
        self.tree.heading("index", text="行号")
        self.tree.heading("ds", text="DS")
        self.tree.heading("pts", text="时间码 (PTS)")
        self.tree.heading("canvas", text="画布尺寸")
        self.tree.heading("palette", text="调色板")
        self.tree.heading("objs", text="ObjIDs")
        self.tree.heading("replace_png", text="待替换映射")

        self.tree.column("index", width=65, minwidth=45, anchor="center", stretch=False)
        self.tree.column("ds", width=60, minwidth=40, anchor="center", stretch=False)
        self.tree.column("pts", width=120, minwidth=95, anchor="center", stretch=False)
        self.tree.column("canvas", width=100, minwidth=80, anchor="center", stretch=False)
        self.tree.column("palette", width=65, minwidth=45, anchor="center", stretch=False)
        self.tree.column("objs", width=120, minwidth=80, anchor="center", stretch=False)
        self.tree.column("replace_png", width=340, minwidth=150, anchor="w", stretch=True)

        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self.on_row_double_click)

        # 4. 删除/清空（左）与 替换 PNG（右）
        edit_frame = ttk.LabelFrame(
            self.root, text="4. 删除/清空 & 替换 PNG（支持 行号 或 行号:objid）"
        )
        edit_frame.pack(fill="x", **pad)

        cols_container = ttk.Frame(edit_frame)
        cols_container.pack(fill="x", padx=6, pady=4)
        cols_container.columnconfigure(0, weight=1, uniform="edit_cols")
        cols_container.columnconfigure(1, weight=1, uniform="edit_cols")

        # 4L: 删除/清空（多行文本框）
        del_box = ttk.LabelFrame(cols_container, text="删除 / 1×1 透明清空（可换行或逗号分隔）")
        del_box.grid(row=0, column=0, sticky="nsew", padx=(0, 4))

        del_top = ttk.Frame(del_box)
        del_top.pack(fill="both", expand=True, padx=5, pady=(4, 2))
        self.remove_text = tk.Text(del_top, height=3, width=24, wrap="word", undo=True)
        del_sb = ttk.Scrollbar(del_top, orient="vertical", command=self.remove_text.yview)
        self.remove_text.configure(yscrollcommand=del_sb.set)
        self.remove_text.pack(side="left", fill="both", expand=True)
        del_sb.pack(side="right", fill="y")

        del_bot = ttk.Frame(del_box)
        del_bot.pack(fill="x", padx=5, pady=(0, 4))
        self.hard_delete_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            del_bot,
            text="真正移除 DS（不勾选=1×1透明，可覆盖并备份）",
            variable=self.hard_delete_var,
            command=self.on_hard_delete_toggled,
        ).pack(side="left")
        ttk.Button(
            del_bot, text="清空", width=6, command=lambda: self._set_remove_text("")
        ).pack(side="right")

        # 4R: 替换 PNG
        rep_box = ttk.LabelFrame(cols_container, text="替换 PNG（支持 行号 或 行号:objid）")
        rep_box.grid(row=0, column=1, sticky="nsew", padx=(4, 0))

        rep_r1 = ttk.Frame(rep_box)
        rep_r1.pack(fill="x", padx=5, pady=(4, 3))
        ttk.Label(rep_r1, text="目标:").pack(side="left")
        self.rep_idx_var = tk.StringVar()
        ttk.Entry(rep_r1, textvariable=self.rep_idx_var, width=14).pack(
            side="left", padx=(3, 8)
        )
        ttk.Button(rep_r1, text="添加/更新", command=self.add_replace_mapping).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(rep_r1, text="清空替换", command=self.clear_replace_mappings).pack(
            side="left"
        )

        rep_r2 = ttk.Frame(rep_box)
        rep_r2.pack(fill="x", padx=5, pady=(0, 4))
        ttk.Label(rep_r2, text="新 PNG:").pack(side="left")
        self.rep_png_var = tk.StringVar()
        ttk.Entry(rep_r2, textvariable=self.rep_png_var).pack(
            side="left", fill="x", expand=True, padx=(3, 4)
        )
        ttk.Button(rep_r2, text="选 PNG...", command=self.choose_replace_png).pack(
            side="left"
        )

        # 5. 输出 SUP & 清理 1×1 透明
        save_frame = ttk.LabelFrame(self.root, text="5. 输出 SUP")
        save_frame.pack(fill="x", **pad)

        srow = ttk.Frame(save_frame)
        srow.pack(fill="x", padx=6, pady=4)
        ttk.Label(srow, text="输出路径:").pack(side="left")
        self.out_sup_var = tk.StringVar()
        ttk.Entry(srow, textvariable=self.out_sup_var).pack(
            side="left", fill="x", expand=True, padx=(3, 4)
        )
        ttk.Button(srow, text="另存为...", command=self.choose_out_sup).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(
            srow, text="填为源文件（自动备份）", command=self.set_output_to_source
        ).pack(side="left", padx=(0, 6))
        self.run_btn = ttk.Button(
            srow, text="执行修改并保存 SUP", command=self.run_save_sup
        )
        self.run_btn.pack(side="left", padx=(0, 4))
        self.purge_btn = ttk.Button(
            srow,
            text="一键清理 1×1 透明并另存...",
            command=self.run_purge_1x1_save_as,
        )
        self.purge_btn.pack(side="left")

        self.status_var = tk.StringVar(
            value="就绪：编辑时可用 1×1 透明保持行号不变，确认无误后点“一键清理 1×1 透明并另存...”生成最终版本。"
        )
        ttk.Label(
            self.root, textvariable=self.status_var, relief="sunken", anchor="w"
        ).pack(fill="x", side="bottom")

    def on_hard_delete_toggled(self) -> None:
        if self.hard_delete_var.get():
            self.status_var.set(
                "已切换为“真正移除整组 Display Set”：禁止覆盖源文件；不写 objid 移除整行 DS。"
            )
        else:
            self.status_var.set(
                "已切换为“1×1 透明清空”：允许覆盖源文件（自动备份）；不写 objid 设为整行透明，写“行号:objid”设为单 obj 透明。"
            )

    def set_output_to_source(self) -> None:
        if not self.sup_path:
            messagebox.showwarning("提示", "请先加载 SUP 文件")
            return
        if self.hard_delete_var.get():
            messagebox.showwarning(
                "不允许覆盖",
                "“真正移除整组 Display Set”模式下禁止覆盖源文件，请选择其他输出路径。",
            )
            return
        self.out_sup_var.set(str(self.sup_path))

    def choose_sup(self) -> None:
        p = filedialog.askopenfilename(
            title="选择 SUP 字幕文件",
            filetypes=[("SUP 字幕文件", "*.sup"), ("所有文件", "*.*")],
        )
        if p:
            src = Path(p)
            self.sup_var.set(str(src))
            self.out_sup_var.set(str(src.with_name(f"{src.stem}_edited.sup")))
            self.export_dir_var.set(str(src.parent / f"{src.stem}_export"))
            self.load_sup()

    def load_sup(self) -> None:
        p_str = self.sup_var.get().strip().strip('"')
        if not p_str:
            messagebox.showwarning("提示", "请先选择 .sup 文件")
            return
        src = Path(p_str)
        if not src.exists():
            messagebox.showerror("错误", f"文件不存在：\n{src}")
            return

        self.status_var.set("正在解析 SUP 文件...")
        self.root.update_idletasks()

        def worker() -> None:
            try:
                raw = src.read_bytes()
                segs = parse_sup(raw)
                ds = iter_display_sets(segs)
                ents = scan_lines(ds)
                self.root.after(0, lambda: self._on_loaded(src, segs, ds, ents))
            except Exception as exc:
                err_msg = str(exc)
                self.root.after(
                    0, lambda msg=err_msg: messagebox.showerror("解析失败", msg)
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_loaded(
        self,
        src: Path,
        segs: list[Segment],
        ds: list[list[Segment]],
        ents: list[SubtitleLineEntry],
    ) -> None:
        self.sup_path = src
        self.segments = segs
        self.ds_list = ds
        self.entries = ents
        self.replace_specs.clear()
        self.reset_filter()
        self.status_var.set(
            f"已加载 {src.name}（共 {len(segs)} 个段，{len(ds)} 个 Display Set，{len(ents)} 个含图像条目）"
        )

    def apply_filter(self) -> None:
        if not self.entries:
            return
        try:
            line_set = (
                parse_line_indices(self.lines_var.get())
                if self.lines_var.get().strip()
                else None
            )
            from_ms = (
                parse_ts_to_ms(self.from_ts_var.get())
                if self.from_ts_var.get().strip()
                else None
            )
            to_ms = (
                parse_ts_to_ms(self.to_ts_var.get())
                if self.to_ts_var.get().strip()
                else None
            )
        except Exception as exc:
            messagebox.showerror("筛选条件错误", str(exc))
            return

        res: list[SubtitleLineEntry] = []
        for e in self.entries:
            if line_set is not None and e.index not in line_set:
                continue
            ms = pts_to_ms(e.pts)
            if from_ms is not None and ms < from_ms:
                continue
            if to_ms is not None and ms > to_ms:
                continue
            res.append(e)

        self.filtered_entries = res
        self._refresh_tree()
        self.status_var.set(f"筛选结果：{len(res)} / {len(self.entries)} 条")

    def reset_filter(self) -> None:
        self.lines_var.set("")
        self.from_ts_var.set("")
        self.to_ts_var.set("")
        self.filtered_entries = list(self.entries)
        self._refresh_tree()
        self.status_var.set(f"显示全部 {len(self.filtered_entries)} 条")

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        by_line: dict[int, list[str]] = {}
        for sp in self.replace_specs:
            target_lbl = (
                f"{sp.line_index}:{sp.object_id}"
                if sp.object_id is not None
                else f"{sp.line_index}(整行)"
            )
            by_line.setdefault(sp.line_index, []).append(
                f"{target_lbl}<-{sp.png_path.name}"
            )

        for e in self.filtered_entries:
            objs_s = ",".join(str(x) for x in e.object_ids)
            rep_s = " ; ".join(by_line.get(e.index, []))
            self.tree.insert(
                "",
                "end",
                values=(
                    e.index,
                    e.ds_index,
                    pts_to_str(e.pts),
                    f"{e.width}x{e.height}",
                    e.palette_id,
                    f"[{objs_s}]",
                    rep_s,
                ),
            )

    def on_row_double_click(self, _event: tk.Event) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        if not vals:
            return
        line_idx = int(vals[0])
        entry = next((e for e in self.entries if e.index == line_idx), None)
        if not entry:
            return

        default_expr = str(line_idx)
        self.rep_idx_var.set(default_expr)
        if not self._get_remove_text():
            self._set_remove_text(default_expr)

        if len(entry.object_ids) > 1:
            self.status_var.set(
                f"第 {line_idx} 行有多个 ObjID {entry.object_ids}：填 {line_idx} 表示整行，填 {line_idx}:{entry.object_ids[0]} 表示单个 obj"
            )
        else:
            self.status_var.set(
                f"第 {line_idx} 行仅有 1 个 ObjID {entry.object_ids}，填 {line_idx} 即可直接操作该 obj"
            )

    def choose_export_dir(self) -> None:
        d = filedialog.askdirectory(title="选择导出 XML 和 PNG 的目录")
        if d:
            self.export_dir_var.set(d)

    def export_selected_or_filtered(self) -> None:
        if not self.sup_path or not self.entries:
            messagebox.showwarning("提示", "请先加载 SUP 文件")
            return
        out_dir_s = self.export_dir_var.get().strip().strip('"')
        if not out_dir_s:
            messagebox.showwarning("提示", "请先指定导出目录")
            return

        sel = self.tree.selection()
        if sel:
            sel_idxs = {int(self.tree.item(item, "values")[0]) for item in sel}
            targets = [e for e in self.entries if e.index in sel_idxs]
        else:
            targets = self.filtered_entries

        if not targets:
            messagebox.showwarning("提示", "当前没有可导出的条目")
            return

        out_dir = Path(out_dir_s).resolve()
        sup_name = self.sup_path.name
        self.status_var.set(f"正在导出 {len(targets)} 条的 PNG 与 XML...")
        self.root.update_idletasks()

        def worker() -> None:
            try:
                cnt, xml_p = export_visual_package(
                    self.ds_list, targets, out_dir, sup_name
                )
                self.root.after(
                    0,
                    lambda: (
                        self.status_var.set(f"已导出 {cnt} 张 PNG -> {xml_p}"),
                        messagebox.showinfo(
                            "导出完成", f"已导出 {cnt} 张 PNG 与参考 XML：\n{xml_p}"
                        ),
                    ),
                )
            except Exception as exc:
                err_msg = str(exc)
                self.root.after(
                    0, lambda msg=err_msg: messagebox.showerror("导出失败", msg)
                )

        threading.Thread(target=worker, daemon=True).start()

    def choose_replace_png(self) -> None:
        p = filedialog.askopenfilename(
            title="选择用于替换的 PNG 图片",
            filetypes=[("PNG 图片", "*.png"), ("所有文件", "*.*")],
        )
        if p:
            self.rep_png_var.set(p)

    def add_replace_mapping(self) -> None:
        spec_s = self.rep_idx_var.get().strip()
        png_s = self.rep_png_var.get().strip().strip('"')
        if not spec_s or not png_s:
            messagebox.showwarning(
                "提示", "请填写“替换目标”（行号 或 行号:objid）并选择“新 PNG”"
            )
            return

        try:
            line_idx, obj_id = parse_replace_target(spec_s)
        except Exception as exc:
            messagebox.showerror("格式错误", f"无效的替换目标格式：{exc}")
            return

        if self.entries:
            entry = next((e for e in self.entries if e.index == line_idx), None)
            if not entry:
                messagebox.showerror("错误", f"未找到第 {line_idx} 行")
                return
            if obj_id is not None and obj_id not in entry.object_ids:
                messagebox.showerror(
                    "错误",
                    f"第 {line_idx} 行不包含 objid={obj_id}（可用 objid: {entry.object_ids}）",
                )
                return

        p = Path(png_s).resolve()
        if not p.exists():
            messagebox.showerror("错误", f"PNG 文件不存在：\n{p}")
            return

        self.replace_specs = [
            s
            for s in self.replace_specs
            if not (s.line_index == line_idx and s.object_id == obj_id)
        ]
        self.replace_specs.append(
            ReplaceSpec(line_index=line_idx, object_id=obj_id, png_path=p)
        )
        self._refresh_tree()
        desc = f"{line_idx}:{obj_id}" if obj_id is not None else f"{line_idx}(整行)"
        self.status_var.set(f"已添加替换：{desc} <- {p.name}")

    def clear_replace_mappings(self) -> None:
        self.replace_specs.clear()
        self._refresh_tree()
        self.status_var.set("已清空所有替换映射")

    def choose_out_sup(self) -> None:
        p = filedialog.asksaveasfilename(
            title="保存新的 SUP 文件",
            defaultextension=".sup",
            filetypes=[("SUP 字幕文件", "*.sup"), ("所有文件", "*.*")],
        )
        if p:
            self.out_sup_var.set(p)

    def run_save_sup(self) -> None:
        if not self.sup_path or not self.segments:
            messagebox.showwarning("提示", "请先加载 SUP 文件")
            return

        hard_del = self.hard_delete_var.get()
        rem_text = self._get_remove_text()

        try:
            delete_selectors = parse_target_selectors(rem_text) if rem_text else []
        except Exception as exc:
            messagebox.showerror("删除目标格式错误", str(exc))
            return

        if not delete_selectors and not self.replace_specs:
            messagebox.showwarning(
                "提示", "请至少填写要删除/清空的目标，或添加替换 PNG 映射"
            )
            return

        out_s = self.out_sup_var.get().strip().strip('"')
        if not out_s:
            messagebox.showwarning("提示", "请指定输出 SUP 路径")
            return
        out_path = Path(out_s).resolve()
        src_path = self.sup_path.resolve()

        is_overwrite = out_path == src_path
        if is_overwrite and hard_del:
            messagebox.showerror(
                "禁止覆盖源文件",
                "“真正移除整组 Display Set”模式下不能覆盖源文件，请修改输出路径后重试。",
            )
            return

        self.run_btn.state(["disabled"])
        self.purge_btn.state(["disabled"])
        self.status_var.set("正在处理并保存 SUP 文件...")
        self.root.update_idletasks()

        def worker() -> None:
            try:
                new_segs, rem_ds, clr_ods, rep_ods = apply_edits_to_sup(
                    self.segments,
                    self.ds_list,
                    self.entries,
                    delete_selectors,
                    hard_del,
                    self.replace_specs,
                )
                out_bytes = b"".join(s.to_bytes() for s in new_segs)
                out_path.parent.mkdir(parents=True, exist_ok=True)

                backup_path: Path | None = None
                if is_overwrite and src_path.exists():
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    backup_path = src_path.with_name(
                        f"{src_path.stem}_{ts}{src_path.suffix}.bak"
                    )
                    backup_path.write_bytes(src_path.read_bytes())

                out_path.write_bytes(out_bytes)

                refreshed_segs = parse_sup(out_bytes) if is_overwrite else None
                refreshed_ds = (
                    iter_display_sets(refreshed_segs) if refreshed_segs else None
                )
                refreshed_ents = scan_lines(refreshed_ds) if refreshed_ds else None

                def done_ui() -> None:
                    self.run_btn.state(["!disabled"])
                    self.purge_btn.state(["!disabled"])
                    if (
                        is_overwrite
                        and refreshed_segs is not None
                        and refreshed_ds is not None
                        and refreshed_ents is not None
                    ):
                        self.segments = refreshed_segs
                        self.ds_list = refreshed_ds
                        self.entries = refreshed_ents
                        self.replace_specs.clear()
                        self._set_remove_text("")
                        self.reset_filter()

                    bak_msg = f"\n源文件已备份至：\n{backup_path}" if backup_path else ""
                    self.status_var.set(
                        f"已保存：{out_path.name}（移除 DS {rem_ds}，1×1 透明 {clr_ods}，替换 ODS {rep_ods}）"
                    )
                    messagebox.showinfo(
                        "保存完成",
                        f"已生成 SUP：\n{out_path}{bak_msg}\n\n"
                        f"真正移除 Display Set：{rem_ds}\n"
                        f"1×1 透明清空 ODS：{clr_ods}\n"
                        f"替换 ODS：{rep_ods}",
                    )

                self.root.after(0, done_ui)
            except Exception as exc:
                err_msg = str(exc)
                self.root.after(
                    0,
                    lambda msg=err_msg: (
                        self.run_btn.state(["!disabled"]),
                        self.purge_btn.state(["!disabled"]),
                        messagebox.showerror("保存失败", msg),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def run_purge_1x1_save_as(self) -> None:
        if not self.sup_path or not self.segments:
            messagebox.showwarning("提示", "请先加载 SUP 文件")
            return

        src_path = self.sup_path.resolve()
        default_final = src_path.with_name(f"{src_path.stem}_final.sup")
        chosen = filedialog.asksaveasfilename(
            title="清理 1×1 透明对象后另存为",
            initialdir=str(default_final.parent),
            initialfile=default_final.name,
            defaultextension=".sup",
            filetypes=[("SUP 字幕文件", "*.sup"), ("所有文件", "*.*")],
        )
        if not chosen:
            return

        target_path = Path(chosen).resolve()
        if target_path == src_path:
            messagebox.showwarning(
                "建议另存为新文件",
                "为避免行号变动和误覆盖，请另存为新的文件名（例如 *_final.sup）。",
            )
            return

        self.run_btn.state(["disabled"])
        self.purge_btn.state(["disabled"])
        self.status_var.set("正在清理 1×1 透明对象并另存...")
        self.root.update_idletasks()

        def worker() -> None:
            try:
                cleaned_segs, rem_1x1_cnt, mod_pcs_cnt = purge_1x1_transparent_objects(
                    self.segments
                )
                out_bytes = b"".join(s.to_bytes() for s in cleaned_segs)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(out_bytes)

                def done_ui() -> None:
                    self.run_btn.state(["!disabled"])
                    self.purge_btn.state(["!disabled"])
                    self.status_var.set(
                        f"已另存：{target_path.name}（清理 1×1 透明 ODS {rem_1x1_cnt} 个，更新 PCS {mod_pcs_cnt} 个；当前行号保持不变）"
                    )
                    messagebox.showinfo(
                        "清理并另存完成",
                        f"已生成最终版本：\n{target_path}\n\n"
                        f"移除 1×1 透明 ODS：{rem_1x1_cnt}\n"
                        f"同步更新 PCS：{mod_pcs_cnt}\n"
                        f"（当前界面行号未改变，可继续编辑或直接测试新文件）",
                    )

                self.root.after(0, done_ui)
            except Exception as exc:
                err_msg = str(exc)
                self.root.after(
                    0,
                    lambda msg=err_msg: (
                        self.run_btn.state(["!disabled"]),
                        self.purge_btn.state(["!disabled"]),
                        messagebox.showerror("清理另存失败", msg),
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()


def main() -> None:
    root = tk.Tk()
    SupEditorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
