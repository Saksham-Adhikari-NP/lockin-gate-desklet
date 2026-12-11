"""Local-only, transactional study ledger. Zero external dependencies (Win/Mac/Linux)."""
import csv
import json
import sqlite3
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:
    ZoneInfo = None
    ZoneInfoNotFoundError = Exception

CAP = 4 * 3600  # 4 hours/day hard ceiling
SUBJECTS = [
    "Engineering Mathematics", "Discrete Mathematics", "Programming & Data Structures",
    "Algorithms", "Digital Logic", "Computer Organization", "Operating Systems",
    "Databases", "Computer Networks", "Theory of Computation", "Compiler Design",
    "General Aptitude", "Mixed PYQs / Mock Test",
]
TOPICS = {
    "Engineering Mathematics": ["Linear Algebra", "Calculus", "Probability & Statistics"],
    "Discrete Mathematics": [
        "Propositional Logic", "Propositional Logic / Truth Tables",
        "Propositional Logic / Logical Equivalence", "Propositional Logic / Rules of Inference",
        "Predicate Logic", "Sets, Relations & Functions", "Partial Orders & Lattices",
        "Monoids & Groups", "Combinatorics", "Graph Theory",
    ],
    "Programming & Data Structures": ["C Programming", "Recursion", "Arrays & Linked Lists", "Stacks & Queues", "Trees", "Hashing"],
    "Algorithms": ["Complexity Analysis", "Searching & Sorting", "Greedy Algorithms", "Dynamic Programming", "Graph Algorithms", "Divide & Conquer"],
    "Digital Logic": ["Boolean Algebra", "Combinational Circuits", "Sequential Circuits", "Number Representation"],
    "Computer Organization": ["Instructions & Addressing", "Datapath & Control", "Pipelining", "Memory Hierarchy", "I/O"],
    "Operating Systems": ["Processes & Threads", "CPU Scheduling", "Synchronization", "Deadlocks", "Memory Management", "File Systems"],
    "Databases": ["ER Model", "Relational Algebra", "SQL", "Normalization", "Transactions", "Indexing"],
    "Computer Networks": ["Layering", "Data Link", "IP & Routing", "TCP & UDP", "Application Protocols"],
    "Theory of Computation": ["Finite Automata", "Regular Languages", "Context-Free Grammars", "Pushdown Automata", "Turing Machines", "Decidability"],
    "Compiler Design": ["Lexical Analysis", "Parsing", "Syntax-Directed Translation", "Runtime Environments", "Code Optimization"],
    "General Aptitude": ["Verbal Aptitude", "Quantitative Aptitude", "Analytical Aptitude", "Spatial Aptitude"],
    "Mixed PYQs / Mock Test": ["Full Mock", "Sectional Test", "PYQs", "Error Log Review"],
}
DEFAULTS = {
    "subjects": SUBJECTS, "subject": "Algorithms", "target": "2028-02-05",
    "provisional": True, "goal_minutes": 180, "mission": "Solve PYQs on GateTech. Lock in 3h.",
    "timezone": "local", "opacity": 0.90, "pinned": False,
    "compact": False, "scale": 1.0, "x": None, "y": None,
    "topics": TOPICS, "topic": "Searching & Sorting", "selected_topics": {},
    "pyq_url": "https://www.gatetech.in/gate/pyq",
    "pyq_minutes": 40, "break_minutes": 5,
    "auto_open_pyq": False,
    "hud_enabled": True, "hud_pinned": False, "hud_x": None, "hud_y": None,
    "display_name": "", "room_code": "", "member_id": "",
    "sync_url": "https://lockin-gate-sync-default-rtdb.asia-southeast1.firebasedatabase.app",
    "sync_enabled": True,
}


def resolve_tz(name):
    if name and name != "local" and ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo


class Ledger:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory / "study.sqlite3")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY, subject TEXT NOT NULL, started TEXT NOT NULL,
            ended TEXT, seconds REAL NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS slices (
            id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, day TEXT NOT NULL,
            seconds REAL NOT NULL CHECK(seconds >= 0),
            FOREIGN KEY(session_id) REFERENCES sessions(id));
          CREATE INDEX IF NOT EXISTS slice_day ON slices(day);
          CREATE TABLE IF NOT EXISTS missions (day TEXT PRIMARY KEY, done INTEGER NOT NULL);
        ''')
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(sessions)")}
        if "topic" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE sessions ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        if "activity" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE sessions ADD COLUMN activity TEXT NOT NULL DEFAULT 'study'")
        self.settings = deepcopy(DEFAULTS)
        for k, v in self.db.execute("SELECT key,value FROM settings"):
            self.settings[k] = json.loads(v)
        self.tz = resolve_tz(self.settings.get("timezone", "local"))
        with self.db:
            self.db.execute("UPDATE sessions SET ended=started WHERE ended IS NULL")
        try:
            self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        self.active = None
        self.paused_id = None

    def now(self):
        return datetime.now(self.tz)

    def save_settings(self, **values):
        with self.db:
            for k, v in values.items():
                self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, json.dumps(v)))
        self.settings.update(values)

    def total(self, day=None):
        day = str(day or self.now().date())
        return self.db.execute("SELECT COALESCE(SUM(seconds),0) FROM slices WHERE day=?", (day,)).fetchone()[0]

    def days(self, subject=None, topic=None):
        sql = "SELECT day,SUM(slices.seconds) FROM slices JOIN sessions ON sessions.id=slices.session_id"
        args = ()
        clauses = []
        if subject:
            clauses.append("subject=?")
            args += (subject,)
        if topic is not None:
            clauses.append("topic=?")
            args += (topic,)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return dict(self.db.execute(sql + " GROUP BY day", args))

    def begin(self, subject, now=None, topic="", activity="study"):
        now = now or self.now()
        if self.active is not None or self.total(now.date()) >= CAP:
            return False
        with self.db:
            cur = self.db.execute(
                "INSERT INTO sessions(subject,started,topic,activity) VALUES (?,?,?,?)",
                (subject, now.isoformat(), topic, activity),
            )
        self.active = cur.lastrowid
        self.paused_id = None
        return True

    def resume(self, session_id, now=None):
        """Re-attach an existing same-day paused session without creating a new row."""
        now = now or self.now()
        if self.active is not None or self.total(now.date()) >= CAP:
            return False
        row = self.db.execute("SELECT id FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            return False
        with self.db:
            self.db.execute("UPDATE sessions SET ended=NULL WHERE id=?", (session_id,))
        self.active = session_id
        self.paused_id = None
        return True

    def credit(self, start, seconds):
        """Split at local midnight, enforcing the aggregate four-hour daily limit."""
        if self.active is None or seconds <= 0:
            return 0.0
        start = start.astimezone(self.tz)
        credited = 0.0
        with self.db:
            while seconds > 0.000001:
                midnight = datetime.combine(start.date() + timedelta(days=1), datetime.min.time(), self.tz)
                span = min(seconds, (midnight - start).total_seconds())
                available = max(0, CAP - self.total(start.date()))
                amount = min(span, available)
                if amount:
                    self.db.execute(
                        "INSERT INTO slices(session_id,day,seconds) VALUES (?,?,?)",
                        (self.active, str(start.date()), amount),
                    )
                    credited += amount
                if amount < span:
                    break
                seconds -= span
                start += timedelta(seconds=span)
            self.db.execute(
                "UPDATE sessions SET seconds=seconds+?,ended=? WHERE id=?",
                (credited, start.isoformat(), self.active),
            )
        return credited

    def pause(self):
        if self.active is not None:
            with self.db:
                self.db.execute("UPDATE sessions SET ended=? WHERE id=?", (self.now().isoformat(), self.active))
            self.active = None

    def mission_done(self, day=None):
        row = self.db.execute("SELECT done FROM missions WHERE day=?", (str(day or self.now().date()),)).fetchone()
        return bool(row and row[0])

    def toggle_mission(self):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO missions VALUES (?,?)", (str(self.now().date()), int(not self.mission_done())))

    def subject_totals(self, day=None):
        return list(self.db.execute(
            "SELECT subject,SUM(slices.seconds) FROM slices JOIN sessions ON sessions.id=slices.session_id "
            "WHERE day=? GROUP BY subject ORDER BY SUM(slices.seconds) DESC",
            (str(day or self.now().date()),),
        ))

    def sessions(self):
        return list(self.db.execute("SELECT started,subject,topic,seconds FROM sessions WHERE seconds>0 ORDER BY id DESC LIMIT 500"))

    def topic_totals(self, day=None, subject=None):
        sql = "SELECT subject,topic,SUM(slices.seconds) FROM slices JOIN sessions ON sessions.id=slices.session_id WHERE day=?"
        args = (str(day or self.now().date()),)
        if subject:
            sql += " AND subject=?"
            args += (subject,)
        return list(self.db.execute(sql + " GROUP BY subject,topic ORDER BY subject,SUM(slices.seconds) DESC", args))

    def export(self, path):
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["date", "subject", "topic", "minutes", "session_started"])
            for day, subject, topic, seconds, started in self.db.execute(
                "SELECT day,subject,topic,SUM(slices.seconds),started FROM slices "
                "JOIN sessions ON sessions.id=slices.session_id GROUP BY day,session_id ORDER BY day,session_id"
            ):
                writer.writerow([day, subject, topic, round(seconds / 60, 2), started])

    def close(self):
        self.pause()
        try:
            self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        self.db.close()


def shade(seconds):
    """Earn the first green only after one complete hour in a calendar day (0..4 scale for 4h cap)."""
    return max(0, min(4, int(seconds // 3600)))
