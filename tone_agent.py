#!/usr/bin/env python3
"""
Tone agent: automatically sets ONLY the light/shadow sliders for every RAW photo:
    Exposure, Contrast, Highlights, Shadows, Whites, Blacks
Nothing else in the photo's .xmp sidecar is touched (no preset, no colours, no white balance).

How it decides
  It measures each photo's preview and interpolates the slider values between two
  hand-edited reference photos already in this project. Outside their brightness range,
  it holds the nearest reference settings to avoid inventing large exposure shifts.
  When the selected folder contains preserved pre-agent XMP backups, it automatically
  learns a per-series profile from those edits and saves tone_model.json beside the photos.
  A shared profile can still be learned from a separate finished folder:
      python tone_agent.py --learn "E:\\EditedPhotos"
  (folder with RAWs whose .xmp sidecars hold your manual sliders).

AUTO + AGENT mode (--from-auto)
  1. In Lightroom select the photos and apply Auto Tone (Library > Quick Develop > Auto Tone, or Ctrl+U).
  2. Metadata > Save Metadata to Files.
  3. python tone_agent.py "E:\\Photos" --from-auto --dry     (then without --dry)
  The agent reads Lightroom's Auto values, computes its own, and blends them:
     result = Auto + weight * (Agent - Auto)          (--auto-weight, default 0.5)
  Add --agent-exposure to take Exposure only from the agent (Lightroom's Auto often brightens dark
  evening scenes by +1 EV or more) and blend only the other sliders.
  Exposure is otherwise kept within +-0.5 EV of the agent's value (--guard-ev), so a dark moody
  scene is never brightened to "average" by Auto.

Needs: Python 3.8+ and Pillow:  pip install pillow

Usage
  python tone_agent.py "E:\\Photos" --dry         # show what it would do, write nothing
  python tone_agent.py "E:\\Photos"               # write sliders into .xmp sidecars
  python tone_agent.py "E:\\Photos" --restore     # put back the values that were there before
  python tone_agent.py --learn "E:\\EditedPhotos" # learn from your own edits
Options
  --strength 1.0    0 = no change ... 1 = full automatic correction
  --recursive       include subfolders
Then in Lightroom:  Metadata -> Read Metadata from Files.
"""
import argparse
import io
import json
import math
import re
import sys
from pathlib import Path

try:
    from PIL import Image
except ImportError:
    sys.exit("Pillow is missing. Install it:  pip install pillow")

RAW_EXT = {".cr3", ".cr2", ".crw", ".nef", ".nrw", ".arw", ".raf", ".orf",
           ".rw2", ".dng", ".pef", ".srw", ".3fr", ".iiq", ".jpg", ".jpeg"}
KEYS = ["Exposure2012", "Contrast2012", "Highlights2012", "Shadows2012", "Whites2012", "Blacks2012"]
RANGE = {"Exposure2012": (-3.0, 3.0), "Contrast2012": (-100, 100), "Highlights2012": (-100, 100),
         "Shadows2012": (-100, 100), "Whites2012": (-100, 100), "Blacks2012": (-100, 100)}
FEATS = ["skin", "p5", "p50", "p95", "p99", "dark"]
FEATURE_CACHE = {}

# Reference photo (edited by hand): features measured on its preview + your slider values.
REF = {"skin": 0.3674, "p1": 0.0294, "p5": 0.0395, "p50": 0.1056, "p95": 0.4683, "p99": 0.5833, "dark": 0.7362}
REF_VAL = {"Exposure2012": -0.30, "Contrast2012": 0, "Highlights2012": -33,
           "Shadows2012": 30, "Whites2012": -9, "Blacks2012": 60}
DARK_T = 0.16


# ---------------- measuring ----------------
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
    if r < 60 or r <= g or g <= b:      # lower limit than for colour work: dark scenes
        return False
    return 0.62 <= g / r <= 0.88 and 0.45 <= b / r <= 0.80


def lum(p):
    return (0.2126 * p[0] + 0.7152 * p[1] + 0.0722 * p[2]) / 255


def measure(im):
    px = list(im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata())
    L = sorted(lum(p) for p in px)
    n = len(L)
    pc = lambda q: L[min(n - 1, int(n * q))]
    skin = sorted(lum(p) for p in px if is_skin(*p))
    has_skin = len(skin) >= max(80, 0.004 * n)
    f = {"p1": pc(.01), "p5": pc(.05), "p50": pc(.5), "p95": pc(.95), "p99": pc(.99),
         "dark": sum(1 for l in L if l < DARK_T) / n,
         "white_clip": sum(1 for l in L if l >= .99) / n,
         "black_clip": sum(1 for l in L if l <= .01) / n,
         "has_skin": has_skin}
    if has_skin:
        f["skin"] = skin[len(skin) // 2]
    else:
        # no skin: judge by midtones, scaled to the reference's skin/median relation
        f["skin"] = min(0.9, f["p50"] * REF["skin"] / REF["p50"])
    return f


def photo_features(raw):
    key = str(Path(raw).resolve())
    if key in FEATURE_CACHE:
        return FEATURE_CACHE.pop(key)
    im = embedded_jpeg(Path(raw))
    return measure(im) if im else None


def shift(l, ev):
    """brightness of a gamma-encoded value l after changing exposure by ev stops"""
    return min(1.0, (l ** 2.2) * (2 ** ev)) ** (1 / 2.2)


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ---------------- rules (anchored to the reference photo) ----------------
ANCHORS = [  # (scene brightness p50 of the camera preview, your real sliders)
    (0.1056, {"Exposure2012": -0.30, "Contrast2012": 0, "Highlights2012": -33, "Shadows2012": 30, "Whites2012": -9, "Blacks2012": 60}),   # dark bar KM7A2831
    (0.4178, {"Exposure2012": -0.70, "Contrast2012": 0, "Highlights2012": -3, "Shadows2012": 60, "Whites2012": -9, "Blacks2012": 60}),    # bright interior KM7A2155
]


def rule(f, strength=1.0):
    """Interpolate the user's edited reference settings by scene midtone brightness."""
    x = f["p50"]
    anchors = sorted(ANCHORS, key=lambda item: item[0])
    if x <= anchors[0][0]:
        values = dict(anchors[0][1])
    elif x >= anchors[-1][0]:
        values = dict(anchors[-1][1])
    else:
        for (x0, left), (x1, right) in zip(anchors, anchors[1:]):
            if x0 <= x <= x1:
                t = (x - x0) / (x1 - x0)
                values = {k: left[k] + t * (right[k] - left[k]) for k in KEYS}
                break
    strength = clamp(strength, 0.0, 1.0)
    values = {k: clamp(values[k] * strength, *RANGE[k]) for k in KEYS}
    return protect_clipping(values, f)


def protect_clipping(values, f):
    """Use preview clipping as a conservative highlight/shadow recovery guard.

    Lightroom's histogram is the evidence for clipped tone ranges. Embedded previews cannot tell
    whether clipped pixels are recoverable in the RAW or intentional specular/deep-black detail,
    so this only nudges Highlights/Shadows and never changes global Exposure.
    """
    out = dict(values)
    white = f.get("white_clip", 0.0)
    black = f.get("black_clip", 0.0)
    if white >= 0.005:
        target = -round(24 + 30 * clamp((white - 0.005) / 0.045, 0.0, 1.0))
        out["Highlights2012"] = min(out["Highlights2012"], target)
    if black >= 0.005:
        target = round(22 + 28 * clamp((black - 0.005) / 0.045, 0.0, 1.0))
        out["Shadows2012"] = max(out["Shadows2012"], target)
    return out


# ---------------- learning from the user's own edits ----------------
def solve(A, b):
    n = len(A)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for i in range(n):
        piv = max(range(i, n), key=lambda r: abs(M[r][i]))
        M[i], M[piv] = M[piv], M[i]
        if abs(M[i][i]) < 1e-12:
            continue
        for r in range(n):
            if r != i:
                k = M[r][i] / M[i][i]
                M[r] = [x - k * y for x, y in zip(M[r], M[i])]
    return [M[i][n] / M[i][i] if abs(M[i][i]) > 1e-12 else 0.0 for i in range(n)]


def apply_model(model, f, base, strength=1.0):
    if not model:
        return base
    out = dict(base)
    z = [(f[k] - model["mean"][k]) / model["std"][k] for k in FEATS]
    for k in KEYS:
        correction = model["bias"][k]
        if model.get("w") and k in model["w"]:
            correction += sum(w * x for w, x in zip(model["w"][k], z))
        out[k] = clamp(base[k] + strength * correction, *RANGE[k])
    return out


def values_from_text(text):
    values = {}
    for key in KEYS:
        value = get_attr(text, key) if text else None
        if value is None:
            return None
        values[key] = float(value.replace("+", ""))
    return values


def values_from_record(record):
    if not isinstance(record, dict):
        return None
    values = {}
    for key in KEYS:
        value = record.get(key)
        if value is None:
            return None
        try:
            values[key] = float(str(value).replace("+", ""))
        except ValueError:
            return None
    return values


def training_samples(folder, recursive=False):
    """Use preserved pre-agent XMP first, so the agent never learns its own edits."""
    folder = Path(folder)
    def read_store(name):
        path = folder / name
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    full_backup = read_store("preset_full_backup.json")
    tone_backup = read_store("tone_original.json")
    preset_backup = read_store("preset_original.json")
    samples = []
    try:
        from lightroom_catalog import settings_for_folder
        catalog_settings = settings_for_folder(folder)
    except Exception:
        catalog_settings = {}
    for raw in sorted(iter_files(folder, recursive)):
        key = str(raw.relative_to(folder))
        values = values_from_text(full_backup.get(key))
        if values is None:
            values = values_from_record(tone_backup.get(key))
        if values is None:
            values = values_from_record(preset_backup.get(key))
        if values is None and key in catalog_settings:
            values = {k: catalog_settings[key].get(k) for k in KEYS}
            if any(v is None for v in values.values()):
                values = None
        if values is None:
            side = raw.with_suffix(".xmp")
            if side.exists() and key not in tone_backup and key not in preset_backup:
                try:
                    values = values_from_text(side.read_text(encoding="utf-8"))
                except OSError:
                    values = None
        if values is None or all(abs(v) < 1e-9 for v in values.values()):
            continue
        try:
            im = embedded_jpeg(raw)
            if im:
                features = measure(im)
                FEATURE_CACHE[str(raw.resolve())] = features
                samples.append((features, values))
        except Exception:
            continue
    return samples


def fit_model(samples, model_path, announce=True):
    if len(samples) < 3:
        return None
    n = len(samples)
    mean = {k: sum(s[0][k] for s in samples) / n for k in FEATS}
    std = {k: (sum((s[0][k] - mean[k]) ** 2 for s in samples) / n) ** 0.5 or 1.0 for k in FEATS}
    model = {"n": n, "mean": mean, "std": std, "bias": {}, "w": {}}
    for k in KEYS:
        res = [vals[k] - rule(f, 1.0)[k] for f, vals in samples]
        b = sum(res) / n
        model["bias"][k] = b
        if n >= 10:
            X = [[(f[a] - mean[a]) / std[a] for a in FEATS] for f, _ in samples]
            y = [r - b for r in res]
            lam = 3.0
            A = [[sum(X[i][p] * X[i][q] for i in range(n)) + (lam if p == q else 0)
                  for q in range(len(FEATS))] for p in range(len(FEATS))]
            rhs = [sum(X[i][p] * y[i] for i in range(n)) for p in range(len(FEATS))]
            model["w"][k] = solve(A, rhs)
    if model_path is not None:
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_text(json.dumps(model, indent=1), encoding="utf-8")
    if announce:
        print(f"Learned automatically from {n} preserved Lightroom edit(s) -> {model_path}")
    return model


def model_for_folder(folder, recursive=False, global_path=None, persist=True):
    """Prefer a per-series model learned from existing XMP backups; otherwise use the shared one."""
    folder = Path(folder)
    local_path = folder / "tone_model.json"
    if local_path.exists():
        return json.loads(local_path.read_text(encoding="utf-8"))
    samples = training_samples(folder, recursive)
    if len(samples) >= 3:
        return fit_model(samples, local_path if persist else None, announce=persist)
    global_path = Path(global_path) if global_path else Path(__file__).resolve().parent / "tone_model.json"
    if global_path.exists():
        return json.loads(global_path.read_text(encoding="utf-8"))
    return None


def learn(folder, recursive, model_path):
    samples = training_samples(folder, recursive)
    if len(samples) < 3:
        sys.exit(f"Found only {len(samples)} photos with usable original slider values; need at least 3.")
    model = fit_model(samples, model_path)
    print(("Fitted offsets and feature weights" if len(samples) >= 10 else "Fitted offsets only")
          + f" -> {model_path.resolve()}")
    for key in KEYS:
        print(f"  {key}: average correction to the rules {model['bias'][key]:+.2f}")


# ---------------- xmp helpers ----------------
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


def fmt(k, v):
    return f"{v:+.2f}" if k == "Exposure2012" else f"{int(round(v)):+d}"


def new_sidecar(vals):
    body = "\n".join(f'   crs:{k}="{fmt(k, v)}"' for k, v in vals.items())
    return f"""<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Adobe XMP Core 7.0-c000">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
   xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"
   crs:Version="15.0"
   crs:ProcessVersion="11.0"
{body}
   crs:HasSettings="True"/>
 </rdf:RDF>
</x:xmpmeta>
"""


def iter_files(folder, recursive):
    it = folder.rglob("*") if recursive else folder.glob("*")
    return [p for p in it if p.is_file() and p.suffix.lower() in RAW_EXT]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", nargs="?")
    ap.add_argument("--learn", metavar="FOLDER", help="learn from photos you already edited")
    ap.add_argument("--model", help="optional path to a shared learned model")
    ap.add_argument("--strength", type=float, default=1.0)
    ap.add_argument("--from-auto", action="store_true",
                    help="blend Lightroom's Auto Tone values (already in the sidecar) with the agent's")
    ap.add_argument("--auto-weight", type=float, default=0.5,
                    help="0 = pure Lightroom Auto, 1 = pure agent (default 0.5)")
    ap.add_argument("--agent-exposure", action="store_true",
                    help="in --from-auto mode take Exposure ONLY from the agent (ignore Lightroom's Auto exposure)")
    ap.add_argument("--guard-ev", type=float, default=0.5,
                    help="max distance of Exposure from the agent's value in --from-auto mode (default 0.5)")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--restore", action="store_true")
    a = ap.parse_args()
    if a.learn:
        model_path = (Path(a.model) if a.model else
                      Path(__file__).resolve().parent / "tone_model.json")
        learn(Path(a.learn).expanduser(), a.recursive, model_path)
        return
    if not a.folder:
        ap.error("folder is required")
    folder = Path(a.folder).expanduser()
    if not folder.is_dir():
        sys.exit(f"Folder not found: {folder}")
    model = model_for_folder(folder, a.recursive,
                             Path(a.model) if a.model else None,
                             persist=not a.dry)
    print("Using a learned scene profile." if model else "Using the built-in reference profile.")

    store_path = folder / "tone_original.json"
    store = json.loads(store_path.read_text(encoding="utf-8")) if store_path.exists() else {}
    files = sorted(iter_files(folder, a.recursive))
    if not files:
        sys.exit("No RAW files found.")

    done = 0
    for raw in files:
        key = str(raw.relative_to(folder))
        side = raw.with_suffix(".xmp")
        text = side.read_text(encoding="utf-8") if side.exists() else None

        if a.restore:
            if key in store and text:
                for k in KEYS:
                    old = store[key].get(k)
                    text = set_attr(text, k, old) if old is not None else del_attr(text, k)
                if not a.dry:
                    side.write_text(text, encoding="utf-8")
                print(f"{raw.name}: restored")
                done += 1
            else:
                print(f"{raw.name}: nothing to restore")
            continue

        try:
            f = photo_features(raw)
            if f is None:
                print(f"{raw.name}: no preview found, skipped")
                continue
            vals = protect_clipping(apply_model(model, f, rule(f, a.strength), a.strength), f)
            if a.from_auto:
                src = store[key] if key in store else {k: (get_attr(text, k) if text else None) for k in KEYS}
                if any(src.get(k) is None for k in KEYS):
                    print(f"{raw.name}: skipped - no Lightroom Auto values in the sidecar "
                          f"(apply Auto Tone, then Metadata > Save Metadata to Files)")
                    continue
                auto = {k: float(str(src[k]).replace("+", "")) for k in KEYS}
                if all(abs(v) < 1e-9 for v in auto.values()):
                    print(f"{raw.name}: skipped - all sliders are 0, Auto Tone was not applied")
                    continue
                agent = vals
                w = clamp(a.auto_weight, 0.0, 1.0)
                vals = {k: clamp(auto[k] + w * (agent[k] - auto[k]), *RANGE[k]) for k in KEYS}
                vals["Exposure2012"] = clamp(vals["Exposure2012"], agent["Exposure2012"] - a.guard_ev,
                                             agent["Exposure2012"] + a.guard_ev)
                if a.agent_exposure:
                    vals["Exposure2012"] = agent["Exposure2012"]
                vals = protect_clipping(vals, f)
                print(f"{raw.name}: Auto  Exp {fmt('Exposure2012', auto['Exposure2012'])}, "
                      f"High {fmt('x', auto['Highlights2012'])}, Shad {fmt('x', auto['Shadows2012'])}, "
                      f"White {fmt('x', auto['Whites2012'])}, Black {fmt('x', auto['Blacks2012'])}")
                print(f"{' ' * len(raw.name)}  Agent Exp {fmt('Exposure2012', agent['Exposure2012'])}, "
                      f"High {fmt('x', agent['Highlights2012'])}, Shad {fmt('x', agent['Shadows2012'])}, "
                      f"White {fmt('x', agent['Whites2012'])}, Black {fmt('x', agent['Blacks2012'])}")
        except Exception as e:
            print(f"{raw.name}: error {e}")
            continue
        note = "" if f["has_skin"] else " (no skin: judged by midtones)"
        print(f"{raw.name if not a.from_auto else ' ' * len(raw.name)}{'  Result' if a.from_auto else ''}: Exp {fmt('Exposure2012', vals['Exposure2012'])}, Contr {fmt('x', vals['Contrast2012'])}, "
              f"High {fmt('x', vals['Highlights2012'])}, Shad {fmt('x', vals['Shadows2012'])}, "
              f"White {fmt('x', vals['Whites2012'])}, Black {fmt('x', vals['Blacks2012'])}{note}")
        if a.dry:
            continue
        if key not in store:   # remember what was there before (only the first time)
            store[key] = {k: (get_attr(text, k) if text else None) for k in KEYS}
        if text is None:
            side.write_text(new_sidecar(vals), encoding="utf-8")
        else:
            for k in KEYS:
                text = set_attr(text, k, fmt(k, vals[k]))
            side.write_text(text, encoding="utf-8")
        done += 1

    if not a.dry:
        store_path.write_text(json.dumps(store, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"Done: {done} file(s)" + (" (dry run, nothing written)" if a.dry else ""))


if __name__ == "__main__":
    main()
