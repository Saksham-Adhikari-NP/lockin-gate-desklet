"""Floating always-on-top heads-up timer pill for LOCK IN — GATE CS 2028."""
import math
import cairo
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Gdk, Pango, PangoCairo
from study_coach import KINDS
from study_sync import is_live

HUD_W, HUD_H = 446, 50
GREEN = "#73e4a2"
AMBER = "#f0b86e"
RED = "#f06868"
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
        is_paused = hasattr(self.host, "has_paused_session") and self.host.has_paused_session()
        active = self.host.running or self.host.break_running or is_paused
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
        is_paused = (not is_run and not is_break and hasattr(host, "has_paused_session") and host.has_paused_session())
        is_ot = host.is_overtime() if hasattr(host, "is_overtime") else False
        is_brk_ot = host.is_break_overtime() if hasattr(host, "is_break_overtime") else False
        alert = is_ot or is_brk_ot
        accent = RED if alert else (AMBER if (is_break or is_paused) else (GREEN if is_run else MUTED))

        # Pill glass surface
        _rounded(c, 1, 1, HUD_W - 2, HUD_H - 2, 13)
        _color(c, "#1a1112" if alert else "#0e1915", max(0.88, float(host.cfg.get("opacity", 0.85))))
        c.fill_preserve()
        _color(c, accent if (is_run or is_break or is_paused or alert) else "#bddbc9",
               0.68 if alert else (0.48 if (is_run or is_break or is_paused) else 0.22))
        c.set_line_width(1.35 if alert else 1.1)
        c.stroke()

        # Left status indicator light (steady calm red halo when time limit hit — never flashing)
        if alert:
            c.arc(15, 23, 8.5, 0, 2 * math.pi)
            _color(c, RED, 0.28)
            c.fill()
            c.arc(15, 23, 4.6, 0, 2 * math.pi)
            _color(c, "#ff6b6b", 1.0)
            c.fill()
        else:
            c.arc(15, 23, 4.2, 0, 2 * math.pi)
            _color(c, accent, 0.95)
            c.fill()

        # Mode badge + increasing timer readout
        if is_brk_ot:
            mode = f"BREAK · {int(host.break_total//60)}M UP"
            clock = format_clock(host.break_elapsed(), countdown=False)
            frac = 1.0
        elif is_break:
            mode = f"BREAK · {int(host.break_total//60)}M"
            clock = format_clock(host.break_elapsed(), countdown=False)
            frac = max(0.0, min(1.0, host.break_elapsed() / max(1.0, host.break_total)))
        elif is_ot:
            kind = host.current_task["kind"] if host.current_task else "study"
            short_k = {"pyq": "PYQ", "recall": "RECALL", "learn": "LECTURE"}.get(kind, "TIME")
            mode = f"{short_k} · {int(host.task_target//60)}M UP"
            clock = format_clock(host.elapsed, countdown=False)
            frac = 1.0
        elif is_run:
            kind = host.current_task["kind"] if host.current_task else "study"
            short_k = {
                "pyq": "PYQ",
                "recall": "RECALL",
                "learn": "LECTURE",
                "practice": "PRACTICE",
            }.get(kind, "FOCUS")
            mode = f"{short_k} · {int(host.task_target//60)}M" if host.task_target else short_k
            clock = format_clock(host.elapsed, countdown=False)
            if host.task_target:
                frac = max(0.0, min(1.0, host.elapsed / max(1.0, host.task_target)))
            else:
                budget_sec = max(3600, host.coach.budget(host.ledger.now().date()) * 60)
                frac = max(0.0, min(1.0, host.ledger.total() / budget_sec))
        elif is_paused:
            ps = host.paused_session
            tgt = ps.get("target")
            mode = f"PAUSED · {int(tgt//60)}M" if tgt else "PAUSED"
            clock = format_clock(ps["elapsed"], countdown=False)
            if tgt:
                frac = max(0.0, min(1.0, ps["elapsed"] / max(1.0, tgt)))
            else:
                budget_sec = max(3600, host.coach.budget(host.ledger.now().date()) * 60)
                frac = max(0.0, min(1.0, host.ledger.total() / budget_sec))
        else:
            mode = "READY"
            clock = format_clock(host.elapsed, countdown=False)
            budget_sec = max(3600, host.coach.budget(host.ledger.now().date()) * 60)
            frac = max(0.0, min(1.0, host.ledger.total() / budget_sec))

        self._text(c, mode, 27, 6, 7, accent, "Bold", width=94)
        self._text(c, clock, 27, 17, 13, RED if alert else (AMBER if (is_break or is_paused) else (WHITE if is_run else MUTED)),
                   "Bold", width=98, family="Ubuntu Mono")

        # Vertical divider
        _color(c, "#bddbc9", 0.2)
        c.set_line_width(1)
        c.move_to(127, 9)
        c.line_to(127, 37)
        c.stroke()

        # Optional live opponent badge (top-right of info section) — zero expanding needed!
        rivals = host.get_rivals() if hasattr(host, "get_rivals") else []
        live_rv = next((r for r in rivals if is_live(r)), None)
        rival_badge_w = 0
        if live_rv:
            rname = (live_rv.get("name") or "Rival").strip().split()[0][:9]
            rv_sub = split_topic(live_rv.get("topic", ""))[0] or short_subject(live_rv.get("subject", ""))
            rv_min = int(live_rv.get("today_min", 0))
            badge_lbl = f"● {rname}"
            rival_badge_w = 78
            bx, by, bw, bh = 282, 6, 76, 17
            _rounded(c, bx, by, bw, bh, 6)
            _color(c, GREEN, 0.16)
            c.fill()
            self._text(c, badge_lbl, bx + 5, by + 2, 7.2, GREEN, "Bold", width=bw - 8)
            self.hits.append((bx, by, bw, bh, host.show_rivals,
                              f"Opponent LIVE: {live_rv.get('name')} · {rv_sub} ({rv_min}m today) — click for diff"))

        # Subtopic / state alongside timer
        subject = host.cfg.get("subject", "")
        topic = host.cfg.get("topic", "")
        leaf, parent = split_topic(topic)
        today_min = int(host.ledger.total() // 60)
        budget_min = host.coach.budget(host.ledger.now().date()) if hasattr(host, "coach") else host.cfg.get("goal_minutes", 180)
        if is_brk_ot:
            primary = "Break finished"
            secondary = "Click ▶ when ready for next task"
            sec_col = RED
        elif is_break:
            primary = "Break · stand up"
            secondary = "Not counted as study time"
            sec_col = AMBER
        elif is_ot:
            primary = leaf or short_subject(subject) or "Time limit reached"
            secondary = "Time up · finish & log when ready"
            sec_col = RED
        elif is_paused:
            primary = leaf or short_subject(subject) or "Paused session"
            secondary = "Paused · click ▶ to resume same session"
            sec_col = AMBER
        else:
            primary = leaf or subject or "Choose subtopic"
            if not is_run and hasattr(host, "next_step"):
                nxt = host.next_step()
                if nxt:
                    if nxt.get("kind") == "learn" and hasattr(host, "effective_learn_target"):
                        ls, lt, _ = host.effective_learn_target(nxt)
                        primary = split_topic(lt)[0] or short_subject(ls) or primary
                    else:
                        primary = nxt.get("display") or nxt.get("topic") or primary
                    secondary = f"Next: {nxt['minutes']}m {nxt['label']} · {today_min}/{budget_min}m"
                    sec_col = GREEN
                else:
                    secondary = f"{short_subject(subject)} · {today_min}/{budget_min}m today"
                    sec_col = MUTED
            elif parent:
                secondary = f"{short_subject(subject)} · {parent}"
                sec_col = MUTED
            elif 30 <= today_min < 60:
                secondary = f"{short_subject(subject)} · {60 - today_min}m to green"
                sec_col = GREEN
            else:
                secondary = f"{short_subject(subject)} · {today_min}/{budget_min}m today"
                sec_col = MUTED

        self._text(c, primary, 136, 7, 9.3, WHITE, "Bold", width=222 - rival_badge_w)
        self._text(c, secondary, 136, 25, 7.5, sec_col, "Normal", width=222)

        # Inline buttons: Action (Finish/Next/Pause/Resume/Start/Skip) and Hide HUD
        hud_act = host.hud_toggle if hasattr(host, "hud_toggle") else host.toggle
        if is_brk_ot:
            self._button(c, "▶", 366, 10, 32, 27, host.finish_break_and_next, "Break over — start next task", accent=RED)
        elif is_break:
            self._button(c, "⏭", 366, 10, 32, 27, host.skip_break, "Skip break and advance to next step", accent=AMBER)
        elif is_ot:
            self._button(c, "✓", 366, 10, 32, 27, hud_act, "Finish session & open quick check-in", accent=RED)
        elif is_run:
            self._button(c, "Ⅱ", 366, 10, 32, 27, hud_act, "Pause session (click ▶ to resume same session)", accent=GREEN)
        elif is_paused:
            self._button(c, "▶", 366, 10, 32, 27, hud_act, "Resume same paused session", accent=GREEN)
        else:
            self._button(c, "▶", 366, 10, 32, 27, hud_act, "Start next daily step", accent=GREEN)
        self._button(c, "×", 404, 10, 28, 27, self._dismiss, "Hide heads-up pill")

        # Bottom hairline progress bar
        bar_x, bar_y, bar_w, bar_h = 12, 43, HUD_W - 24, 3
        _rounded(c, bar_x, bar_y, bar_w, bar_h, 1.5)
        _color(c, "#24332e", 0.9)
        c.fill()
        if frac > 0.002:
            _rounded(c, bar_x, bar_y, max(3, bar_w * frac), bar_h, 1.5)
            _color(c, accent, 0.95)
            c.fill()
        # Show 60-min green marker when displaying daily progress
        if not is_break and not (is_run and host.task_target) and not alert:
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
        is_paused = hasattr(self.host, "has_paused_session") and self.host.has_paused_session()
        if self.host.running or self.host.break_running or is_paused:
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
