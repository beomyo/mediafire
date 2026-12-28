"""Unified Tkinter GUI for the mediafire toolkit (the only entry point).

Sidebar navigation with three pages:

* 配置设置 - edit config.json (分类列表 / 代理 / 下载设置) from the UI;
* 采集 URL - run the collector (采集 + OUO 自动解析) and its helper actions;
* 下载     - run the MediaFire downloader (下载 / 选择链接 / 仅列出未下载).

The pipeline modules under lib/ are imported in-process and executed on
background threads. Their stdout/stderr is streamed into a log pane in real
time, and the console disk-space prompt is surfaced as a dialog box.

Launch:
    python app.py
    python app.py --tab geturl
"""

from __future__ import annotations

import argparse
import copy
import importlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import runtime  # noqa: E402
from lib.config import (  # noqa: E402
    CUTOFF_DATE_PATTERN,
    DEFAULT_CONFIG,
    DEFAULT_CONFIG_PATH,
    DOWNLOAD_FIELD_ORDER,
    DOWNLOAD_INTEGER_RANGES,
    INTEGER_DOWNLOAD_KEYS,
    load_config,
    normalize_config,
    save_config,
)

# --------------------------------------------------------------------------
# Palette and metrics. Everything is flat color on purpose: no native theme
# artefacts, consistent look on every Windows version.
# --------------------------------------------------------------------------
BG = "#eef2f7"
CARD = "#ffffff"
FIELD = "#f8fafc"
BORDER = "#e2e8f0"
TEXT = "#0f172a"
MUTED = "#475569"
ACCENT = "#2563eb"
ACCENT_HOVER = "#1d4ed8"
ACCENT_SOFT = "#e8f0ff"
ACCENT_SOFT_HOVER = "#d9e6ff"
SIDEBAR = "#0f172a"
SIDEBAR_HOVER = "#1e293b"
SIDEBAR_TEXT = "#cbd5e1"
SIDEBAR_MUTED = "#94a3b8"
LOG_BG = "#0b1220"
LOG_HEADER = "#111c2e"
LOG_FG = "#d7e0ea"

# Human-readable labels for the download settings form.
DOWNLOAD_LABELS = {
    "output_dir": "JSON 输入目录",
    "cutoff_date": "截止日期 (YYYYMMDD_HHMMSS)",
    "temp_dir": "临时目录",
    "image_dir": "图片成品目录",
    "video_dir": "视频目录",
    "history_file": "下载记录文件",
    "invalid_file_log": "失效链接日志",
    "image_quality": "图片质量 (1-100)",
    "image_workers": "图片压缩线程",
    "page_timeout_seconds": "页面超时 (秒)",
    "download_timeout_seconds": "下载超时 (秒)",
    "download_segments": "分段数",
    "link_workers": "链接并发数",
    "folder_download_workers": "文件夹下载并发",
    "max_retries": "单链接尝试次数",
    "max_link_failures": "失败几次后暂停",
    "min_free_gib": "最低剩余空间 (GiB)",
    "mediafire_proxy_url": "MediaFire 兜底代理",
    "archive_limit": "压缩包并发上限",
}

# Hover hints: every option explains itself without reading the source code.
DOWNLOAD_TIPS = {
    "output_dir": "采集结果 JSON 的存放目录。采集脚本把结果写到这里，下载脚本从这里读取。一般保持 output 即可。",
    "cutoff_date": "只处理这个时间点之后生成的输出目录，格式 YYYYMMDD_HHMMSS（如 20260828_000000）。留空表示不限制。",
    "temp_dir": "唯一的临时目录：压缩包下载、解压过程中的文件都在这里（自动分为 download / extract / fail 子目录）。",
    "image_dir": "压缩后的图片成品目录，最终图集按别名直接归类到这里。",
    "video_dir": "整理后的视频移动到这里，保留原来的分类与图集目录结构。",
    "history_file": "下载去重记录文件，用来避免同一个文件被重复下载。",
    "invalid_file_log": "记录下载失败 / 链接已失效的日志文件路径。",
    "image_quality": "图片压缩质量，范围 1-100：越大越清晰、文件越大，默认 80。",
    "image_workers": "图片压缩的并行线程数，越大越快，但更占 CPU。",
    "page_timeout_seconds": "打开网页的等待超时（秒）。网络较慢时可以调大。",
    "download_timeout_seconds": "单个文件下载的超时时间（秒），超时会触发重试。",
    "download_segments": "单个文件分段下载的并发段数，越大通常越快（受服务器限制）。",
    "link_workers": "同时处理的链接数量（并发）。越大越快，但更容易被限流。",
    "folder_download_workers": "文件夹类链接的并行下载数量。",
    "max_retries": "单个链接每次运行最多尝试几次（含首次）。默认 3；调大能容忍更多临时故障，但失败链接会占用更久。",
    "max_link_failures": "同一链接累计失败多少次后暂停自动重试（可在下载页“重置失败/失效”恢复）。默认 3。",
    "min_free_gib": "下载前要求磁盘至少剩余多少 GiB。低于此值时弹窗等待；设为 0 表示不检查。",
    "mediafire_proxy_url": "直连打不开 MediaFire 下载按钮时使用的兜底代理，只用于页面解析，文件本身仍直连。留空表示禁用兜底代理。",
    "archive_limit": "同时处理的压缩包数量上限，用于控制资源占用。单个文件夹的压缩包组数超过它时会临时超出，不会卡死。",
}

# Grouped layout for the download settings form.
DOWNLOAD_GROUPS = [
    (
        "存储路径",
        "一个临时目录负责下载与解压；最终只保留图片成品目录和视频目录。不存在的目录会在运行时自动创建。",
        ["output_dir", "temp_dir", "image_dir", "video_dir"],
    ),
    (
        "记录与过滤",
        "下载去重记录、失效日志与采集时间过滤。",
        ["cutoff_date", "history_file", "invalid_file_log"],
    ),
    (
        "网络与重试",
        "页面超时、重试、兜底代理与磁盘余量。",
        [
            "page_timeout_seconds",
            "download_timeout_seconds",
            "max_retries",
            "max_link_failures",
            "mediafire_proxy_url",
            "min_free_gib",
        ],
    ),
    (
        "性能与并发",
        "图片压缩、分段与并发参数；不确定时保持默认即可。",
        [
            "image_quality",
            "image_workers",
            "download_segments",
            "link_workers",
            "folder_download_workers",
            "archive_limit",
        ],
    ),
]

PATH_DIR_KEYS = {"output_dir", "temp_dir", "image_dir", "video_dir"}
REQUIRED_PATH_KEYS = PATH_DIR_KEYS | {"history_file", "invalid_file_log"}
SPIN_FIELDS = dict(DOWNLOAD_INTEGER_RANGES)
UI_STATE_PATH = runtime.STATE / "gui-state.json"

_DONE = "__task_done__"


class _QueueWriter:
    """File-like object that forwards every write to a queue."""

    def __init__(self, log_queue: queue.Queue):
        self._queue = log_queue

    def write(self, text):
        if text:
            self._queue.put(("text", text))
        return len(text)

    def flush(self):
        pass

    def isatty(self):
        return False


class Tooltip:
    """Small dark popup shown while the pointer rests on a widget."""

    def __init__(self, widget, text: str, font=None, delay: int = 350, wraplength: int = 400):
        self.widget = widget
        self.text = text
        self.font = font
        self.delay = delay
        self.wraplength = wraplength
        self._after_id = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        if self.text:
            self._after_id = self.widget.after(self.delay, self._show)

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:  # noqa: BLE001 - widget may already be destroyed
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        if self._tip is not None or not self.text:
            return
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        tip.wm_attributes("-topmost", True)
        tk.Label(
            tip,
            text=self.text,
            justify="left",
            background="#111827",
            foreground="#e5e7eb",
            padx=10,
            pady=6,
            wraplength=self.wraplength,
            font=self.font,
        ).pack()
        tip.update_idletasks()
        x = self.widget.winfo_pointerx() + 16
        y = self.widget.winfo_pointery() + 18
        x = min(x, tip.winfo_screenwidth() - tip.winfo_width() - 4)
        y = min(y, tip.winfo_screenheight() - tip.winfo_height() - 4)
        tip.wm_geometry(f"+{max(0, x)}+{max(0, y)}")
        self._tip = tip

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None


class MediaFireApp:
    def __init__(self, root: tk.Tk, initial_tab: str | None = None):
        self.root = root
        self.root.title("MediaFire 工具箱")
        self.root.configure(bg=BG)
        self._ui_state = self._load_ui_state()
        self._apply_window_geometry()

        self._init_fonts()
        self._init_style()

        self.config_path = DEFAULT_CONFIG_PATH
        self.busy = False
        self._closing = False
        self._closing_since = 0.0
        self._cancel_requested = False
        self._busy_started_at = 0.0
        self._progress_current = 0
        self._progress_total = 0
        self._progress_message = ""
        self._busy_tick_id = None
        self._stats_refreshing = False
        self._pending_loading = False
        self._config_snapshot: str | None = None
        self._ui_ready = False
        self._destroyed = False

        self.log_queue: queue.Queue = queue.Queue()
        self.active_log: tk.Text | None = None
        self.action_buttons: list[tk.Button] = []
        self._tooltips: list[Tooltip] = []
        self._saved_stdout = sys.stdout
        self._saved_stderr = sys.stderr
        self.current_page = ""
        self.autoscroll_var = tk.BooleanVar(value=bool(self._ui_state.get("autoscroll", True)))

        # Modules are imported lazily so startup stays fast and config errors
        # surface only when a task actually needs the module.
        self._geturl_module = None
        self._download_module = None

        self.status_var = tk.StringVar(value="就绪")

        runtime.set_prompt_handler(self._gui_prompt)
        runtime.set_progress_handler(self._gui_progress)

        self._build_sidebar()
        self._build_main()
        start_tab = initial_tab or self._ui_state.get("tab") or "config"
        if start_tab not in self.pages:
            start_tab = "config"
        self._show_page(start_tab)

        self.load_config_into_ui()
        self._ui_ready = True
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind_all("<Control-s>", self._shortcut_save)
        self.root.bind_all("<Control-Key-1>", lambda _event: self._shortcut_page("config"))
        self.root.bind_all("<Control-Key-2>", lambda _event: self._shortcut_page("geturl"))
        self.root.bind_all("<Control-Key-3>", lambda _event: self._shortcut_page("download"))
        self.root.bind_all("<Control-Return>", self._shortcut_run)
        self.root.after(120, self._poll_log)
        if self.current_page == "download":
            self.root.after(400, self._refresh_download_stats_async)

    def _load_ui_state(self) -> dict:
        try:
            data = json.loads(UI_STATE_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 - a missing/corrupt state file is fine
            return {}

    def _save_ui_state(self) -> None:
        try:
            state = dict(self._ui_state)
            state["geometry"] = self.root.geometry()
            state["tab"] = self.current_page
            state["autoscroll"] = bool(self.autoscroll_var.get())
            runtime.write_text_atomic(
                UI_STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2) + "\n"
            )
        except Exception:  # noqa: BLE001 - never block closing on a state write
            pass

    def _apply_window_geometry(self) -> None:
        screen_w = max(800, self.root.winfo_screenwidth())
        screen_h = max(600, self.root.winfo_screenheight())
        width, height = 1160, 820
        x = y = None
        geometry = self._ui_state.get("geometry")
        if isinstance(geometry, str):
            match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", geometry)
            if match:
                width, height = int(match.group(1)), int(match.group(2))
                x, y = int(match.group(3)), int(match.group(4))
        width = min(max(width, 960), max(960, screen_w - 40))
        height = min(max(height, 640), max(640, screen_h - 100))
        if x is None:
            x = max(0, (screen_w - width) // 2)
        if y is None:
            y = max(0, (screen_h - height) // 3)
        x = min(max(0, x), max(0, screen_w - width))
        y = min(max(0, y), max(0, screen_h - height - 40))
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(min(960, width), min(640, height))

    # -- look and feel ---------------------------------------------------------
    def _init_fonts(self) -> None:
        families = set(tkfont.families(self.root))
        ui = next(
            (
                name
                for name in (
                    "Microsoft YaHei UI",
                    "Microsoft YaHei",
                    "PingFang SC",
                    "Noto Sans CJK SC",
                    "WenQuanYi Micro Hei",
                    "Segoe UI",
                )
                if name in families
            ),
            "",
        )
        mono = next(
            (
                name
                for name in (
                    "Cascadia Mono",
                    "Consolas",
                    "JetBrains Mono",
                    "Sarasa Mono SC",
                    "DejaVu Sans Mono",
                )
                if name in families
            ),
            "TkFixedFont",
        )
        self.font_title = (ui, 17, "bold")
        self.font_h2 = (ui, 12, "bold")
        self.font_body = (ui, 10)
        self.font_body_bold = (ui, 10, "bold")
        self.font_small = (ui, 9)
        self.font_mono = (mono, 9)

    def _init_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", font=self.font_body, background=BG, foreground=TEXT)

        style.configure(
            "Slim.Vertical.TScrollbar",
            gripcount=0,
            background="#cbd5e1",
            troughcolor=BG,
            bordercolor=BG,
            darkcolor=BG,
            lightcolor=BG,
            arrowcolor=MUTED,
            arrowsize=12,
            width=10,
        )
        style.map("Slim.Vertical.TScrollbar", background=[("active", "#94a3b8")])
        style.configure(
            "Slim.Horizontal.TScrollbar",
            gripcount=0,
            background="#cbd5e1",
            troughcolor=BG,
            bordercolor=BG,
            darkcolor=BG,
            lightcolor=BG,
            arrowcolor=MUTED,
            arrowsize=12,
        )
        style.map("Slim.Horizontal.TScrollbar", background=[("active", "#94a3b8")])

        style.configure(
            "Log.Vertical.TScrollbar",
            gripcount=0,
            background="#334155",
            troughcolor=LOG_BG,
            bordercolor=LOG_BG,
            darkcolor=LOG_BG,
            lightcolor=LOG_BG,
            arrowcolor="#94a3b8",
            arrowsize=12,
            width=10,
        )
        style.configure(
            "Log.Horizontal.TScrollbar",
            gripcount=0,
            background="#334155",
            troughcolor=LOG_BG,
            bordercolor=LOG_BG,
            darkcolor=LOG_BG,
            lightcolor=LOG_BG,
            arrowcolor="#94a3b8",
            arrowsize=12,
        )

        style.configure(
            "Busy.Horizontal.TProgressbar",
            troughcolor="#e2e8f0",
            background=ACCENT,
            bordercolor="#e2e8f0",
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=6,
        )

        style.configure(
            "Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=28,
            borderwidth=0,
            font=self.font_body,
        )
        style.configure(
            "Treeview.Heading",
            background=BORDER,
            foreground=MUTED,
            relief="flat",
            font=self.font_small,
            padding=(8, 7),
        )
        style.map("Treeview", background=[("selected", ACCENT_SOFT)], foreground=[("selected", TEXT)])
        style.map("Treeview.Heading", background=[("active", BORDER)])

    # -- small widget factory --------------------------------------------------
    def _button(self, parent, text, command, *, kind="secondary", font=None, padx=16, pady=8):
        palettes = {
            "primary": (ACCENT, "#ffffff", ACCENT_HOVER),
            "secondary": (ACCENT_SOFT, ACCENT, ACCENT_SOFT_HOVER),
            "ghost": (CARD, MUTED, "#f1f5f9"),
            "dark": ("#1f2937", "#cbd5e1", "#334155"),
        }
        bg, fg, hover = palettes[kind]
        button = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            font=font or self.font_body_bold,
            padx=padx,
            pady=pady,
            disabledforeground="#94a3b8",
        )
        button.bind(
            "<Enter>",
            lambda _event: str(button["state"]) != "disabled" and button.configure(bg=hover),
        )
        button.bind("<Leave>", lambda _event: button.configure(bg=bg))
        return button

    def _entry(self, parent, textvariable, *, width=20):
        wrap = tk.Frame(parent, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
        entry = tk.Entry(
            wrap,
            textvariable=textvariable,
            width=width,
            relief="flat",
            bd=0,
            bg=FIELD,
            fg=TEXT,
            insertbackground=TEXT,
            font=self.font_body,
            disabledbackground=FIELD,
            disabledforeground=MUTED,
        )
        entry.pack(fill="x", padx=9, pady=7)
        entry.bind("<FocusIn>", lambda _event: wrap.configure(highlightbackground=ACCENT))
        entry.bind("<FocusOut>", lambda _event: wrap.configure(highlightbackground=BORDER))
        return wrap, entry

    def _text(self, parent, *, height=6, width=30, font=None, wrap="word"):
        holder = tk.Frame(parent, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
        text = tk.Text(
            holder,
            height=height,
            width=width,
            relief="flat",
            bd=0,
            bg=FIELD,
            fg=TEXT,
            insertbackground=TEXT,
            font=font or self.font_body,
            padx=8,
            pady=6,
            highlightthickness=0,
            wrap=wrap,
        )
        text.pack(fill="both", expand=True)
        text.bind("<FocusIn>", lambda _event: holder.configure(highlightbackground=ACCENT))
        text.bind("<FocusOut>", lambda _event: holder.configure(highlightbackground=BORDER))
        return holder, text

    def _check(self, parent, text, variable, *, bg=CARD, fg=TEXT):
        return tk.Checkbutton(
            parent,
            text=text,
            variable=variable,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            selectcolor=CARD,
            font=self.font_body,
            anchor="w",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
        )

    def _hint(self, parent, text, *, bg=BG):
        return tk.Label(parent, text=text, bg=bg, fg=MUTED, font=self.font_small, anchor="w", justify="left")

    def _card(self, parent, title: str | None = None, subtitle: str | None = None):
        outer = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill="both", expand=True, padx=16, pady=(14, 16))
        if not title:
            return outer, inner
        header = tk.Frame(inner, bg=CARD)
        header.pack(fill="x", pady=(0, 12))
        tk.Label(header, text=title, bg=CARD, fg=TEXT, font=self.font_h2, anchor="w").pack(fill="x")
        if subtitle:
            tk.Label(
                header,
                text=subtitle,
                bg=CARD,
                fg=MUTED,
                font=self.font_small,
                anchor="w",
                justify="left",
            ).pack(fill="x", pady=(2, 0))
        # Children of the card body may use pack or grid freely.
        body = tk.Frame(inner, bg=CARD)
        body.pack(fill="both", expand=True)
        return outer, body

    def _field(self, parent, label: str, variable, *, width=20, tip: str = ""):
        holder = tk.Frame(parent, bg=CARD)
        label_widget = tk.Label(holder, text=label, bg=CARD, fg=MUTED, font=self.font_small, anchor="w")
        label_widget.pack(fill="x", pady=(0, 4))
        wrap, entry = self._entry(holder, variable, width=width)
        wrap.pack(fill="x")
        if tip:
            self._attach_tip(label_widget, tip)
            self._attach_tip(entry, tip)
        return holder

    def _spin_field(self, parent, label: str, variable, *, low: int, high: int, width: int = 10, tip: str = ""):
        holder = tk.Frame(parent, bg=CARD)
        label_widget = tk.Label(holder, text=label, bg=CARD, fg=MUTED, font=self.font_small, anchor="w")
        label_widget.pack(fill="x", pady=(0, 4))
        wrap = tk.Frame(holder, bg=FIELD, highlightthickness=1, highlightbackground=BORDER)
        spin = tk.Spinbox(
            wrap,
            textvariable=variable,
            from_=low,
            to=high,
            increment=1,
            width=width,
            relief="flat",
            bd=0,
            bg=FIELD,
            fg=TEXT,
            buttonbackground=FIELD,
            insertbackground=TEXT,
            font=self.font_body,
            highlightthickness=0,
        )
        spin.pack(fill="x", padx=9, pady=7)
        spin.bind("<FocusIn>", lambda _event: wrap.configure(highlightbackground=ACCENT))
        spin.bind("<FocusOut>", lambda _event: wrap.configure(highlightbackground=BORDER))
        wrap.pack(fill="x")
        if tip:
            tip = f"{tip}\n范围：{low} - {high}"
            self._attach_tip(label_widget, tip)
            self._attach_tip(spin, tip)
        return holder

    def _path_field(self, parent, label: str, variable, *, width: int = 26, tip: str = ""):
        holder = tk.Frame(parent, bg=CARD)
        label_widget = tk.Label(holder, text=label, bg=CARD, fg=MUTED, font=self.font_small, anchor="w")
        label_widget.pack(fill="x", pady=(0, 4))
        row = tk.Frame(holder, bg=CARD)
        row.pack(fill="x")
        wrap, entry = self._entry(row, variable, width=width)
        wrap.pack(side="left", fill="x", expand=True)
        self._button(
            row, "…", lambda: self._browse_directory(variable),
            kind="ghost", font=self.font_small, padx=8, pady=5,
        ).pack(side="left", padx=(6, 0))
        if tip:
            self._attach_tip(label_widget, tip)
            self._attach_tip(entry, tip)
        return holder

    def _browse_directory(self, variable) -> None:
        current = variable.get().strip()
        initial = current if current and os.path.isdir(os.path.expandvars(current)) else str(runtime.ROOT)
        selected = filedialog.askdirectory(title="选择目录", initialdir=initial)
        if selected:
            variable.set(selected)

    def _open_directory(self, value) -> None:
        raw = str(value or "").strip()
        if not raw:
            messagebox.showinfo("目录为空", "当前没有设置目录。")
            return
        target = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not target.is_absolute():
            target = runtime.project_path(target)
        if not target.exists():
            messagebox.showinfo("目录不存在", str(target))
            return
        try:
            if os.name == "nt":
                os.startfile(str(target))  # noqa: S606 - user requested folder
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except Exception as error:  # noqa: BLE001 - opening a folder is best-effort
            messagebox.showinfo("打开目录失败", f"{target}\n{error}")

    def _page_header(self, parent, title: str, subtitle: str) -> None:
        header = tk.Frame(parent, bg=BG)
        header.pack(fill="x", pady=(0, 14))
        tk.Label(header, text=title, bg=BG, fg=TEXT, font=self.font_title, anchor="w").pack(fill="x")
        tk.Label(header, text=subtitle, bg=BG, fg=MUTED, font=self.font_body, anchor="w").pack(
            fill="x", pady=(2, 0)
        )

    def _action_bar(self, parent):
        bar = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        bar.pack(side="bottom", fill="x", pady=(14, 0))
        inner = tk.Frame(bar, bg=CARD)
        inner.pack(fill="x", padx=14, pady=11)
        return inner

    def _scroll_area(self, parent):
        holder = tk.Frame(parent, bg=BG)
        canvas = tk.Canvas(holder, bg=BG, highlightthickness=0, bd=0)
        scrollbar = ttk.Scrollbar(
            holder, orient="vertical", command=canvas.yview, style="Slim.Vertical.TScrollbar"
        )
        inner = tk.Frame(canvas, bg=BG)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def sync(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.itemconfigure(window, width=canvas.winfo_width())

        def on_wheel(event):
            # Scroll only when the pointer is over this canvas (or a descendant),
            # so the log pane and the picker keep their own wheel handling.
            widget = self.root.winfo_containing(event.x_root, event.y_root)
            while widget is not None:
                if widget is canvas:
                    canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
                    return "break"
                widget = getattr(widget, "master", None)
            return None

        inner.bind("<Configure>", sync)
        canvas.bind("<Configure>", sync)
        self.root.bind_all("<MouseWheel>", on_wheel, add="+")
        return holder, inner

    def _attach_tip(self, widget, text: str) -> None:
        if text:
            self._tooltips.append(Tooltip(widget, text, font=self.font_small))

    # -- shell -----------------------------------------------------------------
    def _build_sidebar(self) -> None:
        sidebar = tk.Frame(self.root, bg=SIDEBAR, width=216)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        brand = tk.Frame(sidebar, bg=SIDEBAR)
        brand.pack(fill="x", padx=20, pady=(24, 4))
        tk.Label(brand, text="MediaFire", bg=SIDEBAR, fg="#ffffff", font=(self.font_title[0], 16, "bold")).pack(anchor="w")
        tk.Label(brand, text="采集 · 解析 · 下载", bg=SIDEBAR, fg=SIDEBAR_MUTED, font=self.font_small).pack(
            anchor="w", pady=(2, 0)
        )

        tk.Frame(sidebar, bg="#1e293b", height=1).pack(fill="x", padx=20, pady=(18, 12))

        self.nav_items: dict[str, tuple[tk.Frame, tk.Frame, tk.Label]] = {}
        for key, label in (("config", "配置设置"), ("geturl", "采集 URL"), ("download", "下载")):
            self._build_nav_item(sidebar, key, label)

        tk.Label(
            sidebar,
            text="运行采集或下载前会自动保存当前配置。",
            bg=SIDEBAR,
            fg=SIDEBAR_MUTED,
            font=self.font_small,
            justify="left",
            wraplength=170,
            anchor="w",
        ).pack(side="bottom", fill="x", padx=20, pady=18)

    def _build_nav_item(self, parent, key: str, text: str) -> None:
        row = tk.Frame(parent, bg=SIDEBAR, cursor="hand2")
        row.pack(fill="x")
        bar = tk.Frame(row, bg=SIDEBAR, width=3)
        bar.pack(side="left", fill="y")
        label = tk.Label(
            row,
            text=text,
            bg=SIDEBAR,
            fg=SIDEBAR_TEXT,
            font=self.font_body,
            anchor="w",
            padx=16,
            pady=11,
            cursor="hand2",
            takefocus=1,
        )
        label.pack(side="left", fill="x", expand=True)
        for widget in (row, label):
            widget.bind("<Button-1>", lambda _event, name=key: self._show_page(name))
            widget.bind("<Enter>", lambda _event, name=key: self._hover_nav(name, True))
            widget.bind("<Leave>", lambda _event, name=key: self._hover_nav(name, False))
        label.bind("<Return>", lambda _event, name=key: self._show_page(name))
        label.bind("<space>", lambda _event, name=key: self._show_page(name))
        label.bind("<FocusIn>", lambda _event, name=key: self._hover_nav(name, True))
        label.bind("<FocusOut>", lambda _event, name=key: self._hover_nav(name, False))
        self.nav_items[key] = (row, bar, label)

    def _hover_nav(self, key: str, entering: bool) -> None:
        if key == self.current_page:
            return
        row, _bar, label = self.nav_items[key]
        color = SIDEBAR_HOVER if entering else SIDEBAR
        row.configure(bg=color)
        label.configure(bg=color)

    def _show_page(self, key: str) -> None:
        page = self.pages.get(key)
        if page is None:
            return
        page.tkraise()
        self.current_page = key
        self._ui_state["tab"] = key
        for name, (row, bar, label) in self.nav_items.items():
            active = name == key
            background = SIDEBAR_HOVER if active else SIDEBAR
            row.configure(bg=background)
            label.configure(bg=background, fg="#ffffff" if active else SIDEBAR_TEXT)
            bar.configure(bg=ACCENT if active else SIDEBAR)
        if key == "download" and getattr(self, "_ui_ready", False):
            self.root.after(60, self._refresh_download_stats_async)

    def _build_main(self) -> None:
        main = tk.Frame(self.root, bg=BG)
        main.pack(side="left", fill="both", expand=True)

        self._build_status_bar(main)

        container = tk.Frame(main, bg=BG)
        container.pack(fill="both", expand=True, padx=20, pady=18)
        container.rowconfigure(0, weight=1)
        container.columnconfigure(0, weight=1)

        self.pages: dict[str, tk.Frame] = {}
        for key, builder in (
            ("config", self._build_config_page),
            ("geturl", self._build_geturl_page),
            ("download", self._build_download_page),
        ):
            page = tk.Frame(container, bg=BG)
            page.grid(row=0, column=0, sticky="nsew")
            builder(page)
            self.pages[key] = page

    def _build_status_bar(self, parent) -> None:
        bar = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        bar.pack(side="bottom", fill="x")
        inner = tk.Frame(bar, bg=CARD)
        inner.pack(fill="x", padx=16, pady=7)
        tk.Label(inner, textvariable=self.status_var, bg=CARD, fg=MUTED, font=self.font_small, anchor="w").pack(
            side="left"
        )
        self.busy_frame = tk.Frame(inner, bg=CARD)
        self.busy_frame.pack(side="right")
        self.busy_label = tk.Label(
            self.busy_frame, text="运行中", bg=CARD, fg=ACCENT, font=self.font_small
        )
        self.busy_bar = ttk.Progressbar(
            self.busy_frame, mode="indeterminate", length=110, style="Busy.Horizontal.TProgressbar"
        )
        self.cancel_button = self._button(
            self.busy_frame,
            "取消",
            self.cancel_task,
            kind="ghost",
            font=self.font_small,
            padx=10,
            pady=3,
        )

    def _set_busy_indicator(self, busy: bool) -> None:
        if busy:
            self._busy_started_at = time.monotonic()
            self._progress_current = 0
            self._progress_total = 0
            self._progress_message = ""
            self.busy_bar.configure(mode="indeterminate", value=0)
            self.busy_bar.start(12)
            self.busy_label.configure(text="运行中 00:00")
            self.cancel_button.configure(state="normal", text="取消")
            self.busy_label.pack(side="left")
            self.busy_bar.pack(side="left", padx=(8, 0))
            self.cancel_button.pack(side="left", padx=(8, 0))
            self._tick_busy()
        else:
            self.busy_bar.stop()
            self.busy_bar.pack_forget()
            self.busy_label.pack_forget()
            self.cancel_button.pack_forget()
            if self._busy_tick_id is not None:
                try:
                    self.root.after_cancel(self._busy_tick_id)
                except Exception:  # noqa: BLE001
                    pass
                self._busy_tick_id = None

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        total = max(0, int(seconds))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def _tick_busy(self) -> None:
        self._busy_tick_id = None
        if not self.busy:
            return
        elapsed = self._format_elapsed(time.monotonic() - self._busy_started_at)
        if self._progress_total:
            text = f"{self._progress_current}/{self._progress_total} · {elapsed}"
        elif self._progress_message:
            text = f"{self._progress_message[:30]} · {elapsed}"
        else:
            text = f"运行中 · {elapsed}"
        self.busy_label.configure(text=text)
        self._busy_tick_id = self.root.after(1000, self._tick_busy)

    def cancel_task(self) -> None:
        if not self.busy or self._cancel_requested:
            return
        self._cancel_requested = True
        runtime.request_cancel()
        self.status_var.set("正在取消任务…（等待当前步骤停下）")
        self.cancel_button.configure(state="disabled", text="取消中…")

    # -- config page -----------------------------------------------------------
    def _build_config_page(self, parent: tk.Frame) -> None:
        grouped_keys = {key for _title, _subtitle, keys in DOWNLOAD_GROUPS for key in keys}
        if grouped_keys != set(DOWNLOAD_FIELD_ORDER):
            raise RuntimeError("下载设置分组与 lib.config.DOWNLOAD_FIELD_ORDER 不一致")
        self._page_header(parent, "配置设置", "采集分类、代理与下载参数。运行任务前会自动保存当前修改。")

        bar = self._action_bar(parent)
        self._button(bar, "保存配置", self.save_config_action, kind="primary").pack(side="left")
        self._button(bar, "重新加载", self.load_config_into_ui, kind="ghost").pack(side="left", padx=8)
        self._button(bar, "打开配置文件位置", self._open_config_location, kind="ghost").pack(side="left")
        self._button(bar, "重置为默认配置", self.reset_config_action, kind="ghost").pack(side="left", padx=8)
        tk.Label(
            bar,
            text="提示：把鼠标悬停在任一设置项上可查看用途说明",
            bg=CARD,
            fg=MUTED,
            font=self.font_small,
        ).pack(side="right")

        holder, body = self._scroll_area(parent)
        holder.pack(fill="both", expand=True)

        card, inner = self._card(
            body,
            "分类列表",
            "每行一个标签，可写成「标签 = 别名」，别名就是成品归类文件夹名；未写别名的标签仍放在解压根目录。处理顺序为 其他 → 作者 → 机构。",
        )
        card.pack(fill="x", pady=(0, 12))
        columns = tk.Frame(inner, bg=CARD)
        columns.pack(fill="both", expand=True)
        self.others_text = self._list_column(
            columns,
            0,
            "其他 (others)",
            "优先级最高，最先采集。",
            "『其他』分类标签，每行一个；需要归类时写成 标签 = 别名，例如 ai-enhanced = [AI-Enhanced]。采集优先级最高，会最先处理。",
        )
        self.authors_text = self._list_column(
            columns,
            1,
            "作者 (authors)",
            "按顺序依次采集。",
            "作者分类标签，每行一个；可用 标签 = 别名 指定成品文件夹，按顺序依次采集。",
        )
        self.agencies_text = self._list_column(
            columns,
            2,
            "机构 (agencies)",
            "优先级最低，跳过已下载图集。",
            "机构分类标签，每行一个；可用 标签 = 别名 指定成品文件夹。优先级最低，最后采集，并跳过前面已下载的图集。",
        )

        card, inner = self._card(body, "代理设置", "只有列出的域名走代理，其他请求保持直连。")
        card.pack(fill="x", pady=(0, 12))
        self.proxy_enabled_var = tk.BooleanVar(value=False)
        proxy_check = self._check(inner, "启用代理", self.proxy_enabled_var)
        proxy_check.grid(row=0, column=0, sticky="w", pady=4)
        self.proxy_url_var = tk.StringVar()
        url_field = self._field(
            inner,
            "代理地址",
            self.proxy_url_var,
            width=36,
            tip="HTTP / HTTPS 代理地址，例如 http://127.0.0.1:7899（本机常见的代理端口）。",
        )
        url_field.grid(row=0, column=1, sticky="ew", padx=(18, 0))
        inner.columnconfigure(1, weight=1)

        domains_label = tk.Label(
            inner,
            text="仅对以下域名使用代理（每行一个）",
            bg=CARD,
            fg=MUTED,
            font=self.font_small,
            anchor="w",
        )
        domains_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=(12, 4))
        domains_wrap, self.proxy_domains_text = self._text(inner, height=4)
        domains_wrap.grid(row=2, column=0, columnspan=2, sticky="ew")
        proxy_tip = "每行一个域名，例如 misskon.com。未列出的域名一律直连。"
        self._attach_tip(proxy_check, "勾选后启用代理，只有下面列出的域名会走代理。")
        self._attach_tip(domains_label, proxy_tip)
        self._attach_tip(self.proxy_domains_text, proxy_tip)

        self.download_vars: dict[str, tk.StringVar] = {}
        for title, subtitle, keys in DOWNLOAD_GROUPS:
            card, inner = self._card(body, title, subtitle)
            card.pack(fill="x", pady=(0, 12))
            for index, key in enumerate(keys):
                row, column = divmod(index, 2)
                variable = tk.StringVar()
                self.download_vars[key] = variable
                tip = DOWNLOAD_TIPS.get(key, "")
                if key in PATH_DIR_KEYS:
                    field = self._path_field(inner, DOWNLOAD_LABELS[key], variable, width=26, tip=tip)
                elif key in SPIN_FIELDS:
                    low, high = SPIN_FIELDS[key]
                    field = self._spin_field(
                        inner, DOWNLOAD_LABELS[key], variable, low=low, high=high, width=12, tip=tip
                    )
                else:
                    field = self._field(
                        inner,
                        DOWNLOAD_LABELS[key],
                        variable,
                        width=38 if key == "mediafire_proxy_url" else 24,
                        tip=tip,
                    )
                field.grid(
                    row=row,
                    column=column,
                    sticky="ew",
                    padx=(0 if column == 0 else 16, 0),
                    pady=(0, 10),
                )
            inner.columnconfigure(0, weight=1, uniform="download")
            inner.columnconfigure(1, weight=1, uniform="download")
            if title == "存储路径":
                open_row = tk.Frame(inner, bg=CARD)
                open_row.grid(row=(len(keys) + 1) // 2, column=0, columnspan=2, sticky="w", pady=(2, 0))
                for label_text, key in (
                    ("打开输入目录", "output_dir"),
                    ("打开临时目录", "temp_dir"),
                    ("打开图片目录", "image_dir"),
                    ("打开视频目录", "video_dir"),
                ):
                    self._button(
                        open_row,
                        label_text,
                        lambda target_key=key: self._open_directory(self.download_vars[target_key].get()),
                        kind="ghost",
                        font=self.font_small,
                        padx=8,
                        pady=4,
                    ).pack(side="left", padx=(0, 6))

        card, inner = self._card(body, "解压密码", "每行一个，按顺序逐个尝试。")
        card.pack(fill="x", pady=(0, 12))
        passwords_label = tk.Label(
            inner,
            text="解压密码候选（每行一个）",
            bg=CARD,
            fg=MUTED,
            font=self.font_small,
            anchor="w",
        )
        passwords_label.pack(fill="x", pady=(0, 4))
        passwords_wrap, self.passwords_text = self._text(inner, height=4)
        passwords_wrap.pack(fill="x")
        password_tip = "解压密码候选列表：每行一个，程序会按顺序逐个尝试。常见为 mrcong.com、misskon.com。"
        self._attach_tip(passwords_label, password_tip)
        self._attach_tip(self.passwords_text, password_tip)

    def _list_column(self, parent, column: int, title: str, hint: str, tip: str) -> tk.Text:
        holder = tk.Frame(parent, bg=CARD)
        holder.grid(row=0, column=column, sticky="nsew", padx=(0 if column == 0 else 16, 0))
        label = tk.Label(holder, text=title, bg=CARD, fg=TEXT, font=self.font_body_bold, anchor="w")
        label.pack(fill="x")
        self._hint(holder, hint, bg=CARD).pack(fill="x", pady=(1, 8))
        wrap, text = self._text(holder, height=8, width=24)
        wrap.pack(fill="both", expand=True)
        parent.columnconfigure(column, weight=1, uniform="category")
        self._attach_tip(text, tip)
        self._attach_tip(label, tip)
        return text

    # -- geturl page -----------------------------------------------------------
    def _build_geturl_page(self, parent: tk.Frame) -> None:
        self._page_header(parent, "采集 URL", "抓取站点文章并把 OUO 短链接解析成真实地址，结果写入输出目录。")

        card, inner = self._card(parent, "采集选项", "留空的数字项表示使用默认值或不限制。")
        card.pack(fill="x", pady=(0, 12))

        self.geturl_visible_var = tk.BooleanVar(value=False)
        self._check(inner, "显示 Chrome 窗口（便于观察运行过程）", self.geturl_visible_var).grid(
            row=0, column=0, columnspan=4, sticky="w", pady=(0, 12)
        )

        self.geturl_output_var = tk.StringVar()
        output_field = self._path_field(
            inner,
            "输出目录",
            self.geturl_output_var,
            width=30,
            tip="采集结果 JSON 的存放目录，应与配置里的 JSON 输入目录一致（默认 output）。",
        )
        output_field.grid(row=1, column=0, sticky="ew", padx=(0, 14))

        self.geturl_workers_var = tk.StringVar()
        workers_field = self._field(
            inner,
            "解析并发",
            self.geturl_workers_var,
            width=8,
            tip="同时解析多少个短链接。留空则使用配置里的『链接并发数』。",
        )
        workers_field.grid(row=1, column=1, sticky="ew", padx=(0, 14))

        self.geturl_maxlinks_var = tk.StringVar()
        maxlinks_field = self._field(
            inner,
            "最多解析",
            self.geturl_maxlinks_var,
            width=8,
            tip="只解析前 N 个链接，适合试跑。留空表示全部解析。",
        )
        maxlinks_field.grid(row=1, column=2, sticky="ew", padx=(0, 14))

        self.geturl_maxretries_var = tk.StringVar(value="10")
        retries_field = self._field(
            inner,
            "OUO 重试次数",
            self.geturl_maxretries_var,
            width=8,
            tip="OUO 短链接解析失败时最多尝试几次，超过则跳过。默认 10。",
        )
        retries_field.grid(row=1, column=3, sticky="ew")
        inner.columnconfigure(0, weight=3)
        inner.columnconfigure(1, weight=1)
        inner.columnconfigure(2, weight=1)
        inner.columnconfigure(3, weight=1)

        card, inner = self._card(parent, "单链接解析", "粘贴一个 ouo.io / ouo.press 短链接，单独解析它。")
        card.pack(fill="x", pady=(0, 12))
        self.geturl_single_url_var = tk.StringVar()
        single_row = tk.Frame(inner, bg=CARD)
        single_row.pack(fill="x")
        single_wrap, single_entry = self._entry(single_row, self.geturl_single_url_var)
        single_wrap.pack(side="left", fill="x", expand=True)
        self._button(single_row, "解析该链接", self.action_resolve_single, kind="secondary").pack(
            side="left", padx=(10, 0)
        )
        single_tip = "粘贴一个 ouo.io / ouo.press 短链接，点『解析该链接』即可得到它跳转的真实地址（不执行采集）。"
        self._attach_tip(single_entry, single_tip)

        result_row = tk.Frame(inner, bg=CARD)
        result_row.pack(fill="x", pady=(10, 0))
        tk.Label(result_row, text="解析结果", bg=CARD, fg=MUTED, font=self.font_small).pack(side="left")
        self.geturl_single_result_var = tk.StringVar()
        result_wrap, result_entry = self._entry(result_row, self.geturl_single_result_var, width=40)
        result_wrap.pack(side="left", fill="x", expand=True, padx=(8, 0))
        result_entry.configure(state="readonly", readonlybackground=FIELD)
        self._button(result_row, "复制", self._copy_single_result, kind="ghost", font=self.font_small,
                     padx=10, pady=5).pack(side="left", padx=(8, 0))

        bar = self._action_bar(parent)
        self._add_action_button(bar, "开始采集并解析", self.action_collect, kind="primary").pack(side="left")
        self._add_action_button(bar, "仅解析待解析链接", self.action_check, kind="secondary").pack(
            side="left", padx=8
        )
        self._add_action_button(bar, "修复历史重复", self.action_repair, kind="ghost").pack(side="left")

        self.geturl_log = self._build_log_pane(parent, "采集日志")

    # -- download page ---------------------------------------------------------
    def _build_download_page(self, parent: tk.Frame) -> None:
        self._page_header(
            parent,
            "下载",
            "读取采集结果 JSON，下载、解压并压缩图片；全部完成后自动整理，图片留在图片成品目录、视频移动到视频目录。",
        )

        card, inner = self._card(
            parent,
            "下载选项",
            "默认只处理尚未下载的链接；已完成的会自动跳过。结束时按配置别名归类，并把视频整理到视频目录。",
        )
        card.pack(fill="x", pady=(0, 12))

        self.download_visible_var = tk.BooleanVar(value=False)
        self._check(inner, "显示 Chrome 窗口（便于排查页面问题）", self.download_visible_var).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 12)
        )

        self.download_output_var = tk.StringVar()
        output_field = self._path_field(
            inner,
            "JSON 输入目录",
            self.download_output_var,
            width=30,
            tip="从这里读取采集好的 JSON 链接（一般是配置里的输出目录，默认 output）。",
        )
        output_field.grid(row=1, column=0, sticky="ew", padx=(0, 14))

        self.download_limit_var = tk.StringVar()
        limit_field = self._field(
            inner,
            "仅处理前 N 个",
            self.download_limit_var,
            width=10,
            tip="只处理前 N 个链接，用于测试。留空表示全部处理；手动选择链接时此项不生效。",
        )
        limit_field.grid(row=1, column=1, sticky="w", padx=(0, 14))
        inner.columnconfigure(0, weight=3)
        inner.columnconfigure(1, weight=1)

        stats_row = tk.Frame(inner, bg=CARD)
        stats_row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.download_stats_var = tk.StringVar(value="正在读取待下载链接统计…")
        tk.Label(
            stats_row,
            textvariable=self.download_stats_var,
            bg=CARD,
            fg=TEXT,
            font=self.font_small,
            anchor="w",
        ).pack(side="left")
        for label_text, key in (
            ("打开临时目录", "temp_dir"),
            ("打开图片目录", "image_dir"),
            ("打开视频目录", "video_dir"),
        ):
            self._button(
                stats_row,
                label_text,
                lambda target_key=key: self._open_config_dir(target_key),
                kind="ghost",
                font=self.font_small,
                padx=8,
                pady=3,
            ).pack(side="right", padx=(6, 0))
        self._button(
            stats_row,
            "打开日志目录",
            lambda: self._open_directory(runtime.LOG_DIR),
            kind="ghost",
            font=self.font_small,
            padx=8,
            pady=3,
        ).pack(side="right", padx=(6, 0))

        bar = self._action_bar(parent)
        self.download_all_button = self._add_action_button(
            bar, "开始下载全部", self.action_download_all, kind="primary"
        )
        self.download_all_button.pack(side="left")
        self._add_action_button(bar, "选择链接下载", self.action_pick_links, kind="secondary").pack(
            side="left", padx=8
        )
        self._add_action_button(bar, "仅列出未下载链接", self.action_list_links, kind="ghost").pack(side="left")
        self._add_action_button(bar, "重置失败/失效", self.action_reset_links, kind="ghost").pack(
            side="left", padx=8
        )
        tk.Label(
            bar,
            text="选择链接下载：按来源文件分组，可勾选指定条目",
            bg=CARD,
            fg=MUTED,
            font=self.font_small,
        ).pack(side="right")

        self.download_log = self._build_log_pane(parent, "下载日志")

    def _build_log_pane(self, parent: tk.Frame, title: str) -> tk.Text:
        card = tk.Frame(parent, bg=LOG_BG, highlightthickness=1, highlightbackground="#1e293b")
        card.pack(fill="both", expand=True, pady=(0, 0))

        header = tk.Frame(card, bg=LOG_HEADER)
        header.pack(fill="x")
        tk.Label(header, text=title, bg=LOG_HEADER, fg="#cbd5e1", font=self.font_body_bold).pack(
            side="left", padx=12, pady=7
        )

        body = tk.Frame(card, bg=LOG_BG)
        body.pack(fill="both", expand=True, padx=1, pady=(0, 1))

        text = tk.Text(
            body,
            wrap="none",
            state="disabled",
            background=LOG_BG,
            foreground=LOG_FG,
            insertbackground=LOG_FG,
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=self.font_mono,
            padx=12,
            pady=10,
            selectbackground="#1e3a8a",
        )
        y_scroll = ttk.Scrollbar(body, orient="vertical", command=text.yview, style="Log.Vertical.TScrollbar")
        x_scroll = ttk.Scrollbar(body, orient="horizontal", command=text.xview, style="Log.Horizontal.TScrollbar")
        text.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        text.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        text.tag_configure("error", foreground="#f87171")
        text.tag_configure("success", foreground="#4ade80")

        self._button(
            header, "另存为", lambda widget=text: self._save_log(widget), kind="dark", font=self.font_small, padx=10, pady=3
        ).pack(side="right", padx=(0, 6), pady=5)
        self._button(
            header,
            "日志目录",
            lambda: self._open_directory(runtime.LOG_DIR),
            kind="dark",
            font=self.font_small,
            padx=10,
            pady=3,
        ).pack(side="right", padx=(0, 6), pady=5)
        self._button(
            header, "清空", lambda widget=text: self._clear_log(widget), kind="dark", font=self.font_small, padx=10, pady=3
        ).pack(side="right", pady=5)
        tk.Checkbutton(
            header,
            text="自动滚动",
            variable=self.autoscroll_var,
            bg=LOG_HEADER,
            fg="#94a3b8",
            activebackground=LOG_HEADER,
            activeforeground="#e2e8f0",
            selectcolor="#1f2937",
            font=self.font_small,
            bd=0,
            highlightthickness=0,
            cursor="hand2",
        ).pack(side="right", padx=(0, 10))
        return text

    def _add_action_button(self, parent, text: str, command, *, kind: str = "secondary") -> tk.Button:
        button = self._button(parent, text, command, kind=kind)
        self.action_buttons.append(button)
        return button

    # -- config I/O ------------------------------------------------------------
    def load_config_into_ui(self) -> None:
        if (
            self._config_snapshot is not None
            and not self.busy
            and self._config_is_dirty()
            and not messagebox.askyesno("放弃修改", "当前有未保存的修改，重新加载会丢弃它们。继续？")
        ):
            return
        loaded_cleanly = True
        try:
            config = load_config(self.config_path)
        except Exception as error:  # noqa: BLE001 - surface any load failure to the user
            loaded_cleanly = False
            backup = None
            try:
                if self.config_path.exists():
                    backup = self.config_path.with_name(
                        self.config_path.name + ".bad-" + time.strftime("%Y%m%d_%H%M%S")
                    )
                    self.config_path.replace(backup)
            except OSError:
                backup = None
            detail = f"无法读取 {self.config_path}\n{error}"
            if backup is not None:
                detail += f"\n\n损坏的配置已备份到:\n{backup}"
            detail += "\n\n界面已填入默认值，保存后会重新生成配置文件。"
            messagebox.showerror("读取配置失败", detail)
            config = copy.deepcopy(DEFAULT_CONFIG)

        self._apply_config_to_ui(config)
        if loaded_cleanly:
            # Sign the *UI* state (not the raw file) so unknown keys in a
            # hand-edited config.json do not make the form look dirty forever.
            try:
                self._config_snapshot = self._config_signature(self._collect_config_from_ui())
            except Exception:  # noqa: BLE001 - invalid loaded values stay dirty
                self._config_snapshot = None
            self.status_var.set(f"已加载配置: {self.config_path}")
        else:
            self._config_snapshot = None
            self.status_var.set("配置读取失败，当前显示默认值（尚未保存）")

    def _apply_config_to_ui(self, config: dict) -> None:
        self._set_text(self.others_text, config.get("others", []))
        self._set_text(self.authors_text, config.get("authors", []))
        self._set_text(self.agencies_text, config.get("agencies", []))

        proxy = config.get("proxy", {})
        self.proxy_enabled_var.set(bool(proxy.get("enabled", False)))
        self.proxy_url_var.set(proxy.get("url", ""))
        self._set_text(self.proxy_domains_text, proxy.get("domains", []))

        download = config.get("download", {})
        for key, var in self.download_vars.items():
            value = download.get(key)
            var.set("" if value is None else str(value))
        self._set_text(self.passwords_text, download.get("archive_passwords", []))

        # The per-page run overrides follow the configuration on every load so
        # editing the input directory in one place cannot silently leave the
        # other page pointing at the old folder.
        output_dir = str(download.get("output_dir", "output"))
        self.geturl_output_var.set(output_dir)
        self.download_output_var.set(output_dir)

    @staticmethod
    def _set_text(widget: tk.Text, values) -> None:
        widget.delete("1.0", "end")
        widget.insert("1.0", "\n".join(str(item) for item in values))

    @staticmethod
    def _text_to_list(widget: tk.Text) -> list[str]:
        return [line.strip() for line in widget.get("1.0", "end").splitlines() if line.strip()]

    def _collect_config_from_ui(self) -> dict:
        download: dict = {}
        for key, var in self.download_vars.items():
            raw = var.get().strip()
            label = DOWNLOAD_LABELS.get(key, key)
            if key in INTEGER_DOWNLOAD_KEYS:
                try:
                    value = int(raw)
                except ValueError:
                    raise ValueError(f"『{label}』需要整数，当前为 {raw!r}")
                low, high = DOWNLOAD_INTEGER_RANGES[key]
                if not (low <= value <= high):
                    raise ValueError(f"『{label}』应在 {low} - {high} 之间，当前为 {value}")
                download[key] = value
            elif key == "cutoff_date":
                if raw:
                    if not CUTOFF_DATE_PATTERN.fullmatch(raw):
                        raise ValueError("『截止日期』格式应为 YYYYMMDD_HHMMSS（如 20260828_000000），留空表示不限制")
                    try:
                        datetime.strptime(raw, "%Y%m%d_%H%M%S")
                    except ValueError:
                        raise ValueError(f"『截止日期』不是有效时间: {raw!r}")
                download[key] = raw or None
            else:
                if key in REQUIRED_PATH_KEYS and not raw:
                    raise ValueError(f"『{label}』不能为空")
                if key == "mediafire_proxy_url" and raw and not re.match(r"^https?://", raw, re.IGNORECASE):
                    raise ValueError("『MediaFire 兜底代理』需要以 http:// 或 https:// 开头，留空表示禁用")
                download[key] = raw
        download["archive_passwords"] = self._text_to_list(self.passwords_text)

        return {
            "others": self._text_to_list(self.others_text),
            "authors": self._text_to_list(self.authors_text),
            "agencies": self._text_to_list(self.agencies_text),
            "proxy": {
                "enabled": bool(self.proxy_enabled_var.get()),
                "url": self.proxy_url_var.get().strip(),
                "domains": self._text_to_list(self.proxy_domains_text),
            },
            "download": download,
        }

    @staticmethod
    def _config_signature(config: dict) -> str:
        try:
            canonical = normalize_config(config)
        except Exception:  # noqa: BLE001 - signature is only for dirty checking
            canonical = config
        return json.dumps(canonical, ensure_ascii=False, sort_keys=True)

    def _config_is_dirty(self) -> bool:
        if self._config_snapshot is None:
            return True
        try:
            current = self._config_signature(self._collect_config_from_ui())
        except Exception:  # noqa: BLE001 - invalid input counts as unsaved
            return True
        return current != self._config_snapshot

    def _persist_config(self, silent: bool = False) -> bool:
        try:
            config = self._collect_config_from_ui()
            normalized = normalize_config(config)
            save_config(normalized, self.config_path)
            self._config_snapshot = self._config_signature(normalized)
        except ValueError as error:
            messagebox.showerror("配置有误", str(error))
            return False
        except Exception as error:  # noqa: BLE001
            messagebox.showerror("保存配置失败", str(error))
            return False
        if not silent:
            output_dir = str(normalized["download"].get("output_dir") or "output")
            self.geturl_output_var.set(output_dir)
            self.download_output_var.set(output_dir)
            self.status_var.set(f"配置已保存: {self.config_path}")
        return True

    def save_config_action(self) -> None:
        self._persist_config(silent=False)

    def reset_config_action(self) -> None:
        if not messagebox.askyesno(
            "重置配置",
            "将把界面恢复为内置默认值（不会立即写入 config.json）。\n确定继续吗？",
        ):
            return
        self._apply_config_to_ui(copy.deepcopy(DEFAULT_CONFIG))
        self._config_snapshot = None
        self.status_var.set("已载入默认配置（尚未保存）")

    def _open_config_location(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt" and self.config_path.exists():
                subprocess.Popen(["explorer", f"/select,{self.config_path}"])
            else:
                self._open_directory(self.config_path.parent)
        except Exception as error:  # noqa: BLE001
            messagebox.showinfo("配置文件", f"{self.config_path}\n{error}")

    # -- module access ---------------------------------------------------------
    @property
    def geturl_module(self):
        if self._geturl_module is None:
            self._geturl_module = importlib.import_module("lib.get_url")
        return self._geturl_module

    @property
    def download_module(self):
        if self._download_module is None:
            self._download_module = importlib.import_module("lib.download_mediafire")
        return self._download_module

    # -- task running ----------------------------------------------------------
    def start_task(self, title: str, log_widget: tk.Text, func) -> None:
        if self.busy:
            messagebox.showwarning("请稍候", "已有任务正在运行，请等待其完成。")
            return
        if self._closing:
            return
        if not self._persist_config(silent=True):
            return

        runtime.reset_cancel()
        self._cancel_requested = False
        self.busy = True
        self.active_log = log_widget
        self._set_actions_enabled(False)
        self._set_busy_indicator(True)
        self.status_var.set(f"正在运行: {title}")
        self._clear_log(log_widget)

        self._saved_stdout = sys.stdout
        self._saved_stderr = sys.stderr
        writer = _QueueWriter(self.log_queue)
        sys.stdout = writer
        sys.stderr = writer

        def runner() -> None:
            error: BaseException | None = None
            try:
                func()
            except BaseException as exc:  # noqa: BLE001 - report everything to the log
                error = exc
                traceback.print_exc()
            finally:
                self.log_queue.put((_DONE, title, error))

        threading.Thread(target=runner, daemon=True).start()

    def _finish_task(self, title: str, error: BaseException | None) -> None:
        sys.stdout = self._saved_stdout
        sys.stderr = self._saved_stderr
        runtime.close_run_logging()
        self.busy = False
        self._cancel_requested = False
        self._set_actions_enabled(True)
        self._set_busy_indicator(False)
        elapsed = time.monotonic() - self._busy_started_at if self._busy_started_at else 0
        if isinstance(error, runtime.Cancelled):
            self.status_var.set(f"已取消: {title}")
        elif error is None:
            if self._progress_message.startswith(("下载汇总", "没有需要下载")):
                self.status_var.set(self._progress_message)
            else:
                self.status_var.set(f"完成: {title}")
            if elapsed >= 300 and not self._closing:
                try:
                    self.root.bell()
                except Exception:  # noqa: BLE001
                    pass
        else:
            self.status_var.set(f"失败: {title} - {error}")
            if not self._closing:
                messagebox.showerror("任务失败", f"{title}\n\n{error}")
        if not self._closing and (self.current_page == "download" or "下载" in title):
            self._refresh_download_stats_async()
        if self._closing:
            self.root.after(0, self._final_destroy)

    def _set_actions_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for button in self.action_buttons:
            button.configure(state=state)

    # -- log plumbing ----------------------------------------------------------
    def _clear_log(self, widget: tk.Text) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.configure(state="disabled")

    @staticmethod
    def _log_tag(text: str) -> str | None:
        if any(key in text for key in ("失败", "错误", "Traceback", "ERROR", "Error")):
            return "error"
        if any(key in text for key in ("完成", "成功")):
            return "success"
        return None

    def _append_log_many(self, chunks: list[str]) -> None:
        widget = self.active_log
        if widget is None or not chunks:
            return
        widget.configure(state="normal")
        for text in chunks:
            match = re.search(r"解析结果:\s*(\S+)", text)
            if match:
                self.geturl_single_result_var.set(match.group(1))
            tag = self._log_tag(text)
            if tag:
                widget.insert("end", text, tag)
            else:
                widget.insert("end", text)
        # Keep the widget fast during very long runs: only the tail matters.
        try:
            last_line = int(widget.index("end-1c").split(".")[0])
            if last_line > 20000:
                widget.delete("1.0", "6000.0")
        except Exception:  # noqa: BLE001 - trimming must never break logging
            pass
        if self.autoscroll_var.get():
            widget.see("end")
        widget.configure(state="disabled")

    def _save_log(self, widget: tk.Text) -> None:
        content = widget.get("1.0", "end-1c")
        if not content.strip():
            messagebox.showinfo("日志为空", "当前没有可保存的日志。")
            return
        path = filedialog.asksaveasfilename(
            title="保存运行日志",
            defaultextension=".log",
            initialfile="mediafire-run.log",
            filetypes=[("日志文件", "*.log"), ("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            Path(path).write_text(content, encoding="utf-8")
        except OSError as error:
            messagebox.showerror("保存失败", str(error))
            return
        self.status_var.set(f"日志已保存: {path}")

    def _poll_log(self) -> None:
        chunks: list[str] = []
        events = []
        done = None
        try:
            for _ in range(600):
                item = self.log_queue.get_nowait()
                kind = item[0]
                if kind == "text":
                    chunks.append(item[1])
                elif kind == _DONE:
                    done = item
                else:
                    events.append(item)
        except queue.Empty:
            pass
        if chunks:
            self._append_log_many(chunks)
        for event in events:
            self._handle_event(event)
        if done is not None:
            self._finish_task(done[1], done[2])
        if not self.log_queue.empty():
            delay = 10
        elif self.busy:
            delay = 100
        else:
            delay = 250
        self.root.after(delay, self._poll_log)

    def _handle_event(self, event) -> None:
        kind = event[0]
        if kind == "progress":
            self._apply_progress(event[1], event[2], event[3])
        elif kind == "stats":
            self._apply_download_stats(event[1], event[2])
        elif kind == "pending":
            self._pending_loading = False
            if event[2] is not None:
                messagebox.showerror("读取待下载链接失败", str(event[2]))
            elif callback := event[3]:
                if not self.busy:
                    self.status_var.set("就绪")
                    callback(event[1], event[2])
        elif kind == "reset":
            self._apply_reset_result(event[1], event[2])

    def _apply_progress(self, current: int, total: int, message: str) -> None:
        self._progress_current = current
        self._progress_total = total
        if message:
            self._progress_message = message
            if not self._closing:
                self.status_var.set(message)
        if not self.busy:
            return
        if total > 0:
            if str(self.busy_bar.cget("mode")) != "determinate":
                self.busy_bar.stop()
                self.busy_bar.configure(mode="determinate")
            self.busy_bar.configure(maximum=total, value=min(current, total))
        else:
            if str(self.busy_bar.cget("mode")) != "indeterminate":
                self.busy_bar.configure(mode="indeterminate")
                self.busy_bar.start(12)

    def _gui_progress(self, current: int, total: int, message: str) -> None:
        """Called from worker threads; only queues an event for the main loop."""
        self.log_queue.put(("progress", current, total, message))

    def _gui_prompt(self, message: str) -> None:
        """Blocking dialog for the disk-space wait, called from a worker thread."""
        event = threading.Event()

        def show() -> None:
            try:
                if not self._closing:
                    messagebox.showinfo("需要操作", message)
            finally:
                event.set()

        try:
            self.root.after(0, show)
        except Exception:  # noqa: BLE001 - window may be closing
            event.set()
            return
        event.wait()

    # -- actions: get-url ------------------------------------------------------
    def _build_geturl_args(self, *, check_only=False, repair_existing=False, url=None):
        output_dir = self.geturl_output_var.get().strip() or "output"
        workers = self._parse_optional_int(self.geturl_workers_var.get(), "解析并发")
        max_links = self._parse_optional_int(self.geturl_maxlinks_var.get(), "最多解析")
        max_retries = self._parse_optional_int(self.geturl_maxretries_var.get(), "重试次数")
        if workers is not None and workers < 1:
            raise ValueError("『解析并发』必须大于等于 1")
        if max_links is not None and max_links < 0:
            raise ValueError("『最多解析』不能是负数")
        if max_retries is not None and max_retries < 1:
            raise ValueError("『重试次数』必须大于等于 1")
        return argparse.Namespace(
            config=str(self.config_path),
            visible=bool(self.geturl_visible_var.get()),
            workers=workers,
            max_links=max_links,
            max_retries=max_retries if max_retries is not None else 10,
            output_dir=output_dir,
            check_only=check_only,
            repair_existing=repair_existing,
            url=url,
        )

    @staticmethod
    def _parse_optional_int(raw: str, label: str) -> int | None:
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"『{label}』需要整数，当前为 {raw!r}")

    def _copy_single_result(self) -> None:
        value = self.geturl_single_result_var.get().strip()
        if not value:
            messagebox.showinfo("没有结果", "还没有解析结果。")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.root.update()
            self.status_var.set("解析结果已复制到剪贴板")
        except Exception as error:  # noqa: BLE001
            messagebox.showerror("复制失败", str(error))

    def action_collect(self) -> None:
        def job() -> None:
            runtime.setup_run_logging("get-ouo-url")
            args = self._build_geturl_args()
            self.geturl_module.execute(args)

        self._run_geturl("采集并解析 URL", job)

    def action_check(self) -> None:
        def job() -> None:
            runtime.setup_run_logging("get-ouo-url")
            args = self._build_geturl_args(check_only=True)
            self.geturl_module.execute(args)

        self._run_geturl("解析待解析链接", job)

    def action_repair(self) -> None:
        def job() -> None:
            runtime.setup_run_logging("get-ouo-url")
            args = self._build_geturl_args(repair_existing=True)
            self.geturl_module.execute(args)

        self._run_geturl("修复历史重复", job)

    def action_resolve_single(self) -> None:
        url = self.geturl_single_url_var.get().strip()
        if not url:
            messagebox.showwarning("缺少链接", "请先填写一个 OUO 短链接。")
            return
        if not re.match(r"^https?://(?:[^/]+\.)?ouo\.(?:io|press)/", url, re.IGNORECASE):
            messagebox.showwarning("链接格式不对", "请填写 ouo.io / ouo.press 短链接。")
            return
        self.geturl_single_result_var.set("")

        def job() -> None:
            runtime.setup_run_logging("get-ouo-url")
            args = self._build_geturl_args(url=url)
            self.geturl_module.execute(args)

        self._run_geturl("解析单链接", job)

    def _run_geturl(self, title: str, job) -> None:
        try:
            self._build_geturl_args()  # validate numeric fields before starting
        except ValueError as error:
            messagebox.showerror("参数有误", str(error))
            return
        try:
            self.geturl_module  # ensure import succeeds before entering busy state
        except Exception as error:  # noqa: BLE001
            messagebox.showerror("加载脚本失败", str(error))
            return
        self.start_task(title, self.geturl_log, job)

    # -- actions: download -----------------------------------------------------
    def action_list_links(self) -> None:
        self._run_download("列出未下载链接", check_only=True)

    def _open_config_dir(self, key: str) -> None:
        variable = getattr(self, "download_vars", {}).get(key)
        self._open_directory(variable.get() if variable is not None else "")

    def _run_download(self, title: str, *, check_only: bool, links: list[str] | None = None) -> None:
        limit_raw = self.download_limit_var.get().strip()
        try:
            limit = int(limit_raw) if limit_raw else None
        except ValueError:
            messagebox.showerror("参数有误", f"『仅处理前 N 个』需要整数，当前为 {limit_raw!r}")
            return
        if limit is not None and limit < 1:
            messagebox.showerror("参数有误", "『仅处理前 N 个』必须大于等于 1")
            return
        if links is not None and not links:
            messagebox.showinfo("未选择链接", "请至少勾选一个链接后再开始下载。")
            return
        try:
            self.download_module  # ensure import succeeds before entering busy state
        except Exception as error:  # noqa: BLE001
            messagebox.showerror("加载脚本失败", str(error))
            return

        output_override = self.download_output_var.get().strip() or None
        visible = bool(self.download_visible_var.get())

        def job() -> None:
            runtime.setup_run_logging("download-mediafire")
            settings = self.download_module.load_settings(self.config_path)
            self.download_module.execute(
                settings,
                output_dir=output_override,
                visible=visible,
                limit=None if links is not None else limit,
                check_only=check_only,
                links=links,
            )

        self.start_task(title, self.download_log, job)

    def _refresh_download_stats_async(self) -> None:
        if self.busy or self._closing or self._stats_refreshing:
            return
        self._stats_refreshing = True
        config_path = self.config_path
        output_override = self.download_output_var.get().strip() or None

        def work() -> None:
            try:
                settings = self.download_module.load_settings(config_path)
                info = self.download_module.pending_mediafire_entries(
                    settings, output_dir=output_override
                )
            except Exception as error:  # noqa: BLE001 - shown in the stats line
                self.log_queue.put(("stats", None, error))
                return
            self.log_queue.put(("stats", info, None))

        threading.Thread(target=work, daemon=True).start()

    def _apply_download_stats(self, info, error) -> None:
        self._stats_refreshing = False
        if error is not None:
            self.download_stats_var.set(f"统计读取失败: {error}")
            return
        if info is None:
            return
        pending_count = len(info["entries"])
        self.download_stats_var.set(
            f"待下载 {pending_count} ／ 已完成 {info['completed']} ／ "
            f"已失效 {info['invalid']} ／ 已暂停 {info['failed']}（共 {info['unique']} 个链接）"
        )
        if hasattr(self, "download_all_button"):
            self.download_all_button.configure(text=f"开始下载全部（{pending_count}）")

    def _load_pending_async(self, callback) -> None:
        if self.busy:
            messagebox.showwarning("请稍候", "已有任务正在运行，请等待其完成。")
            return
        if self._pending_loading:
            return
        self._pending_loading = True
        config_path = self.config_path
        output_override = self.download_output_var.get().strip() or None
        self.status_var.set("正在读取待下载链接…")

        def work() -> None:
            try:
                settings = self.download_module.load_settings(config_path)
                info = self.download_module.pending_mediafire_entries(
                    settings, output_dir=output_override
                )
            except Exception as error:  # noqa: BLE001 - surfaced by the event
                self.log_queue.put(("pending", None, error, callback))
                return
            self.log_queue.put(("pending", info, None, callback))

        threading.Thread(target=work, daemon=True).start()

    def action_pick_links(self) -> None:
        """Open a picker listing only the links that are not downloaded yet."""
        self._load_pending_async(self._after_pending_for_picker)

    def _after_pending_for_picker(self, info, _error) -> None:
        if info is None or self.busy:
            return
        if not info["entries"]:
            messagebox.showinfo(
                "没有待下载链接",
                f"共 {info['unique']} 个链接：已完成 {info['completed']} 个，"
                f"已失效 {info['invalid']} 个，已暂停 {info['failed']} 个，"
                "没有需要下载的链接。",
            )
            return
        self._show_link_picker(info)

    def action_download_all(self) -> None:
        self._load_pending_async(self._after_pending_for_download_all)

    def _after_pending_for_download_all(self, info, _error) -> None:
        if info is None or self.busy:
            return
        pending_count = len(info["entries"])
        if not pending_count:
            messagebox.showinfo(
                "没有待下载链接",
                f"共 {info['unique']} 个链接：已完成 {info['completed']} 个，"
                f"已失效 {info['invalid']} 个，已暂停 {info['failed']} 个，没有需要下载的链接。",
            )
            return
        if not messagebox.askyesno(
            "开始下载",
            f"待下载 {pending_count} 个链接。\n"
            f"共 {info['unique']} 个链接：已完成 {info['completed']} 个，"
            f"已失效 {info['invalid']} 个，已暂停 {info['failed']} 个。\n\n确定开始下载全部吗？",
        ):
            return
        self._run_download("下载全部待下载链接", check_only=False)

    def action_reset_links(self) -> None:
        if self.busy:
            messagebox.showwarning("请稍候", "已有任务正在运行，请等待其完成。")
            return
        if not messagebox.askyesno(
            "重置失败/失效链接",
            "将重置所有『已失效』和『已暂停』的链接记录，下次运行会重新尝试。\n"
            "已完成的记录不受影响。\n\n确定继续吗？",
        ):
            return
        def job() -> None:
            runtime.setup_run_logging("reset-links")
            settings = self.download_module.load_settings(self.config_path)
            count = self.download_module.reset_link_states(settings)
            print(f"已重置 {count} 条链接状态（含失败计数）")
            self.log_queue.put(("reset", count, None))

        self.start_task("重置失败/失效链接", self.download_log, job)

    def _apply_reset_result(self, count, error) -> None:
        if error is not None:
            messagebox.showerror("重置失败", str(error))
            return
        messagebox.showinfo("已重置", f"已重置 {count} 条链接状态（含失败计数），可以重新开始下载。")
        self._refresh_download_stats_async()

    def _show_link_picker(self, info: dict) -> None:
        entries = info["entries"]
        window = tk.Toplevel(self.root)
        window.title("选择要下载的链接")
        screen_w = max(900, self.root.winfo_screenwidth())
        screen_h = max(600, self.root.winfo_screenheight())
        window.geometry(f"{min(1180, screen_w - 60)}x{min(720, screen_h - 100)}")
        window.minsize(min(940, screen_w - 80), min(560, screen_h - 140))
        window.configure(bg=BG)
        window.transient(self.root)
        window.grab_set()

        entries_sorted = sorted(
            entries,
            key=lambda item: (Path(item.get("source", "")).name.lower(), item.get("title", "")),
        )
        order = [entry["url"] for entry in entries_sorted]
        title_of = {entry["url"]: entry.get("title") or "(无标题)" for entry in entries_sorted}
        source_of = {entry["url"]: Path(entry.get("source", "")).name or "(未知来源)" for entry in entries_sorted}
        time_of = {entry["url"]: entry.get("time", "") for entry in entries_sorted}
        attempts_of = {entry["url"]: int(entry.get("attempts", 0) or 0) for entry in entries_sorted}

        header = tk.Frame(window, bg=BG)
        header.pack(fill="x", padx=20, pady=(18, 10))
        tk.Label(header, text="选择要下载的链接", bg=BG, fg=TEXT, font=self.font_title, anchor="w").pack(
            fill="x"
        )
        self._hint(
            header,
            f"待下载 {len(order)} 个（共 {info['unique']} 个链接，已完成 {info['completed']} 个、"
            f"已失效 {info['invalid']} 个、已暂停 {info['failed']} 个已隐藏）。按来源文件自动分组；"
            "『失败』列为累计失败次数；只有点『选择』列才会勾选，点链接单元格可在浏览器打开，点行只选中。",
        ).pack(fill="x", pady=(3, 0))

        toolbar = tk.Frame(window, bg=BG)
        toolbar.pack(fill="x", padx=20, pady=(0, 10))
        search_var = tk.StringVar()
        search_wrap, search_entry = self._entry(toolbar, search_var, width=34)
        search_wrap.pack(side="left")
        self._hint(toolbar, "搜索标题或链接").pack(side="left", padx=(8, 0))
        count_var = tk.StringVar()
        tk.Label(toolbar, textvariable=count_var, bg=BG, fg=MUTED, font=self.font_small).pack(side="right")

        card = tk.Frame(window, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        card.pack(fill="both", expand=True, padx=20)
        tree = ttk.Treeview(
            card, columns=("pick", "attempts", "url", "time"), show="tree headings", selectmode="browse"
        )
        tree.heading("#0", text="分组 / 标题（来源文件同名即同一组）")
        tree.column("#0", width=470, anchor="w")
        tree.heading("pick", text="选择")
        tree.column("pick", width=56, anchor="center", stretch=False)
        tree.heading("attempts", text="失败")
        tree.column("attempts", width=48, anchor="center", stretch=False)
        tree.heading("url", text="链接")
        tree.column("url", width=370, anchor="w")
        tree.heading("time", text="采集时间")
        tree.column("time", width=140, anchor="w")
        tree.tag_configure("group", background="#f1f5f9", font=(self.font_body_bold[0], 10, "bold"))
        y_scroll = ttk.Scrollbar(card, orient="vertical", command=tree.yview, style="Slim.Vertical.TScrollbar")
        x_scroll = ttk.Scrollbar(card, orient="horizontal", command=tree.xview, style="Slim.Horizontal.TScrollbar")
        tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=(1, 0))
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        card.rowconfigure(0, weight=1)
        card.columnconfigure(0, weight=1)

        selected: set[str] = set()
        iid_url: dict[str, str] = {}
        url_iid: dict[str, str] = {}
        group_children: dict[str, list[str]] = {}
        group_name: dict[str, str] = {}
        visible_count = [0]

        def refresh_labels() -> None:
            for group_iid, children in group_children.items():
                chosen = sum(1 for iid in children if iid_url[iid] in selected)
                mark = "☑" if chosen == len(children) else ("▣" if chosen else "☐")
                tree.item(group_iid, text=f"{group_name[group_iid]}（{len(children)} 个待下载）")
                tree.set(group_iid, "pick", mark)
            total = len(order)
            sources = len({source_of[url] for url in order})
            text = f"已勾选 {len(selected)} / {total}（{sources} 个来源文件）"
            if search_var.get().strip():
                text += f"　当前显示 {visible_count[0]} 个"
            count_var.set(text)

        def render(*_args) -> None:
            query = search_var.get().strip().lower()
            tree.delete(*tree.get_children())
            iid_url.clear()
            url_iid.clear()
            group_children.clear()
            group_name.clear()
            current_source = None
            group_iid = ""
            shown = 0
            for url in order:
                title = title_of[url]
                if query and query not in title.lower() and query not in url.lower():
                    continue
                source = source_of[url]
                if source != current_source:
                    group_iid = tree.insert(
                        "", "end", text="", values=("", "", "", ""), open=bool(query), tags=("group",)
                    )
                    group_children[group_iid] = []
                    group_name[group_iid] = source
                    current_source = source
                chosen = url in selected
                attempts = attempts_of.get(url, 0)
                iid = tree.insert(
                    group_iid,
                    "end",
                    text=title,
                    values=("☑" if chosen else "☐", str(attempts) if attempts else "", url, time_of[url]),
                )
                iid_url[iid] = url
                url_iid[url] = iid
                group_children[group_iid].append(iid)
                shown += 1
            visible_count[0] = shown
            refresh_labels()

        def set_url(url: str, value: bool) -> None:
            if value:
                selected.add(url)
            else:
                selected.discard(url)
            iid = url_iid.get(url)
            if iid:
                tree.set(iid, "pick", "☑" if value else "☐")

        def toggle(iid: str) -> None:
            if iid in group_children:
                children = group_children[iid]
                urls = [iid_url[child] for child in children]
                value = not all(url in selected for url in urls)
                for url in urls:
                    set_url(url, value)
            elif iid in iid_url:
                url = iid_url[iid]
                set_url(url, url not in selected)

        def set_all(value: bool) -> None:
            for children in group_children.values():
                for iid in children:
                    set_url(iid_url[iid], value)
            refresh_labels()

        def invert() -> None:
            for iid in list(url_iid.values()):
                url = iid_url[iid]
                set_url(url, url not in selected)
            refresh_labels()

        last_open = {"url": "", "at": 0.0}

        def open_link(url: str) -> None:
            now = time.monotonic()
            if url == last_open["url"] and now - last_open["at"] < 1.0:
                return  # a double click must not open two tabs
            last_open["url"] = url
            last_open["at"] = now
            try:
                webbrowser.open(url)
            except Exception as error:  # noqa: BLE001 - browser may be unavailable
                messagebox.showerror("打开链接失败", str(error), parent=window)

        def cell_contains(iid: str, column: str, event) -> bool:
            box = tree.bbox(iid, column)
            return bool(box) and box[0] <= event.x < box[0] + box[2]

        def on_click(event) -> str | None:
            # The 选择 cell toggles and the 链接 cell opens the URL in the default
            # browser. Clicking anywhere else only selects the row, so browsing or
            # dragging a scrollbar cannot change the choice by accident.
            iid = tree.identify_row(event.y)
            if not iid:
                return None
            if cell_contains(iid, "pick", event):
                toggle(iid)
                refresh_labels()
                return "break"
            if iid in iid_url and cell_contains(iid, "url", event):
                open_link(iid_url[iid])
                return "break"
            return None

        last_cursor = {"value": ""}

        def on_motion(event) -> None:
            iid = tree.identify_row(event.y)
            clickable = bool(iid) and (
                cell_contains(iid, "pick", event)
                or (iid in iid_url and cell_contains(iid, "url", event))
            )
            cursor = "hand2" if clickable else ""
            if cursor != last_cursor["value"]:
                tree.configure(cursor=cursor)
                last_cursor["value"] = cursor

        def on_space(_event=None) -> str:
            for iid in tree.selection():
                toggle(iid)
            refresh_labels()
            return "break"

        def on_select_all(_event=None) -> str:
            set_all(True)
            return "break"

        def start() -> None:
            picked = [url for url in order if url in selected]
            if not picked:
                messagebox.showinfo("未选择链接", "请至少勾选一个链接后再开始下载。", parent=window)
                return
            window.grab_release()
            window.destroy()
            self._run_download("下载选中链接", check_only=False, links=picked)

        search_job: dict[str, str | None] = {"id": None}

        def on_search(*_args) -> None:
            pending = search_job["id"]
            if pending:
                window.after_cancel(pending)
            search_job["id"] = window.after(180, render)

        search_var.trace_add("write", on_search)
        tree.bind("<Button-1>", on_click)
        tree.bind("<Motion>", on_motion)
        tree.bind("<space>", on_space)
        tree.bind("<Control-a>", on_select_all)
        window.bind("<Escape>", lambda _event: window.destroy())

        footer = tk.Frame(window, bg=BG)
        footer.pack(fill="x", padx=20, pady=16)
        self._button(footer, "全选当前结果", lambda: set_all(True), kind="ghost").pack(side="left")
        self._button(footer, "全不选", lambda: set_all(False), kind="ghost").pack(side="left", padx=6)
        self._button(footer, "反选当前结果", invert, kind="ghost").pack(side="left")
        self._hint(footer, "点『选择』列勾选，空格键切换选中行；全选/反选只作用于当前搜索结果").pack(
            side="left", padx=10
        )
        self._button(footer, "下载选中链接", start, kind="primary").pack(side="right")
        self._button(footer, "取消", window.destroy, kind="ghost").pack(side="right", padx=8)

        render()
        search_entry.focus_set()

    # -- lifecycle -------------------------------------------------------------
    def _shortcut_save(self, _event=None):
        if not self.busy:
            self.save_config_action()
        return "break"

    def _shortcut_page(self, key: str):
        self._show_page(key)
        return "break"

    def _shortcut_run(self, _event=None):
        if self.busy:
            return "break"
        if self.current_page == "geturl":
            self.action_collect()
        elif self.current_page == "download":
            self.action_download_all()
        else:
            self.save_config_action()
        return "break"

    def _on_close(self) -> None:
        if self._closing:
            return
        if self.busy:
            if not messagebox.askyesno(
                "任务进行中",
                "任务仍在运行。\n\n退出会取消任务；已下载的压缩包和已完成的成品会保留，"
                "未完成的临时目录会在下次启动时清理。\n\n确定取消并退出吗？",
            ):
                return
            self._begin_close()
            return
        if self._config_is_dirty():
            choice = messagebox.askyesnocancel(
                "未保存的配置", "配置有未保存的修改，退出前要保存吗？"
            )
            if choice is None:
                return
            if choice and not self._persist_config(silent=True):
                return
        self._save_ui_state()
        self.root.destroy()

    def _begin_close(self) -> None:
        self._closing = True
        self._closing_since = time.monotonic()
        self.cancel_task()
        self.status_var.set("正在取消任务并退出…")
        self._set_actions_enabled(False)
        self.root.after(200, self._wait_for_close)
        self.root.after(60000, self._force_close)

    def _wait_for_close(self) -> None:
        if self.busy:
            self.root.after(200, self._wait_for_close)
            return
        self._final_destroy()

    def _force_close(self) -> None:
        if not self.busy:
            return
        try:
            runtime.close_run_logging()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)

    def _final_destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            self._save_ui_state()
        finally:
            self.root.destroy()


def launch(initial_tab: str | None = None) -> None:
    """Create the Tk root and run the app's main loop."""
    if os.name == "nt":
        try:  # sharper text on high-DPI displays
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001 - optional DPI hint
            pass
    root = tk.Tk()
    MediaFireApp(root, initial_tab=initial_tab)
    root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(description="MediaFire 工具箱图形界面")
    parser.add_argument(
        "--tab",
        choices=["config", "geturl", "download"],
        default=None,
        help="启动时选中的标签页",
    )
    args = parser.parse_args()
    launch(initial_tab=args.tab)


if __name__ == "__main__":
    main()
