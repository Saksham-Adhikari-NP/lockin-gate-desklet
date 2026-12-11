const Desklet = imports.ui.desklet;
const St = imports.gi.St;
const Clutter = imports.gi.Clutter;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const Mainloop = imports.mainloop;
const Cairo = imports.cairo;
const ByteArray = imports.byteArray;
const Tooltips = imports.ui.tooltips;
const PopupMenu = imports.ui.popupMenu;
const Main = imports.ui.main;

class GateWallpaperDesklet extends Desklet.Desklet {
    constructor(metadata, id) {
        super(metadata, id);
        this._base = metadata['backend-path'];
        this._state = null;
        this._lastMtime = null;
        this._pressed = false;
        this._lastSpawnUs = 0;
        this._retryTimer = 0;
        this._removed = false;
        this._healthTick = 0;
        this.setHeader('LOCK IN · GATE CS 2028');
        this.content.set_style('background: transparent; border: none; padding: 0; box-shadow: none;');
        this._canvas = new St.DrawingArea({width: 258, height: 555, reactive: true, track_hover: true});
        this._holder = new St.Widget({layout_manager: new Clutter.FixedLayout(), width: 258, height: 555});
        this._holder.add_child(this._canvas);
        this._choiceAnchor = new St.Widget({width: 1, height: 1, reactive: false, opacity: 0});
        this._holder.add_child(this._choiceAnchor);
        this.setContent(this._holder);
        this._choices = new PopupMenu.PopupMenu(this._choiceAnchor, St.Side.TOP);
        Main.uiGroup.add_actor(this._choices.actor);
        this._choices.actor.hide();
        this._menuManager.addMenu(this._choices);
        this._tip = new Tooltips.Tooltip(this._canvas, 'Drag the countdown to move · first green requires 60 minutes');
        this._canvas.connect('repaint', area => this._paint(area));
        this._canvas.connect('button-press-event', (actor, event) => {
            if (event.get_button() !== 1) return Clutter.EVENT_PROPAGATE;
            let [sx, sy] = event.get_coords();
            let [ok, x, y] = actor.transform_stage_point(sx, sy);
            this._pressed = ok && this._hit(x, y);
            return this._pressed ? Clutter.EVENT_STOP : Clutter.EVENT_PROPAGATE;
        });
        this._canvas.connect('button-release-event', (actor, event) => {
            if (!this._pressed || event.get_button() !== 1) return Clutter.EVENT_PROPAGATE;
            this._pressed = false;
            let [sx, sy] = event.get_coords();
            let [ok, x, y] = actor.transform_stage_point(sx, sy);
            if (ok && this._state) {
                let box = this._state.hits.find(b => x >= b[0] && y >= b[1] && x < b[0] + b[2] && y < b[1] + b[3]);
                if (box && box[5] === 'subject_menu') this._openChoices('subject');
                else if (box && box[5] === 'topic_menu') this._openChoices('topic');
                else this._send({op: 'click', x: x, y: y, time: event.get_time()});
            }
            return Clutter.EVENT_STOP;
        });
        this._canvas.connect('motion-event', (actor, event) => {
            if (!this._state) return Clutter.EVENT_PROPAGATE;
            let [sx, sy] = event.get_coords();
            let [ok, x, y] = actor.transform_stage_point(sx, sy);
            if (!ok) return Clutter.EVENT_PROPAGATE;
            let text = 'Drag the countdown to move · first green requires 60 minutes';
            for (let box of this._state.tooltips) {
                if (x >= box[0] && y >= box[1] && x < box[0] + box[2] && y < box[1] + box[3]) {
                    text = box[4];
                    break;
                }
            }
            this._tip.set_text(text);
            return Clutter.EVENT_PROPAGATE;
        });
        this._menu.addAction('Start next / pause & log', () => this._send({op: 'toggle'}));
        this._menu.addAction('Skip current step today', () => this._send({op: 'skip_step'}));
        this._menu.addAction('Free focus (ignore daily flow)', () => this._send({op: 'free_focus'}));
        this._menu.addAction('Open GateTech PYQs ↗', () => this._send({op: 'pyq'}));
        this._menu.addAction('Rivals & Syllabus Diff (VS)', () => this._send({op: 'rivals'}));
        this._menu.addAction('Toggle Heads-Up Timer (HUD)', () => this._send({op: 'hud'}));
        this._menu.addAction('Start / skip 5-min break', () => this._send({op: 'break'}));
        this._menu.addAction('Today · next tasks / available time', () => this._send({op: 'coach_plan'}));
        this._menu.addAction('Rate last session', () => this._send({op: 'rate'}));
        this._menu.addAction('Syllabus · ticks, time & ratings', () => this._send({op: 'syllabus'}));
        this._menu.addAction('Mark selected topic covered / not covered', () => this._send({op: 'covered'}));
        this._menu.addAction('Busy day · 30 minutes left', () => this._send({op: 'coach_budget', minutes: 30}));
        this._menu.addAction('Unavailable today', () => this._send({op: 'coach_budget', minutes: 0}));
        this._menu.addAction('Choose subject', () => this._openChoices('subject'));
        this._menu.addAction('Choose topic / subtopic', () => this._openChoices('topic'));
        this._menu.addAction('Compact / expand', () => this._send({op: 'compact'}));
        this._menu.addAction('Study log & export', () => this._send({op: 'history'}));
        this._menu.addAction('Widget settings', () => this._send({op: 'settings'}));
        this._menu.addAction('Edit topics for this subject', () => this._send({op: 'edit_topics'}));
        this._menu.addAction('Restart widget backend', () => this._restartBackend());
        this._ensureBackend(false);
        this._refresh();
        this._timer = Mainloop.timeout_add(700, () => { this._refresh(); return true; });
    }

    _hit(x, y) {
        return this._state && this._state.hits.some(b => x >= b[0] && y >= b[1] && x < b[0] + b[2] && y < b[1] + b[3]);
    }

    _openChoices(kind) {
        if (!this._state) return;
        this._choices.close(false);
        this._choices.removeAll();
        let state = this._state;
        let scale = state.scale || 1;
        this._choiceAnchor.set_position(172 * scale, (kind === 'subject' ? 137 : 163) * scale);
        if (kind === 'subject') {
            for (let subject of state.subjects) {
                this._choices.addAction((subject === state.subject ? '●  ' : '') + subject, () => {
                    this._send({op: 'select_subject', subject: subject});
                });
            }
        } else {
            this._choices.addAction((state.topic ? '' : '●  ') + 'General / unspecified', () => this._send({op: 'select_topic', topic: ''}));
            let topics = state.topics[state.subject] || [];
            let topicLabel = (topic, text) => {
                let info = state.coverage && state.coverage[state.subject + '\n' + topic];
                return (info && info.covered ? '✓  ' : '□  ') + text + (info ? ' · ' + Math.round(info.minutes) + 'm' : '');
            };
            let groups = new Map();
            for (let topic of topics) {
                let parts = topic.split(' / ');
                let parent = this._choices;
                for (let level = 0; level < parts.length - 1; level++) {
                    let path = parts.slice(0, level + 1).join(' / ');
                    if (!groups.has(path)) {
                        let item = new PopupMenu.PopupSubMenuMenuItem(topicLabel(path, parts[level]));
                        parent.addMenuItem(item);
                        groups.set(path, item.menu);
                        if (topics.includes(path)) item.menu.addAction('Study ' + parts[level], () => this._send({op: 'select_topic', topic: path}));
                    }
                    parent = groups.get(path);
                }
                if (parts.length === 1 && topics.some(t => t.startsWith(topic + ' / '))) continue;
                parent.addAction((topic === state.topic ? '● ' : '') + topicLabel(topic, parts[parts.length - 1]), () => this._send({op: 'select_topic', topic: topic}));
            }
            this._choices.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
            this._choices.addAction('Add / edit topics…', () => this._send({op: 'edit_topics'}));
        }
        this._choices.open(true);
    }

    _backendAlive() {
        if (!this._state || !this._state.pid) return false;
        let procDir = '/proc/' + this._state.pid;
        if (!GLib.file_test(procDir, GLib.FileTest.EXISTS)) return false;
        try {
            let [ok, data] = GLib.file_get_contents(procDir + '/cmdline');
            if (!ok || !data || data.length === 0) return false;
            let copy = new Uint8Array(data.length);
            for (let i = 0; i < data.length; i++) copy[i] = data[i] === 0 ? 32 : data[i];
            return ByteArray.toString(copy).indexOf('gate_widget.py') !== -1;
        } catch (e) {
            return false;
        }
    }

    _ensureBackend(force) {
        if (this._removed) return false;
        let now = GLib.get_monotonic_time();
        if (!force && (now - this._lastSpawnUs) < 4000000) return false;
        this._lastSpawnUs = now;
        try {
            let child = Gio.Subprocess.new(['/usr/bin/python3', this._base + '/gate_widget.py'],
                Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
            child.wait_async(null, (p, result) => {
                try { p.wait_finish(result); } catch (e) { global.logError(e); }
            });
            return true;
        } catch (e) {
            global.logError('LOCK IN spawn: ' + e);
            return false;
        }
    }

    _restartBackend() {
        if (this._state && this._state.pid && this._backendAlive()) {
            try {
                let killer = Gio.Subprocess.new(['kill', '-TERM', String(this._state.pid)],
                    Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
                killer.wait_async(null, (p, result) => {
                    try { p.wait_finish(result); } catch (e) {}
                });
            } catch (e) { global.logError('LOCK IN kill: ' + e); }
            Mainloop.timeout_add(600, () => {
                if (!this._removed) this._ensureBackend(true);
                return false;
            });
        } else {
            this._ensureBackend(true);
        }
    }

    _checkBackendHealth() {
        this._healthTick = (this._healthTick + 1) % 7;
        if (this._healthTick !== 0) return;
        if (!this._state || !this._state.pid) return;
        if (!this._backendAlive() && GLib.file_test(this._base + '/data/control.sock', GLib.FileTest.EXISTS)) {
            global.logWarning('LOCK IN: backend PID ' + this._state.pid + ' gone with stale control.sock; restarting');
            this._ensureBackend(false);
        }
    }

    _send(message, allowRetry = true) {
        let socket = null;
        try {
            socket = Gio.Socket.new(Gio.SocketFamily.UNIX, Gio.SocketType.DATAGRAM, Gio.SocketProtocol.DEFAULT);
            socket.send_to(Gio.UnixSocketAddress.new(this._base + '/data/control.sock'), ByteArray.fromString(JSON.stringify(message)), null);
        } catch (e) {
            global.logError('LOCK IN: ' + e);
            if (allowRetry && !this._removed && message && message.op !== 'pause') {
                this._ensureBackend(false);
                if (this._retryTimer) {
                    Mainloop.source_remove(this._retryTimer);
                    this._retryTimer = 0;
                }
                this._retryTimer = Mainloop.timeout_add(900, () => {
                    this._retryTimer = 0;
                    if (!this._removed) {
                        this._refresh();
                        this._send(message, false);
                    }
                    return false;
                });
            }
        } finally {
            if (socket) {
                try { socket.close(); } catch (e) {}
            }
        }
    }

    _refresh() {
        try {
            let stateFile = Gio.File.new_for_path(this._base + '/data/widget-state.json');
            let info = stateFile.query_info('time::modified,time::modified-usec', Gio.FileQueryInfoFlags.NONE, null);
            let mtime = info.get_attribute_uint64('time::modified') + ':' + info.get_attribute_uint32('time::modified-usec');
            if (this._lastMtime === mtime && this._state !== null) {
                this._checkBackendHealth();
                return;
            }
            let [ok, data] = GLib.file_get_contents(this._base + '/data/widget-state.json');
            if (!ok) return;
            this._state = JSON.parse(ByteArray.toString(data));
            this._lastMtime = mtime;
            if (this._canvas.width !== this._state.width || this._canvas.height !== this._state.height)
                this._canvas.set_size(this._state.width, this._state.height);
            this._holder.set_size(this._state.width, this._state.height);
            this._canvas.queue_repaint();
            this._checkBackendHealth();
        } catch (e) { /* Backend may still be starting. */ }
    }

    _paint(area) {
        let cr = area.get_context();
        try {
            let surface = Cairo.ImageSurface.createFromPNG(this._base + '/data/widget-frame.png');
            cr.setSourceSurface(surface, 0, 0);
            cr.paint();
        } catch (e) {
            cr.setSourceRGBA(.45, .9, .65, 1);
            cr.selectFontFace('Sans', Cairo.FontSlant.NORMAL, Cairo.FontWeight.NORMAL);
            cr.setFontSize(12);
            cr.moveTo(12, 28);
            cr.showText('Starting study ledger…');
        } finally { cr.$dispose(); }
    }

    on_desklet_removed() {
        this._removed = true;
        this._send({op: 'pause'}, false);
        if (this._timer) Mainloop.source_remove(this._timer);
        this._timer = 0;
        if (this._retryTimer) Mainloop.source_remove(this._retryTimer);
        this._retryTimer = 0;
        if (this._tip) this._tip.destroy();
        if (this._choices) this._choices.destroy();
    }
}

function main(metadata, id) { return new GateWallpaperDesklet(metadata, id); }
