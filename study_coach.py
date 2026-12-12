"""Small, local adaptive queue: coverage, recall and transfer are separate.

Intervals and minute budgets are conservative product heuristics informed by
retrieval/spacing research; this is not FSRS or a calibrated retention predictor.
"""
from __future__ import annotations
import hashlib
import json
import math
import re
import time
from datetime import date, timedelta
from pathlib import Path

KINDS={'pyq':'GateTech PYQs','pyq_launch':'GateTech PYQs','learn':'Lectures','recall':'Recall basics','break':'Break','practice':'PYQ practice','topic_test':'Topic test','subject_test':'Subject test','study':'Focus'}
DIFFICULTY_LABELS={'easy':'Easy','medium':'Medium','hard':'Hard','mixed':'Mixed','':'—'}
RECALL_LABELS={-1:'—',0:'Forgot',1:'Cue',2:'Recalled'}
SOLVE_LABELS={-1:'—',0:'Stuck',1:'Hints',2:'Alone',3:'Easy'}
CAP_MINUTES=240
PYQ_MINUTES=40
RECALL_MINUTES=10
BREAK_MINUTES=5
REASONS={'none':'None','memory':'Forgot basics','application':'Applying it','novel':'New pattern','careless':'Careless / rushing','time':'Too slow'}
ROOT=Path(__file__).resolve().parent

def uid(subject,topic,kind):
    return hashlib.sha1((subject+'\n'+topic+'\n'+kind).encode()).hexdigest()[:16]

def key(subject,topic):return subject+'\n'+topic

def write_changed(path,text):
    if path.exists() and path.read_text()==text:return
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(path.name+'.coach-tmp');tmp.write_text(text);tmp.replace(path)

class Coach:
    def __init__(self,ledger):
        self.ledger=ledger;self.db=ledger.db
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS coach_units (
            subject TEXT NOT NULL,topic TEXT NOT NULL,covered INTEGER NOT NULL DEFAULT 0,
            covered_on TEXT, recall_due TEXT, practice_due TEXT,
            recall_gap REAL NOT NULL DEFAULT 1,practice_gap REAL NOT NULL DEFAULT 2,
            last_recall TEXT,last_practice TEXT,recall_passes INTEGER NOT NULL DEFAULT 0,
            practice_passes INTEGER NOT NULL DEFAULT 0,last_reason TEXT NOT NULL DEFAULT 'none',
            last_topic_test TEXT,PRIMARY KEY(subject,topic));
          CREATE TABLE IF NOT EXISTS coach_ratings (
            id INTEGER PRIMARY KEY,created TEXT NOT NULL,day TEXT NOT NULL,subject TEXT NOT NULL,
            topic TEXT NOT NULL,activity TEXT NOT NULL,recall INTEGER NOT NULL,application INTEGER NOT NULL,
            reason TEXT NOT NULL,attempted INTEGER,correct INTEGER,
            seconds REAL NOT NULL,source TEXT NOT NULL DEFAULT 'user');
          CREATE TABLE IF NOT EXISTS coach_rating_sessions (
            session_id INTEGER PRIMARY KEY,rating_id INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS coach_days (
            day TEXT PRIMARY KEY,budget INTEGER,closed INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS coach_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
        ''')
        day_cols={row[1] for row in self.db.execute('PRAGMA table_info(coach_days)')}
        if 'pyq_launched' not in day_cols:
            with self.db:self.db.execute('ALTER TABLE coach_days ADD COLUMN pyq_launched INTEGER NOT NULL DEFAULT 0')
        if 'break_done' not in day_cols:
            with self.db:self.db.execute('ALTER TABLE coach_days ADD COLUMN break_done INTEGER NOT NULL DEFAULT 0')
        for col in ('pyq_done','pyq_break_done','recall_done','recall_break_done'):
            if col not in day_cols:
                with self.db:self.db.execute(f'ALTER TABLE coach_days ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0')
        rating_cols={row[1] for row in self.db.execute('PRAGMA table_info(coach_ratings)')}
        if 'difficulty' not in rating_cols:
            with self.db:self.db.execute("ALTER TABLE coach_ratings ADD COLUMN difficulty TEXT NOT NULL DEFAULT ''")
        if 'bookmarked' not in rating_cols:
            with self.db:self.db.execute('ALTER TABLE coach_ratings ADD COLUMN bookmarked INTEGER NOT NULL DEFAULT 0')
        if self.meta('introduced_after_session') is None:
            current=self.db.execute('SELECT COALESCE(MAX(id),0) FROM sessions').fetchone()[0]
            self.set_meta('introduced_after_session',current)
        self.calendar=json.loads((ROOT/'coach_calendar.json').read_text()) if (ROOT/'coach_calendar.json').exists() else []
        self._snapshot=None;self._snapshot_at=0
        self._route_key=None;self._route_totals={}
        self._catalog_sig=None
        self._schedule_mtime=None
        self._deadlines={}
        self._topic_deadlines={}
        self.sync_catalog()

    def meta(self,name,default=None):
        row=self.db.execute('SELECT value FROM coach_meta WHERE key=?',(name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self,name,value):
        with self.db:self.db.execute('INSERT OR REPLACE INTO coach_meta VALUES (?,?)',(name,json.dumps(value)))

    def sync_catalog(self):
        topics_map=self.ledger.settings.get('topics',{})
        sig=tuple((s,tuple(ts)) for s,ts in sorted(topics_map.items()) if s!='Mixed PYQs / Mock Test')
        if sig==self._catalog_sig:return
        with self.db:
            for subject,topics in topics_map.items():
                if subject=='Mixed PYQs / Mock Test':continue
                for topic in topics:
                    if topic.startswith('Whole subject /'):continue
                    self.db.execute('INSERT OR IGNORE INTO coach_units(subject,topic) VALUES (?,?)',(subject,topic))
        self._catalog_sig=sig

    def units(self,subject=None):
        sql='SELECT * FROM coach_units'
        args=()
        if subject:sql+=' WHERE subject=?';args=(subject,)
        cur=self.db.execute(sql,args)
        names=[c[0] for c in cur.description]
        return [dict(zip(names,row)) for row in cur]

    def unit(self,subject,topic):
        return next((u for u in self.units(subject) if u['topic']==topic),None)

    def cover(self,subject,topic,value=True,day=None,baseline=False):
        if not topic:raise ValueError('Choose a topic first.')
        day=day or self.ledger.now().date()
        self._snapshot=None
        self.sync_catalog()
        if not self.unit(subject,topic):
            with self.db:self.db.execute('INSERT INTO coach_units(subject,topic) VALUES (?,?)',(subject,topic))
        prefix=topic+' / '
        affected=[u for u in self.units(subject) if u['topic']==topic or u['topic'].startswith(prefix)]
        with self.db:
            for u in affected:
                due=str(day if baseline else day+timedelta(days=1)) if value else None
                # Re-ticking an already covered part never erases its learned gaps.
                if bool(u['covered'])==bool(value):continue
                self.db.execute('''UPDATE coach_units SET covered=?,covered_on=?,recall_due=?,practice_due=?
                    WHERE subject=? AND topic=?''',(int(value),str(day) if value and not baseline else None,due,due,subject,u['topic']))
            # When all named subparts are ticked, cover their parent as well.
            if value and ' / ' in topic:
                parent=topic.rsplit(' / ',1)[0]
                children=[u for u in self.units(subject) if u['topic'].startswith(parent+' / ')]
                if children and all(u['covered'] for u in children):
                    self.db.execute('UPDATE coach_units SET covered=1,covered_on=?,recall_due=?,practice_due=? WHERE subject=? AND topic=?',
                                    (str(day),str(day+timedelta(days=1)),str(day+timedelta(days=1)),subject,parent))
            elif not value and ' / ' in topic:
                parent=topic.rsplit(' / ',1)[0]
                self.db.execute('UPDATE coach_units SET covered=0 WHERE subject=? AND topic=?',(subject,parent))

    def import_progress(self,path):
        if self.meta('coverage_imported'):return
        if not path.exists():return
        # Only explicit existing checks are imported. Historical time is never a grade.
        aliases={'Discrete Maths':'Discrete Mathematics','Engineering Maths':'Engineering Mathematics',
                 'Computer Organisation':'Computer Organization','Programming & DS':'Programming & Data Structures','Operating System':'Operating Systems'}
        mappings={
            'Propositional & first-order logic':['Propositional Logic','Predicate Logic'],
            'Sets, relations, functions':['Sets, Relations & Functions'],
            'Partial orders & lattices':['Partial Orders & Lattices'],
            'Monoids & groups':['Monoids & Groups'],
            'Graphs: connectivity, matching, colouring':['Graph Theory'],
            'Combinatorics: counting, recurrences, generating functions':['Combinatorics'],
            'ER model':['ER Model'],'Relational algebra & tuple calculus':['Relational Algebra'],
            'SQL':['SQL'],'Integrity constraints & normal forms':['Normalization'],
            'File organisation & indexing (B/B+ trees)':['Indexing'],'Transactions & concurrency control':['Transactions'],
        }
        subject=None;imported=[];unmapped=[]
        for line in path.read_text().splitlines():
            if line.startswith('## '):subject=aliases.get(line[3:].strip(),line[3:].strip())
            m=re.match(r'- \[[xX]\] (.*?)(?: <!--.*)?$',line)
            if not m or not subject:continue
            text=m[1].strip()
            names=mappings.get(text)
            if names is None:
                exact=[u['topic'] for u in self.units(subject) if re.sub(r'\W','',u['topic']).lower()==re.sub(r'\W','',text).lower()]
                names=exact
            if not names:unmapped.append({'subject':subject,'part':text});continue
            for topic in names:
                if self.unit(subject,topic):self.cover(subject,topic,baseline=True);imported.append([subject,topic])
                else:unmapped.append({'subject':subject,'part':text})
        self.set_meta('coverage_imported',{'parts':imported,'unmapped':unmapped})

    def set_budget(self,minutes,day=None):
        minutes=max(0,min(CAP_MINUTES,int(minutes)))
        if minutes and minutes<15:minutes=15
        with self.db:self.db.execute('INSERT INTO coach_days(day,budget,closed) VALUES (?,?,0) ON CONFLICT(day) DO UPDATE SET budget=excluded.budget,closed=0',
                                    (str(day or self.ledger.now().date()),minutes))

    def budget(self,day):
        row=self.db.execute('SELECT budget,closed FROM coach_days WHERE day=?',(str(day),)).fetchone()
        if row:
            if row[1]:return 0
            if row[0] is not None:return min(CAP_MINUTES,row[0])
        for stage in self.calendar:
            if stage['start']<=str(day)<=stage['end'] and 'daily_minutes' in stage:
                return min(CAP_MINUTES,int(stage['daily_minutes'][day.weekday()]))
        if date(2026,11,20)<=day<=date(2026,11,28):return 0
        return min(CAP_MINUTES,int(self.ledger.settings.get('goal_minutes',180)))

    def close_day(self,day=None):
        day=day or self.ledger.now().date()
        with self.db:self.db.execute('INSERT INTO coach_days(day,budget,closed) VALUES (?,0,1) ON CONFLICT(day) DO UPDATE SET closed=1',(str(day),))

    def _day_row(self,day=None):
        day=str(day or self.ledger.now().date())
        row=self.db.execute('''SELECT pyq_launched,break_done,pyq_done,pyq_break_done,recall_done,recall_break_done
            FROM coach_days WHERE day=?''',(day,)).fetchone()
        if not row:
            return {'pyq_launched':0,'break_done':0,'pyq_done':0,'pyq_break_done':0,'recall_done':0,'recall_break_done':0}
        return {'pyq_launched':int(row[0] or 0),'break_done':int(row[1] or 0),'pyq_done':int(row[2] or 0),
                'pyq_break_done':int(row[3] or 0),'recall_done':int(row[4] or 0),
                'recall_break_done':int(row[5] or row[1] or 0)}

    def _set_day_cols(self,day=None,**cols):
        day=str(day or self.ledger.now().date())
        allowed={'pyq_launched','break_done','pyq_done','pyq_break_done','recall_done','recall_break_done'}
        clean={k:int(v) for k,v in cols.items() if k in allowed}
        if not clean:return
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO coach_days(day,budget,closed) VALUES (?,NULL,0)',(day,))
            sets=','.join(f'{k}=?' for k in clean)
            self.db.execute(f'UPDATE coach_days SET {sets} WHERE day=?',tuple(clean.values())+(day,))

    def pyq_launched(self,day=None):
        return bool(self._day_row(day)['pyq_launched'])

    def mark_pyq_launched(self,day=None,value=True):
        self._set_day_cols(day,pyq_launched=1 if value else 0)

    def pyq_status(self,day=None):
        return self._day_row(day)['pyq_done']

    def mark_pyq_done(self,day=None,skipped=False):
        if skipped:
            self._set_day_cols(day,pyq_done=2,pyq_break_done=2)
        else:
            self._set_day_cols(day,pyq_done=1,pyq_launched=1)

    def recall_status(self,day=None):
        return self._day_row(day)['recall_done']

    def mark_recall_done(self,day=None,skipped=False):
        if skipped:
            self._set_day_cols(day,recall_done=2,recall_break_done=2,break_done=1)
        else:
            self._set_day_cols(day,recall_done=1)

    def break_done(self,day=None,stage='recall_break'):
        row=self._day_row(day)
        if stage=='pyq_break':
            return bool(row['pyq_break_done'])
        return bool(row['recall_break_done'] or row['break_done'])

    def mark_break_done(self,day=None,value=True,stage='recall_break'):
        v=1 if value else 0
        if stage=='pyq_break':
            self._set_day_cols(day,pyq_break_done=v)
        else:
            self._set_day_cols(day,recall_break_done=v,break_done=v)

    def restore_step(self,step,day=None):
        if step=='pyq':
            self._set_day_cols(day,pyq_done=0,pyq_break_done=0)
        elif step=='pyq_break':
            self._set_day_cols(day,pyq_break_done=0)
        elif step=='recall':
            self._set_day_cols(day,recall_done=0,recall_break_done=0,break_done=0)
        elif step=='recall_break':
            self._set_day_cols(day,recall_break_done=0,break_done=0)

    def covered_root_count(self):
        return sum(1 for u in self.units()
                   if u['subject']!='Mixed PYQs / Mock Test'
                   and ' / ' not in u['topic']
                   and not u['topic'].startswith('Whole subject')
                   and u['covered'])

    def recall_minutes(self):
        """Starts at 10m; automatically grows toward 15m as more syllabus topics are covered."""
        covered=self.covered_root_count()
        if covered>=10:return 15
        if covered>=6:return 12
        return 10

    def pyq_minutes(self):
        return max(10,min(120,int(self.ledger.settings.get('pyq_minutes',PYQ_MINUTES))))

    def break_minutes(self):
        return max(1,min(30,int(self.ledger.settings.get('break_minutes',BREAK_MINUTES))))

    def pending_bookmarks(self):
        return max(0,int(self.meta('pyq_bookmarks_pending',0) or 0))

    def add_bookmarks(self,count):
        count=max(0,int(count or 0))
        if count:
            self.set_meta('pyq_bookmarks_pending',self.pending_bookmarks()+count)
        return self.pending_bookmarks()

    def clear_bookmarks(self,delta=None):
        cur=self.pending_bookmarks()
        nxt=0 if delta is None else max(0,cur-max(0,int(delta)))
        self.set_meta('pyq_bookmarks_pending',nxt)
        return nxt

    def skipped_topics(self,day=None):
        day=str(day or self.ledger.now().date())
        saved=self.meta('skipped_learn',{})
        if not isinstance(saved,dict) or saved.get('day')!=day:return set()
        return {(s,t) for s,t in saved.get('items',[])}

    def skip_learn_topic(self,subject,topic,day=None):
        day=str(day or self.ledger.now().date())
        items=self.skipped_topics(day)
        items.add((subject,topic))
        self.set_meta('skipped_learn',{'day':day,'items':[list(pair) for pair in sorted(items)]})

    def clear_skipped_topics(self,day=None):
        day=str(day or self.ledger.now().date())
        self.set_meta('skipped_learn',{'day':day,'items':[]})

    def pending(self,day=None):
        day=day or self.ledger.now().date()
        after=self.meta('introduced_after_session',0)
        rows=list(self.db.execute('''SELECT s.id,s.subject,s.topic,s.activity,s.seconds FROM sessions s
            LEFT JOIN coach_rating_sessions r ON r.session_id=s.id
            WHERE s.id>? AND r.session_id IS NULL AND s.seconds>=30
            AND substr(s.started,1,10)>=? ORDER BY s.id DESC''',(after,str(day-timedelta(days=1)))))
        paused_id=getattr(self.ledger,'paused_id',None)
        rows=[r for r in rows if r[0] not in (self.ledger.active,paused_id) and (r[2] or r[3]=='pyq')]
        if not rows:return None
        _,subject,topic,activity,_=rows[0]
        group=[r for r in rows if r[1:4]==(subject,topic,activity)]
        return {'subject':subject,'topic':topic,'activity':activity,'sessions':[r[0] for r in group],
                'seconds':sum(r[4] for r in group)}

    def rate(self,subject,topic,recall,application,reason='none',covered=None,attempted=None,correct=None,
             session_ids=None,activity='study',day=None,source='user',difficulty='',bookmarked=0):
        is_pyq=(activity=='pyq')
        if not is_pyq and not topic:raise ValueError('Choose a topic.')
        if recall not in (-1,0,1,2) or application not in (-1,0,1,2,3):raise ValueError('Rate basics and solving.')
        if reason not in REASONS:raise ValueError('Choose the main obstacle.')
        if reason=='memory':recall=0
        if (attempted is None)!=(correct is None):raise ValueError('Enter both counts, or leave both blank.')
        if attempted is not None and (attempted<1 or correct<0 or correct>attempted):raise ValueError('Correct must be between zero and attempted.')
        if not is_pyq and attempted is not None and application<0:raise ValueError('Rate solving if you entered a question count.')
        difficulty=(difficulty or '').strip().lower()
        if difficulty not in DIFFICULTY_LABELS:difficulty=''
        bookmarked=max(0,int(bookmarked or 0))
        day=day or self.ledger.now().date()
        session_ids=list(dict.fromkeys(session_ids or []))
        seconds=0
        for sid in session_ids:
            row=self.db.execute('SELECT subject,topic,seconds FROM sessions WHERE id=?',(sid,)).fetchone()
            if not row or row[0:2]!=(subject,topic):raise ValueError('This session belongs to a different topic.')
            if sid==self.ledger.active:raise ValueError('Pause before rating.')
            if self.db.execute('SELECT 1 FROM coach_rating_sessions WHERE session_id=?',(sid,)).fetchone():
                raise ValueError('This session has already been rated.')
            seconds+=row[2]
        self.sync_catalog()
        self._snapshot=None
        if topic:
            if not self.unit(subject,topic):
                with self.db:self.db.execute('INSERT INTO coach_units(subject,topic) VALUES (?,?)',(subject,topic))
            if covered is not None:self.cover(subject,topic,covered,day)
        u=self.unit(subject,topic) if topic else None
        # A low independently-correct score can only lower a subjective solving grade.
        if attempted is not None and application>=0:
            ratio=correct/attempted
            application=min(application,0 if ratio<.5 else 1 if ratio<.8 else 2 if ratio<.95 else 3)
        with self.db:
            cur=self.db.execute('''INSERT INTO coach_ratings(created,day,subject,topic,activity,recall,application,reason,attempted,correct,seconds,source,difficulty,bookmarked)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(self.ledger.now().isoformat(),str(day),subject,topic,activity,recall,application,reason,attempted,correct,seconds,source,difficulty,bookmarked))
            rid=cur.lastrowid
            for sid in session_ids:self.db.execute('INSERT INTO coach_rating_sessions VALUES (?,?)',(sid,rid))
            if u is not None:
                updates={'last_reason':reason}
                if recall>=0:
                    if recall==0:
                        gap=1;passes=0
                    elif recall==1:
                        gap=max(1,min(3,round(u['recall_gap']*.7)));passes=u['recall_passes']
                    elif u['last_recall']==str(day):
                        gap=u['recall_gap'];passes=u['recall_passes']  # Same-day repetition is not spaced evidence.
                    else:
                        elapsed=(day-date.fromisoformat(u['last_recall'])).days if u['last_recall'] else 1
                        gap=min(60,max(3,round(min(max(u['recall_gap'],elapsed),u['recall_gap']*1.5)*2)))
                        passes=u['recall_passes']+1
                    gap=min(gap,self.gap_cap(day,60))
                    updates.update(recall_due=str(day+timedelta(days=gap)),recall_gap=gap,last_recall=str(day),recall_passes=passes)
                if application>=0:
                    if application<2:
                        gap=1 if reason in ('application','memory') else 2;passes=0
                    elif u['last_practice']==str(day):gap=u['practice_gap'];passes=u['practice_passes']
                    else:
                        elapsed=(day-date.fromisoformat(u['last_practice'])).days if u['last_practice'] else 1
                        factor=2.4 if application==3 else 1.8
                        gap=min(45,max(3,round(min(max(u['practice_gap'],elapsed),u['practice_gap']*1.5)*factor)))
                        passes=u['practice_passes']+1
                    if reason in ('careless','time') and application>=2:gap=min(gap,3)
                    gap=min(gap,self.gap_cap(day,45))
                    updates.update(practice_due=str(day+timedelta(days=gap)),practice_gap=gap,last_practice=str(day),practice_passes=passes)
                    if activity=='topic_test':updates['last_topic_test']=str(day)
                # Mere minutes and untested learning never increase these gaps.
                sql=','.join(f'{column}=?' for column in updates)
                self.db.execute('UPDATE coach_units SET '+sql+' WHERE subject=? AND topic=?',tuple(updates.values())+(subject,topic))
        if activity=='pyq':
            self.mark_pyq_done(day,skipped=False)
            if bookmarked:
                self.add_bookmarks(bookmarked)
        elif activity=='recall':
            self.mark_recall_done(day,skipped=False)
        return rid

    def task(self,subject,topic,kind,minutes,why,steps):
        return {'id':uid(subject,topic,kind),'subject':subject,'topic':topic,'kind':kind,'label':KINDS[kind],
                'minutes':int(minutes),'why':why,'steps':steps}

    def roots(self,subject):
        names=self.ledger.settings.get('topics',{}).get(subject,[])
        roots=[name for name in names if ' / ' not in name and not name.startswith('Whole subject')]
        if subject=='Discrete Mathematics' and 'Monoids & Groups' in roots:
            roots=[name for name in roots if name!='Algebraic Structures']
        return roots

    def covered(self,subject,topic):
        u=self.unit(subject,topic)
        return bool(u and u['covered'])

    def gap_cap(self,day,default):
        try:horizon=(date.fromisoformat(self.ledger.settings['target'])-day).days
        except (ValueError,KeyError):return default
        return min(default,max(1,horizon//3)) if 0<horizon<180 else default

    def _load_deadlines(self):
        """Read subject/topic hard deadlines from Obsidian Schedule.md (cached by mtime), with calendar fallback."""
        # Defaults mirrored from Schedule.md / Full Schedule.md
        subj_dl={
            'Discrete Mathematics':'2026-12-24',
            'Programming & Data Structures':'2027-02-08',
            'Digital Logic':'2027-01-18',
            'Engineering Mathematics':'2027-05-31',
            'Operating Systems':'2027-02-28',
            'Databases':'2027-05-20',
            'Theory of Computation':'2027-06-20',
            'Compiler Design':'2027-08-14',
            'Algorithms':'2027-08-14',
            'Computer Networks':'2027-08-14',
            'Computer Organization':'2027-08-14',
            'General Aptitude':'2027-08-14',
        }
        topic_dl={
            ('Programming & Data Structures','C Programming'):'2027-01-05',
            ('Programming & Data Structures','Recursion'):'2027-02-08',
            ('Programming & Data Structures','Arrays & Linked Lists'):'2027-02-08',
            ('Programming & Data Structures','Stacks & Queues'):'2027-02-08',
            ('Programming & Data Structures','Trees'):'2027-02-08',
            ('Programming & Data Structures','Hashing'):'2027-02-08',
            ('Engineering Mathematics','Linear Algebra'):'2027-02-28',
            ('Engineering Mathematics','Probability & Statistics'):'2027-02-28',
            ('Engineering Mathematics','Calculus'):'2027-05-31',
        }
        vault=self.ledger.settings.get('coach_vault')
        sched_path=Path(vault)/'Schedule.md' if vault else None
        mtime=None
        if sched_path and sched_path.exists():
            try:mtime=sched_path.stat().st_mtime
            except OSError:mtime=None
        if self._deadlines and mtime==self._schedule_mtime:
            return self._deadlines,self._topic_deadlines
        months={'jan':1,'feb':2,'mar':3,'apr':4,'may':5,'jun':6,'jul':7,'aug':8,'sep':9,'oct':10,'nov':11,'dec':12}
        def parse_date(cell):
            m=re.search(r'(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(202\d)',cell,re.I)
            if m:
                return f'{int(m.group(3)):04d}-{months[m.group(2).lower()[:3]]:02d}-{int(m.group(1)):02d}'
            m2=re.search(r'(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*',cell,re.I)
            if m2:
                mon=months[m2.group(2).lower()[:3]]
                yr=2026 if mon==12 else 2027
                return f'{yr:04d}-{mon:02d}-{int(m2.group(1)):02d}'
            return None
        name_map={
            'discrete mathematics':('Discrete Mathematics',None),
            'c programming':('Programming & Data Structures','C Programming'),
            'data structures':('Programming & Data Structures','__DS__'),
            'digital logic':('Digital Logic',None),
            'linear algebra':('Engineering Mathematics','Linear Algebra'),
            'operating systems':('Operating Systems',None),
            'probability & statistics':('Engineering Mathematics','Probability & Statistics'),
            'databases (dbms)':('Databases',None),
            'databases':('Databases',None),
            'calculus':('Engineering Mathematics','Calculus'),
            'theory of computation':('Theory of Computation',None),
            'compiler design':('Compiler Design',None),
            'algorithms':('Algorithms',None),
            'computer networks':('Computer Networks',None),
            'computer organization':('Computer Organization',None),
            'computer organisation':('Computer Organization',None),
            'general aptitude':('General Aptitude',None),
        }
        if sched_path and sched_path.exists():
            try:
                for line in sched_path.read_text(encoding='utf-8').splitlines():
                    if not line.startswith('|'):continue
                    parts=[p.strip() for p in line.strip('|').split('|')]
                    if len(parts)<4:continue
                    raw_name=re.sub(r'\*+','',parts[0]).strip().lower()
                    mapped=name_map.get(raw_name)
                    if not mapped:continue
                    dt=parse_date(parts[3])
                    if not dt:continue
                    subj,top=mapped
                    if top is None:
                        subj_dl[subj]=dt
                    elif top=='__DS__':
                        subj_dl[subj]=dt
                        for ds_t in ('Recursion','Arrays & Linked Lists','Stacks & Queues','Trees','Hashing'):
                            topic_dl[(subj,ds_t)]=dt
                    else:
                        topic_dl[(subj,top)]=dt
            except OSError:
                pass
        self._deadlines=subj_dl
        self._topic_deadlines=topic_dl
        self._schedule_mtime=mtime
        return subj_dl,topic_dl

    def deadline_for(self,subject,topic=None):
        subj_dl,topic_dl=self._load_deadlines()
        if topic:
            root=topic.split(' / ',1)[0]
            if (subject,root) in topic_dl:
                return topic_dl[(subject,root)]
        return subj_dl.get(subject)

    def next_learning(self,day,skip=None):
        if day>=date(2028,1,1):return None
        skip=set(skip or ())
        configured=self.ledger.settings['subject']
        focus=[]
        active=None
        for stage in self.calendar:
            if stage['start']<=str(day)<=stage['end']:
                focus=stage['subjects'];active=stage;break
        if active and active.get('subject_hours'):
            period=active['start']
            latest=self.db.execute('SELECT id,seconds FROM sessions ORDER BY id DESC LIMIT 1').fetchone()
            route_key=(period,str(day),latest[0] if latest else 0,int(latest[1]//60) if latest else 0)
            if route_key!=self._route_key:
                self._route_totals={(s,t):seconds/3600 for s,t,seconds in self.db.execute('''
                    SELECT subject,topic,SUM(slices.seconds) FROM slices JOIN sessions ON sessions.id=slices.session_id
                    WHERE day>=? AND day<=? GROUP BY subject,topic''',(period,str(day)))}
                self._route_key=route_key
            totals=self._route_totals
            candidates=[]
            for order,(subject,hours) in enumerate(active['subject_hours'].items()):
                if hours<=0:continue
                is_ga=(subject=='General Aptitude')
                topic_hours=active.get('topic_hours',{}).get(subject,{})
                if topic_hours:
                    for topic,target in topic_hours.items():
                        if topic not in self.roots(subject) or self.covered(subject,topic) or (subject,topic) in skip:continue
                        logged=sum(v for (s,t),v in totals.items() if s==subject and (t==topic or t.startswith(topic+' / ')))
                        dl=self.deadline_for(subject,topic) or '2028-02-05'
                        budget_met=logged>=target
                        candidates.append((is_ga,budget_met,dl,order,logged/max(0.1,target),subject,topic,logged,target))
                else:
                    topic=next((t for t in self.roots(subject) if not self.covered(subject,t) and (subject,t) not in skip),None)
                    if topic:
                        logged=sum(v for (s,t),v in totals.items() if s==subject)
                        dl=self.deadline_for(subject,topic) or '2028-02-05'
                        budget_met=logged>=hours
                        candidates.append((is_ga,budget_met,dl,order,logged/max(0.1,hours),subject,topic,logged,hours))
            if candidates:
                _,_,dl,_,_,subject,topic,logged,target=min(candidates)
                dl_dt=date.fromisoformat(dl)
                d_left=(dl_dt-day).days
                dl_str=f"due {dl_dt:%d %b} ({d_left}d left)" if d_left>=0 else f"deadline {dl_dt:%d %b} ({-d_left}d past)"
                why=f"Schedule priority: {dl_str} · {logged:.1f}/{target}h in Block {active['id']}."
                task=self.task(subject,topic,'learn',15 if subject=='General Aptitude' else 40,why,
                    'Continue the next lesson/example in your paper notes; finish with 2–3 fresh questions.')
                task['deadline']=dl
                task['days_to_deadline']=d_left
                return task
        if not focus and day<date(2026,11,20):focus=['Discrete Mathematics']
        future=[subject for stage in self.calendar if stage['end']>=str(day) for subject in stage['subjects']]
        subjects=list(dict.fromkeys(focus+[configured]+future+list(self.ledger.settings.get('subjects',[]))))
        for subject in subjects:
            if subject=='Mixed PYQs / Mock Test':continue
            for topic in self.roots(subject):
                if not self.covered(subject,topic) and (subject,topic) not in skip:
                    dl=self.deadline_for(subject,topic)
                    why='Next unfinished part in the Obsidian schedule.'
                    if dl:
                        d_left=(date.fromisoformat(dl)-day).days
                        why=f"Schedule priority: due {date.fromisoformat(dl):%d %b} ({d_left}d left)."
                    task=self.task(subject,topic,'learn',40,why,
                        'Continue the next lesson/example in your paper notes; finish with 2–3 fresh questions.')
                    if dl:
                        task['deadline']=dl
                        task['days_to_deadline']=(date.fromisoformat(dl)-day).days
                    return task
        if skip:
            return self.next_learning(day,skip=())
        return None

    def block_progress(self,day=None):
        day=day or self.ledger.now().date()
        active=next((s for s in self.calendar if s['start']<=str(day)<=s['end']),None)
        if not active or not active.get('subject_hours'):return None
        totals={s:sec/3600 for s,sec in self.db.execute('''
            SELECT s.subject,SUM(l.seconds) FROM slices l JOIN sessions s ON s.id=l.session_id
            WHERE l.day>=? AND l.day<=? GROUP BY s.subject''',(active['start'],str(day)))}
        items=[]
        for subject,target in active['subject_hours'].items():
            if target<=0:continue
            nxt_topic=next((t for t in self.roots(subject) if not self.covered(subject,t)),None)
            dl=self.deadline_for(subject,nxt_topic)
            item={'subject':subject,'logged':round(totals.get(subject,0.0),1),'target':target}
            if dl:
                item['deadline']=dl
                item['days_left']=(date.fromisoformat(dl)-day).days
            items.append(item)
        return {'id':active['id'],'start':active['start'],'end':active['end'],'mode':active.get('mode','normal'),'items':items}

    def last_active_day(self,day):
        row=self.db.execute('SELECT MAX(day) FROM slices WHERE day<? AND seconds>0',(str(day),)).fetchone()
        return row[0] if row else None

    def yesterday_focus(self,day):
        """The most recent earlier study day and the subject that took most of it."""
        yday=self.last_active_day(day)
        if not yday:return None,None,0
        row=self.db.execute("""SELECT s.subject,SUM(l.seconds) sec FROM slices l JOIN sessions s ON s.id=l.session_id
            WHERE l.day=? AND s.subject<>'Mixed PYQs / Mock Test' GROUP BY s.subject ORDER BY sec DESC""",(yday,)).fetchone()
        if not row:return yday,None,0
        return yday,row[0],round(row[1]/60)

    def overdue_units(self,day=None):
        day=day or self.ledger.now().date()
        day_str=str(day)
        due=[]
        for u in self.units():
            if u['subject']=='Mixed PYQs / Mock Test':continue
            r_due=u['recall_due'] if u['recall_due'] and u['recall_due']<=day_str else None
            p_due=u['practice_due'] if u['practice_due'] and u['practice_due']<=day_str else None
            if not (r_due or p_due):continue
            # Prefer root/explicitly studied units over zero-minute child duplicates if parent is also due.
            earliest=min(d for d in (r_due,p_due) if d)
            due.append({**u,'due':earliest})
        # Deduplicate child subparts if their parent is also due with 0 min on the child.
        parent_due={(u['subject'],u['topic']) for u in due if ' / ' not in u['topic']}
        snap=self.snapshot()
        filtered=[]
        for u in due:
            if ' / ' in u['topic']:
                parent=u['topic'].rsplit(' / ',1)[0]
                if (u['subject'],parent) in parent_due and snap.get(key(u['subject'],u['topic']),{}).get('minutes',0)<=0:
                    continue
            filtered.append(u)
        filtered.sort(key=lambda u:(0 if u['last_reason'] in ('memory','application') else 1,u['due'],u['subject'],u['topic']))
        return filtered

    def recall_target(self,day,subject=None):
        """A due part of the subject, otherwise what was studied most recently in it."""
        if not subject:return None
        units=[u for u in self.units() if u['subject']==subject]
        due=[u for u in units if (u['recall_due'] and u['recall_due']<=str(day))
             or (u['practice_due'] and u['practice_due']<=str(day))]
        if due:
            due.sort(key=lambda u:(0 if u['last_reason'] in ('memory','application') else 1,
                min(u['recall_due'] or u['practice_due'],u['practice_due'] or u['recall_due'])))
            return due[0]['topic']
        # Nothing is due: recall the part this subject was actually left on, never a topic not yet studied.
        row=self.db.execute("""SELECT s.topic,MAX(l.day) d,SUM(l.seconds) sec FROM slices l JOIN sessions s ON s.id=l.session_id
            WHERE s.subject=? AND s.topic<>'' AND l.day<? AND l.day>=?
            GROUP BY s.topic ORDER BY d DESC, sec DESC LIMIT 1""",
            (subject,str(day),str(day-timedelta(days=7)))).fetchone()
        return row[0] if row else None

    def pick_recall(self,day,done):
        """Pick today's 15-min recall: protect yesterday's study first, else clear global overdue debt."""
        done_recall={(s,t) for s,t,a in done if a=='recall'}
        yday,ysubject,yminutes=self.yesterday_focus(day)
        y_recent=bool(yday and (day-date.fromisoformat(yday)).days<=2)
        if ysubject and y_recent:
            target=self.recall_target(day,ysubject)
            if target and (ysubject,target) not in done_recall:
                why=f'Yesterday ({yday}) was {yminutes} min of {ysubject}; protect it before it fades.'
                return ysubject,target,why
        # Cross-subject overdue queue: never let covered topics go silently orphaned.
        for u in self.overdue_units(day):
            if (u['subject'],u['topic']) not in done_recall:
                days_late=max(0,(day-date.fromisoformat(u['due'])).days)
                why=(f'Overdue by {days_late}d (due {u["due"]}); clear spaced-recall debt before new lectures.'
                     if days_late else f'Due today ({u["due"]}) for spaced recall.')
                return u['subject'],u['topic'],why
        # Fallback to most recent active subject or configured subject if studied/due.
        fallback_subj=ysubject or self.ledger.settings.get('subject','')
        target=self.recall_target(day,fallback_subj)
        if target and (fallback_subj,target) not in done_recall:
            why=(f'Recent study ({yday}) in {fallback_subj}; protect it before it fades.' if yday
                 else f'{fallback_subj} is the current subject; protect the last part before it fades.')
            return fallback_subj,target,why
        # Always keep a recall when user has selected a topic or covered something.
        cur_subj=self.ledger.settings.get('subject','')
        cur_topic=self.ledger.settings.get('topic','')
        if cur_subj and cur_subj!='Mixed PYQs / Mock Test' and cur_topic and (cur_subj,cur_topic) not in done_recall:
            return cur_subj,cur_topic,'Start with 15 min closed-book recall on your active subtopic.'
        return None

    def plan(self,day=None):
        """Daily ritual: 40m PYQ -> 5m Break -> Adaptive 10-15m Recall -> 5m Break -> Lectures."""
        day=day or self.ledger.now().date();self.sync_catalog()
        budget=self.budget(day)
        studied=self.ledger.total(day)/60
        remaining=max(0,min(CAP_MINUTES-studied,budget-studied))
        pending=self.pending(day)
        overdue=self.overdue_units(day)
        drow=self._day_row(day)
        done={(s,t,a) for s,t,a in self.db.execute('SELECT subject,topic,activity FROM coach_ratings WHERE day=?',(str(day),))}
        pyq_state=drow['pyq_done'] or (1 if any(a=='pyq' for _,_,a in done) else 0)
        pyq_brk_done=bool(drow['pyq_break_done'])
        recall_state=drow['recall_done'] or (1 if any(a=='recall' for _,_,a in done) else 0)
        recall_brk_done=bool(drow['recall_break_done'] or drow['break_done'])
        pyq_min=self.pyq_minutes()
        rec_min=self.recall_minutes()
        brk_min=self.break_minutes()
        covered_cnt=self.covered_root_count()
        bookmarks=self.pending_bookmarks()
        history_steps=[]
        if pyq_state:
            history_steps.append({'step':'pyq','label':f'{pyq_min}m GateTech PYQs','state':'skipped' if pyq_state==2 else 'done'})
        if pyq_brk_done and pyq_state==1:
            history_steps.append({'step':'pyq_break','label':f'{brk_min}m Break (after PYQ)','state':'done'})
        if recall_state:
            history_steps.append({'step':'recall','label':f'{rec_min}m Recall basics','state':'skipped' if recall_state==2 else 'done'})
        if recall_brk_done and recall_state==1:
            history_steps.append({'step':'recall_break','label':f'{brk_min}m Break (after Recall)','state':'done'})
        result={'date':str(day),'budget':budget,'studied':round(studied,1),'remaining':int(remaining),
                'pending':pending,'tasks':[],'off':budget==0,'due_count':len(overdue),
                'overdue':[{'subject':u['subject'],'topic':u['topic'],'due':u['due'],'reason':u['last_reason']} for u in overdue[:6]],
                'pyq_launched':bool(drow['pyq_launched']),'pyq_state':pyq_state,'recall_state':recall_state,
                'pyq_break_done':pyq_brk_done,'break_done':recall_brk_done,
                'pyq_minutes':pyq_min,'recall_minutes':rec_min,'break_minutes':brk_min,
                'covered_roots':covered_cnt,'bookmarks':bookmarks,'completed_steps':history_steps,
                'block':self.block_progress(day),'recovery':False}
        if remaining<5:return result
        last=self.db.execute('SELECT MAX(day) FROM coach_ratings').fetchone()[0]
        result['recovery']=bool(last and (day-date.fromisoformat(last)).days>=7)
        tasks=[];left=int(remaining)
        cur_subj=self.ledger.settings.get('subject','')
        cur_topic=self.ledger.settings.get('topic','')
        # 1 · Timed GateTech PYQs (counts toward daily study; skippable for today).
        if not pyq_state and left>=10:
            pm=min(pyq_min,left)
            bm_note=f' · {bookmarks} bookmarked to revisit' if bookmarks else ''
            tasks.append({'id':'gatetech-pyq','kind':'pyq','step':'pyq','label':'GateTech PYQs','minutes':pm,
                'subject':cur_subj,'topic':cur_topic,'display':f'{pm}m GateTech PYQs','counts_as_study':True,
                'startable':True,'skippable':True,
                'why':f'Timed {pm}m PYQ block on gatetech.in{bm_note}.',
                'steps':'Opens gatetech.in/gate/pyq in Brave. Calm red light when time is up; log difficulty & bookmarks when ready.'})
            left-=pm
        # 2 · 5-min Break after PYQs (only shown if PYQs were not skipped and break not yet taken).
        if pyq_state!=2 and not pyq_brk_done and left>=5:
            tasks.append({'id':'ritual-break-pyq','kind':'break','step':'pyq_break','break_stage':'pyq_break',
                'label':'Break','minutes':brk_min,'subject':'','topic':'','display':f'{brk_min}-min break (after PYQ)',
                'why':'Quick reset after PYQs before switching to closed-book recall.',
                'steps':'Stand up, drink water, no scrolling. Timer only; 0 min added to ledger.',
                'counts_as_study':False,'startable':True,'skippable':True})
        # 3 · Adaptive Recall (10m -> 15m as more topics are covered; skippable; vanishes once done/skipped).
        has_recall = False
        if not recall_state and left>=5:
            picked=self.pick_recall(day,done)
            if picked:
                rsubj,rtopic,rwhy=picked
                minutes=min(rec_min,left)
                task=self.task(rsubj,rtopic,'recall',minutes,rwhy,
                    'Closed-book recall of rules & key steps, then one fresh check. Rate what actually happened.')
                task['counts_as_study']=True;task['startable']=True;task['skippable']=True;task['step']='recall'
                tasks.append(task);left-=minutes;has_recall=True
        # 4 · 5-min Break after Recall (only shown if Recall exists or was completed, and break not yet taken).
        if (has_recall or recall_state==1) and not recall_brk_done and left>=5:
            tasks.append({'id':'ritual-break-recall','kind':'break','step':'recall_break','break_stage':'recall_break',
                'label':'Break','minutes':brk_min,'subject':'','topic':'','display':f'{brk_min}-min break (after Recall)',
                'why':'Five minutes away from notes before starting lectures.',
                'steps':'Stand up, drink water, no scrolling. Timer only; 0 min added to ledger.',
                'counts_as_study':False,'startable':True,'skippable':True})
        # 5 · Lectures take the rest of the daily budget (capped at 120m per block).
        learning=self.next_learning(day,skip=self.skipped_topics(day))
        if learning and left>=10:
            spent=self.snapshot().get(key(learning['subject'],learning['topic']),{}).get('minutes',0)
            if spent>=90:
                learning['why']=f'{spent:.0f} minutes are already logged here; check the unfinished part before more lectures.'
                learning['steps']='Use your paper notes to identify the unfinished part; try fresh questions, then tick Covered only if it is actually complete.'
            learning['minutes']=min(left,120)
            learning['counts_as_study']=True;learning['startable']=True;learning['skippable']=False;learning['step']='learn'
            tasks.append(learning)
        result['tasks']=tasks[:5]
        return result

    def diagnostics(self):
        """Real per-topic rating/accuracy summary without inventing unrecorded values."""
        latest={}
        acc={}
        for subject,topic,r,a,reason,attempted,correct in self.db.execute(
                'SELECT subject,topic,recall,application,reason,attempted,correct FROM coach_ratings ORDER BY id ASC'):
            k=key(subject,topic)
            latest[k]={'recall':r,'application':a,'reason':reason}
            if attempted is not None and correct is not None:
                prev=acc.get(k,[0,0])
                acc[k]=[prev[0]+attempted,prev[1]+correct]
        out={}
        for u in self.units():
            k=key(u['subject'],u['topic'])
            last=latest.get(k,{})
            att,cor=acc.get(k,[0,0])
            due=min(d for d in (u['recall_due'],u['practice_due']) if d) if (u['recall_due'] or u['practice_due']) else None
            out[k]={
                'covered':bool(u['covered']),
                'recall':last.get('recall',-1),
                'application':last.get('application',-1),
                'attempted':att if att else None,
                'correct':cor if att else None,
                'accuracy':round(100*cor/att) if att else None,
                'due':due,
                'reason':u['last_reason'] if u['last_reason']!='none' else '',
            }
        return out

    def snapshot(self):
        if self._snapshot is not None and time.monotonic()-self._snapshot_at<30:return self._snapshot
        state={}
        totals={(s,t):seconds for s,t,seconds in self.db.execute('''SELECT subject,topic,SUM(slices.seconds)
            FROM slices JOIN sessions ON sessions.id=slices.session_id GROUP BY subject,topic''')}
        for u in self.units():
            sec=sum(seconds for (s,t),seconds in totals.items() if s==u['subject'] and (t==u['topic'] or t.startswith(u['topic']+' / ')))
            state[key(u['subject'],u['topic'])]={'covered':bool(u['covered']),'minutes':round(sec/60,1),
                'recall_due':u['recall_due'],'practice_due':u['practice_due']}
        self._snapshot=state;self._snapshot_at=time.monotonic()
        return state

    def export_daily(self,vault,plan=None):
        if not vault:return
        vault=Path(vault);plan=plan or self.plan()
        due_note=f' · **{plan["due_count"]} overdue**' if plan.get('due_count') else ''
        lines=[f'# {plan["date"]}','','**Today** · '+str(plan['budget'])+' min budget'+due_note,'']
        if plan.get('block'):
            blk=plan['block']
            parts=' · '.join(f'{it["subject"]} {it["logged"]}/{it["target"]}h' for it in blk['items'])
            lines+=[f'**Block {blk["id"]}** ({blk["start"]} → {blk["end"]}): {parts}','']
        if plan['off']:lines+=['Rest / unavailable day. No catch-up quota.']
        elif not plan['tasks']:lines+=['No more required tasks. Stop here, or choose a topic yourself.']
        else:
            for index,task in enumerate(plan['tasks'],1):
                if task.get('kind')=='pyq':
                    lines.append(f'{index}. **{task["minutes"]} min · GateTech PYQs** — timed on `gatetech.in/gate/pyq`')
                elif task.get('kind')=='break':
                    lines.append(f'{index}. **{task["minutes"]} min · Break** — countdown on HUD, not study time')
                else:
                    lines.append(f'{index}. **{task["minutes"]} min · {task["label"]}** — {task["subject"]} → {task["topic"]}')
        if plan.get('bookmarks'):
            lines+=['',f'**Bookmarked PYQs on GateTech:** {plan["bookmarks"]} waiting for review']
        if plan['pending']:lines+=['','**Rate the last session in the widget.**']
        lines+=['','Start / Rate / Covered / HUD / available time: use the wallpaper widget. Errors stay in your paper notes.']
        ratings=list(self.db.execute('SELECT subject,topic,activity,recall,application,seconds,difficulty,bookmarked FROM coach_ratings WHERE day=? ORDER BY id',(plan['date'],)))
        if ratings:
            lines+=['','**Logged**']
            for subject,topic,activity,r,a,seconds,diff,bm in ratings:
                if activity=='pyq':
                    dl=DIFFICULTY_LABELS.get(diff,'—')
                    btxt=f' · {bm} bookmarked' if bm else ''
                    lines.append(f'- PYQs ({topic or subject}) · {seconds/60:.0f} min · difficulty {dl}{btxt}')
                else:
                    basics={-1:'not tested',0:'forgot',1:'needed cue',2:'recalled'}[r]
                    solving={-1:'not tried',0:'stuck',1:'hints',2:'independent',3:'easy'}[a]
                    lines.append(f'- {topic or subject} · {seconds/60:.0f} tracked min · basics {basics}; solving {solving}')
        text='\n'.join(lines)+'\n'
        write_changed(vault/'Daily'/f'{plan["date"]}.md',text)
        write_changed(vault/'Dashboard.md',text.replace('# '+plan['date'],'# Today · '+plan['date'],1))

    def export_progress(self,vault):
        if not vault:return
        lines=['# Syllabus · live snapshot','','Tick **Covered** in the widget or use its **Syllabus** menu. Times and ratings are real — blank means unrated.','',
               '| Subject | Part | Covered | Minutes | Recall | Solving | Accuracy | Next due | Obstacle |','|---|---|---|---:|---|---|---:|---|---|']
        snapshot=self.snapshot()
        diag=self.diagnostics()
        for subject in self.ledger.settings.get('subjects',[]):
            if subject=='Mixed PYQs / Mock Test':continue
            for topic in self.ledger.settings.get('topics',{}).get(subject,[]):
                info=snapshot.get(key(subject,topic))
                d=diag.get(key(subject,topic),{})
                if info:
                    rec=RECALL_LABELS.get(d.get('recall',-1),'—')
                    sol=SOLVE_LABELS.get(d.get('application',-1),'—')
                    acc=f'{d["accuracy"]}% ({d["correct"]}/{d["attempted"]})' if d.get('accuracy') is not None else '—'
                    due=d.get('due') or '—'
                    obs=REASONS.get(d.get('reason',''),'') if d.get('reason') else '—'
                    lines.append(f'| {subject} | {topic} | {"✓" if info["covered"] else "□"} | {info["minutes"]:.0f} | {rec} | {sol} | {acc} | {due} | {obs} |')
        known={(subject,topic) for subject in self.ledger.settings.get('subjects',[])
               for topic in self.ledger.settings.get('topics',{}).get(subject,[])}
        extra=self.db.execute('''SELECT s.subject,s.topic,SUM(l.seconds) FROM slices l JOIN sessions s ON s.id=l.session_id
            GROUP BY s.subject,s.topic HAVING SUM(l.seconds)>0''').fetchall()
        rows=[(subject,topic or 'General / unspecified',seconds) for subject,topic,seconds in extra
              if (subject,topic) not in known]
        if rows:
            lines+=['','## Unassigned time','','Logged without a configured part. Kept visible; not invented into a topic.','',
                    '| Subject | Part | Tracked minutes |','|---|---|---|']
            for subject,topic,seconds in sorted(rows,key=lambda r:-r[2]):
                lines.append(f'| {subject} | {topic} | {seconds/60:.0f} |')
        write_changed(Path(vault)/'Progress.md','\n'.join(lines)+'\n')
