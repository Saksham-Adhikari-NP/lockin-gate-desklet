"""Short native controls. Nothing here asks the user to transcribe paper errors."""
import math
import gi
gi.require_version('Gtk','3.0')
from gi.repository import Gtk, Gdk, GLib
from study_coach import KINDS, REASONS, RECALL_LABELS, SOLVE_LABELS, DIFFICULTY_LABELS
from study_sync import build_payload, generate_room_code, make_member_id, is_live, format_seen

SAVE_AND_BREAK = 42
SAVE_AND_NEXT = 43


def label(text, size=None):
    widget = Gtk.Label(label=text, xalign=0)
    widget.set_line_wrap(True)
    widget.set_max_width_chars(72)
    return widget


def chips(box, title, choices):
    box.pack_start(label(title), False, False, 0)
    row = Gtk.Box(spacing=7)
    sentinel = Gtk.RadioButton()
    sentinel.set_active(True)
    buttons = []
    for value, text in choices:
        button = Gtk.RadioButton.new_with_label_from_widget(sentinel, text)
        row.pack_start(button, False, False, 0)
        buttons.append((value, button))
    box.pack_start(row, False, False, 0)
    return lambda: next((value for value, button in buttons if button.get_active()), None)


def rate_session(host, force=False):
    if host.running:
        host.pause('Saved. Rate the session when ready.')
    pending = host.coach.pending()
    subject = pending['subject'] if pending else host.cfg['subject']
    topic = pending['topic'] if pending else host.cfg.get('topic', '')
    activity = pending['activity'] if pending else 'study'
    is_pyq = (activity == 'pyq')
    is_recall = (activity == 'recall')
    if not is_pyq and not topic:
        host.set_message('Choose a subtopic before rating.')
        return
    if force and not pending:
        host.set_message('Session was under 30 seconds — nothing to rate.')
        return
    if is_pyq:
        _rate_pyq_dialog(host, pending, subject, topic, force=force)
        return

    brk_min = host.coach.break_minutes()
    offer_break = (is_recall and not host.coach.break_done(stage='recall_break'))
    dlg = Gtk.Dialog(title='Rate this session · required' if force else 'How did it go? · 10-second check', modal=True)
    dlg.set_default_size(580, 495)
    dlg.set_keep_above(True)
    if force:
        # Stopping is a checkpoint, not an exit: the dialog cannot be dismissed without a rating.
        dlg.add_button('Save & Pause', Gtk.ResponseType.OK)
        if offer_break:
            dlg.add_button(f'Save & {brk_min}m Break', SAVE_AND_BREAK)
            dlg.add_button('Save & Lectures ⏭', SAVE_AND_NEXT)
        else:
            dlg.add_button(f'Save & {brk_min}m Break', SAVE_AND_BREAK)
        dlg.connect('delete-event', lambda *_: True)
    else:
        dlg.add_buttons('Later', Gtk.ResponseType.CANCEL, 'Save rating', Gtk.ResponseType.OK)
        if offer_break:
            dlg.add_button(f'Save & {brk_min}m Break', SAVE_AND_BREAK)
            dlg.add_button('Save & Lectures ⏭', SAVE_AND_NEXT)
    box = dlg.get_content_area()
    box.set_border_width(18)
    box.set_spacing(10)
    if force:
        box.pack_start(label('Session saved. Quick rating to pick today’s next block.'), False, False, 0)
    box.pack_start(label(subject + ' → ' + topic), False, False, 0)
    minutes = pending['seconds'] / 60 if pending else 0
    box.pack_start(label(f'{minutes:.1f} tracked minutes · ' + KINDS.get(activity, 'Study')), False, False, 0)
    recall = chips(box, 'Basics / formulas — tested without looking?',
                   [(-1, 'Not tested'), (0, 'Forgot'), (1, 'Needed cue'), (2, 'Recalled')])
    application = chips(box, 'Questions / transfer — solved independently?',
                        [(-1, 'Not tried'), (0, 'Stuck'), (1, 'With hints'), (2, 'Alone'), (3, 'Easy')])
    row = Gtk.Box(spacing=12)
    row.pack_start(label('Main obstacle'), False, False, 0)
    reason = Gtk.ComboBoxText()
    for key, text in REASONS.items():
        reason.append(key, text)
    reason.set_active_id('none')
    row.pack_start(reason, True, True, 0)
    box.pack_start(row, False, False, 0)
    covered = Gtk.CheckButton(label='✓ I have covered this topic')
    covered.set_active(host.coach.covered(subject, topic))
    box.pack_start(covered, False, False, 0)

    q_frame = Gtk.Frame(label='Questions solved (enter 0 / 0 if pure lecture with no questions)')
    q_box = Gtk.Box(spacing=10)
    q_box.set_border_width(8)
    attempted = Gtk.Entry()
    attempted.set_placeholder_text('Attempted (e.g. 10)')
    attempted.set_width_chars(14)
    correct = Gtk.Entry()
    correct.set_placeholder_text('Correct unaided (e.g. 7)')
    correct.set_width_chars(16)
    acc_preview = label('')
    def update_acc(*_):
        try:
            a_v = int(attempted.get_text().strip())
            c_v = int(correct.get_text().strip())
            if a_v > 0 and 0 <= c_v <= a_v:
                acc_preview.set_text(f'→ {round(100 * c_v / a_v)}%')
            elif a_v == 0 and c_v == 0:
                acc_preview.set_text('→ no questions')
            else:
                acc_preview.set_text('')
        except ValueError:
            acc_preview.set_text('')
    attempted.connect('changed', update_acc)
    correct.connect('changed', update_acc)
    q_box.pack_start(label('Attempted:'), False, False, 0)
    q_box.pack_start(attempted, False, False, 0)
    q_box.pack_start(label('Correct unaided:'), False, False, 0)
    q_box.pack_start(correct, False, False, 0)
    q_box.pack_start(acc_preview, True, True, 0)
    q_frame.add(q_box)
    box.pack_start(q_frame, False, False, 0)

    box.pack_start(label('Keep mistakes in your physical notes. No writing required here.'), False, False, 0)
    error = label('')
    box.pack_start(error, False, False, 0)
    dlg.show_all()
    dlg.present()
    after_action = None
    while True:
        resp = dlg.run()
        if resp not in (Gtk.ResponseType.OK, SAVE_AND_BREAK, SAVE_AND_NEXT):
            break
        try:
            r, a = recall(), application()
            if r is None or a is None:
                raise ValueError('Tap one answer in each of the two rows.')
            raw_at = attempted.get_text().strip()
            raw_co = correct.get_text().strip()
            if not raw_at or not raw_co:
                raise ValueError('Enter both Questions Attempted and Correct Unaided (enter 0 and 0 only if Not tried).')
            at_val, co_val = int(raw_at), int(raw_co)
            if at_val < 0 or co_val < 0 or co_val > at_val:
                raise ValueError('Correct must be between 0 and Attempted.')
            if a >= 0 and at_val < 1:
                raise ValueError('Enter at least 1 attempted question when rating solving.')
            if a < 0 and at_val > 0:
                raise ValueError('Rate solving (Stuck / Hints / Alone / Easy) since you attempted questions.')
            at = at_val if at_val > 0 else None
            co = co_val if at_val > 0 else None
            why = reason.get_active_id()
            if why == 'none' and r == 0:
                why = 'memory'
            if why == 'none' and a in (0, 1) and r != 0:
                raise ValueError('Choose what got in the way: applying, new pattern, careless or time.')
            host.coach.rate(subject, topic, r, a, why, covered.get_active(), at, co,
                            pending['sessions'] if pending else [], activity=activity)
            host.set_message('Rating saved. Next task updated.')
            if hasattr(host, 'trigger_sync'):
                host.trigger_sync(force=True)
            after_action = resp
            break
        except ValueError as exc:
            error.set_text(str(exc))
    dlg.destroy()
    if after_action == SAVE_AND_BREAK and hasattr(host, 'start_break'):
        host.start_break(brk_min, stage='recall_break')
    elif after_action == SAVE_AND_NEXT:
        host.coach.mark_break_done(stage='recall_break')
        host.render_frame()
        if hasattr(host, 'coach_next'):
            host.coach_next()
    else:
        host.render_frame()


def _rate_pyq_dialog(host, pending, subject, topic, force=False):
    """Fast 10-second post-PYQ check-in: difficulty, solving, question count, and GateTech bookmark count."""
    brk_min = host.coach.break_minutes()
    dlg = Gtk.Dialog(title='PYQ Check-in · required' if force else 'Log PYQ Session', modal=True)
    dlg.set_default_size(580, 470)
    dlg.set_keep_above(True)
    if force:
        dlg.add_button('Save & Pause', Gtk.ResponseType.OK)
        dlg.add_button(f'Save & {brk_min}m Break', SAVE_AND_BREAK)
        dlg.add_button('Save & Next Task ⏭', SAVE_AND_NEXT)
        dlg.connect('delete-event', lambda *_: True)
    else:
        dlg.add_buttons('Later', Gtk.ResponseType.CANCEL, 'Save & Pause', Gtk.ResponseType.OK)
        dlg.add_button(f'Save & {brk_min}m Break', SAVE_AND_BREAK)
        dlg.add_button('Save & Next Task ⏭', SAVE_AND_NEXT)

    box = dlg.get_content_area()
    box.set_border_width(18)
    box.set_spacing(10)
    minutes = pending['seconds'] / 60 if pending else 0
    where = f'{subject} → {topic}' if topic else (subject or 'GateTech PYQs')
    box.pack_start(label(f'GateTech PYQs · {minutes:.1f} tracked minutes · {where}'), False, False, 0)

    difficulty = chips(box, 'How difficult were the PYQs?',
                       [('easy', 'Easy'), ('medium', 'Medium'), ('hard', 'Hard'), ('mixed', 'Mixed')])
    solving = chips(box, 'How did you handle them?',
                    [(0, 'Stuck'), (1, 'With hints'), (2, 'Alone'), (3, 'Easy')])

    q_frame = Gtk.Frame(label='Questions solved (optional — leave blank or 0 / 0 if not counted)')
    q_box = Gtk.Box(spacing=10)
    q_box.set_border_width(8)
    attempted = Gtk.Entry()
    attempted.set_placeholder_text('Attempted (e.g. 12)')
    attempted.set_width_chars(14)
    correct = Gtk.Entry()
    correct.set_placeholder_text('Solved unaided (e.g. 9)')
    correct.set_width_chars(16)
    acc_preview = label('')
    def update_acc(*_):
        try:
            a_v = int(attempted.get_text().strip())
            c_v = int(correct.get_text().strip())
            if a_v > 0 and 0 <= c_v <= a_v:
                acc_preview.set_text(f'→ {round(100 * c_v / a_v)}%')
            else:
                acc_preview.set_text('')
        except ValueError:
            acc_preview.set_text('')
    attempted.connect('changed', update_acc)
    correct.connect('changed', update_acc)
    q_box.pack_start(label('Attempted:'), False, False, 0)
    q_box.pack_start(attempted, False, False, 0)
    q_box.pack_start(label('Solved unaided:'), False, False, 0)
    q_box.pack_start(correct, False, False, 0)
    q_box.pack_start(acc_preview, True, True, 0)
    q_frame.add(q_box)
    box.pack_start(q_frame, False, False, 0)

    bm_frame = Gtk.Frame(label='Bookmarked PYQs on GateTech (challenging / interesting to revisit)')
    bm_box = Gtk.Box(spacing=8)
    bm_box.set_border_width(8)
    bm_spin = Gtk.SpinButton.new_with_range(0, 50, 1)
    bm_spin.set_value(0)
    bm_box.pack_start(label('Bookmarked count:'), False, False, 0)
    bm_box.pack_start(bm_spin, False, False, 0)
    for preset in (0, 1, 2, 3, 5):
        pb = Gtk.Button(label=str(preset))
        pb.connect('clicked', lambda _, v=preset: bm_spin.set_value(v))
        bm_box.pack_start(pb, False, False, 0)
    existing_bm = host.coach.pending_bookmarks()
    if existing_bm:
        bm_box.pack_start(label(f'({existing_bm} already queued)'), True, True, 0)
    bm_frame.add(bm_box)
    box.pack_start(bm_frame, False, False, 0)

    row = Gtk.Box(spacing=12)
    row.pack_start(label('Main blocker (optional)'), False, False, 0)
    reason = Gtk.ComboBoxText()
    for key, text in REASONS.items():
        reason.append(key, text)
    reason.set_active_id('none')
    row.pack_start(reason, True, True, 0)
    box.pack_start(row, False, False, 0)

    error = label('')
    box.pack_start(error, False, False, 0)
    dlg.show_all()
    dlg.present()
    after_action = None
    while True:
        resp = dlg.run()
        if resp not in (Gtk.ResponseType.OK, SAVE_AND_BREAK, SAVE_AND_NEXT):
            break
        try:
            diff_val = difficulty()
            sol_val = solving()
            if not diff_val or sol_val is None:
                raise ValueError('Pick both PYQ difficulty and how solving went.')
            raw_at = attempted.get_text().strip()
            raw_co = correct.get_text().strip()
            at, co = None, None
            if raw_at or raw_co:
                if not raw_at or not raw_co:
                    raise ValueError('Enter both Attempted and Solved, or leave both blank.')
                at_val, co_val = int(raw_at), int(raw_co)
                if at_val < 0 or co_val < 0 or co_val > at_val:
                    raise ValueError('Solved must be between 0 and Attempted.')
                if at_val > 0:
                    at, co = at_val, co_val
            bm_count = bm_spin.get_value_as_int()
            why = reason.get_active_id() or 'none'
            host.coach.rate(
                subject, topic, -1, sol_val, why, None, at, co,
                pending['sessions'] if pending else [], activity='pyq',
                difficulty=diff_val, bookmarked=bm_count
            )
            bm_msg = f' · +{bm_count} bookmarked' if bm_count else ''
            host.set_message(f'PYQ logged ({DIFFICULTY_LABELS.get(diff_val, diff_val)}{bm_msg}).')
            if hasattr(host, 'trigger_sync'):
                host.trigger_sync(force=True)
            after_action = resp
            break
        except ValueError as exc:
            error.set_text(str(exc))
    dlg.destroy()
    if after_action == SAVE_AND_BREAK and hasattr(host, 'start_break'):
        host.start_break(brk_min, stage='pyq_break')
    elif after_action == SAVE_AND_NEXT:
        host.coach.mark_break_done(stage='pyq_break')
        host.render_frame()
        if hasattr(host, 'coach_next'):
            host.coach_next()
    else:
        host.render_frame()


def show_plan(host):
    while True:
        plan = host.coach.plan()
        pyq_m = plan.get('pyq_minutes', 40)
        rec_m = plan.get('recall_minutes', 10)
        brk_m = plan.get('break_minutes', 5)
        cov_n = plan.get('covered_roots', 0)
        dlg = Gtk.Dialog(title=f'Today · {pyq_m}m PYQ → {brk_m}m Break → {rec_m}m Recall → {brk_m}m Break → Lectures', modal=True)
        dlg.set_default_size(620, 650)
        dlg.set_keep_above(True)
        dlg.add_buttons('Syllabus & Stats', 110, 'Close', Gtk.ResponseType.CLOSE)
        box = dlg.get_content_area()
        box.set_border_width(16)
        box.set_spacing(10)

        due_txt = f' · {plan["due_count"]} overdue' if plan.get('due_count') else ''
        box.pack_start(label(
            f'{plan["remaining"]} min left today · {plan["studied"]:.0f} min tracked{due_txt}\n'
            f'Recall auto-scales 10m → 15m as you cover more topics (currently {rec_m}m · {cov_n} root topics covered).'
        ), False, False, 0)

        if plan.get('bookmarks'):
            bm_frame = Gtk.Frame(label='Bookmarked PYQs on GateTech')
            bm_row = Gtk.Box(spacing=8)
            bm_row.set_border_width(8)
            bm_row.pack_start(label(f'{plan["bookmarks"]} challenging/interesting PYQ(s) waiting for revisit'), True, True, 0)
            b_open_bm = Gtk.Button(label='Open GateTech ↗')
            b_open_bm.connect('clicked', lambda *_: dlg.response(120))
            b_rev1 = Gtk.Button(label='Reviewed -1')
            b_rev1.connect('clicked', lambda *_: (host.coach.clear_bookmarks(1), dlg.response(90)))
            b_clr = Gtk.Button(label='Clear all')
            b_clr.connect('clicked', lambda *_: (host.coach.clear_bookmarks(None), dlg.response(90)))
            bm_row.pack_start(b_open_bm, False, False, 0)
            bm_row.pack_start(b_rev1, False, False, 0)
            bm_row.pack_start(b_clr, False, False, 0)
            bm_frame.add(bm_row)
            box.pack_start(bm_frame, False, False, 0)

        if plan.get('block'):
            blk = plan['block']
            def fmt_blk(it):
                dl = ''
                if it.get('deadline'):
                    d_left = it.get('days_left', 0)
                    dl = f' [due {it["deadline"][5:]} · {d_left}d]'
                return f'{it["subject"]}: {it["logged"]}/{it["target"]}h{dl}'
            parts = '  ·  '.join(fmt_blk(it) for it in blk['items'])
            bframe = Gtk.Frame(label=f'Block {blk["id"]} ({blk["start"]} → {blk["end"]}) · synced with Obsidian Schedule.md')
            bl = label(parts)
            bl.set_margin_start(10)
            bl.set_margin_end(10)
            bl.set_margin_top(6)
            bl.set_margin_bottom(6)
            bframe.add(bl)
            box.pack_start(bframe, False, False, 0)

        row = Gtk.Box(spacing=6)
        row.pack_start(label('I have'), False, False, 0)
        for minutes in (15, 30, 60, 120):
            button = Gtk.Button(label=f'{minutes} min')
            def budget(_, m=minutes):
                host.coach.set_budget(math.ceil(host.ledger.total() / 60) + m)
                dlg.response(90)
            button.connect('clicked', budget)
            row.pack_start(button, True, True, 0)
        off = Gtk.Button(label='Off')
        off.connect('clicked', lambda *_: (host.coach.set_budget(0), dlg.response(90)))
        row.pack_start(off, True, True, 0)
        box.pack_start(row, False, False, 0)

        presets = Gtk.Box(spacing=8)
        for text, budget_value in [('Normal · 3 h', 180), ('Max · 4 h', 240)]:
            button = Gtk.Button(label=text)
            button.connect('clicked', lambda _, value=budget_value: (host.coach.set_budget(value), dlg.response(90)))
            presets.pack_start(button, True, True, 0)
        pyq_btn = Gtk.Button(label='Open gatetech.in PYQs ↗')
        pyq_btn.connect('clicked', lambda *_: dlg.response(120))
        presets.pack_start(pyq_btn, True, True, 0)
        box.pack_start(presets, False, False, 0)

        if plan['pending']:
            button = Gtk.Button(label='Log / rate last session')
            button.connect('clicked', lambda *_: dlg.response(100))
            box.pack_start(button, False, False, 0)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        inner_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scroll.add(inner_list)
        box.pack_start(scroll, True, True, 0)

        if plan['off']:
            inner_list.pack_start(label('Unavailable / rest day. Nothing to make up tomorrow.'), False, False, 0)
        elif not plan['tasks']:
            inner_list.pack_start(label('No more required tasks. You can stop here.'), False, False, 0)

        for index, task in enumerate(plan['tasks']):
            kind = task.get('kind')
            if kind == 'pyq':
                header = f'{index+1}. {task["minutes"]} min · GateTech PYQs (timed · counts toward today)'
            elif kind == 'break':
                header = f'{index+1}. {task["minutes"]} min · {task.get("display") or "Break"} (not counted)'
            else:
                header = f'{index+1}. {task["minutes"]} min · {task["label"]}'
            frame = Gtk.Frame(label=header)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            inner.set_border_width(10)
            if kind == 'pyq':
                inner.pack_start(label(task['why']), False, False, 0)
                inner.pack_start(label(task['steps']), False, False, 0)
                btns = Gtk.Box(spacing=8)
                b_start = Gtk.Button(label=f'Start {task["minutes"]}m PYQ (opens GateTech)')
                b_start.connect('clicked', lambda _, i=index: dlg.response(200 + i))
                b_skip = Gtk.Button(label='Skip PYQ today')
                b_skip.connect('clicked', lambda *_: (host.coach.mark_pyq_done(skipped=True), dlg.response(90)))
                btns.pack_start(b_start, True, True, 0)
                btns.pack_start(b_skip, False, False, 0)
                inner.pack_start(btns, False, False, 0)
            elif kind == 'break':
                stage = task.get('break_stage', 'recall_break')
                inner.pack_start(label(task['steps']), False, False, 0)
                btns = Gtk.Box(spacing=8)
                b_start = Gtk.Button(label=f'Start {task["minutes"]}-min Break')
                b_start.connect('clicked', lambda _, i=index: dlg.response(200 + i))
                b_skip = Gtk.Button(label='Skip break')
                b_skip.connect('clicked', lambda _, st=stage: (host.coach.mark_break_done(stage=st), dlg.response(90)))
                btns.pack_start(b_start, True, True, 0)
                btns.pack_start(b_skip, False, False, 0)
                inner.pack_start(btns, False, False, 0)
            else:
                inner.pack_start(label(task['subject'] + ' → ' + task['topic']), False, False, 0)
                inner.pack_start(label(task['why']), False, False, 0)
                inner.pack_start(label(task['steps']), False, False, 0)
                btns = Gtk.Box(spacing=8)
                b_start = Gtk.Button(label='Start this task')
                b_start.connect('clicked', lambda _, i=index: dlg.response(200 + i))
                btns.pack_start(b_start, True, True, 0)
                if kind == 'recall':
                    b_skip = Gtk.Button(label='Skip Recall today')
                    b_skip.connect('clicked', lambda *_: (host.coach.mark_recall_done(skipped=True), dlg.response(90)))
                    btns.pack_start(b_skip, False, False, 0)
                elif kind == 'learn':
                    b_skip = Gtk.Button(label='Skip topic today')
                    b_skip.connect('clicked', lambda _, s=task['subject'], t=task['topic']: (
                        host.coach.skip_learn_topic(s, t), dlg.response(90)))
                    btns.pack_start(b_skip, False, False, 0)
                inner.pack_start(btns, False, False, 0)
            frame.add(inner)
            inner_list.pack_start(frame, False, False, 0)

        completed = plan.get('completed_steps') or []
        if completed:
            cexp = Gtk.Expander(label=f'Completed / skipped today ({len(completed)}) — restore any step here')
            cbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            cbox.set_border_width(8)
            for item in completed:
                crow = Gtk.Box(spacing=8)
                badge = '✓ Done' if item['state'] == 'done' else '⏭ Skipped'
                crow.pack_start(label(f'{badge} · {item["label"]}'), True, True, 0)
                rb = Gtk.Button(label='Restore')
                rb.connect('clicked', lambda _, st=item['step']: (host.coach.restore_step(st), dlg.response(90)))
                crow.pack_start(rb, False, False, 0)
                cbox.pack_start(crow, False, False, 0)
            cexp.add(cbox)
            inner_list.pack_start(cexp, False, False, 0)

        overdue = plan.get('overdue') or []
        if overdue:
            exp = Gtk.Expander(label=f'Overdue spaced reviews ({plan["due_count"]}) — click to recall any')
            obox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            obox.set_border_width(8)
            for idx, item in enumerate(overdue):
                orow = Gtk.Box(spacing=8)
                obs = f' · {REASONS.get(item["reason"], "")}' if item.get('reason') and item['reason'] != 'none' else ''
                orow.pack_start(label(f'{item["subject"]} → {item["topic"]} (due {item["due"]}{obs})'), True, True, 0)
                rb = Gtk.Button(label=f'{rec_m}m Recall')
                rb.connect('clicked', lambda _, i=idx: dlg.response(300 + i))
                orow.pack_start(rb, False, False, 0)
                obox.pack_start(orow, False, False, 0)
            exp.add(obox)
            inner_list.pack_start(exp, False, False, 0)

        box.pack_start(label('Completed & skipped steps stay hidden from the main card; restore them here anytime.'), False, False, 0)
        dlg.show_all()
        dlg.present()
        response = dlg.run()
        dlg.destroy()
        if response == 90:
            host.render_frame()
            continue
        if response == 100:
            rate_session(host)
        elif response == 110:
            show_syllabus(host)
        elif response == 120:
            host.open_gatetech_pyqs()
        elif 200 <= response < 200 + len(plan['tasks']):
            host.start_coach_task(plan['tasks'][response - 200], follow_task_topic=True)
        elif 300 <= response < 300 + len(overdue):
            item = overdue[response - 300]
            task = host.coach.task(
                item['subject'], item['topic'], 'recall', rec_m,
                f'Overdue review (due {item["due"]}).',
                'Closed-book recall of rules & key steps, then one fresh check.'
            )
            task['counts_as_study'] = True
            task['startable'] = True
            task['step'] = 'recall'
            host.start_coach_task(task, follow_task_topic=True)
        host.render_frame()
        return


def show_syllabus(host):
    dlg = Gtk.Dialog(title='Syllabus · coverage, time & real ratings', modal=True)
    dlg.set_default_size(900, 540)
    dlg.set_keep_above(True)
    dlg.add_button('Close', Gtk.ResponseType.CLOSE)
    box = dlg.get_content_area()
    box.set_border_width(16)
    box.set_spacing(10)

    rivals = host.get_rivals() if hasattr(host, 'get_rivals') else []
    rival_map = {}
    for rv in rivals:
        cov = set(rv.get('covered') or [])
        ver = set(rv.get('verified') or [])
        for k in cov | ver:
            rival_map.setdefault(k, []).append((rv.get('name', 'Friend'), k in cov, k in ver))

    top = Gtk.Box(spacing=10)
    subjects = Gtk.ComboBoxText()
    subjects.append('__OVERDUE__', '⚠ Overdue reviews (all subjects)')
    for subject in host.cfg['subjects']:
        if subject != 'Mixed PYQs / Mock Test':
            subjects.append(subject, subject)
    subjects.set_active_id(host.cfg['subject'] if host.cfg['subject'] != 'Mixed PYQs / Mock Test' else '__OVERDUE__')
    top.pack_start(subjects, True, True, 0)
    box.pack_start(top, False, False, 0)
    box.pack_start(label('Tick coverage here. Recall, solving, accuracy & blockers reflect real rated sessions (— = unrated).'), False, False, 0)

    store = Gtk.ListStore(bool, str, str, str, str, str, str, str, str, str, str)
    # 0:covered, 1:friend, 2:display_part, 3:time, 4:recall, 5:solving, 6:accuracy, 7:due, 8:blocker, 9:real_subject, 10:real_topic
    tree = Gtk.TreeView(model=store)
    toggle = Gtk.CellRendererToggle()
    tree.append_column(Gtk.TreeViewColumn('You', toggle, active=0))
    cols = [(2, 'Part'), (3, 'Time'), (4, 'Recall'), (5, 'Solving'), (6, 'Accuracy'), (7, 'Next Due'), (8, 'Blocker')]
    if rivals:
        cols.insert(0, (1, 'Friend'))
    for col_idx, title in cols:
        col = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=col_idx)
        col.set_resizable(True)
        tree.append_column(col)

    def friend_badge(k):
        entries = rival_map.get(k, [])
        if not entries:
            return '—'
        marks = []
        for nm, cov, ver in entries:
            mark = '✓★' if (cov and ver) else ('✓' if cov else '★')
            marks.append(f'{mark}' if len(rivals) == 1 else f'{nm[:6]}:{mark}')
        return ' '.join(marks)

    def refresh(*_):
        store.clear()
        sel = subjects.get_active_id()
        times = host.coach.snapshot()
        diag = host.coach.diagnostics()
        if sel == '__OVERDUE__':
            for u in host.coach.overdue_units():
                k = u['subject'] + '\n' + u['topic']
                info = times.get(k, {'covered': bool(u['covered']), 'minutes': 0})
                d = diag.get(k, {})
                acc = f'{d["accuracy"]}% ({d["correct"]}/{d["attempted"]})' if d.get('accuracy') is not None else '—'
                obs = REASONS.get(d.get('reason', ''), '—') if d.get('reason') else '—'
                store.append([
                    info['covered'],
                    friend_badge(k),
                    f'{u["subject"]} › {u["topic"]}',
                    f'{info["minutes"]:.0f}m',
                    RECALL_LABELS.get(d.get('recall', -1), '—'),
                    SOLVE_LABELS.get(d.get('application', -1), '—'),
                    acc,
                    u['due'],
                    obs,
                    u['subject'],
                    u['topic'],
                ])
            return
        for topic in host.cfg.get('topics', {}).get(sel, []):
            k = sel + '\n' + topic
            info = times.get(k)
            if not info:
                continue
            d = diag.get(k, {})
            acc = f'{d["accuracy"]}% ({d["correct"]}/{d["attempted"]})' if d.get('accuracy') is not None else '—'
            obs = REASONS.get(d.get('reason', ''), '—') if d.get('reason') else '—'
            store.append([
                info['covered'],
                friend_badge(k),
                topic,
                f'{info["minutes"]:.0f}m',
                RECALL_LABELS.get(d.get('recall', -1), '—'),
                SOLVE_LABELS.get(d.get('application', -1), '—'),
                acc,
                d.get('due') or '—',
                obs,
                sel,
                topic,
            ])

    def changed(_, path):
        row = store[path]
        host.coach.cover(row[9], row[10], not row[0])
        refresh()
        host.render_frame()
        if hasattr(host, 'trigger_sync'):
            host.trigger_sync(force=True)

    toggle.connect('toggled', changed)
    subjects.connect('changed', refresh)
    refresh()
    scroll = Gtk.ScrolledWindow()
    scroll.add(tree)
    box.pack_start(scroll, True, True, 0)
    dlg.show_all()
    dlg.present()
    dlg.run()
    dlg.destroy()


def show_rivals(host):
    """Side-by-side accountability view: hours, weekly race, live status, and syllabus diff."""
    dlg = Gtk.Dialog(title='LOCK IN · Rival Tracker & Syllabus Diff', modal=True)
    dlg.set_default_size(820, 620)
    dlg.set_keep_above(True)
    dlg.add_buttons('Sync Now', 10, 'Close', Gtk.ResponseType.CLOSE)
    box = dlg.get_content_area()
    box.set_border_width(16)
    box.set_spacing(10)

    # ── Profile & Room setup bar ──
    cfg_frame = Gtk.Frame(label='Shared Room (4h/day max · 3h target · 1h green · private failure notes stay local)')
    cfg_box = Gtk.Box(spacing=8)
    cfg_box.set_border_width(10)
    name_entry = Gtk.Entry(text=host.cfg.get('display_name') or '')
    name_entry.set_placeholder_text('Your name (e.g. Saksham)')
    name_entry.set_width_chars(16)
    room_entry = Gtk.Entry(text=host.cfg.get('room_code') or '')
    room_entry.set_placeholder_text('Room code (e.g. GATE28-XXXXXX)')
    room_entry.set_width_chars(18)
    btn_gen = Gtk.Button(label='New Code')
    btn_copy = Gtk.Button(label='Copy Code')
    btn_save = Gtk.Button(label='Save & Sync')
    cfg_box.pack_start(label('Name:'), False, False, 0)
    cfg_box.pack_start(name_entry, False, False, 0)
    cfg_box.pack_start(label('Room:'), False, False, 0)
    cfg_box.pack_start(room_entry, True, True, 0)
    cfg_box.pack_start(btn_gen, False, False, 0)
    cfg_box.pack_start(btn_copy, False, False, 0)
    cfg_box.pack_start(btn_save, False, False, 0)
    cfg_frame.add(cfg_box)
    box.pack_start(cfg_frame, False, False, 0)

    status_lbl = label('')
    box.pack_start(status_lbl, False, False, 0)

    notebook = Gtk.Notebook()
    box.pack_start(notebook, True, True, 0)

    # ── Tab 1: Scoreboard (Hours, Weekly Race, Live Status) ──
    score_store = Gtk.ListStore(str, str, str, str, str, str)
    score_tree = Gtk.TreeView(model=score_store)
    for i, title in enumerate(['Member', 'Status', 'Today (3h target / 4h cap)', 'This Week', 'Green Days (14d)', 'Topics Covered']):
        col = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=i)
        col.set_resizable(True)
        score_tree.append_column(col)
    score_scroll = Gtk.ScrolledWindow()
    score_scroll.add(score_tree)
    notebook.append_page(score_scroll, Gtk.Label(label='Scoreboard'))

    # ── Tab 2: Syllabus Coverage Diff ──
    diff_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    diff_box.set_border_width(8)
    filter_row = Gtk.Box(spacing=8)
    diff_filter = Gtk.ComboBoxText()
    for fid, ftext in [
        ('all', 'All syllabus topics'),
        ('friend_ahead', 'Friend ahead (□ / ✓)'),
        ('you_ahead', 'You ahead (✓ / □)'),
        ('both', 'Both covered (✓ / ✓) — challenge on GateTech!'),
        ('neither', 'Neither covered yet'),
    ]:
        diff_filter.append(fid, ftext)
    diff_filter.set_active_id('all')
    filter_row.pack_start(label('Filter:'), False, False, 0)
    filter_row.pack_start(diff_filter, True, True, 0)
    diff_box.pack_start(filter_row, False, False, 0)

    diff_store = Gtk.ListStore(str, str, str, str, str)
    diff_tree = Gtk.TreeView(model=diff_store)
    for i, title in enumerate(['Subject', 'Topic / Part', 'You', 'Friend(s)', 'Diff']):
        col = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=i)
        col.set_resizable(True)
        diff_tree.append_column(col)
    diff_scroll = Gtk.ScrolledWindow()
    diff_scroll.add(diff_tree)
    diff_box.pack_start(diff_scroll, True, True, 0)
    notebook.append_page(diff_box, Gtk.Label(label='Syllabus Diff'))

    # ── Tab 3: Subject Hours Comparison ──
    subj_store = Gtk.ListStore(str, str, str)
    subj_tree = Gtk.TreeView(model=subj_store)
    for i, title in enumerate(['Subject', 'Your Hours', 'Friend Hours']):
        col = Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=i)
        col.set_resizable(True)
        subj_tree.append_column(col)
    subj_scroll = Gtk.ScrolledWindow()
    subj_scroll.add(subj_tree)
    notebook.append_page(subj_scroll, Gtk.Label(label='Subject Hours'))

    def populate(*_):
        me = build_payload(host.ledger, host.coach, host.running, host.break_running, host.current_task,
                           host.cfg.get('display_name') or 'You')
        rivals = host.get_rivals() if hasattr(host, 'get_rivals') else []
        last_err = host.sync.last_error if hasattr(host, 'sync') else ''
        last_at = host.sync.last_sync_at if hasattr(host, 'sync') else 0
        if not host.cfg.get('room_code'):
            status_lbl.set_text('Enter your name and a shared Room Code (or click New Code), then send the code to your friend.')
        elif last_err:
            status_lbl.set_text(f'Sync note: {last_err} · Showing cached data (last synced {format_seen(last_at)}).')
        else:
            status_lbl.set_text(f'Room {host.cfg.get("room_code")} · Synced {format_seen(last_at)} · {len(rivals)} friend(s) connected.')

        score_store.clear()
        my_status = '🟢 Studying: ' + (me['topic'] or me['subject']) if me['active'] else ('🟡 Break' if me['on_break'] else 'Idle')
        score_store.append([
            me['name'] + ' (You)', my_status,
            f'{me["today_min"]:.0f}/{me["goal_min"]}m' + (f' · {me["today_q"]}q' if me.get('today_q') else ''),
            f'{me["week_min"]/60:.1f}h' + (f' · {me["week_q"]}q' if me.get('week_q') else ''),
            f'{me["earned_14d"]} / 14',
            f'{len(me["covered"])} ({len(me["verified"])} ★)',
        ])
        for rv in rivals:
            if is_live(rv):
                st = f'🟢 Studying: {rv.get("topic") or rv.get("subject")}'
            elif rv.get('on_break'):
                st = '🟡 5m Break'
            else:
                st = f'Last seen {format_seen(rv.get("updated_at"))}'
            rv_today = rv.get('today_min', 0) if rv.get('day') == me['day'] else 0
            rv_tq = rv.get('today_q', 0) if rv.get('day') == me['day'] else 0
            rv_wq = rv.get('week_q', 0)
            score_store.append([
                rv.get('name', 'Friend'), st,
                f'{rv_today:.0f}/{rv.get("goal_min", 180)}m' + (f' · {rv_tq}q' if rv_tq else ''),
                f'{rv.get("week_min", 0)/60:.1f}h' + (f' · {rv_wq}q' if rv_wq else ''),
                f'{rv.get("earned_14d", 0)} / 14',
                f'{len(rv.get("covered") or [])} ({len(rv.get("verified") or [])} ★)',
            ])

        # Syllabus Diff
        diff_store.clear()
        flt = diff_filter.get_active_id() or 'all'
        my_cov = set(me['covered'])
        my_ver = set(me['verified'])
        for subject in host.cfg['subjects']:
            if subject == 'Mixed PYQs / Mock Test':
                continue
            for topic in host.cfg.get('topics', {}).get(subject, []):
                if ' / ' in topic:
                    continue
                k = subject + '\n' + topic
                y_c = k in my_cov
                y_v = k in my_ver
                f_hits = []
                any_f_cov = False
                for rv in rivals:
                    rc = k in set(rv.get('covered') or [])
                    rver = k in set(rv.get('verified') or [])
                    if rc:
                        any_f_cov = True
                    if rc or rver:
                        mark = '✓★' if (rc and rver) else ('✓' if rc else '★')
                        f_hits.append(mark if len(rivals) == 1 else f'{rv.get("name","")[:7]}:{mark}')
                if flt == 'friend_ahead' and not (any_f_cov and not y_c):
                    continue
                if flt == 'you_ahead' and not (y_c and not any_f_cov):
                    continue
                if flt == 'both' and not (y_c and any_f_cov):
                    continue
                if flt == 'neither' and (y_c or any_f_cov):
                    continue
                y_mark = '✓★' if (y_c and y_v) else ('✓' if y_c else ('★' if y_v else '□'))
                f_mark = ', '.join(f_hits) if f_hits else '□'
                if y_c and any_f_cov:
                    tag = 'Both covered'
                elif any_f_cov:
                    tag = 'Friend ahead'
                elif y_c:
                    tag = 'You ahead'
                else:
                    tag = '—'
                diff_store.append([subject, topic, y_mark, f_mark, tag])

        # Subject hours
        subj_store.clear()
        my_smin = me.get('subject_min') or {}
        for subject in host.cfg['subjects']:
            if subject == 'Mixed PYQs / Mock Test':
                continue
            ym = my_smin.get(subject, 0)
            f_parts = []
            for rv in rivals:
                fm = (rv.get('subject_min') or {}).get(subject, 0)
                if fm or len(rivals) == 1:
                    f_parts.append(f'{fm/60:.1f}h' if len(rivals) == 1 else f'{rv.get("name","")[:7]} {fm/60:.1f}h')
            subj_store.append([subject, f'{ym/60:.1f} h', ', '.join(f_parts) if f_parts else '—'])

    alive = [True]
    dlg.connect('destroy', lambda *_: alive.__setitem__(0, False))

    def do_save_and_sync(*_):
        nm = name_entry.get_text().strip()[:40]
        rc = room_entry.get_text().strip().upper()[:32]
        if not nm:
            status_lbl.set_text('Please enter your name first.')
            return
        if len(rc) < 4:
            status_lbl.set_text('Room code must be at least 4 characters (or click New Code).')
            return
        mid = make_member_id(nm, host.cfg.get('member_id') or '')
        host.ledger.save_settings(display_name=nm, room_code=rc, member_id=mid, sync_enabled=True)
        payload = build_payload(host.ledger, host.coach, host.running, host.break_running, host.current_task, nm)
        status_lbl.set_text('Syncing…')
        btn_save.set_sensitive(False)
        def on_done(ok, err):
            def finish():
                if alive[0]:
                    btn_save.set_sensitive(True)
                    status_lbl.set_text('Synced!' if ok else f'Sync failed: {err}')
                    populate()
                host.render_frame()
                return False
            GLib.idle_add(finish)
        started = host.sync.sync_async(rc, mid, payload, sync_url=host.cfg.get('sync_url'), on_done=on_done)
        if not started:
            btn_save.set_sensitive(True)
            status_lbl.set_text('Sync already in progress…')

    btn_gen.connect('clicked', lambda *_: room_entry.set_text(generate_room_code()))
    def copy_code(*_):
        rc = room_entry.get_text().strip().upper()
        if not rc:
            return
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        cb.set_text(rc, -1)
        status_lbl.set_text(f'Copied room code "{rc}" to clipboard — send it to your friend!')
    btn_copy.connect('clicked', copy_code)
    btn_save.connect('clicked', do_save_and_sync)
    diff_filter.connect('changed', populate)

    populate()
    dlg.show_all()
    dlg.present()
    while dlg.run() == 10:
        do_save_and_sync()
    dlg.destroy()

