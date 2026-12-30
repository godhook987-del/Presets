# -*- coding: utf-8 -*-
"""
Баланс белого по вашему вкусу.

remember  запомнить исходные Temp/Tint (ДО ручной настройки)
learn     сравнить с вашими ручными значениями и вычислить «ваш» цвет кожи
check     показать, что будет сделано
apply     записать (кадры, настроенные вручную, не трогаются)
undo      вернуть исходный баланс там, где его менял этот агент
"""
import argparse
import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import wb_agent as wb

HERE = Path(__file__).resolve().parent
MODEL = HERE / "wb_model.json"
STATE = "wb_learn.json"


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def current_wb(side):
    if not side.exists():
        return None
    text = side.read_text(encoding="utf-8")
    temp, tint = wb.get_attr(text, "Temperature"), wb.get_attr(text, "Tint")
    if temp is None or tint is None:
        return None
    return {"wb": wb.get_attr(text, "WhiteBalance") or "As Shot",
            "temp": int(float(temp)), "tint": wb.parse_tint(tint)}


def differs(a, b):
    return abs(a["temp"] - b["temp"]) >= 50 or abs(a["tint"] - b["tint"]) >= 1


def write_wb(side, mode, temp, tint):
    text = side.read_text(encoding="utf-8")
    text = wb.set_attr(text, "WhiteBalance", mode)
    text = wb.set_attr(text, "Temperature", str(temp))
    text = wb.set_attr(text, "Tint", f"{tint:+d}")
    side.write_text(text, encoding="utf-8")


def skin(raw):
    im = wb.embedded_jpeg(raw)
    return wb.measure_skin(im) if im else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["remember", "learn", "check", "apply", "undo"])
    ap.add_argument("folder")
    ap.add_argument("--recursive", action="store_true")
    a = ap.parse_args()

    folder = Path(a.folder)
    if not folder.is_dir():
        sys.exit(f"Папка не найдена: {folder}")
    items = folder.rglob("*") if a.recursive else folder.glob("*")
    files = sorted(p for p in items
                   if p.is_file() and p.suffix.lower() in wb.RAW_EXT and p.suffix.lower() != ".dng")
    if not files:
        sys.exit("RAW-файлы не найдены.")

    state_path = folder / STATE
    state = load(state_path)
    model = load(MODEL)

    if a.action == "remember":
        # если другие агенты уже меняли баланс, берём сохранённые ими исходные значения
        by_wb = load(folder / "wb_original.json")
        by_preset = load(folder / "preset_original.json")
        added = 0
        for raw in files:
            key = str(raw.relative_to(folder))
            if key in state:
                continue
            value = current_wb(raw.with_suffix(".xmp"))
            if value is None:
                continue
            if key in by_wb:
                o = by_wb[key]
                value = {"wb": o["wb"], "temp": int(o["temp"]), "tint": wb.parse_tint(o["tint"])}
            elif by_preset.get(key, {}).get("Tint") is not None:
                o = by_preset[key]
                value = {"wb": o.get("WhiteBalance") or "As Shot",
                         "temp": int(float(o.get("Temperature") or value["temp"])),
                         "tint": wb.parse_tint(o["Tint"])}
            state[key] = {"shot": value}
            added += 1
        save(state_path, state)
        print(f"Запомнено: {added}. Всего в памяти: {len(state)} из {len(files)}.")
        if len(state) < len(files):
            print("Для остальных нет .xmp с балансом: в Lightroom выделите всё и нажмите Ctrl+S.")
        return

    if not state:
        sys.exit("Сначала нажмите «Запомнить исходные».")

    if a.action == "learn":
        samples = model.get("samples", {})
        for raw in files:
            key = str(raw.relative_to(folder))
            now = current_wb(raw.with_suffix(".xmp"))
            if key not in state or now is None:
                continue
            shot, written = state[key]["shot"], state[key].get("written")
            if not differs(now, shot) or (written and not differs(now, written)):
                continue
            meas = skin(raw)
            if meas is None:
                print(f"{raw.name}: кожа не найдена, не учитываю")
                continue
            d_mired = 1e6 / now["temp"] - 1e6 / shot["temp"]
            d_tint = now["tint"] - shot["tint"]
            samples[str(raw)] = [meas["rb"] * math.exp(-d_mired * wb.K_PER_MIRED),
                                 meas["g"] * math.exp(-d_tint / wb.TINT_GAIN)]
            print(f"{raw.name}: учтён ({now['temp']} / {now['tint']:+d})")
        if len(samples) < 3:
            sys.exit(f"Примеров: {len(samples)}. Нужно минимум 3, лучше 15-20. "
                     "Настройте баланс вручную и нажмите Ctrl+S в Lightroom.")
        model = {"samples": samples,
                 "skin_rb": wb.median([v[0] for v in samples.values()]),
                 "skin_g": wb.median([v[1] for v in samples.values()])}
        save(MODEL, model)
        print(f"Обучено на {len(samples)} кадрах.")
        return

    if a.action in ("check", "apply") and "skin_rb" not in model:
        sys.exit("Сначала нажмите «Учить баланс».")

    done = 0
    for raw in files:
        key = str(raw.relative_to(folder))
        side = raw.with_suffix(".xmp")
        now = current_wb(side)
        if key not in state or now is None:
            continue
        shot, written = state[key]["shot"], state[key].get("written")
        ours = written is not None and not differs(now, written)

        if a.action == "undo":
            if ours:
                write_wb(side, shot["wb"], shot["temp"], shot["tint"])
                del state[key]["written"]
                save(state_path, state)
                done += 1
                print(f"{raw.name}: возвращено {shot['temp']} / {shot['tint']:+d}")
            continue

        if differs(now, shot) and not ours:
            print(f"{raw.name}: настроен вручную, не трогаю")
            continue
        meas = skin(raw)
        if meas is None:
            print(f"{raw.name}: кожа не найдена, не трогаю")
            continue
        rule = SimpleNamespace(skin_rb=model["skin_rb"], skin_g=model["skin_g"], strength=1.0,
                               max_mired=60, max_tint=25, tint_only=False)
        temp, tint = wb.decide(meas, shot["temp"], shot["tint"], rule)
        print(f"{raw.name}: {shot['temp']} / {shot['tint']:+d}  ->  {temp} / {tint:+d}")
        if a.action == "apply":
            state[key]["written"] = {"temp": temp, "tint": tint}
            save(state_path, state)
            write_wb(side, "Custom", temp, tint)
            done += 1

    print(f"Готово: изменено {done}.")


if __name__ == "__main__":
    main()
