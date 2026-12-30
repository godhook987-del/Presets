# -*- coding: utf-8 -*-
"""Read current Lightroom Classic develop settings from its active catalog."""

import os
import re
import sqlite3
from pathlib import Path


def active_catalog():
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    prefs = appdata / "Adobe" / "Lightroom" / "Preferences"
    names = ("Lightroom Classic CC 7 Startup Preferences.agprefs",
             "Lightroom Classic CC 7 Preferences.agprefs")
    for name in names:
        path = prefs / name
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matches = re.findall(r'libraryToLoad\d+\s*=\s*"([^"]+\.lrcat)"', text,
                             flags=re.IGNORECASE)
        for value in matches:
            catalog = Path(value)
            if catalog.exists():
                return catalog

    fallback = Path.home() / "Pictures" / "Lightroom"
    candidates = list(fallback.glob("*.lrcat")) if fallback.exists() else []
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


def _number(text, key):
    if not text:
        return None
    pattern = (r"(?m)^\s*" + re.escape(key) +
               r"\s*=\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,?")
    match = re.search(pattern, text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def settings_for_folder(folder):
    """Return current Lightroom settings keyed by RAW path relative to folder.

    The catalog is opened read-only. Missing values or an unavailable catalog produce
    an empty mapping so callers can fall back to XMP and the project preset.
    """
    folder = Path(folder).resolve()
    catalog = active_catalog()
    if catalog is None:
        return {}
    try:
        uri = catalog.as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=1)
        db.execute("PRAGMA query_only=ON")
        rows = db.execute("""
            SELECT r.absolutePath, f.baseName, f.extension, af.pathFromRoot,
                   d.whiteBalance, d.text
            FROM Adobe_images AS a
            JOIN AgLibraryFile AS f ON a.rootFile=f.id_local
            JOIN AgLibraryFolder AS af ON f.folder=af.id_local
            JOIN AgLibraryRootFolder AS r ON af.rootFolder=r.id_local
            LEFT JOIN Adobe_imageDevelopSettings AS d
                   ON d.id_local=a.developSettingsIDCache
            WHERE lower(f.extension) IN
                  ('cr3','cr2','crw','nef','nrw','arw','raf','orf','rw2','dng',
                   'pef','srw','3fr','iiq')
        """).fetchall()
        db.close()
    except (OSError, sqlite3.Error):
        return {}

    result = {}
    folder_norm = os.path.normcase(str(folder))
    for root, basename, extension, rel_folder, white_balance, text in rows:
        path = Path(root) / (rel_folder or "") / f"{basename}.{extension}"
        resolved = path.resolve()
        parent_norm = os.path.normcase(str(resolved.parent))
        if parent_norm != folder_norm and folder_norm not in parent_norm + os.sep:
            continue
        try:
            key = str(resolved.relative_to(folder))
        except ValueError:
            continue
        result[key] = {
            "Temperature": _number(text, "Temperature"),
            "Tint": _number(text, "Tint"),
            "Exposure2012": _number(text, "Exposure2012"),
            "Contrast2012": _number(text, "Contrast2012"),
            "Highlights2012": _number(text, "Highlights2012"),
            "Shadows2012": _number(text, "Shadows2012"),
            "Whites2012": _number(text, "Whites2012"),
            "Blacks2012": _number(text, "Blacks2012"),
            "WhiteBalance": white_balance,
        }
    return result
