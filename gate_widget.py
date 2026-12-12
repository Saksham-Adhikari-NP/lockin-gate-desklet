#!/usr/bin/python3
"""LOCK IN — transparent GTK3 desktop widget + floating HUD for GATE CS 2028."""
import argparse
import faulthandler
import fcntl
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Gdk, GLib, Pango, PangoCairo, Gio
import cairo
from study_core import Ledger, CAP, shade
from study_coach import Coach, KINDS, BREAK_MINUTES
import coach_ui
from hud_ui import HeadsUpHUD, split_topic, short_subject, format_clock
from study_sync import RivalSync, build_payload, is_live, make_member_id, format_seen, syllabus_diff_summary, DEFAULT_SYNC_URL

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
W, FULL_H, MINI_H = 344, 778, 336
GREEN = "#73e4a2"
AMBER = "#f0b86e"
RED = "#f06868"
WHITE = "#eef5f1"
MUTED = "#a4b8ae"
COLORS = ["#24332e", "#1a5c3b", "#268a56", "#42c27a", "#88efac"]
DEFAULT_PYQ_URL = "https://www.gatetech.in/gate/pyq"


def log_error(context, exc=None):
    """Append timestamped backend errors to data/backend.log (bounded size)."""
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        log_path = DATA / "backend.log"
        if log_path.exists() and log_path.stat().st_size > 512 * 1024:
            log_path.write_text(log_path.read_text(encoding="utf-8", errors="ignore")[-128 * 1024:], encoding="utf-8")
        stamp = datetime.now().isoformat(timespec="seconds")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {context}\n")
            if exc is not None:
                traceback.print_exception(type(exc), exc, exc.__traceback__, file=fh)
            else:
                traceback.print_exc(file=fh)
    except OSError:
        pass


def color(ctx, value, alpha=1):
    value = value.lstrip("#")
    ctx.set_source_rgba(*(int(value[i:i+2], 16) / 255 for i in (0, 2, 4)), alpha)


def rounded(ctx, x, y, w, h, radius=12):
    ctx.new_sub_path()
    for cx, cy, a in [(x+w-radius, y+radius, -90), (x+w-radius, y+h-radius, 0),
                      (x+radius, y+h-radius, 90), (x+radius, y+radius, 180)]:
        ctx.arc(cx, cy, radius, math.radians(a), math.radians(a+90))
    ctx.close_path()


def _active_brave_user_data_dir():
    """Inspect running Brave main processes (ignoring helpers) for a custom profile dir."""
    proc = Path("/proc")
    if not proc.exists():
        return None
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        parts = [p.decode("utf-8", "ignore") for p in raw.split(b"\x00") if p]
        if not parts:
            continue
        exe = Path(parts[0]).name.lower()
        if "brave" not in exe:
            continue
        if any(p.startswith("--type=") for p in parts[1:]):
            continue
        if any("ms-playwright" in p for p in parts[1:]):
            continue
        for p in parts[1:]:
            if p.startswith("--user-data-dir="):
                return p
        return ""  # Default Brave profile is actively running.
    return None


def open_url_in_brave(url):
    """Open URL in Brave if installed, else fall back to system browser."""
    binary = (
        shutil.which("brave-browser")
        or shutil.which("brave-browser-stable")
        or ("/opt/brave.com/brave/brave" if Path("/opt/brave.com/brave/brave").exists() else None)
    )
    if not binary:
        try:
            webbrowser.open(url)
            return True, ""
        except Exception as exc:
            return False, str(exc)
    cmd = [binary]
    udd = _active_brave_user_data_dir()
    if udd:
        cmd.append(udd)
    cmd.append(url)
    try:
        subprocess.Popen(cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, ""
    except OSError as exc:
        return False, str(exc)


class Widget(Gtk.Window):
    def __init__(self, ledger):
        super().__init__(title="LOCK IN · GATE CS 2028")
        self.ledger = ledger
        self.cfg = ledger.settings
        self.set_wmclass("gate-lock-in", "GateLockIn")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_app_paintable(True)
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)
        # A desktop-type window shares the wallpaper layer. It survives Show
        # Desktop, stays below ordinary apps, and remains clickable on the desktop.
        self.set_type_hint(Gdk.WindowTypeHint.DESKTOP)
        self.set_keep_above(False)
        self.set_focus_on_map(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        if self.cfg["pinned"]:
            ledger.save_settings(pinned=False)
        self.stick()
        self.set_accept_focus(True)
        self.set_icon_from_file(str(BASE / "icon.svg"))
        self.compact = self.cfg["compact"]
        self.scale = self.cfg["scale"]
        self.drag = None
        self.hits, self.heat_boxes = [], []
        self.running = False
        self.elapsed = 0.0
        self.paused_session = None
        self.manual_topic_override = False
        self.break_running = False
        self.break_remaining = 0.0
        self.break_overtime = 0.0
        self.break_stage = "recall_break"
        self.break_total = float(BREAK_MINUTES * 60)
        self.last_tick = time.monotonic()
        self.last_boot = self.boot_time()
        self.last_wall = ledger.now()
        self.break_notified = False
        self.overtime_notified = False
        self.break_overtime_notified = False
        self._tray_alert_state = False
        self.message = "No bargaining. Just the next block."
        self.message_until = 0.0
        self.chart_subject = None
        self.chart_topic = None
        self.task_target = None
        self.current_task = None
        self.hud = None
        self.sync = RivalSync(DATA, self.cfg.get("sync_url") or DEFAULT_SYNC_URL)
        self._last_sync_mono = 0.0
        self.area = Gtk.DrawingArea()
        self.add(self.area)
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.area.set_has_tooltip(True)
        self.area.connect("draw", self.draw)
        self.area.connect("button-press-event", self.click)
        self.area.connect("motion-notify-event", self.drag_motion)
        self.area.connect("button-release-event", self.drag_end)
        self.area.connect("query-tooltip", self.tooltip)
        self.connect("delete-event", self.quit)
        self.connect("configure-event", self.position_changed)
        self.connect("key-press-event", self.key)
        self.resize_widget()
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        rect = monitor.get_workarea()
        self.workarea = rect
        sw, sh = round(W*self.scale), round((MINI_H if self.compact else FULL_H)*self.scale)
        x = self.cfg["x"] if self.cfg["x"] is not None else rect.x + rect.width - sw - 12
        y = self.cfg["y"] if self.cfg["y"] is not None else rect.y + 56
        x = max(rect.x, min(x, rect.x + rect.width - sw))
        y = max(rect.y, min(y, rect.y + rect.height - sh))
        self.wallpaper_position = (x, y)
        self.move(x, y)
        self.position_timer = None
        self.show_all()
        self.add_tray()
        GLib.timeout_add(1000, self.tick)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda *_: (self.quit(), GLib.SOURCE_REMOVE)[1])
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda *_: (self.quit(), GLib.SOURCE_REMOVE)[1])

    @staticmethod
    def boot_time():
        return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))

    def set_message(self, text, ttl=8.0):
        self.message = str(text)
        self.message_until = time.monotonic() + ttl if ttl else 0.0

    def update_hud(self):
        if self.hud is not None:
            self.hud.sync_visibility()
        self._update_tray_tooltip()

    def render_frame(self):
        if hasattr(self, "coach"):
            self.coach_plan = self.coach.plan()
        self.area.queue_draw()
        self.update_hud()

    def is_overtime(self):
        return bool(self.running and self.task_target and self.elapsed >= self.task_target)

    def overtime_seconds(self):
        return max(0.0, self.elapsed - self.task_target) if self.is_overtime() else 0.0

    def is_break_overtime(self):
        return bool(self.break_running and self.break_overtime > 0.01)

    def break_elapsed(self):
        return max(0.0, self.break_total - self.break_remaining) + self.break_overtime

    def is_alert_active(self):
        return self.is_overtime() or self.is_break_overtime()

    def has_paused_session(self):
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
        if not hasattr(self, "coach"):
            return None
        plan = getattr(self, "coach_plan", None) or self.coach.plan()
        return next((t for t in plan.get("tasks", []) if t.get("startable", True)), None)

    def effective_learn_target(self, task):
        """Return (subject, topic, is_manual) honoring the user's dropdown pick on Lectures."""
        if not task or task.get("kind") != "learn":
            return (task.get("subject", "") if task else "", task.get("topic", "") if task else "", False)
        if self.manual_topic_override and self.cfg.get("subject"):
            u_subj = self.cfg["subject"]
            u_topic = self.cfg.get("topic", "")
            if (u_subj, u_topic) != (task.get("subject"), task.get("topic")):
                return u_subj, u_topic, True
        return task.get("subject", ""), task.get("topic", ""), False

    def use_scheduled_topic(self):
        self.manual_topic_override = False
        task = self.next_step()
        if task and task.get("subject"):
            self.select_subject(task["subject"], user=False)
            if task.get("topic"):
                self.select_topic(task["topic"], user=False)
        self.set_message("Returned to Obsidian scheduled topic.", ttl=5.0)
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()

    def _update_tray_tooltip(self):
        if not hasattr(self, "tray"):
            return
        alert = self.is_alert_active()
        if alert != self._tray_alert_state:
            icon_file = BASE / ("icon-alert.svg" if alert else "icon.svg")
            if icon_file.exists():
                self.tray.set_from_file(str(icon_file))
            self._tray_alert_state = alert
        subject = self.cfg.get("subject", "")
        topic = self.cfg.get("topic", "")
        leaf, _ = split_topic(topic)
        if self.is_break_overtime():
            self.tray.set_tooltip_text(f"LOCK IN · BREAK {format_clock(self.break_elapsed())} / {int(self.break_total//60)}m · Click for next task")
        elif self.break_running:
            self.tray.set_tooltip_text(f"LOCK IN · BREAK {format_clock(self.break_elapsed())} / {int(self.break_total//60)}m (not counted)")
        elif self.is_overtime():
            kind_lbl = KINDS.get(self.current_task.get("kind", "study"), "Focus") if self.current_task else "Focus"
            self.tray.set_tooltip_text(f"LOCK IN · {kind_lbl.upper()} {format_clock(self.elapsed)} / {int(self.task_target//60)}m · Click when ready to log")
        elif self.running:
            clk = format_clock(self.elapsed, countdown=False)
            tgt = f" / {int(self.task_target//60)}m" if self.task_target else ""
            self.tray.set_tooltip_text(f"LOCK IN · {clk}{tgt} · {leaf or subject}")
        elif self.has_paused_session():
            ps = self.paused_session
            clk = format_clock(ps["elapsed"], countdown=False)
            self.tray.set_tooltip_text(f"LOCK IN · PAUSED {clk} · Click HUD ▶ to resume")
        else:
            today_min = int(self.ledger.total() // 60)
            self.tray.set_tooltip_text(f"LOCK IN · {today_min}m today · right-click for controls")

    def resize_widget(self):
        h = MINI_H if self.compact else FULL_H
        self.area.set_size_request(round(W*self.scale), round(h*self.scale))
        self.resize(round(W*self.scale), round(h*self.scale))

    def add_tray(self):
        self.tray = Gtk.StatusIcon.new_from_file(str(BASE / "icon.svg"))
        self.tray.set_tooltip_text("LOCK IN · wallpaper widget · right-click for controls")
        self.tray.connect("activate", lambda *_: self.toggle_hud())
        self.tray.connect("popup-menu", lambda icon, button, ts: self.context_menu(button, ts))

    def text(self, c, s, x, y, size=11, col=WHITE, weight="Normal", width=None, family="Ubuntu"):
        layout = PangoCairo.create_layout(c)
        layout.set_font_description(Pango.FontDescription(f"{family} {weight} {size}"))
        layout.set_text(str(s), -1)
        if width:
            layout.set_width(int(width * Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
        color(c, "#000000", .38)
        c.move_to(x, y+1)
        PangoCairo.show_layout(c, layout)
        color(c, col)
        c.move_to(x, y)
        PangoCairo.show_layout(c, layout)

    def panel(self, c, y, h):
        rounded(c, 5, y, W-10, h, 16)
        color(c, "#101c18", self.cfg["opacity"])
        c.fill_preserve()
        color(c, "#bddbc9", .17)
        c.set_line_width(1)
        c.stroke()

    def button(self, c, label, x, y, w, h, action, primary=False, hint=None, accent=None):
        rounded(c, x, y, w, h, 9)
        if primary:
            color(c, accent or GREEN, .94)
        elif accent:
            color(c, accent, .20)
        else:
            color(c, "#9ab5a6", .13)
        c.fill()
        layout = PangoCairo.create_layout(c)
        layout.set_font_description(Pango.FontDescription("Ubuntu Bold 9.5"))
        layout.set_text(label, -1)
        tw, th = layout.get_pixel_size()
        clipped = w > 54 and tw > w - 12
        fg = "#10251a" if primary else (accent or WHITE)
        self.text(c, label, x+6 if clipped else x+(w-tw)/2, y+(h-th)/2, 9.5,
                  fg, "Bold", width=w-12 if clipped else None)
        self.hits.append((x, y, w, h, action, hint or label))

    def draw(self, area, c):
        c.set_operator(cairo.OPERATOR_SOURCE)
        c.set_source_rgba(0, 0, 0, 0)
        c.paint()
        c.set_operator(cairo.OPERATOR_OVER)
        c.scale(self.scale, self.scale)
        self.hits, self.heat_boxes = [], []
        now = self.ledger.now()
        today = now.date()
        total = self.ledger.total(today)
        budget_min = self.coach.budget(today) if hasattr(self, "coach") else self.cfg["goal_minutes"]
        goal = max(1, budget_min) * 60
        target = date.fromisoformat(self.cfg["target"])
        days_left = max(0, (target - today).days)

        # ── Header / Countdown panel (y=4..98) ──
        alert = self.is_alert_active()
        self.panel(c, 4, 94)
        self.text(c, "●  LOCK IN", 20, 14, 10, RED if alert else (AMBER if self.break_running else GREEN), "Bold")
        self.text(c, "GATE / CS 2028", 20, 33, 8.5, MUTED)
        rivals = self.get_rivals()
        live_rivals = [r for r in rivals if is_live(r)]
        vs_lbl = "● VS" if live_rivals else "VS"
        vs_hint = (
            "Live now: " + ", ".join(f"{r.get('name')}: {r.get('topic') or r.get('subject')}" for r in live_rivals)
            if live_rivals else (
                f"{len(rivals)} friend(s) in room · click for hours & syllabus diff"
                if rivals else "Share a room code with a friend to compare hours & syllabus"
            )
        )
        self.button(c, vs_lbl, 148, 13, 42, 23, self.show_rivals,
                    accent=GREEN if live_rivals else (AMBER if rivals else None), hint=vs_hint)
        hud_on = bool(self.cfg.get("hud_pinned", False)) or (self.hud is not None and self.hud.get_visible())
        self.button(c, "HUD", 196, 13, 42, 23, self.toggle_hud, accent=GREEN if hud_on else None,
                    hint="Show / pin floating heads-up timer pill")
        self.button(c, "−" if not self.compact else "+", 244, 13, 24, 23, self.toggle_compact, hint="Collapse / expand")
        self.button(c, "⚙", 274, 13, 24, 23, self.settings, hint="Settings, exam date, PYQ/break timer, HUD & opacity")
        self.button(c, "⋯", 304, 13, 22, 23, self.context_menu, hint="Wallpaper widget controls")
        self.text(c, f"{days_left:,}", 19, 46, 27, WHITE, "Bold")
        self.text(c, "DAYS TO GO", 114, 55, 9, GREEN, "Bold")
        when = target.strftime("%d %b %Y")
        self.text(c, f"{when} · {'planning date*' if self.cfg['provisional'] else 'your exam date'}", 115, 74, 8, MUTED)

        # ── Timer + Unified Daily Flow panel (y=104..286) ──
        plan = self.coach_plan if hasattr(self, "coach") else None
        pending = plan["pending"] if plan else None
        next_task = next((t for t in plan["tasks"] if t.get("startable", True)), None) if plan else None
        self.panel(c, 104, 182)
        subject = self.cfg["subject"]
        self.button(c, subject + "  ▾", 19, 113, 306, 24, self.subject_menu,
                    hint="Select a subject; changing it pauses and saves the current session")
        topic = self.cfg.get("topic", "")
        self.button(c, "↳  " + (topic or "Choose topic / subtopic") + "  ▾", 19, 141, 306, 22, self.topic_menu,
                    hint="Select a topic or subtopic; add your own from this menu")

        is_ot = self.is_overtime()
        is_brk_ot = self.is_break_overtime()
        is_paused = (not self.running and not self.break_running and self.has_paused_session())
        if is_brk_ot:
            caption = f"● BREAK · {int(self.break_total//60)}M OVER"
            cap_col = RED
            clock_str = format_clock(self.break_elapsed(), countdown=False)
            clock_col = RED
        elif self.break_running:
            caption = f"BREAK · {int(self.break_total//60)}M LIMIT"
            cap_col = AMBER
            clock_str = format_clock(self.break_elapsed(), countdown=False)
            clock_col = AMBER
        elif is_ot:
            kind_lbl = KINDS.get(self.current_task["kind"], "Focus").upper() if self.current_task else "TIME UP"
            caption = f"● {kind_lbl} · {int(self.task_target//60)}M HIT"
            cap_col = RED
            clock_str = format_clock(self.elapsed, countdown=False)
            clock_col = RED
        elif self.running and self.task_target and self.current_task:
            caption = f"{KINDS.get(self.current_task['kind'], 'Focus').upper()} · {int(self.task_target//60)}M GOAL"
            cap_col = GREEN
            clock_str = format_clock(self.elapsed, countdown=False)
            clock_col = WHITE
        elif self.running:
            caption = "RECORDING"
            cap_col = GREEN
            clock_str = format_clock(self.elapsed, countdown=False)
            clock_col = WHITE
        elif is_paused:
            ps = self.paused_session
            kind_lbl = KINDS.get(ps.get("activity", "study"), "Focus").upper()
            tgt = f" · {int(ps['target']//60)}M" if ps.get("target") else ""
            caption = f"PAUSED · {kind_lbl}{tgt}"
            cap_col = AMBER
            clock_str = format_clock(ps["elapsed"], countdown=False)
            clock_col = AMBER
        else:
            caption = "READY WHEN YOU ARE"
            cap_col = MUTED
            clock_str = format_clock(self.elapsed, countdown=False)
            clock_col = WHITE

        self.text(c, caption, 20, 168, 7.5, cap_col, "Bold", width=148)
        self.text(c, clock_str, 18, 180, 20.5, clock_col, "Normal", width=148, family="Ubuntu Mono")

        color(c, "#bddbc9", .18)
        c.set_line_width(1)
        c.move_to(169, 171)
        c.line_to(169, 209)
        c.stroke()

        leaf, parent = split_topic(topic)
        today_min = int(total // 60)
        if is_brk_ot:
            nxt_lbl = (next_task["label"] if next_task else "Next task")
            self.text(c, "BREAK FINISHED", 177, 168, 7, RED, "Bold", width=148)
            self.text(c, "Ready to resume", 177, 180, 9.5, WHITE, "Bold", width=148)
            self.text(c, f"Next: {nxt_lbl}", 177, 196, 7.5, RED, "Normal", width=148)
        elif self.break_running:
            nxt_lbl = "Recall" if self.break_stage == "pyq_break" else "Lectures"
            self.text(c, f"{int(self.break_total//60)}-MIN BREAK", 177, 168, 7, AMBER, "Bold", width=148)
            self.text(c, "Stand up & hydrate", 177, 180, 9.5, WHITE, "Bold", width=148)
            self.text(c, f"Next: {nxt_lbl}", 177, 196, 7.5, AMBER, "Normal", width=148)
        elif is_ot:
            self.text(c, "TIME LIMIT HIT", 177, 168, 7, RED, "Bold", width=148)
            self.text(c, leaf or short_subject(subject), 177, 180, 9.5, WHITE, "Bold", width=148)
            self.text(c, "Finish & log when ready", 177, 196, 7.5, RED, "Normal", width=148)
        else:
            self.text(c, "SUBTOPIC", 177, 168, 7, MUTED, "Bold", width=148)
            self.text(c, leaf or short_subject(subject), 177, 180, 9.5, WHITE, "Bold", width=148)
            if parent:
                self.text(c, parent, 177, 196, 7.5, MUTED, "Normal", width=148)
            elif 30 <= today_min < 60:
                self.text(c, f"{60 - today_min} min to earn green!", 177, 196, 7.5, GREEN, "Bold", width=148)
            else:
                self.text(c, f"{short_subject(subject)} · {today_min}/{budget_min}m", 177, 196, 7.5, MUTED, "Normal", width=148)

        # Daily progress bar with 60-min green marker
        bar_x, bar_y, bar_w, bar_h = 20, 215, 304, 4
        rounded(c, bar_x, bar_y, bar_w, bar_h, 2)
        color(c, "#24332e", .95)
        c.fill()
        denom = max(3600, goal)
        frac = max(0.0, min(1.0, total / denom))
        if frac > 0.002:
            rounded(c, bar_x, bar_y, max(4, bar_w * frac), bar_h, 2)
            color(c, RED if alert else (GREEN if total >= 3600 else "#459e73"), .95)
            c.fill()
        mark_x = bar_x + bar_w * min(1.0, 3600 / denom)
        color(c, WHITE, .65)
        c.set_line_width(1.2)
        c.move_to(mark_x, bar_y - 1.5)
        c.line_to(mark_x, bar_y + bar_h + 1.5)
        c.stroke()

        # Unified daily-flow strip (y=224..242) — visible in BOTH compact & expanded modes
        if pending:
            strip_txt = f"LOG PENDING · {KINDS.get(pending['activity'], 'Session')}"
            strip_col = AMBER
            strip_btn = ("PLAN", self.show_coach_plan, None, "Open today's plan & step controls")
        elif is_ot:
            strip_txt = "● Time limit done · saving overtime calmly"
            strip_col = RED
            strip_btn = ("PLAN", self.show_coach_plan, None, "Open today's plan")
        elif is_brk_ot:
            strip_txt = "● Break done · click START NEXT to continue"
            strip_col = RED
            strip_btn = ("SKIP ⏭", self.skip_break, AMBER, "Dismiss break without starting next")
        elif self.break_running:
            strip_txt = "Break timer active · not counted in study ledger"
            strip_col = AMBER
            strip_btn = ("SKIP ⏭", self.skip_break, AMBER, "Skip break and move to next step")
        elif self.running:
            k_lbl = KINDS.get(self.current_task["kind"], "Focus") if self.current_task else "Free Focus"
            strip_txt = f"Active · {k_lbl} ({today_min}/{budget_min}m today)"
            strip_col = GREEN
            strip_btn = ("PYQ ↗", self.open_gatetech_pyqs, None, "Open gatetech.in/gate/pyq in Brave")
        elif is_paused:
            strip_txt = "Paused · Resume same session or Finish"
            strip_col = AMBER
            strip_btn = ("PLAN", self.show_coach_plan, None, "Open plan or start a newer task")
        elif next_task:
            nk = next_task.get("kind")
            if nk == "pyq":
                bm = plan.get("bookmarks", 0)
                strip_txt = f"NEXT · {next_task['minutes']}m PYQ" + (f" · {bm} bookmarked" if bm else " (GateTech)")
                strip_col = GREEN
                strip_btn = ("SKIP ⏭", self.skip_current_step, None, "Skip PYQs for today (restore anytime in PLAN)")
            elif nk == "break":
                strip_txt = f"NEXT · {next_task['minutes']}m Break"
                strip_col = AMBER
                strip_btn = ("SKIP ⏭", self.skip_current_step, AMBER, "Skip this break and jump to next step")
            elif nk == "recall":
                strip_txt = f"NEXT · {next_task['minutes']}m Recall · {split_topic(next_task['topic'])[0]}"
                strip_col = GREEN
                strip_btn = ("SKIP ⏭", self.skip_current_step, None, "Skip Recall for today (vanishes until restored in PLAN)")
            else:
                l_subj, l_topic, is_man = self.effective_learn_target(next_task)
                shown_t = split_topic(l_topic)[0] or short_subject(l_subj)
                if is_man:
                    strip_txt = f"YOUR PICK · Lecture · {shown_t}"
                    strip_col = GREEN
                    strip_btn = ("↺ PLAN", self.use_scheduled_topic, None, f"Switch back to scheduled: {next_task['topic']}")
                else:
                    dl_tag = f" · {next_task['days_to_deadline']}d" if next_task.get("days_to_deadline") is not None else ""
                    strip_txt = f"NEXT · Lecture · {shown_t}{dl_tag}"
                    strip_col = GREEN
                    strip_btn = ("PLAN", self.show_coach_plan, None, "Open today's plan, deadlines & overdue reviews")
        else:
            strip_txt = "Daily flow done · Free focus available"
            strip_col = MUTED
            strip_btn = ("PLAN", self.show_coach_plan, None, "Open today's plan & restore any skipped step")

        self.text(c, strip_txt, 20, 226, 7.6, strip_col, "Bold", width=238)
        self.button(c, strip_btn[0], 264, 223, 60, 19, strip_btn[1], accent=strip_btn[2], hint=strip_btn[3])

        # Primary unified action button row (y=248..280)
        if is_brk_ot:
            self.button(c, "▶  START NEXT", 20, 248, 205, 32, self.finish_break_and_next, True,
                        hint="Finish break and start the next step", accent=RED)
        elif self.break_running:
            self.button(c, "⏭  SKIP BREAK", 20, 248, 205, 32, self.skip_break, True,
                        hint="End break early and advance to next step", accent=AMBER)
        elif is_ot:
            self.button(c, "✓  FINISH & LOG", 20, 248, 205, 32, self.toggle, True,
                        hint="Stop session and open quick check-in", accent=RED)
        elif self.running:
            self.button(c, "Ⅱ  PAUSE & LOG", 20, 248, 205, 32, self.toggle, True,
                        hint="Finish session and open quick check-in (use HUD Ⅱ to pause without ending)")
        elif is_paused:
            self.button(c, "▶  RESUME SESSION", 20, 248, 205, 32, self.resume_paused, True,
                        hint="Resume the same paused session without creating a new one", accent=GREEN)
        elif pending:
            self.button(c, "★  LOG LAST SESSION", 20, 248, 205, 32, self.rate_session, True,
                        hint="Log the completed session to move to the next step", accent=AMBER)
        elif next_task:
            nk = next_task.get("kind")
            if nk == "pyq":
                p_lbl, p_acc = f"▶  START PYQ · {next_task['minutes']}M", GREEN
                p_hint = "Starts timed PYQ session and opens gatetech.in in Brave"
            elif nk == "break":
                p_lbl, p_acc = f"▶  START {next_task['minutes']}M BREAK", AMBER
                p_hint = "Starts break countdown (not counted in study ledger)"
            elif nk == "recall":
                p_lbl, p_acc = f"▶  RECALL · {next_task['minutes']}M", GREEN
                p_hint = f"Starts {next_task['minutes']}m Recall on {next_task['topic']}"
            else:
                l_subj, l_topic, _ = self.effective_learn_target(next_task)
                p_lbl, p_acc = "▶  START LECTURE", GREEN
                p_hint = f"Starts Lecture block on {l_topic or l_subj}"
            self.button(c, p_lbl, 20, 248, 205, 32, self.toggle, True, hint=p_hint, accent=p_acc)
        else:
            self.button(c, "▶  START FOCUS", 20, 248, 205, 32, self.toggle, True,
                        hint="Start a focus session on the selected topic")

        if is_paused:
            self.button(c, "✓ FINISH", 234, 248, 90, 32, self.finish_paused, accent=AMBER,
                        hint="End the paused session and open quick check-in")
        elif self.compact:
            self.button(c, "PLAN", 234, 248, 90, 32, self.show_coach_plan,
                        hint="Open today's flow, restore skipped steps, bookmarks & syllabus")
        else:
            self.button(c, "RATE" if hasattr(self, "coach") else "↗  LOG", 234, 248, 90, 32,
                        self.rate_session if hasattr(self, "coach") else self.history,
                        hint="Log/rate session; study minutes are already saved")

        # ── Compact Mode Live Rival Strip (y=292..330) — visible WITHOUT expanding! ──
        me_summary = build_payload(self.ledger, getattr(self, "coach", None), self.running, self.break_running,
                                   self.current_task, self.cfg.get("display_name") or "You")
        if self.compact:
            self.panel(c, 292, 38)
            if rivals:
                rv = live_rivals[0] if live_rivals else rivals[0]
                rname = (rv.get("name") or "Friend").strip().split()[0][:12]
                my_t = int(me_summary["today_min"])
                rv_t = int(rv.get("today_min", 0)) if rv.get("day") == str(today) else 0
                if is_live(rv):
                    rsub = split_topic(rv.get("topic", ""))[0] or short_subject(rv.get("subject", ""))
                    self.text(c, f"● {rname.upper()} LIVE · {rsub}", 20, 297, 8, GREEN, "Bold", width=246)
                    self.text(c, f"You {my_t}m  ·  {rname} {rv_t}m today", 20, 313, 7.5, WHITE, "Normal", width=246)
                    self.button(c, "VS ↗", 274, 301, 51, 20, self.show_rivals, accent=GREEN,
                                hint="Opponent is online! Click for full Rival Scoreboard & Diff")
                elif rv.get("on_break"):
                    self.text(c, f"● {rname.upper()} · 5M BREAK", 20, 297, 8, AMBER, "Bold", width=246)
                    self.text(c, f"You {my_t}m  ·  {rname} {rv_t}m today", 20, 313, 7.5, MUTED, "Normal", width=246)
                    self.button(c, "VS ↗", 274, 301, 51, 20, self.show_rivals, accent=AMBER,
                                hint="Click for Rival Scoreboard & Diff")
                else:
                    self.text(c, f"VS {rname.upper()} · seen {format_seen(rv.get('updated_at'))}", 20, 297, 7.8, MUTED, "Bold", width=246)
                    self.text(c, f"You {my_t}m  ·  {rname} {rv_t}m today", 20, 313, 7.5, MUTED, "Normal", width=246)
                    self.button(c, "VS ↗", 274, 301, 51, 20, self.show_rivals,
                                hint="Click for Rival Scoreboard & Diff")
            else:
                self.text(c, "RIVAL TRACKER · Click to link room", 20, 304, 8, MUTED, "Bold", width=246)
                self.button(c, "VS ↗", 274, 301, 51, 20, self.show_rivals, hint="Open Rival Tracker")
            self.hits.append((10, 292, 324, 38, self.show_rivals, "Click for full Rival Scoreboard & Syllabus Diff"))
            return False

        # ── Coach / Daily Ritual panel (y=292..404) ──
        self.panel(c, 292, 112)
        if hasattr(self, "coach"):
            task = next_task
            due_count = plan.get("due_count", 0)
            bm_count = plan.get("bookmarks", 0)
            if pending:
                title = "LOG THE LAST SESSION"
                name = pending["topic"] or KINDS.get(pending["activity"], "PYQ Session")
                subtitle = "Difficulty & bookmarks (PYQ) or quick rating."
                primary_lbl = "LOG NOW"
                primary_accent = AMBER
            elif is_brk_ot:
                title = "● BREAK OVER · READY FOR NEXT"
                name = f"{format_clock(self.break_elapsed())} / {int(self.break_total//60)}m · not counted"
                subtitle = "Click START NEXT when ready to resume studying."
                primary_lbl = "▶ START NEXT"
                primary_accent = RED
            elif self.break_running:
                title = "BREAK IN PROGRESS · NOT COUNTED"
                name = f"{format_clock(self.break_elapsed())} / {int(self.break_total//60)}m · stand up"
                subtitle = "Calm red light will appear when break limit hits."
                primary_lbl = "⏭ SKIP BREAK"
                primary_accent = AMBER
            elif is_ot:
                title = "● TIME LIMIT REACHED · OVERTIME"
                name = f"{format_clock(self.elapsed)} / {int(self.task_target//60)}m · finish calmly"
                subtitle = "Click FINISH & LOG when done to switch task or break."
                primary_lbl = "✓ FINISH & LOG"
                primary_accent = RED
            elif task:
                kind = task.get("kind")
                if kind == "pyq":
                    title = f"NEXT · {task['minutes']} MIN · GATETECH PYQS"
                    name = f"Timed {task['minutes']}m PYQ session"
                    subtitle = f"{bm_count} bookmarked on GateTech · red light at {task['minutes']}m." if bm_count else f"Opens gatetech.in · red light at {task['minutes']}m."
                    primary_lbl = f"▶ {task['minutes']}M PYQ"
                    primary_accent = GREEN
                elif kind == "break":
                    title = f"NEXT · {task['minutes']} MIN · BREAK"
                    name = task.get("display") or f"{task['minutes']}-min break · timer only"
                    subtitle = "Stand up & stretch. 0m logged; skip anytime."
                    primary_lbl = f"▶ {task['minutes']}M BREAK"
                    primary_accent = AMBER
                elif kind == "recall":
                    title = f"NEXT · {task['minutes']} MIN · RECALL BASICS"
                    name = task["topic"]
                    subtitle = f"{short_subject(task['subject'])} · {task['why']}"
                    primary_lbl = f"▶ {task['minutes']}M RECALL"
                    primary_accent = GREEN
                else:
                    l_subj, l_topic, is_man = self.effective_learn_target(task)
                    if is_man:
                        title = f"YOUR PICK · {task['minutes']} MIN · LECTURE"
                        name = l_topic or l_subj
                        subtitle = f"{short_subject(l_subj)} · Plan next: {task['topic']}"
                    else:
                        dl_s = f" · DUE {date.fromisoformat(task['deadline']).strftime('%d %b').upper()}" if task.get("deadline") else ""
                        title = f"NEXT · {task['minutes']} MIN · LECTURE{dl_s}"
                        name = task["topic"]
                        subtitle = f"{short_subject(task['subject'])} · {task['why']}"
                    primary_lbl = "▶ LECTURE"
                    primary_accent = GREEN
            else:
                title = "OFF TODAY" if plan["off"] else "DAILY FLOW COMPLETE"
                name = "No remaining required steps today."
                subtitle = "Restore skipped steps or adjust budget anytime in PLAN."
                primary_lbl = "OPEN PLAN"
                primary_accent = GREEN

            badge_w = 0
            if bm_count:
                self.button(c, f"{bm_count} BM", 214 if due_count else 272, 299, 53, 18, self.show_coach_plan,
                            accent=GREEN, hint=f"{bm_count} bookmarked PYQ(s) on GateTech waiting for revisit")
                badge_w += 58
            if due_count:
                self.button(c, f"{due_count} DUE", 272, 299, 53, 18, self.show_coach_plan,
                            accent=AMBER, hint=f"{due_count} overdue spaced reviews — click to open PLAN")
                badge_w += 58

            self.text(c, title, 20, 302, 7.8, primary_accent, "Bold", width=305 - badge_w)
            self.text(c, name, 20, 320, 10.5, WHITE, "Bold", width=304)
            self.text(c, subtitle, 20, 339, 8, MUTED, width=305)

            if is_brk_ot and not pending:
                primary_act = self.finish_break_and_next
            elif self.break_running and not pending:
                primary_act = self.skip_break
            elif is_ot and not pending:
                primary_act = self.toggle
            else:
                primary_act = self.coach_next

            self.button(c, primary_lbl, 20, 368, 114, 25, primary_act, True, accent=primary_accent)
            if not pending and not self.running and not self.break_running and task and task.get("skippable"):
                self.button(c, "SKIP ⏭", 140, 368, 56, 25, self.skip_current_step,
                            hint="Skip this step for today (hides it; restore anytime in PLAN)")
                self.button(c, "PLAN", 202, 368, 56, 25, self.show_coach_plan,
                            hint="View full flow, restore skipped steps, bookmarks & daily budget")
                self.button(c, "PYQ ↗", 264, 368, 61, 25, self.open_gatetech_pyqs,
                            hint="Open gatetech.in/gate/pyq in Brave")
            else:
                self.button(c, "PLAN", 140, 368, 56, 25, self.show_coach_plan,
                            hint="View full flow, restore skipped steps, bookmarks & daily budget")
                self.button(c, "PYQ ↗", 202, 368, 48, 25, self.open_gatetech_pyqs,
                            hint="Open gatetech.in/gate/pyq in Brave")
                covered = self.coach.covered(subject, topic)
                self.button(c, ("✓ " if covered else "□ ") + "Cov", 256, 368, 69, 25, self.toggle_covered,
                            hint="Mark selected topic covered in syllabus (separate from daily Recall)")
        else:
            self.text(c, "TODAY’S CONTRACT", 20, 306, 9, MUTED, "Bold")
            self.text(c, f"{int(total//60)} / {self.cfg['goal_minutes']} min", 20, 328, 17, WHITE, "Bold")
            self.button(c, "✓" if self.ledger.mission_done() else "□", 19, 366, 22, 22, self.mission)
            self.text(c, self.cfg["mission"], 49, 369, 9, MUTED, width=270)

        # ── Always-Visible Rival Card (y=410..498) ──
        self.panel(c, 410, 88)
        all_days = self.ledger.days()
        if rivals:
            rv = live_rivals[0] if live_rivals else rivals[0]
            rname = (rv.get("name") or "Friend").strip().split()[0][:12]
            if is_live(rv):
                rsub = split_topic(rv.get("topic", ""))[0] or short_subject(rv.get("subject", ""))
                hdr_txt = f"● {rname.upper()} · LIVE: {rsub}"
                hdr_col = GREEN
            elif rv.get("on_break"):
                hdr_txt = f"● {rname.upper()} · 5M BREAK"
                hdr_col = AMBER
            else:
                hdr_txt = f"VS {rname.upper()} · seen {format_seen(rv.get('updated_at'))}"
                hdr_col = MUTED
            self.text(c, hdr_txt, 20, 418, 7.8, hdr_col, "Bold", width=248)
            self.button(c, "DIFF ↗", 274, 415, 51, 18, self.show_rivals,
                        accent=GREEN if is_live(rv) else None, hint="Open full Rival Scoreboard & Syllabus Diff")

            my_t = int(me_summary["today_min"])
            my_wk = me_summary["week_min"] / 60.0
            rv_t = int(rv.get("today_min", 0)) if rv.get("day") == str(today) else 0
            rv_wk = float(rv.get("week_min", 0)) / 60.0
            self.text(c, f"YOU  {my_t}m · {my_wk:.1f}h wk", 20, 437, 8, GREEN, "Bold", width=148)
            self.text(c, f"{rname.upper()}  {rv_t}m · {rv_wk:.1f}h wk", 176, 437, 8, AMBER, "Bold", width=148)

            # Dual daily race bars (toward 4h cap with 3h target ticks)
            for bx, val_m, bar_col in [(20, my_t, GREEN), (176, rv_t, AMBER)]:
                bw = 148
                rounded(c, bx, 452, bw, 4, 2)
                color(c, "#24332e", .95)
                c.fill()
                rf = max(0.0, min(1.0, val_m / 240.0))
                if rf > 0.005:
                    rounded(c, bx, 452, max(4, bw * rf), 4, 2)
                    color(c, bar_col, .92)
                    c.fill()
                # 3h (180m) daily target tick
                tx = bx + bw * (180.0 / 240.0)
                color(c, WHITE, .5)
                c.set_line_width(1)
                c.move_to(tx, 451)
                c.line_to(tx, 457)
                c.stroke()

            f_ahead, y_ahead, both_cnt = syllabus_diff_summary(me_summary["covered"], rv.get("covered") or [])
            my_root_cov = len([k for k in me_summary["covered"] if " / " not in k.split("\n", 1)[-1]])
            rv_root_cov = len([k for k in (rv.get("covered") or []) if " / " not in k.split("\n", 1)[-1]])
            self.text(c, f"SYLLABUS  You {my_root_cov} · {rname} {rv_root_cov}   ·   14d green: {me_summary['earned_14d']} vs {rv.get('earned_14d', 0)}",
                      20, 462, 7.6, WHITE, "Normal", width=305)
            if f_ahead:
                shown = ", ".join(f_ahead[:3]) + (f" +{len(f_ahead)-3}" if len(f_ahead) > 3 else "")
                self.text(c, f"{rname} ahead: {shown}", 20, 478, 7.8, AMBER, "Bold", width=305)
            elif y_ahead:
                shown = ", ".join(y_ahead[:3]) + (f" +{len(y_ahead)-3}" if len(y_ahead) > 3 else "")
                self.text(c, f"You lead: {shown}", 20, 478, 7.8, GREEN, "Bold", width=305)
            else:
                self.text(c, f"Syllabus tied ({both_cnt} covered together) · click for full diff", 20, 478, 7.6, MUTED, width=305)
        else:
            rc = (self.cfg.get("room_code") or "").strip()
            self.text(c, f"RIVAL ROOM · {rc}" if rc else "RIVAL TRACKER · NOT LINKED", 20, 420, 8, GREEN if rc else MUTED, "Bold", width=240)
            self.button(c, "OPEN ↗", 268, 416, 57, 19, self.show_rivals, accent=GREEN if rc else None, hint="Open Rival Tracker & Room Code")
            self.text(c, "Waiting for your friend to sync…" if rc else "Share a Room Code to race head-to-head", 20, 443, 9.5, WHITE, "Bold", width=304)
            self.text(c, "Hours, weekly race & syllabus diff appear right here automatically.", 20, 465, 7.8, MUTED, width=304)
        self.hits.append((10, 410, 324, 88, self.show_rivals, "Click for full Rival Scoreboard & Syllabus Diff"))

        # ── Heatmap panel (y=504..630) ──
        self.panel(c, 504, 126)
        active = sum(1 for d, s in all_days.items() if shade(s) > 0 and str(today - timedelta(days=181)) <= d <= str(today))
        self.text(c, "SHOW UP. LEAVE A MARK.", 20, 513, 8.5, MUTED, "Bold")
        self.text(c, f"{active} earned days", 236, 514, 8, GREEN)
        start = today - timedelta(days=today.weekday() + 25 * 7)
        previous_month = None
        for col in range(26):
            dt = start + timedelta(days=col * 7)
            if dt.month != previous_month:
                self.text(c, dt.strftime("%b"), 46 + col * 10.5, 530, 6.8, MUTED)
                previous_month = dt.month
            for row in range(7):
                day = dt + timedelta(days=row)
                x, y = 46 + col * 10.5, 544 + row * 8.4
                seconds = all_days.get(str(day), 0)
                rounded(c, x, y, 7.8, 6.6, 1.5)
                color(c, COLORS[shade(seconds)], .25 if day > today else 1)
                c.fill()
                if day == today:
                    rounded(c, x - 1, y - 1, 9.8, 8.6, 1.8)
                    color(c, GREEN, .9)
                    c.set_line_width(.8)
                    c.stroke()
                if day <= today:
                    self.heat_boxes.append((x, y, 9, 8.4, day, seconds))
        for row, label in [(0, "M"), (2, "W"), (4, "F")]:
            self.text(c, label, 23, 542 + row * 8.4, 6.8, MUTED)
        self.text(c, "<1h", 215, 610, 7, MUTED)
        for i, cl in enumerate(COLORS):
            rounded(c, 239 + i * 12, 611, 9, 6.8, 1.5)
            color(c, cl)
            c.fill()
        self.text(c, "4h", 303, 610, 7, MUTED)
        self.hits.append((20, 528, 305, 80, self.history, "Click for daily subject totals and submissions"))

        # ── 14-day Trend Graph panel (y=636..728) ──
        self.panel(c, 636, 92)
        self.text(c, "TIME / LAST 14 DAYS", 20, 645, 8.5, MUTED, "Bold")
        self.button(c, "ALL" if self.chart_subject is None else ("TOPIC" if self.chart_topic is not None else "SUBJ"),
                    268, 642, 57, 20, self.toggle_chart,
                    hint="Cycle graph: all study / selected subject / selected topic")
        series = self.ledger.days(self.chart_subject, self.chart_topic)
        left, top, bottom, right = 46, 667, 707, 315
        for hours in (0, 2, 4):
            y = bottom - (bottom - top) * hours / 4
            color(c, "#94b7a4", .18)
            c.set_line_width(.7)
            c.move_to(left, y)
            c.line_to(right, y)
            c.stroke()
            self.text(c, f"{hours}h", 22, y - 6, 6.8, MUTED)
        points = []
        for i in range(14):
            dt = today - timedelta(days=13 - i)
            val = min(CAP, series.get(str(dt), 0))
            points.append((left + (right - left) * i / 13, bottom - (bottom - top) * val / CAP))
        c.move_to(points[0][0], bottom)
        for x, y in points:
            c.line_to(x, y)
        c.line_to(right, bottom)
        c.close_path()
        color(c, GREEN, .12)
        c.fill()
        color(c, GREEN)
        c.set_line_width(1.8)
        for i, (x, y) in enumerate(points):
            c.move_to(x, y) if i == 0 else c.line_to(x, y)
        c.stroke()
        for x, y in points:
            c.arc(x, y, 2, 0, 2 * math.pi)
            c.fill()
        self.text(c, (today - timedelta(days=13)).strftime("%d %b"), left, 712, 6.8, MUTED)
        self.text(c, today.strftime("%d %b"), right - 32, 712, 6.8, MUTED)

        # ── Footer status line (y=734..768) ──
        if is_ot:
            footer_msg = f"● TIME LIMIT HIT ({format_clock(self.elapsed)} / {int(self.task_target//60)}m) · FINISH WHEN READY"
            footer_col = RED
        elif is_brk_ot:
            footer_msg = f"● BREAK OVER ({format_clock(self.break_elapsed())} / {int(self.break_total//60)}m) · CLICK START NEXT"
            footer_col = RED
        elif time.monotonic() < self.message_until and self.message:
            footer_msg = self.message
            footer_col = AMBER if self.break_running else GREEN
        elif total >= CAP:
            footer_msg = "Four hours done. Close the books. Go live."
            footer_col = GREEN
        elif 0 < total < 3600:
            rem_green = max(1, math.ceil((3600 - total) / 60))
            footer_msg = f"TODAY {today_min}/{budget_min} MIN · {rem_green}M TO EARN GREEN"
            footer_col = GREEN
        else:
            footer_msg = f"TODAY {today_min}/{budget_min} MIN · 4H CEILING"
            footer_col = GREEN
        self.text(c, footer_msg, 18, 734, 8.4, footer_col, "Bold", width=312)
        pyq_m = self.coach.pyq_minutes() if hasattr(self, "coach") else 40
        rec_m = self.coach.recall_minutes() if hasattr(self, "coach") else 10
        brk_m = self.coach.break_minutes() if hasattr(self, "coach") else 5
        self.text(c, f"{pyq_m}M PYQ → {brk_m}M BREAK → {rec_m}M RECALL → {brk_m}M BREAK → LECTURES", 18, 752, 6.5, MUTED)
        return False

    def click(self, area, event):
        ex, ey = event.x / self.scale, event.y / self.scale
        if event.button == 3:
            self.context_menu(event.button, event.time)
            return True
        if event.button != 1:
            return False
        for x, y, w, h, action, hint in self.hits:
            if x <= ex <= x + w and y <= ey <= y + h:
                action()
                self.area.queue_draw()
                return True
        if ey < 115:
            _, x, y = self.get_window().get_origin()
            self.drag = (event.x_root, event.y_root, x, y)
        return True

    def drag_motion(self, area, event):
        if self.drag is None:
            return False
        sx, sy, x, y = self.drag
        rect = self.workarea
        w, h = self.get_size()
        nx = max(rect.x, min(round(x + event.x_root - sx), rect.x + rect.width - w))
        ny = max(rect.y, min(round(y + event.y_root - sy), rect.y + rect.height - h))
        self.move(nx, ny)
        return True

    def drag_end(self, area, event):
        if self.drag is not None:
            self.drag = None
            self.save_position()
        return True

    def tooltip(self, area, x, y, keyboard, tip):
        x, y = x / self.scale, y / self.scale
        for bx, by, w, h, day, seconds in self.heat_boxes:
            if bx <= x < bx + w and by <= y < by + h:
                status = "green earned" if shade(seconds) > 0 else f"{max(0, 3600 - seconds)/60:.1f} min until first green"
                tip.set_text(f"{day:%a, %d %b %Y} · {seconds/60:.1f} minutes studied · {status}")
                return True
        for bx, by, w, h, action, hint in self.hits:
            if bx <= x < bx + w and by <= y < by + h:
                tip.set_text(hint)
                return True
        if y < 115:
            tip.set_text("Drag here to move · countdown date is editable in Settings")
            return True
        return False

    def tick(self):
        mono, boot, wall = time.monotonic(), self.boot_time(), self.ledger.now()
        delta = mono - self.last_tick
        if self.break_running:
            if boot - self.last_boot - delta > 2 or delta > 8:
                self.break_running = False
                self.break_remaining = 0.0
                self.break_overtime = 0.0
                self.break_overtime_notified = False
                self.set_message("Break ended after sleep/interruption.")
            else:
                if self.break_remaining > 0.01:
                    self.break_remaining = max(0.0, self.break_remaining - delta)
                    if self.break_remaining <= 0.01:
                        self.break_remaining = 0.0
                        self.break_overtime = max(0.05, self.break_overtime)
                        if not self.break_overtime_notified:
                            self.break_overtime_notified = True
                            if self.hud is not None:
                                self.hud.dismissed_for_run = False
                            self.set_message("Break over · click START NEXT when ready.", ttl=0)
                else:
                    self.break_overtime += delta
            self.update_hud()
        elif self.running:
            # Suspend, lock or scheduler stalls never create phantom study time.
            if boot - self.last_boot - delta > 2 or delta > 8:
                self.pause("Paused after sleep or a long interruption. Resume when ready.", flush=False)
                self.notify("Timer paused", "Sleep / interruption detected. Downtime was not counted.")
            else:
                credited = self.ledger.credit(self.last_wall, delta)
                self.elapsed += credited
                if credited + 0.001 < delta or self.ledger.total(wall.date()) >= CAP:
                    self.pause("Four hours done. Close the books. Go live.", flush=False)
                    self.notify("Four-hour limit reached", "Study saved. You hit today's 4h cap. Rest.")
                elif self.task_target and self.elapsed >= self.task_target and not self.overtime_notified:
                    # Calm, non-intrusive red indicator: keep counting overtime quietly without stealing focus.
                    self.overtime_notified = True
                    if self.hud is not None:
                        self.hud.dismissed_for_run = False
                    self.set_message("Time limit reached · finish & log when ready.", ttl=0)
                elif not self.task_target and self.elapsed >= 50 * 60 and not self.break_notified:
                    self.break_notified = True
                    self.set_message("50 minutes in. Stand up and drink water when ready.", ttl=15.0)
            self.update_hud()
        self.last_tick, self.last_boot, self.last_wall = mono, boot, wall
        self.area.queue_draw()
        return True

    def flush(self):
        if self.running:
            mono = time.monotonic()
            delta = mono - self.last_tick
            if 0 < delta < 8:
                self.elapsed += self.ledger.credit(self.last_wall, delta)
            self.last_tick = mono
            self.last_boot = self.boot_time()
            self.last_wall = self.ledger.now()

    def start_break(self, minutes=None, stage="recall_break"):
        if self.running:
            self.pause("Saved before break.")
        self.finalize_paused()
        if minutes is None:
            minutes = self.coach.break_minutes() if hasattr(self, "coach") else BREAK_MINUTES
        self.break_stage = stage or "recall_break"
        self.break_total = float(max(1, int(minutes)) * 60)
        self.break_remaining = self.break_total
        self.break_overtime = 0.0
        self.break_overtime_notified = False
        self.break_running = True
        self.last_tick = time.monotonic()
        self.last_boot = self.boot_time()
        self.last_wall = self.ledger.now()
        if self.hud is not None:
            self.hud.dismissed_for_run = False
        self.set_message(f"{int(minutes)}-min break started · not counted as study time.", ttl=10.0)
        self.update_hud()
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()

    def skip_break(self):
        if self.break_running:
            self.break_running = False
            self.break_remaining = 0.0
            self.break_overtime = 0.0
            self.break_overtime_notified = False
        if hasattr(self, "coach"):
            self.coach.mark_break_done(stage=self.break_stage)
        nxt = "Recall" if self.break_stage == "pyq_break" else "Lectures"
        self.set_message(f"Break done · Next up: {nxt}.", ttl=8.0)
        self.update_hud()
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()

    def finish_break_and_next(self):
        self.skip_break()
        if hasattr(self, "coach"):
            self.coach_next()

    def skip_current_step(self):
        if self.break_running:
            self.skip_break()
            return
        if not hasattr(self, "coach"):
            return
        task = self.next_step()
        if not task:
            self.set_message("No active step to skip.", ttl=5.0)
            return
        kind = task.get("kind")
        if kind == "pyq":
            self.coach.mark_pyq_done(skipped=True)
            self.set_message("Skipped PYQs for today · Restore anytime in PLAN.", ttl=8.0)
        elif kind == "break":
            self.coach.mark_break_done(stage=task.get("break_stage", "recall_break"))
            self.set_message("Skipped break · Ready for next step.", ttl=6.0)
        elif kind == "recall":
            self.coach.mark_recall_done(skipped=True)
            self.set_message("Skipped Recall for today · Restore anytime in PLAN.", ttl=8.0)
        elif kind == "learn":
            self.coach.skip_learn_topic(task["subject"], task["topic"])
            self.set_message("Skipped topic for today.", ttl=6.0)
        self.update_hud()
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()

    def open_gatetech_pyqs(self):
        url = self.cfg.get("pyq_url") or DEFAULT_PYQ_URL
        ok, err = open_url_in_brave(url)
        if hasattr(self, "coach"):
            self.coach.mark_pyq_launched()
        if ok:
            self.set_message("Opened gatetech.in PYQs in Brave.", ttl=8.0)
        else:
            self.set_message(f"Could not open Brave: {err}", ttl=10.0)
            self.notify("Could not open GateTech PYQs", err)
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()

    def toggle_hud(self):
        if self.hud is None:
            return
        if self.hud.get_visible():
            self.ledger.save_settings(hud_pinned=False)
            if self.running or self.break_running:
                self.hud.dismissed_for_run = True
            self.hud.hide()
            self.set_message("Heads-up timer hidden.", ttl=4.0)
        else:
            self.hud.dismissed_for_run = False
            self.ledger.save_settings(hud_pinned=True, hud_enabled=True)
            self.update_hud()
            self.set_message("Heads-up timer shown.", ttl=4.0)
        if hasattr(self, "render_frame"):
            self.render_frame()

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
            self.last_tick = time.monotonic()
            self.last_boot = self.boot_time()
            self.last_wall = self.ledger.now()
            if self.hud is not None:
                self.hud.dismissed_for_run = False
            self.set_message("Free focus started · earn the next green square.", ttl=8.0)
            self.update_hud()
            self.trigger_sync(force=True)
            if hasattr(self, "render_frame"):
                self.render_frame()
        else:
            self.set_message("Four hours is the ceiling. Tomorrow gets a fresh start.", ttl=10.0)
            self.notify("Daily limit reached", "Your four hours are saved. More work can wait until tomorrow.")
        self.area.queue_draw()

    def hud_pause(self, message="Paused · click ▶ to resume same session."):
        """Pause from HUD without closing out or creating a new session (resumable same day)."""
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
                "id": sid,
                "day": str(self.ledger.now().date()),
                "elapsed": saved_elapsed,
                "subject": self.cfg.get("subject", ""),
                "topic": self.cfg.get("topic", ""),
                "activity": activity,
                "task": self.current_task,
                "target": self.task_target,
                "overtime_notified": self.overtime_notified,
                "break_notified": self.break_notified,
            }
            self.ledger.paused_id = sid
        if self.hud is not None:
            self.hud.dismissed_for_run = False
        if message:
            self.set_message(message, ttl=8.0)
        self.update_hud()
        self.trigger_sync(force=True)
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()

    def resume_paused(self):
        """Resume the same-day paused session without creating a new DB session."""
        if self.running or not self.has_paused_session():
            return False
        ps = self.paused_session
        if not self.ledger.resume(ps["id"]):
            self.finalize_paused()
            self.set_message("Daily ceiling reached. Rest.", ttl=10.0)
            if hasattr(self, "render_frame"):
                self.render_frame()
            return False
        self.paused_session = None
        self.running = True
        self.elapsed = ps["elapsed"]
        self.current_task = ps["task"]
        self.task_target = ps["target"]
        self.overtime_notified = ps.get("overtime_notified", False)
        self.break_notified = ps.get("break_notified", False)
        self.last_tick = time.monotonic()
        self.last_boot = self.boot_time()
        self.last_wall = self.ledger.now()
        if self.hud is not None:
            self.hud.dismissed_for_run = False
        self.set_message("Resumed same session.", ttl=5.0)
        self.update_hud()
        self.trigger_sync(force=True)
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()
        return True

    def finish_paused(self, open_rate=True):
        """End a HUD-paused session and open the quick check-in/rating."""
        if not self.has_paused_session():
            return
        self.paused_session = None
        self.ledger.paused_id = None
        self.elapsed = 0.0
        self.current_task = None
        self.task_target = None
        self.overtime_notified = False
        self.update_hud()
        if hasattr(self, "render_frame"):
            self.render_frame()
        if open_rate:
            self.rate_after_stop()

    def hud_toggle(self):
        """HUD inline button: pause/resume same session cleanly; finish & log when overtime."""
        if self.is_break_overtime():
            self.finish_break_and_next()
            return
        if self.break_running:
            self.skip_break()
            return
        if self.is_overtime():
            self.pause("Session saved. Quick check-in.")
            self.rate_after_stop()
            return
        if self.running:
            self.hud_pause()
            return
        if self.has_paused_session():
            self.resume_paused()
            return
        self.toggle()

    def toggle(self):
        if self.is_break_overtime():
            self.finish_break_and_next()
            return
        if self.break_running:
            self.skip_break()
            return
        if self.running:
            self.pause("Session saved. Quick check-in.")
            self.rate_after_stop()
            return
        if self.has_paused_session():
            self.resume_paused()
            return
        if hasattr(self, "coach"):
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
        was_running = self.running
        self.running = False
        self.overtime_notified = False
        self.paused_session = None
        self.ledger.paused_id = None
        self.ledger.pause()
        if self.elapsed < 30:
            self.elapsed = 0.0
        if message:
            self.set_message(message, ttl=8.0)
        self.update_hud()
        if was_running:
            self.trigger_sync(force=True)

    def get_rivals(self):
        if not self.cfg.get("room_code") or not hasattr(self, "sync"):
            return []
        return self.sync.rivals(self.cfg.get("member_id") or "")

    def trigger_sync(self, force=False):
        if not self.cfg.get("sync_enabled", True):
            return
        room_code = (self.cfg.get("room_code") or "").strip()
        if len(room_code) < 4:
            return
        interval = 90.0 if (self.running or self.break_running) else 300.0
        now_m = time.monotonic()
        if not force and (now_m - self._last_sync_mono) < interval:
            return
        self._last_sync_mono = now_m
        name = (self.cfg.get("display_name") or "").strip() or "Student"
        mid = make_member_id(name, self.cfg.get("member_id") or "")
        if mid != self.cfg.get("member_id"):
            self.ledger.save_settings(member_id=mid)
        coach = getattr(self, "coach", None)
        payload = build_payload(self.ledger, coach, self.running, self.break_running, self.current_task, name)
        def done(ok, err):
            if ok:
                GLib.idle_add(self._after_sync_render)
        self.sync.sync_async(room_code, mid, payload, sync_url=self.cfg.get("sync_url"), on_done=done)

    def _after_sync_render(self):
        if hasattr(self, "render_frame"):
            self.render_frame()
        else:
            self.area.queue_draw()
        return False

    def show_rivals(self):
        if hasattr(self, "coach"):
            coach_ui.show_rivals(self)

    def notify(self, title, body):
        try:
            Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None,
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications", None
            ).call_sync(
                "Notify",
                GLib.Variant("(susssasa{sv}i)", ("LOCK IN", 0, str(BASE / "icon.svg"), title, body, [], {}, 7000)),
                Gio.DBusCallFlags.NONE, 1500, None
            )
        except GLib.Error:
            pass

    def subject_menu(self):
        menu = Gtk.Menu()
        for subject in self.cfg["subjects"]:
            item = Gtk.MenuItem(label=("●  " if subject == self.cfg["subject"] else "    ") + subject)
            item.connect("activate", lambda _, s=subject: self.select_subject(s))
            menu.append(item)
        menu.show_all()
        menu.popup_at_pointer(None)

    def select_subject(self, subject, user=True):
        if subject not in self.cfg["subjects"]:
            return
        if self.running:
            self.pause("Subject changed. Start when you're ready.")
        if self.has_paused_session() and subject != self.cfg.get("subject"):
            self.finalize_paused()
        if user:
            self.manual_topic_override = True
        self.elapsed = 0.0
        topic = self.cfg.get("selected_topics", {}).get(subject, "")
        avail_topics = self.cfg.get("topics", {}).get(subject, [])
        if topic not in avail_topics:
            topic = ""
        if not topic and user and hasattr(self, "coach") and subject != "Mixed PYQs / Mock Test":
            roots = self.coach.roots(subject)
            topic = next((t for t in roots if not self.coach.covered(subject, t)), roots[0] if roots else "")
            if topic:
                selected = dict(self.cfg.get("selected_topics", {}))
                selected[subject] = topic
                self.ledger.save_settings(selected_topics=selected)
        self.ledger.save_settings(subject=subject, topic=topic)
        if self.chart_subject:
            self.chart_subject = subject
            self.chart_topic = None
        self.update_hud()
        self.area.queue_draw()

    def topic_menu(self):
        self.edit_topics()

    def select_topic(self, topic, user=True):
        subject = self.cfg["subject"]
        if topic and topic not in self.cfg.get("topics", {}).get(subject, []):
            return
        if self.running:
            self.pause("Subtopic changed. Start when you are ready.")
        if self.has_paused_session() and topic != self.cfg.get("topic", ""):
            self.finalize_paused()
        if user:
            self.manual_topic_override = True
        self.elapsed = 0.0
        selected = dict(self.cfg.get("selected_topics", {}))
        selected[subject] = topic
        self.ledger.save_settings(topic=topic, selected_topics=selected)
        if self.chart_topic is not None:
            self.chart_topic = topic
        self.update_hud()
        self.area.queue_draw()

    def edit_topics(self):
        subject = self.cfg["subject"]
        dlg = Gtk.Dialog(title=f"Topics · {subject}", modal=True)
        dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save topics", Gtk.ResponseType.OK)
        dlg.set_default_size(510, 420)
        dlg.set_keep_above(True)
        box = dlg.get_content_area()
        box.set_border_width(18)
        box.set_spacing(12)
        label = Gtk.Label(label="One topic per line. Use / to add deeper subtopics.\nExample: Propositional Logic / Truth Tables", xalign=0)
        box.pack_start(label, False, False, 0)
        view = Gtk.TextView()
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.get_buffer().set_text("\n".join(self.cfg.get("topics", {}).get(subject, [])))
        scroll = Gtk.ScrolledWindow()
        scroll.add(view)
        box.pack_start(scroll, True, True, 0)
        note = Gtk.Label(label="Changing this list keeps all previously logged study time.", xalign=0)
        box.pack_start(note, False, False, 0)
        dlg.show_all()
        dlg.present()
        if dlg.run() == Gtk.ResponseType.OK:
            buf = view.get_buffer()
            lines = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).splitlines()
            topics = list(dict.fromkeys(" / ".join(p.strip() for p in line.split("/") if p.strip())[:180]
                                        for line in lines if line.strip().strip("/").strip()))
            mapping = dict(self.cfg.get("topics", {}))
            mapping[subject] = topics
            self.ledger.save_settings(topics=mapping)
            if self.cfg.get("topic", "") and self.cfg["topic"] not in topics:
                self.select_topic("")
        dlg.destroy()
        self.area.queue_draw()

    def toggle_chart(self):
        if self.chart_subject is None:
            self.chart_subject = self.cfg["subject"]
            self.chart_topic = None
        elif self.chart_topic is None and self.cfg.get("topic"):
            self.chart_topic = self.cfg["topic"]
        else:
            self.chart_subject = None
            self.chart_topic = None
        self.area.queue_draw()

    def mission(self):
        self.ledger.toggle_mission()
        self.area.queue_draw()

    def toggle_compact(self):
        self.compact = not self.compact
        self.ledger.save_settings(compact=self.compact)
        self.resize_widget()

    def position_changed(self, *_):
        if hasattr(self, "position_timer"):
            if self.position_timer:
                GLib.source_remove(self.position_timer)
            self.position_timer = GLib.timeout_add(500, self.save_position)
        return False

    def save_position(self):
        x, y = self.get_position()
        self.ledger.save_settings(x=x, y=y)
        self.position_timer = None
        return False

    def context_menu(self, button=3, ts=0):
        menu = Gtk.Menu()
        items = [
            ("Start next (break over)" if self.is_break_overtime() else ("Skip break" if self.break_running else ("Finish & log" if self.is_overtime() else ("Pause & log" if self.running else "Start next step"))), self.toggle),
            ("Skip current step today", self.skip_current_step),
            ("Free focus (ignore daily flow)", self.start_free_focus),
            ("Open GateTech PYQs ↗", self.open_gatetech_pyqs),
            ("Rivals & Syllabus Diff (VS)", self.show_rivals),
            ("Hide heads-up timer" if (self.hud and self.hud.get_visible()) else "Show heads-up timer", self.toggle_hud),
            ("Start 5-min break" if not self.break_running else "Skip 5-min break",
             self.skip_break if self.break_running else self.start_break),
            ("Today's plan", self.show_coach_plan),
            ("Syllabus & stats", lambda: coach_ui.show_syllabus(self) if hasattr(self, "coach") else None),
            ("Expand" if self.compact else "Compact mode", self.toggle_compact),
            ("History & export", self.history),
            ("Settings", self.settings),
            ("Quit & save", self.quit),
        ]
        for label, action in items:
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _, a=action: a())
            menu.append(item)
        menu.show_all()
        menu.popup(None, None, None, None, button, ts or Gtk.get_current_event_time())

    def rate_session(self):
        if hasattr(self, "coach"):
            coach_ui.rate_session(self)

    def rate_after_stop(self):
        """A stopped session is rated before anything else may start."""
        if not hasattr(self, "coach"):
            return
        try:
            coach_ui.rate_session(self, force=True)
        finally:
            self.render_frame()
            self.update_hud()

    def show_coach_plan(self):
        if hasattr(self, "coach"):
            coach_ui.show_plan(self)

    def toggle_covered(self):
        if not hasattr(self, "coach") or not self.cfg.get("topic"):
            self.set_message("Select a topic first before marking Covered.", ttl=6.0)
            return
        self.coach.cover(self.cfg["subject"], self.cfg["topic"], not self.coach.covered(self.cfg["subject"], self.cfg["topic"]))
        self.trigger_sync(force=True)
        self.render_frame()

    def coach_next(self):
        if self.coach.pending():
            return self.rate_session()
        tasks = [t for t in self.coach.plan()["tasks"] if t.get("startable", True)]
        if tasks:
            self.start_coach_task(tasks[0])
        else:
            self.show_coach_plan()

    def start_coach_task(self, task, follow_task_topic=False):
        if not task or not task.get("startable", True):
            return
        kind = task.get("kind")
        if kind == "pyq_launch":
            self.open_gatetech_pyqs()
            return
        if kind == "break":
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
        if kind == "pyq":
            subject = self.cfg["subject"]
            topic = self.cfg.get("topic", "")
            if not self.coach.pyq_launched():
                open_url_in_brave(self.cfg.get("pyq_url") or DEFAULT_PYQ_URL)
                self.coach.mark_pyq_launched()
            if not self.ledger.begin(subject, topic=topic, activity="pyq"):
                self.set_message("Daily ceiling reached. Rest.", ttl=10.0)
                return
            self.running = True
            self.elapsed = 0.0
            self.break_notified = False
            self.overtime_notified = False
            self.task_target = task["minutes"] * 60
            self.current_task = task
            self.last_tick = time.monotonic()
            self.last_boot = self.boot_time()
            self.last_wall = self.ledger.now()
            if self.hud is not None:
                self.hud.dismissed_for_run = False
            self.set_message(f"{task['minutes']}m PYQ started · calm red light at {task['minutes']}m.", ttl=8.0)
            self.update_hud()
            self.trigger_sync(force=True)
            self.render_frame()
            return
        if follow_task_topic:
            self.manual_topic_override = False
        if kind == "learn" and not follow_task_topic and self.manual_topic_override and self.cfg.get("subject"):
            subject = self.cfg["subject"]
            topic = self.cfg.get("topic", "")
            active_task = dict(task)
            active_task["subject"] = subject
            active_task["topic"] = topic
        else:
            subject, topic = task["subject"], task["topic"]
            active_task = task
            topics = dict(self.cfg.get("topics", {}))
            if topic and topic not in topics.get(subject, []):
                topics[subject] = list(topics.get(subject, [])) + [topic]
                self.ledger.save_settings(topics=topics)
            self.select_subject(subject, user=False)
            self.select_topic(topic, user=False)
        if not self.ledger.begin(subject, topic=topic, activity=kind):
            self.set_message("Daily ceiling reached. Rest.", ttl=10.0)
            return
        self.running = True
        self.elapsed = 0.0
        self.break_notified = False
        self.overtime_notified = False
        self.task_target = active_task["minutes"] * 60
        self.current_task = active_task
        self.last_tick = time.monotonic()
        self.last_boot = self.boot_time()
        self.last_wall = self.ledger.now()
        if self.hud is not None:
            self.hud.dismissed_for_run = False
        self.set_message(active_task["steps"], ttl=8.0)
        self.update_hud()
        self.trigger_sync(force=True)
        self.render_frame()

    def key(self, window, event):
        if event.keyval == Gdk.KEY_space:
            self.toggle()
            return True
        if event.keyval == Gdk.KEY_Escape:
            self.toggle_compact()
            return True
        return False

    def settings(self):
        dlg = Gtk.Dialog(title="LOCK IN · Your setup", transient_for=self, modal=True)
        dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save", Gtk.ResponseType.OK)
        dlg.set_default_size(470, 640)
        dlg.set_keep_above(True)
        box = dlg.get_content_area()
        box.set_border_width(18)
        box.set_spacing(8)
        def field(label, widget):
            lab = Gtk.Label(label=label, xalign=0)
            box.pack_start(lab, False, False, 0)
            box.pack_start(widget, False, False, 0)
        exam = Gtk.Entry(text=self.cfg["target"])
        field("Countdown date (YYYY-MM-DD)", exam)
        provisional = Gtk.CheckButton(label="Planning date — official 2028 date is not confirmed")
        provisional.set_active(self.cfg["provisional"])
        box.pack_start(provisional, False, False, 0)
        goal = Gtk.SpinButton.new_with_range(15, 240, 15)
        goal.set_value(min(240, self.cfg["goal_minutes"]))
        field("Daily target in minutes · 4 hours (240 min) is the hard cap", goal)
        timers_row = Gtk.Box(spacing=10)
        pyq_spin = Gtk.SpinButton.new_with_range(10, 120, 5)
        pyq_spin.set_value(int(self.cfg.get("pyq_minutes", 40)))
        brk_spin = Gtk.SpinButton.new_with_range(1, 30, 1)
        brk_spin.set_value(int(self.cfg.get("break_minutes", 5)))
        timers_row.pack_start(Gtk.Label(label="PYQ (min):"), False, False, 0)
        timers_row.pack_start(pyq_spin, True, True, 0)
        timers_row.pack_start(Gtk.Label(label="Break (min):"), False, False, 0)
        timers_row.pack_start(brk_spin, True, True, 0)
        field("Session timers · Recall auto-scales 10m → 15m with covered topics", timers_row)
        name_row = Gtk.Box(spacing=8)
        disp_name = Gtk.Entry(text=self.cfg.get("display_name") or "")
        disp_name.set_placeholder_text("Your display name")
        room_code = Gtk.Entry(text=self.cfg.get("room_code") or "")
        room_code.set_placeholder_text("Shared room code (optional)")
        name_row.pack_start(disp_name, True, True, 0)
        name_row.pack_start(room_code, True, True, 0)
        field("Rival sync · Your name & shared Room Code", name_row)
        pyq_entry = Gtk.Entry(text=self.cfg.get("pyq_url") or DEFAULT_PYQ_URL)
        field("GateTech PYQ URL (opened via START DAY / PYQ ↗ in Brave)", pyq_entry)
        auto_pyq = Gtk.CheckButton(label="Auto-open GateTech PYQs on widget startup (once per new day)")
        auto_pyq.set_active(bool(self.cfg.get("auto_open_pyq", False)))
        box.pack_start(auto_pyq, False, False, 0)
        hud_auto = Gtk.CheckButton(label="Auto-show floating heads-up timer during active sessions & breaks")
        hud_auto.set_active(bool(self.cfg.get("hud_enabled", True)))
        box.pack_start(hud_auto, False, False, 0)
        opacity = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, .2, .98, .02)
        opacity.set_value(self.cfg["opacity"])
        opacity.set_digits(2)
        field("Glass opacity · lower = more transparent", opacity)
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, .65, 1.25, .05)
        scale.set_value(self.scale)
        scale.set_digits(2)
        field("Widget size", scale)
        subjects = Gtk.TextView()
        subjects.get_buffer().set_text("\n".join(self.cfg["subjects"]))
        scroll = Gtk.ScrolledWindow()
        scroll.set_size_request(-1, 90)
        scroll.add(subjects)
        field("Subjects · one per line", scroll)
        note = Gtk.Label(
            label="Nepal time · first green requires 60 full minutes per day.\nGlobal shortcut command: python3 gate_widget.py --toggle / --hud / --pyq",
            xalign=0
        )
        note.set_line_wrap(True)
        box.pack_start(note, False, False, 0)
        error = Gtk.Label(xalign=0)
        box.pack_start(error, False, False, 0)
        dlg.show_all()
        while dlg.run() == Gtk.ResponseType.OK:
            try:
                target = date.fromisoformat(exam.get_text().strip())
                if target.year != 2028:
                    raise ValueError("Choose your GATE date in 2028.")
                buffer = subjects.get_buffer()
                names = list(dict.fromkeys(
                    s.strip()[:100] for s in buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False).splitlines() if s.strip()
                ))
                if not names:
                    raise ValueError("Add at least one subject.")
                if self.running:
                    self.pause("Settings saved. Resume when ready.")
                selected = self.cfg["subject"] if self.cfg["subject"] in names else names[0]
                selected_topic = self.cfg.get("topic", "") if selected == self.cfg["subject"] else self.cfg.get("selected_topics", {}).get(selected, "")
                if selected_topic not in self.cfg.get("topics", {}).get(selected, []):
                    selected_topic = ""
                pyq_url = pyq_entry.get_text().strip() or DEFAULT_PYQ_URL
                dname = disp_name.get_text().strip()[:40]
                rcode = room_code.get_text().strip().upper()[:32]
                mid = make_member_id(dname or "Student", self.cfg.get("member_id") or "") if rcode else (self.cfg.get("member_id") or "")
                self.ledger.save_settings(
                    target=str(target), provisional=provisional.get_active(),
                    goal_minutes=goal.get_value_as_int(), opacity=opacity.get_value(),
                    subjects=names, subject=selected, topic=selected_topic, pinned=False,
                    scale=scale.get_value(), pyq_url=pyq_url,
                    pyq_minutes=pyq_spin.get_value_as_int(), break_minutes=brk_spin.get_value_as_int(),
                    auto_open_pyq=auto_pyq.get_active(), hud_enabled=hud_auto.get_active(),
                    display_name=dname, room_code=rcode, member_id=mid
                )
                self.scale = self.cfg["scale"]
                self.resize_widget()
                self.update_hud()
                self.trigger_sync(force=True)
                break
            except ValueError as e:
                error.set_text(str(e) if "2028" in str(e) or "subject" in str(e) else "Use a valid date: YYYY-MM-DD.")
        dlg.destroy()
        self.area.queue_draw()

    def history(self):
        self.flush()
        dlg = Gtk.Dialog(title="LOCK IN · Study ledger", transient_for=self)
        dlg.add_buttons("Export CSV", 10, "Close", Gtk.ResponseType.CLOSE)
        dlg.set_default_size(620, 530)
        dlg.set_keep_above(True)
        box = dlg.get_content_area()
        box.set_border_width(15)
        box.set_spacing(10)
        header = Gtk.Label(label="Real sessions. Real time. No invented streaks.", xalign=0)
        box.pack_start(header, False, False, 0)
        picker = Gtk.Calendar()
        picker.select_month(self.ledger.now().month - 1, self.ledger.now().year)
        picker.select_day(self.ledger.now().day)
        box.pack_start(picker, False, False, 0)
        totals = Gtk.Label(xalign=0)
        totals.set_line_wrap(True)
        box.pack_start(totals, False, False, 0)
        topic_store = Gtk.ListStore(str, str, str)
        def update(*_):
            yy, mm, dd = picker.get_date()
            dt = date(yy, mm + 1, dd)
            totals.set_text(f"{dt:%d %b %Y} · {self.ledger.total(dt)/60:.1f} min / 240 min maximum")
            topic_store.clear()
            for subject, topic, seconds in self.ledger.topic_totals(dt):
                topic_store.append([subject, topic or "General / unspecified", f"{seconds/60:.2f} min"])
        update()
        picker.connect("day-selected", update)
        store = Gtk.ListStore(str, str, str, str)
        for started, subject, topic, seconds in self.ledger.sessions():
            dt = datetime.fromisoformat(started)
            store.append([dt.strftime("%d %b %Y · %H:%M"), subject, topic or "General / unspecified", f"{seconds/60:.2f} min"])
        tree = Gtk.TreeView(model=store)
        for i, title in enumerate(["SUBMITTED", "SUBJECT", "TOPIC / PART", "TIME STUDIED"]):
            tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=i))
        sc = Gtk.ScrolledWindow()
        sc.add(tree)
        sc.set_min_content_height(140)
        notebook = Gtk.Notebook()
        notebook.append_page(sc, Gtk.Label(label="Sessions"))
        topic_tree = Gtk.TreeView(model=topic_store)
        for i, title in enumerate(["SUBJECT", "TOPIC / PART", "TIME STUDIED"]):
            topic_tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=i))
        topic_scroll = Gtk.ScrolledWindow()
        topic_scroll.add(topic_tree)
        notebook.append_page(topic_scroll, Gtk.Label(label="Topic totals · selected date"))
        box.pack_start(notebook, True, True, 0)
        caption = Gtk.Label(label="Latest 500 sessions shown · CSV includes the complete ledger.\nThe heatmap and graph combine all saved sessions per date.", xalign=0)
        box.pack_start(caption, False, False, 0)
        dlg.show_all()
        while dlg.run() == 10:
            self.export(dlg)
        dlg.destroy()

    def export(self, parent):
        self.flush()
        chooser = Gtk.FileChooserDialog(title="Export your study history", transient_for=parent,
                                        action=Gtk.FileChooserAction.SAVE)
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save", Gtk.ResponseType.OK)
        chooser.set_current_name("gate-study-history.csv")
        chooser.set_current_folder(str(BASE))
        chooser.set_do_overwrite_confirmation(True)
        if chooser.run() == Gtk.ResponseType.OK:
            try:
                self.ledger.export(chooser.get_filename())
            except OSError as e:
                msg = Gtk.MessageDialog(transient_for=parent, message_type=Gtk.MessageType.ERROR,
                                        buttons=Gtk.ButtonsType.CLOSE, text=str(e))
                msg.run()
                msg.destroy()
        chooser.destroy()

    def quit(self, *_):
        self.break_running = False
        self.pause()
        self.save_position()
        if self.hud is not None:
            self.hud.hide()
        self.tray.set_visible(False)
        self.ledger.close()
        Gtk.main_quit()
        return True


class WallpaperBackend(Widget):
    """Render into a native Cinnamon desklet; the GTK host never maps a window."""
    def show_all(self):
        pass

    def save_position(self):
        self.position_timer = None
        return False

    def __init__(self, ledger):
        super().__init__(ledger)
        # Add the two explicit DM parts from the existing syllabus, keeping custom topics.
        topics = dict(self.cfg.get("topics", {}))
        dm = list(topics.get("Discrete Mathematics", []))
        insert = dm.index("Sets, Relations & Functions") + 1 if "Sets, Relations & Functions" in dm else len(dm)
        for topic in reversed(["Partial Orders & Lattices", "Monoids & Groups"]):
            if topic not in dm:
                dm.insert(insert, topic)
        topics["Discrete Mathematics"] = dm
        if topics != self.cfg.get("topics"):
            self.ledger.save_settings(topics=topics)
        self.coach = Coach(ledger)
        self.hud = HeadsUpHUD(self)
        restore_file = DATA / "update-resume.json"
        if restore_file.exists():
            try:
                restore = json.loads(restore_file.read_text())
                sid = int(restore["session"])
                row = self.ledger.db.execute("SELECT subject,topic,seconds FROM sessions WHERE id=?", (sid,)).fetchone()
                if row and time.time() - restore_file.stat().st_mtime < 120 and self.ledger.total() < CAP:
                    self.ledger.active = sid
                    self.running = True
                    self.elapsed = row[2]
                    self.current_task = restore.get("task")
                    self.task_target = self.current_task["minutes"] * 60 if self.current_task else None
                    self.break_notified = self.elapsed >= 3000
                    self.last_tick = time.monotonic()
                    self.last_boot = self.boot_time()
                    self.last_wall = self.ledger.now()
                    self.coach.set_meta("introduced_after_session", min(self.coach.meta("introduced_after_session", sid), sid - 1))
            except (ValueError, KeyError, OSError):
                pass
            finally:
                restore_file.unlink(missing_ok=True)
        vault = self.cfg.get("coach_vault")
        if vault:
            self.coach.import_progress(Path(vault) / "Progress.md")
        self.coach_plan = self.coach.plan()
        self.last_coach_export = 0.0
        self._last_render_minute = ""
        self._had_transient_msg = False
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket_path = DATA / "control.sock"
        self.socket_path.unlink(missing_ok=True)
        self.socket.bind(str(self.socket_path))
        self.socket_path.chmod(0o600)
        self.socket.setblocking(False)
        GLib.io_add_watch(self.socket.fileno(), GLib.IO_IN, self.command)
        self.render_frame()
        self.update_hud()
        self.trigger_sync(force=True)
        if not (self.cfg.get("display_name") or "").strip():
            GLib.timeout_add(600, lambda: (self.show_rivals(), False)[1])
        # Optional auto-open of gatetech.in on first start of a new day if enabled in Settings
        if self.cfg.get("auto_open_pyq", False) and not self.coach.pyq_launched():
            GLib.timeout_add(1200, lambda: (self.open_gatetech_pyqs(), False)[1])

    def render_frame(self):
        self.coach_plan = self.coach.plan()
        width = round(W * self.scale)
        height = round((MINI_H if self.compact else FULL_H) * self.scale)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        self.draw(self.area, cairo.Context(surface))
        temporary = DATA / "widget-frame.new.png"
        surface.write_to_png(str(temporary))
        temporary.replace(DATA / "widget-frame.png")
        scale = self.scale
        hits = [[x*scale, y*scale, w*scale, h*scale, hint, action.__name__] for x, y, w, h, action, hint in self.hits]
        tips = []
        for x, y, w, h, day, seconds in self.heat_boxes:
            status = "green earned" if shade(seconds) else f"{max(0, 3600 - seconds)/60:.1f} min until first green"
            tips.append([x*scale, y*scale, w*scale, h*scale, f"{day:%d %b %Y} · {seconds/60:.1f} min · {status}"])
        temporary = DATA / "widget-state.new.json"
        temporary.write_text(json.dumps({
            "width": width, "height": height, "hits": hits, "tooltips": tips + hits,
            "subjects": self.cfg["subjects"], "subject": self.cfg["subject"],
            "topics": self.cfg.get("topics", {}), "topic": self.cfg.get("topic", ""),
            "scale": scale, "pid": os.getpid(),
            "coach": self.coach_plan, "coverage": self.coach.snapshot(),
            "running": self.running, "break_running": self.break_running,
            "overtime": self.is_overtime(), "alert": self.is_alert_active(),
            "hud_visible": bool(self.hud and self.hud.get_visible()),
            "runtime": {
                "task": self.current_task, "target": self.task_target,
                "elapsed": self.elapsed, "break_remaining": self.break_remaining,
                "break_overtime": self.break_overtime, "break_elapsed": self.break_elapsed() if self.break_running else 0.0,
                "break_total": self.break_total
            }
        }))
        temporary.replace(DATA / "widget-state.json")
        self._last_render_minute = self.ledger.now().strftime("%Y-%m-%d %H:%M")
        self._had_transient_msg = time.monotonic() < self.message_until
        if time.monotonic() - self.last_coach_export > 15:
            try:
                self.coach.export_daily(self.cfg.get("coach_vault"), self.coach_plan)
                self.coach.export_progress(self.cfg.get("coach_vault"))
            except OSError as error:
                print("Daily note export:", error, flush=True)
            self.last_coach_export = time.monotonic()

    def tick(self):
        try:
            was_running = self.running
            was_break = self.break_running
            result = super().tick()
            now_minute = self.ledger.now().strftime("%Y-%m-%d %H:%M")
            msg_active = time.monotonic() < self.message_until
            need_render = (
                self.running or was_running
                or self.break_running or was_break
                or (self._had_transient_msg and not msg_active)
                or (now_minute != self._last_render_minute)
            )
            if need_render:
                self.render_frame()
            self.trigger_sync(force=False)
            return result
        except Exception as exc:
            log_error("WallpaperBackend.tick", exc)
            return True

    def command(self, *_):
        try:
            data = json.loads(self.socket.recv(8192))
            op = data.get("op")
            actions = {
                "toggle": self.toggle, "pause": self.pause, "compact": self.toggle_compact,
                "skip_step": self.skip_current_step, "free_focus": self.start_free_focus,
                "history": self.history, "settings": self.settings, "edit_topics": self.edit_topics,
                "rate": self.rate_session, "coach_plan": self.show_coach_plan,
                "covered": self.toggle_covered, "coach_next": self.coach_next,
                "syllabus": lambda: coach_ui.show_syllabus(self),
                "rivals": self.show_rivals,
                "hud": self.toggle_hud, "pyq": self.open_gatetech_pyqs,
                "break": lambda: self.skip_break() if self.break_running else self.start_break(),
            }
            if op == "click":
                x, y = float(data["x"]) / self.scale, float(data["y"]) / self.scale
                for bx, by, w, h, action, hint in self.hits:
                    if bx <= x < bx + w and by <= y < by + h:
                        if action.__name__ not in ("subject_menu", "topic_menu"):
                            action()
                        break
            elif op == "select_subject":
                self.select_subject(str(data.get("subject", "")))
            elif op == "select_topic":
                self.select_topic(str(data.get("topic", "")))
            elif op == "coach_budget":
                minutes = max(0, min(240, int(data.get("minutes", 0))))
                self.coach.set_budget(math.ceil(self.ledger.total() / 60) + minutes if minutes else 0)
            elif op in actions:
                actions[op]()
            self.render_frame()
            self.update_hud()
        except (ValueError, KeyError, BlockingIOError):
            pass
        except Exception as exc:
            log_error("WallpaperBackend.command", exc)
        return True

    def quit(self, *args):
        self.break_running = False
        try:
            self.pause()
            self.render_frame()
        except Exception as exc:
            log_error("WallpaperBackend.quit", exc)
        if hasattr(self, "socket"):
            try:
                self.socket.close()
            except OSError:
                pass
            self.socket_path.unlink(missing_ok=True)
        return super().quit(*args)


def send_remote(op):
    sock_path = DATA / "control.sock"
    if not sock_path.exists():
        print("LOCK IN backend is not running.", file=sys.stderr)
        return 1
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.sendto(json.dumps({"op": op}).encode("utf-8"), str(sock_path))
        return 0
    except OSError as exc:
        print(f"Could not contact LOCK IN backend: {exc}", file=sys.stderr)
        return 1
    finally:
        s.close()


def print_status():
    state_path = DATA / "widget-state.json"
    if not state_path.exists():
        print("LOCK IN: no state file")
        return 1
    st = json.loads(state_path.read_text())
    rt = st.get("runtime", {})
    leaf, _ = split_topic(st.get("topic", ""))
    if st.get("break_running"):
        bot = rt.get("break_overtime", 0)
        bel = rt.get("break_elapsed", 0)
        btot = int(rt.get("break_total", 300) // 60)
        if bot > 0.01:
            print(f"BREAK OVER {format_clock(bel)} / {btot}m (click to start next)")
        else:
            print(f"BREAK {format_clock(bel)} / {btot}m (not counted)")
    elif st.get("running"):
        target = rt.get("target")
        elapsed = rt.get("elapsed", 0)
        clk = format_clock(elapsed, countdown=False)
        tgt = f" / {int(target//60)}m" if target else ""
        tag = "OVERTIME" if (target and elapsed >= target) else "RUNNING"
        print(f"{tag} {clk}{tgt} · {st.get('subject')} › {leaf or 'General'}")
    else:
        coach = st.get("coach", {})
        print(f"IDLE · {coach.get('studied', 0):.0f}/{coach.get('budget', 180)}m today · {coach.get('due_count', 0)} due · {st.get('subject')} › {leaf or 'General'}")
    return 0


def install():
    """Install launchers without changing other desktop or application settings."""
    entry = ("[Desktop Entry]\nType=Application\nName=LOCK IN — GATE CS 2028\n"
             "Comment=Transparent study timer, countdown and local study ledger\n"
             f'Exec=/usr/bin/python3 "{BASE / "gate_widget.py"}"\n'
             f"Icon={BASE / 'icon.svg'}\nTerminal=false\nCategories=Education;Utility;\n"
             "StartupNotify=false\nX-GNOME-Autostart-enabled=true\n")
    for directory in [Path.home() / ".local/share/applications", Path.home() / ".config/autostart"]:
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / "gate-lock-in.desktop"
        if destination.exists() and destination.read_text() != entry:
            raise RuntimeError(f"Refusing to overwrite a different launcher: {destination}")
        destination.write_text(entry)
        destination.chmod(0o755)
        print(f"Installed {destination}")
    uuid = "lock-in-gate@local"
    directory = Path.home() / ".local/share/cinnamon/desklets" / uuid
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "desklet.js").write_text((BASE / "desklet.js").read_text())
    (directory / "metadata.json").write_text(json.dumps({
        "uuid": uuid, "name": "LOCK IN — GATE CS 2028",
        "description": "Transparent wallpaper study timer and honest activity heatmap",
        "version": "1.1", "max-instances": 1, "prevent-decorations": True, "backend-path": str(BASE)
    }, indent=2))
    settings = Gio.Settings.new("org.cinnamon")
    enabled = settings.get_strv("enabled-desklets")
    own = [value for value in enabled if value.startswith(uuid + ":")]
    if not own:
        identifier = settings.get_int("next-desklet-id")
        settings.set_int("next-desklet-id", identifier + 1)
        enabled.append(f"{uuid}:{identifier}:1650:150")
        settings.set_strv("enabled-desklets", enabled)
        Gio.Settings.sync()
    print("Installed and enabled native Cinnamon wallpaper desklet")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--toggle", action="store_true", help="Start or pause focus timer")
    parser.add_argument("--hud", action="store_true", help="Toggle floating heads-up timer")
    parser.add_argument("--pyq", action="store_true", help="Open GateTech PYQs in Brave")
    parser.add_argument("--rivals", action="store_true", help="Open Rivals & Syllabus Diff dialog")
    parser.add_argument("--break-timer", action="store_true", help="Start or skip 5-min break countdown")
    parser.add_argument("--status", action="store_true", help="Print one-line widget status")
    parser.add_argument("--desktop", action="store_true", help="Run as standalone desktop widget (non-Cinnamon Linux)")
    args = parser.parse_args()
    if args.install:
        install()
        return
    if args.status:
        raise SystemExit(print_status())
    for flag, op in [(args.toggle, "toggle"), (args.hud, "hud"), (args.pyq, "pyq"),
                     (args.rivals, "rivals"), (args.break_timer, "break")]:
        if flag:
            raise SystemExit(send_remote(op))

    DATA.mkdir(parents=True, exist_ok=True)
    lock = open(DATA / "widget.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("LOCK IN is already running. Use its tray icon or --hud / --toggle.")
        return
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    crash_log = None
    try:
        log_path = DATA / "backend.log"
        if log_path.exists() and log_path.stat().st_size > 512 * 1024:
            log_path.write_text(log_path.read_text(encoding="utf-8", errors="ignore")[-128 * 1024:], encoding="utf-8")
        crash_log = open(log_path, "a", encoding="utf-8")
        faulthandler.enable(file=crash_log)
    except OSError:
        crash_log = None
    prev_excepthook = sys.excepthook
    def _excepthook(etype, value, tb):
        log_error("Uncaught exception", value)
        prev_excepthook(etype, value, tb)
    sys.excepthook = _excepthook
    prev_thread_hook = threading.excepthook
    def _thread_excepthook(args):
        log_error(f"Uncaught thread exception ({getattr(args.thread, 'name', 'thread')})", args.exc_value)
        prev_thread_hook(args)
    threading.excepthook = _thread_excepthook
    ok, _ = Gtk.init_check()
    if not ok:
        raise SystemExit("Cannot access the desktop display. Launch from your Cinnamon app menu.")
    ledger = Ledger(DATA)
    if args.desktop:
        widget = Widget(ledger)
        widget.coach = Coach(ledger)
        widget.coach_plan = widget.coach.plan()
        widget.hud = HeadsUpHUD(widget)
        widget.trigger_sync(force=True)
        if not (widget.cfg.get("display_name") or "").strip():
            GLib.timeout_add(600, lambda: (widget.show_rivals(), False)[1])
    else:
        widget = WallpaperBackend(ledger)

    # Cinnamon emits ActiveChanged for both its screen saver and screen lock.
    def on_lock(connection, sender, path, interface, signal_name, parameters):
        if parameters.unpack()[0]:
            changed = False
            if widget.running:
                widget.hud_pause("Screen locked · session paused. Click ▶ to resume.")
                changed = True
            if widget.break_running:
                widget.break_running = False
                widget.break_remaining = 0.0
                widget.break_overtime = 0.0
                widget.break_overtime_notified = False
                changed = True
            if changed:
                widget.render_frame()
                widget.update_hud()
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for interface in ["org.cinnamon.ScreenSaver", "org.freedesktop.ScreenSaver", "org.gnome.ScreenSaver"]:
            bus.signal_subscribe(None, interface, "ActiveChanged", None, None, Gio.DBusSignalFlags.NONE, on_lock)
    except GLib.Error:
        pass
    Gtk.main()


if __name__ == "__main__":
    main()
