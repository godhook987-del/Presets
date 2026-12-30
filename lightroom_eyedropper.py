# -*- coding: utf-8 -*-
"""Click a detected neutral patch in Lightroom Classic's currently shown photo."""
from __future__ import annotations

import argparse
import ctypes
import sys
import time
from ctypes import wintypes
from pathlib import Path

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageGrab
except ImportError as exc:
    raise SystemExit(f"Нужны NumPy и Pillow для пипетки Lightroom: {exc}")

import wb_agent

user32 = ctypes.windll.user32
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                               wintypes.DWORD, ctypes.c_size_t]
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]


def dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def find_lightroom_window():
    found = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        size = user32.GetWindowTextLengthW(hwnd)
        if not size:
            return True
        title = ctypes.create_unicode_buffer(size + 1)
        user32.GetWindowTextW(hwnd, title, size + 1)
        text = title.value
        # Lightroom's window title varies by catalog; some versions show only
        # "Lightroom Classic" without the longer Adobe product prefix.
        if "Lightroom Classic" in text:
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                found.append((hwnd, text, rect.left, rect.top, rect.right, rect.bottom))
        return True

    user32.EnumWindows(callback_type(visit), 0)
    if len(found) != 1:
        raise RuntimeError(f"Ожидалось одно окно Lightroom Classic, найдено: {len(found)}")
    return found[0]


def capture_lightroom_window(hwnd):
    """Capture the current window using physical virtual-desktop coordinates.

    ImageGrab(all_screens=True) includes monitors left/above the primary display.
    GetWindowRect uses screen coordinates, so translate by the virtual-screen origin
    before cropping. Re-read the rect for every capture because Develop can relayout.
    """
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise RuntimeError("Не удалось получить координаты окна Lightroom")
    shot = ImageGrab.grab(all_screens=True).convert("RGB")
    virtual_left = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    virtual_top = user32.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
    # GetWindowRect may include a few pixels of the invisible DWM resize
    # border outside the physical desktop (for example -21,-19 at the top-left).
    # Clip that border to the captured virtual desktop instead of rejecting an
    # otherwise valid maximized Lightroom window.
    raw_box = (rect.left - virtual_left, rect.top - virtual_top,
               rect.right - virtual_left, rect.bottom - virtual_top)
    box = (max(0, raw_box[0]), max(0, raw_box[1]),
           min(shot.width, raw_box[2]), min(shot.height, raw_box[3]))
    if box[2] <= box[0] or box[3] <= box[1]:
        raise RuntimeError(
            f"Окно Lightroom не пересекается со снимком экрана: {raw_box}, "
            f"размер снимка {shot.width}×{shot.height}; клик отменён")
    # Return the physical desktop coordinate of the crop's top-left corner.
    # This is the correct origin for converting photo-local coordinates to
    # SetCursorPos coordinates after clipping.
    origin_x = virtual_left + box[0]
    origin_y = virtual_top + box[1]
    return shot.crop(box), rect, origin_x, origin_y


def ensure_lightroom_foreground(hwnd):
    """Do not send keyboard or mouse input to another foreground application."""
    if user32.GetForegroundWindow() != hwnd:
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.25)
    if user32.GetForegroundWindow() != hwnd:
        raise RuntimeError("Окно Lightroom не стало активным; клик отменён")


def center_run(rgb_line, background, center, min_length, threshold=28):
    """Return the photo-colored run near the center of one screen scanline."""
    distance = np.sqrt(np.sum((rgb_line.astype(np.float32) - background) ** 2, axis=1))
    indexes = np.flatnonzero(distance > threshold)
    if not len(indexes):
        return None
    groups = np.split(indexes, np.flatnonzero(np.diff(indexes) > 5) + 1)
    runs = [(int(g[0]), int(g[-1])) for g in groups if len(g) >= min_length]
    containing = [run for run in runs if run[0] <= center <= run[1]]
    if containing:
        return max(containing, key=lambda run: run[1] - run[0])
    near = [run for run in runs if min(abs(center - run[0]), abs(center - run[1])) < min_length]
    return min(near, key=lambda run: min(abs(center - run[0]), abs(center - run[1]))) if near else None


def visible_photo_bounds(screen):
    """Find the photo inside Lightroom's central image workspace."""
    pixels = np.asarray(screen.convert("RGB"), dtype=np.uint8)
    height, width = pixels.shape[:2]
    # Exclude Lightroom's Navigator, right controls, header and filmstrip first.
    # Those UI areas contain many colors and made a global background estimate
    # expand the detected photo to almost the whole application window.
    roi_left = round(width * 0.18)
    roi_top = round(height * 0.12)
    roi_right = round(width * 0.78)
    roi_bottom = round(height * 0.78)
    roi = pixels[roi_top:roi_bottom, roi_left:roi_right]
    roi_height, roi_width = roi.shape[:2]
    cy, cx = roi_height // 2, roi_width // 2
    # These samples are in the side-panel margins of the central workspace.
    sample_x = (max(1, round(roi_width * 0.03)),
                min(roi_width - 2, round(roi_width * 0.97)))
    bg_samples = np.concatenate([
        roi[max(0, cy - 2):cy + 3, max(0, x - 2):x + 3].reshape(-1, 3)
        for x in sample_x
    ], axis=0)
    background = np.median(bg_samples, axis=0)
    canvas_center_x = cx

    x_runs = []
    for y in np.linspace(roi_height * 0.30, roi_height * 0.70, 9).astype(int):
        run = center_run(roi[y], background, canvas_center_x,
                         max(30, round(roi_width * 0.12)), threshold=22)
        if run:
            x_runs.append(run)
    y_runs = []
    for x in np.linspace(cx - roi_width * 0.06,
                         cx + roi_width * 0.06, 9).astype(int):
        run = center_run(roi[:, x], background, cy,
                         max(30, round(roi_height * 0.12)), threshold=22)
        if run:
            y_runs.append(run)
    if len(x_runs) < 3 or len(y_runs) < 3:
        raise RuntimeError("Не распознал границы фото в окне Lightroom "
                           f"({len(x_runs)}/9 горизонтальных, {len(y_runs)}/9 вертикальных проб); "
                           "клик отменён")

    # Use medians across scanlines so a dark branch or bright object at the edge
    # cannot pull the rectangle toward the center.
    left = roi_left + int(np.median([r[0] for r in x_runs]))
    right = roi_left + int(np.median([r[1] for r in x_runs]))
    top = roi_top + int(np.median([r[0] for r in y_runs]))
    bottom = roi_top + int(np.median([r[1] for r in y_runs]))
    area = max(0, right - left) * max(0, bottom - top)
    ratio = area / max(1, width * height)
    if ratio < 0.015 or ratio > 0.88:
        raise RuntimeError(f"Размер найденной области {right-left}×{bottom-top} "
                           f"({ratio:.1%}) не похож на фото Lightroom; клик отменён")
    return left, top, right + 1, bottom + 1


def click_key(vk):
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, 2, 0)


def mouse_click(x, y):
    if not user32.SetCursorPos(int(x), int(y)):
        raise RuntimeError("Не удалось переместить указатель к точке на фото")
    time.sleep(0.15)
    point = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        raise RuntimeError("Не удалось проверить положение указателя; клик отменён")
    if (point.x, point.y) != (int(x), int(y)):
        raise RuntimeError(
            f"Указатель оказался в ({point.x}, {point.y}), "
            f"ожидалось ({int(x)}, {int(y)}); клик отменён")
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
    time.sleep(0.06)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("folder", type=Path, help="Папка с RAW, открытыми в Lightroom")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--diagnostic", action="store_true",
                    help="Save an annotated screenshot and do not click")
    args = ap.parse_args()
    folder = args.folder.expanduser().resolve()
    if not folder.is_dir():
        raise SystemExit(f"Папка не найдена: {folder}")

    dpi_aware()
    hwnd, title, left, top, right, bottom = find_lightroom_window()
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    ensure_lightroom_foreground(hwnd)

    # Switch to Develop and activate the WB Selector BEFORE measuring the photo.
    # Both actions can change the central workspace layout; old coordinates must
    # never be reused after a module/tool transition.
    click_key(0x44)  # D: Develop
    time.sleep(0.9)
    ensure_lightroom_foreground(hwnd)
    click_key(0x57)  # W: White Balance Selector
    time.sleep(0.45)
    ensure_lightroom_foreground(hwnd)

    # Capture only after the UI has settled, and use the fresh window rectangle.
    screen, rect, capture_origin_x, capture_origin_y = capture_lightroom_window(hwnd)
    x0, y0, x1, y1 = visible_photo_bounds(screen)
    photo = screen.crop((x0, y0, x1, y1))
    # Floors can look neutral despite reflected light; keep the existing upper
    # 55% selection rule unchanged.
    neutral = wb_agent.measure_neutral(photo, max_y_ratio=0.55)
    if neutral is None:
        raise RuntimeError("На текущем фото не найден достаточно большой нейтральный участок без пересвета")
    px, py = neutral["point"]
    screen_x = round(capture_origin_x + x0 + px * max(1, photo.width - 1))
    screen_y = round(capture_origin_y + y0 + py * max(1, photo.height - 1))
    photo_left, photo_top = capture_origin_x + x0, capture_origin_y + y0
    photo_right, photo_bottom = capture_origin_x + x1, capture_origin_y + y1
    if not (photo_left <= screen_x < photo_right and
            photo_top <= screen_y < photo_bottom):
        raise RuntimeError("Рассчитанная точка вне фото Lightroom; клик отменён")

    # Recheck foreground and bounds immediately before injecting the click.
    ensure_lightroom_foreground(hwnd)
    current_rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(current_rect)):
        raise RuntimeError("Не удалось повторно проверить окно Lightroom; клик отменён")
    if not (current_rect.left <= screen_x < current_rect.right and
            current_rect.top <= screen_y < current_rect.bottom):
        raise RuntimeError("Окно Lightroom переместилось после снимка; клик отменён")

    print(f"Фото на экране: {photo.width}×{photo.height}")
    print(f"Нейтральная точка: {px:.3f}, {py:.3f} ({neutral['coverage']:.1%} покрытие)")
    print(f"Координаты клика: ({screen_x}, {screen_y})")
    if args.diagnostic:
        # Draw in the captured-window coordinate system. No mouse movement or click
        # is performed in diagnostic mode, so the image shows exactly what the
        # detector saw before any interaction with Lightroom.
        annotated = screen.copy()
        draw = ImageDraw.Draw(annotated)
        local_x = screen_x - capture_origin_x
        local_y = screen_y - capture_origin_y
        draw.rectangle((x0, y0, x1 - 1, y1 - 1), outline=(0, 220, 80), width=4)
        radius = 14
        draw.ellipse((local_x - radius, local_y - radius,
                      local_x + radius, local_y + radius),
                     outline=(255, 40, 40), width=4)
        draw.line((local_x - 28, local_y, local_x + 28, local_y),
                  fill=(255, 40, 40), width=3)
        draw.line((local_x, local_y - 28, local_x, local_y + 28),
                  fill=(255, 40, 40), width=3)
        output = folder / "lightroom_eyedropper_diagnostic.png"
        annotated.save(output)
        print(f"Окно Lightroom: ({rect.left}, {rect.top})–({rect.right}, {rect.bottom})")
        print(f"Начало снимка экрана: ({capture_origin_x}, {capture_origin_y})")
        print(f"Границы фото в снимке: ({x0}, {y0})–({x1}, {y1})")
        print(f"Точка на снимке окна: ({local_x}, {local_y})")
        print(f"Диагностический снимок сохранён: {output}")
        print("РЕЖИМ ДИАГНОСТИКИ: клик не выполнялся.")
        return
    mouse_click(screen_x, screen_y)
    print("Команда клика отправлена в Lightroom. Проверь, что пипетка приняла точку.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Ошибка пипетки: {exc}", file=sys.stderr)
        sys.exit(2)
