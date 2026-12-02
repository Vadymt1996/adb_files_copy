import os
import re
import shutil
import string
import subprocess
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

from adb_client import (
    DATE_FILTER_OPTIONS,
    FILE_CATEGORIES,
    adb_quote,
    extract_entry_mtime,
    format_size,
    get_file_icon,
    get_phone_path_size,
    matches_date_filter,
    parse_ls_la,
    run_adb,
    sort_entries,
)
from journal import Journal
from space_analyzer import SpaceAnalyzerDialog
from transfer import (
    DummyLocalPane,
    TransferEngine,
    get_local_path_size,
    is_subpath_conflict,
)
from wifi_manager import WiFiManagerDialog

# Win32 Drag & Drop API константи та функції (тільки для Windows, 32/64-bit сумісні)
WM_DROPFILES = 0x0233
GWLP_WNDPROC = -4

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    _SetWindowLongPtr = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    _SetWindowLongPtr.restype = ctypes.c_void_p
    _SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]

    CallWindowProc = user32.CallWindowProcW
    CallWindowProc.restype = LRESULT
    CallWindowProc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
    shell32.DragAcceptFiles.restype = None

    shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT

    shell32.DragFinish.argtypes = [ctypes.c_void_p]
    shell32.DragFinish.restype = None

    shell32.DragQueryPoint.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
    shell32.DragQueryPoint.restype = wintypes.BOOL
else:
    ctypes = None
    wintypes = None
    shell32 = None
    user32 = None
    WNDPROC = None
    _SetWindowLongPtr = None
    CallWindowProc = None


_UNSET = object()

SORT_MODE_LABELS = {
    "name": "Назва",
    "ext": "Тип (розш.)",
    "date": "Дата зміни",
    "size": "Розмір",
    "status": "Статус",
}
LABEL_TO_SORT_MODE = {v: k for k, v in SORT_MODE_LABELS.items()}
DESCENDING_BY_DEFAULT_COLS = {"date", "size"}


def get_windows_drives():
    """Повертає список доступних локальних дисків на Windows"""
    if os.name != 'nt':
        return ["/"]
    return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]


class FilePane:
    """Одна з двох файлових панелей (як у Total Commander), може працювати з Телефоном або ПК"""

    def __init__(self, parent, app, side, initial_mode="phone", initial_path="/sdcard"):
        self.app = app
        self.side = side  # "left" або "right"
        self.mode = initial_mode  # "phone" або "pc"
        self.current_path = initial_path
        self.files_cache = []
        self.files_by_name = {}
        self.iid_to_name = {}
        self._nav_seq = 0
        self.sort_column = "name"
        self.sort_reverse = False
        self.is_active = False

        # Змінні інтерфейсу панелі
        self.path_var = tk.StringVar(value=initial_path)
        self.filter_var = tk.StringVar(value="")
        self.filter_var.trace_add("write", lambda *args: self.render_file_tree())
        self.type_filter_var = tk.StringVar(value="🌐 Всі типи")
        self.date_filter_var = tk.StringVar(value=DATE_FILTER_OPTIONS[0])
        self.sort_mode_var = tk.StringVar(value=SORT_MODE_LABELS["name"])
        self.show_folders_var = tk.BooleanVar(value=True)

        # Стан внутрішнього перетягування (Drag & Drop)
        self._drag_data = {
            "start_x": 0,
            "start_y": 0,
            "is_dragging": False,
            "items": [],
            "tip_window": None,
            "press_iid": None
        }

        # Зовнішній контейнер панелі з рамкою для підсвітки активної панелі
        self.outer_frame = tk.Frame(parent, bd=2, relief="groove", bg="#CFD8DC")
        self.frame = tk.Frame(self.outer_frame, bg="#FFFFFF")
        self.frame.pack(fill="both", expand=True, padx=1, pady=1)

        self._build_ui()

    def _build_ui(self):
        side_title = "ЛІВА ПАНЕЛЬ" if self.side == "left" else "ПРАВА ПАНЕЛЬ"

        # 1. Заголовок панелі: режим (Телефон / ПК) + індикатор активності
        self.pane_header = tk.Frame(self.frame, bg="#ECEFF1", pady=3, padx=6)
        self.pane_header.pack(fill="x")

        self.active_badge = tk.Label(
            self.pane_header,
            text=f"  {side_title}",
            font=("Arial", 9, "bold"),
            bg="#ECEFF1",
            fg="#37474F"
        )
        self.active_badge.pack(side="left")

        mode_frame = tk.Frame(self.pane_header, bg="#ECEFF1")
        mode_frame.pack(side="right")

        self.btn_mode_phone = tk.Button(
            mode_frame,
            text="📱 Телефон",
            font=("Arial", 8, "bold"),
            relief="raised",
            padx=6,
            command=lambda: self.set_mode("phone")
        )
        self.btn_mode_phone.pack(side="left", padx=2)

        self.btn_mode_pc = tk.Button(
            mode_frame,
            text="💻 Комп'ютер",
            font=("Arial", 8, "bold"),
            relief="raised",
            padx=6,
            command=lambda: self.set_mode("pc")
        )
        self.btn_mode_pc.pack(side="left", padx=2)

        # 2. Панель швидких закладок / дисків (динамічна залежно від режиму)
        self.bookmarks_frame = tk.Frame(self.frame, pady=2, padx=4)
        self.bookmarks_frame.pack(fill="x")
        self._rebuild_bookmarks()

        # 3. Навігаційна панель (Вгору + Шлях + Перейти + Оновити)
        nav_frame = tk.Frame(self.frame, padx=4, pady=2)
        nav_frame.pack(fill="x")

        self.btn_up = tk.Button(nav_frame, text="⬆️ ..", font=("Arial", 8, "bold"), width=5, command=self.go_up)
        self.btn_up.pack(side="left", padx=(0, 3))

        self.path_entry = tk.Entry(nav_frame, textvariable=self.path_var, font=("Consolas", 9))
        self.path_entry.pack(side="left", fill="x", expand=True, padx=(0, 3))
        self.path_entry.bind("<Return>", lambda e: self.navigate_to(self.path_var.get()))
        self.path_entry.bind("<FocusIn>", lambda e: self.activate())

        self.btn_browse_pc = tk.Button(nav_frame, text="📁", font=("Arial", 8), width=3, command=self.browse_pc_folder)
        self.btn_browse_pc.pack(side="left", padx=(0, 3))

        tk.Button(nav_frame, text="Перейти", font=("Arial", 8), command=lambda: self.navigate_to(self.path_var.get())).pack(side="left", padx=(0, 3))
        tk.Button(nav_frame, text="🔄", font=("Arial", 8), width=3, command=self.refresh).pack(side="left")

        # 4. Панель фільтрів і сортування (дворядкова компактна панель як у Провіднику)
        self.filter_bar = tk.Frame(self.frame, bg="#F5F5F5", bd=1, relief="groove")
        self.filter_bar.pack(fill="x", padx=4, pady=2)

        self.filter_top_row = tk.Frame(self.filter_bar, bg="#F5F5F5")
        self.filter_top_row.pack(fill="x", padx=2, pady=(2, 1))

        tk.Label(self.filter_top_row, text="Тип:", font=("Arial", 8, "bold"), bg="#F5F5F5").pack(side="left", padx=(2, 2))
        self.type_combobox = ttk.Combobox(
            self.filter_top_row,
            textvariable=self.type_filter_var,
            values=list(FILE_CATEGORIES.keys()),
            state="readonly",
            width=13,
            font=("Arial", 8)
        )
        self.type_combobox.pack(side="left", padx=(0, 4))
        self.type_combobox.bind("<<ComboboxSelected>>", lambda e: (self.activate(), self.render_file_tree()))

        tk.Label(self.filter_top_row, text="Час:", font=("Arial", 8, "bold"), bg="#F5F5F5").pack(side="left", padx=(2, 2))
        self.date_combobox = ttk.Combobox(
            self.filter_top_row,
            textvariable=self.date_filter_var,
            values=DATE_FILTER_OPTIONS,
            state="readonly",
            width=15,
            font=("Arial", 8)
        )
        self.date_combobox.pack(side="left", padx=(0, 4))
        self.date_combobox.bind("<<ComboboxSelected>>", lambda e: (self.activate(), self.render_file_tree()))

        self.btn_sort_dir = tk.Button(
            self.filter_top_row,
            text="▲",
            font=("Arial", 8, "bold"),
            width=2,
            padx=2,
            pady=0,
            command=self.toggle_sort_direction
        )
        self.btn_sort_dir.pack(side="right", padx=(2, 2))

        self.sort_combobox = ttk.Combobox(
            self.filter_top_row,
            textvariable=self.sort_mode_var,
            values=list(SORT_MODE_LABELS.values()),
            state="readonly",
            width=11,
            font=("Arial", 8)
        )
        self.sort_combobox.pack(side="right", padx=(0, 2))
        self.sort_combobox.bind("<<ComboboxSelected>>", self._on_sort_combobox_selected)
        tk.Label(self.filter_top_row, text="Сорт.:", font=("Arial", 8, "bold"), bg="#F5F5F5").pack(side="right", padx=(4, 2))

        self.filter_bottom_row = tk.Frame(self.filter_bar, bg="#F5F5F5")
        self.filter_bottom_row.pack(fill="x", padx=2, pady=(1, 2))

        tk.Label(self.filter_bottom_row, text="🔍", font=("Arial", 8), bg="#F5F5F5").pack(side="left", padx=(2, 2))
        self.filter_entry = tk.Entry(self.filter_bottom_row, textvariable=self.filter_var, font=("Arial", 8), width=12)
        self.filter_entry.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.filter_entry.bind("<FocusIn>", lambda e: self.activate())

        tk.Button(self.filter_bottom_row, text="✖", font=("Arial", 8), padx=3, pady=0, command=self.reset_filters).pack(side="right", padx=2)

        self.check_show_folders = tk.Checkbutton(
            self.filter_bottom_row,
            text="Папки",
            variable=self.show_folders_var,
            command=lambda: (self.activate(), self.render_file_tree()),
            bg="#F5F5F5",
            font=("Arial", 8)
        )
        self.check_show_folders.pack(side="right", padx=(0, 2))

        # 5. Вкладки (Всі / Не скопійовані / До видалення)
        self.notebook = ttk.Notebook(self.frame)
        self.notebook.pack(fill="both", expand=True, padx=4, pady=(2, 2))

        self.tab_all = ttk.Frame(self.notebook)
        self.tab_new = ttk.Frame(self.notebook)
        self.tab_copied = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_all, text="📋 Всі (0)")
        self.notebook.add(self.tab_new, text="🆕 Не скопійовані (0)")
        self.notebook.add(self.tab_copied, text="🗑️ Вже в цілі (0)")
        self.notebook.bind("<<NotebookTabChanged>>", self.on_tab_changed)

        # 6. Таблиця файлів (Treeview)
        self.tree_frame = tk.Frame(self.notebook)
        self.tree_frame.pack(in_=self.tab_all, fill="both", expand=True)

        columns = ("num", "name", "size", "date", "status")
        self.tree = ttk.Treeview(self.tree_frame, columns=columns, show="headings", selectmode="extended")

        self.tree.heading("num", text="№", command=lambda: self.sort_by("num"))
        self.tree.heading("name", text="Назва ▲", command=lambda: self.sort_by("name"))
        self.tree.heading("size", text="Розмір", command=lambda: self.sort_by("size"))
        self.tree.heading("date", text="Дата зміни", command=lambda: self.sort_by("date"))
        self.tree.heading("status", text="Статус", command=lambda: self.sort_by("status"))

        self.tree.column("num", width=36, minwidth=30, anchor="center", stretch=False)
        self.tree.column("name", width=210, minwidth=120, anchor="w", stretch=True)
        self.tree.column("size", width=82, minwidth=64, anchor="e", stretch=False)
        self.tree.column("date", width=124, minwidth=105, anchor="center", stretch=False)
        self.tree.column("status", width=92, minwidth=75, anchor="center", stretch=False)

        scrollbar_y = ttk.Scrollbar(self.tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar_y.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar_y.pack(side="right", fill="y")

        # Події Treeview
        self.tree.bind("<Button-1>", lambda e: self.activate())
        self.tree.bind("<FocusIn>", lambda e: self.activate())
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", self.on_double_click)
        self.tree.bind("<BackSpace>", lambda e: (self.go_up(), "break"))
        self.tree.bind("<Delete>", lambda e: (self.activate(), self.app.confirm_delete_selected(), "break"))
        self.tree.bind("<Control-a>", lambda e: (self.select_all_items(), "break"))
        self.tree.bind("<Control-A>", lambda e: (self.select_all_items(), "break"))
        self.tree.bind("<Button-3>", self.show_context_menu)
        self.tree.bind("<<TreeviewSelect>>", self.on_selection_changed)

        # Drag and Drop події (перетягування файлів)
        self.tree.bind("<ButtonPress-1>", self._on_drag_press, add="+")
        self.tree.bind("<B1-Motion>", self._on_drag_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_drag_release)
        self.tree.bind("<Escape>", self._on_drag_cancel)

        # Контекстне меню панелі
        self.context_menu = tk.Menu(self.frame, tearoff=0)
        self.context_menu.add_command(label="📋 Копіювати в іншу панель (F5)", command=lambda: (self.activate(), self.app.start_transfer(move=False)))
        self.context_menu.add_command(label="✂️ Перемістити в іншу панель (F6)", command=lambda: (self.activate(), self.app.start_transfer(move=True)))
        self.context_menu.add_separator()
        self.context_menu.add_command(label="📂 Відкрити у системі / Провіднику", command=self.open_in_system)
        self.context_menu.add_command(label="📋 Копіювати шлях", command=self.copy_path_to_clipboard)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="📁 Нова папка (F7)", command=lambda: (self.activate(), self.app.create_new_folder()))
        self.context_menu.add_command(label="✏️ Перейменувати (F2)", command=lambda: (self.activate(), self.app.rename_selected()))
        self.context_menu.add_command(label="🗑️ Видалити (F8 / Del)", command=lambda: (self.activate(), self.app.confirm_delete_selected()))
        self.context_menu.add_separator()
        self.sort_submenu = tk.Menu(self.context_menu, tearoff=0)
        self.sort_submenu.add_command(label="За назвою (Ctrl+F3)", command=lambda: self.sort_by("name"))
        self.sort_submenu.add_command(label="За типом / розширенням (Ctrl+F4)", command=lambda: self.sort_by("ext"))
        self.sort_submenu.add_command(label="За датою зміни (Ctrl+F5)", command=lambda: self.sort_by("date"))
        self.sort_submenu.add_command(label="За розміром (Ctrl+F6)", command=lambda: self.sort_by("size"))
        self.sort_submenu.add_command(label="За статусом", command=lambda: self.sort_by("status"))
        self.context_menu.add_cascade(label="↕️ Сортувати", menu=self.sort_submenu)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="☑ Вибрати всі", command=self.select_all_items)
        self.context_menu.add_command(label="✨ Вибрати тільки нові", command=self.select_only_new_items)
        self.context_menu.add_command(label="🔄 Оновити", command=self.refresh)

        # 7. Панель мульти-вибору
        select_bar = tk.Frame(self.frame, padx=4, pady=2)
        select_bar.pack(fill="x")

        tk.Button(select_bar, text="☑ Всі", font=("Arial", 8), command=self.select_all_items).pack(side="left", padx=(0, 2))
        tk.Button(select_bar, text="✨ Тільки нові", font=("Arial", 8, "bold"), fg="#1B5E20", command=self.select_only_new_items).pack(side="left", padx=(0, 2))
        tk.Button(select_bar, text="☐ Скинути", font=("Arial", 8), command=self.deselect_all_items).pack(side="left", padx=(0, 2))
        tk.Button(select_bar, text="🔄 Інв.", font=("Arial", 8), command=self.invert_selection).pack(side="left", padx=(0, 2))

        self.selection_label = tk.Label(select_bar, text="Вибрано: 0 (0 Б)", font=("Arial", 8, "bold"), fg="#333")
        self.selection_label.pack(side="right")

        # 8. Інформаційний рядок панелі
        self.info_status_label = tk.Label(self.frame, text="Очікування...", font=("Arial", 8), fg="#555", anchor="w", padx=6)
        self.info_status_label.pack(fill="x", pady=(0, 3))

        self._update_mode_buttons()

    def activate(self):
        self.app.set_active_pane(self)

    def set_active(self, active):
        self.is_active = active
        side_title = "ЛІВА" if self.side == "left" else "ПРАВА"
        mode_str = "📱 ТЕЛЕФОН" if self.mode == "phone" else "💻 ПК"
        if active:
            self.outer_frame.config(bg="#1565C0")
            self.pane_header.config(bg="#BBDEFB")
            self.active_badge.config(text=f"★ {side_title}: {mode_str} (АКТИВНА)", bg="#BBDEFB", fg="#0D47A1")
        else:
            self.outer_frame.config(bg="#CFD8DC")
            self.pane_header.config(bg="#ECEFF1")
            self.active_badge.config(text=f"  {side_title}: {mode_str}", bg="#ECEFF1", fg="#546E7A")

    def _update_mode_buttons(self):
        if self.mode == "phone":
            self.btn_mode_phone.config(relief="sunken", bg="#C8E6C9", fg="#1B5E20")
            self.btn_mode_pc.config(relief="raised", bg="#F5F5F5", fg="#333333")
            self.btn_browse_pc.config(state="disabled")
        else:
            self.btn_mode_phone.config(relief="raised", bg="#F5F5F5", fg="#333333")
            self.btn_mode_pc.config(relief="sunken", bg="#BBDEFB", fg="#0D47A1")
            self.btn_browse_pc.config(state="normal")
        self.set_active(self.is_active)

    def _rebuild_bookmarks(self):
        for w in self.bookmarks_frame.winfo_children():
            w.destroy()

        if self.mode == "phone":
            bookmarks = [
                ("💾 /sdcard", "/sdcard"),
                ("📷 DCIM", "/sdcard/DCIM"),
                ("📥 Download", "/sdcard/Download"),
                ("🖼️ Pictures", "/sdcard/Pictures"),
                ("📄 Docs", "/sdcard/Documents"),
                ("🎵 Music", "/sdcard/Music"),
                ("🌐 /", "/"),
            ]
        else:
            drives = [(f"💽 {d}", d) for d in get_windows_drives()]
            home = os.path.expanduser("~")
            bookmarks = drives + [
                ("📥 Завантаж.", os.path.join(home, "Downloads")),
                ("🖥️ Стіл", os.path.join(home, "Desktop")),
                ("📄 Документи", os.path.join(home, "Documents")),
            ]

        for title, path in bookmarks:
            btn = tk.Button(
                self.bookmarks_frame,
                text=title,
                font=("Arial", 8),
                relief="groove",
                bg="#FAFAFA",
                padx=4,
                pady=1,
                command=lambda p=path: (self.activate(), self.navigate_to(p))
            )
            btn.pack(side="left", padx=1)

    def set_mode(self, new_mode, target_path=None):
        self.activate()
        if new_mode == self.mode and target_path is None:
            return
        self._nav_seq += 1
        self.mode = new_mode
        self._update_mode_buttons()
        self._rebuild_bookmarks()

        if target_path:
            self.current_path = target_path
        elif new_mode == "phone":
            self.current_path = "/sdcard"
        else:
            dl = os.path.join(os.path.expanduser("~"), "Downloads")
            self.current_path = dl if os.path.exists(dl) else os.path.expanduser("~")

        self.path_var.set(self.current_path)
        self.app.update_transfer_buttons()
        self.refresh()

    def browse_pc_folder(self):
        self.activate()
        if self.mode != "pc":
            return
        folder = filedialog.askdirectory(title="Виберіть папку на комп'ютері", initialdir=self.current_path)
        if folder:
            self.navigate_to(folder)

    def get_other_pane(self):
        return self.app.right_pane if self.side == "left" else self.app.left_pane

    def refresh(self):
        self.navigate_to(self.current_path)

    def go_up(self):
        self.activate()
        if self.mode == "phone":
            if self.current_path in ["", "/"]:
                return
            parent = os.path.dirname(self.current_path) or "/"
            self.navigate_to(parent)
        else:
            norm = os.path.normpath(self.current_path)
            parent = os.path.dirname(norm)
            if parent and parent != norm:
                self.navigate_to(parent)

    def navigate_to(self, new_path):
        clean_path = new_path.strip()
        self._nav_seq += 1
        req_id = self._nav_seq

        if self.mode == "phone":
            dev_id = self.app.current_device_id
            if not dev_id:
                self.clear_file_list("Смартфон не підключено")
                return
            if not clean_path:
                clean_path = "/sdcard"
            if not clean_path.startswith("/"):
                clean_path = "/" + clean_path
            clean_path = re.sub(r'/+', '/', clean_path)
            if len(clean_path) > 1 and clean_path.endswith("/"):
                clean_path = clean_path[:-1]

            self.info_status_label.config(text=f"Завантаження {clean_path}...")
            threading.Thread(target=self._fetch_phone_directory, args=(clean_path, req_id, dev_id), daemon=True).start()
        else:
            if not clean_path:
                clean_path = os.path.expanduser("~")
            clean_path = os.path.normpath(clean_path)
            if not os.path.exists(clean_path) or not os.path.isdir(clean_path):
                messagebox.showerror("Помилка", f"Папка на ПК не існує:\n{clean_path}")
                return
            self._fetch_pc_directory(clean_path, req_id)

    def _fetch_pc_directory(self, path, req_id=None):
        entries = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_link = entry.is_symlink()
                        stat_info = entry.stat(follow_symlinks=False)
                        size = None if is_dir else stat_info.st_size
                        mtime_ts = stat_info.st_mtime
                        mtime_str = datetime.fromtimestamp(mtime_ts).strftime("%Y-%m-%d %H:%M")
                        entries.append({
                            "name": entry.name,
                            "is_dir": is_dir,
                            "is_link": is_link,
                            "link_target": "",
                            "size": size,
                            "date": mtime_str,
                            "mtime": mtime_ts,
                            "raw_type": "d" if is_dir else "-"
                        })
                    except OSError:
                        continue
        except PermissionError:
            messagebox.showerror("Помилка доступу", f"Немає прав доступу до папки:\n{path}")
            return
        except Exception as e:
            messagebox.showerror("Помилка", f"Не вдалося прочитати папку {path}:\n{e}")
            return

        self._apply_directory(path, entries, req_id)

    def _fetch_phone_directory(self, path, req_id=None, device_id=None):
        quoted_path = adb_quote(path)
        ret, stdout, stderr = self.app.execute_adb(
            ["shell", f"cd {quoted_path} && (ls -la --full-time 2>/dev/null || ls -la)"],
            device_id=device_id,
            timeout=20
        )

        if req_id is not None and req_id != self._nav_seq:
            return

        if ret != 0 or "No such file or directory" in stderr or "Permission denied" in stderr:
            err_msg = stderr.strip() or stdout.strip() or "Помилка доступу до каталогу"
            self.app.safe_after(0, lambda: (
                None if (req_id is not None and req_id != self._nav_seq) else (
                    messagebox.showerror("Помилка", f"Не вдалося відкрити {path}:\n{err_msg}"),
                    self.info_status_label.config(text=f"Помилка відкриття {path}")
                )
            ))
            return

        entries = parse_ls_la(stdout)
        self.app.safe_after(0, lambda: self._apply_directory(path, entries, req_id))

    def _apply_directory(self, path, entries, req_id=None):
        if req_id is not None and req_id != self._nav_seq:
            return
        same_dir_reload = (path == self.current_path)
        self.current_path = path
        self.path_var.set(path)
        self.files_cache = entries
        self.files_by_name = {e["name"]: e for e in entries}
        self.render_file_tree(preserve_selection=same_dir_reload)
        # Оновлюємо статуси в сусідній панелі без скидання її виділення
        other = self.get_other_pane()
        if other:
            other.render_file_tree(preserve_selection=True)
        self.app.update_transfer_buttons()

    def clear_file_list(self, status_msg="Смартфон відключено"):
        self._nav_seq += 1
        for row in self.tree.get_children():
            self.tree.delete(row)
        self.files_cache = []
        self.files_by_name = {}
        self.iid_to_name = {}
        try:
            self.notebook.tab(0, text="📋 Всі (0)")
            self.notebook.tab(1, text="🆕 Не скопійовані (0)")
            self.notebook.tab(2, text="🗑️ Вже в цілі (0)")
        except Exception:
            pass
        self.info_status_label.config(text=status_msg)
        self.on_selection_changed()

    def reset_filters(self):
        self.activate()
        self.filter_var.set("")
        self.type_filter_var.set("🌐 Всі типи")
        self.date_filter_var.set(DATE_FILTER_OPTIONS[0])
        self.show_folders_var.set(True)
        self.render_file_tree()

    def on_tab_changed(self, event=None):
        self.activate()
        try:
            current_tab = self.notebook.index(self.notebook.select())
            tabs = [self.tab_all, self.tab_new, self.tab_copied]
            if 0 <= current_tab < len(tabs):
                self.tree_frame.pack(in_=tabs[current_tab], fill="both", expand=True)
            self.render_file_tree()
        except Exception:
            pass

    def render_file_tree(self, preserve_selection=True):
        """Відображення файлів, сортування, фільтрація та порівняння із сусідньою панеллю"""
        filter_query = self.filter_var.get().strip().lower()
        selected_category = self.type_filter_var.get()
        allowed_exts = FILE_CATEGORIES.get(selected_category, None)
        selected_date_filter = self.date_filter_var.get()
        date_filter_active = bool(selected_date_filter and selected_date_filter != DATE_FILTER_OPTIONS[0])
        now_dt = datetime.now()
        show_folders = self.show_folders_var.get()

        try:
            current_tab = self.notebook.index(self.notebook.select())
        except Exception:
            current_tab = 0

        prev_selected_names = set()
        if preserve_selection:
            for sel_iid in self.tree.selection():
                sel_name = self.iid_to_name.get(sel_iid)
                if sel_name is not None:
                    prev_selected_names.add(sel_name)

        for row in self.tree.get_children():
            self.tree.delete(row)
        self.iid_to_name = {}

        # Мапа файлів протилежної панелі для перевірки дублікатів (без чутливості до регістру, якщо задіяно ПК)
        other = self.get_other_pane()
        case_insensitive = (self.mode == "pc" or (other is not None and other.mode == "pc"))
        norm_key = (lambda s: s.lower()) if case_insensitive else (lambda s: s)

        other_map = {}
        other_ready = False
        if other and (other.mode == "pc" or self.app.current_device_id):
            other_ready = True
            other_map = {norm_key(item["name"]): item for item in other.files_cache}

        same_location = False
        if other and other.mode == self.mode:
            if self.mode == "phone" and other.current_path == self.current_path:
                same_location = True
            elif self.mode == "pc" and os.path.normcase(other.current_path) == os.path.normcase(self.current_path):
                same_location = True

        total_files = 0
        already_in_other = 0
        exists_label = "✔️ Є на ПК" if (other and other.mode == "pc") else "✔️ Є там"

        for item in self.files_cache:
            name = item["name"]
            is_folder = item["is_dir"] or item["is_link"]
            size = item["size"]

            if not is_folder:
                total_files += 1

            if is_folder or not other_ready or same_location:
                item["sync_status"] = "—"
            else:
                other_item = other_map.get(norm_key(name))
                if not other_item:
                    item["sync_status"] = "🆕 Новий"
                else:
                    other_size = other_item.get("size")
                    if size is not None and other_size is not None and size == other_size:
                        item["sync_status"] = exists_label
                        already_in_other += 1
                    elif other_item.get("is_dir"):
                        item["sync_status"] = "⚠️ Папка"
                    else:
                        item["sync_status"] = "⚠️ Інш. розмір"

        not_copied_count = (total_files - already_in_other) if (other_ready and not same_location) else 0

        # Оновлення заголовків вкладок
        try:
            tab2_title = f"🗑️ Вже на ПК ({already_in_other})" if (other and other.mode == "pc") else f"🗑️ Вже в цілі ({already_in_other})"
            self.notebook.tab(0, text=f"📋 Всі ({total_files})")
            self.notebook.tab(1, text=f"🆕 Не скопійовані ({not_copied_count})")
            self.notebook.tab(2, text=tab2_title)
        except Exception:
            pass

        sorted_files = sort_entries(self.files_cache, self.sort_column, self.sort_reverse)
        self._update_sort_headings()

        displayed_count = 0
        total_folders = 0
        total_bytes = 0
        row_num = 1
        restore_iids = []

        for item in sorted_files:
            name = item["name"]
            is_dir = item["is_dir"]
            is_link = item["is_link"]
            size = item["size"]
            date = item["date"]
            sync_status = item.get("sync_status", "—")

            if is_dir:
                total_folders += 1
            elif size:
                total_bytes += size

            # Фільтрація за активною вкладкою
            if current_tab == 2 and (is_dir or is_link):
                continue
            if not is_dir and not is_link:
                if current_tab == 1 and (not other_ready or same_location or sync_status == exists_label):
                    continue
                elif current_tab == 2 and sync_status != exists_label:
                    continue

            # Фільтрація за типом та періодом дати зміни
            if is_dir or is_link:
                if not show_folders:
                    continue
            else:
                if allowed_exts is not None:
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in allowed_exts:
                        continue
                if date_filter_active:
                    item_mtime = extract_entry_mtime(item, now_dt=now_dt)
                    if not matches_date_filter(item_mtime, selected_date_filter, now_dt=now_dt):
                        continue

            # Фільтрація за текстом
            if filter_query and filter_query not in name.lower():
                continue

            icon = get_file_icon(name, is_dir, is_link)
            display_name = f"{icon}{name}"
            size_str = "<Папка>" if is_dir else ("<Посилання>" if is_link else format_size(size))

            iid = f"r_{row_num}"
            self.iid_to_name[iid] = name
            self.tree.insert("", "end", iid=iid, values=(str(row_num), display_name, size_str, date, sync_status))
            if name in prev_selected_names:
                restore_iids.append(iid)
            row_num += 1
            displayed_count += 1

        if restore_iids:
            self.tree.selection_set(restore_iids)

        if total_files > 0 and not same_location and other_ready:
            pct = (already_in_other / total_files * 100)
            info_text = f"📊 В іншій панелі: {already_in_other}/{total_files} ({pct:.0f}%) | Нових: {not_copied_count} | Папок: {total_folders} | {format_size(total_bytes)}"
        else:
            info_text = f"Папок: {total_folders} | Файлів: {total_files} ({format_size(total_bytes)})"

        if (
            filter_query
            or selected_category != "🌐 Всі типи"
            or date_filter_active
            or not show_folders
            or current_tab != 0
        ):
            info_text += f" | Показано: {displayed_count}"

        self.info_status_label.config(text=info_text)
        self.on_selection_changed()

    def _update_sort_headings(self):
        arrow = "▼" if self.sort_reverse else "▲"
        base_titles = {
            "num": "№",
            "name": "Назва",
            "size": "Розмір",
            "date": "Дата зміни",
            "status": "Статус",
        }
        for col, title in base_titles.items():
            if col == "name" and self.sort_column == "ext":
                label = f"Назва (тип {arrow})"
            elif col == self.sort_column:
                label = f"{title} {arrow}"
            else:
                label = title
            self.tree.heading(col, text=label)

        if self.sort_column in SORT_MODE_LABELS:
            self.sort_mode_var.set(SORT_MODE_LABELS[self.sort_column])
        self.btn_sort_dir.config(text=arrow)

    def _on_sort_combobox_selected(self, event=None):
        self.activate()
        chosen = LABEL_TO_SORT_MODE.get(self.sort_mode_var.get(), "name")
        if chosen != self.sort_column:
            self.sort_column = chosen
            self.sort_reverse = chosen in DESCENDING_BY_DEFAULT_COLS
        self.render_file_tree(preserve_selection=True)

    def toggle_sort_direction(self):
        self.activate()
        self.sort_reverse = not self.sort_reverse
        self.render_file_tree(preserve_selection=True)

    def sort_by(self, column):
        self.activate()
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = column in DESCENDING_BY_DEFAULT_COLS
        self.render_file_tree(preserve_selection=True)

    def get_selected_items(self):
        items = []
        for iid in self.tree.selection():
            name = self.iid_to_name.get(iid)
            if name is not None:
                item = self.files_by_name.get(name)
                if item is not None:
                    items.append(item)
        return items

    def on_selection_changed(self, event=None):
        selected_items = self.get_selected_items()
        if not selected_items:
            self.selection_label.config(text="Вибрано: 0 (0 Б)")
            return

        total_bytes = 0
        files_count = 0
        folders_count = 0
        for item in selected_items:
            if item["is_dir"]:
                folders_count += 1
            else:
                files_count += 1
                if item["size"]:
                    total_bytes += item["size"]

        parts = []
        if files_count:
            parts.append(f"{files_count} ф.")
        if folders_count:
            parts.append(f"{folders_count} пап.")
        detail_text = ", ".join(parts) if parts else f"{len(selected_items)} ел."
        size_text = f" ({format_size(total_bytes)})" if total_bytes > 0 else ""
        self.selection_label.config(text=f"Вибрано: {detail_text}{size_text}")

    def select_all_items(self):
        self.activate()
        self.tree.selection_set(self.tree.get_children())
        self.on_selection_changed()

    def select_only_new_items(self):
        self.activate()
        new_iids = []
        for iid in self.tree.get_children():
            vals = self.tree.item(iid, "values")
            if len(vals) >= 5 and vals[4] == "🆕 Новий":
                new_iids.append(iid)
        self.tree.selection_set(new_iids)
        self.on_selection_changed()
        if not new_iids:
            messagebox.showinfo("Вибір нових", "Усі відображені файли вже є в цільовій панелі!")

    def deselect_all_items(self):
        self.activate()
        self.tree.selection_remove(self.tree.selection())
        self.on_selection_changed()

    def invert_selection(self):
        self.activate()
        curr = set(self.tree.selection())
        self.tree.selection_set([i for i in self.tree.get_children() if i not in curr])
        self.on_selection_changed()

    def on_double_click(self, event=None):
        self.activate()
        selected_items = self.get_selected_items()
        if not selected_items:
            return
        item = selected_items[0]
        name = item["name"]

        if item["is_dir"] or item["is_link"]:
            if self.mode == "phone":
                new_path = f"{self.current_path.rstrip('/')}/{name}"
            else:
                new_path = os.path.join(self.current_path, name)
            self.navigate_to(new_path)
        else:
            other = self.get_other_pane()
            target_desc = "телефон" if other.mode == "phone" else "ПК"
            msg = f"Скопіювати файл «{name}» у протилежну панель ({target_desc}):\n{other.current_path}?"
            if messagebox.askyesno("Швидке копіювання", msg):
                self.app.start_transfer(move=False)

    def show_context_menu(self, event):
        self.activate()
        iid = self.tree.identify_row(event.y)
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.context_menu.post(event.x_root, event.y_root)

    def copy_path_to_clipboard(self):
        selected = self.get_selected_items()
        if selected:
            name = selected[0]["name"]
            full_path = f"{self.current_path.rstrip('/')}/{name}" if self.mode == "phone" else os.path.join(self.current_path, name)
        else:
            full_path = self.current_path
        self.app.root.clipboard_clear()
        self.app.root.clipboard_append(full_path)
        messagebox.showinfo("Скопійовано", f"Шлях скопійовано в буфер:\n{full_path}")

    def open_in_system(self):
        if self.mode != "pc":
            messagebox.showinfo("Інформація", "Відкриття напряму доступне для файлів та папок на ПК.")
            return
        selected = self.get_selected_items()
        target = os.path.join(self.current_path, selected[0]["name"]) if selected else self.current_path
        if os.path.exists(target):
            if hasattr(os, 'startfile'):
                os.startfile(target)
            else:
                subprocess.Popen(["explorer", target])

    def side_title(self):
        return "Ліву панель" if self.side == "left" else "Праву панель"

    # --- Обробники внутрішнього Drag & Drop ---

    def _on_drag_press(self, event):
        self._drag_data["start_x"] = event.x
        self._drag_data["start_y"] = event.y
        self._drag_data["is_dragging"] = False
        self._drag_data["press_iid"] = self.tree.identify_row(event.y)

    def _on_drag_motion(self, event):
        if not self._drag_data["is_dragging"]:
            dx = abs(event.x - self._drag_data["start_x"])
            dy = abs(event.y - self._drag_data["start_y"])
            if dx > 6 or dy > 6:
                press_iid = self._drag_data.get("press_iid")
                if press_iid and press_iid not in self.tree.selection():
                    self.tree.selection_set(press_iid)

                items = self.get_selected_items()
                if not items:
                    return

                self._drag_data["is_dragging"] = True
                self._drag_data["items"] = items

                try:
                    tip = tk.Toplevel(self.app.root)
                    tip.overrideredirect(True)
                    tip.attributes("-topmost", True)
                    try:
                        tip.attributes("-alpha", 0.90)
                    except Exception:
                        pass
                    tip_frame = tk.Frame(tip, bg="#FFF9C4", bd=1, relief="solid")
                    tip_frame.pack(fill="both", expand=True)

                    count = len(items)
                    first_name = items[0]["name"]
                    display_text = f"📄 {first_name}" if count == 1 else f"📁 {count} елемент(ів)"
                    tk.Label(
                        tip_frame,
                        text=f"Перетягування: {display_text}",
                        font=("Arial", 9, "bold"),
                        bg="#FFF9C4",
                        fg="#333",
                        padx=8,
                        pady=4
                    ).pack()
                    self._drag_data["tip_window"] = tip
                except Exception:
                    pass

                self.app.root.config(cursor="hand2")

        if self._drag_data["is_dragging"]:
            tip = self._drag_data.get("tip_window")
            if tip:
                try:
                    tip.geometry(f"+{event.x_root + 15}+{event.y_root + 12}")
                except Exception:
                    pass

    def _on_drag_release(self, event):
        if not self._drag_data["is_dragging"]:
            return

        items = self._drag_data["items"]
        self._cleanup_drag()

        if not items:
            return

        target_pane = self.app.get_pane_at(event.x_root, event.y_root)
        if not target_pane:
            return

        target_dir, target_folder_name = self.app.get_target_dir_from_pane(target_pane, event.x_root, event.y_root)

        # Якщо кинули в ту саму папку тієї ж панелі — дія не потрібна
        if target_pane == self and target_dir == self.current_path:
            return

        # Меню вибору дії (Скопіювати / Перемістити / Скасувати)
        menu = tk.Menu(self.app.root, tearoff=0)
        target_desc = f"у папку «{target_folder_name}»" if target_folder_name else f"у {target_pane.side_title()}"

        menu.add_command(
            label=f"📋 Скопіювати {target_desc}",
            command=lambda: self.app.start_transfer_items(items, src_pane=self, dst_pane=target_pane, dst_dir=target_dir, move=False)
        )
        menu.add_command(
            label=f"✂️ Перемістити {target_desc}",
            command=lambda: self.app.start_transfer_items(items, src_pane=self, dst_pane=target_pane, dst_dir=target_dir, move=True)
        )
        menu.add_separator()
        menu.add_command(label="❌ Скасувати", command=lambda: None)

        try:
            menu.tk_popup(event.x_root, event.y_root)
        except Exception:
            pass

    def _on_drag_cancel(self, event=None):
        self._cleanup_drag()

    def _cleanup_drag(self):
        self._drag_data["is_dragging"] = False
        self._drag_data["items"] = []
        tip = self._drag_data.get("tip_window")
        if tip:
            try:
                tip.destroy()
            except Exception:
                pass
            self._drag_data["tip_window"] = None
        try:
            self.app.root.config(cursor="")
        except Exception:
            pass


class ADBFileBrowserApp:
    """Головне вікно двопанельного менеджера файлів (Total Commander style)"""

    def safe_after(self, delay, callback, *args):
        if not self.running:
            return
        try:
            self.root.after(delay, callback, *args)
        except Exception:
            pass

    def __init__(self, root):
        self.root = root
        self.root.title("ADB Двопанельний Менеджер (Total Commander Style)")
        self.root.geometry("1280x760")
        self.root.minsize(980, 600)

        self.running = True
        self.current_device_id = None
        self.device_model = ""
        self.journal = Journal()
        self.transfer_engine = TransferEngine(journal=self.journal)
        self.is_busy = False
        self.is_ejected = False

        self.skip_duplicates_var = tk.BooleanVar(value=True)
        self.auto_delete_var = tk.BooleanVar(value=False)

        # Посилання на Win32 Drag & Drop ресурси
        self._wndproc_ref = None
        self._old_wndproc = None

        self._init_ui()
        self.set_active_pane(self.left_pane)

        # Завантажуємо початковий вміст правої ПК-панелі одразу
        self.right_pane.refresh()

        # Підключаємо зовнішній Windows Drag & Drop через Win32 API
        self.root.after(150, self._setup_windows_drop)

        # Запускаємо фоновий моніторинг ADB
        threading.Thread(target=self.adb_monitor_loop, daemon=True).start()

    def _init_ui(self):
        # Верхній статус підключення ADB
        self.header_frame = tk.Frame(self.root, bg="#ECEFF1", bd=1, relief="solid")
        self.header_frame.pack(fill="x", padx=10, pady=(8, 4))

        self.status_icon = tk.Label(self.header_frame, text="🔄", font=("Segoe UI Emoji", 13), bg="#ECEFF1")
        self.status_icon.pack(side="left", padx=(8, 4), pady=4)

        self.status_label = tk.Label(
            self.header_frame,
            text="Перевірка підключення смартфона через ADB...",
            font=("Arial", 10, "bold"),
            bg="#ECEFF1",
            fg="#455A64"
        )
        self.status_label.pack(side="left", padx=4, pady=4)

        tk.Button(
            self.header_frame,
            text="🔄 Перепідключити ADB",
            command=self.manual_device_check,
            font=("Arial", 8),
            padx=8
        ).pack(side="right", padx=(4, 8), pady=4)

        self.btn_space_analyzer = tk.Button(
            self.header_frame,
            text="📊 Аналізатор пам'яті",
            command=self.open_space_analyzer,
            font=("Arial", 8, "bold"),
            bg="#E1F5FE",
            fg="#0277BD",
            padx=8
        )
        self.btn_space_analyzer.pack(side="right", padx=4, pady=4)

        self.btn_wifi = tk.Button(
            self.header_frame,
            text="📶 Wi-Fi підключення",
            command=self.open_wifi_dialog,
            font=("Arial", 8, "bold"),
            bg="#E8F5E9",
            fg="#1B5E20",
            padx=8
        )
        self.btn_wifi.pack(side="right", padx=4, pady=4)

        self.btn_safe_eject = tk.Button(
            self.header_frame,
            text="⏏️ Безпечне від'єднання",
            command=self.safe_eject_device,
            font=("Arial", 8, "bold"),
            bg="#FFEBEE",
            fg="#C62828",
            padx=8
        )
        # Спочатку схована, з'являється при активному з'єднанні (USB або Wi-Fi)

        tk.Button(
            self.header_frame,
            text="⇄ Поміняти панелі місцями",
            command=self.swap_panes,
            font=("Arial", 8, "bold"),
            padx=8
        ).pack(side="right", padx=4, pady=4)

        # Основна двопанельна область (з можливістю змінювати пропорції повзунком)
        self.paned = tk.PanedWindow(self.root, orient=tk.HORIZONTAL, sashwidth=6, sashrelief=tk.RAISED, bg="#B0BEC5")
        self.paned.pack(fill="both", expand=True, padx=10, pady=4)

        default_pc_dir = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.exists(default_pc_dir):
            default_pc_dir = os.path.expanduser("~")

        self.left_pane = FilePane(self.paned, self, side="left", initial_mode="phone", initial_path="/sdcard")
        self.right_pane = FilePane(self.paned, self, side="right", initial_mode="pc", initial_path=default_pc_dir)

        self.paned.add(self.left_pane.outer_frame, minsize=400, stretch="always")
        self.paned.add(self.right_pane.outer_frame, minsize=400, stretch="always")

        self.active_pane = self.left_pane

        # Нижня панель опцій, прогресу та F-кнопок
        bottom_frame = tk.Frame(self.root)
        bottom_frame.pack(fill="x", padx=10, pady=(2, 8))

        # Опції перенесення
        options_frame = tk.Frame(bottom_frame)
        options_frame.pack(fill="x", pady=(0, 4))

        tk.Checkbutton(
            options_frame,
            text="✔️ Пропускати дублікати (якщо збігається розмір у цільовій панелі)",
            variable=self.skip_duplicates_var,
            font=("Arial", 9)
        ).pack(side="left", padx=(0, 16))

        tk.Checkbutton(
            options_frame,
            text="🗑️ Автовидалення оригіналу після F5 Копіювання (якщо перевірено розмір)",
            variable=self.auto_delete_var,
            fg="#B71C1C",
            font=("Arial", 9)
        ).pack(side="left")

        # Прогрес-бари (Поточний файл + Загальний прогрес) і статус операції
        prog_frame = tk.Frame(bottom_frame)
        prog_frame.pack(fill="x", pady=(0, 6))

        cur_prog_row = tk.Frame(prog_frame)
        cur_prog_row.pack(fill="x", pady=(0, 2))
        tk.Label(cur_prog_row, text="Файл:", font=("Arial", 8, "bold"), width=7, anchor="w").pack(side="left")
        self.file_progress_bar = ttk.Progressbar(cur_prog_row, orient="horizontal", mode="determinate", maximum=100)
        self.file_progress_bar.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.file_progress_pct_label = tk.Label(cur_prog_row, text="0%", font=("Consolas", 8, "bold"), width=6, anchor="e")
        self.file_progress_pct_label.pack(side="left")

        tot_prog_row = tk.Frame(prog_frame)
        tot_prog_row.pack(fill="x", pady=(0, 3))
        tk.Label(tot_prog_row, text="Всього:", font=("Arial", 8, "bold"), width=7, anchor="w").pack(side="left")
        self.progress_bar = ttk.Progressbar(tot_prog_row, orient="horizontal", mode="determinate", maximum=100)
        self.progress_bar.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.total_progress_pct_label = tk.Label(tot_prog_row, text="0%", font=("Consolas", 8, "bold"), width=6, anchor="e")
        self.total_progress_pct_label.pack(side="left")

        status_row = tk.Frame(prog_frame)
        status_row.pack(fill="x")

        self.progress_status_label = tk.Label(
            status_row,
            text="Готово до роботи. 🖱️ Drag & Drop між панелями або з Windows | Tab — змінити панель | F5 — Копіювати | F6 — Перемістити | F8/Del — Видалити",
            font=("Arial", 9),
            fg="#444",
            anchor="w"
        )
        self.progress_status_label.pack(side="left", fill="x", expand=True)

        self.btn_abort = tk.Button(
            status_row,
            text="🛑 Скасувати",
            command=self.abort_transfer_action,
            state="disabled",
            width=12
        )
        self.btn_abort.pack(side="right", padx=(6, 0))

        # Кнопки дій (стиль Total Commander F2 - F8)
        fbar = tk.Frame(bottom_frame)
        fbar.pack(fill="x")

        self.btn_f2 = tk.Button(fbar, text="F2 Перейменувати", font=("Arial", 9, "bold"), command=self.rename_selected, pady=5)
        self.btn_f2.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.btn_f5 = tk.Button(fbar, text="F5 Копіювати ➔", font=("Arial", 9, "bold"), bg="#2E7D32", fg="white", command=lambda: self.start_transfer(move=False), pady=5)
        self.btn_f5.pack(side="left", fill="x", expand=True, padx=4)

        self.btn_f6 = tk.Button(fbar, text="F6 Перемістити ➔", font=("Arial", 9, "bold"), bg="#1565C0", fg="white", command=lambda: self.start_transfer(move=True), pady=5)
        self.btn_f6.pack(side="left", fill="x", expand=True, padx=4)

        self.btn_f7 = tk.Button(fbar, text="F7 Нова папка", font=("Arial", 9, "bold"), command=self.create_new_folder, pady=5)
        self.btn_f7.pack(side="left", fill="x", expand=True, padx=4)

        self.btn_f8 = tk.Button(fbar, text="F8 / Del Видалити", font=("Arial", 9, "bold"), fg="#C62828", command=self.confirm_delete_selected, pady=5)
        self.btn_f8.pack(side="left", fill="x", expand=True, padx=(4, 0))

        # Глобальні гарячі клавіші Total Commander
        self.root.bind("<Tab>", self._on_tab_key)
        self.root.bind("<F2>", lambda e: self.rename_selected())
        self.root.bind("<F5>", lambda e: self.start_transfer(move=False))
        self.root.bind("<F6>", lambda e: self.start_transfer(move=True))
        self.root.bind("<F7>", lambda e: self.create_new_folder())
        self.root.bind("<F8>", lambda e: self.confirm_delete_selected())
        self.root.bind("<Control-r>", lambda e: self.active_pane.refresh())
        self.root.bind("<Control-R>", lambda e: self.active_pane.refresh())
        self.root.bind("<Control-i>", lambda e: self.open_space_analyzer())
        self.root.bind("<Control-I>", lambda e: self.open_space_analyzer())
        self.root.bind("<Control-F3>", lambda e: (self.active_pane.sort_by("name"), "break")[1])
        self.root.bind("<Control-F4>", lambda e: (self.active_pane.sort_by("ext"), "break")[1])
        self.root.bind("<Control-F5>", lambda e: (self.active_pane.sort_by("date"), "break")[1])
        self.root.bind("<Control-F6>", lambda e: (self.active_pane.sort_by("size"), "break")[1])

    def _on_tab_key(self, event):
        target = self.right_pane if self.active_pane == self.left_pane else self.left_pane
        self.set_active_pane(target)
        target.tree.focus_set()
        return "break"

    def set_active_pane(self, pane):
        self.active_pane = pane
        self.left_pane.set_active(pane == self.left_pane)
        self.right_pane.set_active(pane == self.right_pane)
        self.update_transfer_buttons()

    def update_transfer_buttons(self):
        src = self.active_pane
        dst = src.get_other_pane()
        arrow = "➔" if src.side == "left" else "⬅"
        src_name = "Телефон" if src.mode == "phone" else "ПК"
        dst_name = "Телефон" if dst.mode == "phone" else "ПК"

        self.btn_f5.config(text=f"F5 Копіювати ({src_name} {arrow} {dst_name})")
        self.btn_f6.config(text=f"F6 Перемістити ({src_name} {arrow} {dst_name})")

    def swap_panes(self):
        """Міняє місцями вміст та режими лівої і правої панелей"""
        l_mode, l_path = self.left_pane.mode, self.left_pane.current_path
        r_mode, r_path = self.right_pane.mode, self.right_pane.current_path

        self.left_pane.set_mode(r_mode, r_path)
        self.right_pane.set_mode(l_mode, l_path)
        self.set_active_pane(self.left_pane if self.active_pane == self.right_pane else self.right_pane)

    # --- ADB інфраструктура та моніторинг ---

    def execute_adb(self, args, device_id=_UNSET, timeout=20):
        resolved_dev = self.current_device_id if device_id is _UNSET else device_id
        return run_adb(args, device_id=resolved_dev, timeout=timeout, strip_output=False)

    def manual_device_check(self):
        self.is_ejected = False
        threading.Thread(target=self._check_device_state, daemon=True).start()

    def adb_monitor_loop(self):
        while self.running:
            self._check_device_state()
            time.sleep(3)

    def _check_device_state(self):
        ret, stdout, stderr = self.execute_adb(["devices"])

        if ret == -1:
            self.safe_after(0, self.update_device_ui, "error", "⚠️ ADB не знайдено в системі! Встановіть Android SDK Platform-Tools.")
            return

        lines = [l.strip() for l in stdout.strip().split("\n")[1:] if l.strip()]
        connected_devices = []
        for line in lines:
            parts = line.split()
            if len(parts) >= 2:
                connected_devices.append((parts[0], parts[1]))

        if not connected_devices:
            self.is_ejected = False
            was_connected = self.current_device_id is not None
            self.current_device_id = None
            self.device_model = ""
            self.safe_after(0, self.update_device_ui, "disconnected", "🔴 Смартфон не підключено (увімкніть USB-налагодження)")
            if was_connected:
                self.safe_after(0, self._on_phone_disconnected)
            return

        if self.is_ejected:
            # Пристрій було безпечно від'єднано користувачем
            return

        active = [d for d in connected_devices if d[1] == "device"]
        unauthorized = [d for d in connected_devices if d[1] == "unauthorized"]

        if active:
            dev_id = active[0][0]
            is_wifi = ":" in dev_id
            state_key = "connected_wifi" if is_wifi else "connected"
            if dev_id != self.current_device_id:
                self.current_device_id = dev_id
                _, model_out, _ = self.execute_adb(["shell", "getprop", "ro.product.model"], device_id=dev_id, timeout=8)
                _, brand_out, _ = self.execute_adb(["shell", "getprop", "ro.product.brand"], device_id=dev_id, timeout=8)
                model_name = f"{brand_out.strip()} {model_out.strip()}".strip() or dev_id
                self.device_model = model_name
                prefix = "📶 Wi-Fi підключено" if is_wifi else "🟢 Підключено"
                self.safe_after(0, self.update_device_ui, state_key, f"{prefix}: {model_name} (ID: {dev_id})")
                self.safe_after(0, self._on_phone_connected)
            else:
                prefix = "📶 Wi-Fi підключено" if is_wifi else "🟢 Підключено"
                self.safe_after(0, self.update_device_ui, state_key, f"{prefix}: {self.device_model} (ID: {dev_id})")
        elif unauthorized:
            dev_id = unauthorized[0][0]
            self.current_device_id = None
            self.safe_after(0, self.update_device_ui, "unauthorized", f"🟡 Телефон {dev_id} не авторизовано. Натисніть «Дозволити» на екрані телефона!")
        else:
            self.current_device_id = None
            self.safe_after(0, self.update_device_ui, "other", f"⚪ Пристрій у стані: {connected_devices[0][1]}")

    def _on_phone_connected(self):
        for pane in (self.left_pane, self.right_pane):
            if pane.mode == "phone":
                pane.refresh()

    def _on_phone_disconnected(self):
        for pane in (self.left_pane, self.right_pane):
            if pane.mode == "phone":
                pane.clear_file_list("Смартфон відключено")
            else:
                pane.render_file_tree()

    def update_device_ui(self, state, text):
        colors = {
            "connected": ("#1B5E20", "#E8F5E9", "🟢"),
            "connected_wifi": ("#0D47A1", "#E3F2FD", "📶"),
            "disconnected": ("#B71C1C", "#FFEBEE", "🔴"),
            "unauthorized": ("#E65100", "#FFF3E0", "🟡"),
            "error": ("#B71C1C", "#FFCDD2", "⚠️"),
            "ejecting": ("#E65100", "#FFF3E0", "⏳"),
            "other": ("#37474F", "#ECEFF1", "⚪")
        }
        fg, bg, icon = colors.get(state, ("#37474F", "#ECEFF1", "⚪"))
        self.header_frame.config(bg=bg)
        self.status_icon.config(text=icon, bg=bg)
        self.status_label.config(text=text, fg=fg, bg=bg)

        if state == "connected_wifi":
            self.btn_wifi.config(text="📶 Меню Wi-Fi", bg="#BBDEFB", fg="#0D47A1")
            self.btn_safe_eject.config(
                text="⏏️ Від'єднати (Wi-Fi)",
                state="normal",
                bg="#FFEBEE",
                fg="#C62828"
            )
            try:
                self.btn_safe_eject.pack_info()
            except Exception:
                self.btn_safe_eject.pack(side="right", padx=4, pady=4, before=self.btn_wifi)

        elif state == "connected":
            self.btn_wifi.config(text="📶 Перемкнути на Wi-Fi", bg="#E8F5E9", fg="#1B5E20")
            self.btn_safe_eject.config(
                text="⏏️ Безпечне від'єднання (USB)",
                state="normal",
                bg="#FFEBEE",
                fg="#C62828"
            )
            try:
                self.btn_safe_eject.pack_info()
            except Exception:
                self.btn_safe_eject.pack(side="right", padx=4, pady=4, before=self.btn_wifi)

        elif state == "ejecting":
            self.btn_safe_eject.config(state="disabled")

        else:
            self.btn_wifi.config(text="📶 Wi-Fi підключення", bg="#F5F5F5", fg="#333333")
            self.btn_safe_eject.pack_forget()

    def open_wifi_dialog(self):
        WiFiManagerDialog(self.root, self)

    def safe_eject_device(self):
        """Безпечне від'єднання пристрою (скидання кешу sync + розрив з'єднання)"""
        if self.is_busy:
            messagebox.showerror(
                "Передача файлів триває",
                "Неможливо безпечно від'єднати смартфон: зараз виконується копіювання/переміщення файлів!\n\n"
                "Зупиніть передачу або зачекайте її завершення."
            )
            return

        if not self.current_device_id:
            messagebox.showinfo("Пристрій не підключено", "Наразі немає активного підключення до смартфона.")
            return

        dev_id = self.current_device_id
        is_wifi = ":" in dev_id
        dev_name = self.device_model or dev_id
        conn_text = "Wi-Fi" if is_wifi else "USB"

        if not messagebox.askyesno(
            "Безпечне від'єднання пристрою",
            f"Безпечно від'єднати {dev_name} ({conn_text})?\n\n"
            "• Усі операції запису будуть примусово скинуті на накопичувач (adb shell sync).\n"
            "• Це гарантує цілісність даних перед вийманням кабелю або закриттям зв'язку."
        ):
            return

        self.update_device_ui("ejecting", f"⏳ Безпечне від'єднання {dev_name}... Синхронізація (sync)")

        def task():
            # 1. Примусове скидання файлового кешу на накопичувач
            self.execute_adb(["shell", "sync"], device_id=dev_id, timeout=15)

            # 2. Якщо Wi-Fi - розриваємо ADB-сесію
            if is_wifi:
                self.execute_adb(["disconnect", dev_id], device_id=None, timeout=10)

            self.is_ejected = True
            self.current_device_id = None
            self.device_model = ""

            def on_done():
                self._on_phone_disconnected()
                if is_wifi:
                    self.update_device_ui("disconnected", f"⏏️ Бездротове з'єднання безпечно закрито ({dev_name})")
                    messagebox.showinfo(
                        "Безпечне від'єднання",
                        f"✅ Кеш файлової системи збережено на накопичувач.\n\n"
                        f"Бездротове з'єднання з {dev_name} розірвано."
                    )
                else:
                    self.update_device_ui("disconnected", f"⏏️ Пристрій готовий до від'єднання: можна виймати USB-кабель ({dev_name})")
                    messagebox.showinfo(
                        "Безпечне від'єднання",
                        f"✅ Всі операції запису завершено (sync виконано).\n\n"
                        f"Тепер ви можете безпечно від'єднати USB-кабель від комп'ютера."
                    )

            self.safe_after(0, on_done)

        threading.Thread(target=task, daemon=True).start()

    def open_space_analyzer(self):
        if not self.current_device_id:
            messagebox.showwarning("Пристрій не підключено", "Під'єднайте телефон через USB або Wi-Fi для аналізу пам'яті!")
            return
        SpaceAnalyzerDialog(self.root, self)

    def navigate_phone_pane(self, target_path):
        """Перехід у вказану папку на телефоні у активній або першій доступній телефонній панелі"""
        pane = None
        if self.active_pane.mode == "phone":
            pane = self.active_pane
        elif self.left_pane.mode == "phone":
            pane = self.left_pane
        elif self.right_pane.mode == "phone":
            pane = self.right_pane

        if pane:
            self.set_active_pane(pane)
            pane.navigate_to(target_path)
            self.root.lift()

    # --- Блокування / розблокування дій під час передачі ---

    def _set_busy(self, busy):
        self.is_busy = busy
        state_normal = "disabled" if busy else "normal"
        self.btn_f2.config(state=state_normal)
        self.btn_f5.config(state=state_normal)
        self.btn_f6.config(state=state_normal)
        self.btn_f7.config(state=state_normal)
        self.btn_f8.config(state=state_normal)
        self.btn_abort.config(state="normal" if busy else "disabled")

    def abort_transfer_action(self):
        self.transfer_engine.request_abort()
        self.progress_status_label.config(text="Зупинка операції користувачем...")

    # --- Копіювання (F5) та Переміщення (F6) між панелями ---

    def start_transfer(self, move=False):
        if self.is_busy:
            return

        src_pane = self.active_pane
        dst_pane = src_pane.get_other_pane()

        selected = src_pane.get_selected_items()
        if not selected:
            messagebox.showwarning("Виберіть файли", "Будь ласка, виберіть файли або папки в активній панелі!")
            return

        dev_id = self.current_device_id
        if (src_pane.mode == "phone" or dst_pane.mode == "phone") and not dev_id:
            messagebox.showwarning("Пристрій не підключено", "Підключіть смартфон через ADB для операцій з телефоном!")
            return

        # Перевірка на однакову папку
        if src_pane.mode == dst_pane.mode:
            if src_pane.mode == "phone" and src_pane.current_path == dst_pane.current_path:
                messagebox.showwarning("Однакова папка", "Вихідна та цільова папки на телефоні однакові!")
                return
            if src_pane.mode == "pc" and os.path.normcase(src_pane.current_path) == os.path.normcase(dst_pane.current_path):
                messagebox.showwarning("Однакова папка", "Вихідна та цільова папки на ПК однакові!")
                return

        if dst_pane.mode == "pc" and not os.path.exists(dst_pane.current_path):
            try:
                os.makedirs(dst_pane.current_path, exist_ok=True)
            except Exception as e:
                messagebox.showerror("Помилка", f"Не вдалося створити папку на ПК:\n{e}")
                return

        delete_source = move or self.auto_delete_var.get()

        if move:
            total_size = sum(i["size"] for i in selected if i["size"])
            size_info = f" ({format_size(total_size)})" if total_size > 0 else ""
            src_lbl = "Телефон" if src_pane.mode == "phone" else "ПК"
            dst_lbl = "Телефон" if dst_pane.mode == "phone" else "ПК"
            confirm = messagebox.askyesno(
                "Підтвердження переміщення (F6)",
                f"Перемістити {len(selected)} елемент(ів){size_info}\n"
                f"з [{src_lbl}]: {src_pane.current_path}\n"
                f"у [{dst_lbl}]: {dst_pane.current_path}?"
            )
            if not confirm:
                return

        skip_dupes = self.skip_duplicates_var.get()

        self._set_busy(True)
        self.transfer_engine.reset()

        threading.Thread(
            target=self._transfer_worker,
            args=(selected, src_pane, dst_pane, move, delete_source, skip_dupes, None, dev_id),
            daemon=True
        ).start()

    def start_transfer_items(self, items, src_pane, dst_pane, dst_dir=None, move=False):
        """Запуск копіювання або переміщення списку items у цільову папку (Drag & Drop)"""
        if self.is_busy:
            messagebox.showinfo("Зайнято", "Зачекайте завершення поточної операції передачі!")
            return

        if not items:
            return

        dev_id = self.current_device_id
        if (src_pane.mode == "phone" or dst_pane.mode == "phone") and not dev_id:
            messagebox.showwarning("Пристрій не підключено", "Підключіть смартфон через ADB для операцій з телефоном!")
            return

        target_dir = dst_dir if dst_dir else dst_pane.current_path

        # Перевірка на однакову папку
        if src_pane.mode == dst_pane.mode:
            if src_pane.mode == "phone" and src_pane.current_path == target_dir:
                messagebox.showwarning("Однакова папка", "Вихідна та цільова папки на телефоні однакові!")
                return
            if src_pane.mode == "pc" and os.path.normcase(src_pane.current_path) == os.path.normcase(target_dir):
                messagebox.showwarning("Однакова папка", "Вихідна та цільова папки на ПК однакові!")
                return

        if dst_pane.mode == "pc" and not os.path.exists(target_dir):
            try:
                os.makedirs(target_dir, exist_ok=True)
            except Exception as e:
                messagebox.showerror("Помилка", f"Не вдалося створити папку на ПК:\n{e}")
                return

        delete_source = move
        skip_dupes = self.skip_duplicates_var.get()

        self._set_busy(True)
        self.transfer_engine.reset()

        threading.Thread(
            target=self._transfer_worker,
            args=(items, src_pane, dst_pane, move, delete_source, skip_dupes, target_dir, dev_id),
            daemon=True
        ).start()

    def get_pane_at(self, root_x, root_y):
        """Повертає панель (left_pane або right_pane), над якою знаходяться екранні координати"""
        try:
            left_box = (
                self.left_pane.outer_frame.winfo_rootx(),
                self.left_pane.outer_frame.winfo_rooty(),
                self.left_pane.outer_frame.winfo_width(),
                self.left_pane.outer_frame.winfo_height(),
            )
            if (left_box[0] <= root_x <= left_box[0] + left_box[2] and
                left_box[1] <= root_y <= left_box[1] + left_box[3]):
                return self.left_pane

            right_box = (
                self.right_pane.outer_frame.winfo_rootx(),
                self.right_pane.outer_frame.winfo_rooty(),
                self.right_pane.outer_frame.winfo_width(),
                self.right_pane.outer_frame.winfo_height(),
            )
            if (right_box[0] <= root_x <= right_box[0] + right_box[2] and
                right_box[1] <= root_y <= right_box[1] + right_box[3]):
                return self.right_pane
        except Exception:
            pass
        return None

    def get_target_dir_from_pane(self, pane, root_x, root_y):
        """Повертає (target_dir, folder_name або None) для панелі та екранних координат"""
        default_dir = pane.current_path
        try:
            tree = pane.tree
            t_x = root_x - tree.winfo_rootx()
            t_y = root_y - tree.winfo_rooty()
            if 0 <= t_x <= tree.winfo_width() and 0 <= t_y <= tree.winfo_height():
                iid = tree.identify_row(t_y)
                if iid:
                    name = pane.iid_to_name.get(iid)
                    item = pane.files_by_name.get(name) if name is not None else None
                    if item and item["is_dir"]:
                        if pane.mode == "phone":
                            sub_dir = f"{pane.current_path.rstrip('/')}/{name}"
                        else:
                            sub_dir = os.path.join(pane.current_path, name)
                        return sub_dir, name
        except Exception:
            pass
        return default_dir, None

    def _setup_windows_drop(self):
        """Реєстрація вікна як Drop Target для перетягування файлів з Windows Explorer"""
        if os.name != "nt" or shell32 is None or _SetWindowLongPtr is None:
            return
        try:
            self.root.update_idletasks()
            hwnd = self.root.winfo_id()
            shell32.DragAcceptFiles(hwnd, True)

            def py_wndproc(h, msg, wp, lp):
                if msg == WM_DROPFILES:
                    try:
                        hDrop = ctypes.c_void_p(wp)
                        count = shell32.DragQueryFileW(hDrop, 0xFFFFFFFF, None, 0)
                        dropped_paths = []
                        for i in range(count):
                            size = shell32.DragQueryFileW(hDrop, i, None, 0)
                            buf = ctypes.create_unicode_buffer(size + 1)
                            shell32.DragQueryFileW(hDrop, i, buf, size + 1)
                            dropped_paths.append(buf.value)

                        pt = wintypes.POINT()
                        shell32.DragQueryPoint(hDrop, ctypes.byref(pt))
                        shell32.DragFinish(hDrop)

                        # Тут не можна викликати tkinter: процедура вікна працює всередині циклу подій Tcl,
                        # і виклик обнуляє збережений стан потоку Python, тож наступний колбек Tk валить
                        # інтерпретатор (Fatal Python error: PyEval_RestoreThread). З іншого потоку
                        # tkinter сам передає виклик у головний цикл, як для решти фонових задач.
                        threading.Thread(
                            target=self.safe_after,
                            args=(0, self.handle_external_dropped_files, dropped_paths, pt.x, pt.y),
                            daemon=True,
                        ).start()
                        return 0
                    except Exception:
                        pass
                return CallWindowProc(self._old_wndproc, h, msg, wp, lp)

            self._wndproc_ref = WNDPROC(py_wndproc)
            self._old_wndproc = _SetWindowLongPtr(hwnd, GWLP_WNDPROC, ctypes.cast(self._wndproc_ref, ctypes.c_void_p))
        except Exception:
            pass

    def handle_external_dropped_files(self, dropped_paths, client_x, client_y):
        """Обробка файлів, перетягнутих з Провідника Windows у вікно програми"""
        if self.is_busy:
            messagebox.showinfo("Зайнято", "Зачекайте завершення поточної операції передачі!")
            return

        if not dropped_paths:
            return

        root_x = self.root.winfo_rootx() + client_x
        root_y = self.root.winfo_rooty() + client_y

        target_pane = self.get_pane_at(root_x, root_y)
        if not target_pane:
            target_pane = self.active_pane

        target_dir, target_folder_name = self.get_target_dir_from_pane(target_pane, root_x, root_y)

        dev_id = self.current_device_id
        if target_pane.mode == "phone" and not dev_id:
            messagebox.showwarning("Телефон не підключено", "Підключіть смартфон з увімкненим USB-налагодженням для завантаження файлів!")
            return

        items = []
        skipped_same_dir = 0
        target_norm = os.path.normcase(os.path.abspath(target_dir)) if target_pane.mode == "pc" else None

        for p in dropped_paths:
            if not os.path.exists(p):
                continue
            clean_p = p.rstrip(r"\/")
            if not clean_p:
                continue
            is_dir = os.path.isdir(clean_p)
            if target_pane.mode == "pc":
                src_parent_norm = os.path.normcase(os.path.abspath(os.path.dirname(clean_p)))
                if src_parent_norm == target_norm:
                    skipped_same_dir += 1
                    continue
                if is_dir and is_subpath_conflict("pc", clean_p, target_dir):
                    messagebox.showwarning(
                        "Неприпустима операція",
                        f"Неможливо скопіювати папку саму в себе або її підпапку:\n{clean_p}"
                    )
                    continue
            name = os.path.basename(clean_p)
            sz = get_local_path_size(clean_p) if is_dir else os.path.getsize(clean_p)
            items.append({
                "name": name,
                "is_dir": is_dir,
                "is_link": os.path.islink(clean_p),
                "size": sz,
                "date": "",
                "local_full_path": clean_p
            })

        if not items:
            if skipped_same_dir > 0:
                messagebox.showinfo("Однакова папка", "Перетягнуті елементи вже знаходяться у цільовій папці!")
            return

        total_size = sum(i["size"] for i in items if i["size"])
        size_info = f" ({format_size(total_size)})" if total_size > 0 else ""
        dst_lbl = "папку на телефоні" if target_pane.mode == "phone" else "папку на ПК"

        confirm = messagebox.askyesno(
            "Drag & Drop завантаження",
            f"Завантажити {len(items)} елемент(ів){size_info}\n"
            f"у {dst_lbl}:\n{target_dir}?"
        )
        if not confirm:
            return

        dummy_src_pane = DummyLocalPane(os.path.dirname(dropped_paths[0]))

        self._set_busy(True)
        self.transfer_engine.reset()
        skip_dupes = self.skip_duplicates_var.get()

        threading.Thread(
            target=self._transfer_worker,
            args=(items, dummy_src_pane, target_pane, False, False, skip_dupes, target_dir, dev_id),
            daemon=True
        ).start()

    def pull_paths_from_phone(self, entries, dst_folder, device_id=None, on_complete=None):
        """Копіювання вибраних шляхів із телефона на ПК (для Space Analyzer) через основний рушій передачі"""
        if self.is_busy:
            messagebox.showinfo("Зайнято", "Зачекайте завершення поточної операції передачі у головному вікні!")
            return False

        dev_id = device_id or self.current_device_id
        if not dev_id:
            messagebox.showwarning("Пристрій не підключено", "Смартфон не підключено!")
            return False

        os.makedirs(dst_folder, exist_ok=True)
        dst_pane = None
        for p in (self.left_pane, self.right_pane):
            if p.mode == "pc":
                dst_pane = p
                break
        if dst_pane is None:
            dst_pane = DummyLocalPane(dst_folder, mode="pc")

        self._set_busy(True)
        self.transfer_engine.reset()
        skip_dupes = self.skip_duplicates_var.get()

        def prepare_and_run():
            items = []
            for entry in entries:
                if self.transfer_engine.abort_transfer:
                    break
                r_path = entry["path"].rstrip("/") or "/"
                is_dir = entry.get("is_dir")
                if is_dir is None:
                    rc_d, out_d, _ = self.execute_adb(["shell", f"test -d {adb_quote(r_path)} && echo DIR"], device_id=dev_id, timeout=10)
                    is_dir = (rc_d == 0 and "DIR" in out_d)
                sz = entry.get("size")
                if not is_dir and sz is None:
                    sz = get_phone_path_size(r_path, False, device_id=dev_id)
                items.append({
                    "name": os.path.basename(r_path),
                    "is_dir": bool(is_dir),
                    "is_link": False,
                    "size": sz,
                    "date": "",
                    "remote_full_path": r_path
                })

            dummy_src = DummyLocalPane("/sdcard", mode="phone")
            self._transfer_worker(
                items, dummy_src, dst_pane, False, False, skip_dupes, dst_folder, dev_id, on_complete=on_complete
            )

        threading.Thread(target=prepare_and_run, daemon=True).start()
        return True

    def _update_transfer_progress_ui(self, file_pct, total_pct, status_text):
        self.file_progress_bar.configure(mode="determinate", value=file_pct)
        self.file_progress_pct_label.config(text=f"{file_pct:.0f}%")
        self.progress_bar.configure(mode="determinate", value=total_pct)
        self.total_progress_pct_label.config(text=f"{total_pct:.0f}%")
        self.progress_status_label.config(text=status_text)

    def _transfer_worker(
        self, items, src_pane, dst_pane, is_move, delete_source,
        skip_dupes=False, dst_target_dir=None, device_id=None, on_complete=None
    ):
        dev_id = device_id if device_id is not None else self.current_device_id
        total_selected = len(items)

        def on_progress(file_pct, total_pct, status_txt):
            self.safe_after(0, self._update_transfer_progress_ui, file_pct, total_pct, status_txt)

        def on_error(name, err_msg):
            self.safe_after(
                0,
                lambda n=name, e=err_msg: messagebox.showerror(
                    "Помилка операції", f"Не вдалося обробити «{n}»:\n{e}"
                ),
            )

        success_count, skipped_count, deleted_count = self.transfer_engine.execute_transfer(
            items=items,
            src_pane=src_pane,
            dst_pane=dst_pane,
            is_move=is_move,
            delete_source=delete_source,
            skip_dupes=skip_dupes,
            dst_target_dir=dst_target_dir,
            device_id=dev_id,
            on_progress=on_progress,
            on_error=on_error,
        )

        self.safe_after(
            0,
            lambda: self._on_transfer_finished(
                src_pane, dst_pane, is_move, success_count, skipped_count, deleted_count, total_selected, on_complete
            )
        )

    def _on_transfer_finished(self, src_pane, dst_pane, is_move, success, skipped, deleted, total, on_complete=None):
        aborted = self.transfer_engine.abort_transfer
        self._set_busy(False)
        self.file_progress_bar.stop()
        self.progress_bar.stop()

        if not aborted:
            self.file_progress_bar.configure(mode="determinate", value=100)
            self.file_progress_pct_label.config(text="100%")
            self.progress_bar.configure(mode="determinate", value=100)
            self.total_progress_pct_label.config(text="100%")

        dst_pane.refresh()
        if deleted > 0:
            src_pane.refresh()

        if on_complete is not None:
            try:
                on_complete(success, skipped, total, aborted)
            except Exception:
                pass

        op_name = "Переміщення" if is_move else "Копіювання"
        if aborted:
            status = f"{op_name} зупинено. Оброблено: {success}, пропущено: {skipped} з {total}."
            self.progress_status_label.config(text=status)
        else:
            failed = total - success - skipped
            if failed > 0:
                status = f"⚠️ {op_name} завершено з помилками. Оброблено: {success}, не вдалося: {failed}"
            else:
                status = f"✅ {op_name} завершено! Оброблено: {success}"
            if skipped > 0:
                status += f", пропущено (дублікати): {skipped}"
            if deleted > 0:
                status += f", видалено оригіналів: {deleted}"
            self.progress_status_label.config(text=status)

            headline = f"{op_name} завершено з помилками." if failed > 0 else f"{op_name} завершено!"
            details = f"{headline}\n\n• Вибрано: {total}\n• Успішно оброблено: {success}\n• Пропущено дублікатів: {skipped}"
            if deleted > 0:
                details += f"\n• Видалено з вихідної папки: {deleted}"
            if failed > 0:
                details += f"\n• Не вдалося: {failed}"
                messagebox.showwarning("Завершено з помилками", details)
            else:
                messagebox.showinfo("Готово", details)

    # --- Нова папка (F7), Перейменування (F2), Видалення (F8/Del) ---

    def create_new_folder(self):
        if self.is_busy:
            return
        pane = self.active_pane
        dev_id = self.current_device_id
        if pane.mode == "phone" and not dev_id:
            messagebox.showwarning("Помилка", "Смартфон не підключено!")
            return

        folder_name = simpledialog.askstring("Нова папка (F7)", f"Введіть назву нової папки у:\n{pane.current_path}", parent=self.root)
        if not folder_name or not folder_name.strip():
            return
        folder_name = folder_name.strip()

        if pane.mode == "phone":
            base_path = pane.current_path.rstrip('/')
            new_path = f"{base_path}/{folder_name}"
            safe_path = new_path.replace("'", "'\\''")
            self.progress_status_label.config(text=f"⏳ Створення папки на телефоні: {folder_name}...")

            def mkdir_task():
                ret, out, err = self.execute_adb(["shell", f"mkdir -p '{safe_path}'"], device_id=dev_id, timeout=15)

                def on_done():
                    if ret == 0:
                        self.progress_status_label.config(text=f"📁 Створено папку на телефоні: {folder_name}")
                        pane.refresh()
                    else:
                        self.progress_status_label.config(text="Помилка створення папки")
                        messagebox.showerror("Помилка", f"Не вдалося створити папку:\n{err or out}")

                self.safe_after(0, on_done)

            threading.Thread(target=mkdir_task, daemon=True).start()
        else:
            new_path = os.path.join(pane.current_path, folder_name)
            try:
                os.makedirs(new_path, exist_ok=True)
                self.progress_status_label.config(text=f"📁 Створено папку на ПК: {folder_name}")
                pane.refresh()
            except Exception as e:
                messagebox.showerror("Помилка", f"Не вдалося створити папку:\n{e}")

    def rename_selected(self):
        if self.is_busy:
            return
        pane = self.active_pane
        selected = pane.get_selected_items()
        if len(selected) != 1:
            messagebox.showwarning("Перейменування (F2)", "Виберіть рівно один файл або папку для перейменування!")
            return

        old_name = selected[0]["name"]
        new_name = simpledialog.askstring("Перейменувати (F2)", "Нова назва:", initialvalue=old_name, parent=self.root)
        if not new_name or not new_name.strip() or new_name.strip() == old_name:
            return
        new_name = new_name.strip()
        if "/" in new_name or "\\" in new_name or new_name in (".", ".."):
            messagebox.showerror("Помилка", "Некоректна назва файлу або папки (не використовуйте символи '/' або '\\')!")
            return

        if pane.mode == "phone":
            dev_id = self.current_device_id
            if not dev_id:
                messagebox.showwarning("Помилка", "Смартфон не підключено!")
                return
            base_path = pane.current_path.rstrip('/')
            old_path = f"{base_path}/{old_name}".replace("'", "'\\''")
            new_path = f"{base_path}/{new_name}".replace("'", "'\\''")
            cmd = f"if [ -e '{new_path}' ] || [ -L '{new_path}' ]; then echo '__EXISTS__'; exit 2; fi; mv '{old_path}' '{new_path}'"
            self.progress_status_label.config(text=f"⏳ Перейменування: {old_name} ➔ {new_name}...")

            def rename_task():
                ret, out, err = self.execute_adb(["shell", cmd], device_id=dev_id, timeout=15)

                def on_done():
                    if ret == 0:
                        self.progress_status_label.config(text=f"✏️ Перейменовано: {old_name} ➔ {new_name}")
                        pane.refresh()
                    elif ret == 2 or "__EXISTS__" in out:
                        self.progress_status_label.config(text="Перейменування скасовано: назва зайнята")
                        messagebox.showerror("Помилка", f"Елемент із назвою «{new_name}» вже існує у цій папці!")
                    else:
                        self.progress_status_label.config(text="Помилка перейменування")
                        messagebox.showerror("Помилка", f"Не вдалося перейменувати:\n{err or out}")

                self.safe_after(0, on_done)

            threading.Thread(target=rename_task, daemon=True).start()
        else:
            old_path = os.path.join(pane.current_path, old_name)
            new_path = os.path.join(pane.current_path, new_name)
            try:
                os.rename(old_path, new_path)
                self.progress_status_label.config(text=f"✏️ Перейменовано: {old_name} ➔ {new_name}")
                pane.refresh()
            except Exception as e:
                messagebox.showerror("Помилка", f"Не вдалося перейменувати:\n{e}")

    def confirm_delete_selected(self):
        if self.is_busy:
            return
        pane = self.active_pane
        dev_id = self.current_device_id
        if pane.mode == "phone" and not dev_id:
            messagebox.showwarning("Помилка", "Телефон не підключено!")
            return

        selected = pane.get_selected_items()
        if not selected:
            messagebox.showwarning("Виберіть файли", "Виберіть файли або папки для видалення в активній панелі!")
            return

        total_size = sum(i["size"] for i in selected if i["size"])
        size_str = f" ({format_size(total_size)})" if total_size > 0 else ""
        where = "з ТЕЛЕФОНА" if pane.mode == "phone" else "з КОМП'ЮТЕРА"

        msg = (
            f"⚠️ УВАГА! Ви дійсно бажаєте безповоротно видалити {where}:\n"
            f"• {len(selected)} елемент(ів){size_str}?\n\n"
            f"Папка: {pane.current_path}"
        )
        if not messagebox.askyesno("Підтвердження видалення (F8)", msg, icon="warning"):
            return

        self._set_busy(True)
        threading.Thread(target=self._delete_worker, args=(pane, selected, dev_id), daemon=True).start()

    def _delete_worker(self, pane, items, device_id=None):
        total = len(items)
        deleted = 0
        errors = []
        base_dir = pane.current_path

        for idx, item in enumerate(items, start=1):
            name = item["name"]
            is_dir = item["is_dir"]
            self.safe_after(0, lambda i=idx, t=total, n=name: self.progress_status_label.config(
                text=f"[{i}/{t}] Видалення: {n}..."
            ))

            if pane.mode == "phone":
                remote_path = f"{base_dir.rstrip('/')}/{name}"
                flag = "-rf" if is_dir else "-f"
                safe_remote = remote_path.replace("'", "'\\''")
                ret, out, err = self.execute_adb(["shell", f"rm {flag} '{safe_remote}'"], device_id=device_id, timeout=30)
                self.journal.record(
                    "delete", remote_path, result="ok" if ret == 0 else "error",
                    detail="" if ret == 0 else (err or out).strip(),
                )
                if ret == 0:
                    deleted += 1
                else:
                    reason = (err or out or "Невідома помилка ADB").strip()
                    errors.append(f"• {name}: {reason}")
            else:
                local_path = os.path.join(base_dir, name)
                try:
                    if is_dir and not item.get("is_link"):
                        shutil.rmtree(local_path)
                    else:
                        os.remove(local_path)
                    deleted += 1
                    self.journal.record("delete", local_path)
                except Exception as e:
                    self.journal.record("delete", local_path, result="error", detail=str(e))
                    errors.append(f"• {name}: {e}")

        def finish():
            self._set_busy(False)
            self.progress_status_label.config(text=f"🗑️ Видалено {deleted} з {total} елементів.")
            if errors:
                err_preview = "\n".join(errors[:6]) + ("\n..." if len(errors) > 6 else "")
                messagebox.showwarning(
                    "Видалення завершено з помилками",
                    f"Видалено {deleted} з {total} елементів.\n\nНе вдалося видалити ({len(errors)}):\n{err_preview}"
                )
            else:
                messagebox.showinfo("Видалення завершено", f"Видалено {deleted} з {total} елементів.")
            pane.refresh()

        self.safe_after(0, finish)

    def on_closing(self):
        self.running = False
        if os.name == "nt" and getattr(self, "_old_wndproc", None) and _SetWindowLongPtr is not None:
            try:
                hwnd = self.root.winfo_id()
                _SetWindowLongPtr(hwnd, GWLP_WNDPROC, self._old_wndproc)
                shell32.DragAcceptFiles(hwnd, False)
            except Exception:
                pass
        self.transfer_engine.request_abort()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = ADBFileBrowserApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    root.mainloop()
