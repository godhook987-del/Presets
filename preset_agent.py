# -*- coding: utf-8 -*-
"""
Свет и баланс белого с эталоном из пресета «Агент Кор.xmp».

Свет: значения пресета + (расчёт для кадра - расчёт для эталонного снимка) * сила.
      Эталонный снимок получает ровно значения пресета. При наличии сохранённых исходных
      XMP папка автоматически обучает профиль для своей серии.
      Сила 0 = значения пресета на всех кадрах.
Баланс белого: Temperature и Tint берутся из пресета.
"""
import argparse
import json
import sys
from pathlib import Path
import re

import tone_agent as tone

HERE = Path(__file__).resolve().parent
PRESET = HERE / "Агент Кор.xmp"
CACHE = HERE / "preset_reference.json"
DEFAULT_REFERENCE = Path(r"E:\День рождения Людмилы 19.12.26\KM7A2868.CR3")
STORE = "preset_original.json"


def preset_value(text, key):
    """значение в виде атрибута crs:X="..." или элемента <crs:X>...</crs:X>"""
    m = re.search(r'crs:%s="([^"]*)"' % key, text) or re.search(r"<crs:%s>([^<]*)</crs:%s>" % (key, key), text)
    if not m:
        sys.exit(f"В пресете нет значения {key}")
    return float(m.group(1))


def reference_base(model=None):
    """что правила tone_agent посчитали бы для эталонного снимка"""
    if model is None and CACHE.exists():
        return json.loads(CACHE.read_text(encoding="utf-8"))
    if not DEFAULT_REFERENCE.exists():
        if CACHE.exists():
            return json.loads(CACHE.read_text(encoding="utf-8"))
        sys.exit(f"Не найден эталонный снимок: {DEFAULT_REFERENCE}")
    im = tone.embedded_jpeg(DEFAULT_REFERENCE)
    if im is None:
        sys.exit("В эталонном снимке нет превью.")
    features = tone.measure(im)
    base = tone.apply_model(model, features, tone.rule(features)) if model else tone.rule(features)
    if model is None:
        CACHE.write_text(json.dumps(base, indent=1), encoding="utf-8")
    return base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--strength", type=float, default=1.0)
    ap.add_argument("--no-wb", action="store_true")
    ap.add_argument("--no-tone", action="store_true")
    ap.add_argument("--tint-only", action="store_true")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--restore", action="store_true")
    a = ap.parse_args()

    folder = Path(a.folder)
    if not folder.is_dir():
        sys.exit(f"Папка не найдена: {folder}")
    store_path = folder / STORE
    store = json.loads(store_path.read_text(encoding="utf-8")) if store_path.exists() else {}
    files = sorted(tone.iter_files(folder, a.recursive))
    # только RAW: у JPEG и DNG настройки лежат внутри файла, а не в .xmp
    files = [p for p in files if p.suffix.lower() not in {".jpg", ".jpeg", ".dng"}]
    if not files:
        sys.exit("RAW-файлы не найдены.")

    preset, base = {}, {}
    model = None
    if not a.restore:
        text = PRESET.read_text(encoding="utf-8-sig")
        if not a.no_tone:
            model = tone.model_for_folder(folder, a.recursive, persist=not a.dry)
            if model:
                print(f"Профиль света: {model.get('n', 'общий')} сохранённых обработок.")
            preset = {k: preset_value(text, k) for k in tone.KEYS}
            base = reference_base(model)
        temp, tint = preset_value(text, "Temperature"), preset_value(text, "Tint")

    done = 0
    for raw in files:
        key = str(raw.relative_to(folder))
        side = raw.with_suffix(".xmp")
        try:
            text = side.read_text(encoding="utf-8") if side.exists() else None

            if a.restore:
                if key not in store or text is None:
                    print(f"{raw.name}: возвращать нечего")
                    continue
                for k, old in store[key].items():
                    text = tone.set_attr(text, k, old) if old is not None else tone.del_attr(text, k)
                if not a.dry:
                    side.write_text(text, encoding="utf-8")
                print(f"{raw.name}: возвращено")
                done += 1
                continue

            new = {}
            if not a.no_tone:
                features = tone.photo_features(raw)
                if features is None:
                    print(f"{raw.name}: нет превью, пропущен")
                    continue
                current = tone.apply_model(model, features, tone.rule(features)) if model else tone.rule(features)
                for k in tone.KEYS:
                    value = preset[k] + a.strength * (current[k] - base[k])
                    new[k] = tone.fmt(k, tone.clamp(value, *tone.RANGE[k]))
            if not a.no_wb:
                new["WhiteBalance"] = "Custom"
                new["Tint"] = f"{int(tint):+d}"
                if not a.tint_only:
                    new["Temperature"] = str(int(temp))

            print(f"{raw.name}: " + ", ".join(
                f"{k.replace('2012', '')} {v}" for k, v in new.items() if k != "WhiteBalance"))
            if a.dry:
                continue

            # прежние значения сохраняются ДО записи, только в первый раз для каждого поля
            saved = store.setdefault(key, {})
            for k in new:
                if k not in saved:
                    saved[k] = tone.get_attr(text, k) if text else None
            store_path.write_text(json.dumps(store, indent=1, ensure_ascii=False), encoding="utf-8")

            if text is None:
                text = tone.new_sidecar({})
            for k, v in new.items():
                text = tone.set_attr(text, k, v)
            side.write_text(text, encoding="utf-8")
            done += 1
        except Exception as e:
            print(f"{raw.name}: ошибка {e}")

    print(f"Готово: {done} файл(ов)" + (" (пробный запуск, ничего не записано)" if a.dry else ""))


if __name__ == "__main__":
    main()
