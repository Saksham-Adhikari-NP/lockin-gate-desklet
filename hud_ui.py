"""Floating always-on-top heads-up timer pill for LOCK IN — GATE CS 2028."""
import math
import cairo
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Gdk, Pango, PangoCairo
from study_coach import KINDS

HUD_W, HUD_H = 416, 48
GREEN = "#73e4a2"
AMBER = "#f0b86e"
WHITE = "#eef5f1"
MUTED = "#a4b8ae"

SHORT_SUBJECTS = {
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


def short_subject(name):
    return SHORT_SUBJECTS.get(name, name or "")


def split_topic(topic):
    """Return (leaf_subtopic, parent_path) so subtopics stay readable alongside timers."""
    if not topic:
        return "", ""
    parts = [p.strip() for p in topic.split(" / ") if p.strip()]
    if len(parts) <= 1:
        return parts[0] if parts else "", ""
    return parts[-1], " / ".join(parts[:-1])


def format_clock(secs, countdown=False):
    secs = max(0, int(secs))
    h, m, s = secs // 3600, (secs // 60) % 60, secs % 60
    if countdown and h == 0:
        return f"{m:02}:{s:02}"
    return f"{h:02}:{m:02}:{s:02}"


def _color(ctx, value, alpha=1.0):
    value = value.lstrip("#")
    ctx.set_source_rgba(*(int(value[i:i+2], 16) / 255 for i in (0, 2, 4)), alpha)


def _rounded(ctx, x, y, w, h, r=12):
    ctx.new_sub_path()
    for cx, cy, a in [(x+w-r, y+r, -90), (x+w-r, y+h-r, 0),
                      (x+r, y+h-r, 90), (x+r, y+r, 180)]:
        ctx.arc(cx, cy, r, math.radians(a), math.radians(a+90))
    ctx.close_path()


class HeadsUpHUD(Gtk.Window):
    """Non-focus-stealing, always-on-top mini pill showing timer + active subtopic."""
    def __init__(self, host):
        super().__init__(type=Gtk.WindowType.TOPLEVEL)
        self.host = host
        self.set_title("LOCK IN · HUD")
        self.set_wmclass("gate-lock-in-hud", "GateLockInHUD")
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_app_paintable(True)
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_keep_above(True)
        self.set_accept_focus(False)
        self.set_focus_on_map(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.stick()

        self.drag = None
        self.hits = []
        self.dismissed_for_run = False
        self.area = Gtk.DrawingArea()
        self.area.set_size_request(HUD_W, HUD_H)
        self.add(self.area)
        self.area.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
        )
        self.area.set_has_tooltip(True)
        self.area.connect("draw", self._draw)
        self.area.connect("button-press-event", self._press)
        self.area.connect("motion-notify-event", self._motion)
        self.area.connect("button-release-event", self._release)
        self.area.connect("query-tooltip", self._tooltip)
        self.connect("delete-event", lambda *_: (self.hide(), True)[1])

        self._place_initial()

    def _workarea(self):
        display = Gdk.Display.get_default()
        monitor = (display.get_primary_monitor() or display.get_monitor(0)) if display else None
        return monitor.get_workarea() if monitor else Gdk.Rectangle()

    def _place_initial(self):
        rect = self._workarea()
        hx = self.host.cfg.get("hud_x")
        hy = self.host.cfg.get("hud_y")
        if hx is None:
            hx = rect.x + max(12, (rect.width - HUD_W) // 2)
        if hy is None:
            hy = rect.y + 10
        hx = max(rect.x, min(int(hx), rect.x + max(0, rect.width - HUD_W)))
        hy = max(rect.y, min(int(hy), rect.y + max(0, rect.height - HUD_H)))
        self.resize(HUD_W, HUD_H)
        self.move(hx, hy)

    def _text(self, c, s, x, y, size=10, col=WHITE, weight="Normal", width=None, family="Ubuntu"):
        layout = PangoCairo.create_layout(c)
        layout.set_font_description(Pango.FontDescription(f"{family} {weight} {size}"))
        layout.set_text(str(s), -1)
        if width:
            layout.set_width(int(width * Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
        _color(c, "#000000", 0.42)
        c.move_to(x, y + 1)
        PangoCairo.show_layout(c, layout)
        _color(c, col)
        c.move_to(x, y)
        PangoCairo.show_layout(c, layout)

    def _button(self, c, label, x, y, w, h, action, hint, accent=None):
        _rounded(c, x, y, w, h, 7)
        if accent:
            _color(c, accent, 0.22)
        else:
            _color(c, "#9ab5a6", 0.14)
        c.fill()
        layout = PangoCairo.create_layout(c)
        layout.set_font_description(Pango.FontDescription("Ubuntu Bold 9"))
        layout.set_text(label, -1)
        tw, th = layout.get_pixel_size()
        self._text(c, label, x + (w - tw) / 2, y + (h - th) / 2, 9, accent or WHITE, "Bold")
        self.hits.append((x, y, w, h, action, hint))

    def sync_visibility(self):
        active = self.host.running or self.host.break_running
        pinned = bool(self.host.cfg.get("hud_pinned", False))
        enabled = bool(self.host.cfg.get("hud_enabled", True))
        if not active:
            self.dismissed_for_run = False
        want = pinned or (active and enabled and not self.dismissed_for_run)
        if want:
            if not self.get_visible():
                self._place_initial()
                self.show_all()
                self.set_keep_above(True)
                self.stick()
            self.area.queue_draw()
        else:
            if self.get_visible():
                self.hide()

    def _draw(self, area, c):
        c.set_operator(cairo.OPERATOR_SOURCE)
        c.set_source_rgba(0, 0, 0, 0)
        c.paint()
        c.set_operator(cairo.OPERATOR_OVER)
        self.hits = []

        host = self.host
        is_break = host.break_running
        is_run = host.running
        accent = AMBER if is_break else (GREEN if is_run else MUTED)

        # Pill glass surface
        _rounded(c, 1, 1, HUD_W - 2, HUD_H - 2, 13)
        _color(c, "#0e1915", max(0.88, float(host.cfg.get("opacity", 0.85))))
        c.fill_preserve()
        _color(c, accent if (is_run or is_break) else "#bddbc9", 0.48 if (is_run or is_break) else 0.22)
        c.set_line_width(1.1)
        c.stroke()

        # Left status indicator dot
        c.arc(14, 22, 4.2, 0, 2 * math.pi)
        _color(c, accent, 0.95)
        c.fill()

        # Mode badge + timer readout
        if is_break:
            mode = "BREAK"
            clock = format_clock(host.break_remaining, countdown=True)
            frac = 1.0 - max(0.0, min(1.0, host.break_remaining / max(1.0, host.break_total)))
        elif is_run:
            kind = host.current_task["kind"] if host.current_task else "study"
            mode = {
                "recall": "RECALL",
                "learn": "LECTURE",
                "practice": "PRACTICE",
            }.get(kind, "FOCUS")
            if host.task_target:
                clock = format_clock(max(0, host.task_target - host.elapsed), countdown=True)
                frac = max(0.0, min(1.0, host.elapsed / max(1.0, host.task_target)))
            else:
                clock = format_clock(host.elapsed, countdown=False)
                budget_sec = max(3600, host.coach.budget(host.ledger.now().date()) * 60)
                frac = max(0.0, min(1.0, host.ledger.total() / budget_sec))
        else:
            mode = "PAUSED"
            clock = format_clock(host.elapsed, countdown=False)
            budget_sec = max(3600, host.coach.budget(host.ledger.now().date()) * 60)
            frac = max(0.0, min(1.0, host.ledger.total() / budget_sec))

        self._text(c, mode, 24, 6, 7, accent, "Bold", width=86)
        self._text(c, clock, 24, 17, 13, AMBER if is_break else (WHITE if is_run else MUTED),
                   "Bold", width=92, family="Ubuntu Mono")

        # Vertical divider
        _color(c, "#bddbc9", 0.2)
        c.set_line_width(1)
        c.move_to(118, 9)
        c.line_to(118, 36)
        c.stroke()

        # Subtopic alongside timer
        subject = host.cfg.get("subject", "")
        topic = host.cfg.get("topic", "")
        leaf, parent = split_topic(topic)
        today_min = int(host.ledger.total() // 60)
        budget_min = host.coach.budget(host.ledger.now().date()) if hasattr(host, "coach") else host.cfg.get("goal_minutes", 180)
        if is_break:
            primary = "5-min break · stand up"
            secondary = "Not counted as study time"
            sec_col = AMBER
        else:
            primary = leaf or subject or "Choose subtopic"
            if parent:
                secondary = f"{short_subject(subject)} · {parent}"
                sec_col = MUTED
            elif 30 <= today_min < 60:
                secondary = f"{short_subject(subject)} · {60 - today_min}m to green"
                sec_col = GREEN
            else:
                secondary = f"{short_subject(subject)} · {today_min}/{budget_min}m today"
                sec_col = MUTED

        self._text(c, primary, 128, 7, 9.5, WHITE, "Bold", width=214)
        self._text(c, secondary, 128, 24, 7.5, sec_col, "Normal", width=214)

        # Inline buttons: Pause/Resume (or Skip break) and Hide HUD
        if is_break:
            self._button(c, "⏭", 348, 9, 28, 26, host.skip_break, "Skip 5-min break and move to lectures", accent=AMBER)
        elif is_run:
            self._button(c, "Ⅱ", 348, 9, 28, 26, host.toggle, "Pause & save session", accent=GREEN)
        else:
            self._button(c, "▶", 348, 9, 28, 26, host.toggle, "Start focus session", accent=GREEN)
        self._button(c, "×", 381, 9, 24, 26, self._dismiss, "Hide heads-up pill (timer keeps running)")

        # Bottom hairline progress bar
        bar_x, bar_y, bar_w, bar_h = 12, 41, HUD_W - 24, 3
        _rounded(c, bar_x, bar_y, bar_w, bar_h, 1.5)
        _color(c, "#24332e", 0.9)
        c.fill()
        if frac > 0.002:
            _rounded(c, bar_x, bar_y, max(3, bar_w * frac), bar_h, 1.5)
            _color(c, accent, 0.9)
            c.fill()
        # Show 60-min green marker when displaying daily progress
        if not is_break and not (is_run and host.task_target):
            budget_sec = max(3600, budget_min * 60)
            mark_x = bar_x + bar_w * min(1.0, 3600 / budget_sec)
            _color(c, WHITE, 0.65)
            c.set_line_width(1.2)
            c.move_to(mark_x, bar_y - 1)
            c.line_to(mark_x, bar_y + bar_h + 1)
            c.stroke()
        return False

    def _dismiss(self):
        if self.host.cfg.get("hud_pinned", False):
            self.host.ledger.save_settings(hud_pinned=False)
        if self.host.running or self.host.break_running:
            self.dismissed_for_run = True
        self.hide()
        if hasattr(self.host, "render_frame"):
            self.host.render_frame()

    def _press(self, area, event):
        if event.button == 3:
            self.host.context_menu(event.button, event.time)
            return True
        if event.button != 1:
            return False
        for x, y, w, h, action, _ in self.hits:
            if x <= event.x <= x + w and y <= event.y <= y + h:
                action()
                self.sync_visibility()
                return True
        _, wx, wy = self.get_window().get_origin()
        self.drag = (event.x_root, event.y_root, wx, wy)
        return True

    def _motion(self, area, event):
        if self.drag is None:
            return False
        sx, sy, ox, oy = self.drag
        rect = self._workarea()
        nx = max(rect.x, min(round(ox + event.x_root - sx), rect.x + max(0, rect.width - HUD_W)))
        ny = max(rect.y, min(round(oy + event.y_root - sy), rect.y + max(0, rect.height - HUD_H)))
        self.move(nx, ny)
        return True

    def _release(self, area, event):
        if self.drag is not None:
            self.drag = None
            x, y = self.get_position()
            self.host.ledger.save_settings(hud_x=x, hud_y=y)
        return True

    def _tooltip(self, area, x, y, keyboard, tip):
        for bx, by, w, h, _, hint in self.hits:
            if bx <= x <= bx + w and by <= y <= by + h:
                tip.set_text(hint)
                return True
        host = self.host
        subj = host.cfg.get("subject", "")
        topic = host.cfg.get("topic", "") or "No subtopic selected"
        today_min = host.ledger.total() / 60
        tip.set_text(f"{subj} → {topic}\nToday: {today_min:.1f} min · Drag to move")
        return True
