#!/usr/bin/env python3
"""
WB agent: automatically picks ONLY white balance (Temperature and Tint) for each RAW.
Everything else in the photo's .xmp sidecar (exposure, shadows, colors...) is left untouched.

How it works
  1. Reads a verified custom Temperature/Tint baseline from Lightroom or the sidecar.
     Supported Canon CR3 "As Shot" temperatures come from camera MakerNotes; if unavailable,
     that frame's WB is left unchanged unless the user supplies an explicit temperature.
  2. Looks for a sufficiently large, unclipped, low-chroma neutral area in the embedded preview.
     If one is found, it is the primary white-balance reference, as in Lightroom's WB Selector.
  3. If no neutral area is found, skin is used only to keep a well-populated series consistent;
     that fallback is not an absolute neutral-white measurement. Changes are bounded.

Needs: Python 3.8+ and Pillow:  pip install pillow

Typical workflow
  a) Import photos into Lightroom. Select all -> Metadata -> Save Metadata to Files.
  b) python wb_agent.py "E:\\Photos"
  c) Lightroom: Metadata -> Read Metadata from Files.

Usage
  python wb_agent.py "E:\\Photos" --dry               # only show what it would do
  python wb_agent.py "E:\\Photos" --base-temp 4800 --base-tint +10   # if no value in sidecars
  python wb_agent.py "E:\\Photos" --tint-only         # change ONLY Tint, leave Temperature alone
  python wb_agent.py "E:\\Photos" --restore           # put original WB back
Options
  --strength 0.4   how hard to correct (0 = nothing, 1 = full)
  --max-mired 15   limit of change (15 mired ~ 300 K near 4800 K)
  --skin-rb 1.70   override the learned/series target skin warmth (R/B)
  --skin-g 0.90    override the learned/series green balance
  --recursive      include subfolders
Originals are saved in wb_original.json (in the photo folder) so reruns never stack up.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    sys.exit("Pillow is missing. Install it:  pip install pillow")

RAW_EXT = {".cr3", ".cr2", ".crw", ".nef", ".nrw", ".arw", ".raf", ".orf",
           ".rw2", ".dng", ".pef", ".srw", ".3fr", ".iiq"}
K_PER_MIRED = 0.0032     # how fast skin R/B (gamma-encoded) changes per mired of WB shift
TINT_GAIN = 60.0         # tint units per ln-unit of green imbalance
HERE = Path(__file__).resolve().parent
WB_MODEL = HERE / "wb_model.json"


# ---------- preview + skin ----------
def embedded_jpeg(path):
    data = path.read_bytes()
    starts = [m.start() for m in re.finditer(b"\xff\xd8\xff[\xe0\xe1\xe2\xdb\xc0\xc4\xee]", data)]
    best = None
    for s in starts:
        try:
            w, h = Image.open(io.BytesIO(data[s:])).size
        except Exception:
            continue
        if best is None or w * h > best[0]:
            best = (w * h, s)
    if not best:
        return None
    im = Image.open(io.BytesIO(data[best[1]:]))
    im.draft("RGB", (700, 700))
    im = im.convert("RGB")
    im.thumbnail((400, 400))
    return im


def is_skin(r, g, b):
    if r < 90 or r <= g or g <= b:
        return False
    return 0.62 <= g / r <= 0.88 and 0.45 <= b / r <= 0.80


def median(v):
    v = sorted(v)
    return v[len(v) // 2]


def measure_skin(im):
    px = list(im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata())
    skin = [p for p in px if is_skin(*p)]
    if len(skin) < max(80, 0.004 * len(px)):
        return None
    r = median([p[0] for p in skin])
    g = median([p[1] for p in skin])
    b = median([p[2] for p in skin])
    return {"rb": r / max(b, 1), "g": g / max((r + b) / 2, 1)}


def measure_neutral(im, max_y_ratio=1.0):
    """Find a stable neutral patch across dark, gray, and white tonal ranges.

    This is a conservative automatic proxy for Lightroom's neutral-gray eyedropper. It excludes
    crushed shadows and clipped highlights, then selects one dense local patch instead of mixing
    the whole frame. A caller may cap max_y_ratio to avoid floor reflections in the lower frame.
    It cannot identify object semantics, so callers should treat it as a proxy, not a gray card.
    """
    width, height = im.size
    usable_height = max(1, min(height, int(height * max_y_ratio)))
    grid = 20
    cell_w = max(1, math.ceil(width / grid))
    cell_h = max(1, math.ceil(height / grid))
    best = None
    pixels = im.load()
    for y0 in range(0, usable_height, cell_h):
        for x0 in range(0, width, cell_w):
            x1 = min(width, x0 + cell_w)
            y1 = min(usable_height, y0 + cell_h)
            candidates = []
            coords = []
            spreads = []
            for y in range(y0, y1):
                for x in range(x0, x1):
                    r, g, b = pixels[x, y]
                    level = (r + g + b) / 3.0
                    # Use dark neutral gray/black only when it still has usable signal.
                    # Reject clipped whites and near-black pixels whose channel noise can
                    # push Lightroom's WB sample in an arbitrary direction.
                    if level < 35 or level > 242 or min(r, g, b) < 28 or max(r, g, b) >= 249:
                        continue
                    spread = max(r, g, b) - min(r, g, b)
                    if spread > max(6.0, level * 0.08):
                        continue
                    candidates.append((r, g, b))
                    coords.append((x, y))
                    spreads.append(spread)
            area = max(1, (x1 - x0) * (y1 - y0))
            # Require a dense local patch so a handful of accidental gray pixels cannot win.
            if len(candidates) < max(24, int(area * 0.30)):
                continue
            coverage = len(candidates) / area
            level = median([(r + g + b) / 3.0 for r, g, b in candidates])
            spread = median(spreads)
            # A mid-gray patch is the strongest reference for the WB Selector.
            # Keep darker neutral and safe white eligible as fallbacks, but rank
            # both below mid-gray; clipped whites and crushed blacks were rejected above.
            if level < 80:
                brightness_quality = 0.10 + 0.60 * (level - 35.0) / 45.0
            elif level <= 180:
                brightness_quality = 0.86 + 0.14 * (1.0 - abs(level - 128.0) / 52.0)
            else:
                brightness_quality = 0.20 + 0.65 * (242.0 - level) / 62.0
            chroma_quality = 1.0 - min(0.5, spread / max(level, 1.0))
            score = coverage * brightness_quality * chroma_quality
            if best is None or score > best[0]:
                best = (score, len(candidates), candidates, coords, coverage, level, spread)
    if best is None:
        return None
    _, count, candidates, coords, coverage, level, spread = best
    r = median([p[0] for p in candidates])
    g = median([p[1] for p in candidates])
    b = median([p[2] for p in candidates])
    if min(r, g, b) < 1:
        return None
    x = median([p[0] for p in coords])
    y = median([p[1] for p in coords])
    return {"rb": r / b, "g": g / ((r + b) / 2),
            "coverage": coverage, "level": level, "spread": spread,
            "point": (x / max(1, width - 1), y / max(1, height - 1))}


# ---------- xmp helpers ----------
def get_attr(text, key):
    m = re.search(r'crs:%s="([^"]*)"' % key, text)
    return m.group(1) if m else None


def set_attr(text, key, value):
    if re.search(r'crs:%s="[^"]*"' % key, text):
        return re.sub(r'crs:%s="[^"]*"' % key, f'crs:{key}="{value}"', text, count=1)
    marker = 'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"'
    if marker not in text:
        raise ValueError("sidecar has no crs namespace")
    return text.replace(marker, marker + f'\n   crs:{key}="{value}"', 1)


def del_attr(text, key):
    return re.sub(r'\n?\s*crs:%s="[^"]*"' % key, "", text, count=1)


def atomic_write(path, text):
    """Replace a sidecar/state file only after the complete UTF-8 data is ready."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="",
                                         dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def new_sidecar(temp, tint):
    return f"""<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Adobe XMP Core 7.0-c000">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
   xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"
   crs:Version="15.0"
   crs:ProcessVersion="11.0"
   crs:WhiteBalance="Custom"
   crs:Temperature="{temp}"
   crs:Tint="{tint:+d}"
   crs:HasSettings="True"/>
 </rdf:RDF>
</x:xmpmeta>
"""


def parse_tint(s):
    return int(float(str(s).replace("+", "")))


def preset_defaults():
    """Use the project's own Lightroom preset when a sidecar has no WB baseline."""
    path = HERE / "Агент Кор.xmp"
    if not path.exists():
        return None, None
    text = path.read_text(encoding="utf-8-sig")
    values = []
    for key in ("Temperature", "Tint"):
        match = re.search(r'crs:%s="([^"]+)"' % key, text)
        if not match:
            match = re.search(r"<crs:%s>([^<]+)</crs:%s>" % (key, key), text)
        values.append(int(float(match.group(1))) if match else None)
    return tuple(values)


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (Path(r"E:\jarvis\ffmpeg\bin\ffmpeg.exe"),
                      HERE / "ffmpeg.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def canon_cr3_as_shot_temperature(raw, ffmpeg=None):
    """Read Canon ColorTempAsShot from the CR3 CTMD MakerNote (R6 II, v48)."""
    ffmpeg = ffmpeg or ffmpeg_path()
    if not ffmpeg or raw.suffix.lower() != ".cr3":
        return None
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-i", str(raw), "-map", "0:d:0",
             "-c", "copy", "-f", "data", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=25, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    packet = result.stdout
    if result.returncode or not packet:
        return None

    pos = 0
    while pos + 12 <= len(packet):
        size = int.from_bytes(packet[pos:pos + 4], "little")
        kind = int.from_bytes(packet[pos + 4:pos + 6], "little")
        if size < 12 or pos + size > len(packet):
            break
        if kind in (7, 8, 9):
            start = packet.find(b"II*\x00", pos + 12, pos + size)
            byteorder = "little"
            if start < 0:
                start = packet.find(b"MM\x00*", pos + 12, pos + size)
                byteorder = "big"
            if start >= 0 and start + 8 <= pos + size:
                ifd_offset = int.from_bytes(packet[start + 4:start + 8], byteorder)
                ifd = start + ifd_offset
                if ifd + 2 <= pos + size:
                    entries = int.from_bytes(packet[ifd:ifd + 2], byteorder)
                    for index in range(entries):
                        entry = ifd + 2 + index * 12
                        if entry + 12 > pos + size:
                            break
                        tag = int.from_bytes(packet[entry:entry + 2], byteorder)
                        typ = int.from_bytes(packet[entry + 2:entry + 4], byteorder)
                        count = int.from_bytes(packet[entry + 4:entry + 8], byteorder)
                        value_or_offset = int.from_bytes(packet[entry + 8:entry + 12], byteorder)
                        if tag != 0x4001 or typ != 3 or count <= 109:
                            continue
                        data = start + value_or_offset
                        if data + count * 2 > pos + size:
                            continue
                        version = int.from_bytes(packet[data:data + 2], byteorder)
                        # Canon ColorData10 (R5/R6/1DX III) and ColorData11
                        # (R3/R7/R50/R6 Mark II) place ColorTempAsShot here.
                        temp_index = {33: 89, 48: 109}.get(version)
                        if temp_index is None or temp_index >= count:
                            continue
                        temp = int.from_bytes(packet[data + temp_index * 2:
                                                     data + temp_index * 2 + 2], byteorder,
                                              signed=True)
                        if 1500 <= temp <= 20000:
                            return temp
        pos += size
    return None


def as_shot_temperatures(files):
    """Extract supported Canon camera WB baselines concurrently and read-only."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return {}
    raws = [raw for raw in files if raw.suffix.lower() == ".cr3"]
    if not raws:
        return {}
    result = {}
    with ThreadPoolExecutor(max_workers=min(8, len(raws))) as pool:
        futures = {pool.submit(canon_cr3_as_shot_temperature, raw, ffmpeg): raw
                   for raw in raws}
        for future in as_completed(futures):
            raw = futures[future]
            try:
                temp = future.result()
            except Exception:
                temp = None
            if temp is not None:
                result[str(raw.resolve())] = temp
    return result


def series_as_shot_baselines(files, catalog_settings, raw_temperatures):
    """Map Canon camera WB data onto Lightroom's per-series As Shot scale.

    The CR3 camera Kelvin value can differ slightly from Lightroom's displayed
    Temperature. Existing Lightroom/XMP values in the same capture series provide
    anchors; missing values are interpolated from those anchors, never from a preset.
    Tint is inferred only from same-series As Shot anchors near the same camera WB.
    """
    records = {}
    temp_anchors = {}
    tint_anchors = {}
    for raw in files:
        key = str(raw.relative_to(raw.parent))
        # The catalog keys are relative to the selected root, so match by file name
        # when this directory has no subfolders (the common Lightroom folder case).
        catalog = catalog_settings.get(raw.name, {})
        side = raw.with_suffix(".xmp")
        try:
            text = side.read_text(encoding="utf-8") if side.exists() else None
        except OSError:
            text = None
        mode = catalog.get("WhiteBalance") or (get_attr(text, "WhiteBalance") if text else None)
        raw_temp = raw_temperatures.get(str(raw.resolve()))
        side_temp = get_attr(text, "Temperature") if text else None
        side_tint = get_attr(text, "Tint") if text else None
        lr_temp = catalog.get("Temperature")
        lr_tint = catalog.get("Tint")
        if lr_temp is None:
            lr_temp = side_temp
        if lr_tint is None:
            lr_tint = side_tint
        if str(mode or "").strip().lower() == "as shot" and raw_temp is not None:
            if lr_temp is not None:
                try:
                    temp_anchors.setdefault(raw_temp, []).append(float(lr_temp))
                except (TypeError, ValueError):
                    pass
            if lr_tint is not None:
                try:
                    tint_anchors.setdefault(raw_temp, []).append(float(str(lr_tint).replace("+", "")))
                except (TypeError, ValueError):
                    pass
        records[raw.name] = (mode, raw_temp, lr_temp, lr_tint)

    def grouped(anchors):
        return {temp: sum(values) / len(values) for temp, values in anchors.items() if values}

    temp_map = grouped(temp_anchors)
    tint_map = grouped(tint_anchors)

    def estimate(value, anchors, max_nearest=250):
        if value is None or not anchors:
            return None
        points = sorted(anchors.items())
        if value in anchors:
            return anchors[value]
        lower = [(x, y) for x, y in points if x < value]
        upper = [(x, y) for x, y in points if x > value]
        if lower and upper:
            x0, y0 = lower[-1]
            x1, y1 = upper[0]
            return y0 + (y1 - y0) * (value - x0) / (x1 - x0)
        nearest = min(points, key=lambda p: abs(p[0] - value))
        return nearest[1] if abs(nearest[0] - value) <= max_nearest else None

    baselines = {}
    for name, (mode, raw_temp, lr_temp, lr_tint) in records.items():
        if str(mode or "").strip().lower() != "as shot":
            continue
        temp = lr_temp
        tint = lr_tint
        if temp is None:
            temp = estimate(raw_temp, temp_map)
        if tint is None:
            tint = estimate(raw_temp, tint_map)
        try:
            temp = int(round(float(temp) / 10.0) * 10) if temp is not None else None
        except (TypeError, ValueError):
            temp = None
        try:
            tint = int(round(float(str(tint).replace("+", "")))) if tint is not None else None
        except (TypeError, ValueError):
            tint = None
        baselines[name] = {"Temperature": temp, "Tint": tint}
    return baselines, len(temp_map)


# ---------- decision ----------
def decide(meas, temp0, tint0, a, neutral=None):
    if neutral is not None:
        # A neutral target has R=G=B. Use this over skin, but keep the same conservative limits.
        rb_err = math.log(neutral["rb"])
        g_err = math.log(neutral["g"])
    else:
        # Skin is not a neutral object; this path is a series-consistency fallback only.
        rb_err = math.log(meas["rb"] / a.skin_rb)     # >0: skin too warm
        g_err = math.log(meas["g"] / a.skin_g)        # >0: skin too green
    if a.tint_only:
        temp = temp0                                  # temperature is never touched
    else:
        d_mired = a.strength * rb_err / K_PER_MIRED
        d_mired = max(-a.max_mired, min(a.max_mired, d_mired))
        mired = 1e6 / temp0 + d_mired                 # higher mired = cooler
        temp = int(round(1e6 / mired / 10.0)) * 10
    d_tint = a.strength * TINT_GAIN * g_err * 1.0
    d_tint = max(-a.max_tint, min(a.max_tint, d_tint))
    tint = int(round(tint0 + d_tint))
    return temp, tint


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    ap.add_argument("--base-temp", type=int)
    ap.add_argument("--base-tint", type=parse_tint)
    ap.add_argument("--tint-only", action="store_true", help="change ONLY Tint, never touch Temperature")
    ap.add_argument("--strength", type=float, default=0.4)
    ap.add_argument("--max-mired", type=float, default=15)
    ap.add_argument("--max-tint", type=float, default=8)
    ap.add_argument("--skin-rb", type=float, help="override learned target skin R/B ratio")
    ap.add_argument("--skin-g", type=float, help="override learned target green balance")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--restore", action="store_true")
    a = ap.parse_args()
    base_temp_was_explicit = a.base_temp is not None
    base_tint_was_explicit = a.base_tint is not None

    folder = Path(a.folder).expanduser()
    if not folder.is_dir():
        sys.exit(f"Folder not found: {folder}")
    store_path = folder / "wb_original.json"
    store = json.loads(store_path.read_text(encoding="utf-8")) if store_path.exists() else {}

    files = sorted(p for p in (folder.rglob("*") if a.recursive else folder.glob("*"))
                   if p.is_file() and p.suffix.lower() in RAW_EXT)
    if not files:
        sys.exit("No RAW files found.")
    raw_temperatures = as_shot_temperatures(files)
    if raw_temperatures:
        print(f"Read As Shot temperature from Canon RAW metadata for {len(raw_temperatures)} photo(s).")

    model = json.loads(WB_MODEL.read_text(encoding="utf-8")) if WB_MODEL.exists() else {}
    try:
        from lightroom_catalog import settings_for_folder
        catalog_settings = settings_for_folder(folder)
    except Exception:
        catalog_settings = {}
    as_shot_baselines, anchor_count = series_as_shot_baselines(files, catalog_settings,
                                                               raw_temperatures)
    if anchor_count:
        print(f"Using {anchor_count} Lightroom As Shot baseline anchor(s) from this series.")

    measurements = {}
    neutral_measurements = {}
    if not a.restore:
        series_skin = []
        for raw in files:
            try:
                im = embedded_jpeg(raw)
                measurement = measure_skin(im) if im else None
                neutral = measure_neutral(im) if im else None
            except Exception:
                measurement = None
                neutral = None
            measurements[str(raw.relative_to(folder))] = measurement
            neutral_measurements[str(raw.relative_to(folder))] = neutral
            if measurement:
                series_skin.append(measurement)

        if a.skin_rb is None:
            if model.get("skin_rb") is not None:
                a.skin_rb = float(model["skin_rb"])
            elif len(series_skin) >= 5:
                a.skin_rb = median([m["rb"] for m in series_skin])
            else:
                a.skin_rb = 1.70
        if a.skin_g is None:
            if model.get("skin_g") is not None:
                a.skin_g = float(model["skin_g"])
            elif len(series_skin) >= 5:
                a.skin_g = median([m["g"] for m in series_skin])
            else:
                a.skin_g = 0.90
        if model.get("skin_rb") is not None:
            print("Using learned white-balance profile.")
        elif len(series_skin) >= 5:
            print(f"Using an automatic series target from {len(series_skin)} photos.")
        else:
            print("Using built-in white-balance fallback.")

    changed = 0
    for raw in files:
        key = str(raw.relative_to(folder))
        side = raw.with_suffix(".xmp")
        text = side.read_text(encoding="utf-8") if side.exists() else None

        if a.restore:
            if key in store and text:
                o = store[key]
                for field in ("WhiteBalance", "Temperature", "Tint"):
                    old = o.get({"WhiteBalance": "wb", "Temperature": "temp", "Tint": "tint"}[field])
                    if old is not None:
                        text = set_attr(text, field, old)
                    else:
                        text = del_attr(text, field)
                if not a.dry and not o.get("sidecar_existed", True):
                    # Keep settings another agent or Lightroom added after this agent.
                    if re.search(r'\bcrs:(?!Version=|ProcessVersion=|HasSettings=)[A-Za-z][A-Za-z0-9]*=', text):
                        atomic_write(side, text)
                    else:
                        side.unlink(missing_ok=True)
                elif not a.dry:
                    atomic_write(side, text)
                print(f"{raw.name}: restored original white balance")
                changed += 1
            else:
                print(f"{raw.name}: nothing to restore")
            continue

        # original (as shot) values: from our backup, else sidecar, else --base
        if key in store:
            saved = store[key]
            temp0 = int(saved.get("base_temp", saved.get("temp") or a.base_temp or 0))
            tint0 = parse_tint(saved.get("base_tint", saved.get("tint") or a.base_tint or 0))
        else:
            catalog = catalog_settings.get(key, {})
            wb_mode = catalog.get("WhiteBalance") or (get_attr(text, "WhiteBalance") if text else None)
            t = get_attr(text, "Temperature") if text else None
            n = get_attr(text, "Tint") if text else None
            if str(wb_mode or "").strip().lower() == "as shot":
                baseline = as_shot_baselines.get(raw.name, {})
                if not base_temp_was_explicit:
                    t = baseline.get("Temperature")
                else:
                    t = a.base_temp
                if not base_tint_was_explicit:
                    n = baseline.get("Tint")
                else:
                    n = a.base_tint
            elif t is None:
                t = catalog.get("Temperature")
            if n is None:
                n = catalog.get("Tint")
            if t is None and base_temp_was_explicit:
                t = a.base_temp
            if n is None and base_tint_was_explicit:
                n = a.base_tint
            temp0 = int(float(t)) if t is not None else None
            tint0 = parse_tint(n) if n is not None else None
        if not temp0 or tint0 is None:
            print(f"{raw.name}: пропущен - надёжного исходного Temp/Tint нет")
            continue

        meas = measurements.get(key)
        neutral = neutral_measurements.get(key)
        if meas is None and neutral is None:
            print(f"{raw.name}: no reliable neutral area or skin found - white balance left as is")
            continue

        temp, tint = decide(meas or {"rb": a.skin_rb, "g": a.skin_g}, temp0, tint0, a,
                            neutral=neutral)
        evidence = (f"local neutral-patch proxy at {neutral['point'][0]:.2f},"
                    f"{neutral['point'][1]:.2f} ({neutral['coverage']:.1%} patch coverage)"
                    if neutral is not None else "skin-series consistency fallback; not absolute WB")
        if a.tint_only:
            print(f"{raw.name}: {evidence}; "
                  f"Tint {tint0:+d} -> {tint:+d}  (Temp stays {temp0})")
        else:
            print(f"{raw.name}: {evidence}; "
                  f"Temp {temp0} -> {temp}, Tint {tint0:+d} -> {tint:+d}")
        if a.dry:
            continue
        if key not in store:
            store[key] = {
                "wb": get_attr(text, "WhiteBalance") if text else None,
                "temp": get_attr(text, "Temperature") if text else None,
                "tint": get_attr(text, "Tint") if text else None,
                "base_temp": temp0,
                "base_tint": f"{tint0:+d}",
                "sidecar_existed": side.exists(),
            }
        atomic_write(store_path, json.dumps(store, indent=1, ensure_ascii=False))
        if text is None:
            atomic_write(side, new_sidecar(temp, tint))
        else:
            text = set_attr(text, "WhiteBalance", "Custom")
            text = set_attr(text, "Temperature", str(temp))
            text = set_attr(text, "Tint", f"{tint:+d}")
            atomic_write(side, text)
        changed += 1

    print(f"Done: {changed} file(s)" + (" (dry run, nothing written)" if a.dry else ""))


if __name__ == "__main__":
    main()
