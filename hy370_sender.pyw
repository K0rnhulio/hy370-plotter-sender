"""Standalone 'HY370 Plotter Sender' desktop tool.

Features:
- Stream .plt files to an HY370 flatbed/sheet cutter over WiFi (TCP port 8080)
- Native Windows drag-and-drop (drop .plt files or folders anywhere on the window)
- Interactive vector preview for HY370 DMPL (.plt) and standard HPGL (.plt) files
  with sheet boundary, registration marks, color-coded tools (P0 crease / P1 cut),
  optional pen-up travel lines, zoom/pan, orientation toggle, and live mm readout
- Configurable watch folder & persistent settings (zero external dependencies)
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_NAME = "HY370 Plotter Sender"
APP_VERSION = "2.0"
DEFAULT_HOST = "192.168.1.200"
DEFAULT_PORT = 8080
UPM = 40.0  # Standard HPGL / HY370 plotter units per mm (0.025 mm/unit)

# Pen color palette (designed for crisp legibility on light paper preview)
PEN_STYLES: dict[str, tuple[str, str, tuple[int, ...] | None]] = {
    "P0": ("Crease (P0)", "#16a34a", (6, 4)),
    "P1": ("Cut (P1)", "#0066ff", None),
    "P2": ("Tool 2 (P2)", "#dc2626", None),
    "P3": ("Tool 3 (P3)", "#d97706", None),
    "P4": ("Tool 4 (P4)", "#7c3aed", None),
    "SP0": ("Pen 0 (SP0)", "#16a34a", (6, 4)),
    "SP1": ("Pen 1 (SP1)", "#0066ff", None),
    "SP2": ("Pen 2 (SP2)", "#dc2626", None),
    "SP3": ("Pen 3 (SP3)", "#d97706", None),
    "SP4": ("Pen 4 (SP4)", "#7c3aed", None),
}
FALLBACK_COLORS = ["#0066ff", "#dc2626", "#16a34a", "#d97706", "#7c3aed", "#0891b2"]


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _config_path() -> Path:
    base = _app_dir()
    candidate = base / "hy370_sender_config.json"
    try:
        # Check if app directory is writable; otherwise fall back to %APPDATA%
        if candidate.exists() or os.access(str(base), os.W_OK):
            return candidate
    except OSError:
        pass
    appdata = Path(os.environ.get("APPDATA") or Path.home()) / "HY370Sender"
    appdata.mkdir(parents=True, exist_ok=True)
    return appdata / "hy370_sender_config.json"


def _default_watch_folder() -> str:
    env_dir = os.environ.get("BOXCUT_OUT")
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    for candidate in (
        r"C:\PhotoCraftJobs\BoxCut",
        str(_app_dir().parent / "SheetJobs"),
        str(_app_dir()),
    ):
        if os.path.isdir(candidate):
            return candidate
    return str(Path.home())


# ---------------------------------------------------------------------------
# PLT Parser (supports HY370 DMPL dialect + standard HPGL)
# ---------------------------------------------------------------------------

@dataclass
class PltStroke:
    pen: str
    points: list[tuple[float, float]]  # raw plotter units (u, v)


@dataclass
class PltTravel:
    start: tuple[float, float]
    end: tuple[float, float]


@dataclass
class PltDocument:
    path: str
    file_bytes: int
    dialect: str = "HY370"  # "HY370" or "HPGL"
    has_sheet_header: bool = False
    # Sheet & frame geometry in plotter units (HY370: length=u, width=v)
    page_u: float | None = None
    page_v: float | None = None
    frame_u: float | None = None
    frame_v: float | None = None
    mark_inset_u: float = 0.0
    mark_inset_v: float = 0.0
    strokes: list[PltStroke] = field(default_factory=list)
    travels: list[PltTravel] = field(default_factory=list)
    pens_used: list[str] = field(default_factory=list)
    pen_lengths_mm: dict[str, float] = field(default_factory=dict)
    pen_counts: dict[str, int] = field(default_factory=dict)
    estimated_passes: int = 1
    raw_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)


_RE_FSIZE = re.compile(r"\bFSIZE\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_RE_CMD32 = re.compile(
    r"\bCMD:32\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_RE_TB26 = re.compile(r"\bTB26\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_RE_HY370_TOKEN = re.compile(
    r"(?P<pen>\bP\d+)|(?<![A-Za-z:])(?P<move>[UD])\s*(?P<x>-?\d+(?:\.\d+)?)\s*,\s*(?P<y>-?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_RE_HPGL_CMD = re.compile(r"([A-Za-z]{2})([^A-Za-z;]*)", re.DOTALL)
_RE_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _detect_passes(strokes: list[PltStroke]) -> int:
    """Detect repeated identical consecutive strokes (e.g. HY370 2-pass cutting)."""
    if len(strokes) < 2:
        return 1
    counts: list[int] = []
    i = 0
    while i < len(strokes):
        sig = (strokes[i].pen, len(strokes[i].points), strokes[i].points[0], strokes[i].points[-1])
        run = 1
        while i + run < len(strokes):
            s2 = strokes[i + run]
            sig2 = (s2.pen, len(s2.points), s2.points[0], s2.points[-1])
            if sig2 == sig:
                run += 1
            else:
                break
        counts.append(run)
        i += run
    if not counts:
        return 1
    # Most common run length > 1 if majority match
    freq: dict[int, int] = {}
    for c in counts:
        freq[c] = freq.get(c, 0) + 1
    best = max(freq.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return best


def parse_plt_file(path: str | Path) -> PltDocument:
    p = Path(path)
    raw_bytes = p.read_bytes()
    text = raw_bytes.decode("ascii", errors="ignore")
    doc = PltDocument(path=str(p), file_bytes=len(raw_bytes))

    # Extract HY370 sheet / frame headers if present
    m_cmd32 = _RE_CMD32.search(text)
    m_fsize = _RE_FSIZE.search(text)
    m_tb26 = _RE_TB26.search(text)
    if m_cmd32:
        doc.page_u = float(m_cmd32.group(1))
        doc.page_v = float(m_cmd32.group(2))
        doc.mark_inset_u = float(m_cmd32.group(3))
        doc.mark_inset_v = float(m_cmd32.group(4))
        doc.has_sheet_header = True
    if m_fsize:
        doc.frame_u = float(m_fsize.group(1))
        doc.frame_v = float(m_fsize.group(2))
        doc.has_sheet_header = True
    elif m_tb26:
        doc.frame_u = float(m_tb26.group(1))
        doc.frame_v = float(m_tb26.group(2))
        doc.has_sheet_header = True

    # Detect dialect: HY370 uses single-letter U/D moves and P0/P1 tools; standard HPGL uses PU/PD/PA/SP
    has_hpgl_moves = bool(re.search(r"\b(?:PU|PD|PA|PR)\s*-?\d", text, re.IGNORECASE))
    has_hy370_moves = bool(re.search(r"(?:^|[\s;])[UD]\s*-?\d+\s*,\s*-?\d+", text, re.IGNORECASE))

    if has_hy370_moves and not has_hpgl_moves:
        doc.dialect = "HY370"
        _parse_hy370_moves(text, doc)
    else:
        doc.dialect = "HPGL"
        _parse_hpgl_moves(text, doc)
        # Fallback if HPGL found nothing but HY370 tokens exist
        if not doc.strokes and has_hy370_moves:
            doc.dialect = "HY370"
            _parse_hy370_moves(text, doc)

    # Compute summary statistics and bounding box
    min_u = min_v = math.inf
    max_u = max_v = -math.inf
    pens_seen: list[str] = []
    for st in doc.strokes:
        if st.pen not in pens_seen:
            pens_seen.append(st.pen)
        doc.pen_counts[st.pen] = doc.pen_counts.get(st.pen, 0) + 1
        length_u = 0.0
        pts = st.points
        for idx, (u, v) in enumerate(pts):
            if u < min_u:
                min_u = u
            if u > max_u:
                max_u = u
            if v < min_v:
                min_v = v
            if v > max_v:
                max_v = v
            if idx > 0:
                pu, pv = pts[idx - 1]
                length_u += math.hypot(u - pu, v - pv)
        doc.pen_lengths_mm[st.pen] = doc.pen_lengths_mm.get(st.pen, 0.0) + (length_u / UPM)

    doc.pens_used = pens_seen
    doc.estimated_passes = _detect_passes(doc.strokes)
    if min_u < math.inf:
        doc.raw_bbox = (min_u, min_v, max_u, max_v)
    return doc


def _parse_hy370_moves(text: str, doc: PltDocument) -> None:
    # Strip header commands before first P/U/D so CMD:32/TB26 don't interfere
    current_pen = "P1"
    cur_pos: tuple[float, float] = (0.0, 0.0)
    has_pos = False
    active_pts: list[tuple[float, float]] = []

    def flush() -> None:
        nonlocal active_pts
        if len(active_pts) >= 2:
            doc.strokes.append(PltStroke(pen=current_pen, points=active_pts))
        active_pts = []

    for m in _RE_HY370_TOKEN.finditer(text):
        pen = m.group("pen")
        if pen:
            flush()
            current_pen = pen.upper()
            continue
        cmd = m.group("move").upper()
        x = float(m.group("x"))
        y = float(m.group("y"))
        pt = (x, y)
        if cmd == "U":
            flush()
            if has_pos and pt != (0.0, 0.0) and pt != cur_pos:
                doc.travels.append(PltTravel(start=cur_pos, end=pt))
            cur_pos = pt
            has_pos = True
        else:  # D
            if not active_pts:
                if has_pos:
                    active_pts = [cur_pos, pt]
                else:
                    active_pts = [pt]
            else:
                active_pts.append(pt)
            cur_pos = pt
            has_pos = True
    flush()


def _parse_hpgl_moves(text: str, doc: PltDocument) -> None:
    current_pen = "SP1"
    pen_down = False
    relative = False
    cur_pos: tuple[float, float] = (0.0, 0.0)
    has_pos = False
    active_pts: list[tuple[float, float]] = []

    def flush() -> None:
        nonlocal active_pts
        if len(active_pts) >= 2:
            doc.strokes.append(PltStroke(pen=current_pen, points=active_pts))
        active_pts = []

    for m in _RE_HPGL_CMD.finditer(text):
        cmd = m.group(1).upper()
        args_str = m.group(2)
        nums = [float(x) for x in _RE_NUM.findall(args_str)]

        if cmd == "SP":
            flush()
            pen_num = int(nums[0]) if nums else 1
            current_pen = f"SP{pen_num}"
        elif cmd == "PA":
            relative = False
            if len(nums) >= 2:
                _apply_hpgl_points(nums, pen_down, relative, doc, current_pen, active_pts_box := [active_pts], pos_box := [cur_pos, has_pos])
                active_pts = active_pts_box[0]
                cur_pos, has_pos = pos_box[0], pos_box[1]
        elif cmd == "PR":
            relative = True
            if len(nums) >= 2:
                _apply_hpgl_points(nums, pen_down, relative, doc, current_pen, active_pts_box := [active_pts], pos_box := [cur_pos, has_pos])
                active_pts = active_pts_box[0]
                cur_pos, has_pos = pos_box[0], pos_box[1]
        elif cmd == "PU":
            flush()
            pen_down = False
            if len(nums) >= 2:
                for i in range(0, len(nums) - 1, 2):
                    nx, ny = nums[i], nums[i + 1]
                    pt = (cur_pos[0] + nx, cur_pos[1] + ny) if relative else (nx, ny)
                    if has_pos and pt != (0.0, 0.0) and pt != cur_pos:
                        doc.travels.append(PltTravel(start=cur_pos, end=pt))
                    cur_pos = pt
                    has_pos = True
        elif cmd == "PD":
            pen_down = True
            if len(nums) >= 2:
                _apply_hpgl_points(nums, True, relative, doc, current_pen, active_pts_box := [active_pts], pos_box := [cur_pos, has_pos])
                active_pts = active_pts_box[0]
                cur_pos, has_pos = pos_box[0], pos_box[1]
        elif cmd == "IN":
            flush()
            pen_down = False
            relative = False
    flush()


def _apply_hpgl_points(
    nums: list[float],
    pen_down: bool,
    relative: bool,
    doc: PltDocument,
    current_pen: str,
    active_pts_box: list[list[tuple[float, float]]],
    pos_box: list,
) -> None:
    cur_pos: tuple[float, float] = pos_box[0]
    has_pos: bool = pos_box[1]
    active_pts = active_pts_box[0]
    for i in range(0, len(nums) - 1, 2):
        nx, ny = nums[i], nums[i + 1]
        pt = (cur_pos[0] + nx, cur_pos[1] + ny) if relative else (nx, ny)
        if pen_down:
            if not active_pts:
                active_pts = [cur_pos, pt] if has_pos else [pt]
            else:
                active_pts.append(pt)
        else:
            if has_pos and pt != (0.0, 0.0) and pt != cur_pos:
                doc.travels.append(PltTravel(start=cur_pos, end=pt))
        cur_pos = pt
        has_pos = True
    active_pts_box[0] = active_pts
    pos_box[0] = cur_pos
    pos_box[1] = has_pos


# ---------------------------------------------------------------------------
# Native Windows Drag & Drop Hook (pure ctypes, zero third-party packages)
# ---------------------------------------------------------------------------

WM_DROPFILES = 0x0233
WM_COPYDATA = 0x004A
WM_COPYGLOBALDATA = 0x0049
WM_DESTROY = 0x0002
GWLP_WNDPROC = -4
MSGFLT_ALLOW = 1


class Win32DropTarget:
    """Enables native Explorer file drag-and-drop on a Tk window via WM_DROPFILES."""

    def __init__(self, tk_root: tk.Tk, on_drop_callback):
        self.root = tk_root
        self.on_drop = on_drop_callback
        self.hwnd: int = 0
        self._old_wndproc: int = 0
        self._new_wndproc = None
        self._installed = False
        self._queue: queue.SimpleQueue[list[str]] = queue.SimpleQueue()
        self._poll_id: str | None = None

        if sys.platform != "win32":
            return

        self._user32 = ctypes.windll.user32
        self._shell32 = ctypes.windll.shell32
        self._is_64 = ctypes.sizeof(ctypes.c_void_p) == 8

        LONG_PTR = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t
        LRESULT = ctypes.c_ssize_t

        self._WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

        if self._is_64:
            self._set_wnd_long = self._user32.SetWindowLongPtrW
        else:
            self._set_wnd_long = self._user32.SetWindowLongW
        self._set_wnd_long.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
        self._set_wnd_long.restype = LONG_PTR

        self._call_wnd_proc = self._user32.CallWindowProcW
        self._call_wnd_proc.argtypes = [LONG_PTR, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        self._call_wnd_proc.restype = LRESULT

        self._user32.GetParent.argtypes = [wintypes.HWND]
        self._user32.GetParent.restype = wintypes.HWND

        self._shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        self._shell32.DragAcceptFiles.restype = None

        self._shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        self._shell32.DragQueryFileW.restype = wintypes.UINT

        self._shell32.DragFinish.argtypes = [wintypes.HANDLE]
        self._shell32.DragFinish.restype = None

    def install(self) -> bool:
        if sys.platform != "win32" or self._installed:
            return self._installed
        try:
            self.root.update_idletasks()
            inner = int(self.root.winfo_id())
            parent = int(self._user32.GetParent(inner))
            self.hwnd = parent if parent else inner
            if not self.hwnd:
                return False

            # Allow Explorer drops even if elevation levels differ (UIPI)
            try:
                fn = self._user32.ChangeWindowMessageFilterEx
                fn.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
                fn.restype = wintypes.BOOL
                for msg in (WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA):
                    fn(self.hwnd, msg, MSGFLT_ALLOW, None)
            except Exception:
                pass

            self._shell32.DragAcceptFiles(self.hwnd, True)

            def _wndproc(hwnd, msg, wparam, lparam):
                # IMPORTANT: Never call any Tkinter/Tcl APIs inside a Win32 WNDPROC
                # callback — Tk's mainloop holds the Tcl event loop with the GIL
                # released, and re-entering _tkinter here aborts Python.
                try:
                    if msg == WM_DROPFILES:
                        paths = self._extract_drop_paths(wparam)
                        if paths:
                            self._queue.put(paths)
                        return 0
                    if msg == WM_DESTROY:
                        self.uninstall()
                except Exception:
                    pass
                return self._call_wnd_proc(self._old_wndproc, hwnd, msg, wparam, lparam)

            self._new_wndproc = self._WNDPROC(_wndproc)
            ptr = ctypes.cast(self._new_wndproc, ctypes.c_void_p).value
            self._old_wndproc = int(self._set_wnd_long(self.hwnd, GWLP_WNDPROC, ptr))
            self._installed = self._old_wndproc != 0
            if self._installed:
                self._schedule_poll()
            return self._installed
        except Exception:
            return False

    def _schedule_poll(self) -> None:
        if not self._installed:
            return
        try:
            self._poll_id = self.root.after(60, self._poll_queue)
        except tk.TclError:
            self._poll_id = None

    def _poll_queue(self) -> None:
        self._poll_id = None
        while True:
            try:
                paths = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                self.on_drop(paths)
            except Exception:
                pass
        if self._installed:
            self._schedule_poll()

    def _extract_drop_paths(self, hdrop_val: int) -> list[str]:
        hdrop = wintypes.HANDLE(hdrop_val)
        paths: list[str] = []
        try:
            count = self._shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
            for i in range(count):
                length = self._shell32.DragQueryFileW(hdrop, i, None, 0)
                buf = ctypes.create_unicode_buffer(length + 1)
                self._shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                if buf.value:
                    paths.append(buf.value)
        finally:
            self._shell32.DragFinish(hdrop)
        return paths

    def uninstall(self) -> None:
        if self._installed and self.hwnd and self._old_wndproc:
            try:
                self._set_wnd_long(self.hwnd, GWLP_WNDPROC, self._old_wndproc)
            except Exception:
                pass
            self._installed = False


# ---------------------------------------------------------------------------
# Interactive PLT Vector Preview Widget
# ---------------------------------------------------------------------------

class PltPreviewCanvas(tk.Frame):
    """Zoomable, pannable CAD-style preview canvas for HY370 & HPGL .plt files."""

    def __init__(self, master, **kwargs):
        super().__init__(master, bg="#18181f", **kwargs)
        self.doc: PltDocument | None = None
        self.show_travel = tk.BooleanVar(value=False)
        self.show_marks = tk.BooleanVar(value=True)
        self.rotate_feed = tk.BooleanVar(value=False)  # False = Sheet Portrait, True = Feed Landscape

        # View transform: screen = offset + world_mm * scale
        self.scale: float = 1.0
        self.offset_x: float = 0.0
        self.offset_y: float = 0.0
        self._drag_last: tuple[int, int] | None = None
        self._world_bounds: tuple[float, float, float, float] = (0.0, 0.0, 210.0, 297.0)
        self._canvas_has_fit = False

        self._build_ui()

    def _build_ui(self):
        # Preview toolbar
        bar = tk.Frame(self, bg="#20202a")
        bar.pack(fill="x", padx=0, pady=0)

        tk.Label(bar, text="PLT Preview", fg="#e4e4ec", bg="#20202a",
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(10, 8), pady=5)

        self.legend_frame = tk.Frame(bar, bg="#20202a")
        self.legend_frame.pack(side="left", padx=4)

        btn_style = dict(bg="#2d2d3b", fg="#e4e4ec", activebackground="#3c3c4f",
                         activeforeground="#fff", relief="flat", padx=7, pady=2,
                         font=("Segoe UI", 8), cursor="hand2")
        chk_style = dict(bg="#20202a", fg="#c6c6d4", selectcolor="#2d2d3b",
                         activebackground="#20202a", activeforeground="#fff",
                         font=("Segoe UI", 8), cursor="hand2")

        tk.Button(bar, text="Fit", command=self.fit_view, **btn_style).pack(side="right", padx=(3, 8), pady=4)
        tk.Checkbutton(bar, text="Feed 90°", variable=self.rotate_feed,
                       command=self._on_orient_change, **chk_style).pack(side="right", padx=3)
        tk.Checkbutton(bar, text="Marks", variable=self.show_marks,
                       command=self.redraw, **chk_style).pack(side="right", padx=3)
        tk.Checkbutton(bar, text="Travel", variable=self.show_travel,
                       command=self.redraw, **chk_style).pack(side="right", padx=3)

        # Canvas
        self.canvas = tk.Canvas(self, bg="#14141a", highlightthickness=0, cursor="fleur")
        self.canvas.pack(fill="both", expand=True)

        # Info bar under canvas
        info = tk.Frame(self, bg="#20202a")
        info.pack(fill="x")
        self.stats_lbl = tk.Label(info, text="Drop or select a .plt file to preview",
                                  fg="#9e9eb0", bg="#20202a", font=("Consolas", 8), anchor="w")
        self.stats_lbl.pack(side="left", fill="x", expand=True, padx=10, pady=4)
        self.coord_lbl = tk.Label(info, text="", fg="#7dd3fc", bg="#20202a",
                                  font=("Consolas", 8), anchor="e")
        self.coord_lbl.pack(side="right", padx=10, pady=4)

        # Bindings for zoom / pan / resize / cursor coords
        self.canvas.bind("<Configure>", self._on_configure)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<ButtonPress-1>", self._on_pan_start)
        self.canvas.bind("<B1-Motion>", self._on_pan_move)
        self.canvas.bind("<ButtonRelease-1>", self._on_pan_end)
        self.canvas.bind("<Double-Button-1>", lambda _e: self.fit_view())
        self.canvas.bind("<Motion>", self._on_motion)

    def _on_configure(self, _event=None):
        if not self._canvas_has_fit:
            self.fit_view()
        else:
            self.redraw()

    def _on_orient_change(self):
        self._compute_world_bounds()
        self.fit_view()

    def set_document(self, doc: PltDocument | None, error_msg: str | None = None):
        self.doc = doc
        self._rebuild_legend()
        if error_msg:
            self.stats_lbl.config(text=f"Preview error: {error_msg}", fg="#f87171")
            self.canvas.delete("all")
            self._draw_placeholder(f"Could not preview file:\n{error_msg}")
            return
        if doc is None:
            self.stats_lbl.config(text="Drop or select a .plt file to preview", fg="#9e9eb0")
            self.canvas.delete("all")
            self._draw_placeholder("Drop .plt files anywhere on this window\nor select one from the list")
            return

        self._compute_world_bounds()
        self._update_stats()
        self.fit_view()

    def _pen_color(self, pen: str) -> tuple[str, str, tuple[int, ...] | None]:
        if pen in PEN_STYLES:
            return PEN_STYLES[pen]
        idx = abs(hash(pen)) % len(FALLBACK_COLORS)
        return (pen, FALLBACK_COLORS[idx], None)

    def _rebuild_legend(self):
        for w in self.legend_frame.winfo_children():
            w.destroy()
        if not self.doc:
            return
        for pen in self.doc.pens_used:
            label, color, dash = self._pen_color(pen)
            sym = "┄" if dash else "━"
            tk.Label(self.legend_frame, text=f"{sym} {label}", fg=color, bg="#20202a",
                     font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 8))

    def _to_world_mm(self, u: float, v: float) -> tuple[float, float]:
        doc = self.doc
        if not doc:
            return (u / UPM, v / UPM)
        if doc.dialect == "HY370":
            cx = doc.mark_inset_v / UPM
            cy = doc.mark_inset_u / UPM
            if self.rotate_feed.get():
                # Feed landscape: X = feed length (u), Y = carriage width (v)
                return (u / UPM + cy, v / UPM + cx)
            # Sheet portrait: X = sheet width (v), Y = sheet length (u)
            return (v / UPM + cx, u / UPM + cy)
        # Standard HPGL: X = u, Y = -v (flip Y-up to screen Y-down)
        if self.rotate_feed.get():
            return (v / UPM, u / UPM)
        return (u / UPM, -v / UPM)

    def _sheet_rect_mm(self) -> tuple[float, float, float, float] | None:
        doc = self.doc
        if not doc or not doc.has_sheet_header:
            return None
        if doc.page_u is not None and doc.page_v is not None:
            pu = doc.page_u / UPM
            pv = doc.page_v / UPM
            if self.rotate_feed.get():
                return (0.0, 0.0, pu, pv)
            return (0.0, 0.0, pv, pu)
        if doc.frame_u is not None and doc.frame_v is not None:
            fu = doc.frame_u / UPM
            fv = doc.frame_v / UPM
            if self.rotate_feed.get():
                return (0.0, 0.0, fu, fv)
            return (0.0, 0.0, fv, fu)
        return None

    def _compute_world_bounds(self):
        doc = self.doc
        if not doc:
            self._world_bounds = (0.0, 0.0, 210.0, 297.0)
            return
        xs: list[float] = []
        ys: list[float] = []
        sheet = self._sheet_rect_mm()
        if sheet:
            xs.extend([sheet[0], sheet[2]])
            ys.extend([sheet[1], sheet[3]])
        if doc.strokes:
            u0, v0, u1, v1 = doc.raw_bbox
            for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1)):
                wx, wy = self._to_world_mm(u, v)
                xs.append(wx)
                ys.append(wy)
        if not xs:
            self._world_bounds = (0.0, 0.0, 210.0, 297.0)
            return
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        if max_x - min_x < 1.0:
            max_x = min_x + 10.0
        if max_y - min_y < 1.0:
            max_y = min_y + 10.0
        self._world_bounds = (min_x, min_y, max_x, max_y)

    def _update_stats(self):
        doc = self.doc
        if not doc:
            return
        parts: list[str] = [doc.dialect]
        if doc.page_u is not None and doc.page_v is not None:
            parts.append(f"Sheet {doc.page_v / UPM:.1f}×{doc.page_u / UPM:.1f} mm")
        elif doc.frame_u is not None and doc.frame_v is not None:
            parts.append(f"Frame {doc.frame_v / UPM:.1f}×{doc.frame_u / UPM:.1f} mm")
        else:
            x0, y0, x1, y1 = self._world_bounds
            parts.append(f"Span {x1 - x0:.1f}×{y1 - y0:.1f} mm")

        parts.append(f"{len(doc.strokes)} paths")
        if doc.estimated_passes > 1:
            parts.append(f"{doc.estimated_passes}× passes")

        total_m = sum(doc.pen_lengths_mm.values()) / 1000.0
        parts.append(f"Len {total_m:.2f} m")
        parts.append(f"{doc.file_bytes:,} B")
        self.stats_lbl.config(text="  |  ".join(parts), fg="#c8c8d8")

    def fit_view(self):
        w = max(10, self.canvas.winfo_width())
        h = max(10, self.canvas.winfo_height())
        if w <= 20 or h <= 20:
            self._canvas_has_fit = False
            return
        min_x, min_y, max_x, max_y = self._world_bounds
        pad = 26
        world_w = max(1e-3, max_x - min_x)
        world_h = max(1e-3, max_y - min_y)
        self.scale = min((w - 2 * pad) / world_w, (h - 2 * pad) / world_h)
        cx_w = 0.5 * (min_x + max_x)
        cy_w = 0.5 * (min_y + max_y)
        self.offset_x = w * 0.5 - cx_w * self.scale
        self.offset_y = h * 0.5 - cy_w * self.scale
        self._canvas_has_fit = True
        self.redraw()

    def _w2s(self, wx: float, wy: float) -> tuple[float, float]:
        return (self.offset_x + wx * self.scale, self.offset_y + wy * self.scale)

    def _s2w(self, sx: float, sy: float) -> tuple[float, float]:
        if self.scale <= 1e-9:
            return (0.0, 0.0)
        return ((sx - self.offset_x) / self.scale, (sy - self.offset_y) / self.scale)

    def _draw_placeholder(self, msg: str):
        w = max(200, self.canvas.winfo_width())
        h = max(150, self.canvas.winfo_height())
        self.canvas.create_rectangle(24, 24, w - 24, h - 24, outline="#38384a", dash=(6, 6), width=2)
        self.canvas.create_text(w / 2, h / 2, text=msg, fill="#7e7e94",
                                font=("Segoe UI", 10), justify="center")

    def redraw(self):
        c = self.canvas
        c.delete("all")
        doc = self.doc
        if doc is None:
            self._draw_placeholder("Drop .plt files anywhere on this window\nor select one from the list")
            return

        # 1. Paper sheet background
        sheet = self._sheet_rect_mm()
        if sheet:
            sx0, sy0 = self._w2s(sheet[0], sheet[1])
            sx1, sy1 = self._w2s(sheet[2], sheet[3])
            # Subtle drop shadow
            c.create_rectangle(sx0 + 4, sy0 + 4, sx1 + 4, sy1 + 4, fill="#0b0b10", outline="")
            c.create_rectangle(sx0, sy0, sx1, sy1, fill="#f7f7f2", outline="#9ca3af", width=1.5)
            # Sheet dimension label below sheet (leaves top free for HY370 feed arrow)
            dim_text = f"{sheet[2] - sheet[0]:.1f} × {sheet[3] - sheet[1]:.1f} mm"
            c.create_text((sx0 + sx1) / 2, sy1 + 12, text=dim_text, fill="#9ca3af",
                          font=("Consolas", 8))

            # HY370 leading feed-edge arrow & banner (U = 0 enters rollers first)
            if doc.dialect == "HY370" and doc.has_sheet_header:
                if self.rotate_feed.get():
                    # Feed landscape: U = 0 is LEFT edge (sx0)
                    cy_s = (sy0 + sy1) / 2
                    ax0, ay0 = self._w2s(3.0, (sheet[1] + sheet[3]) / 2)
                    ax1, ay1 = self._w2s(6.8, (sheet[1] + sheet[3]) / 2 - 2.6)
                    ax2, ay2 = self._w2s(6.8, (sheet[1] + sheet[3]) / 2 - 0.8)
                    ax3, ay3 = self._w2s(11.0, (sheet[1] + sheet[3]) / 2 - 0.8)
                    ax4, ay4 = self._w2s(11.0, (sheet[1] + sheet[3]) / 2 + 0.8)
                    ax5, ay5 = self._w2s(6.8, (sheet[1] + sheet[3]) / 2 + 0.8)
                    ax6, ay6 = self._w2s(6.8, (sheet[1] + sheet[3]) / 2 + 2.6)
                    c.create_polygon(ax0, ay0, ax1, ay1, ax2, ay2, ax3, ay3, ax4, ay4, ax5, ay5, ax6, ay6,
                                     fill="#ea580c", outline="")
                    c.create_text(sx0 - 10, cy_s, text="◀ FEED\nFIRST", fill="#fb923c",
                                  font=("Segoe UI", 8, "bold"), anchor="e", justify="right")
                else:
                    # Sheet portrait: U = 0 is TOP edge (sy0)
                    cx_mm = (sheet[0] + sheet[2]) / 2
                    pts_mm = [
                        (cx_mm, 3.0),
                        (cx_mm + 2.6, 6.8),
                        (cx_mm + 0.8, 6.8),
                        (cx_mm + 0.8, 11.0),
                        (cx_mm - 0.8, 11.0),
                        (cx_mm - 0.8, 6.8),
                        (cx_mm - 2.6, 6.8),
                    ]
                    poly = [coord for px_m, py_m in pts_mm for coord in self._w2s(px_m, py_m)]
                    c.create_polygon(*poly, fill="#ea580c", outline="")
                    c.create_text((sx0 + sx1) / 2, sy0 - 11, text="▲ FEED THIS EDGE FIRST (HY370 U=0) ▲",
                                  fill="#fb923c", font=("Segoe UI", 8, "bold"))
        else:
            x0, y0, x1, y1 = self._world_bounds
            pad_mm = max(x1 - x0, y1 - y0) * 0.05
            sx0, sy0 = self._w2s(x0 - pad_mm, y0 - pad_mm)
            sx1, sy1 = self._w2s(x1 + pad_mm, y1 + pad_mm)
            c.create_rectangle(sx0, sy0, sx1, sy1, fill="#f7f7f2", outline="#525268", width=1)

        # 2. Mark-to-mark frame + 4 corner registration marks (HY370)
        if doc.has_sheet_header and doc.page_u is not None and doc.page_v is not None and self.show_marks.get():
            cu_mm = doc.mark_inset_u / UPM
            cv_mm = doc.mark_inset_v / UPM
            pu_mm = doc.page_u / UPM
            pv_mm = doc.page_v / UPM
            if self.rotate_feed.get():
                m_pts = [
                    (cu_mm, cv_mm),
                    (pu_mm - cu_mm, cv_mm),
                    (pu_mm - cu_mm, pv_mm - cv_mm),
                    (cu_mm, pv_mm - cv_mm),
                ]
            else:
                m_pts = [
                    (cv_mm, cu_mm),
                    (pv_mm - cv_mm, cu_mm),
                    (pv_mm - cv_mm, pu_mm - cu_mm),
                    (cv_mm, pu_mm - cu_mm),
                ]
            fx0, fy0 = self._w2s(m_pts[0][0], m_pts[0][1])
            fx1, fy1 = self._w2s(m_pts[2][0], m_pts[2][1])
            c.create_rectangle(fx0, fy0, fx1, fy1, outline="#d1d5db", dash=(4, 4), width=1)

            r_px = max(3.5, 2.5 * self.scale)
            for mx, my in m_pts:
                smx, smy = self._w2s(mx, my)
                c.create_oval(smx - r_px, smy - r_px, smx + r_px, smy + r_px, fill="#111827", outline="")
                c.create_oval(smx - 1.2, smy - 1.2, smx + 1.2, smy + 1.2, fill="#ffffff", outline="")

        # 3. Optional pen-up travel moves
        if self.show_travel.get() and doc.travels:
            for tr in doc.travels:
                wx0, wy0 = self._to_world_mm(tr.start[0], tr.start[1])
                wx1, wy1 = self._to_world_mm(tr.end[0], tr.end[1])
                sx0, sy0 = self._w2s(wx0, wy0)
                sx1, sy1 = self._w2s(wx1, wy1)
                c.create_line(sx0, sy0, sx1, sy1, fill="#d97706", dash=(2, 4), width=1)

        # 4. Tool strokes (deduplicate identical consecutive passes visually so lines stay crisp)
        prev_sig = None
        for st in doc.strokes:
            sig = (st.pen, len(st.points), st.points[0], st.points[-1])
            if sig == prev_sig:
                continue
            prev_sig = sig
            _, color, dash = self._pen_color(st.pen)
            flat: list[float] = []
            for u, v in st.points:
                wx, wy = self._to_world_mm(u, v)
                sx, sy = self._w2s(wx, wy)
                flat.append(sx)
                flat.append(sy)
            if len(flat) >= 4:
                kwargs = {"fill": color, "width": 1.6, "joinstyle": tk.ROUND, "capstyle": tk.ROUND}
                if dash:
                    kwargs["dash"] = dash
                c.create_line(*flat, **kwargs)

        # 5. Origin indicator (0,0 of plotter mark frame)
        if doc.has_sheet_header:
            ox, oy = self._to_world_mm(0.0, 0.0)
            sox, soy = self._w2s(ox, oy)
            c.create_line(sox - 6, soy, sox + 6, soy, fill="#ef4444", width=1.2)
            c.create_line(sox, soy - 6, sox, soy + 6, fill="#ef4444", width=1.2)
            c.create_text(sox + 8, soy + 8, text="0,0", fill="#ef4444",
                          font=("Consolas", 7, "bold"), anchor="nw")

    def _on_wheel(self, event):
        factor = 1.15 if event.delta > 0 else (1.0 / 1.15)
        new_scale = max(0.2, min(80.0, self.scale * factor))
        ratio = new_scale / self.scale
        self.offset_x = event.x - (event.x - self.offset_x) * ratio
        self.offset_y = event.y - (event.y - self.offset_y) * ratio
        self.scale = new_scale
        self.redraw()

    def _on_pan_start(self, event):
        self._drag_last = (event.x, event.y)

    def _on_pan_move(self, event):
        if self._drag_last is None:
            return
        dx = event.x - self._drag_last[0]
        dy = event.y - self._drag_last[1]
        self._drag_last = (event.x, event.y)
        self.offset_x += dx
        self.offset_y += dy
        self.redraw()

    def _on_pan_end(self, _event):
        self._drag_last = None

    def _on_motion(self, event):
        if self.doc is None:
            self.coord_lbl.config(text="")
            return
        wx, wy = self._s2w(event.x, event.y)
        self.coord_lbl.config(text=f"X {wx:6.1f} mm  Y {wy:6.1f} mm")


# ---------------------------------------------------------------------------
# Main Standalone Application
# ---------------------------------------------------------------------------

class HY370SenderApp(tk.Tk):
    def __init__(self, initial_files: list[str] | None = None):
        super().__init__()
        self.cfg = self._load_config()

        self.title(f"{APP_NAME} v{APP_VERSION}")
        self.geometry(self.cfg.get("geometry", "980x620"))
        self.minsize(740, 460)
        self.configure(bg="#18181f")

        self.watch_folder: str = self.cfg.get("watch_folder") or _default_watch_folder()
        self.pinned_files: list[str] = [p for p in self.cfg.get("pinned_files", []) if os.path.isfile(p)]
        self.files: list[str] = []
        self._doc_cache: dict[tuple[str, int, int], PltDocument] = {}

        self.always_on_top = tk.BooleanVar(value=bool(self.cfg.get("always_on_top", False)))
        self.host_var = tk.StringVar(value=self.cfg.get("host", DEFAULT_HOST))
        self.port_var = tk.StringVar(value=str(self.cfg.get("port", DEFAULT_PORT)))
        self.attributes("-topmost", self.always_on_top.get())

        self._build_ui()

        # Restore preview toggles
        self.preview.show_travel.set(bool(self.cfg.get("show_travel", False)))
        self.preview.show_marks.set(bool(self.cfg.get("show_marks", True)))
        self.preview.rotate_feed.set(bool(self.cfg.get("rotate_feed", False)))

        # Install native Windows drag-and-drop hook
        self._drop_target = Win32DropTarget(self, self._on_files_dropped)
        dnd_ok = self._drop_target.install()
        if dnd_ok:
            self.drop_hint.config(text="⬇  Drag & drop .plt files or folders anywhere on this window")
        else:
            self.drop_hint.config(text="Use Browse .plt… or Folder… to load plotter files")

        # Handle CLI file arguments (e.g., dragged onto .bat/.exe)
        if initial_files:
            self._add_external_paths(initial_files, select_first=True)
        else:
            self.refresh_files()

        self.check_connection()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- Config persistence ----

    def _load_config(self) -> dict:
        p = _config_path()
        try:
            if p.is_file():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _save_config(self) -> None:
        data = {
            "host": self.host_var.get().strip() or DEFAULT_HOST,
            "port": self.port_var.get().strip() or str(DEFAULT_PORT),
            "watch_folder": self.watch_folder,
            "always_on_top": bool(self.always_on_top.get()),
            "show_travel": bool(self.preview.show_travel.get()),
            "show_marks": bool(self.preview.show_marks.get()),
            "rotate_feed": bool(self.preview.rotate_feed.get()),
            "geometry": self.geometry(),
            "pinned_files": self.pinned_files[:25],
        }
        try:
            _config_path().write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _on_close(self) -> None:
        self._save_config()
        if hasattr(self, "_drop_target"):
            self._drop_target.uninstall()
        self.destroy()

    # ---- UI Construction ----

    def _build_ui(self):
        # Top connection bar
        top = tk.Frame(self, bg="#20202a")
        top.pack(fill="x", padx=0, pady=0)

        tk.Label(top, text="HY370 IP:", fg="#c8c8d8", bg="#20202a",
                 font=("Segoe UI", 9)).pack(side="left", padx=(12, 4), pady=8)
        tk.Entry(top, textvariable=self.host_var, width=15, bg="#2b2b38", fg="#fff",
                 insertbackground="#fff", relief="flat", font=("Consolas", 9)).pack(side="left", padx=(0, 10), pady=8)

        tk.Label(top, text="Port:", fg="#c8c8d8", bg="#20202a",
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 4), pady=8)
        tk.Entry(top, textvariable=self.port_var, width=6, bg="#2b2b38", fg="#fff",
                 insertbackground="#fff", relief="flat", font=("Consolas", 9)).pack(side="left", padx=(0, 10), pady=8)

        tk.Button(top, text="Test", command=self.check_connection, bg="#2f2f3e", fg="#e4e4ec",
                  activebackground="#3d3d52", activeforeground="#fff", relief="flat",
                  padx=8, pady=2, font=("Segoe UI", 8), cursor="hand2").pack(side="left", pady=8)

        tk.Checkbutton(
            top, text="Always on top", variable=self.always_on_top,
            command=lambda: self.attributes("-topmost", self.always_on_top.get()),
            bg="#20202a", fg="#c8c8d8", selectcolor="#2b2b38",
            activebackground="#20202a", activeforeground="#fff", font=("Segoe UI", 9),
        ).pack(side="right", padx=(6, 12))

        self.status_dot = tk.Label(top, text="● Checking...", fg="#f0ad4e", bg="#20202a",
                                   font=("Segoe UI", 9, "bold"))
        self.status_dot.pack(side="right", padx=8)

        # Split main area: left file queue + send, right preview
        paned = tk.PanedWindow(self, orient="horizontal", bg="#18181f",
                               sashwidth=6, sashrelief="flat", bd=0)
        paned.pack(fill="both", expand=True, padx=10, pady=(8, 6))

        # Left pane
        left = tk.Frame(paned, bg="#18181f")
        paned.add(left, minsize=290, width=350)

        # Drop banner
        self.drop_hint = tk.Label(
            left,
            text="⬇  Drag & drop .plt files or folders anywhere",
            fg="#7dd3fc",
            bg="#1e293b",
            font=("Segoe UI", 8, "bold"),
            pady=7,
            padx=8,
            relief="flat",
        )
        self.drop_hint.pack(fill="x", pady=(0, 6))

        # Action buttons row
        ctrl = tk.Frame(left, bg="#18181f")
        ctrl.pack(fill="x", pady=(0, 6))

        btn_cfg = dict(bg="#2d2d3b", fg="#fff", activebackground="#3c3c4f",
                       activeforeground="#fff", relief="flat", padx=8, pady=4,
                       font=("Segoe UI", 8), cursor="hand2")
        tk.Button(ctrl, text="↻ Refresh", command=self._refresh_all, **btn_cfg).pack(side="left", padx=(0, 5))
        tk.Button(ctrl, text="Browse .plt…", command=self.browse_file, **btn_cfg).pack(side="left", padx=(0, 5))
        tk.Button(ctrl, text="Folder…", command=self.choose_folder, **btn_cfg).pack(side="left", padx=(0, 5))
        tk.Button(ctrl, text="Clear Dropped", command=self.clear_pinned, **btn_cfg).pack(side="right")

        # File listbox
        list_frame = tk.Frame(left, bg="#18181f")
        list_frame.pack(fill="both", expand=True, pady=(0, 6))

        self.listbox = tk.Listbox(
            list_frame,
            bg="#22222c",
            fg="#f0f0f5",
            selectbackground="#2563eb",
            selectforeground="#fff",
            font=("Consolas", 9),
            relief="flat",
            highlightthickness=1,
            highlightbackground="#323244",
            highlightcolor="#3b82f6",
            activestyle="none",
        )
        sb = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.listbox.bind("<<ListboxSelect>>", self._on_select)
        self.listbox.bind("<Delete>", lambda _e: self.remove_selected_pinned())
        self.listbox.bind("<Button-3>", self._on_listbox_right_click)

        # Selected file path readout
        self.selected_lbl = tk.Label(left, text="", fg="#9e9eb0", bg="#18181f",
                                     font=("Consolas", 8), anchor="w", justify="left")
        self.selected_lbl.pack(fill="x", pady=(0, 6))
        self.selected_lbl.bind("<Button-3>", self._on_selected_lbl_right_click)

        # Big Send button
        self.send_btn = tk.Button(
            left,
            text="▶  SEND TO HY370",
            command=self.send_selected,
            bg="#22863a",
            fg="#fff",
            activebackground="#1b6e2f",
            activeforeground="#fff",
            font=("Segoe UI", 11, "bold"),
            relief="flat",
            pady=11,
            cursor="hand2",
        )
        self.send_btn.pack(fill="x")

        # Right pane: PLT Preview
        right = tk.Frame(paned, bg="#18181f")
        paned.add(right, minsize=380)
        self.preview = PltPreviewCanvas(right)
        self.preview.pack(fill="both", expand=True)

        # Footer status bar
        self.footer = tk.Label(self, text=f"Watching: {self.watch_folder}", fg="#8b8b9e",
                               bg="#18181f", font=("Segoe UI", 8), anchor="w")
        self.footer.pack(fill="x", padx=12, pady=(0, 8))

    # ---- File management & Drag-and-Drop ----

    def _refresh_all(self):
        self._doc_cache.clear()
        self.refresh_files()
        self.check_connection()

    def refresh_files(self, preserve_path: str | None = None):
        if preserve_path is None:
            sel = self.listbox.curselection()
            if sel and sel[0] < len(self.files):
                preserve_path = self.files[sel[0]]

        # Keep existing pinned/dropped files first
        self.pinned_files = [p for p in self.pinned_files if os.path.isfile(p)]
        pinned_set = {os.path.normcase(os.path.abspath(p)) for p in self.pinned_files}

        watched: list[tuple[float, str]] = []
        if self.watch_folder and os.path.isdir(self.watch_folder):
            for root, _, names in os.walk(self.watch_folder):
                for n in names:
                    if n.lower().endswith(".plt"):
                        p = os.path.join(root, n)
                        if os.path.normcase(os.path.abspath(p)) not in pinned_set:
                            try:
                                watched.append((os.path.getmtime(p), p))
                            except OSError:
                                pass
        watched.sort(reverse=True)

        self.files = list(self.pinned_files) + [p for _, p in watched]
        self.listbox.delete(0, tk.END)
        for p in self.files:
            is_pinned = os.path.normcase(os.path.abspath(p)) in pinned_set
            try:
                size = os.path.getsize(p)
            except OSError:
                size = 0
            size_txt = f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"
            if is_pinned:
                label = f"★ {os.path.basename(p)}  ({size_txt})"
            else:
                try:
                    rel = os.path.relpath(p, self.watch_folder)
                except ValueError:
                    rel = os.path.basename(p)
                label = f"{rel}  ({size_txt})"
            self.listbox.insert(tk.END, label)

        self.footer.config(text=f"Watching: {self.watch_folder}  ({len(self.files)} .plt files)", fg="#8b8b9e")

        if self.files:
            target_idx = 0
            if preserve_path:
                norm_target = os.path.normcase(os.path.abspath(preserve_path))
                for i, p in enumerate(self.files):
                    if os.path.normcase(os.path.abspath(p)) == norm_target:
                        target_idx = i
                        break
            self.listbox.selection_clear(0, tk.END)
            self.listbox.selection_set(target_idx)
            self.listbox.see(target_idx)
            self._load_preview_for(self.files[target_idx])
        else:
            self.selected_lbl.config(text="")
            self.preview.set_document(None)

    def _on_files_dropped(self, raw_paths: list[str]):
        self._add_external_paths(raw_paths, select_first=True)
        # Brief visual highlight on drop banner
        self.drop_hint.config(bg="#14532d", fg="#86efac")
        self.after(900, lambda: self.drop_hint.config(bg="#1e293b", fg="#7dd3fc"))

    def _add_external_paths(self, raw_paths: list[str], select_first: bool = True):
        plt_paths: list[str] = []
        ignored = 0
        for rp in raw_paths:
            if os.path.isdir(rp):
                found_in_dir = []
                for root, _, names in os.walk(rp):
                    for n in names:
                        if n.lower().endswith(".plt"):
                            p = os.path.join(root, n)
                            found_in_dir.append((os.path.getmtime(p), p))
                found_in_dir.sort(reverse=True)
                plt_paths.extend(p for _, p in found_in_dir)
            elif os.path.isfile(rp) and rp.lower().endswith(".plt"):
                plt_paths.append(os.path.abspath(rp))
            else:
                ignored += 1

        if not plt_paths:
            if ignored:
                self.footer.config(text="Dropped item(s) had no .plt files.", fg="#f0ad4e")
            return

        # Prepend newly dropped files in order, deduplicating
        existing_norm = {os.path.normcase(os.path.abspath(p)): p for p in self.pinned_files}
        for p in reversed(plt_paths):
            norm = os.path.normcase(os.path.abspath(p))
            if norm in existing_norm:
                self.pinned_files = [x for x in self.pinned_files if os.path.normcase(os.path.abspath(x)) != norm]
            self.pinned_files.insert(0, os.path.abspath(p))
            existing_norm[norm] = os.path.abspath(p)

        self._save_config()
        self.refresh_files(preserve_path=plt_paths[0] if select_first else None)
        msg = f"Loaded {len(plt_paths)} .plt file(s)"
        if ignored:
            msg += f" (ignored {ignored} non-.plt item(s))"
        self.footer.config(text=msg, fg="#5cb85c")

    def browse_file(self):
        paths = filedialog.askopenfilenames(
            title="Select HY370 .plt file(s)",
            initialdir=self.watch_folder if os.path.isdir(self.watch_folder) else str(Path.home()),
            filetypes=[("Plotter PLT files", "*.plt"), ("All files", "*.*")],
        )
        if paths:
            self._add_external_paths(list(paths), select_first=True)

    def choose_folder(self):
        folder = filedialog.askdirectory(
            title="Choose folder to watch for .plt files",
            initialdir=self.watch_folder if os.path.isdir(self.watch_folder) else str(Path.home()),
        )
        if folder:
            self.watch_folder = folder
            self._save_config()
            self.refresh_files()

    def clear_pinned(self):
        if not self.pinned_files:
            return
        self.pinned_files.clear()
        self._save_config()
        self.refresh_files()

    def remove_selected_pinned(self):
        sel = self.listbox.curselection()
        if not sel:
            return
        p = self.files[sel[0]]
        norm = os.path.normcase(os.path.abspath(p))
        before = len(self.pinned_files)
        self.pinned_files = [x for x in self.pinned_files if os.path.normcase(os.path.abspath(x)) != norm]
        if len(self.pinned_files) != before:
            self._save_config()
            self.refresh_files()

    def _is_pinned(self, path: str) -> bool:
        norm = os.path.normcase(os.path.abspath(path))
        return any(os.path.normcase(os.path.abspath(p)) == norm for p in self.pinned_files)

    def _on_listbox_right_click(self, event) -> None:
        if not self.files or self.listbox.size() == 0:
            return
        idx = self.listbox.nearest(event.y)
        bbox = self.listbox.bbox(idx)
        if not bbox or event.y < bbox[1] or event.y > bbox[1] + bbox[3]:
            return
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(idx)
        self.listbox.activate(idx)
        self._on_select()
        self._show_file_context_menu(self.files[idx], event.x_root, event.y_root)

    def _on_selected_lbl_right_click(self, event) -> None:
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self.files):
            return
        self._show_file_context_menu(self.files[sel[0]], event.x_root, event.y_root)

    def _show_file_context_menu(self, path: str, x_root: int, y_root: int) -> None:
        menu = tk.Menu(
            self,
            tearoff=0,
            bg="#262632",
            fg="#f0f0f5",
            activebackground="#2563eb",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9),
        )
        menu.add_command(label="Open Folder Location", command=lambda p=path: self.open_folder_location(p))
        menu.add_command(label="Copy Full Path", command=lambda p=path: self.copy_file_path(p))
        menu.add_separator()
        menu.add_command(label="Send to HY370", command=self.send_selected)
        if self._is_pinned(path):
            menu.add_separator()
            menu.add_command(label="Remove from Dropped List", command=self.remove_selected_pinned)
        try:
            menu.tk_popup(x_root, y_root)
        finally:
            menu.grab_release()

    def open_folder_location(self, path: str) -> None:
        norm = os.path.normpath(os.path.abspath(path))
        if os.path.isfile(norm):
            try:
                if os.name == "nt":
                    subprocess.Popen(["explorer", "/select,", norm])
                else:
                    os.startfile(os.path.dirname(norm))  # type: ignore[attr-defined]
                self.footer.config(text=f"Opened folder: {os.path.dirname(norm)}", fg="#7dd3fc")
            except Exception as exc:
                messagebox.showerror("Open Folder Error", f"Could not open Explorer:\n{exc}")
            return

        parent = os.path.dirname(norm)
        if os.path.isdir(parent):
            try:
                if os.name == "nt":
                    subprocess.Popen(["explorer", parent])
                else:
                    os.startfile(parent)  # type: ignore[attr-defined]
                self.footer.config(text=f"File missing; opened parent folder: {parent}", fg="#fbbf24")
            except Exception as exc:
                messagebox.showerror("Open Folder Error", f"Could not open folder:\n{exc}")
        else:
            messagebox.showwarning("Folder Not Found", f"Neither file nor folder exists:\n{norm}")

    def copy_file_path(self, path: str) -> None:
        norm = os.path.normpath(os.path.abspath(path))
        self.clipboard_clear()
        self.clipboard_append(norm)
        self.update_idletasks()
        self.footer.config(text=f"Copied path: {norm}", fg="#7dd3fc")

    def _on_select(self, _event=None):
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self.files):
            return
        self._load_preview_for(self.files[sel[0]])

    def _load_preview_for(self, path: str):
        self.selected_lbl.config(text=path)
        try:
            st = os.stat(path)
            key = (path, st.st_mtime_ns, st.st_size)
            doc = self._doc_cache.get(key)
            if doc is None:
                doc = parse_plt_file(path)
                self._doc_cache[key] = doc
            self.preview.set_document(doc)
        except Exception as exc:
            self.preview.set_document(None, error_msg=str(exc))

    # ---- Network & Plotter Streaming ----

    def check_connection(self):
        host = self.host_var.get().strip()
        try:
            port = int(self.port_var.get().strip())
        except ValueError:
            self.status_dot.config(text="● Bad Port", fg="#f87171")
            return
        self.status_dot.config(text="● Checking...", fg="#fbbf24")

        def _probe():
            ok = False
            try:
                with socket.create_connection((host, port), timeout=1.5):
                    ok = True
            except OSError:
                ok = False
            self.after(0, lambda: self.status_dot.config(
                text="● Online" if ok else "● Offline",
                fg="#4ade80" if ok else "#f87171",
            ))

        threading.Thread(target=_probe, daemon=True).start()

    def send_selected(self):
        sel = self.listbox.curselection()
        if not sel or sel[0] >= len(self.files):
            messagebox.showwarning("No file selected", "Drop or select a .plt file first.")
            return
        path = self.files[sel[0]]
        if not os.path.isfile(path):
            messagebox.showerror("File not found", f"File no longer exists:\n{path}")
            self.refresh_files()
            return

        host = self.host_var.get().strip()
        try:
            port = int(self.port_var.get().strip())
        except ValueError:
            messagebox.showerror("Invalid Port", "Port must be a number (default 8080).")
            return

        size = os.path.getsize(path)
        summary = ""
        if self.preview.doc and os.path.abspath(self.preview.doc.path) == os.path.abspath(path):
            d = self.preview.doc
            summary = f"\nPaths: {len(d.strokes)} ({', '.join(d.pens_used) or 'none'})"
        if not messagebox.askyesno(
            "Confirm Send to HY370",
            f"Send this file to the plotter?\n\nFile: {os.path.basename(path)}\nSize: {size:,} bytes{summary}\nTarget: {host}:{port}",
        ):
            return

        self._save_config()
        self.send_btn.config(state="disabled", text="Sending...")
        self.footer.config(text=f"Sending {os.path.basename(path)} to {host}:{port}...", fg="#fbbf24")

        def _worker():
            try:
                with open(path, "rb") as f:
                    data = f.read()
                with socket.create_connection((host, port), timeout=10) as s:
                    s.sendall(data)
                ts = time.strftime("%H:%M:%S")
                self.after(0, lambda: self._on_sent(
                    True, f"Sent {len(data):,} bytes at {ts}: {os.path.basename(path)}"
                ))
            except Exception as exc:
                self.after(0, lambda err=str(exc): self._on_sent(False, f"Send failed: {err}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_sent(self, ok: bool, msg: str):
        self.send_btn.config(state="normal", text="▶  SEND TO HY370")
        self.footer.config(text=msg, fg="#4ade80" if ok else "#f87171")
        if not ok:
            messagebox.showerror("HY370 Send Error", msg)


def main():
    cli_files = [a for a in sys.argv[1:] if os.path.exists(a)]
    app = HY370SenderApp(initial_files=cli_files)
    app.mainloop()


if __name__ == "__main__":
    main()
