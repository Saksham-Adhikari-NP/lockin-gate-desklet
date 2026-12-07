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

KINDS={'pyq_launch':'GateTech PYQs','learn':'Learn','recall':'Recall basics','break':'Break','practice':'PYQ practice','topic_test':'Topic test','subject_test':'Subject test'}
RECALL_LABELS={-1:'—',0:'Forgot',1:'Cue',2:'Recalled'}
SOLVE_LABELS={-1:'—',0:'Stuck',1:'Hints',2:'Alone',3:'Easy'}
CAP_MINUTES=240
PYQ_MINUTES=60
RECALL_MINUTES=15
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
        if self.meta('introduced_after_session') is None:
            current=self.db.execute('SELECT COALESCE(MAX(id),0) FROM sessions').fetchone()[0]
            self.set_meta('introduced_after_session',current)
        self.calendar=json.loads((ROOT/'coach_calendar.json').read_text()) if (ROOT/'coach_calendar.json').exists() else []
        self._snapshot=None;self._snapshot_at=0
        self._route_key=None;self._route_totals={}
        self.sync_catalog()

    def meta(self,name,default=None):
        row=self.db.execute('SELECT value FROM coach_meta WHERE key=?',(name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self,name,value):
        with self.db:self.db.execute('INSERT OR REPLACE INTO coach_meta VALUES (?,?)',(name,json.dumps(value)))

    def sync_catalog(self):
        with self.db:
            for subject,topics in self.ledger.settings.get('topics',{}).items():
                if subject=='Mixed PYQs / Mock Test':continue
                for topic in topics:
                    if topic.startswith('Whole subject /'):continue
                    self.db.execute('INSERT OR IGNORE INTO coach_units(subject,topic) VALUES (?,?)',(subject,topic))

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

    def pyq_launched(self,day=None):
        day=str(day or self.ledger.now().date())
        row=self.db.execute('SELECT pyq_launched FROM coach_days WHERE day=?',(day,)).fetchone()
        return bool(row and row[0])

    def mark_pyq_launched(self,day=None,value=True):
        day=str(day or self.ledger.now().date())
        with self.db:
            self.db.execute('''INSERT INTO coach_days(day,budget,closed,pyq_launched) VALUES (?,NULL,0,?)
                ON CONFLICT(day) DO UPDATE SET pyq_launched=excluded.pyq_launched''',(day,int(bool(value))))

    def break_done(self,day=None):
        day=str(day or self.ledger.now().date())
        row=self.db.execute('SELECT break_done FROM coach_days WHERE day=?',(day,)).fetchone()
        return bool(row and row[0])

    def mark_break_done(self,day=None,value=True):
        day=str(day or self.ledger.now().date())
        with self.db:
            self.db.execute('''INSERT INTO coach_days(day,budget,closed,break_done) VALUES (?,NULL,0,?)
                ON CONFLICT(day) DO UPDATE SET break_done=excluded.break_done''',(day,int(bool(value))))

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
        rows=[r for r in rows if r[0]!=self.ledger.active and r[2]]
        if not rows:return None
        _,subject,topic,activity,_=rows[0]
        group=[r for r in rows if r[1:4]==(subject,topic,activity)]
        return {'subject':subject,'topic':topic,'activity':activity,'sessions':[r[0] for r in group],
                'seconds':sum(r[4] for r in group)}

    def rate(self,subject,topic,recall,application,reason='none',covered=None,attempted=None,correct=None,
             session_ids=None,activity='study',day=None,source='user'):
        if not topic:raise ValueError('Choose a topic.')
        if recall not in (-1,0,1,2) or application not in (-1,0,1,2,3):raise ValueError('Rate basics and solving.')
        if reason not in REASONS:raise ValueError('Choose the main obstacle.')
        if reason=='memory':recall=0
        if (attempted is None)!=(correct is None):raise ValueError('Enter both counts, or leave both blank.')
        if attempted is not None and (attempted<1 or correct<0 or correct>attempted):raise ValueError('Correct must be between zero and attempted.')
        if attempted is not None and application<0:raise ValueError('Rate solving if you entered a question count.')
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
        if not self.unit(subject,topic):
            with self.db:self.db.execute('INSERT INTO coach_units(subject,topic) VALUES (?,?)',(subject,topic))
        if covered is not None:self.cover(subject,topic,covered,day)
        u=self.unit(subject,topic)
        # A low independently-correct score can only lower a subjective solving grade.
        if attempted is not None:
            ratio=correct/attempted
            application=min(application,0 if ratio<.5 else 1 if ratio<.8 else 2 if ratio<.95 else 3) if application>=0 else application
        with self.db:
            cur=self.db.execute('''INSERT INTO coach_ratings(created,day,subject,topic,activity,recall,application,reason,attempted,correct,seconds,source)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',(self.ledger.now().isoformat(),str(day),subject,topic,activity,recall,application,reason,attempted,correct,seconds,source))
            rid=cur.lastrowid
            for sid in session_ids:self.db.execute('INSERT INTO coach_rating_sessions VALUES (?,?)',(sid,rid))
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
                topic_hours=active.get('topic_hours',{}).get(subject,{})
                if topic_hours:
                    for topic,target in topic_hours.items():
                        if topic not in self.roots(subject) or self.covered(subject,topic) or (subject,topic) in skip:continue
                        logged=sum(v for (s,t),v in totals.items() if s==subject and (t==topic or t.startswith(topic+' / ')))
                        candidates.append((logged/target,order,subject,topic))
                else:
                    topic=next((t for t in self.roots(subject) if not self.covered(subject,t) and (subject,t) not in skip),None)
                    if topic:
                        logged=sum(v for (s,t),v in totals.items() if s==subject)
                        candidates.append((logged/hours,order,subject,topic))
            if candidates:
                _,_,subject,topic=min(candidates)
                return self.task(subject,topic,'learn',15 if subject=='General Aptitude' else 40,
                    'An unfinished part in this block; actual logged time balances the lanes.',
                    'Continue the next lesson/example in your paper notes; finish with 2–3 fresh questions.')
        if not focus and day<date(2026,11,20):focus=['Discrete Mathematics']
        future=[subject for stage in self.calendar if stage['end']>=str(day) for subject in stage['subjects']]
        subjects=list(dict.fromkeys(focus+[configured]+future+list(self.ledger.settings.get('subjects',[]))))
        for subject in subjects:
            if subject=='Mixed PYQs / Mock Test':continue
            for topic in self.roots(subject):
                if not self.covered(subject,topic) and (subject,topic) not in skip:
                    return self.task(subject,topic,'learn',40,'Next unfinished part in the current subject order.',
                        'Continue the next lesson/example in your paper notes; finish with 2–3 fresh questions.')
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
            items.append({'subject':subject,'logged':round(totals.get(subject,0.0),1),'target':target})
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
        """Daily ritual: GateTech PYQs launch (untracked) -> 15m Recall -> 5m Break (timer, not study) -> Lectures."""
        day=day or self.ledger.now().date();self.sync_catalog()
        budget=self.budget(day)
        studied=self.ledger.total(day)/60
        remaining=max(0,min(CAP_MINUTES-studied,budget-studied))
        pending=self.pending(day)
        overdue=self.overdue_units(day)
        pyq_done=self.pyq_launched(day)
        brk_done=self.break_done(day)
        result={'date':str(day),'budget':budget,'studied':round(studied,1),'remaining':int(remaining),
                'pending':pending,'tasks':[],'off':budget==0,'due_count':len(overdue),
                'overdue':[{'subject':u['subject'],'topic':u['topic'],'due':u['due'],'reason':u['last_reason']} for u in overdue[:6]],
                'pyq_launched':pyq_done,'break_done':brk_done,'block':self.block_progress(day),'recovery':False}
        if remaining<10:return result
        done={(s,t,a) for s,t,a in self.db.execute('SELECT subject,topic,activity FROM coach_ratings WHERE day=?',(str(day),))}
        last=self.db.execute('SELECT MAX(day) FROM coach_ratings').fetchone()[0]
        result['recovery']=bool(last and (day-date.fromisoformat(last)).days>=7)
        tasks=[];left=int(remaining)
        # 0 · Start of day: launch gatetech.in/gate/pyq (tracked on GateTech, 0 min in widget ledger).
        if not pyq_done:
            tasks.append({'id':'gatetech-pyq','kind':'pyq_launch','label':'GateTech PYQs','minutes':0,
                'subject':'','topic':'','display':'Open gatetech.in PYQs','counts_as_study':False,'startable':True,
                'why':'PYQs are tracked on gatetech.in; widget timer stays off for PYQs.',
                'steps':'Opens gatetech.in/gate/pyq in Brave. Come back here for Recall → 5m Break → Lectures.'})
        # 1 · Always start timed widget work with 15-min Recall (yesterday's subject or global overdue debt).
        recall_done_today=any(a=='recall' for _,_,a in done)
        if left>=10 and not recall_done_today:
            picked=self.pick_recall(day,done)
            if picked:
                rsubj,rtopic,rwhy=picked
                minutes=min(RECALL_MINUTES,left)
                task=self.task(rsubj,rtopic,'recall',minutes,rwhy,
                    'Closed-book recall of rules & key steps, then one fresh check. Rate what actually happened.')
                task['counts_as_study']=True;task['startable']=True
                tasks.append(task);left-=minutes
        # 2 · Real 5-minute break countdown (never counted in study ledger).
        if not brk_done and left>=10:
            tasks.append({'id':'ritual-break','kind':'break','label':'Break','minutes':BREAK_MINUTES,
                'subject':'','topic':'','display':'5-min break · timer only',
                'why':'Five minutes away from notes before starting lectures.',
                'steps':'Stand up, drink water, no scrolling. Countdown runs on HUD; 0 min added to ledger.',
                'counts_as_study':False,'startable':True})
        # 3 · Lectures take the rest of the daily budget (capped at 120m per block).
        learning=self.next_learning(day,skip=self.skipped_topics(day))
        if learning and left>=10:
            spent=self.snapshot().get(key(learning['subject'],learning['topic']),{}).get('minutes',0)
            if spent>=90:
                learning['why']=f'{spent:.0f} minutes are already logged here; check the unfinished part before more lectures.'
                learning['steps']='Use your paper notes to identify the unfinished part; try fresh questions, then tick Covered only if it is actually complete.'
            learning['minutes']=min(left,120)
            learning['counts_as_study']=True;learning['startable']=True
            tasks.append(learning)
        result['tasks']=tasks[:4]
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
                if task.get('kind')=='pyq_launch':
                    lines.append(f'{index}. **GateTech PYQs** — open `gatetech.in/gate/pyq` (tracked on GateTech, not timed here)')
                elif task.get('kind')=='break':
                    lines.append(f'{index}. **{task["minutes"]} min · Break** — countdown on HUD, not study time')
                else:
                    lines.append(f'{index}. **{task["minutes"]} min · {task["label"]}** — {task["subject"]} → {task["topic"]}')
        if plan['pending']:lines+=['','**Rate the last session in the widget.**']
        lines+=['','Start / Rate / Covered / HUD / available time: use the wallpaper widget. Errors stay in your paper notes.']
        ratings=list(self.db.execute('SELECT subject,topic,activity,recall,application,seconds FROM coach_ratings WHERE day=? ORDER BY id',(plan['date'],)))
        if ratings:
            lines+=['','**Logged**']
            for subject,topic,activity,r,a,seconds in ratings:
                basics={-1:'not tested',0:'forgot',1:'needed cue',2:'recalled'}[r]
                solving={-1:'not tried',0:'stuck',1:'hints',2:'independent',3:'easy'}[a]
                lines.append(f'- {topic} · {seconds/60:.0f} tracked min · basics {basics}; solving {solving}')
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
