#!/usr/bin/env python3
"""LOCK IN — Cross-platform desktop widget + floating HUD + Rival Sync (Win/Mac/Linux).

Zero external dependencies: pure Python 3 stdlib (tkinter, sqlite3, urllib).
Rules: 4h/day hard cap, 3h daily target, 1h minimum for first green square.
Ritual: Open GateTech PYQs -> 15m Recall -> 5m Break (not counted) -> Lectures.
"""
from __future__ import annotations
import math
import os
import platform
import sys
import time
import webbrowser
from datetime import date, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from study_core import Ledger, CAP, shade
from study_coach import Coach, KINDS, REASONS, RECALL_LABELS, SOLVE_LABELS, BREAK_MINUTES
from study_sync import (
    RivalSync, build_payload, generate_room_code, make_member_id,
    is_live, format_seen, syllabus_diff_summary, DEFAULT_SYNC_URL,
)

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"

BG = "#0c1512"
CARD = "#13211c"
CARD_EDGE = "#263d34"
BTN = "#1f332c"
BTN_HOVER = "#2a453b"
GREEN = "#73e4a2"
GREEN_DARK = "#10251a"
AMBER = "#f0b86e"
WHITE = "#eef5f1"
MUTED = "#95aca0"
HEAT_COLORS = ["#22312b", "#1a5c3b", "#268a56", "#42c27a", "#88efac"]

SHORT_SUBJ = {
    "Engineering Mathematics": "Engg Math",
    "Discrete Mathematics": "Discrete Math",
    "Programming & Data Structures": "Prog & DS",
    "Computer Organization": "COA",
    "Operating Systems": "OS",
    "Computer Networks": "CN",
    "Theory of Computation": "TOC",
    "Compiler Design": "Compiler",
    "General Aptitude": "Aptitude",
    "Mixed PYQs / Mock Test": "PYQs / Mock",
}


def short_subj(name: str) -> str:
    return SHORT_SUBJ.get(name, name or "")


def split_topic(topic: str) -> tuple[str, str]:
    if not topic:
        return "", ""
    parts = [p.strip() for p in topic.split(" / ") if p.strip()]
    if len(parts) <= 1:
        return (parts[0] if parts else ""), ""
    return parts[-1], " / ".join(parts[:-1])


def fmt_clock(secs: float, countdown: bool = False) -> str:
    s = max(0, int(secs))
    h, m, r = s // 3600, (s // 60) % 60, s % 60
    if countdown and h == 0:
        return f"{m:02}:{r:02}"
    return f"{h:02}:{m:02}:{r:02}"


def rounded_rect(canvas: tk.Canvas, x1, y1, x2, y2, r=10, **kwargs):
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, **kwargs)


class FloatingHUD(tk.Toplevel):
    """Always-on-top compact pill showing timer + active subtopic across apps."""
    W, H = 416, 48

    def __init__(self, app: LockInDesktop):
        super().__init__(app.root)
        self.app = app
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-alpha", 0.92)
        except tk.TclError:
            pass
        self.configure(bg=BG)
        self.dismissed_for_run = False
        self._drag = None

        self.canvas = tk.Canvas(self, width=self.W, height=self.H, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self._hits = []
        self._place()
        self.withdraw()

    def _place(self):
        sw = self.winfo_screenwidth()
        hx = self.app.cfg.get("hud_x")
        hy = self.app.cfg.get("hud_y")
        if hx is None:
            hx = max(12, (sw - self.W) // 2)
        if hy is None:
            hy = 12
        self.geometry(f"{self.W}x{self.H}+{int(hx)}+{int(hy)}")

    def sync_visibility(self):
        active = self.app.running or self.app.break_running
        pinned = bool(self.app.cfg.get("hud_pinned", False))
        enabled = bool(self.app.cfg.get("hud_enabled", True))
        if not active:
            self.dismissed_for_run = False
        want = pinned or (active and enabled and not self.dismissed_for_run)
        if want:
            if self.state() == "withdrawn":
                self._place()
                self.deiconify()
                self.attributes("-topmost", True)
            self.redraw()
        else:
            if self.state() != "withdrawn":
                self.withdraw()

    def redraw(self):
        c = self.canvas
        c.delete("all")
        self._hits = []
        app = self.app
        is_brk = app.break_running
        is_run = app.running
        accent = AMBER if is_brk else (GREEN if is_run else MUTED)

        rounded_rect(c, 1, 1, self.W - 1, self.H - 1, r=12, fill=CARD, outline=accent if (is_run or is_brk) else CARD_EDGE, width=1.2)
        c.create_oval(10, 17, 19, 26, fill=accent, outline="")

        if is_brk:
            mode = "BREAK"
            clock = fmt_clock(app.break_remaining, countdown=True)
            frac = 1.0 - max(0.0, min(1.0, app.break_remaining / max(1.0, app.break_total)))
        elif is_run:
            kind = app.current_task["kind"] if app.current_task else "study"
            mode = {"recall": "RECALL", "learn": "LECTURE", "practice": "PRACTICE"}.get(kind, "FOCUS")
            if app.task_target:
                clock = fmt_clock(max(0, app.task_target - app.elapsed), countdown=True)
                frac = max(0.0, min(1.0, app.elapsed / max(1.0, app.task_target)))
            else:
                clock = fmt_clock(app.elapsed, countdown=False)
                goal_sec = max(3600, app.coach.budget(app.ledger.now().date()) * 60)
                frac = max(0.0, min(1.0, app.ledger.total() / goal_sec))
        else:
            mode = "PAUSED"
            clock = fmt_clock(app.elapsed, countdown=False)
            goal_sec = max(3600, app.coach.budget(app.ledger.now().date()) * 60)
            frac = max(0.0, min(1.0, app.ledger.total() / goal_sec))

        c.create_text(25, 11, text=mode, anchor="w", fill=accent, font=("TkDefaultFont", 7, "bold"))
        c.create_text(25, 28, text=clock, anchor="w", fill=AMBER if is_brk else (WHITE if is_run else MUTED),
                      font=("TkFixedFont", 12, "bold"))
        c.create_line(118, 9, 118, 36, fill=CARD_EDGE, width=1)

        subject = app.cfg.get("subject", "")
        topic = app.cfg.get("topic", "")
        leaf, parent = split_topic(topic)
        today_min = int(app.ledger.total() // 60)
        budget_min = app.coach.budget(app.ledger.now().date())

        if is_brk:
            p_txt = "5-min break · stand up"
            s_txt = "Not counted as study time"
            s_col = AMBER
        else:
            p_txt = (leaf or subject or "Choose subtopic")[:28]
            if parent:
                s_txt = f"{short_subj(subject)} · {parent}"[:34]
                s_col = MUTED
            elif 30 <= today_min < 60:
                s_txt = f"{short_subj(subject)} · {60 - today_min}m to green!"
                s_col = GREEN
            else:
                s_txt = f"{short_subj(subject)} · {today_min}/{budget_min}m today"
                s_col = MUTED

        c.create_text(127, 15, text=p_txt, anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
        c.create_text(127, 30, text=s_txt, anchor="w", fill=s_col, font=("TkDefaultFont", 7))

        # Action buttons
        b1_lbl = "⏭" if is_brk else ("Ⅱ" if is_run else "▶")
        b1_act = app.skip_break if is_brk else app.toggle
        rounded_rect(c, 348, 9, 376, 35, r=6, fill=BTN, outline=accent, width=1)
        c.create_text(362, 22, text=b1_lbl, fill=accent, font=("TkDefaultFont", 9, "bold"))
        self._hits.append((348, 9, 376, 35, b1_act))

        rounded_rect(c, 382, 9, 406, 35, r=6, fill=BTN, outline="")
        c.create_text(394, 22, text="×", fill=WHITE, font=("TkDefaultFont", 10, "bold"))
        self._hits.append((382, 9, 406, 35, self._dismiss))

        # Bottom progress bar
        c.create_rectangle(12, 41, self.W - 12, 44, fill=HEAT_COLORS[0], outline="")
        if frac > 0.002:
            c.create_rectangle(12, 41, 12 + max(3, (self.W - 24) * frac), 44, fill=accent, outline="")

    def _dismiss(self):
        if self.app.cfg.get("hud_pinned", False):
            self.app.ledger.save_settings(hud_pinned=False)
        if self.app.running or self.app.break_running:
            self.dismissed_for_run = True
        self.withdraw()
        self.app.render()

    def _press(self, event):
        for x1, y1, x2, y2, act in self._hits:
            if x1 <= event.x <= x2 and y1 <= event.y <= y2:
                act()
                self.sync_visibility()
                return
        self._drag = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _motion(self, event):
        if self._drag is None:
            return
        nx, ny = event.x_root - self._drag[0], event.y_root - self._drag[1]
        self.geometry(f"{self.W}x{self.H}+{nx}+{ny}")

    def _release(self, event):
        if self._drag is not None:
            self._drag = None
            self.app.ledger.save_settings(hud_x=self.winfo_x(), hud_y=self.winfo_y())


class LockInDesktop:
    W, FULL_H, MINI_H = 356, 760, 282

    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(DATA)
        self.cfg = self.ledger.settings
        self.coach = Coach(self.ledger)
        self.sync = RivalSync(DATA, self.cfg.get("sync_url") or DEFAULT_SYNC_URL)

        self.root = tk.Tk()
        self.root.title("LOCK IN — GATE CS 2028")
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.borderless = True
        self.root.overrideredirect(True)
        try:
            self.root.attributes("-alpha", float(self.cfg.get("opacity", 0.92)))
        except tk.TclError:
            pass
        self._setup_ttk_theme()

        self.compact = bool(self.cfg.get("compact", False))
        self.running = False
        self.elapsed = 0.0
        self.task_target = None
        self.current_task = None
        self.break_running = False
        self.break_remaining = 0.0
        self.break_total = float(BREAK_MINUTES * 60)
        self.break_notified = False
        self.last_tick = time.monotonic()
        self.last_wall = self.ledger.now()
        self.message = ""
        self.message_until = 0.0
        self.chart_subject = None
        self.chart_topic = None
        self._last_sync_mono = 0.0
        self._drag = None
        self._hits = []
        self._heat_boxes = []

        self.canvas = tk.Canvas(self.root, width=self.W, height=self.MINI_H if self.compact else self.FULL_H,
                                bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Button-3>", self._context_menu)
        self.root.bind("<Escape>", lambda *_: self.toggle_compact())
        self.root.protocol("WM_DELETE_WINDOW", self.quit_app)

        self._place_main()
        self.hud = FloatingHUD(self)
        self.render()
        self.root.after(200, self._check_first_run)
        self.root.after(1000, self._tick)

    def _setup_ttk_theme(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=CARD, foreground=WHITE, fieldbackground=BG)
        style.configure("Treeview", background=BG, fieldbackground=BG, foreground=WHITE, rowheight=24)
        style.configure("Treeview.Heading", background=CARD, foreground=GREEN, font=("TkDefaultFont", 9, "bold"))
        style.map("Treeview", background=[("selected", BTN_HOVER)])
        style.configure("TNotebook", background=BG)
        style.configure("TNotebook.Tab", background=BTN, foreground=WHITE, padding=(10, 4))
        style.map("TNotebook.Tab", background=[("selected", CARD)], foreground=[("selected", GREEN)])

    def _place_main(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        h = self.MINI_H if self.compact else self.FULL_H
        x = self.cfg.get("x")
        y = self.cfg.get("y")
        if x is None:
            x = max(12, sw - self.W - 24)
        if y is None:
            y = 48
        x = max(0, min(int(x), max(0, sw - self.W)))
        y = max(0, min(int(y), max(0, sh - h)))
        self.root.geometry(f"{self.W}x{h}+{x}+{y}")

    def _check_first_run(self):
        if not (self.cfg.get("display_name") or "").strip():
            self.show_onboarding()
        else:
            self.trigger_sync(force=True)

    def set_message(self, text: str, ttl: float = 8.0):
        self.message = str(text)
        self.message_until = time.monotonic() + ttl if ttl else 0.0

    def get_rivals(self):
        if not self.cfg.get("room_code"):
            return []
        return self.sync.rivals(self.cfg.get("member_id") or "")

    def trigger_sync(self, force: bool = False):
        if not self.cfg.get("sync_enabled", True):
            return
        rc = (self.cfg.get("room_code") or "").strip()
        if len(rc) < 4:
            return
        interval = 90.0 if (self.running or self.break_running) else 300.0
        now_m = time.monotonic()
        if not force and (now_m - self._last_sync_mono) < interval:
            return
        self._last_sync_mono = now_m
        nm = (self.cfg.get("display_name") or "").strip() or "Student"
        mid = make_member_id(nm, self.cfg.get("member_id") or "")
        if mid != self.cfg.get("member_id"):
            self.ledger.save_settings(member_id=mid)
        payload = build_payload(self.ledger, self.coach, self.running, self.break_running, self.current_task, nm)
        self.sync.sync_async(
            rc, mid, payload, sync_url=self.cfg.get("sync_url"),
            on_done=lambda ok, err: self.root.after(0, self.render) if ok else None,
        )

    def _btn(self, x, y, w, h, text, action, primary=False, accent=None):
        c = self.canvas
        fill = (accent or GREEN) if primary else BTN
        outline = (accent or GREEN) if (accent and not primary) else ""
        fg = GREEN_DARK if primary else (accent or WHITE)
        rounded_rect(c, x, y, x + w, y + h, r=8, fill=fill, outline=outline, width=1 if outline else 0)
        c.create_text(x + w / 2, y + h / 2, text=text, fill=fg, font=("TkDefaultFont", 9, "bold"))
        self._hits.append((x, y, x + w, y + h, action))

    def render(self):
        c = self.canvas
        h = self.MINI_H if self.compact else self.FULL_H
        if int(c["height"]) != h:
            c.configure(height=h)
            self._place_main()
        c.delete("all")
        self._hits = []
        self._heat_boxes = []

        now = self.ledger.now()
        today = now.date()
        total = self.ledger.total(today)
        today_min = int(total // 60)
        budget_min = self.coach.budget(today)
        target = date.fromisoformat(self.cfg["target"])
        days_left = max(0, (target - today).days)
        rivals = self.get_rivals()
        live_rivals = [r for r in rivals if is_live(r)]

        # ── Header / Countdown (y=6..102) ──
        rounded_rect(c, 6, 6, self.W - 6, 102, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        uname = (self.cfg.get("display_name") or "").strip()
        c.create_text(20, 20, text="● LOCK IN", anchor="w", fill=AMBER if self.break_running else GREEN,
                      font=("TkDefaultFont", 10, "bold"))
        c.create_text(20, 38, text="GATE CS 2028" + (f" · {uname}" if uname else ""), anchor="w",
                      fill=MUTED, font=("TkDefaultFont", 8))
        self._btn(150, 12, 42, 23, "● VS" if live_rivals else "VS", self.show_rivals,
                  accent=GREEN if live_rivals else (AMBER if rivals else None))
        hud_vis = self.hud.state() != "withdrawn"
        self._btn(198, 12, 42, 23, "HUD", self.toggle_hud, accent=GREEN if hud_vis else None)
        self._btn(246, 12, 24, 23, "+" if self.compact else "−", self.toggle_compact)
        self._btn(276, 12, 24, 23, "⚙", self.show_settings)
        self._btn(306, 12, 24, 23, "×", self.quit_app)

        c.create_text(20, 74, text=f"{days_left:,}", anchor="w", fill=WHITE, font=("TkDefaultFont", 25, "bold"))
        c.create_text(118, 65, text="DAYS TO GO", anchor="w", fill=GREEN, font=("TkDefaultFont", 9, "bold"))
        c.create_text(118, 83, text=f"{target.strftime('%d %b %Y')} · 3h target · 4h max", anchor="w",
                      fill=MUTED, font=("TkDefaultFont", 8))

        # ── Timer + Subtopic card (y=108..274) ──
        rounded_rect(c, 6, 108, self.W - 6, 274, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        subject = self.cfg["subject"]
        topic = self.cfg.get("topic", "")
        self._btn(18, 117, self.W - 36, 25, f"{subject}  ▾", self._open_subject_menu)
        self._btn(18, 146, self.W - 36, 23, f"↳  {topic or 'Choose subtopic'}  ▾", self._open_topic_menu)

        if self.break_running:
            cap_txt, cap_col = "BREAK · NOT COUNTED", AMBER
            clk_txt, clk_col = fmt_clock(self.break_remaining, countdown=True), AMBER
        elif self.running and self.task_target and self.current_task:
            cap_txt, cap_col = f"{KINDS.get(self.current_task['kind'], 'FOCUS').upper()} · LEFT", GREEN
            clk_txt, clk_col = fmt_clock(max(0, self.task_target - self.elapsed), countdown=True), WHITE
        elif self.running:
            cap_txt, cap_col = "RECORDING", GREEN
            clk_txt, clk_col = fmt_clock(self.elapsed), WHITE
        else:
            cap_txt, cap_col = "READY WHEN YOU ARE", MUTED
            clk_txt, clk_col = fmt_clock(self.elapsed), WHITE

        c.create_text(20, 179, text=cap_txt, anchor="w", fill=cap_col, font=("TkDefaultFont", 7, "bold"))
        c.create_text(20, 200, text=clk_txt, anchor="w", fill=clk_col, font=("TkFixedFont", 19, "bold"))
        c.create_line(174, 174, 174, 214, fill=CARD_EDGE, width=1)

        leaf, parent = split_topic(topic)
        if self.break_running:
            c.create_text(183, 179, text="5-MIN BREAK", anchor="w", fill=AMBER, font=("TkDefaultFont", 7, "bold"))
            c.create_text(183, 194, text="Stand up & hydrate", anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            c.create_text(183, 209, text="Next: Lectures", anchor="w", fill=AMBER, font=("TkDefaultFont", 7))
        else:
            c.create_text(183, 179, text="SUBTOPIC", anchor="w", fill=MUTED, font=("TkDefaultFont", 7, "bold"))
            c.create_text(183, 194, text=(leaf or short_subj(subject))[:20], anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            if parent:
                sub_ctx, sub_col = parent[:23], MUTED
            elif 30 <= today_min < 60:
                sub_ctx, sub_col = f"{60 - today_min}m to earn green!", GREEN
            else:
                sub_ctx, sub_col = f"{short_subj(subject)} · {today_min}/{budget_min}m", MUTED
            c.create_text(183, 209, text=sub_ctx, anchor="w", fill=sub_col, font=("TkDefaultFont", 7))

        # Daily progress bar + 1h green marker
        bx1, bx2, by = 20, self.W - 20, 222
        c.create_rectangle(bx1, by, bx2, by + 4, fill=HEAT_COLORS[0], outline="")
        denom = max(3600, max(1, budget_min) * 60)
        frac = max(0.0, min(1.0, total / denom))
        if frac > 0.002:
            c.create_rectangle(bx1, by, bx1 + max(4, (bx2 - bx1) * frac), by + 4,
                               fill=GREEN if total >= 3600 else "#459e73", outline="")
        mx = bx1 + (bx2 - bx1) * min(1.0, 3600 / denom)
        c.create_line(mx, by - 2, mx, by + 6, fill=WHITE, width=1.4)

        if self.break_running:
            self._btn(20, 234, 214, 32, "⏭  SKIP BREAK", self.skip_break, primary=True, accent=AMBER)
        else:
            self._btn(20, 234, 214, 32, "Ⅱ  PAUSE & SAVE" if self.running else "▶  START FOCUS", self.toggle, primary=True)
        self._btn(242, 234, 94, 32, "RATE", self.rate_session)

        if self.compact:
            self.hud.sync_visibility()
            return

        # ── Daily Ritual Coach Card (y=280..388) ──
        rounded_rect(c, 6, 280, self.W - 6, 388, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        plan = self.coach.plan()
        pending = plan["pending"]
        task = next((t for t in plan["tasks"] if t.get("startable", True)), None)
        due_count = plan.get("due_count", 0)
        if pending:
            r_title, r_name, r_sub = "RATE THE LAST SESSION", pending["topic"], "Basics + solving + question count."
            p_lbl, p_acc, p_act = "RATE NOW", GREEN, self.rate_session
        elif self.break_running:
            r_title = "BREAK IN PROGRESS · NOT COUNTED"
            r_name = f"{fmt_clock(self.break_remaining, countdown=True)} left · stand up"
            r_sub = "HUD counts down. Lectures queue next."
            p_lbl, p_acc, p_act = "⏭ SKIP BREAK", AMBER, self.skip_break
        elif task:
            k = task.get("kind")
            if k == "pyq_launch":
                r_title, r_name, r_sub = "START DAY · PYQS ON GATETECH", "Open gatetech.in PYQs", "Tracked on gatetech.in · timer off here."
                p_lbl, p_acc = "↗ OPEN PYQS", GREEN
            elif k == "break":
                r_title, r_name, r_sub = "NEXT · 5 MIN · BREAK", "5-min break · timer only", "Stand up & stretch · 0 min logged."
                p_lbl, p_acc = "▶ 5M BREAK", AMBER
            elif k == "recall":
                r_title, r_name, r_sub = f"NEXT · {task['minutes']} MIN · RECALL", task["topic"], f"{short_subj(task['subject'])} · {task['why']}"
                p_lbl, p_acc = "▶ RECALL", GREEN
            else:
                r_title, r_name, r_sub = f"NEXT · {task['minutes']} MIN · LECTURE", task["topic"], f"{short_subj(task['subject'])} · {task['steps']}"
                p_lbl, p_acc = "▶ LECTURE", GREEN
            p_act = self.coach_next
        else:
            r_title = "OFF TODAY" if plan["off"] else "DONE FOR TODAY"
            r_name = "Daily target complete."
            r_sub = "Adjust available time in PLAN if needed."
            p_lbl, p_acc, p_act = "PLAN", GREEN, self.show_plan

        c.create_text(20, 294, text=r_title[:36], anchor="w", fill=p_acc, font=("TkDefaultFont", 8, "bold"))
        if due_count:
            self._btn(282, 286, 54, 19, f"{due_count} DUE", self.show_plan, accent=AMBER)
        c.create_text(20, 315, text=r_name[:34], anchor="w", fill=WHITE, font=("TkDefaultFont", 10, "bold"))
        c.create_text(20, 333, text=r_sub[:48], anchor="w", fill=MUTED, font=("TkDefaultFont", 8))
        self._btn(20, 352, 118, 26, p_lbl, p_act, primary=True, accent=p_acc)
        self._btn(144, 352, 56, 26, "PLAN", self.show_plan)
        self._btn(206, 352, 52, 26, "PYQ ↗", self.open_gatetech_pyqs)
        cov = self.coach.covered(subject, topic)
        self._btn(264, 352, 72, 26, ("✓ " if cov else "□ ") + "Done", self.toggle_covered)

        # ── Always-Visible Rival Card (y=394..486) ──
        rounded_rect(c, 6, 394, self.W - 6, 486, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        all_days = self.ledger.days()
        me_summary = build_payload(self.ledger, self.coach, self.running, self.break_running,
                                   self.current_task, self.cfg.get("display_name") or "You")
        if rivals:
            rv = live_rivals[0] if live_rivals else rivals[0]
            rname = (rv.get("name") or "Friend").strip().split()[0][:12]
            if is_live(rv):
                rsub = split_topic(rv.get("topic", ""))[0] or short_subj(rv.get("subject", ""))
                hdr_txt, hdr_col = f"● {rname.upper()} · LIVE: {rsub}", GREEN
            elif rv.get("on_break"):
                hdr_txt, hdr_col = f"● {rname.upper()} · 5M BREAK", AMBER
            else:
                hdr_txt, hdr_col = f"VS {rname.upper()} · seen {format_seen(rv.get('updated_at'))}", MUTED
            c.create_text(20, 408, text=hdr_txt[:34], anchor="w", fill=hdr_col, font=("TkDefaultFont", 8, "bold"))
            self._btn(282, 400, 54, 19, "DIFF ↗", self.show_rivals, accent=GREEN if is_live(rv) else None)

            my_t = int(me_summary["today_min"])
            my_wk = me_summary["week_min"] / 60.0
            rv_t = int(rv.get("today_min", 0)) if rv.get("day") == str(today) else 0
            rv_wk = float(rv.get("week_min", 0)) / 60.0
            c.create_text(20, 427, text=f"YOU {my_t}m · {my_wk:.1f}h wk", anchor="w", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
            c.create_text(182, 427, text=f"{rname.upper()} {rv_t}m · {rv_wk:.1f}h wk", anchor="w", fill=AMBER, font=("TkDefaultFont", 8, "bold"))

            for bx, val_m, bcol in [(20, my_t, GREEN), (182, rv_t, AMBER)]:
                bw = 152
                c.create_rectangle(bx, 437, bx + bw, 441, fill=HEAT_COLORS[0], outline="")
                rf = max(0.0, min(1.0, val_m / 240.0))
                if rf > 0.005:
                    c.create_rectangle(bx, 437, bx + max(4, bw * rf), 441, fill=bcol, outline="")
                tx = bx + bw * (180.0 / 240.0)
                c.create_line(tx, 435, tx, 443, fill=WHITE, width=1)

            f_ahead, y_ahead, both_cnt = syllabus_diff_summary(me_summary["covered"], rv.get("covered") or [])
            my_rcov = len([k for k in me_summary["covered"] if " / " not in k.split("\n", 1)[-1]])
            rv_rcov = len([k for k in (rv.get("covered") or []) if " / " not in k.split("\n", 1)[-1]])
            c.create_text(20, 455, text=f"SYLLABUS  You {my_rcov} · {rname} {rv_rcov}  ·  14d green: {me_summary['earned_14d']} vs {rv.get('earned_14d', 0)}",
                          anchor="w", fill=WHITE, font=("TkDefaultFont", 7.5))
            if f_ahead:
                shown = ", ".join(f_ahead[:3]) + (f" +{len(f_ahead)-3}" if len(f_ahead) > 3 else "")
                c.create_text(20, 472, text=f"{rname} ahead: {shown}"[:46], anchor="w", fill=AMBER, font=("TkDefaultFont", 8, "bold"))
            elif y_ahead:
                shown = ", ".join(y_ahead[:3]) + (f" +{len(y_ahead)-3}" if len(y_ahead) > 3 else "")
                c.create_text(20, 472, text=f"You lead: {shown}"[:46], anchor="w", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
            else:
                c.create_text(20, 472, text=f"Syllabus tied ({both_cnt} shared) · click for full diff", anchor="w", fill=MUTED, font=("TkDefaultFont", 7.5))
        else:
            rc = (self.cfg.get("room_code") or "").strip()
            c.create_text(20, 410, text=f"RIVAL ROOM · {rc}" if rc else "RIVAL TRACKER · NOT LINKED",
                          anchor="w", fill=GREEN if rc else MUTED, font=("TkDefaultFont", 8, "bold"))
            self._btn(278, 401, 58, 20, "OPEN ↗", self.show_rivals, accent=GREEN if rc else None)
            c.create_text(20, 434, text="Waiting for friend to sync…" if rc else "Enter a Room Code to race head-to-head",
                          anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            c.create_text(20, 456, text="Hours, weekly race & syllabus diff show here automatically.",
                          anchor="w", fill=MUTED, font=("TkDefaultFont", 7.5))
        self._hits.append((10, 394, self.W - 10, 486, self.show_rivals))

        # ── Heatmap Card (y=492..620) ──
        rounded_rect(c, 6, 492, self.W - 6, 620, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        active_days = sum(1 for d, s in all_days.items() if shade(s) > 0 and str(today - timedelta(days=181)) <= d <= str(today))
        c.create_text(20, 506, text="SHOW UP. LEAVE A MARK.", anchor="w", fill=MUTED, font=("TkDefaultFont", 8, "bold"))
        c.create_text(self.W - 20, 506, text=f"{active_days} earned days", anchor="e", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
        start = today - timedelta(days=today.weekday() + 25 * 7)
        prev_m = None
        for col in range(26):
            dt = start + timedelta(days=col * 7)
            if dt.month != prev_m:
                c.create_text(44 + col * 11, 521, text=dt.strftime("%b"), anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
                prev_m = dt.month
            for row in range(7):
                day = dt + timedelta(days=row)
                x, y = 44 + col * 11, 532 + row * 8.8
                sec = all_days.get(str(day), 0)
                col_hex = HEAT_COLORS[shade(sec)] if day <= today else "#182420"
                c.create_rectangle(x, y, x + 8, y + 6.8, fill=col_hex, outline=GREEN if day == today else "", width=1 if day == today else 0)
        for row, lbl in [(0, "M"), (2, "W"), (4, "F")]:
            c.create_text(22, 535 + row * 8.8, text=lbl, anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        c.create_text(226, 605, text="<1h", anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        for i, cl in enumerate(HEAT_COLORS):
            c.create_rectangle(250 + i * 12, 601, 259 + i * 12, 608, fill=cl, outline="")
        c.create_text(314, 605, text="4h", anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        self._hits.append((20, 518, self.W - 20, 598, self.show_syllabus))

        # ── 14-day Graph Card (y=626..722) ──
        rounded_rect(c, 6, 626, self.W - 6, 722, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        c.create_text(20, 640, text="TIME / LAST 14 DAYS", anchor="w", fill=MUTED, font=("TkDefaultFont", 8, "bold"))
        g_lbl = "ALL" if self.chart_subject is None else ("TOPIC" if self.chart_topic is not None else "SUBJ")
        self._btn(278, 631, 58, 20, g_lbl, self.toggle_chart)
        series = self.ledger.days(self.chart_subject, self.chart_topic)
        left, top, bottom, right = 46, 658, 700, self.W - 22
        for hrs in (0, 2, 4):
            y = bottom - (bottom - top) * hrs / 4
            c.create_line(left, y, right, y, fill=CARD_EDGE, width=1)
            c.create_text(20, y, text=f"{hrs}h", anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        pts = []
        for i in range(14):
            dt = today - timedelta(days=13 - i)
            val = min(CAP, series.get(str(dt), 0))
            pts.append((left + (right - left) * i / 13, bottom - (bottom - top) * val / CAP))
        for i in range(len(pts) - 1):
            c.create_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], fill=GREEN, width=2)
        for x, y in pts:
            c.create_oval(x - 2, y - 2, x + 2, y + 2, fill=GREEN, outline="")
        c.create_text(left, 711, text=(today - timedelta(days=13)).strftime("%d %b"), anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        c.create_text(right, 711, text=today.strftime("%d %b"), anchor="e", fill=MUTED, font=("TkDefaultFont", 7))

        # ── Footer ──
        if time.monotonic() < self.message_until and self.message:
            f_txt, f_col = self.message, AMBER if self.break_running else GREEN
        elif total >= CAP:
            f_txt, f_col = "Four hours done. Close the books. Go live.", GREEN
        elif 0 < total < 3600:
            f_txt, f_col = f"TODAY {today_min}/{budget_min} MIN · {max(1, math.ceil((3600 - total)/60))}M TO GREEN", GREEN
        else:
            f_txt, f_col = f"TODAY {today_min}/{budget_min} MIN · 4H CEILING", GREEN
        c.create_text(18, 735, text=f_txt[:46], anchor="w", fill=f_col, font=("TkDefaultFont", 8, "bold"))
        c.create_text(18, 750, text="PYQS ON GATETECH · RECALL → 5M BREAK → LECTURES", anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        self.hud.sync_visibility()

    # ── Events & Timer loop ──
    def _press(self, event):
        for x1, y1, x2, y2, act in self._hits:
            if x1 <= event.x <= x2 and y1 <= event.y <= y2:
                act()
                return
        if event.y < 118:
            self._drag = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _motion(self, event):
        if self._drag is None:
            return
        nx, ny = event.x_root - self._drag[0], event.y_root - self._drag[1]
        h = self.MINI_H if self.compact else self.FULL_H
        self.root.geometry(f"{self.W}x{h}+{nx}+{ny}")

    def _release(self, event):
        if self._drag is not None:
            self._drag = None
            self.ledger.save_settings(x=self.root.winfo_x(), y=self.root.winfo_y())

    def _context_menu(self, event):
        m = tk.Menu(self.root, tearoff=0, bg=CARD, fg=WHITE, activebackground=BTN_HOVER, activeforeground=GREEN)
        m.add_command(label="Skip break" if self.break_running else ("Pause & save" if self.running else "Start focus"), command=self.toggle)
        m.add_command(label="Open GateTech PYQs ↗", command=self.open_gatetech_pyqs)
        m.add_command(label="Rivals & Syllabus Diff (VS)", command=self.show_rivals)
        m.add_command(label="Toggle Heads-Up Timer (HUD)", command=self.toggle_hud)
        m.add_command(label="Start 5-min Break", command=self.start_break)
        m.add_command(label="Today's Plan", command=self.show_plan)
        m.add_command(label="Syllabus & Coverage", command=self.show_syllabus)
        m.add_command(label="Export CSV", command=self.export_csv)
        m.add_command(label="Settings", command=self.show_settings)
        m.add_separator()
        m.add_command(label="Quit & Save", command=self.quit_app)
        m.tk_popup(event.x_root, event.y_root)

    def _tick(self):
        mono = time.monotonic()
        wall = self.ledger.now()
        delta = mono - self.last_tick
        dirty = False
        if self.break_running:
            if delta > 8:
                self.break_running = False
                self.break_remaining = 0.0
                self.set_message("Break ended after sleep.")
            else:
                self.break_remaining = max(0.0, self.break_remaining - delta)
                if self.break_remaining <= 0.01:
                    self.break_running = False
                    self.break_remaining = 0.0
                    self.coach.mark_break_done()
                    self.set_message("5-min break done! Ready for lectures.", ttl=15.0)
                    try:
                        self.root.bell()
                    except tk.TclError:
                        pass
            dirty = True
        elif self.running:
            if delta > 8:
                self.pause("Paused after sleep/interruption.", flush=False)
            else:
                credited = self.ledger.credit(self.last_wall, delta)
                self.elapsed += credited
                if credited + 0.001 < delta or self.ledger.total(wall.date()) >= CAP:
                    self.pause("Four hours done. Close the books. Go live.", flush=False)
                elif self.task_target and self.elapsed >= self.task_target:
                    self.pause("Timebox saved. Rate now.")
                    self.render()
                    self.rate_session(force=True)
                    self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
                    self.root.after(1000, self._tick)
                    return
                elif self.elapsed >= 50 * 60 and not self.break_notified:
                    self.break_notified = True
                    self.set_message("50 min in — stand up & drink water.", ttl=15.0)
            dirty = True
        self.last_tick, self.last_wall = mono, wall
        if dirty or wall.second == 0:
            self.render()
        self.trigger_sync(force=False)
        self.root.after(1000, self._tick)

    def flush(self):
        if self.running:
            mono = time.monotonic()
            delta = mono - self.last_tick
            if 0 < delta < 8:
                self.elapsed += self.ledger.credit(self.last_wall, delta)
            self.last_tick, self.last_wall = mono, self.ledger.now()

    # ── Actions ──
    def toggle(self):
        if self.break_running:
            self.skip_break()
            return
        if self.running:
            self.pause("Session saved. Rate it now.")
            self.render()
            self.rate_session(force=True)
        elif self.ledger.begin(self.cfg["subject"], topic=self.cfg.get("topic", "")):
            self.task_target = None
            self.current_task = None
            self.running = True
            self.elapsed = 0.0
            self.break_notified = False
            self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
            self.hud.dismissed_for_run = False
            self.set_message("Locked in. Earn the next green square.")
            self.trigger_sync(force=True)
            self.render()
        else:
            self.set_message("Four-hour daily cap reached. Rest up!", ttl=10.0)
            self.render()

    def pause(self, message=None, flush=True):
        if flush:
            self.flush()
        was = self.running
        self.running = False
        self.ledger.pause()
        if self.elapsed < 30:
            self.elapsed = 0.0
        if message:
            self.set_message(message)
        if was:
            self.trigger_sync(force=True)

    def start_break(self, minutes=BREAK_MINUTES):
        if self.running:
            self.pause("Saved before break.")
        self.break_total = float(max(1, int(minutes)) * 60)
        self.break_remaining = self.break_total
        self.break_running = True
        self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
        self.hud.dismissed_for_run = False
        self.set_message("5-min break started · 0 min added to ledger.")
        self.trigger_sync(force=True)
        self.render()

    def skip_break(self):
        self.break_running = False
        self.break_remaining = 0.0
        self.coach.mark_break_done()
        self.set_message("Break done · Next up: Lectures.")
        self.trigger_sync(force=True)
        self.render()

    def open_gatetech_pyqs(self):
        url = self.cfg.get("pyq_url") or "https://www.gatetech.in/gate/pyq"
        webbrowser.open(url)
        self.coach.mark_pyq_launched()
        self.set_message("Opened gatetech.in PYQs · Next here: 15m recall.")
        self.render()

    def toggle_hud(self):
        if self.hud.state() != "withdrawn":
            self.ledger.save_settings(hud_pinned=False)
            if self.running or self.break_running:
                self.hud.dismissed_for_run = True
            self.hud.withdraw()
        else:
            self.hud.dismissed_for_run = False
            self.ledger.save_settings(hud_pinned=True, hud_enabled=True)
        self.render()

    def toggle_compact(self):
        self.compact = not self.compact
        self.ledger.save_settings(compact=self.compact)
        self.render()

    def toggle_chart(self):
        if self.chart_subject is None:
            self.chart_subject, self.chart_topic = self.cfg["subject"], None
        elif self.chart_topic is None and self.cfg.get("topic"):
            self.chart_topic = self.cfg["topic"]
        else:
            self.chart_subject, self.chart_topic = None, None
        self.render()

    def toggle_covered(self):
        if not self.cfg.get("topic"):
            self.set_message("Choose a topic first.")
            self.render()
            return
        self.coach.cover(self.cfg["subject"], self.cfg["topic"], not self.coach.covered(self.cfg["subject"], self.cfg["topic"]))
        self.trigger_sync(force=True)
        self.render()

    def coach_next(self):
        if self.coach.pending():
            self.rate_session()
            return
        tasks = [t for t in self.coach.plan()["tasks"] if t.get("startable", True)]
        if tasks:
            self.start_coach_task(tasks[0])
        else:
            self.show_plan()

    def start_coach_task(self, task):
        if not task:
            return
        k = task.get("kind")
        if k == "pyq_launch":
            self.open_gatetech_pyqs()
            return
        if k == "break":
            self.start_break(task.get("minutes", BREAK_MINUTES))
            return
        if self.break_running:
            self.break_running = False
            self.break_remaining = 0.0
            self.coach.mark_break_done()
        if self.running:
            self.pause()
        subject, topic = task["subject"], task["topic"]
        self._select_subject_topic(subject, topic)
        if not self.ledger.begin(subject, topic=topic, activity=k):
            self.set_message("4h daily cap reached. Rest up!")
            self.render()
            return
        self.running = True
        self.elapsed = 0.0
        self.break_notified = False
        self.task_target = task["minutes"] * 60
        self.current_task = task
        self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
        self.hud.dismissed_for_run = False
        self.set_message(task["steps"])
        self.trigger_sync(force=True)
        self.render()

    def _select_subject_topic(self, subject, topic):
        if self.running:
            self.pause("Topic changed.")
        self.elapsed = 0.0
        topics = dict(self.cfg.get("topics", {}))
        if topic and topic not in topics.get(subject, []):
            topics[subject] = list(topics.get(subject, [])) + [topic]
        sel = dict(self.cfg.get("selected_topics", {}))
        sel[subject] = topic
        self.ledger.save_settings(subject=subject, topic=topic, topics=topics, selected_topics=sel)

    def _open_subject_menu(self):
        m = tk.Menu(self.root, tearoff=0, bg=CARD, fg=WHITE, activebackground=BTN_HOVER, activeforeground=GREEN)
        for s in self.cfg["subjects"]:
            lbl = ("● " if s == self.cfg["subject"] else "   ") + s
            def pick(subj=s):
                t = self.cfg.get("selected_topics", {}).get(subj, "")
                if t not in self.cfg.get("topics", {}).get(subj, []):
                    t = (self.cfg.get("topics", {}).get(subj) or [""])[0]
                self._select_subject_topic(subj, t)
                self.render()
            m.add_command(label=lbl, command=pick)
        m.tk_popup(self.root.winfo_x() + 24, self.root.winfo_y() + 160)

    def _open_topic_menu(self):
        m = tk.Menu(self.root, tearoff=0, bg=CARD, fg=WHITE, activebackground=BTN_HOVER, activeforeground=GREEN)
        subj = self.cfg["subject"]
        snap = self.coach.snapshot()
        for t in self.cfg.get("topics", {}).get(subj, []):
            info = snap.get(subj + "\n" + t, {})
            mark = "✓ " if info.get("covered") else "□ "
            mins = f" · {round(info.get('minutes', 0))}m" if info else ""
            lbl = ("● " if t == self.cfg.get("topic") else "   ") + mark + t + mins
            m.add_command(label=lbl, command=lambda topic=t: (self._select_subject_topic(subj, topic), self.render()))
        m.add_separator()
        m.add_command(label="+ Add custom subtopic…", command=self._add_subtopic_dialog)
        m.tk_popup(self.root.winfo_x() + 24, self.root.winfo_y() + 190)

    def _add_subtopic_dialog(self):
        dlg = self._modal("Add Subtopic", 380, 150)
        subj = self.cfg["subject"]
        tk.Label(dlg, text=f"Add topic/subtopic under {subj}\n(use ' / ' for subtopics, e.g. Trees / AVL):",
                 bg=CARD, fg=WHITE, justify="left").pack(anchor="w", padx=14, pady=(12, 6))
        ent = tk.Entry(dlg, bg=BG, fg=WHITE, insertbackground=GREEN)
        ent.pack(fill="x", padx=14, pady=4)
        ent.focus_set()
        def save():
            val = " / ".join(p.strip() for p in ent.get().split("/") if p.strip())[:160]
            if val:
                self._select_subject_topic(subj, val)
                self.render()
            dlg.destroy()
        tk.Button(dlg, text="Add & Select", bg=GREEN, fg=GREEN_DARK, relief="flat", command=save).pack(pady=10)

    # ── Dialogs ──
    def _modal(self, title: str, w: int, h: int) -> tk.Toplevel:
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.configure(bg=CARD)
        dlg.geometry(f"{w}x{h}")
        dlg.attributes("-topmost", True)
        dlg.transient(self.root)
        return dlg

    def show_onboarding(self):
        dlg = self._modal("Welcome to LOCK IN — GATE CS 2028", 440, 310)
        dlg.grab_set()
        tk.Label(dlg, text="LOCK IN · Quick Setup (5 seconds)", bg=CARD, fg=GREEN,
                 font=("TkDefaultFont", 12, "bold")).pack(anchor="w", padx=18, pady=(16, 4))
        tk.Label(dlg, text="Rules: 3h/day target · 4h/day hard cap · 1h earns a green square.\nPYQs run on gatetech.in; this desklet tracks Recall, Breaks & Lectures.",
                 bg=CARD, fg=MUTED, justify="left").pack(anchor="w", padx=18, pady=(0, 10))

        frm = tk.Frame(dlg, bg=CARD)
        frm.pack(fill="x", padx=18)
        tk.Label(frm, text="Your Name *", bg=CARD, fg=WHITE).grid(row=0, column=0, sticky="w", pady=6)
        e_name = tk.Entry(frm, bg=BG, fg=WHITE, insertbackground=GREEN, width=28)
        e_name.insert(0, self.cfg.get("display_name") or "")
        e_name.grid(row=0, column=1, sticky="ew", padx=(10, 0), pady=6)
        e_name.focus_set()

        tk.Label(frm, text="Room Code", bg=CARD, fg=WHITE).grid(row=1, column=0, sticky="w", pady=6)
        r_row = tk.Frame(frm, bg=CARD)
        r_row.grid(row=1, column=1, sticky="ew", padx=(10, 0), pady=6)
        e_room = tk.Entry(r_row, bg=BG, fg=WHITE, insertbackground=GREEN, width=18)
        e_room.insert(0, self.cfg.get("room_code") or "")
        e_room.pack(side="left", fill="x", expand=True)
        tk.Button(r_row, text="New", bg=BTN, fg=GREEN, relief="flat",
                  command=lambda: (e_room.delete(0, "end"), e_room.insert(0, generate_room_code()))).pack(side="left", padx=(6, 0))

        tk.Label(frm, text="Daily Target (min)", bg=CARD, fg=WHITE).grid(row=2, column=0, sticky="w", pady=6)
        e_goal = tk.Spinbox(frm, from_=60, to=240, increment=15, bg=BG, fg=WHITE, width=10)
        e_goal.delete(0, "end")
        e_goal.insert(0, str(min(240, self.cfg.get("goal_minutes", 180))))
        e_goal.grid(row=2, column=1, sticky="w", padx=(10, 0), pady=6)
        frm.columnconfigure(1, weight=1)

        err_lbl = tk.Label(dlg, text="", bg=CARD, fg=AMBER)
        err_lbl.pack(anchor="w", padx=18, pady=(6, 0))

        def submit():
            nm = e_name.get().strip()[:40]
            if not nm:
                err_lbl.config(text="Please enter your name so your friend knows who's studying!")
                return
            rc = e_room.get().strip().upper()[:32]
            try:
                g = max(60, min(240, int(e_goal.get())))
            except ValueError:
                g = 180
            mid = make_member_id(nm, self.cfg.get("member_id") or "")
            self.ledger.save_settings(display_name=nm, room_code=rc, member_id=mid, goal_minutes=g, sync_enabled=True)
            dlg.destroy()
            self.trigger_sync(force=True)
            self.render()

        tk.Button(dlg, text="Lock In →", bg=GREEN, fg=GREEN_DARK, font=("TkDefaultFont", 10, "bold"),
                  relief="flat", padx=20, pady=6, command=submit).pack(pady=14)
        dlg.bind("<Return>", lambda *_: submit())

    def rate_session(self, force: bool = False):
        if self.running:
            self.pause("Saved before rating.")
        pending = self.coach.pending()
        subject = pending["subject"] if pending else self.cfg["subject"]
        topic = pending["topic"] if pending else self.cfg.get("topic", "")
        if not topic:
            self.set_message("Choose a topic before rating.")
            self.render()
            return
        if force and not pending:
            self.set_message("Session under 30s — nothing to rate.")
            self.render()
            return
        activity = pending["activity"] if pending else "study"
        offer_break = (activity == "recall" and not self.coach.break_done())

        dlg = self._modal("Rate this session" + (" · required" if force else ""), 540, 445)
        dlg.grab_set()
        if force:
            dlg.protocol("WM_DELETE_WINDOW", lambda: None)
        tk.Label(dlg, text=f"{subject} → {topic}", bg=CARD, fg=GREEN, font=("TkDefaultFont", 11, "bold")).pack(anchor="w", padx=16, pady=(14, 2))
        mins = (pending["seconds"] / 60) if pending else 0
        tk.Label(dlg, text=f"{mins:.1f} tracked min · {KINDS.get(activity, 'Study')}", bg=CARD, fg=MUTED).pack(anchor="w", padx=16, pady=(0, 8))

        r_var = tk.IntVar(value=-99)
        a_var = tk.IntVar(value=-99)

        def radio_row(title, var, opts):
            tk.Label(dlg, text=title, bg=CARD, fg=WHITE).pack(anchor="w", padx=16, pady=(6, 2))
            row = tk.Frame(dlg, bg=CARD)
            row.pack(anchor="w", padx=16)
            for val, txt in opts:
                tk.Radiobutton(row, text=txt, variable=var, value=val, bg=CARD, fg=WHITE,
                               selectcolor=BTN_HOVER, activebackground=CARD, activeforeground=GREEN).pack(side="left", padx=(0, 8))

        radio_row("Basics / formulas — recalled without looking?", r_var,
                  [(-1, "Not tested"), (0, "Forgot"), (1, "Needed cue"), (2, "Recalled")])
        radio_row("Questions / transfer — solved independently?", a_var,
                  [(-1, "Not tried"), (0, "Stuck"), (1, "With hints"), (2, "Alone"), (3, "Easy")])

        obs_row = tk.Frame(dlg, bg=CARD)
        obs_row.pack(fill="x", padx=16, pady=(8, 4))
        tk.Label(obs_row, text="Main obstacle:", bg=CARD, fg=WHITE).pack(side="left")
        obs_var = tk.StringVar(value="None")
        obs_rev = {v: k for k, v in REASONS.items()}
        ttk.Combobox(obs_row, textvariable=obs_var, values=list(REASONS.values()), state="readonly", width=24).pack(side="left", padx=8)

        # Required Question Count (always visible!)
        q_box = tk.Frame(dlg, bg=BG, highlightbackground=CARD_EDGE, highlightthickness=1)
        q_box.pack(fill="x", padx=16, pady=(6, 4))
        tk.Label(q_box, text="Questions solved (required · enter 0 & 0 only if Not tried):",
                 bg=BG, fg=GREEN, font=("TkDefaultFont", 8, "bold")).pack(anchor="w", padx=8, pady=(6, 4))
        q_row = tk.Frame(q_box, bg=BG)
        q_row.pack(fill="x", padx=8, pady=(0, 8))
        tk.Label(q_row, text="Attempted:", bg=BG, fg=WHITE).pack(side="left")
        e_att = tk.Entry(q_row, bg=CARD, fg=WHITE, insertbackground=GREEN, width=8)
        e_att.pack(side="left", padx=(4, 12))
        tk.Label(q_row, text="Correct unaided:", bg=BG, fg=WHITE).pack(side="left")
        e_cor = tk.Entry(q_row, bg=CARD, fg=WHITE, insertbackground=GREEN, width=8)
        e_cor.pack(side="left", padx=(4, 10))
        acc_var = tk.StringVar(value="")
        tk.Label(q_row, textvariable=acc_var, bg=BG, fg=GREEN, font=("TkDefaultFont", 9, "bold")).pack(side="left")

        def update_acc(*_):
            try:
                av = int(e_att.get().strip())
                cv = int(e_cor.get().strip())
                if av > 0 and 0 <= cv <= av:
                    acc_var.set(f"→ {round(100 * cv / av)}%")
                elif av == 0 and cv == 0:
                    acc_var.set("→ 0 qns")
                else:
                    acc_var.set("")
            except ValueError:
                acc_var.set("")

        e_att.bind("<KeyRelease>", update_acc)
        e_cor.bind("<KeyRelease>", update_acc)

        cov_var = tk.BooleanVar(value=self.coach.covered(subject, topic))
        tk.Checkbutton(dlg, text="✓ Mark this topic as Covered", variable=cov_var, bg=CARD, fg=GREEN,
                       selectcolor=BTN_HOVER, activebackground=CARD, activeforeground=GREEN).pack(anchor="w", padx=16, pady=6)

        err_lbl = tk.Label(dlg, text="", bg=CARD, fg=AMBER)
        err_lbl.pack(anchor="w", padx=16)

        def save(start_brk=False):
            rv, av = r_var.get(), a_var.get()
            if rv == -99 or av == -99:
                err_lbl.config(text="Pick one option in each of the two rows.")
                return
            raw_at, raw_co = e_att.get().strip(), e_cor.get().strip()
            if not raw_at or not raw_co:
                err_lbl.config(text="Enter Attempted and Correct unaided (0 and 0 only if Not tried).")
                return
            try:
                at_val, co_val = int(raw_at), int(raw_co)
            except ValueError:
                err_lbl.config(text="Question counts must be whole numbers.")
                return
            if at_val < 0 or co_val < 0 or co_val > at_val:
                err_lbl.config(text="Correct must be between 0 and Attempted.")
                return
            if av >= 0 and at_val < 1:
                err_lbl.config(text="Enter at least 1 attempted question when rating solving.")
                return
            if av < 0 and at_val > 0:
                err_lbl.config(text="Rate solving (Stuck / Hints / Alone / Easy) since you attempted questions.")
                return
            at = at_val if at_val > 0 else None
            co = co_val if at_val > 0 else None
            why = obs_rev.get(obs_var.get(), "none")
            if why == "none" and rv == 0:
                why = "memory"
            if why == "none" and av in (0, 1) and rv != 0:
                err_lbl.config(text="Pick the main obstacle.")
                return
            try:
                self.coach.rate(subject, topic, rv, av, why, cov_var.get(), at, co,
                                pending["sessions"] if pending else [], activity=activity)
            except ValueError as exc:
                err_lbl.config(text=str(exc))
                return
            self.set_message("Rating saved.")
            self.trigger_sync(force=True)
            dlg.destroy()
            if start_brk:
                self.start_break()
            else:
                self.render()

        brow = tk.Frame(dlg, bg=CARD)
        brow.pack(fill="x", padx=16, pady=14)
        if not force:
            tk.Button(brow, text="Later", bg=BTN, fg=WHITE, relief="flat", padx=12, pady=6, command=dlg.destroy).pack(side="left")
        if offer_break:
            tk.Button(brow, text="Save & Start 5m Break", bg=AMBER, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                      relief="flat", padx=12, pady=6, command=lambda: save(True)).pack(side="right", padx=(8, 0))
        tk.Button(brow, text="Save Rating", bg=GREEN, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                  relief="flat", padx=14, pady=6, command=lambda: save(False)).pack(side="right")

    def show_plan(self):
        dlg = self._modal("Today's Ritual · PYQs → Recall → 5m Break → Lectures", 560, 520)
        plan = self.coach.plan()
        tk.Label(dlg, text=f"{plan['remaining']} min left today · {plan['studied']:.0f} min tracked · {plan['due_count']} overdue",
                 bg=CARD, fg=GREEN, font=("TkDefaultFont", 10, "bold")).pack(anchor="w", padx=16, pady=(14, 8))

        b_row = tk.Frame(dlg, bg=CARD)
        b_row.pack(fill="x", padx=16, pady=(0, 10))
        for txt, val in [("30m left", 30), ("60m left", 60), ("3h Normal", -180), ("4h Max", -240), ("Off", 0)]:
            def set_b(v=val):
                if v < 0:
                    self.coach.set_budget(-v)
                elif v == 0:
                    self.coach.set_budget(0)
                else:
                    self.coach.set_budget(math.ceil(self.ledger.total() / 60) + v)
                dlg.destroy()
                self.render()
                self.show_plan()
            tk.Button(b_row, text=txt, bg=BTN, fg=WHITE, relief="flat", padx=8, pady=4, command=set_b).pack(side="left", padx=(0, 6))

        for i, t in enumerate(plan["tasks"], 1):
            box = tk.Frame(dlg, bg=BG, highlightbackground=CARD_EDGE, highlightthickness=1)
            box.pack(fill="x", padx=16, pady=5)
            k = t.get("kind")
            hdr = f"{i}. GateTech PYQs (website)" if k == "pyq_launch" else (
                f"{i}. 5m Break (HUD countdown · 0 min logged)" if k == "break" else f"{i}. {t['minutes']}m · {t['label']} — {t['subject']} → {t['topic']}"
            )
            tk.Label(box, text=hdr, bg=BG, fg=AMBER if k == "break" else GREEN, font=("TkDefaultFont", 9, "bold")).pack(anchor="w", padx=10, pady=(6, 2))
            tk.Label(box, text=t["steps"], bg=BG, fg=MUTED, wraplength=490, justify="left").pack(anchor="w", padx=10, pady=(0, 6))
            arow = tk.Frame(box, bg=BG)
            arow.pack(anchor="w", padx=10, pady=(0, 8))
            tk.Button(arow, text="Start", bg=AMBER if k == "break" else GREEN, fg=GREEN_DARK, relief="flat", padx=12,
                      command=lambda task=t: (dlg.destroy(), self.start_coach_task(task))).pack(side="left", padx=(0, 8))
            if k == "pyq_launch":
                tk.Button(arow, text="Already done", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda: (self.coach.mark_pyq_launched(), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")
            elif k == "break":
                tk.Button(arow, text="Skip break", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda: (self.coach.mark_break_done(), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")
            elif k == "learn":
                tk.Button(arow, text="Skip topic today", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda s=t["subject"], tp=t["topic"]: (self.coach.skip_learn_topic(s, tp), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")

        tk.Button(dlg, text="Open Syllabus & Stats", bg=BTN, fg=GREEN, relief="flat", padx=12, pady=6,
                  command=lambda: (dlg.destroy(), self.show_syllabus())).pack(pady=10)

    def show_syllabus(self):
        dlg = self._modal("Syllabus Coverage & Time", 780, 500)
        subj_var = tk.StringVar(value=self.cfg["subject"] if self.cfg["subject"] != "Mixed PYQs / Mock Test" else "Discrete Mathematics")
        top = tk.Frame(dlg, bg=CARD)
        top.pack(fill="x", padx=14, pady=10)
        tk.Label(top, text="Subject:", bg=CARD, fg=WHITE).pack(side="left")
        choices = [s for s in self.cfg["subjects"] if s != "Mixed PYQs / Mock Test"]
        cb = ttk.Combobox(top, textvariable=subj_var, values=choices, state="readonly", width=32)
        cb.pack(side="left", padx=8)
        tk.Label(top, text="Double-click a row to toggle Covered ✓", bg=CARD, fg=MUTED).pack(side="right")

        rivals = self.get_rivals()
        rival_cov = set()
        for rv in rivals:
            rival_cov.update(rv.get("covered") or [])

        cols = ("you", "friend", "topic", "time", "recall", "solving", "due")
        tree = ttk.Treeview(dlg, columns=cols, show="headings")
        for cid, txt, w in [("you", "You", 48), ("friend", "Friend", 58), ("topic", "Topic / Part", 280),
                            ("time", "Time", 66), ("recall", "Recall", 80), ("solving", "Solving", 80), ("due", "Next Due", 96)]:
            tree.heading(cid, text=txt)
            tree.column(cid, width=w, anchor="center" if cid in ("you", "friend", "time") else "w")
        tree.pack(fill="both", expand=True, padx=14, pady=(0, 12))

        def refresh(*_):
            for item in tree.get_children():
                tree.delete(item)
            s = subj_var.get()
            snap = self.coach.snapshot()
            diag = self.coach.diagnostics()
            for t in self.cfg.get("topics", {}).get(s, []):
                k = s + "\n" + t
                info = snap.get(k, {"covered": False, "minutes": 0})
                d = diag.get(k, {})
                tree.insert("", "end", iid=t, values=(
                    "✓" if info["covered"] else "□",
                    "✓" if k in rival_cov else "—",
                    t, f"{info['minutes']:.0f}m",
                    RECALL_LABELS.get(d.get("recall", -1), "—"),
                    SOLVE_LABELS.get(d.get("application", -1), "—"),
                    d.get("due") or "—",
                ))

        def on_dbl(event):
            item = tree.focus()
            if not item:
                return
            s = subj_var.get()
            self.coach.cover(s, item, not self.coach.covered(s, item))
            self.trigger_sync(force=True)
            refresh()
            self.render()

        cb.bind("<<ComboboxSelected>>", refresh)
        tree.bind("<Double-1>", on_dbl)
        refresh()

    def show_rivals(self):
        dlg = self._modal("LOCK IN · Rival Tracker & Syllabus Diff", 820, 590)

        # Room bar
        bar = tk.Frame(dlg, bg=BG, highlightbackground=CARD_EDGE, highlightthickness=1)
        bar.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(bar, text="Name:", bg=BG, fg=WHITE).pack(side="left", padx=(8, 4), pady=8)
        e_name = tk.Entry(bar, bg=CARD, fg=WHITE, insertbackground=GREEN, width=14)
        e_name.insert(0, self.cfg.get("display_name") or "")
        e_name.pack(side="left", pady=8)
        tk.Label(bar, text="Room:", bg=BG, fg=WHITE).pack(side="left", padx=(10, 4), pady=8)
        e_room = tk.Entry(bar, bg=CARD, fg=WHITE, insertbackground=GREEN, width=16)
        e_room.insert(0, self.cfg.get("room_code") or "")
        e_room.pack(side="left", pady=8)

        status_var = tk.StringVar(value="")
        tk.Button(bar, text="New Code", bg=BTN, fg=WHITE, relief="flat",
                  command=lambda: (e_room.delete(0, "end"), e_room.insert(0, generate_room_code()))).pack(side="left", padx=6)

        def copy_rc():
            rc = e_room.get().strip().upper()
            if rc:
                dlg.clipboard_clear()
                dlg.clipboard_append(rc)
                status_var.set(f"Copied '{rc}' — send it to your friend!")

        tk.Button(bar, text="Copy", bg=BTN, fg=WHITE, relief="flat", command=copy_rc).pack(side="left", padx=(0, 6))

        nb = ttk.Notebook(dlg)
        nb.pack(fill="both", expand=True, padx=14, pady=6)

        # Tab 1: Scoreboard
        t1 = tk.Frame(nb, bg=BG)
        nb.add(t1, text="Scoreboard")
        sc_tree = ttk.Treeview(t1, columns=("name", "status", "today", "week", "green", "cov"), show="headings")
        for cid, txt, w in [("name", "Member", 120), ("status", "Status", 200), ("today", "Today (3h/4h)", 120),
                            ("week", "This Week", 90), ("green", "Green (14d)", 90), ("cov", "Covered", 110)]:
            sc_tree.heading(cid, text=txt)
            sc_tree.column(cid, width=w, anchor="w" if cid in ("name", "status") else "center")
        sc_tree.pack(fill="both", expand=True, padx=6, pady=6)

        # Tab 2: Syllabus Diff
        t2 = tk.Frame(nb, bg=BG)
        nb.add(t2, text="Syllabus Diff")
        f_row = tk.Frame(t2, bg=BG)
        f_row.pack(fill="x", padx=6, pady=6)
        flt_var = tk.StringVar(value="All syllabus topics")
        flt_map = {
            "All syllabus topics": "all",
            "Friend ahead (□ / ✓)": "friend_ahead",
            "You ahead (✓ / □)": "you_ahead",
            "Both covered (✓ / ✓)": "both",
        }
        flt_cb = ttk.Combobox(f_row, textvariable=flt_var, values=list(flt_map.keys()), state="readonly", width=28)
        flt_cb.pack(side="left")
        df_tree = ttk.Treeview(t2, columns=("subj", "topic", "you", "friend", "diff"), show="headings")
        for cid, txt, w in [("subj", "Subject", 180), ("topic", "Topic", 230), ("you", "You", 65),
                            ("friend", "Friend", 85), ("diff", "Diff", 120)]:
            df_tree.heading(cid, text=txt)
            df_tree.column(cid, width=w, anchor="center" if cid in ("you", "friend") else "w")
        df_tree.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        # Tab 3: Subject Hours
        t3 = tk.Frame(nb, bg=BG)
        nb.add(t3, text="Subject Hours")
        sh_tree = ttk.Treeview(t3, columns=("subj", "you", "friend"), show="headings")
        for cid, txt, w in [("subj", "Subject", 260), ("you", "Your Hours", 140), ("friend", "Friend Hours", 220)]:
            sh_tree.heading(cid, text=txt)
            sh_tree.column(cid, width=w, anchor="w" if cid == "subj" else "center")
        sh_tree.pack(fill="both", expand=True, padx=6, pady=6)

        tk.Label(dlg, textvariable=status_var, bg=CARD, fg=MUTED).pack(anchor="w", padx=14, pady=(0, 10))

        def populate(*_):
            me = build_payload(self.ledger, self.coach, self.running, self.break_running, self.current_task,
                               self.cfg.get("display_name") or "You")
            rivals = self.get_rivals()
            if not self.cfg.get("room_code"):
                status_var.set("Enter your Name + Room Code and click Save & Sync.")
            elif self.sync.last_error:
                status_var.set(f"Offline/error: {self.sync.last_error} · cached {format_seen(self.sync.last_sync_at)}")
            else:
                status_var.set(f"Room {self.cfg.get('room_code')} · synced {format_seen(self.sync.last_sync_at)} · {len(rivals)} friend(s)")

            for tr in (sc_tree, df_tree, sh_tree):
                for item in tr.get_children():
                    tr.delete(item)

            my_st = f"🟢 {me['topic'] or me['subject']}" if me["active"] else ("🟡 Break" if me["on_break"] else "Idle")
            sc_tree.insert("", "end", values=(
                me["name"] + " (You)", my_st,
                f"{me['today_min']:.0f}/{me['goal_min']}m" + (f" · {me['today_q']}q" if me.get("today_q") else ""),
                f"{me['week_min']/60:.1f}h" + (f" · {me['week_q']}q" if me.get("week_q") else ""),
                f"{me['earned_14d']} / 14", f"{len(me['covered'])} ({len(me['verified'])} ★)",
            ))
            for rv in rivals:
                st = f"🟢 {rv.get('topic') or rv.get('subject')}" if is_live(rv) else f"Seen {format_seen(rv.get('updated_at'))}"
                rt = rv.get("today_min", 0) if rv.get("day") == me["day"] else 0
                rtq = rv.get("today_q", 0) if rv.get("day") == me["day"] else 0
                rwq = rv.get("week_q", 0)
                sc_tree.insert("", "end", values=(
                    rv.get("name", "Friend"), st,
                    f"{rt:.0f}/{rv.get('goal_min', 180)}m" + (f" · {rtq}q" if rtq else ""),
                    f"{rv.get('week_min', 0)/60:.1f}h" + (f" · {rwq}q" if rwq else ""),
                    f"{rv.get('earned_14d', 0)} / 14", f"{len(rv.get('covered') or [])} ({len(rv.get('verified') or [])} ★)",
                ))

            flt = flt_map.get(flt_var.get(), "all")
            my_cov, my_ver = set(me["covered"]), set(me["verified"])
            for s in self.cfg["subjects"]:
                if s == "Mixed PYQs / Mock Test":
                    continue
                for tp in self.cfg.get("topics", {}).get(s, []):
                    if " / " in tp:
                        continue
                    k = s + "\n" + tp
                    yc, yv = k in my_cov, k in my_ver
                    f_marks, any_fc = [], False
                    for rv in rivals:
                        rc = k in set(rv.get("covered") or [])
                        rver = k in set(rv.get("verified") or [])
                        if rc:
                            any_fc = True
                        if rc or rver:
                            mk = "✓★" if (rc and rver) else ("✓" if rc else "★")
                            f_marks.append(mk if len(rivals) == 1 else f"{rv.get('name','')[:6]}:{mk}")
                    if flt == "friend_ahead" and not (any_fc and not yc):
                        continue
                    if flt == "you_ahead" and not (yc and not any_fc):
                        continue
                    if flt == "both" and not (yc and any_fc):
                        continue
                    ym = "✓★" if (yc and yv) else ("✓" if yc else ("★" if yv else "□"))
                    fm = ", ".join(f_marks) if f_marks else "□"
                    tag = "Both" if (yc and any_fc) else ("Friend ahead" if any_fc else ("You ahead" if yc else "—"))
                    df_tree.insert("", "end", values=(s, tp, ym, fm, tag))

            my_sm = me.get("subject_min") or {}
            for s in self.cfg["subjects"]:
                if s == "Mixed PYQs / Mock Test":
                    continue
                ym = my_sm.get(s, 0)
                fparts = []
                for rv in rivals:
                    fm = (rv.get("subject_min") or {}).get(s, 0)
                    if fm or len(rivals) == 1:
                        fparts.append(f"{fm/60:.1f}h" if len(rivals) == 1 else f"{rv.get('name','')[:6]} {fm/60:.1f}h")
                sh_tree.insert("", "end", values=(s, f"{ym/60:.1f} h", ", ".join(fparts) if fparts else "—"))

        def save_sync():
            nm = e_name.get().strip()[:40]
            rc = e_room.get().strip().upper()[:32]
            if not nm or len(rc) < 4:
                status_var.set("Enter your name and a room code (4+ chars).")
                return
            mid = make_member_id(nm, self.cfg.get("member_id") or "")
            self.ledger.save_settings(display_name=nm, room_code=rc, member_id=mid, sync_enabled=True)
            payload = build_payload(self.ledger, self.coach, self.running, self.break_running, self.current_task, nm)
            ok, err = self.sync.sync_once(rc, mid, payload, sync_url=self.cfg.get("sync_url"))
            status_var.set("Synced!" if ok else f"Sync error: {err}")
            populate()
            self.render()

        tk.Button(bar, text="Save & Sync", bg=GREEN, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                  relief="flat", padx=10, command=save_sync).pack(side="right", padx=8, pady=6)
        flt_cb.bind("<<ComboboxSelected>>", populate)
        populate()

    def show_settings(self):
        dlg = self._modal("LOCK IN · Settings", 450, 380)
        frm = tk.Frame(dlg, bg=CARD)
        frm.pack(fill="both", expand=True, padx=16, pady=14)

        def row(r, lbl, widget):
            tk.Label(frm, text=lbl, bg=CARD, fg=WHITE).grid(row=r, column=0, sticky="w", pady=6)
            widget.grid(row=r, column=1, sticky="ew", padx=(10, 0), pady=6)

        e_name = tk.Entry(frm, bg=BG, fg=WHITE, insertbackground=GREEN)
        e_name.insert(0, self.cfg.get("display_name") or "")
        row(0, "Display Name", e_name)

        e_room = tk.Entry(frm, bg=BG, fg=WHITE, insertbackground=GREEN)
        e_room.insert(0, self.cfg.get("room_code") or "")
        row(1, "Shared Room Code", e_room)

        e_date = tk.Entry(frm, bg=BG, fg=WHITE, insertbackground=GREEN)
        e_date.insert(0, self.cfg.get("target", "2028-02-05"))
        row(2, "Exam Date (YYYY-MM-DD)", e_date)

        e_goal = tk.Spinbox(frm, from_=60, to=240, increment=15, bg=BG, fg=WHITE)
        e_goal.delete(0, "end")
        e_goal.insert(0, str(min(240, self.cfg.get("goal_minutes", 180))))
        row(3, "Daily Target (max 240m)", e_goal)

        e_url = tk.Entry(frm, bg=BG, fg=WHITE, insertbackground=GREEN)
        e_url.insert(0, self.cfg.get("pyq_url") or "https://www.gatetech.in/gate/pyq")
        row(4, "GateTech PYQ URL", e_url)

        hud_var = tk.BooleanVar(value=bool(self.cfg.get("hud_enabled", True)))
        tk.Checkbutton(frm, text="Auto-show floating HUD during study & breaks", variable=hud_var,
                       bg=CARD, fg=WHITE, selectcolor=BTN_HOVER).grid(row=5, column=0, columnspan=2, sticky="w", pady=6)

        top_var = tk.BooleanVar(value=bool(self.cfg.get("pinned", False)))
        tk.Checkbutton(frm, text="Keep main widget above other windows", variable=top_var,
                       bg=CARD, fg=WHITE, selectcolor=BTN_HOVER).grid(row=6, column=0, columnspan=2, sticky="w", pady=4)
        frm.columnconfigure(1, weight=1)

        def save():
            try:
                tdate = str(date.fromisoformat(e_date.get().strip()))
            except ValueError:
                messagebox.showerror("Invalid Date", "Use YYYY-MM-DD format.", parent=dlg)
                return
            nm = e_name.get().strip()[:40]
            rc = e_room.get().strip().upper()[:32]
            mid = make_member_id(nm or "Student", self.cfg.get("member_id") or "") if rc else (self.cfg.get("member_id") or "")
            try:
                g = max(60, min(240, int(e_goal.get())))
            except ValueError:
                g = 180
            self.ledger.save_settings(
                display_name=nm, room_code=rc, member_id=mid, target=tdate, goal_minutes=g,
                pyq_url=e_url.get().strip() or "https://www.gatetech.in/gate/pyq",
                hud_enabled=hud_var.get(), pinned=top_var.get(),
            )
            try:
                self.root.attributes("-topmost", top_var.get())
            except tk.TclError:
                pass
            dlg.destroy()
            self.trigger_sync(force=True)
            self.render()

        tk.Button(dlg, text="Save", bg=GREEN, fg=GREEN_DARK, font=("TkDefaultFont", 10, "bold"),
                  relief="flat", padx=20, pady=6, command=save).pack(pady=10)

    def export_csv(self):
        self.flush()
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="gate-study-history.csv")
        if path:
            self.ledger.export(path)
            self.set_message("Exported CSV.")
            self.render()

    def quit_app(self):
        self.break_running = False
        self.pause()
        try:
            self.ledger.save_settings(x=self.root.winfo_x(), y=self.root.winfo_y())
        except tk.TclError:
            pass
        self.ledger.close()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    LockInDesktop().run()
