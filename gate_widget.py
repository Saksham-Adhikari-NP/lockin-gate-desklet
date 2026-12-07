#!/usr/bin/python3
"""LOCK IN — transparent GTK3 desktop widget + floating HUD for GATE CS 2028."""
import argparse
import fcntl
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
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
W, FULL_H, MINI_H = 344, 740, 272
GREEN = "#73e4a2"
AMBER = "#f0b86e"
WHITE = "#eef5f1"
MUTED = "#a4b8ae"
COLORS = ["#24332e", "#1a5c3b", "#268a56", "#42c27a", "#88efac"]
DEFAULT_PYQ_URL = "https://www.gatetech.in/gate/pyq"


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
        self.break_running = False
        self.break_remaining = 0.0
        self.break_total = float(BREAK_MINUTES * 60)
        self.last_tick = time.monotonic()
        self.last_boot = self.boot_time()
        self.last_wall = ledger.now()
        self.break_notified = False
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
        signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(self.quit))
        signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(self.quit))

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

    def _update_tray_tooltip(self):
        if not hasattr(self, "tray"):
            return
        subject = self.cfg.get("subject", "")
        topic = self.cfg.get("topic", "")
        leaf, _ = split_topic(topic)
        if self.break_running:
            self.tray.set_tooltip_text(f"LOCK IN · BREAK {format_clock(self.break_remaining, countdown=True)} (not counted)")
        elif self.running:
            secs = max(0, int(self.task_target - self.elapsed)) if self.task_target else int(self.elapsed)
            clk = format_clock(secs, countdown=bool(self.task_target))
            self.tray.set_tooltip_text(f"LOCK IN · {clk} · {leaf or subject}")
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
        self.panel(c, 4, 94)
        self.text(c, "●  LOCK IN", 20, 14, 10, AMBER if self.break_running else GREEN, "Bold")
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
        self.button(c, "⚙", 274, 13, 24, 23, self.settings, hint="Settings, exam date, GateTech URL, HUD & opacity")
        self.button(c, "⋯", 304, 13, 22, 23, self.context_menu, hint="Wallpaper widget controls")
        self.text(c, f"{days_left:,}", 19, 46, 27, WHITE, "Bold")
        self.text(c, "DAYS TO GO", 114, 55, 9, GREEN, "Bold")
        when = target.strftime("%d %b %Y")
        self.text(c, f"{when} · {'planning date*' if self.cfg['provisional'] else 'your exam date'}", 115, 74, 8, MUTED)

        # ── Timer + Subtopic panel (y=104..266) ──
        self.panel(c, 104, 162)
        subject = self.cfg["subject"]
        self.button(c, subject + "  ▾", 19, 113, 306, 24, self.subject_menu,
                    hint="Select a subject; changing it pauses and saves the current session")
        topic = self.cfg.get("topic", "")
        self.button(c, "↳  " + (topic or "Choose topic / subtopic") + "  ▾", 19, 141, 306, 22, self.topic_menu,
                    hint="Select a topic or subtopic; add your own from this menu")

        if self.break_running:
            caption = "BREAK · NOT COUNTED"
            cap_col = AMBER
            clock_str = format_clock(self.break_remaining, countdown=True)
            clock_col = AMBER
        elif self.running and self.task_target and self.current_task:
            caption = KINDS.get(self.current_task["kind"], "Focus").upper() + " · TIME LEFT"
            cap_col = GREEN
            clock_str = format_clock(max(0, self.task_target - self.elapsed), countdown=True)
            clock_col = WHITE
        elif self.running:
            caption = "RECORDING"
            cap_col = GREEN
            clock_str = format_clock(self.elapsed, countdown=False)
            clock_col = WHITE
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
        if self.break_running:
            self.text(c, "5-MIN BREAK", 177, 168, 7, AMBER, "Bold", width=148)
            self.text(c, "Stand up & hydrate", 177, 180, 9.5, WHITE, "Bold", width=148)
            self.text(c, "Next: Lectures", 177, 196, 7.5, AMBER, "Normal", width=148)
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
            color(c, GREEN if total >= 3600 else "#459e73", .95)
            c.fill()
        mark_x = bar_x + bar_w * min(1.0, 3600 / denom)
        color(c, WHITE, .65)
        c.set_line_width(1.2)
        c.move_to(mark_x, bar_y - 1.5)
        c.line_to(mark_x, bar_y + bar_h + 1.5)
        c.stroke()

        if self.break_running:
            self.button(c, "⏭  SKIP BREAK", 20, 226, 205, 32, self.skip_break, True,
                        hint="End break early and move on to lectures", accent=AMBER)
        else:
            self.button(c, "Ⅱ  PAUSE & SAVE" if self.running else "▶  START FOCUS", 20, 226, 205, 32, self.toggle, True)
        self.button(c, "RATE" if hasattr(self, "coach") else "↗  LOG", 234, 226, 90, 32,
                    self.rate_session if hasattr(self, "coach") else self.history,
                    hint="Rate basics, solving & question count; study minutes are already saved")
        if self.compact:
            return False

        # ── Coach / Daily Ritual panel (y=272..378) ──
        self.panel(c, 272, 106)
        if hasattr(self, "coach"):
            plan = self.coach_plan
            pending = plan["pending"]
            task = next((t for t in plan["tasks"] if t.get("startable", True)), None)
            due_count = plan.get("due_count", 0)
            if pending:
                title = "RATE THE LAST SESSION"
                name = pending["topic"]
                subtitle = "Basics + solving + question count."
                primary_lbl = "RATE NOW"
                primary_accent = GREEN
            elif self.break_running:
                title = "BREAK IN PROGRESS · NOT COUNTED"
                name = f"{format_clock(self.break_remaining, countdown=True)} left · stand up"
                subtitle = "Timer runs on HUD. Lectures queue next."
                primary_lbl = "⏭ SKIP BREAK"
                primary_accent = AMBER
            elif task:
                kind = task.get("kind")
                if kind == "pyq_launch":
                    title = "START DAY · PYQS ON GATETECH"
                    name = "Open gatetech.in PYQs"
                    subtitle = "Tracked on gatetech.in · timer stays off here."
                    primary_lbl = "↗ OPEN PYQS"
                    primary_accent = GREEN
                elif kind == "break":
                    title = "NEXT · 5 MIN · BREAK"
                    name = "5-min break · timer only"
                    subtitle = "Stand up & stretch. HUD counts down; 0m logged."
                    primary_lbl = "▶ 5M BREAK"
                    primary_accent = AMBER
                elif kind == "recall":
                    title = f"NEXT · {task['minutes']} MIN · RECALL BASICS"
                    name = task["topic"]
                    subtitle = f"{short_subject(task['subject'])} · {task['why']}"
                    primary_lbl = "▶ RECALL"
                    primary_accent = GREEN
                else:
                    title = f"NEXT · {task['minutes']} MIN · LECTURES"
                    name = task["topic"]
                    subtitle = f"{short_subject(task['subject'])} · {task['steps']}"
                    primary_lbl = "▶ LECTURE"
                    primary_accent = GREEN
            else:
                title = "OFF TODAY" if plan["off"] else "NO MORE REQUIRED TASKS"
                name = "No catch-up debt. Tomorrow starts fresh."
                subtitle = "Adjust available time in PLAN if your day changes."
                primary_lbl = "OPEN PLAN"
                primary_accent = GREEN

            self.text(c, title, 20, 282, 7.8, primary_accent, "Bold", width=240 if due_count else 305)
            if due_count:
                self.button(c, f"{due_count} DUE", 272, 279, 53, 18, self.show_coach_plan,
                            accent=AMBER, hint=f"{due_count} overdue spaced reviews — click to open PLAN")
            self.text(c, name, 20, 300, 10.5, WHITE, "Bold", width=304)
            self.text(c, subtitle, 20, 319, 8, MUTED, width=305)
            primary_act = self.skip_break if (self.break_running and not pending) else self.coach_next
            self.button(c, primary_lbl, 20, 344, 114, 25, primary_act, True, accent=primary_accent)
            self.button(c, "PLAN", 140, 344, 56, 25, self.show_coach_plan,
                        hint="View block progress, ritual, overdue reviews & daily budget")
            self.button(c, "PYQ ↗", 202, 344, 48, 25, self.open_gatetech_pyqs,
                        hint="Open gatetech.in/gate/pyq in Brave (untracked here)")
            covered = self.coach.covered(subject, topic)
            self.button(c, ("✓ " if covered else "□ ") + "Done", 256, 344, 69, 25, self.toggle_covered,
                        hint="Tick the currently selected topic as covered; minutes alone never tick it")
        else:
            self.text(c, "TODAY’S CONTRACT", 20, 286, 9, MUTED, "Bold")
            self.text(c, f"{int(total//60)} / {self.cfg['goal_minutes']} min", 20, 308, 17, WHITE, "Bold")
            self.button(c, "✓" if self.ledger.mission_done() else "□", 19, 346, 22, 22, self.mission)
            self.text(c, self.cfg["mission"], 49, 349, 9, MUTED, width=270)

        # ── Always-Visible Rival Card (y=384..472) ──
        self.panel(c, 384, 88)
        all_days = self.ledger.days()
        me_summary = build_payload(self.ledger, getattr(self, "coach", None), self.running, self.break_running,
                                   self.current_task, self.cfg.get("display_name") or "You")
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
            self.text(c, hdr_txt, 20, 392, 7.8, hdr_col, "Bold", width=248)
            self.button(c, "DIFF ↗", 274, 389, 51, 18, self.show_rivals,
                        accent=GREEN if is_live(rv) else None, hint="Open full Rival Scoreboard & Syllabus Diff")

            my_t = int(me_summary["today_min"])
            my_wk = me_summary["week_min"] / 60.0
            rv_t = int(rv.get("today_min", 0)) if rv.get("day") == str(today) else 0
            rv_wk = float(rv.get("week_min", 0)) / 60.0
            self.text(c, f"YOU  {my_t}m · {my_wk:.1f}h wk", 20, 411, 8, GREEN, "Bold", width=148)
            self.text(c, f"{rname.upper()}  {rv_t}m · {rv_wk:.1f}h wk", 176, 411, 8, AMBER, "Bold", width=148)

            # Dual daily race bars (toward 4h cap with 3h target ticks)
            for bx, val_m, bar_col in [(20, my_t, GREEN), (176, rv_t, AMBER)]:
                bw = 148
                rounded(c, bx, 426, bw, 4, 2)
                color(c, "#24332e", .95)
                c.fill()
                rf = max(0.0, min(1.0, val_m / 240.0))
                if rf > 0.005:
                    rounded(c, bx, 426, max(4, bw * rf), 4, 2)
                    color(c, bar_col, .92)
                    c.fill()
                # 3h (180m) daily target tick
                tx = bx + bw * (180.0 / 240.0)
                color(c, WHITE, .5)
                c.set_line_width(1)
                c.move_to(tx, 425)
                c.line_to(tx, 431)
                c.stroke()

            f_ahead, y_ahead, both_cnt = syllabus_diff_summary(me_summary["covered"], rv.get("covered") or [])
            my_root_cov = len([k for k in me_summary["covered"] if " / " not in k.split("\n", 1)[-1]])
            rv_root_cov = len([k for k in (rv.get("covered") or []) if " / " not in k.split("\n", 1)[-1]])
            self.text(c, f"SYLLABUS  You {my_root_cov} · {rname} {rv_root_cov}   ·   14d green: {me_summary['earned_14d']} vs {rv.get('earned_14d', 0)}",
                      20, 436, 7.6, WHITE, "Normal", width=305)
            if f_ahead:
                shown = ", ".join(f_ahead[:3]) + (f" +{len(f_ahead)-3}" if len(f_ahead) > 3 else "")
                self.text(c, f"{rname} ahead: {shown}", 20, 452, 7.8, AMBER, "Bold", width=305)
            elif y_ahead:
                shown = ", ".join(y_ahead[:3]) + (f" +{len(y_ahead)-3}" if len(y_ahead) > 3 else "")
                self.text(c, f"You lead: {shown}", 20, 452, 7.8, GREEN, "Bold", width=305)
            else:
                self.text(c, f"Syllabus tied ({both_cnt} covered together) · click for full diff", 20, 452, 7.6, MUTED, width=305)
        else:
            rc = (self.cfg.get("room_code") or "").strip()
            self.text(c, f"RIVAL ROOM · {rc}" if rc else "RIVAL TRACKER · NOT LINKED", 20, 394, 8, GREEN if rc else MUTED, "Bold", width=240)
            self.button(c, "OPEN ↗", 268, 390, 57, 19, self.show_rivals, accent=GREEN if rc else None, hint="Open Rival Tracker & Room Code")
            self.text(c, "Waiting for your friend to sync…" if rc else "Share a Room Code to race head-to-head", 20, 417, 9.5, WHITE, "Bold", width=304)
            self.text(c, "Hours, weekly race & syllabus diff appear right here automatically.", 20, 439, 7.8, MUTED, width=304)
        self.hits.append((10, 384, 324, 88, self.show_rivals, "Click for full Rival Scoreboard & Syllabus Diff"))

        # ── Heatmap panel (y=478..604) ──
        self.panel(c, 478, 126)
        active = sum(1 for d, s in all_days.items() if shade(s) > 0 and str(today - timedelta(days=181)) <= d <= str(today))
        self.text(c, "SHOW UP. LEAVE A MARK.", 20, 487, 8.5, MUTED, "Bold")
        self.text(c, f"{active} earned days", 236, 488, 8, GREEN)
        start = today - timedelta(days=today.weekday() + 25 * 7)
        previous_month = None
        for col in range(26):
            dt = start + timedelta(days=col * 7)
            if dt.month != previous_month:
                self.text(c, dt.strftime("%b"), 46 + col * 10.5, 504, 6.8, MUTED)
                previous_month = dt.month
            for row in range(7):
                day = dt + timedelta(days=row)
                x, y = 46 + col * 10.5, 518 + row * 8.4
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
            self.text(c, label, 23, 516 + row * 8.4, 6.8, MUTED)
        self.text(c, "<1h", 215, 584, 7, MUTED)
        for i, cl in enumerate(COLORS):
            rounded(c, 239 + i * 12, 585, 9, 6.8, 1.5)
            color(c, cl)
            c.fill()
        self.text(c, "4h", 303, 584, 7, MUTED)
        self.hits.append((20, 502, 305, 80, self.history, "Click for daily subject totals and submissions"))

        # ── 14-day Trend Graph panel (y=610..702) ──
        self.panel(c, 610, 92)
        self.text(c, "TIME / LAST 14 DAYS", 20, 619, 8.5, MUTED, "Bold")
        self.button(c, "ALL" if self.chart_subject is None else ("TOPIC" if self.chart_topic is not None else "SUBJ"),
                    268, 616, 57, 20, self.toggle_chart,
                    hint="Cycle graph: all study / selected subject / selected topic")
        series = self.ledger.days(self.chart_subject, self.chart_topic)
        left, top, bottom, right = 46, 641, 681, 315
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
        self.text(c, (today - timedelta(days=13)).strftime("%d %b"), left, 686, 6.8, MUTED)
        self.text(c, today.strftime("%d %b"), right - 32, 686, 6.8, MUTED)

        # ── Footer status line (y=708..738) ──
        if time.monotonic() < self.message_until and self.message:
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
        self.text(c, footer_msg, 18, 708, 8.6, footer_col, "Bold", width=312)
        self.text(c, "PYQS ON GATETECH · RECALL → 5M BREAK → LECTURES", 18, 725, 6.8, MUTED)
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
                self.set_message("Break ended after sleep/interruption.")
            else:
                self.break_remaining = max(0.0, self.break_remaining - delta)
                if self.break_remaining <= 0.01:
                    self.break_running = False
                    self.break_remaining = 0.0
                    if hasattr(self, "coach"):
                        self.coach.mark_break_done()
                    self.set_message("5-min break complete! Ready for lectures.", ttl=15.0)
                    self.notify("Break over — time for lectures", "5-minute break complete. Tap START NEXT for lectures.")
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
                elif self.elapsed >= 50 * 60 and not self.break_notified:
                    self.break_notified = True
                    self.set_message("50 minutes in. Pause, stand up, drink water.", ttl=15.0)
                    self.notify("Take a breather", "50 focused minutes. Pause for water and a stretch.")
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

    def start_break(self, minutes=BREAK_MINUTES):
        if self.running:
            self.pause("Saved before break.")
        self.break_total = float(max(1, int(minutes)) * 60)
        self.break_remaining = self.break_total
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
        if hasattr(self, "coach"):
            self.coach.mark_break_done()
        self.set_message("Break done · Next up: Lectures.", ttl=8.0)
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
            self.set_message("Opened gatetech.in PYQs · Next here: 15m recall.", ttl=10.0)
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

    def toggle(self):
        if self.break_running:
            self.skip_break()
            return
        if self.running:
            self.pause("Session banked. Rate it now — 10 seconds.")
            self.rate_after_stop()
        elif self.ledger.begin(self.cfg["subject"], topic=self.cfg.get("topic", "")):
            self.task_target = None
            self.current_task = None
            self.running = True
            self.elapsed = 0.0
            self.break_notified = False
            self.last_tick = time.monotonic()
            self.last_boot = self.boot_time()
            self.last_wall = self.ledger.now()
            if self.hud is not None:
                self.hud.dismissed_for_run = False
            self.set_message("One tab. One problem. Earn the next green square.", ttl=8.0)
            self.update_hud()
            self.trigger_sync(force=True)
        else:
            self.set_message("Four hours is the ceiling. Tomorrow gets a fresh start.", ttl=10.0)
            self.notify("Daily limit reached", "Your four hours are saved. More work can wait until tomorrow.")
        self.area.queue_draw()

    def pause(self, message=None, flush=True):
        if flush:
            self.flush()
        was_running = self.running
        self.running = False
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

    def select_subject(self, subject):
        if subject not in self.cfg["subjects"]:
            return
        if self.running:
            self.pause("Subject changed. Start when you're ready.")
        self.elapsed = 0.0
        topic = self.cfg.get("selected_topics", {}).get(subject, "")
        if topic not in self.cfg.get("topics", {}).get(subject, []):
            topic = ""
        self.ledger.save_settings(subject=subject, topic=topic)
        if self.chart_subject:
            self.chart_subject = subject
            self.chart_topic = None
        self.update_hud()
        self.area.queue_draw()

    def topic_menu(self):
        self.edit_topics()

    def select_topic(self, topic):
        subject = self.cfg["subject"]
        if topic and topic not in self.cfg.get("topics", {}).get(subject, []):
            return
        if self.running:
            self.pause("Subtopic changed. Start when you are ready.")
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
            ("Skip break" if self.break_running else ("Pause & save" if self.running else "Start focus"), self.toggle),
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

    def start_coach_task(self, task):
        if not task or not task.get("startable", True):
            return
        kind = task.get("kind")
        if kind == "pyq_launch":
            self.open_gatetech_pyqs()
            return
        if kind == "break":
            self.start_break(task.get("minutes", BREAK_MINUTES))
            return
        if self.break_running:
            self.break_running = False
            self.break_remaining = 0.0
            self.coach.mark_break_done()
        if self.running:
            self.pause()
        subject, topic = task["subject"], task["topic"]
        topics = dict(self.cfg.get("topics", {}))
        if topic not in topics.get(subject, []):
            topics[subject] = list(topics.get(subject, [])) + [topic]
            self.ledger.save_settings(topics=topics)
        self.select_subject(subject)
        self.select_topic(topic)
        if not self.ledger.begin(subject, topic=topic, activity=kind):
            self.set_message("Daily ceiling reached. Rest.", ttl=10.0)
            return
        self.running = True
        self.elapsed = 0.0
        self.break_notified = False
        self.task_target = task["minutes"] * 60
        self.current_task = task
        self.last_tick = time.monotonic()
        self.last_boot = self.boot_time()
        self.last_wall = self.ledger.now()
        if self.hud is not None:
            self.hud.dismissed_for_run = False
        self.set_message(task["steps"], ttl=8.0)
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
            "hud_visible": bool(self.hud and self.hud.get_visible()),
            "runtime": {
                "task": self.current_task, "target": self.task_target,
                "elapsed": self.elapsed, "break_remaining": self.break_remaining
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
        was_running = self.running
        was_break = self.break_running
        result = super().tick()
        if self.running and self.task_target and self.elapsed >= self.task_target:
            finished_kind = self.current_task.get("kind") if self.current_task else "study"
            self.pause("Timebox saved. Rate now to move to the next step.")
            if finished_kind == "recall":
                self.notify("Recall timebox complete", "Rate your recall now, then take your 5-minute break.")
            else:
                self.notify("Timebox complete", "Your minutes are saved. Rate basics and solving.")
            self.render_frame()
            self.rate_after_stop()
            return result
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

    def command(self, *_):
        try:
            data = json.loads(self.socket.recv(8192))
            op = data.get("op")
            actions = {
                "toggle": self.toggle, "pause": self.pause, "compact": self.toggle_compact,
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
        return True

    def quit(self, *args):
        self.break_running = False
        self.pause()
        self.render_frame()
        if hasattr(self, "socket"):
            self.socket.close()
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
        print(f"BREAK {format_clock(rt.get('break_remaining', 0), countdown=True)} (not counted)")
    elif st.get("running"):
        target = rt.get("target")
        elapsed = rt.get("elapsed", 0)
        clk = format_clock(max(0, target - elapsed), countdown=True) if target else format_clock(elapsed)
        print(f"RUNNING {clk} · {st.get('subject')} › {leaf or 'General'}")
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
                widget.pause("Screen locked. Session saved; resume when you're back.")
                changed = True
            if widget.break_running:
                widget.break_running = False
                widget.break_remaining = 0.0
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
