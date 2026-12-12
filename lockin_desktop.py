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
from study_coach import Coach, KINDS, REASONS, RECALL_LABELS, SOLVE_LABELS, DIFFICULTY_LABELS, BREAK_MINUTES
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
RED = "#f06868"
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
    """Always-on-top compact pill showing increasing timer, calm red overtime light & live rival."""
    W, H = 446, 50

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
        is_paused = self.app.has_paused_session()
        active = self.app.running or self.app.break_running or is_paused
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
        is_paused = (not is_run and not is_brk and app.has_paused_session())
        is_ot = app.is_overtime()
        is_brk_ot = app.is_break_overtime()
        alert = is_ot or is_brk_ot
        accent = RED if alert else (AMBER if (is_brk or is_paused) else (GREEN if is_run else MUTED))

        rounded_rect(c, 1, 1, self.W - 1, self.H - 1, r=12, fill="#1a1112" if alert else CARD,
                     outline=accent if (is_run or is_brk or is_paused or alert) else CARD_EDGE, width=1.4 if alert else 1.2)
        if alert:
            c.create_oval(6, 14, 24, 32, fill="#3c1b1d", outline="")
            c.create_oval(10, 18, 20, 28, fill="#ff6b6b", outline="")
        else:
            c.create_oval(10, 18, 19, 27, fill=accent, outline="")

        if is_brk_ot:
            mode = f"BREAK · {int(app.break_total//60)}M UP"
            clock = fmt_clock(app.break_elapsed(), countdown=False)
            frac = 1.0
        elif is_brk:
            mode = f"BREAK · {int(app.break_total//60)}M"
            clock = fmt_clock(app.break_elapsed(), countdown=False)
            frac = max(0.0, min(1.0, app.break_elapsed() / max(1.0, app.break_total)))
        elif is_ot:
            kind = app.current_task["kind"] if app.current_task else "study"
            sk = {"pyq": "PYQ", "recall": "RECALL", "learn": "LECTURE"}.get(kind, "TIME")
            mode = f"{sk} · {int(app.task_target//60)}M UP"
            clock = fmt_clock(app.elapsed, countdown=False)
            frac = 1.0
        elif is_run:
            kind = app.current_task["kind"] if app.current_task else "study"
            sk = {"pyq": "PYQ", "recall": "RECALL", "learn": "LECTURE", "practice": "PRACTICE"}.get(kind, "FOCUS")
            mode = f"{sk} · {int(app.task_target//60)}M" if app.task_target else sk
            clock = fmt_clock(app.elapsed, countdown=False)
            if app.task_target:
                frac = max(0.0, min(1.0, app.elapsed / max(1.0, app.task_target)))
            else:
                goal_sec = max(3600, app.coach.budget(app.ledger.now().date()) * 60)
                frac = max(0.0, min(1.0, app.ledger.total() / goal_sec))
        elif is_paused:
            ps = app.paused_session
            tgt = ps.get("target")
            mode = f"PAUSED · {int(tgt//60)}M" if tgt else "PAUSED"
            clock = fmt_clock(ps["elapsed"], countdown=False)
            if tgt:
                frac = max(0.0, min(1.0, ps["elapsed"] / max(1.0, tgt)))
            else:
                goal_sec = max(3600, app.coach.budget(app.ledger.now().date()) * 60)
                frac = max(0.0, min(1.0, app.ledger.total() / goal_sec))
        else:
            mode = "READY"
            clock = fmt_clock(app.elapsed, countdown=False)
            goal_sec = max(3600, app.coach.budget(app.ledger.now().date()) * 60)
            frac = max(0.0, min(1.0, app.ledger.total() / goal_sec))

        c.create_text(27, 11, text=mode, anchor="w", fill=accent, font=("TkDefaultFont", 7, "bold"))
        c.create_text(27, 29, text=clock, anchor="w", fill=RED if alert else (AMBER if (is_brk or is_paused) else (WHITE if is_run else MUTED)),
                      font=("TkFixedFont", 12, "bold"))
        c.create_line(126, 9, 126, 37, fill=CARD_EDGE, width=1)

        rivals = app.get_rivals()
        live_rv = next((r for r in rivals if is_live(r)), None)
        max_chars = 28
        if live_rv:
            rname = (live_rv.get("name") or "Rival").strip().split()[0][:9]
            rounded_rect(c, 282, 6, 358, 23, r=6, fill="#193327", outline="")
            c.create_text(320, 14, text=f"● {rname}", fill=GREEN, font=("TkDefaultFont", 7, "bold"))
            self._hits.append((282, 6, 358, 23, app.show_rivals))
            max_chars = 18

        subject = app.cfg.get("subject", "")
        topic = app.cfg.get("topic", "")
        leaf, parent = split_topic(topic)
        today_min = int(app.ledger.total() // 60)
        budget_min = app.coach.budget(app.ledger.now().date())

        if is_brk_ot:
            p_txt, s_txt, s_col = "Break finished", "Click ▶ for next task", RED
        elif is_brk:
            p_txt, s_txt, s_col = "Break · stand up", "Not counted as study time", AMBER
        elif is_ot:
            p_txt = (leaf or short_subj(subject) or "Time limit hit")[:max_chars]
            s_txt, s_col = "Time up · finish & log when ready", RED
        elif is_paused:
            p_txt = (leaf or short_subj(subject) or "Paused")[:max_chars]
            s_txt, s_col = "Paused · click ▶ to resume same session", AMBER
        else:
            p_txt = (leaf or subject or "Choose subtopic")[:max_chars]
            if parent:
                s_txt, s_col = f"{short_subj(subject)} · {parent}"[:34], MUTED
            elif 30 <= today_min < 60:
                s_txt, s_col = f"{short_subj(subject)} · {60 - today_min}m to green!", GREEN
            else:
                s_txt, s_col = f"{short_subj(subject)} · {today_min}/{budget_min}m today", MUTED

        c.create_text(135, 15, text=p_txt, anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
        c.create_text(135, 31, text=s_txt, anchor="w", fill=s_col, font=("TkDefaultFont", 7))

        # Action buttons
        if is_brk_ot:
            b1_lbl, b1_act = "▶", app.finish_break_and_next
        elif is_brk:
            b1_lbl, b1_act = "⏭", app.skip_break
        elif is_ot:
            b1_lbl, b1_act = "✓", app.hud_toggle
        elif is_run:
            b1_lbl, b1_act = "Ⅱ", app.hud_toggle
        else:
            b1_lbl, b1_act = "▶", app.hud_toggle
        rounded_rect(c, 366, 10, 398, 37, r=6, fill=BTN, outline=accent, width=1)
        c.create_text(382, 23, text=b1_lbl, fill=accent, font=("TkDefaultFont", 9, "bold"))
        self._hits.append((366, 10, 398, 37, b1_act))

        rounded_rect(c, 404, 10, 434, 37, r=6, fill=BTN, outline="")
        c.create_text(419, 23, text="×", fill=WHITE, font=("TkDefaultFont", 10, "bold"))
        self._hits.append((404, 10, 434, 37, self._dismiss))

        # Bottom progress bar
        c.create_rectangle(12, 43, self.W - 12, 46, fill=HEAT_COLORS[0], outline="")
        if frac > 0.002:
            c.create_rectangle(12, 43, 12 + max(3, (self.W - 24) * frac), 46, fill=accent, outline="")

    def _dismiss(self):
        if self.app.cfg.get("hud_pinned", False):
            self.app.ledger.save_settings(hud_pinned=False)
        if self.app.running or self.app.break_running or self.app.has_paused_session():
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
    W, FULL_H, MINI_H = 356, 792, 346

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
        self.paused_session = None
        self.manual_topic_override = False
        self.task_target = None
        self.current_task = None
        self.break_running = False
        self.break_remaining = 0.0
        self.break_overtime = 0.0
        self.break_stage = "recall_break"
        self.break_total = float(BREAK_MINUTES * 60)
        self.break_notified = False
        self.overtime_notified = False
        self.break_overtime_notified = False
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

    def is_overtime(self) -> bool:
        return bool(self.running and self.task_target and self.elapsed >= self.task_target)

    def is_break_overtime(self) -> bool:
        return bool(self.break_running and self.break_overtime > 0.01)

    def break_elapsed(self) -> float:
        return max(0.0, self.break_total - self.break_remaining) + self.break_overtime

    def is_alert_active(self) -> bool:
        return self.is_overtime() or self.is_break_overtime()

    def has_paused_session(self) -> bool:
        if not self.paused_session:
            return False
        if self.paused_session.get("day") != str(self.ledger.now().date()):
            self.paused_session = None
            self.ledger.paused_id = None
            return False
        return True

    def finalize_paused(self):
        if self.paused_session:
            self.paused_session = None
            self.ledger.paused_id = None
            self.elapsed = 0.0
            self.current_task = None
            self.task_target = None

    def next_step(self):
        plan = self.coach.plan()
        return next((t for t in plan.get("tasks", []) if t.get("startable", True)), None)

    def effective_learn_target(self, task):
        if not task or task.get("kind") != "learn":
            return (task.get("subject", "") if task else "", task.get("topic", "") if task else "", False)
        if self.manual_topic_override and self.cfg.get("subject"):
            us, ut = self.cfg["subject"], self.cfg.get("topic", "")
            if (us, ut) != (task.get("subject"), task.get("topic")):
                return us, ut, True
        return task.get("subject", ""), task.get("topic", ""), False

    def use_scheduled_topic(self):
        self.manual_topic_override = False
        task = self.next_step()
        if task and task.get("subject"):
            self._select_subject_topic(task["subject"], task.get("topic", ""), user=False)
        self.set_message("Returned to scheduled topic.")
        self.render()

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
        alert = self.is_alert_active()
        rounded_rect(c, 6, 6, self.W - 6, 102, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        uname = (self.cfg.get("display_name") or "").strip()
        c.create_text(20, 20, text="● LOCK IN", anchor="w", fill=RED if alert else (AMBER if self.break_running else GREEN),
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

        # ── Timer + Unified Daily Flow card (y=108..296) ──
        plan = self.coach.plan()
        pending = plan["pending"]
        task = next((t for t in plan["tasks"] if t.get("startable", True)), None)
        rounded_rect(c, 6, 108, self.W - 6, 296, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        subject = self.cfg["subject"]
        topic = self.cfg.get("topic", "")
        self._btn(18, 117, self.W - 36, 25, f"{subject}  ▾", self._open_subject_menu)
        self._btn(18, 146, self.W - 36, 23, f"↳  {topic or 'Choose subtopic'}  ▾", self._open_topic_menu)

        is_ot = self.is_overtime()
        is_brk_ot = self.is_break_overtime()
        is_paused = (not self.running and not self.break_running and self.has_paused_session())
        if is_brk_ot:
            cap_txt, cap_col = f"● BREAK · {int(self.break_total//60)}M OVER", RED
            clk_txt, clk_col = fmt_clock(self.break_elapsed(), countdown=False), RED
        elif self.break_running:
            cap_txt, cap_col = f"BREAK · {int(self.break_total//60)}M LIMIT", AMBER
            clk_txt, clk_col = fmt_clock(self.break_elapsed(), countdown=False), AMBER
        elif is_ot:
            kl = KINDS.get(self.current_task["kind"], "Focus").upper() if self.current_task else "TIME UP"
            cap_txt, cap_col = f"● {kl} · {int(self.task_target//60)}M HIT", RED
            clk_txt, clk_col = fmt_clock(self.elapsed, countdown=False), RED
        elif self.running and self.task_target and self.current_task:
            cap_txt, cap_col = f"{KINDS.get(self.current_task['kind'], 'Focus').upper()} · {int(self.task_target//60)}M GOAL", GREEN
            clk_txt, clk_col = fmt_clock(self.elapsed, countdown=False), WHITE
        elif self.running:
            cap_txt, cap_col = "RECORDING", GREEN
            clk_txt, clk_col = fmt_clock(self.elapsed, countdown=False), WHITE
        elif is_paused:
            ps = self.paused_session
            kl = KINDS.get(ps.get("activity", "study"), "Focus").upper()
            cap_txt, cap_col = f"PAUSED · {kl}", AMBER
            clk_txt, clk_col = fmt_clock(ps["elapsed"], countdown=False), AMBER
        else:
            cap_txt, cap_col = "READY WHEN YOU ARE", MUTED
            clk_txt, clk_col = fmt_clock(self.elapsed, countdown=False), WHITE

        c.create_text(20, 179, text=cap_txt, anchor="w", fill=cap_col, font=("TkDefaultFont", 7, "bold"))
        c.create_text(20, 200, text=clk_txt, anchor="w", fill=clk_col, font=("TkFixedFont", 19, "bold"))
        c.create_line(174, 174, 174, 214, fill=CARD_EDGE, width=1)

        leaf, parent = split_topic(topic)
        if is_brk_ot:
            c.create_text(183, 179, text="BREAK FINISHED", anchor="w", fill=RED, font=("TkDefaultFont", 7, "bold"))
            c.create_text(183, 194, text="Ready to resume", anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            c.create_text(183, 209, text="Click START NEXT", anchor="w", fill=RED, font=("TkDefaultFont", 7))
        elif self.break_running:
            nxt_lbl = "Recall" if self.break_stage == "pyq_break" else "Lectures"
            c.create_text(183, 179, text=f"{int(self.break_total//60)}-MIN BREAK", anchor="w", fill=AMBER, font=("TkDefaultFont", 7, "bold"))
            c.create_text(183, 194, text="Stand up & hydrate", anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            c.create_text(183, 209, text=f"Next: {nxt_lbl}", anchor="w", fill=AMBER, font=("TkDefaultFont", 7))
        elif is_ot:
            c.create_text(183, 179, text="TIME LIMIT HIT", anchor="w", fill=RED, font=("TkDefaultFont", 7, "bold"))
            c.create_text(183, 194, text=(leaf or short_subj(subject))[:20], anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            c.create_text(183, 209, text="Finish & log when ready", anchor="w", fill=RED, font=("TkDefaultFont", 7))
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
                               fill=RED if alert else (GREEN if total >= 3600 else "#459e73"), outline="")
        mx = bx1 + (bx2 - bx1) * min(1.0, 3600 / denom)
        c.create_line(mx, by - 2, mx, by + 6, fill=WHITE, width=1.4)

        # Unified daily flow strip (y=231..251)
        if pending:
            st_txt, st_col, sb_lbl, sb_act, sb_acc = f"LOG PENDING · {KINDS.get(pending['activity'], 'Session')}", AMBER, "PLAN", self.show_plan, None
        elif is_ot:
            st_txt, st_col, sb_lbl, sb_act, sb_acc = "● Time limit hit · saving overtime", RED, "PLAN", self.show_plan, None
        elif is_brk_ot:
            st_txt, st_col, sb_lbl, sb_act, sb_acc = "● Break done · click START NEXT", RED, "SKIP ⏭", self.skip_break, AMBER
        elif self.break_running:
            st_txt, st_col, sb_lbl, sb_act, sb_acc = "Break active · 0m logged", AMBER, "SKIP ⏭", self.skip_break, AMBER
        elif self.running:
            kl = KINDS.get(self.current_task["kind"], "Focus") if self.current_task else "Free Focus"
            st_txt, st_col, sb_lbl, sb_act, sb_acc = f"Active · {kl} ({today_min}/{budget_min}m)", GREEN, "PYQ ↗", self.open_gatetech_pyqs, None
        elif is_paused:
            st_txt, st_col, sb_lbl, sb_act, sb_acc = "Paused · Resume same session", AMBER, "PLAN", self.show_plan, None
        elif task:
            nk = task.get("kind")
            if nk == "pyq":
                bm = plan.get("bookmarks", 0)
                st_txt = f"NEXT · {task['minutes']}m PYQ" + (f" · {bm} BM" if bm else " (GateTech)")
                st_col, sb_lbl, sb_act, sb_acc = GREEN, "SKIP ⏭", self.skip_current_step, None
            elif nk == "break":
                st_txt, st_col, sb_lbl, sb_act, sb_acc = f"NEXT · {task['minutes']}m Break", AMBER, "SKIP ⏭", self.skip_current_step, AMBER
            elif nk == "recall":
                st_txt, st_col, sb_lbl, sb_act, sb_acc = f"NEXT · {task['minutes']}m Recall · {split_topic(task['topic'])[0]}", GREEN, "SKIP ⏭", self.skip_current_step, None
            else:
                ls, lt, is_man = self.effective_learn_target(task)
                st_name = split_topic(lt)[0] or short_subj(ls)
                if is_man:
                    st_txt, st_col, sb_lbl, sb_act, sb_acc = f"YOUR PICK · Lecture · {st_name}", GREEN, "↺ PLAN", self.use_scheduled_topic, None
                else:
                    dl_tag = f" · {task['days_to_deadline']}d" if task.get("days_to_deadline") is not None else ""
                    st_txt, st_col, sb_lbl, sb_act, sb_acc = f"NEXT · Lecture · {st_name}{dl_tag}", GREEN, "PLAN", self.show_plan, None
        else:
            st_txt, st_col, sb_lbl, sb_act, sb_acc = "Daily flow done · Free focus ready", MUTED, "PLAN", self.show_plan, None
        c.create_text(20, 241, text=st_txt[:34], anchor="w", fill=st_col, font=("TkDefaultFont", 7.5, "bold"))
        self._btn(272, 231, 64, 20, sb_lbl, sb_act, accent=sb_acc)

        if is_brk_ot:
            self._btn(20, 256, 214, 32, "▶  START NEXT", self.finish_break_and_next, primary=True, accent=RED)
        elif self.break_running:
            self._btn(20, 256, 214, 32, "⏭  SKIP BREAK", self.skip_break, primary=True, accent=AMBER)
        elif is_ot:
            self._btn(20, 256, 214, 32, "✓  FINISH & LOG", self.toggle, primary=True, accent=RED)
        elif self.running:
            self._btn(20, 256, 214, 32, "Ⅱ  PAUSE & LOG", self.toggle, primary=True)
        elif is_paused:
            self._btn(20, 256, 214, 32, "▶  RESUME SESSION", self.resume_paused, primary=True, accent=GREEN)
        elif pending:
            self._btn(20, 256, 214, 32, "★  LOG LAST SESSION", self.rate_session, primary=True, accent=AMBER)
        elif task:
            nk = task.get("kind")
            if nk == "pyq":
                pl, pa = f"▶  START PYQ · {task['minutes']}M", GREEN
            elif nk == "break":
                pl, pa = f"▶  START {task['minutes']}M BREAK", AMBER
            elif nk == "recall":
                pl, pa = f"▶  RECALL · {task['minutes']}M", GREEN
            else:
                pl, pa = "▶  START LECTURE", GREEN
            self._btn(20, 256, 214, 32, pl, self.toggle, primary=True, accent=pa)
        else:
            self._btn(20, 256, 214, 32, "▶  START FOCUS", self.toggle, primary=True)

        if is_paused:
            self._btn(242, 256, 94, 32, "✓ FINISH", self.finish_paused, accent=AMBER)
        elif self.compact:
            self._btn(242, 256, 94, 32, "PLAN", self.show_plan)
        else:
            self._btn(242, 256, 94, 32, "RATE", self.rate_session)

        me_summary = build_payload(self.ledger, self.coach, self.running, self.break_running,
                                   self.current_task, self.cfg.get("display_name") or "You")
        if self.compact:
            # ── Compact Live Rival Strip (y=302..340) ──
            rounded_rect(c, 6, 302, self.W - 6, 340, r=12, fill=CARD, outline=CARD_EDGE, width=1)
            if rivals:
                rv = live_rivals[0] if live_rivals else rivals[0]
                rname = (rv.get("name") or "Friend").strip().split()[0][:12]
                my_t = int(me_summary["today_min"])
                rv_t = int(rv.get("today_min", 0)) if rv.get("day") == str(today) else 0
                if is_live(rv):
                    rsub = split_topic(rv.get("topic", ""))[0] or short_subj(rv.get("subject", ""))
                    c.create_text(20, 314, text=f"● {rname.upper()} LIVE · {rsub}"[:32], anchor="w", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
                    c.create_text(20, 329, text=f"You {my_t}m · {rname} {rv_t}m today", anchor="w", fill=WHITE, font=("TkDefaultFont", 7.5))
                    self._btn(282, 311, 54, 20, "VS ↗", self.show_rivals, accent=GREEN)
                else:
                    c.create_text(20, 314, text=f"VS {rname.upper()} · seen {format_seen(rv.get('updated_at'))}", anchor="w", fill=MUTED, font=("TkDefaultFont", 8, "bold"))
                    c.create_text(20, 329, text=f"You {my_t}m · {rname} {rv_t}m today", anchor="w", fill=MUTED, font=("TkDefaultFont", 7.5))
                    self._btn(282, 311, 54, 20, "VS ↗", self.show_rivals)
            else:
                c.create_text(20, 321, text="RIVAL TRACKER · Click to link room", anchor="w", fill=MUTED, font=("TkDefaultFont", 8, "bold"))
                self._btn(282, 311, 54, 20, "VS ↗", self.show_rivals)
            self._hits.append((10, 302, self.W - 10, 340, self.show_rivals))
            self.hud.sync_visibility()
            return

        # ── Daily Ritual Coach Card (y=302..412) ──
        rounded_rect(c, 6, 302, self.W - 6, 412, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        due_count = plan.get("due_count", 0)
        bm_count = plan.get("bookmarks", 0)
        if pending:
            r_title, r_name, r_sub = "LOG THE LAST SESSION", pending["topic"] or KINDS.get(pending["activity"], "PYQ"), "Difficulty & bookmarks (PYQ) or quick rating."
            p_lbl, p_acc, p_act = "LOG NOW", AMBER, self.rate_session
        elif is_brk_ot:
            r_title = "● BREAK OVER · READY FOR NEXT"
            r_name = f"{fmt_clock(self.break_elapsed())} / {int(self.break_total//60)}m · not counted"
            r_sub = "Click START NEXT when ready."
            p_lbl, p_acc, p_act = "▶ START NEXT", RED, self.finish_break_and_next
        elif self.break_running:
            r_title = "BREAK IN PROGRESS · NOT COUNTED"
            r_name = f"{fmt_clock(self.break_elapsed())} / {int(self.break_total//60)}m · stand up"
            r_sub = "Steady red light turns on when limit hits."
            p_lbl, p_acc, p_act = "⏭ SKIP BREAK", AMBER, self.skip_break
        elif is_ot:
            r_title = "● TIME LIMIT HIT · OVERTIME"
            r_name = f"{fmt_clock(self.elapsed)} / {int(self.task_target//60)}m · finish calmly"
            r_sub = "Click FINISH & LOG when done."
            p_lbl, p_acc, p_act = "✓ FINISH & LOG", RED, self.toggle
        elif task:
            k = task.get("kind")
            if k == "pyq":
                r_title = f"NEXT · {task['minutes']} MIN · GATETECH PYQS"
                r_name = f"Timed {task['minutes']}m PYQ session"
                r_sub = f"{bm_count} bookmarked on GateTech · red light at {task['minutes']}m." if bm_count else f"Opens gatetech.in · red light at {task['minutes']}m."
                p_lbl, p_acc = f"▶ {task['minutes']}M PYQ", GREEN
            elif k == "break":
                r_title, r_name, r_sub = f"NEXT · {task['minutes']} MIN · BREAK", task.get("display") or "Break · timer only", "Stand up & stretch · 0 min logged."
                p_lbl, p_acc = f"▶ {task['minutes']}M BREAK", AMBER
            elif k == "recall":
                r_title, r_name, r_sub = f"NEXT · {task['minutes']} MIN · RECALL", task["topic"], f"{short_subj(task['subject'])} · {task['why']}"
                p_lbl, p_acc = f"▶ {task['minutes']}M RECALL", GREEN
            else:
                ls, lt, is_man = self.effective_learn_target(task)
                if is_man:
                    r_title = f"YOUR PICK · {task['minutes']} MIN · LECTURE"
                    r_name = lt or ls
                    r_sub = f"{short_subj(ls)} · Plan next: {task['topic']}"
                else:
                    dl_s = f" · DUE {date.fromisoformat(task['deadline']).strftime('%d %b').upper()}" if task.get("deadline") else ""
                    r_title = f"NEXT · {task['minutes']} MIN · LECTURE{dl_s}"
                    r_name = task["topic"]
                    r_sub = f"{short_subj(task['subject'])} · {task['why']}"
                p_lbl, p_acc = "▶ LECTURE", GREEN
            p_act = self.coach_next
        else:
            r_title = "OFF TODAY" if plan["off"] else "DAILY FLOW COMPLETE"
            r_name = "No remaining required steps today."
            r_sub = "Restore skipped steps anytime in PLAN."
            p_lbl, p_acc, p_act = "PLAN", GREEN, self.show_plan

        c.create_text(20, 316, text=r_title[:32], anchor="w", fill=p_acc, font=("TkDefaultFont", 8, "bold"))
        if bm_count:
            self._btn(224 if due_count else 282, 308, 52, 19, f"{bm_count} BM", self.show_plan, accent=GREEN)
        if due_count:
            self._btn(282, 308, 54, 19, f"{due_count} DUE", self.show_plan, accent=AMBER)
        c.create_text(20, 337, text=r_name[:34], anchor="w", fill=WHITE, font=("TkDefaultFont", 10, "bold"))
        c.create_text(20, 355, text=r_sub[:48], anchor="w", fill=MUTED, font=("TkDefaultFont", 8))
        self._btn(20, 376, 118, 26, p_lbl, p_act, primary=True, accent=p_acc)
        if not pending and not self.running and not self.break_running and task and task.get("skippable"):
            self._btn(144, 376, 56, 26, "SKIP ⏭", self.skip_current_step)
            self._btn(206, 376, 56, 26, "PLAN", self.show_plan)
            self._btn(268, 376, 68, 26, "PYQ ↗", self.open_gatetech_pyqs)
        else:
            self._btn(144, 376, 56, 26, "PLAN", self.show_plan)
            self._btn(206, 376, 52, 26, "PYQ ↗", self.open_gatetech_pyqs)
            cov = self.coach.covered(subject, topic)
            self._btn(264, 376, 72, 26, ("✓ " if cov else "□ ") + "Cov", self.toggle_covered)

        # ── Always-Visible Rival Card (y=418..510) ──
        rounded_rect(c, 6, 418, self.W - 6, 510, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        all_days = self.ledger.days()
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
            c.create_text(20, 432, text=hdr_txt[:34], anchor="w", fill=hdr_col, font=("TkDefaultFont", 8, "bold"))
            self._btn(282, 424, 54, 19, "DIFF ↗", self.show_rivals, accent=GREEN if is_live(rv) else None)

            my_t = int(me_summary["today_min"])
            my_wk = me_summary["week_min"] / 60.0
            rv_t = int(rv.get("today_min", 0)) if rv.get("day") == str(today) else 0
            rv_wk = float(rv.get("week_min", 0)) / 60.0
            c.create_text(20, 451, text=f"YOU {my_t}m · {my_wk:.1f}h wk", anchor="w", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
            c.create_text(182, 451, text=f"{rname.upper()} {rv_t}m · {rv_wk:.1f}h wk", anchor="w", fill=AMBER, font=("TkDefaultFont", 8, "bold"))

            for bx, val_m, bcol in [(20, my_t, GREEN), (182, rv_t, AMBER)]:
                bw = 152
                c.create_rectangle(bx, 461, bx + bw, 465, fill=HEAT_COLORS[0], outline="")
                rf = max(0.0, min(1.0, val_m / 240.0))
                if rf > 0.005:
                    c.create_rectangle(bx, 461, bx + max(4, bw * rf), 465, fill=bcol, outline="")
                tx = bx + bw * (180.0 / 240.0)
                c.create_line(tx, 459, tx, 467, fill=WHITE, width=1)

            f_ahead, y_ahead, both_cnt = syllabus_diff_summary(me_summary["covered"], rv.get("covered") or [])
            my_rcov = len([k for k in me_summary["covered"] if " / " not in k.split("\n", 1)[-1]])
            rv_rcov = len([k for k in (rv.get("covered") or []) if " / " not in k.split("\n", 1)[-1]])
            c.create_text(20, 479, text=f"SYLLABUS  You {my_rcov} · {rname} {rv_rcov}  ·  14d green: {me_summary['earned_14d']} vs {rv.get('earned_14d', 0)}",
                          anchor="w", fill=WHITE, font=("TkDefaultFont", 7.5))
            if f_ahead:
                shown = ", ".join(f_ahead[:3]) + (f" +{len(f_ahead)-3}" if len(f_ahead) > 3 else "")
                c.create_text(20, 496, text=f"{rname} ahead: {shown}"[:46], anchor="w", fill=AMBER, font=("TkDefaultFont", 8, "bold"))
            elif y_ahead:
                shown = ", ".join(y_ahead[:3]) + (f" +{len(y_ahead)-3}" if len(y_ahead) > 3 else "")
                c.create_text(20, 496, text=f"You lead: {shown}"[:46], anchor="w", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
            else:
                c.create_text(20, 496, text=f"Syllabus tied ({both_cnt} shared) · click for full diff", anchor="w", fill=MUTED, font=("TkDefaultFont", 7.5))
        else:
            rc = (self.cfg.get("room_code") or "").strip()
            c.create_text(20, 434, text=f"RIVAL ROOM · {rc}" if rc else "RIVAL TRACKER · NOT LINKED",
                          anchor="w", fill=GREEN if rc else MUTED, font=("TkDefaultFont", 8, "bold"))
            self._btn(278, 425, 58, 20, "OPEN ↗", self.show_rivals, accent=GREEN if rc else None)
            c.create_text(20, 458, text="Waiting for friend to sync…" if rc else "Enter a Room Code to race head-to-head",
                          anchor="w", fill=WHITE, font=("TkDefaultFont", 9, "bold"))
            c.create_text(20, 480, text="Hours, weekly race & syllabus diff show here automatically.",
                          anchor="w", fill=MUTED, font=("TkDefaultFont", 7.5))
        self._hits.append((10, 418, self.W - 10, 510, self.show_rivals))

        # ── Heatmap Card (y=516..644) ──
        rounded_rect(c, 6, 516, self.W - 6, 644, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        active_days = sum(1 for d, s in all_days.items() if shade(s) > 0 and str(today - timedelta(days=181)) <= d <= str(today))
        c.create_text(20, 530, text="SHOW UP. LEAVE A MARK.", anchor="w", fill=MUTED, font=("TkDefaultFont", 8, "bold"))
        c.create_text(self.W - 20, 530, text=f"{active_days} earned days", anchor="e", fill=GREEN, font=("TkDefaultFont", 8, "bold"))
        start = today - timedelta(days=today.weekday() + 25 * 7)
        prev_m = None
        for col in range(26):
            dt = start + timedelta(days=col * 7)
            if dt.month != prev_m:
                c.create_text(44 + col * 11, 545, text=dt.strftime("%b"), anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
                prev_m = dt.month
            for row in range(7):
                day = dt + timedelta(days=row)
                x, y = 44 + col * 11, 556 + row * 8.8
                sec = all_days.get(str(day), 0)
                col_hex = HEAT_COLORS[shade(sec)] if day <= today else "#182420"
                c.create_rectangle(x, y, x + 8, y + 6.8, fill=col_hex, outline=GREEN if day == today else "", width=1 if day == today else 0)
        for row, lbl in [(0, "M"), (2, "W"), (4, "F")]:
            c.create_text(22, 559 + row * 8.8, text=lbl, anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        c.create_text(226, 629, text="<1h", anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        for i, cl in enumerate(HEAT_COLORS):
            c.create_rectangle(250 + i * 12, 625, 259 + i * 12, 632, fill=cl, outline="")
        c.create_text(314, 629, text="4h", anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        self._hits.append((20, 542, self.W - 20, 622, self.show_syllabus))

        # ── 14-day Graph Card (y=650..746) ──
        rounded_rect(c, 6, 650, self.W - 6, 746, r=14, fill=CARD, outline=CARD_EDGE, width=1)
        c.create_text(20, 664, text="TIME / LAST 14 DAYS", anchor="w", fill=MUTED, font=("TkDefaultFont", 8, "bold"))
        g_lbl = "ALL" if self.chart_subject is None else ("TOPIC" if self.chart_topic is not None else "SUBJ")
        self._btn(278, 655, 58, 20, g_lbl, self.toggle_chart)
        series = self.ledger.days(self.chart_subject, self.chart_topic)
        left, top, bottom, right = 46, 682, 724, self.W - 22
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
        c.create_text(left, 735, text=(today - timedelta(days=13)).strftime("%d %b"), anchor="w", fill=MUTED, font=("TkDefaultFont", 7))
        c.create_text(right, 735, text=today.strftime("%d %b"), anchor="e", fill=MUTED, font=("TkDefaultFont", 7))

        # ── Footer ──
        if is_ot:
            f_txt, f_col = f"● TIME LIMIT HIT ({fmt_clock(self.elapsed)} / {int(self.task_target//60)}m)", RED
        elif is_brk_ot:
            f_txt, f_col = f"● BREAK OVER ({fmt_clock(self.break_elapsed())} / {int(self.break_total//60)}m)", RED
        elif time.monotonic() < self.message_until and self.message:
            f_txt, f_col = self.message, AMBER if self.break_running else GREEN
        elif total >= CAP:
            f_txt, f_col = "Four hours done. Close the books. Go live.", GREEN
        elif 0 < total < 3600:
            f_txt, f_col = f"TODAY {today_min}/{budget_min} MIN · {max(1, math.ceil((3600 - total)/60))}M TO GREEN", GREEN
        else:
            f_txt, f_col = f"TODAY {today_min}/{budget_min} MIN · 4H CEILING", GREEN
        c.create_text(18, 761, text=f_txt[:46], anchor="w", fill=f_col, font=("TkDefaultFont", 8, "bold"))
        c.create_text(18, 777, text=f"{self.coach.pyq_minutes()}M PYQ → {self.coach.break_minutes()}M BREAK → {self.coach.recall_minutes()}M RECALL → LECTURES", anchor="w", fill=MUTED, font=("TkDefaultFont", 6.8))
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
        m.add_command(label="Start next (break over)" if self.is_break_overtime() else ("Skip break" if self.break_running else ("Finish & log" if self.is_overtime() else ("Pause & log" if self.running else "Start next step"))), command=self.toggle)
        m.add_command(label="Skip current step today", command=self.skip_current_step)
        m.add_command(label="Free focus (ignore daily flow)", command=self.start_free_focus)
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
                self.break_overtime = 0.0
                self.break_overtime_notified = False
                self.set_message("Break ended after sleep.")
            else:
                if self.break_remaining > 0.01:
                    self.break_remaining = max(0.0, self.break_remaining - delta)
                    if self.break_remaining <= 0.01:
                        self.break_remaining = 0.0
                        self.break_overtime = max(0.05, self.break_overtime)
                        if not self.break_overtime_notified:
                            self.break_overtime_notified = True
                            self.hud.dismissed_for_run = False
                            self.set_message("Break over · click START NEXT when ready.", ttl=0)
                else:
                    self.break_overtime += delta
            dirty = True
        elif self.running:
            if delta > 8:
                self.hud_pause("Paused after sleep/interruption.")
            else:
                credited = self.ledger.credit(self.last_wall, delta)
                self.elapsed += credited
                if credited + 0.001 < delta or self.ledger.total(wall.date()) >= CAP:
                    self.pause("Four hours done. Close the books. Go live.", flush=False)
                elif self.task_target and self.elapsed >= self.task_target and not self.overtime_notified:
                    self.overtime_notified = True
                    self.hud.dismissed_for_run = False
                    self.set_message("Time limit reached · finish & log when ready.", ttl=0)
                elif not self.task_target and self.elapsed >= 50 * 60 and not self.break_notified:
                    self.break_notified = True
                    self.set_message("50 min in — stand up & drink water when ready.", ttl=15.0)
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
    def hud_pause(self, message="Paused · click ▶ to resume same session."):
        if not self.running:
            return
        self.flush()
        sid = self.ledger.active
        activity = (self.current_task.get("kind") if self.current_task else "study") or "study"
        saved_elapsed = self.elapsed
        self.running = False
        self.ledger.pause()
        if sid is not None and saved_elapsed > 0:
            self.paused_session = {
                "id": sid, "day": str(self.ledger.now().date()), "elapsed": saved_elapsed,
                "subject": self.cfg.get("subject", ""), "topic": self.cfg.get("topic", ""),
                "activity": activity, "task": self.current_task, "target": self.task_target,
                "overtime_notified": self.overtime_notified, "break_notified": self.break_notified,
            }
            self.ledger.paused_id = sid
        self.hud.dismissed_for_run = False
        if message:
            self.set_message(message)
        self.trigger_sync(force=True)
        self.render()

    def resume_paused(self):
        if self.running or not self.has_paused_session():
            return False
        ps = self.paused_session
        if not self.ledger.resume(ps["id"]):
            self.finalize_paused()
            self.set_message("4h daily cap reached. Rest up!", ttl=10.0)
            self.render()
            return False
        self.paused_session = None
        self.running = True
        self.elapsed = ps["elapsed"]
        self.current_task = ps["task"]
        self.task_target = ps["target"]
        self.overtime_notified = ps.get("overtime_notified", False)
        self.break_notified = ps.get("break_notified", False)
        self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
        self.hud.dismissed_for_run = False
        self.set_message("Resumed same session.", ttl=5.0)
        self.trigger_sync(force=True)
        self.render()
        return True

    def finish_paused(self, open_rate=True):
        if not self.has_paused_session():
            return
        self.paused_session = None
        self.ledger.paused_id = None
        self.elapsed = 0.0
        self.current_task = None
        self.task_target = None
        self.overtime_notified = False
        self.render()
        if open_rate:
            self.rate_session(force=True)

    def hud_toggle(self):
        if self.is_break_overtime():
            self.finish_break_and_next()
            return
        if self.break_running:
            self.skip_break()
            return
        if self.is_overtime():
            self.pause("Session saved. Quick check-in.")
            self.render()
            self.rate_session(force=True)
            return
        if self.running:
            self.hud_pause()
            return
        if self.has_paused_session():
            self.resume_paused()
            return
        self.toggle()

    def start_free_focus(self):
        if self.break_running:
            self.skip_break()
        if self.running:
            return
        self.finalize_paused()
        if self.ledger.begin(self.cfg["subject"], topic=self.cfg.get("topic", ""), activity="study"):
            self.task_target = None
            self.current_task = None
            self.running = True
            self.elapsed = 0.0
            self.break_notified = False
            self.overtime_notified = False
            self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
            self.hud.dismissed_for_run = False
            self.set_message("Free focus started.")
            self.trigger_sync(force=True)
            self.render()
        else:
            self.set_message("Four-hour daily cap reached. Rest up!", ttl=10.0)
            self.render()

    def toggle(self):
        if self.is_break_overtime():
            self.finish_break_and_next()
            return
        if self.break_running:
            self.skip_break()
            return
        if self.running:
            self.pause("Session saved. Quick check-in.")
            self.render()
            self.rate_session(force=True)
            return
        if self.has_paused_session():
            self.resume_paused()
            return
        if self.coach.pending():
            self.rate_session()
            return
        task = self.next_step()
        if task:
            self.start_coach_task(task)
            return
        self.start_free_focus()

    def pause(self, message=None, flush=True):
        if flush:
            self.flush()
        was = self.running
        self.running = False
        self.overtime_notified = False
        self.paused_session = None
        self.ledger.paused_id = None
        self.ledger.pause()
        if self.elapsed < 30:
            self.elapsed = 0.0
        if message:
            self.set_message(message)
        if was:
            self.trigger_sync(force=True)

    def start_break(self, minutes=None, stage="recall_break"):
        if self.running:
            self.pause("Saved before break.")
        self.finalize_paused()
        if minutes is None:
            minutes = self.coach.break_minutes()
        self.break_stage = stage or "recall_break"
        self.break_total = float(max(1, int(minutes)) * 60)
        self.break_remaining = self.break_total
        self.break_overtime = 0.0
        self.break_overtime_notified = False
        self.break_running = True
        self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
        self.hud.dismissed_for_run = False
        self.set_message(f"{int(minutes)}-min break started · 0 min added to ledger.")
        self.trigger_sync(force=True)
        self.render()

    def skip_break(self):
        self.break_running = False
        self.break_remaining = 0.0
        self.break_overtime = 0.0
        self.break_overtime_notified = False
        self.coach.mark_break_done(stage=self.break_stage)
        nxt = "Recall" if self.break_stage == "pyq_break" else "Lectures"
        self.set_message(f"Break done · Next up: {nxt}.")
        self.trigger_sync(force=True)
        self.render()

    def finish_break_and_next(self):
        self.skip_break()
        self.coach_next()

    def skip_current_step(self):
        if self.break_running:
            self.skip_break()
            return
        task = self.next_step()
        if not task:
            return
        k = task.get("kind")
        if k == "pyq":
            self.coach.mark_pyq_done(skipped=True)
            self.set_message("Skipped PYQs for today · Restore anytime in PLAN.")
        elif k == "break":
            self.coach.mark_break_done(stage=task.get("break_stage", "recall_break"))
            self.set_message("Skipped break.")
        elif k == "recall":
            self.coach.mark_recall_done(skipped=True)
            self.set_message("Skipped Recall for today · Restore anytime in PLAN.")
        elif k == "learn":
            self.coach.skip_learn_topic(task["subject"], task["topic"])
            self.set_message("Skipped topic for today.")
        self.render()

    def open_gatetech_pyqs(self):
        url = self.cfg.get("pyq_url") or "https://www.gatetech.in/gate/pyq"
        webbrowser.open(url)
        self.coach.mark_pyq_launched()
        self.set_message("Opened gatetech.in PYQs.")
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

    def start_coach_task(self, task, follow_task_topic=False):
        if not task:
            return
        k = task.get("kind")
        if k == "pyq_launch":
            self.open_gatetech_pyqs()
            return
        if k == "break":
            self.start_break(task.get("minutes", self.coach.break_minutes()), stage=task.get("break_stage", "recall_break"))
            return
        if self.break_running:
            self.break_running = False
            self.break_remaining = 0.0
            self.break_overtime = 0.0
            self.break_overtime_notified = False
            self.coach.mark_break_done(stage=self.break_stage)
        if self.running:
            self.pause()
        self.finalize_paused()
        if k == "pyq":
            if not self.coach.pyq_launched():
                webbrowser.open(self.cfg.get("pyq_url") or "https://www.gatetech.in/gate/pyq")
                self.coach.mark_pyq_launched()
            subject = self.cfg["subject"]
            topic = self.cfg.get("topic", "")
            if not self.ledger.begin(subject, topic=topic, activity="pyq"):
                self.set_message("4h daily cap reached. Rest up!")
                self.render()
                return
            self.running = True
            self.elapsed = 0.0
            self.break_notified = False
            self.overtime_notified = False
            self.task_target = task["minutes"] * 60
            self.current_task = task
            self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
            self.hud.dismissed_for_run = False
            self.set_message(f"{task['minutes']}m PYQ started · calm red light at {task['minutes']}m.")
            self.trigger_sync(force=True)
            self.render()
            return
        if follow_task_topic:
            self.manual_topic_override = False
        if k == "learn" and not follow_task_topic and self.manual_topic_override and self.cfg.get("subject"):
            subject, topic = self.cfg["subject"], self.cfg.get("topic", "")
            active_task = dict(task)
            active_task["subject"], active_task["topic"] = subject, topic
        else:
            subject, topic = task["subject"], task["topic"]
            active_task = task
            self._select_subject_topic(subject, topic, user=False)
        if not self.ledger.begin(subject, topic=topic, activity=k):
            self.set_message("4h daily cap reached. Rest up!")
            self.render()
            return
        self.running = True
        self.elapsed = 0.0
        self.break_notified = False
        self.overtime_notified = False
        self.task_target = active_task["minutes"] * 60
        self.current_task = active_task
        self.last_tick, self.last_wall = time.monotonic(), self.ledger.now()
        self.hud.dismissed_for_run = False
        self.set_message(active_task["steps"])
        self.trigger_sync(force=True)
        self.render()

    def _select_subject_topic(self, subject, topic, user=True):
        if self.running:
            self.pause("Topic changed.")
        self.finalize_paused()
        if user:
            self.manual_topic_override = True
        if not topic and user and subject != "Mixed PYQs / Mock Test":
            roots = self.coach.roots(subject)
            topic = next((t for t in roots if not self.coach.covered(subject, t)), roots[0] if roots else "")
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
        activity = pending["activity"] if pending else "study"
        is_pyq = (activity == "pyq")
        if not is_pyq and not topic:
            self.set_message("Choose a topic before rating.")
            self.render()
            return
        if force and not pending:
            self.set_message("Session under 30s — nothing to rate.")
            self.render()
            return
        if is_pyq:
            self._rate_pyq_modal(pending, subject, topic, force=force)
            return
        brk_m = self.coach.break_minutes()
        offer_break = (activity == "recall" and not self.coach.break_done(stage="recall_break"))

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
            if start_brk == "break":
                self.start_break(brk_m, stage="recall_break")
            elif start_brk == "next":
                self.coach.mark_break_done(stage="recall_break")
                self.render()
                self.coach_next()
            else:
                self.render()

        brow = tk.Frame(dlg, bg=CARD)
        brow.pack(fill="x", padx=16, pady=14)
        if not force:
            tk.Button(brow, text="Later", bg=BTN, fg=WHITE, relief="flat", padx=12, pady=6, command=dlg.destroy).pack(side="left")
        if offer_break:
            tk.Button(brow, text="Save & Lectures ⏭", bg=BTN_HOVER, fg=GREEN, font=("TkDefaultFont", 9, "bold"),
                      relief="flat", padx=10, pady=6, command=lambda: save("next")).pack(side="right", padx=(6, 0))
            tk.Button(brow, text=f"Save & {brk_m}m Break", bg=AMBER, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                      relief="flat", padx=10, pady=6, command=lambda: save("break")).pack(side="right", padx=(6, 0))
        tk.Button(brow, text="Save & Pause", bg=GREEN, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                  relief="flat", padx=12, pady=6, command=lambda: save(False)).pack(side="right")

    def _rate_pyq_modal(self, pending, subject, topic, force=False):
        brk_m = self.coach.break_minutes()
        dlg = self._modal("PYQ Check-in" + (" · required" if force else ""), 550, 445)
        dlg.grab_set()
        if force:
            dlg.protocol("WM_DELETE_WINDOW", lambda: None)
        mins = (pending["seconds"] / 60) if pending else 0
        where = f"{subject} → {topic}" if topic else (subject or "GateTech PYQs")
        tk.Label(dlg, text=f"GateTech PYQs · {mins:.1f} min · {where}", bg=CARD, fg=GREEN,
                 font=("TkDefaultFont", 10, "bold")).pack(anchor="w", padx=16, pady=(14, 8))

        diff_var = tk.StringVar(value="")
        sol_var = tk.IntVar(value=-99)

        def radio_row(title, var, opts):
            tk.Label(dlg, text=title, bg=CARD, fg=WHITE).pack(anchor="w", padx=16, pady=(6, 2))
            row = tk.Frame(dlg, bg=CARD)
            row.pack(anchor="w", padx=16)
            for val, txt in opts:
                tk.Radiobutton(row, text=txt, variable=var, value=val, bg=CARD, fg=WHITE,
                               selectcolor=BTN_HOVER, activebackground=CARD, activeforeground=GREEN).pack(side="left", padx=(0, 8))

        radio_row("How difficult were the PYQs?", diff_var,
                  [("easy", "Easy"), ("medium", "Medium"), ("hard", "Hard"), ("mixed", "Mixed")])
        radio_row("How did you handle them?", sol_var,
                  [(0, "Stuck"), (1, "With hints"), (2, "Alone"), (3, "Easy")])

        q_box = tk.Frame(dlg, bg=BG, highlightbackground=CARD_EDGE, highlightthickness=1)
        q_box.pack(fill="x", padx=16, pady=(8, 4))
        tk.Label(q_box, text="Questions solved (optional):", bg=BG, fg=GREEN, font=("TkDefaultFont", 8, "bold")).pack(anchor="w", padx=8, pady=(5, 3))
        q_row = tk.Frame(q_box, bg=BG)
        q_row.pack(fill="x", padx=8, pady=(0, 7))
        tk.Label(q_row, text="Attempted:", bg=BG, fg=WHITE).pack(side="left")
        e_att = tk.Entry(q_row, bg=CARD, fg=WHITE, insertbackground=GREEN, width=8)
        e_att.pack(side="left", padx=(4, 12))
        tk.Label(q_row, text="Solved unaided:", bg=BG, fg=WHITE).pack(side="left")
        e_cor = tk.Entry(q_row, bg=CARD, fg=WHITE, insertbackground=GREEN, width=8)
        e_cor.pack(side="left", padx=(4, 10))

        bm_box = tk.Frame(dlg, bg=BG, highlightbackground=CARD_EDGE, highlightthickness=1)
        bm_box.pack(fill="x", padx=16, pady=(6, 4))
        tk.Label(bm_box, text="Bookmarked PYQs on GateTech (count to revisit):", bg=BG, fg=GREEN, font=("TkDefaultFont", 8, "bold")).pack(anchor="w", padx=8, pady=(5, 3))
        bm_row = tk.Frame(bm_box, bg=BG)
        bm_row.pack(fill="x", padx=8, pady=(0, 7))
        bm_var = tk.IntVar(value=0)
        tk.Spinbox(bm_row, from_=0, to=50, textvariable=bm_var, bg=CARD, fg=WHITE, width=5).pack(side="left", padx=(0, 8))
        for p in (0, 1, 2, 3, 5):
            tk.Button(bm_row, text=str(p), bg=BTN, fg=WHITE, relief="flat", padx=7,
                      command=lambda v=p: bm_var.set(v)).pack(side="left", padx=2)

        obs_row = tk.Frame(dlg, bg=CARD)
        obs_row.pack(fill="x", padx=16, pady=(6, 4))
        tk.Label(obs_row, text="Main blocker:", bg=CARD, fg=WHITE).pack(side="left")
        obs_var = tk.StringVar(value="None")
        obs_rev = {v: k for k, v in REASONS.items()}
        ttk.Combobox(obs_row, textvariable=obs_var, values=list(REASONS.values()), state="readonly", width=24).pack(side="left", padx=8)

        err_lbl = tk.Label(dlg, text="", bg=CARD, fg=AMBER)
        err_lbl.pack(anchor="w", padx=16)

        def save(action="pause"):
            dv, sv = diff_var.get(), sol_var.get()
            if not dv or sv == -99:
                err_lbl.config(text="Pick both PYQ difficulty and solving feel.")
                return
            raw_at, raw_co = e_att.get().strip(), e_cor.get().strip()
            at, co = None, None
            if raw_at or raw_co:
                try:
                    av, cv = int(raw_at), int(raw_co)
                    if av < 0 or cv < 0 or cv > av:
                        raise ValueError()
                    if av > 0:
                        at, co = av, cv
                except ValueError:
                    err_lbl.config(text="Enter valid whole numbers (Solved <= Attempted).")
                    return
            bm_c = max(0, int(bm_var.get() or 0))
            why = obs_rev.get(obs_var.get(), "none")
            try:
                self.coach.rate(subject, topic, -1, sv, why, None, at, co,
                                pending["sessions"] if pending else [], activity="pyq",
                                difficulty=dv, bookmarked=bm_c)
            except ValueError as exc:
                err_lbl.config(text=str(exc))
                return
            self.set_message(f"PYQ logged ({DIFFICULTY_LABELS.get(dv, dv)}" + (f" · +{bm_c} BM" if bm_c else "") + ").")
            self.trigger_sync(force=True)
            dlg.destroy()
            if action == "break":
                self.start_break(brk_m, stage="pyq_break")
            elif action == "next":
                self.coach.mark_break_done(stage="pyq_break")
                self.render()
                self.coach_next()
            else:
                self.render()

        brow = tk.Frame(dlg, bg=CARD)
        brow.pack(fill="x", padx=16, pady=12)
        if not force:
            tk.Button(brow, text="Later", bg=BTN, fg=WHITE, relief="flat", padx=10, pady=6, command=dlg.destroy).pack(side="left")
        tk.Button(brow, text="Save & Next ⏭", bg=BTN_HOVER, fg=GREEN, font=("TkDefaultFont", 9, "bold"),
                  relief="flat", padx=10, pady=6, command=lambda: save("next")).pack(side="right", padx=(6, 0))
        tk.Button(brow, text=f"Save & {brk_m}m Break", bg=AMBER, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                  relief="flat", padx=10, pady=6, command=lambda: save("break")).pack(side="right", padx=(6, 0))
        tk.Button(brow, text="Save & Pause", bg=GREEN, fg=GREEN_DARK, font=("TkDefaultFont", 9, "bold"),
                  relief="flat", padx=12, pady=6, command=lambda: save("pause")).pack(side="right")

    def show_plan(self):
        plan = self.coach.plan()
        dlg = self._modal(f"Today's Flow · {plan['pyq_minutes']}m PYQ → {plan['break_minutes']}m Break → {plan['recall_minutes']}m Recall → Lectures", 580, 590)
        tk.Label(dlg, text=f"{plan['remaining']} min left · {plan['studied']:.0f} min tracked · Recall {plan['recall_minutes']}m ({plan['covered_roots']} topics covered)",
                 bg=CARD, fg=GREEN, font=("TkDefaultFont", 9, "bold")).pack(anchor="w", padx=16, pady=(14, 6))

        if plan.get("bookmarks"):
            bm_f = tk.Frame(dlg, bg=BG, highlightbackground=CARD_EDGE, highlightthickness=1)
            bm_f.pack(fill="x", padx=16, pady=(0, 8))
            tk.Label(bm_f, text=f"Bookmarked PYQs on GateTech: {plan['bookmarks']}", bg=BG, fg=GREEN, font=("TkDefaultFont", 9, "bold")).pack(side="left", padx=8, pady=6)
            tk.Button(bm_f, text="Clear all", bg=BTN, fg=WHITE, relief="flat", padx=8,
                      command=lambda: (self.coach.clear_bookmarks(None), dlg.destroy(), self.render(), self.show_plan())).pack(side="right", padx=6, pady=4)
            tk.Button(bm_f, text="-1", bg=BTN, fg=WHITE, relief="flat", padx=8,
                      command=lambda: (self.coach.clear_bookmarks(1), dlg.destroy(), self.render(), self.show_plan())).pack(side="right", padx=2, pady=4)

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
            box.pack(fill="x", padx=16, pady=4)
            k = t.get("kind")
            hdr = f"{i}. {t['minutes']}m · GateTech PYQs" if k == "pyq" else (
                f"{i}. {t['minutes']}m · {t.get('display') or 'Break'} (0m logged)" if k == "break" else f"{i}. {t['minutes']}m · {t['label']} — {t['subject']} → {t['topic']}"
            )
            tk.Label(box, text=hdr, bg=BG, fg=AMBER if k == "break" else GREEN, font=("TkDefaultFont", 9, "bold")).pack(anchor="w", padx=10, pady=(6, 2))
            tk.Label(box, text=t["steps"], bg=BG, fg=MUTED, wraplength=510, justify="left").pack(anchor="w", padx=10, pady=(0, 6))
            arow = tk.Frame(box, bg=BG)
            arow.pack(anchor="w", padx=10, pady=(0, 8))
            tk.Button(arow, text="Start", bg=AMBER if k == "break" else GREEN, fg=GREEN_DARK, relief="flat", padx=12,
                      command=lambda task=t: (dlg.destroy(), self.start_coach_task(task, follow_task_topic=True))).pack(side="left", padx=(0, 8))
            if k == "pyq":
                tk.Button(arow, text="Skip PYQ today", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda: (self.coach.mark_pyq_done(skipped=True), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")
            elif k == "break":
                st = t.get("break_stage", "recall_break")
                tk.Button(arow, text="Skip break", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda stage=st: (self.coach.mark_break_done(stage=stage), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")
            elif k == "recall":
                tk.Button(arow, text="Skip Recall today", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda: (self.coach.mark_recall_done(skipped=True), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")
            elif k == "learn":
                tk.Button(arow, text="Skip topic today", bg=BTN, fg=WHITE, relief="flat",
                          command=lambda s=t["subject"], tp=t["topic"]: (self.coach.skip_learn_topic(s, tp), dlg.destroy(), self.render(), self.show_plan())).pack(side="left")

        completed = plan.get("completed_steps") or []
        if completed:
            cf = tk.Frame(dlg, bg=CARD)
            cf.pack(fill="x", padx=16, pady=(6, 4))
            tk.Label(cf, text="Completed / skipped today (restore anytime):", bg=CARD, fg=MUTED, font=("TkDefaultFont", 8, "bold")).pack(anchor="w")
            for item in completed:
                cr = tk.Frame(cf, bg=CARD)
                cr.pack(fill="x", pady=2)
                badge = "✓ Done" if item["state"] == "done" else "⏭ Skipped"
                tk.Label(cr, text=f"{badge} · {item['label']}", bg=CARD, fg=WHITE, font=("TkDefaultFont", 8)).pack(side="left")
                tk.Button(cr, text="Restore", bg=BTN, fg=GREEN, relief="flat", padx=8,
                          command=lambda st=item["step"]: (self.coach.restore_step(st), dlg.destroy(), self.render(), self.show_plan())).pack(side="right")

        tk.Button(dlg, text="Open Syllabus & Stats", bg=BTN, fg=GREEN, relief="flat", padx=12, pady=6,
                  command=lambda: (dlg.destroy(), self.show_syllabus())).pack(pady=8)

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
        dlg = self._modal("LOCK IN · Settings", 450, 445)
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

        e_pyq = tk.Spinbox(frm, from_=10, to=120, increment=5, bg=BG, fg=WHITE)
        e_pyq.delete(0, "end")
        e_pyq.insert(0, str(self.cfg.get("pyq_minutes", 40)))
        row(4, "PYQ Session (min)", e_pyq)

        e_brk = tk.Spinbox(frm, from_=1, to=30, increment=1, bg=BG, fg=WHITE)
        e_brk.delete(0, "end")
        e_brk.insert(0, str(self.cfg.get("break_minutes", 5)))
        row(5, "Break Timer (min)", e_brk)

        e_url = tk.Entry(frm, bg=BG, fg=WHITE, insertbackground=GREEN)
        e_url.insert(0, self.cfg.get("pyq_url") or "https://www.gatetech.in/gate/pyq")
        row(6, "GateTech PYQ URL", e_url)

        hud_var = tk.BooleanVar(value=bool(self.cfg.get("hud_enabled", True)))
        tk.Checkbutton(frm, text="Auto-show floating HUD during study & breaks", variable=hud_var,
                       bg=CARD, fg=WHITE, selectcolor=BTN_HOVER).grid(row=7, column=0, columnspan=2, sticky="w", pady=6)

        top_var = tk.BooleanVar(value=bool(self.cfg.get("pinned", False)))
        tk.Checkbutton(frm, text="Keep main widget above other windows", variable=top_var,
                       bg=CARD, fg=WHITE, selectcolor=BTN_HOVER).grid(row=8, column=0, columnspan=2, sticky="w", pady=4)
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
            try:
                pm = max(10, min(120, int(e_pyq.get())))
            except ValueError:
                pm = 40
            try:
                bm = max(1, min(30, int(e_brk.get())))
            except ValueError:
                bm = 5
            self.ledger.save_settings(
                display_name=nm, room_code=rc, member_id=mid, target=tdate, goal_minutes=g,
                pyq_minutes=pm, break_minutes=bm,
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
