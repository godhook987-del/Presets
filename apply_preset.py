# -*- coding: utf-8 -*-
"""Переносит из «Агент Кор.xmp» на RAW в папке ТОЛЬКО кривые, HSL и калибровку."""
import argparse
import copy
import io
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRESET = HERE / "Агент Кор.xmp"
BACKUP = "preset_full_backup.json"
RAW_EXT = {".cr3", ".cr2", ".crw", ".nef", ".nrw", ".arw", ".raf", ".orf", ".rw2", ".pef", ".srw", ".3fr", ".iiq"}

CRS = "http://ns.adobe.com/camera-raw-settings/1.0/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
def wanted(name):
    """кривые, HSL и калибровка; свет, баланс белого, профиль и резкость не трогаются"""
    return (name.startswith(("ToneCurve", "Parametric", "HueAdjustment",
                             "SaturationAdjustment", "LuminanceAdjustment"))
            or name in {"CurveRefineSaturation", "ShadowTint", "RedHue", "RedSaturation",
                        "GreenHue", "GreenSaturation", "BlueHue", "BlueSaturation"})

EMPTY = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}">'
         f'<rdf:Description rdf:about=""/></rdf:RDF></x:xmpmeta>')


def parse(data):
    for _, (prefix, uri) in ET.iterparse(io.BytesIO(data), events=["start-ns"]):
        try:
            ET.register_namespace(prefix, uri)
        except ValueError:
            pass
    return ET.fromstring(data)


def preset_settings():
    """простые значения и сложные блоки (кривая, профиль) из пресета"""
    root = parse(PRESET.read_bytes())
    simple, blocks = {}, []
    for desc in root.iter(f"{{{RDF}}}Description"):
        for name, value in desc.attrib.items():
            if name.startswith(f"{{{CRS}}}"):
                simple[name.split("}")[1]] = value
        for child in desc:
            if not child.tag.startswith(f"{{{CRS}}}"):
                continue
            name = child.tag.split("}")[1]
            if len(child) == 0 and not child.attrib:
                simple[name] = (child.text or "").strip()
            else:
                blocks.append(child)
    simple = {k: v for k, v in simple.items() if wanted(k)}
    blocks = [b for b in blocks if wanted(b.tag.split("}")[1])]
    if not simple and not blocks:
        sys.exit("В пресете нет кривых, HSL и калибровки.")
    simple["HasSettings"] = "True"
    return simple, blocks


def merge(data, simple, blocks):
    ET.register_namespace("x", "adobe:ns:meta/")
    ET.register_namespace("rdf", RDF)
    ET.register_namespace("crs", CRS)
    root = parse(data)
    descriptions = list(root.iter(f"{{{RDF}}}Description"))
    # верхние Description (вложенные в блоки профиля не трогаем)
    rdf = root if root.tag == f"{{{RDF}}}RDF" else root.find(f"{{{RDF}}}RDF")
    top = rdf.findall(f"{{{RDF}}}Description") if rdf is not None else descriptions
    names = {f"{{{CRS}}}{k}" for k in simple} | {b.tag for b in blocks}
    for desc in top:
        for name in list(desc.attrib):
            if name in names:
                del desc.attrib[name]
        for child in list(desc):
            if child.tag in names:
                desc.remove(child)
    target = top[0]
    for key, value in simple.items():
        target.set(f"{{{CRS}}}{key}", value)
    for block in blocks:
        target.append(copy.deepcopy(block))
    return ET.tostring(root, encoding="unicode")


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--restore", action="store_true")
    a = ap.parse_args()

    folder = Path(a.folder)
    if not folder.is_dir():
        sys.exit(f"Папка не найдена: {folder}")
    items = folder.rglob("*") if a.recursive else folder.glob("*")
    files = sorted(p for p in items if p.is_file() and p.suffix.lower() in RAW_EXT)
    if not files:
        sys.exit("RAW-файлы не найдены.")

    backup_path = folder / BACKUP
    backup = load(backup_path)
    learn_path = folder / "wb_learn.json"
    learn = load(learn_path)
    if not a.restore:
        simple, blocks = preset_settings()

    done = 0
    for raw in files:
        key = str(raw.relative_to(folder))
        side = raw.with_suffix(".xmp")
        try:
            if a.restore:
                if key not in backup:
                    print(f"{raw.name}: возвращать нечего")
                    continue
                if backup[key] is None:
                    side.unlink(missing_ok=True)
                else:
                    side.write_bytes(backup[key].encode("utf-8"))
                del backup[key]
                save(backup_path, backup)
                if key in learn:
                    learn[key].pop("written", None)
                    save(learn_path, learn)
                print(f"{raw.name}: возвращено")
                done += 1
                continue

            old = side.read_bytes().decode("utf-8") if side.exists() else None
            # новому .xmp нужна версия процесса; в готовом она не меняется
            values = simple if old else dict(simple, ProcessVersion="15.4")
            new = merge(old.encode("utf-8") if old else EMPTY.encode("utf-8"), values, blocks)

            if key not in backup:  # прежний файл сохраняется до записи
                backup[key] = old
                save(backup_path, backup)
            side.write_bytes(new.encode("utf-8"))

            # чтобы обучение баланса не приняло баланс пресета за вашу ручную правку
            if key in learn and "Temperature" in simple and "Tint" in simple:
                learn[key]["written"] = {"temp": int(float(simple["Temperature"])),
                                         "tint": int(float(simple["Tint"]))}
                save(learn_path, learn)
            print(f"{raw.name}: пресет применён")
            done += 1
        except Exception as e:
            print(f"{raw.name}: ошибка {e}")

    print(f"Готово: {done} файл(ов)")


if __name__ == "__main__":
    main()
