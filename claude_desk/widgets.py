"""Widgets de Claude Desk."""
import json
import os
import re
import time

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from . import markdown
from .backend import MODES, STATUS, CACHE_DIR, attachment_for, default_model_name, effort_label, rel, short, tilde
from .pickers import (Completer, ContextRing, DiffView, EffortPicker, ModePicker, ModelPicker, counts_markup, diff_counts,
                      fmt_tokens, project_files, rank_files)

CAT_ICON = {'read': 'x-office-document-symbolic', 'write': 'document-edit-symbolic', 'edit': 'document-edit-symbolic',
            'term': 'utilities-terminal-symbolic', 'search': 'edit-find-symbolic', 'web': 'web-browser-symbolic',
            'ask': 'dialog-question-symbolic', 'list': 'view-list-bullet-symbolic', 'plug': 'network-server-symbolic',
            'other': 'system-run-symbolic'}
CAT_WORD = {'read': ('lecture', 'lectures'), 'edit': ('modification', 'modifications'), 'write': ('création', 'créations'),
            'term': ('commande', 'commandes'), 'search': ('recherche', 'recherches'), 'web': ('page web', 'pages web')}
AG_STATUS = {'running': 'En cours', 'done': 'Terminé', 'error': 'Échec', 'stopped': 'Arrêté'}
SUGGEST = [('Explique-moi ce projet', 'help-about-symbolic'), ('Trouve et corrige les bugs', 'edit-find-symbolic'),
           ('Lance les tests et répare ce qui casse', 'utilities-terminal-symbolic'),
           ('Résume les derniers changements', 'document-open-recent-symbolic')]


# ---------------------------------------------------------------- formats

def clock(sec):
    s = max(0, int(sec))
    h, m = s // 3600, s % 3600 // 60
    return f'{h}:{m:02d}:{s % 60:02d}' if h else f'{m}:{s % 60:02d}'


def dur(sec):
    s = round(sec or 0)
    if s < 60:
        return f'{s} s'
    m = s // 60
    return f'{m} min {s % 60:02d}' if m < 60 else f'{m // 60} h {m % 60:02d}'


def ago(ts):
    d = time.time() - ts
    if d < 60:
        return 'à l’instant'
    if d < 3600:
        return f'il y a {int(d // 60)} min'
    if d < 86400:
        return f'il y a {int(d // 3600)} h'
    if d < 172800:
        return 'hier'
    mois = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.']
    t = time.localtime(ts)
    return f'{t.tm_mday} {mois[t.tm_mon - 1]}'


def money(c):
    return f'{c or 0:.2f} $'.replace('.', ',')


def lbl(text='', *css, xalign=0.0, wrap=False, ellipsize=False, selectable=False, markup=False, lines=0):
    w = Gtk.Label(xalign=xalign)
    if markup:
        w.set_markup(text)
    else:
        w.set_text(text)
    if wrap:
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
    if lines:
        w.set_lines(lines)
    if selectable:
        w.set_selectable(True)
        w.set_can_focus(False)
    for c in css:
        if c:
            w.add_css_class(c)
    return w


def icon(name, *css, size=16):
    i = Gtk.Image.new_from_icon_name(name)
    i.set_pixel_size(size)
    for c in css:
        if c:
            i.add_css_class(c)
    return i


def clear(box):
    c = box.get_first_child()
    while c:
        n = c.get_next_sibling()
        box.remove(c)
        c = n


def copy_text(text):
    Gdk.Display.get_default().get_clipboard().set_content(Gdk.ContentProvider.new_for_value(text))


class Dot(Gtk.Box):
    def __init__(self, status='idle'):
        super().__init__(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.add_css_class('dot')
        self._st = None
        self.set(status)

    def set(self, st):
        if self._st:
            self.remove_css_class(self._st)
        self._st = st
        self.add_css_class(st)


# ---------------------------------------------------------------- horloge partagée

class Ticker:
    """Met à jour les chronomètres (1 s) et anime les barres indéterminées."""

    def __init__(self):
        self.labels = {}
        self.bars = {}
        GLib.timeout_add(1000, self._sec)
        GLib.timeout_add(120, self._pulse)

    def label(self, w, since, fmt=clock):
        if since:
            self.labels[id(w)] = (w, since, fmt)
            w.set_text(fmt(time.time() - since))
        else:
            self.labels.pop(id(w), None)

    def bar(self, b, on=True):
        if on:
            self.bars[id(b)] = b
        else:
            self.bars.pop(id(b), None)

    def _sec(self):
        now = time.time()
        for k, (w, since, fmt) in list(self.labels.items()):
            if w.get_parent() is None:
                del self.labels[k]
            elif w.get_mapped():
                w.set_text(fmt(now - since))
        return True

    def _pulse(self):
        for k, b in list(self.bars.items()):
            if b.get_parent() is None:
                del self.bars[k]
            elif b.get_mapped():
                b.pulse()
        return True


TICK = None


def ticker():
    global TICK
    if TICK is None:
        TICK = Ticker()
    return TICK


class StateIcon(Gtk.Stack):
    """Roue d'attente / coche / croix. La roue ne tourne QUE pendant l'état « run »
    (une Gtk.Spinner cachée mais active redessine sans arrêt : 300 % de CPU sur une longue conversation)."""

    def __init__(self, ok_icon='object-select-symbolic', ok_css='success', size=14):
        super().__init__()
        self.spin = Gtk.Spinner()
        self.add_named(self.spin, 'run')
        self.add_named(icon(ok_icon, ok_css, size=size), 'ok')
        self.add_named(icon('window-close-symbolic', 'error', size=size), 'fail')
        self.set('run')

    def set(self, name):
        self.spin.set_spinning(name == 'run')
        self.set_visible_child_name(name)


def progress(state='running', fraction=None):
    b = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
    b.add_css_class('thin')
    set_progress(b, state, fraction)
    return b


def set_progress(b, state, fraction=None):
    for c in ('success', 'error', 'stopped'):
        b.remove_css_class(c)
    if state == 'running' and fraction is None:
        b.set_pulse_step(0.06)
        ticker().bar(b, True)
    else:
        ticker().bar(b, False)
        b.set_fraction(1.0 if fraction is None else fraction)
        if state == 'done':
            b.add_css_class('success')
        elif state == 'error':
            b.add_css_class('error')
        elif state == 'stopped':
            b.add_css_class('stopped')


# ---------------------------------------------------------------- pièces jointes

def thumb(path, w, h, tip='', on_click=None):
    """Miniature de taille FIXE (recadrée), quelle que soit la taille de l'image : avant, une capture collée
    s'affichait en taille réelle et poussait toute la zone de saisie."""
    da = Gtk.DrawingArea(halign=Gtk.Align.START, valign=Gtk.Align.START)
    da.set_content_width(w)
    da.set_content_height(h)
    da.set_overflow(Gtk.Overflow.HIDDEN)
    da.add_css_class('thumb')
    da.set_tooltip_text(tip)
    st = {'pb': None}
    try:
        from gi.repository import GdkPixbuf
        _fmt, iw, ih = GdkPixbuf.Pixbuf.get_file_info(path)
        if iw and ih:
            k = max(w / iw, h / ih) * 2          # assez de pixels pour un écran HiDPI, pas plus
            st['pb'] = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, max(1, int(iw * k)), max(1, int(ih * k)), True)
    except Exception:
        st['pb'] = None

    def draw(_a, cr, aw, ah):
        pb = st['pb']
        if pb is None:
            cr.set_source_rgba(0.5, 0.5, 0.5, 0.15)
            cr.paint()
            return
        pw, ph = pb.get_width(), pb.get_height()
        k = max(aw / pw, ah / ph)
        cr.translate((aw - pw * k) / 2, (ah - ph * k) / 2)
        cr.scale(k, k)
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.paint()
    da.set_draw_func(draw)
    if on_click:
        g = Gtk.GestureClick()
        g.connect('released', lambda *_a: on_click(path))
        da.add_controller(g)
        da.set_cursor(Gdk.Cursor.new_from_name('pointer'))
    return da


def file_chip(a, on_remove=None):
    chip = Gtk.Box(spacing=6)
    chip.add_css_class('chip')
    chip.append(icon('image-x-generic-symbolic' if a['kind'] == 'image' else 'x-office-document-symbolic', 'dim-label', size=14))
    n = lbl(a['name'], ellipsize=True)
    n.set_max_width_chars(28)
    chip.append(n)
    chip.set_tooltip_text(a.get('path') or a['name'])
    if on_remove:
        x = Gtk.Button(icon_name='window-close-symbolic', tooltip_text='Retirer')
        x.add_css_class('flat')
        x.add_css_class('circular')
        x.add_css_class('tiny')
        x.connect('clicked', lambda _b: on_remove(a))
        chip.append(x)
    return chip


# ---------------------------------------------------------------- messages

def _open_image(path):
    from .live import open_uri
    open_uri('file://' + path)


class UserMessage(Gtk.Box):
    def __init__(self, ev):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, halign=Gtk.Align.END, margin_start=60)
        atts = ev.get('attachments') or []
        if atts:
            row = Gtk.Box(spacing=6, halign=Gtk.Align.END)
            for a in atts:
                if a['kind'] == 'image' and a.get('path') and os.path.exists(a['path']):
                    row.append(thumb(a['path'], 180, 120, a['name'] + '\nCliquer pour ouvrir', _open_image))
                else:
                    row.append(file_chip(a))
            self.append(row)
        if ev.get('text'):
            bubble = Gtk.Box()
            bubble.add_css_class('bubble')
            bubble.set_halign(Gtk.Align.END)
            t = lbl(ev['text'], wrap=True, selectable=True)
            t.set_max_width_chars(70)
            bubble.append(t)
            self.append(bubble)


class TextMessage(Gtk.Box):
    """Réponse de Claude. Pendant l'écriture, seuls les blocs qui changent (en pratique le dernier)
    sont reconstruits, au lieu de tout le message à chaque mot."""

    def __init__(self, ev, ctx):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.ev, self.ctx = ev, dict(ctx, key=ev.get('id', ''))
        self._pending = False
        self._shown = None
        self._force = False
        self.streaming = False
        self.blocks = []   # [(source, widget)]
        self.render()

    def render(self):
        self._pending = False
        if self._shown == self.ev['text'] and not self._force:
            return False
        force, self._force = self._force, False
        self._shown = self.ev['text']
        new = markdown.split_blocks(self.ev['text'])
        keep = 0
        while keep < len(self.blocks) and keep < len(new) and self.blocks[keep][0] == new[keep]:
            keep += 1
        if force:   # fin d'écriture : le dernier bloc perd son état « en cours »
            keep = min(keep, max(0, len(new) - 1))
        for _src, w in self.blocks[keep:]:
            self.remove(w)
        self.blocks = self.blocks[:keep]
        last = len(new) - 1
        for i in range(keep, len(new)):
            w = markdown.build(new[i], self.ctx, self.streaming and i == last)
            self.append(w)
            self.blocks.append((new[i], w))
        return False

    def update(self):
        self.streaming = True
        if not self._pending:
            self._pending = True
            GLib.timeout_add(120, self.render)

    def finish(self):
        if self.streaming:
            self.streaming = False
            self._force = True
            self.render()


class ThinkingRow(Gtk.Box):
    """Réflexion de Claude, repliée par défaut."""

    def __init__(self, ev):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ev = ev
        self.add_css_class('thinking')
        b = Gtk.Button()
        b.add_css_class('flat')
        b.add_css_class('thinkhead')
        hb = Gtk.Box(spacing=8)
        hb.append(icon('weather-clear-night-symbolic', 'dim-label', size=14))
        hb.append(lbl('Réflexion', 'dim-label'))
        self.chev = icon('pan-end-symbolic', 'dim-label', size=12)
        hb.append(self.chev)
        b.set_child(hb)
        b.set_halign(Gtk.Align.START)
        b.connect('clicked', self._toggle)
        self.append(b)
        self.rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.text = lbl('', 'dim-label', 'thinktext', wrap=True, selectable=True)
        self.rev.set_child(self.text)
        self.append(self.rev)
        self.update()

    def _toggle(self, _b):
        o = not self.rev.get_reveal_child()
        if o:
            self.text.set_text((self.ev.get('text') or '').strip())
        self.rev.set_reveal_child(o)
        self.chev.set_from_icon_name('pan-down-symbolic' if o else 'pan-end-symbolic')

    def update(self):
        t = (self.ev.get('text') or '').strip()
        self.set_visible(bool(t))
        if self.rev.get_reveal_child():   # replié : on ne met pas en page un texte invisible à chaque mot
            self.text.set_text(t)


class ToolRow(Gtk.ListBoxRow):
    def __init__(self, ev):
        super().__init__(activatable=True)
        self.ev = ev
        self.done = None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        top = Gtk.Box(spacing=10)
        top.add_css_class('toolrow')
        top.append(icon(CAT_ICON.get(ev.get('cat'), 'system-run-symbolic'), 'cat-' + (ev.get('cat') or 'other'), size=14))
        t = lbl(ev.get('label', ''), ellipsize=True)
        t.set_hexpand(True)
        t.set_tooltip_text(ev.get('label', ''))
        top.append(t)
        self.state = StateIcon()
        top.append(self.state)
        box.append(top)
        self.box = box
        self.rev = None    # détail créé à la première ouverture (un long texte caché coûte quand même sa mise en page)
        self.detail = None
        self.set_child(box)
        self.refresh()

    def set_done(self, d):
        self.done = d
        self.refresh()

    def refresh(self):
        d = self.done
        self.state.set('run' if not d else ('ok' if d.get('ok') else 'fail'))
        if self.detail is not None:
            self.detail.set_text(self._detail_text())

    def _detail_text(self):
        txt = self.ev.get('input') or ''
        if self.done and self.done.get('out'):
            txt += '\n\n→ ' + self.done['out']
        return txt

    def toggle(self):
        if self.rev is None:
            self.rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
            self.detail = lbl(self._detail_text(), 'monospace', 'tooldetail', wrap=True, selectable=True)
            self.rev.set_child(self.detail)
            self.box.append(self.rev)
        self.rev.set_reveal_child(not self.rev.get_reveal_child())


class ToolGroup(Gtk.Box):
    """Actions successives de Claude, regroupées et repliées."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class('card')
        self.add_css_class('toolgroup')
        self.rows = {}
        self.order = []
        head = Gtk.Button()
        head.add_css_class('flat')
        head.add_css_class('toolhead')
        hb = Gtk.Box(spacing=10)
        self.st = StateIcon()
        hb.append(self.st)
        self.summary = lbl('', ellipsize=True)
        self.summary.set_hexpand(True)
        hb.append(self.summary)
        self.err = lbl('', 'error', 'caption')
        hb.append(self.err)
        self.chev = icon('pan-end-symbolic', 'dim-label', size=14)
        hb.append(self.chev)
        head.set_child(hb)
        head.connect('clicked', lambda _b: self.toggle())
        self.append(head)
        self.rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class('toollist')
        self.list.connect('row-activated', lambda _l, r: r.toggle())
        self.rev.set_child(self.list)
        self.append(self.rev)

    def toggle(self):
        open_ = not self.rev.get_reveal_child()
        self.rev.set_reveal_child(open_)
        self.chev.set_from_icon_name('pan-down-symbolic' if open_ else 'pan-end-symbolic')

    def add(self, ev, done=None):
        r = ToolRow(ev)
        if done:
            r.set_done(done)
        self.rows[ev['id']] = r
        self.order.append(r)
        self.list.append(r)
        self.refresh()

    def set_done(self, tid, d):
        r = self.rows.get(tid)
        if r:
            r.set_done(d)
            self.refresh()

    def refresh(self):
        pending = [r for r in self.order if not r.done]
        fails = sum(1 for r in self.order if r.done and not r.done.get('ok'))
        if pending:
            self.st.set('run')
            n = len(self.order)
            self.summary.set_text(pending[-1].ev.get('label', '') + (f'   ·   {n} actions' if n > 1 else ''))
        else:
            self.st.set('ok')
            if len(self.order) == 1:
                self.summary.set_text(self.order[0].ev.get('label', ''))
            else:
                counts = {}
                for r in self.order:
                    k = r.ev.get('cat') if r.ev.get('cat') in CAT_WORD else 'other'
                    counts[k] = counts.get(k, 0) + 1
                parts = [f'{n} action{"s" if n > 1 else ""}' if k == 'other' else f'{n} {CAT_WORD[k][n > 1]}' for k, n in counts.items()]
                self.summary.set_text('  ·  '.join(parts))
        self.err.set_text(f'{fails} échec{"s" if fails > 1 else ""}' if fails else '')
        self.err.set_visible(bool(fails))


class EditCard(Gtk.Box):
    """Modification de fichier avec son diff (comme dans VS Code)."""

    def __init__(self, ev, cwd, open_file, done=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class('card')
        self.add_css_class('editcard')
        self.ev = ev
        diff = ev.get('diff') or {}
        add, rem = diff_counts(diff)
        path = diff.get('path', '')
        head = Gtk.Box(spacing=4)
        head.add_css_class('edithead')
        b = Gtk.Button()
        b.add_css_class('flat')
        b.set_hexpand(True)
        hb = Gtk.Box(spacing=8)
        self.st = StateIcon('document-edit-symbolic', 'dim-label')
        hb.append(self.st)
        hb.append(lbl('Crée' if diff.get('new') else 'Modifie', 'dim-label'))
        hb.append(lbl(os.path.basename(path), 'heading', ellipsize=True))
        d = os.path.dirname(rel(cwd, path))
        if d:
            hb.append(lbl(d, 'dim-label', 'caption', ellipsize=True))
        hb.append(Gtk.Box(hexpand=True))
        hb.append(lbl(counts_markup(add, rem), 'caption', 'numeric', markup=True))
        self.chev = icon('pan-end-symbolic', 'dim-label', size=14)
        hb.append(self.chev)
        b.set_child(hb)
        b.set_tooltip_text(path)
        b.connect('clicked', lambda _b: self.toggle())
        head.append(b)
        ob = Gtk.Button(icon_name='view-dual-symbolic', tooltip_text='Ouvrir à côté du chat', valign=Gtk.Align.CENTER)
        ob.add_css_class('flat')
        ob.connect('clicked', lambda _b: open_file(path))
        head.append(ob)
        self.append(head)
        self.rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.append(self.rev)
        if add + rem <= 14:
            self.toggle()
        self.set_done(ev['id'], done)

    def toggle(self):
        if self.rev.get_child() is None:
            self.rev.set_child(DiffView(self.ev.get('diff') or {}))
        o = not self.rev.get_reveal_child()
        self.rev.set_reveal_child(o)
        self.chev.set_from_icon_name('pan-down-symbolic' if o else 'pan-end-symbolic')

    def set_done(self, _tid, d):
        self.st.set('run' if not d else ('ok' if d.get('ok') else 'fail'))
        if d and not d.get('ok'):
            self.set_tooltip_text(d.get('out', ''))


class AgentCard(Gtk.Box):
    def __init__(self, a, origin=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class('card')
        self.add_css_class('agentcard')
        top = Gtk.Box(spacing=10)
        self.ic = icon('avatar-default-symbolic', 'dim-label')
        top.append(self.ic)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self.title = lbl('', 'heading', ellipsize=True)
        col.append(self.title)
        self.sub = lbl('', 'dim-label', 'caption', ellipsize=True)
        col.append(self.sub)
        if origin:
            col.append(lbl(origin, 'dim-label', 'caption', ellipsize=True))
        top.append(col)
        self.time = lbl('', 'dim-label', 'caption', 'numeric')
        self.time.set_valign(Gtk.Align.START)
        top.append(self.time)
        self.append(top)
        self.bar = progress()
        self.append(self.bar)
        self.update(a)

    def update(self, a):
        self.a = a
        run = a['status'] == 'running'
        self.title.set_text(a['desc'])
        self.title.set_tooltip_text(a['desc'])
        bits = [AG_STATUS.get(a['status'], ''), a.get('type') or 'agent']
        if a.get('steps'):
            bits.append(f"{a['steps']} étape{'s' if a['steps'] > 1 else ''}")
        if run and a.get('last') and a['last'] != a['desc']:
            bits.append(a['last'])
        self.sub.set_text('  ·  '.join(b for b in bits if b))
        if run:
            ticker().label(self.time, a.get('started'))
        else:
            ticker().label(self.time, None)
            self.time.set_text(dur(a['ended'] - a['started']) if a.get('ended') and a.get('started') else '')
        set_progress(self.bar, a['status'])
        for c in ('success', 'error', 'accent', 'dim-label'):
            self.ic.remove_css_class(c)
        self.ic.add_css_class({'running': 'accent', 'done': 'success', 'error': 'error'}.get(a['status'], 'dim-label'))


class PermissionCard(Gtk.Box):
    """Demande d'autorisation, question ou plan : boutons de réponse."""

    def __init__(self, ev, on_answer, ctx):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.ev = ev
        self.on_answer = on_answer
        self.add_css_class('perm')
        tool = ev.get('tool')
        if tool == 'AskUserQuestion':
            self._question(ev)
        elif tool == 'ExitPlanMode':
            self.append(self._head('view-list-bullet-symbolic', 'Plan proposé'))
            plan = markdown.build((ev.get('input') or {}).get('plan', ''), ctx)
            plan.add_css_class('planbox')
            self.append(plan)
            self.append(self._buttons([('Approuver et lancer', 'allow', 'suggested-action'),
                                       ('Continuer à planifier', 'deny', 'flat')],
                                      deny_msg='L’utilisateur veut continuer à affiner le plan avant de commencer.'))
        else:
            self.append(self._head('dialog-warning-symbolic', 'Claude demande ton autorisation'))
            self.append(lbl(ev.get('label', ''), 'heading', wrap=True))
            if ev.get('diff'):
                self.append(DiffView(ev['diff'], max_height=320))
            else:
                detail = ev.get('cmd')
                if not detail and ev.get('input') and tool != 'Bash':
                    detail = json.dumps(ev['input'], indent=2, ensure_ascii=False)[:1500]
                if detail:
                    self.append(lbl(detail, 'monospace', 'permcmd', wrap=True, selectable=True))
            if ev.get('reason'):
                self.append(lbl(ev['reason'], 'dim-label', wrap=True))
            btns = [('Autoriser', 'allow', 'suggested-action')]
            if ev.get('canAlways'):
                btns.append(('Toujours autoriser', 'always', None))
            btns.append(('Refuser', 'deny', 'flat'))
            self.append(self._buttons(btns))

    def _head(self, ic, text):
        h = Gtk.Box(spacing=8)
        h.append(icon(ic, 'warning'))
        h.append(lbl(text, 'heading', 'warning'))
        return h

    def _buttons(self, spec, deny_msg=None):
        row = Gtk.Box(spacing=8)
        for text, dec, css in spec:
            b = Gtk.Button(label=text)
            if css:
                b.add_css_class(css)
            b.connect('clicked', lambda _b, d=dec: self.on_answer(self.ev['reqId'], d, None, deny_msg if d == 'deny' else None))
            row.append(b)
        return row

    def _question(self, ev):
        self.append(self._head('dialog-question-symbolic', 'Claude a une question'))
        self.picks = []
        for q in (ev.get('input') or {}).get('questions') or []:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            box.append(lbl(q.get('question', ''), 'heading', wrap=True))
            group = None
            checks = []
            lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lst.add_css_class('boxed-list')
            for o in q.get('options') or []:
                row = Adw.ActionRow(title=GLib.markup_escape_text(o.get('label', '')),
                                    subtitle=GLib.markup_escape_text(o.get('description', '') or ''))
                cb = Gtk.CheckButton()
                if not q.get('multiSelect'):
                    if group:
                        cb.set_group(group)
                    else:
                        group = cb
                row.add_prefix(cb)
                row.set_activatable_widget(cb)
                lst.append(row)
                checks.append((o.get('label', ''), cb))
            other = Adw.EntryRow(title='Autre réponse')
            lst.append(other)
            box.append(lst)
            self.picks.append((q, checks, other))
            self.append(box)
        row = Gtk.Box(spacing=8)
        send = Gtk.Button(label='Envoyer la réponse')
        send.add_css_class('suggested-action')
        send.connect('clicked', self._send_answers)
        row.append(send)
        skip = Gtk.Button(label='Ignorer')
        skip.add_css_class('flat')
        skip.connect('clicked', lambda _b: self.on_answer(self.ev['reqId'], 'deny', None, None))
        row.append(skip)
        self.append(row)

    def _send_answers(self, _b):
        answers = {}
        for q, checks, other in self.picks:
            vals = [l for l, cb in checks if cb.get_active()]
            if other.get_text().strip():
                vals.append(other.get_text().strip())
            if vals:
                answers[q.get('question', '')] = ', '.join(vals)
        if self.picks and not answers:
            return
        self.on_answer(self.ev['reqId'], 'allow', answers, None)

    def mark_done(self, decision):
        clear(self)
        self.remove_css_class('perm')
        self.add_css_class('permdone')
        tool = self.ev.get('tool')
        ok = decision in ('allow', 'always')
        if tool == 'AskUserQuestion':
            text = 'Réponse envoyée' if ok else 'Question ignorée'
        elif tool == 'ExitPlanMode':
            text = 'Plan approuvé' if ok else 'Plan non validé'
        else:
            text = {'allow': 'Autorisé', 'always': 'Toujours autorisé', 'deny': 'Refusé', 'cancel': 'Annulé'}.get(decision, decision)
            text += ' : ' + self.ev.get('label', '')
        h = Gtk.Box(spacing=8)
        h.append(icon('object-select-symbolic' if ok else 'window-close-symbolic', 'success' if ok else 'dim-label', size=14))
        h.append(lbl(text, 'dim-label', ellipsize=True))
        self.append(h)


def result_line(ev, on_copy=None):
    box = Gtk.Box(spacing=10, margin_top=2, margin_bottom=2)
    box.add_css_class('resultline')
    box.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))
    text = ('Terminé' if ev.get('ok') else 'Interrompu') + (f" en {dur(ev['dur'])}" if ev.get('dur') else '')
    if not ev.get('ok') and ev.get('err'):
        text += ' · ' + ev['err']
    l = lbl(text, 'caption', 'dim-label' if ev.get('ok') else 'error', ellipsize=True)
    l.set_max_width_chars(80)
    box.append(l)
    if on_copy and ev.get('ok'):
        b = Gtk.Button(icon_name='edit-copy-symbolic', tooltip_text='Copier la réponse', valign=Gtk.Align.CENTER)
        b.add_css_class('flat')
        b.add_css_class('tiny')
        b.connect('clicked', lambda _b: on_copy())
        box.append(b)
    box.append(Gtk.Separator(hexpand=True, valign=Gtk.Align.CENTER))
    return box


def error_box(text):
    b = Gtk.Box(spacing=10)
    b.add_css_class('errorbox')
    b.append(icon('dialog-warning-symbolic', 'error'))
    b.append(lbl(text, wrap=True, selectable=True))
    return b


def note(text):
    l = lbl(text, 'caption', 'dim-label', xalign=0.5)
    l.set_halign(Gtk.Align.CENTER)
    return l


def diff_dialog(parent, title, diffs, open_file=None):
    """Toutes les modifications d'un fichier pendant la session."""
    dlg = Adw.Dialog(title=title, content_width=820, content_height=640)
    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar()
    if open_file and diffs:
        b = Gtk.Button(label='Ouvrir dans VS Code')
        b.connect('clicked', lambda _b: open_file(diffs[0].get('path', '')))
        hb.pack_start(b)
    tv.add_top_bar(hb)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=12, margin_bottom=18, margin_start=16, margin_end=16)
    for i, d in enumerate(diffs, 1):
        add, rem = diff_counts(d)
        h = Gtk.Box(spacing=8)
        h.append(lbl(f'Modification {i}' if not d.get('new') else 'Création du fichier', 'heading'))
        h.append(lbl(counts_markup(add, rem), 'caption', markup=True))
        box.append(h)
        dv = DiffView(d, max_height=100000)
        dv.add_css_class('card')
        box.append(dv)
    sw.set_child(box)
    tv.set_content(sw)
    dlg.set_child(tv)
    dlg.present(parent)


# ---------------------------------------------------------------- zone de saisie

class Composer(Gtk.Box):
    """Zone de saisie : texte, pièces jointes, « / » commandes, « @ » fichiers, mode, modèle, réflexion."""

    PLACEHOLDER = 'Écris à Claude…   « / » commandes · « @ » fichiers · Maj+Tab mode'

    def __init__(self, window, hub, on_send, on_stop=None, with_project=False, placeholder=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.window = window
        self.hub = hub
        self.on_send = on_send
        self.on_stop = on_stop
        self.on_settings = None
        self.on_local_command = None
        self.get_session = lambda: None
        self.get_cwd = lambda: None
        self.attachments = []
        self._ctx = (0, 0)
        self.add_css_class('card')
        self.add_css_class('composer')

        self.att_box = Gtk.Box(spacing=6)
        self.att_box.set_visible(False)
        self.append(self.att_box)

        ov = Gtk.Overlay()
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(240)
        self.view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.view.add_css_class('composer-text')
        self.view.set_top_margin(6)
        self.view.set_bottom_margin(6)
        self.buf = self.view.get_buffer()
        sw.set_child(self.view)
        ov.set_child(sw)
        self.ph = lbl(placeholder or self.PLACEHOLDER, 'dim-label', 'placeholder', ellipsize=True)
        self.ph.set_halign(Gtk.Align.FILL)
        self.ph.set_valign(Gtk.Align.START)
        self.ph.set_can_target(False)
        ov.add_overlay(self.ph)
        self.append(ov)
        self.buf.connect('changed', self._changed)
        self.buf.connect('notify::cursor-position', lambda *_: self._complete())

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._key)
        self.view.add_controller(keys)
        self.view.connect('paste-clipboard', self._paste)
        focus = Gtk.EventControllerFocus()
        focus.connect('leave', lambda *_: GLib.timeout_add(150, lambda: (self.completer.hide(), False)[1]))
        self.view.add_controller(focus)

        row = Gtk.Box(spacing=2)
        att = Gtk.Button(icon_name='mail-attachment-symbolic',
                         tooltip_text='Joindre des fichiers ou des images (Ctrl+O)\nOu glisse-dépose, ou colle une image (Ctrl+V)')
        att.add_css_class('flat')
        att.connect('clicked', lambda _b: self.pick_files())
        row.append(att)
        self.mic = Gtk.ToggleButton(icon_name='audio-input-microphone-symbolic',
                                    tooltip_text='Dicter à la voix (Ctrl+Maj+M)\nUne petite fenêtre Chrome écoute ; le texte s’écrit ici')
        self.mic.add_css_class('flat')
        self.mic.add_css_class('micbtn')
        self.mic.connect('toggled', self._mic_toggled)
        row.append(self.mic)
        self.dictation = None
        self._dict_base = ''
        self.project = None
        if with_project:
            self.project = Gtk.DropDown()
            self.project.set_tooltip_text('Projet')
            self.project.add_css_class('flat')
            self.project.add_css_class('picker')
            row.append(self.project)
        self.mode = ModePicker(self._mode_changed)
        row.append(self.mode)
        self.model = ModelPicker(hub, self._model_changed)
        row.append(self.model)
        self.effort = EffortPicker(hub, self._effort_changed)
        row.append(self.effort)
        row.append(Gtk.Box(hexpand=True))
        self.ctx_btn = Gtk.MenuButton()
        self.ctx_btn.add_css_class('flat')
        self.ctx_btn.add_css_class('picker')
        cb = Gtk.Box(spacing=6)
        self.ring = ContextRing(15)
        cb.append(self.ring)
        self.ctx_lbl = lbl('', 'caption', 'numeric', 'dim-label')
        cb.append(self.ctx_lbl)
        self.ctx_btn.set_child(cb)
        self.ctx_pop = Gtk.Popover()
        self.ctx_btn.set_popover(self.ctx_pop)
        self.ctx_pop.connect('show', lambda _p: self._ctx_popover())
        self.ctx_btn.set_visible(False)
        row.append(self.ctx_btn)
        self.stop_btn = Gtk.Button(tooltip_text='Arrêter (Échap)')
        sb = Gtk.Box(spacing=6)
        sb.append(icon('media-playback-stop-symbolic', size=14))
        sb.append(Gtk.Label(label='Arrêter'))
        self.stop_btn.set_child(sb)
        self.stop_btn.set_visible(False)
        self.stop_btn.connect('clicked', lambda _b: self.on_stop and self.on_stop())
        row.append(self.stop_btn)
        self.send_btn = Gtk.Button(icon_name='go-up-symbolic', tooltip_text='Envoyer (Entrée)')
        self.send_btn.add_css_class('suggested-action')
        self.send_btn.add_css_class('circular')
        self.send_btn.set_sensitive(False)
        self.send_btn.set_margin_start(4)
        self.send_btn.connect('clicked', lambda _b: self.send())
        row.append(self.send_btn)
        self.append(row)

        self.completer = Completer(self, self._accept)

        dt = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        dt.connect('drop', self._drop)
        self.add_controller(dt)

    # -- dictée (Web Speech API via Chrome)
    def toggle_mic(self):
        self.mic.set_active(not self.mic.get_active())

    def _mic_toggled(self, b):
        if b.get_active():
            if self.dictation is not None:
                return
            from . import voice
            base = self.get_text()
            self._dict_base = base + (' ' if base and not base.endswith((' ', '\n')) else '')
            try:
                self.dictation = voice.start(self._dict_text, self._dict_end, env=self.hub.env())
            except Exception as e:
                b.set_active(False)
                if hasattr(self.window, 'toast'):
                    self.window.toast(str(e))
                return
            b.add_css_class('recording')
        elif self.dictation is not None:
            self.dictation.stop()      # la fenêtre de dictée se ferme et renvoie le texte final

    def _dict_text(self, final, interim):
        self.set_text(self._dict_base + final + (' ' + interim if final and interim else interim))
        self.buf.place_cursor(self.buf.get_end_iter())

    def _dict_end(self, send):
        self.dictation = None
        self.mic.remove_css_class('recording')
        if self.mic.get_active():
            self.mic.set_active(False)
        self.focus()
        if send and self.get_text().strip():
            self.send()

    # -- valeurs
    def get_text(self):
        return self.buf.get_text(self.buf.get_start_iter(), self.buf.get_end_iter(), False)

    def set_text(self, t):
        self.buf.set_text(t)

    def set_values(self, model, mode, effort):
        self.mode.set_value(mode)
        self.model.set_value(model, effort)
        self.effort.set_value(model, effort)

    def values(self):
        return self.model.model, self.mode.mode, self.effort.effort

    def _mode_changed(self, mode):
        if self.on_settings:
            self.on_settings(mode=mode)

    def _model_changed(self, model):
        eff = self.effort.effort
        self.effort.set_value(model, eff)
        if eff and eff not in self.effort.levels():
            self.effort.set_value(model, '')
        if self.on_settings:
            self.on_settings(model=model, effort=self.effort.effort)

    def _effort_changed(self, effort):
        if self.on_settings:
            self.on_settings(effort=effort)

    def set_busy(self, busy):
        self.stop_btn.set_visible(busy)

    def set_context(self, tokens, window):
        if not tokens or not window:
            self.ctx_btn.set_visible(False)
            return
        f = tokens / window
        self.ring.set_fraction(f)
        self.ctx_lbl.set_text(f'{round(f * 100)} %')
        self.ctx_btn.set_tooltip_text(f'Contexte utilisé : {fmt_tokens(tokens)} / {fmt_tokens(window)} tokens')
        self.ctx_btn.set_visible(True)
        self._ctx = (tokens, window)

    def _ctx_popover(self):
        tokens, window = self._ctx
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=8, margin_bottom=8, margin_start=8, margin_end=8)
        box.set_size_request(280, -1)
        box.append(lbl('Contexte de la conversation', 'heading'))
        bar = Gtk.ProgressBar()
        bar.set_fraction(tokens / window if window else 0)
        box.append(bar)
        box.append(lbl(f'{fmt_tokens(tokens)} utilisés sur {fmt_tokens(window)} tokens', 'dim-label'))
        t = lbl('Quand le contexte est plein, Claude résume automatiquement. Tu peux le faire maintenant pour repartir léger.',
                'caption', 'dim-label', wrap=True)
        t.set_max_width_chars(40)
        box.append(t)
        row = Gtk.Box(spacing=6)
        b = Gtk.Button(label='Compacter maintenant')
        b.connect('clicked', lambda _b: (self.ctx_pop.popdown(), self.on_send('/compact', [])))
        row.append(b)
        d = Gtk.Button(label='Détails')
        d.add_css_class('flat')
        d.connect('clicked', lambda _b: (self.ctx_pop.popdown(), self.on_send('/context', [])))
        row.append(d)
        box.append(row)
        self.ctx_pop.set_child(box)

    def _changed(self, *_a):
        has = bool(self.get_text().strip()) or bool(self.attachments)
        self.send_btn.set_sensitive(has)
        self.ph.set_visible(self.buf.get_char_count() == 0)

    def focus(self):
        self.view.grab_focus()

    # -- autocomplétion
    def _before_cursor(self):
        ins = self.buf.get_iter_at_mark(self.buf.get_insert())
        return self.buf.get_text(self.buf.get_start_iter(), ins, False)

    def _complete(self):
        if not self.view.has_focus():
            return
        before = self._before_cursor()
        m = re.match(r'^/(\S*)$', before)
        if m:
            q = m.group(1).lower()
            items = []
            for c in self.hub.commands_for(self.get_session()):
                n = c['name']
                if q and q not in n.lower():
                    continue
                items.append({'title': '/' + n, 'subtitle': short(c.get('description', ''), 70), 'hint': c.get('argumentHint', ''),
                              'icon': 'utilities-terminal-symbolic', 'insert': '/' + n + ' ', 'start': 0, 'mono': True,
                              'rank': (0 if n.lower().startswith(q) else 1, len(n))})
            items.sort(key=lambda x: x['rank'])
            self.completer.show(items[:40])
            return
        m = re.search(r'(?:^|\s)@([^\s@]*)$', before)
        cwd = self.get_cwd()
        if m and cwd:
            q = m.group(1)
            start = len(before) - len(q) - 1

            def got(files, q=q, start=start):
                if re.search(r'(?:^|\s)@([^\s@]*)$', self._before_cursor()):
                    items = [{'title': f, 'icon': 'x-office-document-symbolic', 'insert': '@' + f + ' ', 'start': start}
                             for f in rank_files(files, q)]
                    self.completer.show(items)
            project_files(cwd, got)
            return
        self.completer.hide()

    def _accept(self, item):
        before = self._before_cursor()
        self.buf.delete(self.buf.get_iter_at_offset(item['start']), self.buf.get_iter_at_offset(len(before)))
        self.buf.insert(self.buf.get_iter_at_offset(item['start']), item['insert'])
        self.completer.hide()
        self.view.grab_focus()

    # -- clavier / envoi
    def _key(self, _c, keyval, _code, state):
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if self.completer.visible:
            if keyval == Gdk.KEY_Down:
                self.completer.move(1)
                return True
            if keyval == Gdk.KEY_Up:
                self.completer.move(-1)
                return True
            if keyval in (Gdk.KEY_Tab, Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not shift:
                return self.completer.accept()
            if keyval == Gdk.KEY_Escape:
                self.completer.hide()
                return True
        if keyval == Gdk.KEY_ISO_Left_Tab or (keyval == Gdk.KEY_Tab and shift):
            name = self.mode.cycle()
            if hasattr(self.window, 'toast'):
                self.window.toast(f'Autorisations : {name}')
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and not shift:
            self.send()
            return True
        if keyval == Gdk.KEY_Escape and self.on_stop and self.stop_btn.get_visible():
            self.on_stop()
            return True
        return False

    def send(self):
        text = self.get_text().strip()
        if not text and not self.attachments:
            return
        m = re.match(r'^/(\w[\w:-]*)\s*$', text)
        if m and self.on_local_command and self.on_local_command(m.group(1)):
            self.buf.set_text('')
            return
        if self.on_send(text, list(self.attachments)) is False:
            return
        self.buf.set_text('')
        self.attachments.clear()
        self._render_atts()
        self.completer.hide()

    # -- pièces jointes
    def add_files(self, paths):
        for p in paths:
            if p and os.path.isfile(p) and not any(a['path'] == p for a in self.attachments):
                self.attachments.append(attachment_for(p))
        self._render_atts()

    def _remove_att(self, a):
        self.attachments = [x for x in self.attachments if x is not a]
        self._render_atts()

    def _render_atts(self):
        clear(self.att_box)
        for a in self.attachments:
            if a['kind'] == 'image':
                ov = Gtk.Overlay()
                ov.set_child(thumb(a['path'], 72, 54, a['name']))
                x = Gtk.Button(icon_name='window-close-symbolic', tooltip_text='Retirer', halign=Gtk.Align.END, valign=Gtk.Align.START)
                x.add_css_class('osd')
                x.add_css_class('circular')
                x.add_css_class('tiny')
                x.connect('clicked', lambda _b, a=a: self._remove_att(a))
                ov.add_overlay(x)
                self.att_box.append(ov)
            else:
                self.att_box.append(file_chip(a, self._remove_att))
        self.att_box.set_visible(bool(self.attachments))
        self._changed()

    def pick_files(self):
        d = Gtk.FileDialog(title='Joindre des fichiers')

        def done(dlg, res):
            try:
                files = dlg.open_multiple_finish(res)
            except GLib.Error:
                return
            self.add_files([files.get_item(i).get_path() for i in range(files.get_n_items())])
        d.open_multiple(self.window, None, done)

    def _drop(self, _t, value, _x, _y):
        self.add_files([f.get_path() for f in value.get_files()])
        return True

    def _paste(self, view):
        cb = view.get_clipboard()
        fmts = cb.get_formats()
        if fmts.contain_gtype(Gdk.FileList.__gtype__):
            view.stop_emission_by_name('paste-clipboard')

            def got(c, res):
                try:
                    v = c.read_value_finish(res)
                    self.add_files([f.get_path() for f in v.get_files()])
                except GLib.Error:
                    pass
            cb.read_value_async(Gdk.FileList.__gtype__, GLib.PRIORITY_DEFAULT, None, got)
        elif fmts.contain_gtype(Gdk.Texture.__gtype__) and not fmts.contain_mime_type('text/plain'):
            view.stop_emission_by_name('paste-clipboard')

            def got_tex(c, res):
                try:
                    tex = c.read_texture_finish(res)
                except GLib.Error:
                    return
                os.makedirs(CACHE_DIR, exist_ok=True)
                path = os.path.join(CACHE_DIR, time.strftime('capture-%Y%m%d-%H%M%S.png'))
                tex.save_to_png(path)
                self.add_files([path])
            cb.read_texture_async(None, got_tex)


# ---------------------------------------------------------------- miniatures (galerie d'images)

class Thumbs:
    """Miniatures calculées hors du fil de l'interface et gardées en mémoire (une grosse capture
    décodée en taille réelle à chaque rafraîchissement du panneau ferait ramer)."""

    def __init__(self):
        self.tex = {}
        self.busy = set()
        self.waiting = []

    def get(self, path, on_ready):
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return None
        if key in self.tex:
            return self.tex[key]
        if key not in self.busy:
            self.busy.add(key)
            import threading

            def work():
                pb = None
                try:
                    from gi.repository import GdkPixbuf
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 320, 240, True)
                except Exception:
                    pb = None
                GLib.idle_add(done, pb)

            def done(pb):
                self.busy.discard(key)
                self.tex[key] = Gdk.Texture.new_for_pixbuf(pb) if pb else False
                if len(self.tex) > 400:
                    self.tex.pop(next(iter(self.tex)))
                on_ready()
                return False
            threading.Thread(target=work, daemon=True).start()
        return None


THUMBS = Thumbs()
IMG_HOW = {'regardée': ('Claude l’a regardée', 'view-reveal-symbolic'), 'montrée': ('Montrée dans la réponse', 'image-x-generic-symbolic'),
           'créée': ('Créée par Claude', 'document-new-symbolic'), 'commande': ('Produite par une commande', 'utilities-terminal-symbolic'),
           'capture': ('Capture d’un outil', 'camera-photo-symbolic'), 'jointe': ('Jointe par toi', 'mail-attachment-symbolic')}


def gallery(images, on_open, on_ready, limit=24):
    """Grille de miniatures, les plus récentes d'abord."""
    fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, min_children_per_line=1, max_children_per_line=3, homogeneous=True)
    fb.set_column_spacing(6)
    fb.set_row_spacing(6)
    for im in list(reversed(images))[:limit]:
        b = Gtk.Button()
        b.add_css_class('flat')
        b.add_css_class('galleryitem')
        ov = Gtk.Overlay()
        tex = THUMBS.get(im['path'], on_ready)
        if tex:
            pic = Gtk.Picture.new_for_paintable(tex)
            pic.set_content_fit(Gtk.ContentFit.COVER)
            pic.set_can_shrink(True)
        else:
            pic = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
            pic.append(Gtk.Spinner(spinning=tex is None) if tex is None else icon('image-missing-symbolic', 'dim-label'))
        pic.set_size_request(-1, 74)
        ov.set_child(pic)
        how, ic = IMG_HOW.get(im['how'], (im['how'], 'image-x-generic-symbolic'))
        badge = icon(ic, 'gallerybadge', 'how-' + im['how'].replace('é', 'e'), size=12)
        badge.set_halign(Gtk.Align.START)
        badge.set_valign(Gtk.Align.END)
        ov.add_overlay(badge)
        b.set_child(ov)
        b.set_tooltip_text(f"{os.path.basename(im['path'])}\n{how}\n{tilde(im['path'])}")
        b.connect('clicked', lambda _b, p=im['path']: on_open(p))
        fb.append(b)
    return fb


# ---------------------------------------------------------------- panneau d'activité

def group(title, desc=None):
    g = Adw.PreferencesGroup(title=title)
    if desc:
        g.set_description(desc)
    return g


class ActivityPanel(Gtk.Box):
    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.app = app
        self.sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22, margin_top=12, margin_bottom=18, margin_start=12, margin_end=12)
        self.sw.set_child(self.inner)
        self.append(self.sw)
        self._pending = False
        self.session = None

    def show(self, s):
        self.session = s
        self.refresh()

    def refresh(self):
        if not self._pending:
            self._pending = True
            GLib.timeout_add(120, self._render)

    def _render(self):
        self._pending = False
        clear(self.inner)
        if self.session and self.session.id in self.app.hub.sessions:
            self._session(self.session)
        else:
            self._global()
        return False

    def _agents_list(self, items):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for a, origin in items:
            box.append(AgentCard(a, origin=origin))
        return box

    def _empty(self, text):
        return lbl(text, 'dim-label', wrap=True)

    def _global(self):
        hub = self.app.hub
        all_ = list(hub.sessions.values())
        waiting = [s for s in all_ if s.status == 'waiting']
        if waiting:
            g = group('À toi de jouer')
            for s in waiting:
                r = Adw.ActionRow(title=GLib.markup_escape_text(s.title),
                                  subtitle=GLib.markup_escape_text(hub.project_name(s.cwd) + ' · ' + s.activity))
                r.add_prefix(Dot('waiting'))
                r.add_suffix(icon('go-next-symbolic', 'dim-label'))
                r.set_activatable(True)
                r.connect('activated', lambda _r, s=s: self.app.win.open_session(s))
                g.add(r)
            self.inner.append(g)
        running = [(a, f'{hub.project_name(s.cwd)} · {s.title}') for s in all_ for a in s.agents.values() if a['status'] == 'running']
        g = group('Agents actifs')
        g.add(self._agents_list(running) if running else self._empty(
            'Aucun agent en cours. Pour une grosse tâche, demande à Claude de la répartir entre plusieurs agents en parallèle.'))
        self.inner.append(g)
        done = sorted([(a, hub.project_name(s.cwd)) for s in all_ for a in s.agents.values() if a['status'] != 'running' and a.get('ended')],
                      key=lambda x: -(x[0]['ended'] or 0))[:6]
        if done:
            g = group('Terminés récemment')
            g.add(self._agents_list(done))
            self.inner.append(g)
        acc = hub.meta.get('account') or {}
        if acc:
            g = group('Compte')
            r = Adw.ActionRow(title=GLib.markup_escape_text(acc.get('subscriptionType') or 'Claude'),
                              subtitle=GLib.markup_escape_text(acc.get('email') or ''))
            r.add_prefix(icon('avatar-default-symbolic', 'dim-label'))
            g.add(r)
            self.inner.append(g)

    def _file_changes(self, s):
        out = {}
        for e in s.events:
            if e.get('k') == 'tool' and e.get('diff'):
                out.setdefault(e['diff'].get('path', ''), []).append(e['diff'])
        return out

    def _session(self, s):
        hub = self.app.hub
        g = group('Progression')
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class('card')
        card.add_css_class('padded')
        top = Gtk.Box(spacing=8)
        top.append(Dot(s.status))
        top.append(lbl(STATUS[s.status], 'heading'))
        top.append(Gtk.Box(hexpand=True))
        t = lbl('', 'dim-label', 'numeric')
        ticker().label(t, s.turn_start)
        top.append(t)
        card.append(top)
        if s.status != 'idle' and s.activity:
            card.append(lbl(s.activity, 'dim-label', wrap=True, lines=2, ellipsize=True))
        agents = list(s.agents.values())
        todos = s.todos or []
        if s.status == 'running' and not agents and not todos:
            card.append(progress())
        if todos:
            n_done = sum(1 for x in todos if x.get('status') == 'completed')
            card.append(self._bar_row('Tâches', n_done, len(todos)))
            tl = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            for x in todos:
                st = x.get('status')
                r = Gtk.Box(spacing=8)
                r.append(icon('checkbox-checked-symbolic' if st == 'completed' else ('content-loading-symbolic' if st == 'in_progress' else 'checkbox-symbolic'),
                              'success' if st == 'completed' else ('accent' if st == 'in_progress' else 'dim-label'), size=14))
                txt = x.get('activeForm') if st == 'in_progress' and x.get('activeForm') else x.get('content', '')
                r.append(lbl(txt, 'dim-label' if st == 'completed' else '', wrap=True))
                tl.append(r)
            card.append(tl)
        if agents:
            n_done = sum(1 for a in agents if a['status'] != 'running')
            card.append(self._bar_row('Agents terminés', n_done, len(agents)))
        if s.ctx_tokens and s.ctx_window:
            card.append(self._bar_row('Contexte utilisé', s.ctx_tokens, s.ctx_window,
                                      text=f'{fmt_tokens(s.ctx_tokens)} / {fmt_tokens(s.ctx_window)}', plain=True))
        g.add(card)
        self.inner.append(g)
        if s.images:
            g = group(f'Images · {len(s.images)}', 'Tout ce que Claude a regardé, montré ou produit')
            g.add(gallery(s.images, self._open_image, self.refresh))
            self.inner.append(g)
        running = sum(1 for a in agents if a['status'] == 'running')
        g = group('Agents en parallèle', f'{running} en cours' if running else None)
        agents.sort(key=lambda a: (a['status'] != 'running', -(a.get('started') or 0)))
        g.add(self._agents_list([(a, None) for a in agents]) if agents else self._empty('Aucun agent pour l’instant.'))
        self.inner.append(g)
        changes = self._file_changes(s)
        g = group('Fichiers modifiés')
        paths = list(dict.fromkeys(list(changes) + list(s.files)))
        if paths:
            for f in paths:
                diffs = changes.get(f, [])
                add = rem = 0
                for d in diffs:
                    a_, r_ = diff_counts(d)
                    add += a_
                    rem += r_
                r = Adw.ActionRow(title=GLib.markup_escape_text(os.path.basename(f)),
                                  subtitle=GLib.markup_escape_text(os.path.dirname(rel(s.cwd, f))))
                r.set_tooltip_text(f'{f}\nCliquer pour voir les modifications')
                if add or rem:
                    r.add_suffix(lbl(counts_markup(add, rem), 'caption', markup=True))
                ob = Gtk.Button(icon_name='text-editor-symbolic', tooltip_text='Ouvrir dans VS Code', valign=Gtk.Align.CENTER)
                ob.add_css_class('flat')
                ob.connect('clicked', lambda _b, f=f: self.app.open_path(f, 'code'))
                r.add_suffix(ob)
                r.set_activatable(True)
                if diffs:
                    r.connect('activated', lambda _r, f=f, diffs=diffs: diff_dialog(self.app.win, os.path.basename(f), diffs,
                                                                                  lambda p: self.app.open_path(p, 'code')))
                else:
                    r.connect('activated', lambda _r, f=f: self.app.win.open_file(f))
                g.add(r)
        else:
            g.add(self._empty('Aucun fichier modifié.'))
        self.inner.append(g)
        g = group('Session')
        info = hub.model_info(s.model or 'default') or {}
        model_name = info.get('displayName') or s.real_model or s.model or 'Par défaut'
        if (s.model or 'default') == 'default':
            res = default_model_name(info)
            model_name = f'Par défaut ({res})' if res else 'Par défaut'
        rows = [('Modèle', model_name), ('Réflexion', effort_label(s.effort)),
                ('Autorisations', next((m[1] for m in MODES if m[0] == s.mode), s.mode)),
                ('Coût estimé', money(s.cost)), ('Dossier', tilde(s.cwd))]
        if getattr(s, 'workdir', None) and s.workdir != s.cwd:
            rows.append(('Travaille dans', tilde(s.workdir)))
        for k, v in rows:
            r = Adw.ActionRow(title=k)
            r.add_css_class('property')
            v_l = lbl(str(v), 'dim-label', ellipsize=True)
            v_l.set_max_width_chars(24)
            v_l.set_tooltip_text(str(v))
            r.add_suffix(v_l)
            g.add(r)
        if s.claude_id:
            r = Adw.ActionRow(title='Identifiant')
            r.add_suffix(lbl(s.claude_id[:8] + '…', 'dim-label', 'monospace'))
            cb = Gtk.Button(icon_name='edit-copy-symbolic', tooltip_text='Copier l’identifiant (pour « claude --resume »)', valign=Gtk.Align.CENTER)
            cb.add_css_class('flat')
            cb.connect('clicked', lambda _b: (copy_text(s.claude_id), self.app.win.toast('Identifiant copié')))
            r.add_suffix(cb)
            g.add(r)
        self.inner.append(g)

    def _open_image(self, path):
        win = self.app.win
        if hasattr(win, 'open_file'):
            win.open_file(path)
        else:
            self.app.open_path(path, 'folder')

    def _bar_row(self, title, n, total, text=None, plain=False):
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        h = Gtk.Box()
        h.append(lbl(title, 'caption', 'dim-label'))
        h.append(Gtk.Box(hexpand=True))
        h.append(lbl(text or f'{n}/{total}', 'caption', 'dim-label', 'numeric'))
        b.append(h)
        bar = Gtk.ProgressBar()
        bar.add_css_class('thin')
        bar.set_fraction(n / total if total else 0)
        if n == total and not plain:
            bar.add_css_class('success')
        b.append(bar)
        return b
