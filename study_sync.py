"""Lightweight, offline-safe rival sync over Firebase Realtime Database REST API.

100% Python standard library. Publishes only a small, privacy-safe summary:
display name, live status, today/weekly hours, 14-day earned green days, and
syllabus coverage (plus verified badge). Never shares obstacle/failure ratings.
"""
from __future__ import annotations
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

from study_core import CAP, shade

DEFAULT_SYNC_URL = "https://lockin-gate-sync-default-rtdb.asia-southeast1.firebasedatabase.app"
ROOM_SALT = "lockin-gate-cs-2028-v1"
LIVE_STALE_SECONDS = 210  # 3.5 minutes without heartbeat -> not live


def room_hash(room_code: str) -> str:
    code = (room_code or "").strip().upper()
    if len(code) < 4:
        return ""
    return hashlib.sha256(f"{ROOM_SALT}:{code}".encode("utf-8")).hexdigest()[:32]


def generate_room_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    part = "".join(secrets.choice(alphabet) for _ in range(6))
    return f"GATE28-{part}"


def make_member_id(name: str, existing: str = "") -> str:
    if existing and re.fullmatch(r"[a-z0-9_-]{4,40}", existing):
        return existing
    slug = re.sub(r"[^a-z0-9]+", "", (name or "user").lower())[:16] or "user"
    return f"{slug}_{secrets.token_hex(3)}"


def is_live(member: dict, now_ts: float | None = None) -> bool:
    if not member or not member.get("active"):
        return False
    now_ts = time.time() if now_ts is None else now_ts
    updated = float(member.get("updated_at") or 0)
    return (now_ts - updated) <= LIVE_STALE_SECONDS


def format_seen(updated_at: float | int | None, now_ts: float | None = None) -> str:
    if not updated_at:
        return "never"
    now_ts = time.time() if now_ts is None else now_ts
    diff = max(0, int(now_ts - float(updated_at)))
    if diff < 90:
        return "just now"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    return f"{diff // 86400}d ago"


def syllabus_diff_summary(my_covered, rival_covered):
    """Return (friend_ahead_labels, you_ahead_labels, both_count) for root syllabus parts."""
    def root_only(items):
        return {k for k in (items or []) if " / " not in k.split("\n", 1)[-1]}
    mine = root_only(my_covered)
    theirs = root_only(rival_covered)
    def label(k):
        return k.split("\n", 1)[-1]
    friend_ahead = sorted((label(k) for k in (theirs - mine)))
    you_ahead = sorted((label(k) for k in (mine - theirs)))
    return friend_ahead, you_ahead, len(mine & theirs)


def build_payload(ledger, coach, running=False, break_running=False, current_task=None, display_name=""):
    """Build a compact (~2 KB) privacy-safe summary payload for rival sync."""
    now = ledger.now()
    today = now.date()
    all_days = ledger.days()
    today_sec = ledger.total(today)

    # Weekly minutes: Monday 00:00 of current week through today (fair weekly reset)
    monday = today - timedelta(days=today.weekday())
    week_sec = sum(
        sec for d_str, sec in all_days.items()
        if str(monday) <= d_str <= str(today)
    )

    # Last 14 days minutes + earned green days (>= 60 min/day)
    days_14 = {}
    earned_14d = 0
    for i in range(14):
        d = today - timedelta(days=13 - i)
        sec = all_days.get(str(d), 0.0)
        days_14[str(d)] = round(sec / 60.0, 1)
        if shade(sec) > 0:
            earned_14d += 1

    # Covered & verified topics (never expose failure/obstacle ratings)
    covered = []
    verified = []
    if coach is not None:
        diag = coach.diagnostics()
        for k, d in diag.items():
            if d.get("covered"):
                covered.append(k)
            if d.get("recall", -1) >= 2 or d.get("application", -1) >= 2:
                verified.append(k)
        covered.sort()
        verified.sort()

    # Per-subject total minutes (non-zero only)
    subject_min = {}
    for subj, sec in ledger.db.execute(
        "SELECT s.subject, SUM(l.seconds) FROM slices l JOIN sessions s ON s.id=l.session_id "
        "WHERE s.subject<>'Mixed PYQs / Mock Test' GROUP BY s.subject HAVING SUM(l.seconds)>0"
    ):
        subject_min[subj] = round(sec / 60.0)

    # Questions attempted today and this week (count only — accuracy/failures stay private)
    today_q = 0
    week_q = 0
    if coach is not None:
        row_tq = ledger.db.execute(
            "SELECT COALESCE(SUM(attempted), 0) FROM coach_ratings WHERE day=? AND attempted IS NOT NULL",
            (str(today),),
        ).fetchone()
        row_wq = ledger.db.execute(
            "SELECT COALESCE(SUM(attempted), 0) FROM coach_ratings WHERE day>=? AND day<=? AND attempted IS NOT NULL",
            (str(monday), str(today)),
        ).fetchone()
        today_q = int(row_tq[0] or 0)
        week_q = int(row_wq[0] or 0)

    if break_running:
        mode = "break"
    elif running:
        mode = (current_task.get("kind") if current_task else "focus") or "focus"
    else:
        mode = "idle"

    name = (display_name or ledger.settings.get("display_name") or "Student").strip()[:40] or "Student"
    return {
        "name": name,
        "updated_at": int(time.time()),
        "day": str(today),
        "active": bool(running),
        "on_break": bool(break_running),
        "mode": mode,
        "subject": ledger.settings.get("subject", ""),
        "topic": ledger.settings.get("topic", ""),
        "today_min": round(today_sec / 60.0, 1),
        "week_min": round(week_sec / 60.0, 1),
        "today_q": today_q,
        "week_q": week_q,
        "earned_14d": earned_14d,
        "cap_min": int(CAP // 60),
        "goal_min": int(ledger.settings.get("goal_minutes", 180)),
        "covered": covered,
        "verified": verified,
        "subject_min": subject_min,
        "days_14": days_14,
    }


class RivalSync:
    """Thread-safe REST sync client with local cache so offline mode never breaks."""
    def __init__(self, cache_dir: Path, sync_url: str = DEFAULT_SYNC_URL):
        self.cache_path = Path(cache_dir) / "rivals-cache.json"
        self.sync_url = (sync_url or DEFAULT_SYNC_URL).rstrip("/")
        self._lock = threading.Lock()
        self._busy = False
        self.members: dict[str, dict] = {}
        self.last_sync_at: float = 0.0
        self.last_error: str = ""
        self._load_cache()

    def _load_cache(self):
        if not self.cache_path.exists():
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.members = data.get("members") or {}
                self.last_sync_at = float(data.get("last_sync_at") or 0)
        except (OSError, ValueError):
            pass

    def _save_cache(self):
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_name(self.cache_path.name + ".tmp")
            tmp.write_text(json.dumps({
                "members": self.members,
                "last_sync_at": self.last_sync_at,
            }), encoding="utf-8")
            tmp.replace(self.cache_path)
        except OSError:
            pass

    def rivals(self, my_member_id: str) -> list[dict]:
        with self._lock:
            out = []
            for mid, info in self.members.items():
                if mid == my_member_id or not isinstance(info, dict):
                    continue
                item = dict(info)
                item["member_id"] = mid
                out.append(item)
            out.sort(key=lambda m: (0 if is_live(m) else 1, -(m.get("week_min") or 0), m.get("name", "")))
            return out

    def sync_once(self, room_code: str, my_member_id: str, payload: dict, sync_url: str | None = None) -> tuple[bool, str]:
        rhash = room_hash(room_code)
        if not rhash or not my_member_id:
            return False, "Set your Name and Room Code to sync."
        base = (sync_url or self.sync_url or DEFAULT_SYNC_URL).rstrip("/")
        put_url = f"{base}/rooms/{rhash}/members/{my_member_id}.json"
        get_url = f"{base}/rooms/{rhash}/members.json"
        try:
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                put_url, data=body, method="PUT",
                headers={"Content-Type": "application/json", "User-Agent": "LOCKIN-GATE/1.1"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
            req_get = urllib.request.Request(get_url, headers={"User-Agent": "LOCKIN-GATE/1.1"})
            with urllib.request.urlopen(req_get, timeout=8) as resp:
                raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw and raw != "null" else {}
            if not isinstance(parsed, dict):
                parsed = {}
            with self._lock:
                self.members = parsed
                self.last_sync_at = time.time()
                self.last_error = ""
            self._save_cache()
            return True, ""
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            err = str(exc)
            with self._lock:
                self.last_error = err
            return False, err

    def sync_async(self, room_code: str, my_member_id: str, payload: dict,
                   sync_url: str | None = None, on_done=None):
        with self._lock:
            if self._busy:
                return False
            self._busy = True

        def worker():
            try:
                ok, err = self.sync_once(room_code, my_member_id, payload, sync_url=sync_url)
            finally:
                with self._lock:
                    self._busy = False
            if on_done:
                try:
                    on_done(ok, err)
                except Exception:
                    pass

        threading.Thread(target=worker, daemon=True).start()
        return True
