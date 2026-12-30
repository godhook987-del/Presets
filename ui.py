# -*- coding: utf-8 -*-
"""Элементы интерфейса: чёткие на любом масштабе Windows, со сглаженными углами."""

import tkinter as tk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageTk


def _enable_dpi():
    """должно выполняться до создания окна; возвращает масштаб экрана"""
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        dc = ctypes.windll.user32.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(dc, 88)
        ctypes.windll.user32.ReleaseDC(0, dc)
        return dpi / 96
    except Exception:
        return 1.0


SCALE = _enable_dpi()


def px(value):
    return int(round(value * SCALE))


BG = "#0b0d12"
PANEL = "#161a25"
FIELD = "#252a3a"
HOVER = "#343a4f"
TEXT = "#ffffff"
MUTED = "#aab0c4"
ACCENT = "#6a59e8"
ACCENT_HOVER = "#5a49d6"
FONT = "Segoe UI"

_cache = {}


def _shape(width, height, radius, color):
    key = (width, height, radius, color)
    if key not in _cache:
        k = 4  # рисуем крупнее и уменьшаем: края получаются гладкими
        image = Image.new("RGBA", (width * k, height * k), color + "00")
        ImageDraw.Draw(image).rounded_rectangle(
            (0, 0, width * k - 1, height * k - 1), radius * k, fill=color + "ff")
        _cache[key] = ImageTk.PhotoImage(image.resize((width, height), Image.LANCZOS))
    return _cache[key]


def round_rect(canvas, x1, y1, x2, y2, r, fill, tags=()):
    width, height = int(x2 - x1), int(y2 - y1)
    if width < 1 or height < 1:
        return None
    r = int(max(0, min(r, width // 2, height // 2)))
    return canvas.create_image(int(x1), int(y1), anchor="nw", tags=tags,
                               image=_shape(width, height, r, fill))


def canvas(parent, width, height, **kw):
    return tk.Canvas(parent, width=width, height=height, bg=parent["bg"],
                     highlightthickness=0, bd=0, **kw)


class Button(tk.Canvas):
    def __init__(self, parent, text, command, primary=False):
        self.font = tkfont.Font(family=FONT, size=11, weight="bold" if primary else "normal")
        super().__init__(parent, width=self.font.measure(text) + px(32), height=px(44),
                         bg=parent["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.text, self.enabled, self.over = text, True, False
        self.color = ACCENT if primary else FIELD
        self.hover = ACCENT_HOVER if primary else HOVER
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Enter>", lambda e: self.set_over(True))
        self.bind("<Leave>", lambda e: self.set_over(False))
        self.bind("<Button-1>", lambda e: self.enabled and command())

    def set_over(self, value):
        self.over = value
        self.draw()

    def enable(self, value):
        self.enabled = value
        self.configure(cursor="hand2" if value else "arrow")
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        fill = self.hover if self.over and self.enabled else self.color
        round_rect(self, 0, 0, w, h, px(10), fill=fill if self.enabled else "#1b1f2c")
        self.create_text(w // 2, h // 2, text=self.text, font=self.font,
                         fill=TEXT if self.enabled else "#6b7188")


class Card(tk.Canvas):
    def __init__(self, parent, title="", pad=16, stretch=False):
        super().__init__(parent, width=px(100), height=px(60), bg=parent["bg"],
                         highlightthickness=0, bd=0)
        self.pad = px(pad)
        self.stretch = stretch  # True: занимает всю высоту, которую дал родитель
        self.body = tk.Frame(self, bg=PANEL)
        self.window = self.create_window(self.pad, self.pad, window=self.body, anchor="nw")
        if title:
            tk.Label(self.body, text=title, bg=PANEL, fg=MUTED,
                     font=(FONT, 10, "bold")).pack(anchor="w", pady=(0, px(6)))
        if not stretch:
            self.body.bind("<Configure>", lambda e: self.configure(
                height=self.body.winfo_reqheight() + 2 * self.pad))
        self.bind("<Configure>", self.resize)

    def resize(self, event):
        self.delete("back")
        round_rect(self, 0, 0, event.width, event.height, px(14), fill=PANEL, tags="back")
        self.tag_lower("back")
        self.itemconfigure(self.window, width=event.width - 2 * self.pad)
        if self.stretch:
            self.itemconfigure(self.window, height=max(1, event.height - 2 * self.pad))


class Field(tk.Canvas):
    def __init__(self, parent, variable, width=200, placeholder=""):
        super().__init__(parent, width=px(width), height=px(44), bg=parent["bg"],
                         highlightthickness=0, bd=0)
        self.entry = tk.Entry(self, textvariable=variable, bg=FIELD, fg=TEXT, relief="flat",
                              insertbackground=TEXT, font=(FONT, 11), width=1)
        self.window = self.create_window(px(12), px(22), window=self.entry, anchor="w")
        self.bind("<Configure>", self.resize)
        if placeholder:
            label = tk.Label(self.entry, text=placeholder, bg=FIELD, fg=MUTED,
                             font=(FONT, 11), bd=0, padx=0, pady=0, cursor="xterm")
            label.bind("<Button-1>", lambda e: self.entry.focus_set())

            def update(*args):
                if variable.get():
                    label.place_forget()
                else:
                    label.place(x=px(4), rely=0.5, anchor="w")

            variable.trace_add("write", update)
            update()

    def resize(self, event):
        self.delete("back")
        round_rect(self, 0, 0, event.width, event.height, px(8), fill=FIELD, tags="back")
        self.tag_lower("back")
        self.itemconfigure(self.window, width=event.width - px(20))


class Toggle(tk.Frame):
    def __init__(self, parent, text, variable):
        super().__init__(parent, bg=parent["bg"], cursor="hand2")
        self.variable = variable
        self.switch = canvas(self, px(40), px(22))
        self.switch.pack(side="left")
        label = tk.Label(self, text=text, bg=parent["bg"], fg=TEXT, font=(FONT, 11))
        label.pack(side="left", padx=px(8))
        for widget in (self, self.switch, label):
            widget.bind("<Button-1>", lambda e: variable.set(not variable.get()))
        variable.trace_add("write", lambda *a: self.draw())
        self.draw()

    def draw(self):
        on = self.variable.get()
        self.switch.delete("all")
        round_rect(self.switch, 0, 0, px(40), px(22), px(11), fill=ACCENT if on else HOVER)
        x = px(21) if on else px(3)
        round_rect(self.switch, x, px(3), x + px(16), px(19), px(8), fill=TEXT)


class Slider(tk.Canvas):
    def __init__(self, parent, variable, text="Сила коррекции"):
        super().__init__(parent, width=px(180), height=px(44), bg=parent["bg"],
                         highlightthickness=0, bd=0, cursor="hand2")
        self.variable, self.text = variable, text
        self.bind("<Configure>", lambda e: self.draw())
        self.bind("<Button-1>", self.move_knob)
        self.bind("<B1-Motion>", self.move_knob)

    def move_knob(self, event):
        share = (event.x - px(8)) / max(1, self.winfo_width() - px(16))
        self.variable.set(round(round(max(0, min(1, share)) * 20) / 20, 2))
        self.draw()

    def draw(self):
        self.delete("all")
        w, value = self.winfo_width(), self.variable.get()
        x = int(px(8) + (w - px(16)) * value)
        self.create_text(0, px(10), text=self.text, anchor="w", fill=MUTED, font=(FONT, 10))
        self.create_text(w, px(10), text=f"{value:.0%}", anchor="e", fill=TEXT,
                         font=(FONT, 10, "bold"))
        round_rect(self, 0, px(29), w, px(35), px(3), fill=FIELD)
        round_rect(self, 0, px(29), x, px(35), px(3), fill=ACCENT)
        round_rect(self, x - px(8), px(24), x + px(8), px(40), px(8), fill=TEXT)


class Stepper(tk.Frame):
    def __init__(self, parent, variable, low=1, high=200):
        super().__init__(parent, bg=parent["bg"])
        self.variable, self.low, self.high = variable, low, high
        Button(self, "−", lambda: self.change(-1)).pack(side="left")
        Field(self, variable, width=80).pack(side="left", padx=px(6))
        Button(self, "+", lambda: self.change(1)).pack(side="left")

    def change(self, delta):
        try:
            value = int(self.variable.get())
        except ValueError:
            value = self.low
        self.variable.set(str(max(self.low, min(self.high, value + delta))))


class Progress(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, width=px(100), height=px(8), bg=parent["bg"],
                         highlightthickness=0, bd=0)
        self.data = {"value": 0, "maximum": 100}
        self.bind("<Configure>", lambda e: self.draw())

    def __setitem__(self, key, value):
        self.data[key] = value
        self.draw()

    def draw(self):
        self.delete("all")
        w = self.winfo_width()
        share = min(1, self.data["value"] / max(1, self.data["maximum"]))
        round_rect(self, 0, 0, w, px(8), px(4), fill=FIELD)
        if share > 0:
            round_rect(self, 0, 0, max(px(8), int(w * share)), px(8), px(4), fill=ACCENT)


def copyable(text):
    """выделение, Ctrl+C и правая кнопка в журнале; возвращает функцию копирования"""
    def copy():
        try:
            value = text.get("sel.first", "sel.last")
        except tk.TclError:  # ничего не выделено: копируем всё
            value = text.get("1.0", "end-1c")
        text.clipboard_clear()
        text.clipboard_append(value)

    def select_all():
        text.tag_add("sel", "1.0", "end-1c")

    def key(event):
        # по коду клавиши, чтобы работало и в русской раскладке
        if event.keycode == 67:
            copy()
        elif event.keycode == 65:
            select_all()
        return "break"

    menu = tk.Menu(text, tearoff=0, bg=FIELD, fg=TEXT, activebackground=ACCENT,
                   font=(FONT, 10))
    menu.add_command(label="Копировать", command=copy)
    menu.add_command(label="Выделить всё", command=select_all)
    text.configure(selectbackground=ACCENT, selectforeground=TEXT,
                   inactiveselectbackground=HOVER, cursor="xterm")
    text.bind("<Button-1>", lambda e: text.focus_set(), add="+")
    text.bind("<Control-KeyPress>", key)
    text.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))
    return copy


def dark_titlebar(root):
    try:
        import ctypes
        root.update_idletasks()
        handle = ctypes.windll.user32.GetParent(root.winfo_id())
        on = ctypes.c_int(1)
        for attribute in (20, 19):  # 19: старые версии Windows 10
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    handle, attribute, ctypes.byref(on), 4) == 0:
                break
        state = root.state()  # перепоказ окна, иначе заголовок не перекрасится
        root.withdraw()
        root.deiconify()
        root.state(state)
    except Exception:
        pass
