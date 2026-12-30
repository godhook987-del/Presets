# -*- coding: utf-8 -*-
"""Компактное окно «Агент Кор». Агенты запускаются как отдельные скрипты."""

import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

import ui
from ui import BG, PANEL, FIELD, TEXT, MUTED, ACCENT, ACCENT_HOVER, HOVER, FONT, px

HERE = Path(__file__).resolve().parent
TITLE = "Агент Кор"
OK_COLOR = "#5fd38d"
ERROR_COLOR = "#ff8a8a"
EMPTY_LOG = ("Здесь появится ход работы.\n\n"
             "Начните так: выберите папку с RAW, затем вкладку и действие.")
TIPS = {
    "Проверить": "Показать новые значения, ничего не записывая",
    "3. Проверить": "Показать новые значения, ничего не записывая",
    "Применить пресет": "Добавить кривые, HSL и калибровку на RAW в папке",
    "Учить свет": "Необязательно: создать общий профиль из папки с готовыми обработками",
    "1. Запомнить": "Сохранить баланс до ручной настройки",
}


def tooltip(widget, text):
    tip = []

    def hide(event=None):
        while tip:
            tip.pop().destroy()

    def show(event):
        hide()
        window = tk.Toplevel(widget)
        window.overrideredirect(True)
        window.geometry(f"+{event.x_root + px(12)}+{event.y_root + px(18)}")
        tk.Label(window, text=text, bg=HOVER, fg=TEXT, font=(FONT, 10),
                 padx=px(8), pady=px(4)).pack()
        tip.append(window)

    widget.bind("<Enter>", show, add="+")
    widget.bind("<Leave>", hide, add="+")
    widget.bind("<Button-1>", hide, add="+")


class App:
    def __init__(self, root):
        self.root = root
        self.messages = queue.Queue()
        self.busy = False
        self.buttons = []

        root.title(TITLE)
        root.geometry(f"{px(820)}x{px(620)}")
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)

        page = tk.Frame(root, bg=BG, padx=px(16), pady=px(16))
        page.pack(fill="both", expand=True)

        # папка
        row = tk.Frame(page, bg=BG)
        row.pack(fill="x")
        self.folder = tk.StringVar()
        ui.Button(row, "Выбрать папку", self.choose).pack(side="right")
        ui.Field(row, self.folder, placeholder="Папка с RAW: выберите или вставьте путь").pack(
            side="left", fill="x", expand=True, padx=(0, px(8)))
        self.recursive = self.toggle(page, "Включая вложенные папки", False)

        # вкладки
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x", pady=(px(16), px(8)))
        card = ui.Card(page)
        card.pack(fill="x")
        panel = card.body
        self.tabs = []
        for name, build in (("Пресет", self.tab_preset), ("Свет и баланс", self.tab_adjust),
                            ("Обучение баланса", self.tab_learn)):
            frame = tk.Frame(panel, bg=PANEL)
            build(frame)
            index = len(self.tabs)
            button = ui.Button(bar, name, lambda i=index: self.show(i))
            button.pack(side="left", padx=(0, px(8)))
            self.tabs.append((button, frame))
        self.show(0)

        # состояние и журнал
        self.status = tk.StringVar(value="Выберите папку с RAW")
        status_row = tk.Frame(page, bg=BG)
        status_row.pack(fill="x", pady=(px(16), px(8)))
        ui.Button(status_row, "Копировать журнал", lambda: self.copy_log()).pack(side="right")
        self.status_label = tk.Label(status_row, textvariable=self.status, bg=BG, fg=TEXT,
                                     anchor="w", font=(FONT, 11, "bold"))
        self.status_label.pack(side="left", fill="x", expand=True)
        journal = ui.Card(page, stretch=True)
        journal.pack(fill="both", expand=True)
        self.log = tk.Text(journal.body, height=1, wrap="word", state="disabled", bg=PANEL,
                           fg=MUTED, relief="flat", bd=0, highlightthickness=0, font=(FONT, 10))
        self.log.pack(fill="both", expand=True)
        self.copy_log = ui.copyable(self.log)
        self.log.configure(state="normal")
        self.log.insert("end", EMPTY_LOG)
        self.log.configure(state="disabled")
        self.poll()

    # ---------- построение ----------
    def toggle(self, parent, text, value, **pack):
        var = tk.BooleanVar(value=value)
        ui.Toggle(parent, text, var).pack(**(pack or {"anchor": "w", "pady": (px(8), 0)}))
        return var

    def hint(self, parent, text):
        tk.Label(parent, text=text, bg=PANEL, fg=MUTED, font=(FONT, 10), anchor="w",
                 justify="left").pack(fill="x", pady=(0, px(10)))

    def actions(self, parent, items):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x")
        for text, command, primary in items:
            button = ui.Button(row, text, command, primary)
            button.pack(side="left", padx=(0, px(8)))
            if text in TIPS:
                tooltip(button, TIPS[text])
            self.buttons.append(button)

    def tab_preset(self, tab):
        self.hint(tab, "Из пресета: кривые, HSL и калибровка. Свет и баланс не меняются.\n"
                       "До запуска в Lightroom нажмите Ctrl+S.")
        self.actions(tab, (("Применить пресет", lambda: self.preset(False), True),
                           ("Отменить", lambda: self.preset(True), False)))

    def tab_adjust(self, tab):
        self.hint(tab, "Экспозиция подстраивается по тональному диапазону и настройкам серии;\n"
                       "если превью показывает выбитые света или проваленные тени, агент\n"
                       "бережно корректирует Highlights/Shadows. Универсальной экспозиции нет.\n"
                       "Пипетка сначала ищет ровный средне-серый участок; тёмно-серый\n"
                       "или белый без провала в тень и пересвета — запасные варианты.\n"
                       "Если нейтральной точки нет, кожа служит\n"
                       "только ориентиром согласованности серии, не точкой нейтрального цвета.\n"
                       "Исходные Temp/Tint берутся из Lightroom, а сомнительные кадры пропускаются.")
        row = tk.Frame(tab, bg=PANEL)
        row.pack(fill="x", pady=(0, px(8)))
        side = {"side": "left", "padx": (0, px(18))}
        self.use_tone = self.toggle(row, "Свет и тени", True, **side)
        self.use_wb = self.toggle(row, "Баланс белого", True, **side)
        self.use_preset = self.toggle(row, "Свет из пресета", False, **side)
        self.tone_strength = tk.DoubleVar(value=1.0)
        ui.Slider(tab, self.tone_strength, "Подстройка света под каждый кадр").pack(fill="x")
        self.wb_strength = tk.DoubleVar(value=0.4)
        ui.Slider(tab, self.wb_strength, "Автоподбор баланса белого по каждому кадру").pack(fill="x")

        # редкие настройки скрыты
        self.more_open = tk.BooleanVar(value=False)
        ui.Toggle(tab, "Дополнительно", self.more_open).pack(anchor="w", pady=px(6))
        more = tk.Frame(tab, bg=PANEL)
        row = tk.Frame(more, bg=PANEL)
        row.pack(fill="x")
        self.tint_only = self.toggle(row, "Только Tint", False, **side)
        self.from_auto = self.toggle(row, "Смешивать с Auto (без эталона)", False, **side)
        row = tk.Frame(more, bg=PANEL)
        row.pack(fill="x", pady=(0, px(6)))
        self.base_temp = tk.StringVar()
        self.base_tint = tk.StringVar()
        for label, var in (("Temp", self.base_temp), ("Tint", self.base_tint)):
            tk.Label(row, text=label, bg=PANEL, fg=MUTED, font=(FONT, 10)).pack(side="left")
            ui.Field(row, var, width=80).pack(side="left", padx=(px(6), px(12)))

        holder = tk.Frame(tab, bg=PANEL)
        holder.pack(fill="x")
        self.actions(holder, (("Проверить", lambda: self.start("dry"), False),
                              ("Применить", lambda: self.start("apply"), True),
                              ("Отменить", lambda: self.start("restore"), False),
                              ("Учить свет", self.learn, False),
                              ("Диагностика пипетки", self.pick_lightroom, False)))

        def switch(*args):
            if self.more_open.get():
                more.pack(fill="x", before=holder)
            else:
                more.pack_forget()

        self.more_open.trace_add("write", switch)

    def pick_lightroom(self):
        folder = self.get_folder()
        if not folder:
            return
        args = ["lightroom_eyedropper.py", folder, "--diagnostic"]
        if self.recursive.get():
            args.append("--recursive")
        self.launch([("Пипетка Lightroom", args)])

    def tab_learn(self, tab):
        self.hint(tab, "Обычно ручное обучение не требуется: основная коррекция сама находит\n"
                       "общий ориентир по коже в серии. Эта вкладка нужна для отдельного личного профиля.")
        self.actions(tab, (("1. Запомнить", lambda: self.learn_wb("remember"), False),
                           ("2. Учить", lambda: self.learn_wb("learn"), False),
                           ("3. Проверить", lambda: self.learn_wb("check"), False),
                           ("4. Применить", lambda: self.learn_wb("apply"), True),
                           ("Отменить", lambda: self.learn_wb("undo"), False)))

    def show(self, index):
        for i, (button, frame) in enumerate(self.tabs):
            active = i == index
            button.color = HOVER if active else BG  # фиолетовый только у главного действия
            button.hover = HOVER if active else FIELD
            button.draw()
            if active:
                frame.pack(fill="x")
            else:
                frame.pack_forget()

    # ---------- действия ----------
    def choose(self):
        path = filedialog.askdirectory(title="Папка с RAW")
        if path:
            self.folder.set(os.path.normpath(path))

    def get_folder(self):
        text = self.folder.get().strip().strip('"')
        if not text or not Path(text).is_dir():
            messagebox.showwarning(TITLE, "Выберите папку с фотографиями.")
            return None
        return text

    def flags(self, args):
        return args + (["--recursive"] if self.recursive.get() else [])

    def confirm(self, question="Будут изменены файлы .xmp. Если в папке есть исходные XMP, "
                               "рядом сохранится профиль серии tone_model.json. Продолжить?"):
        return messagebox.askyesno(TITLE, question)

    def preset(self, restore):
        folder = self.get_folder()
        if not folder:
            return
        if not self.confirm("Вернуть .xmp, какими они были до пресета?" if restore else
                            "Кривые, HSL и калибровка у всех RAW будут заменены. Продолжить?"):
            return
        args = ["apply_preset.py", folder] + (["--restore"] if restore else [])
        self.launch([("Пресет", self.flags(args))])

    def start(self, mode):
        folder = self.get_folder()
        if not folder:
            return
        temp = self.base_temp.get().strip()
        tint = self.base_tint.get().strip()
        try:
            if temp and int(temp) <= 0:
                raise ValueError
            if tint:
                int(tint)
        except ValueError:
            messagebox.showwarning(TITLE, "Temp и Tint должны быть целыми числами.")
            return
        wb, tone = self.use_wb.get(), self.use_tone.get()
        if not wb and not tone:
            messagebox.showwarning(TITLE, "Включите свет или баланс белого.")
            return

        extra = self.flags([] if mode == "apply" else ["--dry" if mode == "dry" else "--restore"])
        jobs = []
        if wb:
            args = ["wb_agent.py", folder, f"--strength={self.wb_strength.get()}",
                    "--max-mired=15", "--max-tint=8"] + extra
            if self.tint_only.get():
                args.append("--tint-only")
            if temp:
                args.append(f"--base-temp={temp}")
            if tint:
                args.append(f"--base-tint={tint}")
            jobs.append(("Баланс белого", args))
        if self.use_preset.get():
            # эталон отвечает только за свет; отмена возвращает и то, что он писал раньше
            if tone or mode == "restore":
                args = ["preset_agent.py", folder, f"--strength={self.tone_strength.get()}",
                        "--no-wb"] + extra
                jobs.append(("Свет по эталону", args))
        elif tone:
            args = ["tone_agent.py", folder, f"--strength={self.tone_strength.get()}"] + extra
            if self.from_auto.get():
                args.append("--from-auto")
            jobs.append(("Свет и тени", args))

        if mode != "dry" and not self.confirm():
            return
        self.launch(jobs)

    def learn_wb(self, action):
        folder = self.get_folder()
        if not folder:
            return
        if action in ("apply", "undo") and not self.confirm():
            return
        self.launch([("Обучение баланса", self.flags(["wb_learn_agent.py", action, folder]))])

    def learn(self):
        folder = filedialog.askdirectory(title="Папка с RAW, которые вы обработали сами")
        if folder:
            args = ["tone_agent.py", "--learn", os.path.normpath(folder)]
            self.launch([("Обучение света", self.flags(args))])

    def launch(self, jobs):
        self.busy = True
        for button in self.buttons:
            button.enable(False)
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        threading.Thread(target=self.run, args=(jobs,), daemon=True).start()

    def run(self, jobs):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        failed = False
        errors = 0
        skipped = 0
        try:
            for title, args in jobs:
                names = set()
                self.messages.put(("status", f"{title}: работаю..."))
                self.messages.put(("log", f"=== {title} ===\n"))
                process = subprocess.Popen(
                    [sys.executable, "-u"] + args, cwd=HERE, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                for line in process.stdout:
                    self.messages.put(("log", line))
                    low = line.lower()
                    errors += "ошибка" in low or "error" in low
                    skipped += "skipped" in low or "пропущен" in low
                    if ".cr" in low or ".nef" in low or ".arw" in low:
                        names.add(line.split(":")[0])
                        self.messages.put(("status", f"{title}: обработано файлов: {len(names)}"))
                failed = process.wait() != 0 or failed
        except Exception as e:
            failed = True
            self.messages.put(("log", f"Ошибка: {e}\n"))
        if failed or errors:
            result = ("✕ Есть ошибки, смотрите журнал", ERROR_COLOR)
        elif skipped:
            result = (f"Готово, но часть файлов пропущена ({skipped}). Причины в журнале", TEXT)
        else:
            result = ("✓ Готово", OK_COLOR)
        self.messages.put(("done", result))

    def poll(self):
        while not self.messages.empty():
            kind, value = self.messages.get()
            if kind == "log":
                self.log.configure(state="normal")
                self.log.insert("end", value)
                self.log.see("end")
                self.log.configure(state="disabled")
            elif kind == "status":
                self.status.set(value)
                self.status_label.configure(fg=TEXT)
            else:
                self.status.set(value[0])
                self.status_label.configure(fg=value[1])
                self.busy = False
                for button in self.buttons:
                    button.enable(True)
        self.root.after(150, self.poll)

    def close(self):
        if self.busy:
            messagebox.showinfo(TITLE, "Дождитесь окончания работы.")
            return
        self.root.destroy()


if __name__ == "__main__":
    window = tk.Tk()
    App(window)
    ui.dark_titlebar(window)
    window.mainloop()
