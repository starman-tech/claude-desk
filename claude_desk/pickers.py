"""Sélecteurs (modèle, mode), autocomplétion « / » et « @ », diffs, jauge de contexte."""
import difflib
import math
import os
import subprocess
import threading
import time

from gi.repository import GLib, Gtk, Pango

from .backend import EFFORTS, MODES, effort_label


def _lbl(text='', *css, xalign=0.0, ellipsize=False):
    w = Gtk.Label(label=text, xalign=xalign)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
    for c in css:
        if c:
            w.add_css_class(c)
    return w


# ================================================================ diffs

def diff_lines(diff):
    """-> liste de (type, texte) ; type ∈ ' ', '+', '-', '@'"""
    out = []
    for i, (old, new) in enumerate((diff or {}).get('hunks') or []):
        ol, nl = (old or '').splitlines(), (new or '').splitlines()
        if i and out and out[-1][0] != '@':
            out.append(('@', '⋯'))
        if not ol:
            out += [('+', l) for l in nl]
            continue
        for l in list(difflib.unified_diff(ol, nl, lineterm='', n=3))[2:]:
            if l.startswith('@@'):
                if out and out[-1][0] != '@':
                    out.append(('@', '⋯'))
            else:
                out.append((l[:1] or ' ', l[1:]))
    return out


def diff_counts(diff):
    add = rem = 0
    for k, _ in diff_lines(diff):
        if k == '+':
            add += 1
        elif k == '-':
            rem += 1
    return add, rem


def counts_markup(add, rem):
    parts = []
    if add:
        parts.append(f'<span foreground="#2ea043">+{add}</span>')
    if rem:
        parts.append(f'<span foreground="#e5534b">−{rem}</span>')
    return ' '.join(parts)


class DiffView(Gtk.ScrolledWindow):
    MAX = 800

    def __init__(self, diff, max_height=380):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.AUTOMATIC, vscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
        self.set_propagate_natural_height(True)
        self.set_max_content_height(max_height)
        self.add_css_class('diffview')
        tv = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE)
        tv.add_css_class('difftext')
        tv.set_top_margin(6)
        tv.set_bottom_margin(6)
        tv.set_left_margin(0)
        buf = tv.get_buffer()
        buf.create_tag('add', paragraph_background='rgba(46,160,67,0.16)')
        buf.create_tag('rem', paragraph_background='rgba(229,83,75,0.16)')
        buf.create_tag('sep', foreground='#888888', justification=Gtk.Justification.LEFT)
        buf.create_tag('gadd', foreground='#2ea043', weight=Pango.Weight.BOLD)
        buf.create_tag('grem', foreground='#e5534b', weight=Pango.Weight.BOLD)
        lines = diff_lines(diff)
        cut = len(lines) > self.MAX
        it = buf.get_end_iter()
        for k, text in lines[:self.MAX]:
            tag = {'+': 'add', '-': 'rem', '@': 'sep'}.get(k)
            gut = {'+': ' + ', '-': ' − ', '@': '   '}.get(k, '   ')
            gtag = {'+': 'gadd', '-': 'grem'}.get(k)
            start = it.get_offset()
            if gtag:
                buf.insert_with_tags_by_name(it, gut, gtag)
            else:
                buf.insert(it, gut)
            buf.insert(it, text + ' \n')
            if tag:
                s = buf.get_iter_at_offset(start)
                buf.apply_tag_by_name(tag, s, buf.get_end_iter())
        if cut:
            buf.insert_with_tags_by_name(it, f'   … {len(lines) - self.MAX} lignes de plus\n', 'sep')
        if not lines:
            buf.insert_with_tags_by_name(it, '   (aucune différence)\n', 'sep')
        self.set_child(tv)
        n = min(len(lines), self.MAX) + (1 if cut or not lines else 0)
        self.set_min_content_height(min(max_height, n * 19 + 14))


# ================================================================ jauge de contexte

class ContextRing(Gtk.DrawingArea):
    def __init__(self, size=16):
        super().__init__()
        self.set_content_width(size)
        self.set_content_height(size)
        self.frac = 0.0
        self.set_draw_func(self._draw)

    def set_fraction(self, f):
        self.frac = max(0.0, min(1.0, f or 0))
        self.queue_draw()

    def _draw(self, _a, cr, w, h):
        c = self.get_color()
        r = min(w, h) / 2 - 1.5
        cx, cy = w / 2, h / 2
        cr.set_line_width(2.6)
        cr.set_source_rgba(c.red, c.green, c.blue, 0.18)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        if self.frac > 0:
            if self.frac > 0.85:
                cr.set_source_rgba(0.9, 0.33, 0.29, 1)
            elif self.frac > 0.6:
                cr.set_source_rgba(0.85, 0.6, 0.15, 1)
            else:
                cr.set_source_rgba(c.red, c.green, c.blue, 0.75)
            cr.arc(cx, cy, r, -math.pi / 2, -math.pi / 2 + 2 * math.pi * self.frac)
            cr.stroke()


def fmt_tokens(n):
    if n >= 1_000_000:
        return f'{n / 1_000_000:.1f} M'.replace('.0 M', ' M')
    if n >= 1000:
        return f'{n / 1000:.0f} k'
    return str(n)


# ================================================================ sélecteur de modèle

class ModelPicker(Gtk.MenuButton):
    def __init__(self, hub, on_change):
        super().__init__()
        self.hub = hub
        self.on_change = on_change
        self.model = ''
        self.effort = ''
        self.add_css_class('flat')
        self.add_css_class('picker')
        self.set_tooltip_text('Modèle et effort de réflexion')
        box = Gtk.Box(spacing=6)
        self.name = _lbl('', ellipsize=True)
        self.name.set_max_width_chars(16)
        box.append(self.name)
        self.eff = _lbl('', 'dim-label')
        box.append(self.eff)
        box.append(Gtk.Image.new_from_icon_name('pan-down-symbolic'))
        self.set_child(box)
        self.pop = Gtk.Popover()
        self.pop.add_css_class('menu-pop')
        self.set_popover(self.pop)
        self.pop.connect('show', lambda _p: self._build())
        self._label()

    def set_value(self, model, effort):
        self.model = model or ''
        self.effort = effort or ''
        self._label()

    def _info(self):
        return self.hub.model_info(self.model or 'default')

    def _label(self):
        info = self._info()
        name = info.get('displayName') if info else (self.model or 'Par défaut')
        if (self.model or 'default') == 'default' and info:
            name = 'Par défaut'
            res = info.get('description', '').split('·')[0].strip()
            if res:
                name = f'Par défaut ({res})'
        self.name.set_text(name)
        self.eff.set_visible(False)

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        box.set_size_request(340, -1)
        box.append(_lbl('Modèle', 'heading', 'pophead'))
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(380)
        lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lst.add_css_class('boxed-list')
        cur = self.model or 'default'
        main_vals = {'default', 'opus', 'sonnet', 'haiku', 'fable'}
        models = self.hub.models()
        first = [m for m in models if m.get('value') in main_vals]
        other = [m for m in models if m.get('value') not in main_vals]
        for m in first + other:
            r = Gtk.ListBoxRow()
            rb = Gtk.Box(spacing=10, margin_top=7, margin_bottom=7, margin_start=10, margin_end=10)
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            col.append(_lbl('Par défaut (recommandé)' if m.get('value') == 'default' else (m.get('displayName') or m.get('value')), 'modelname'))
            if m.get('description'):
                d = _lbl(m['description'], 'caption', 'dim-label', ellipsize=True)
                col.append(d)
            rb.append(col)
            chk = Gtk.Image.new_from_icon_name('object-select-symbolic')
            chk.set_opacity(1 if m.get('value') == cur else 0)
            rb.append(chk)
            r.set_child(rb)
            r.value = m.get('value')
            if other and m is other[0]:
                r.add_css_class('sep-above')
            lst.append(r)
        lst.connect('row-activated', self._pick)
        sw.set_child(lst)
        box.append(sw)
        self.pop.set_child(box)

    def _pick(self, _l, row):
        self.model = '' if row.value == 'default' else row.value
        self._label()
        self.on_change(self.model)
        self.pop.popdown()


EFFORT_DESC = {'': 'Le modèle choisit selon la difficulté', 'low': 'Rapide, pour les tâches simples',
               'medium': 'Équilibré', 'high': 'Réfléchit davantage', 'xhigh': 'Pour les problèmes difficiles',
               'max': 'Réflexion la plus intense, plus lent'}


class EffortPicker(Gtk.MenuButton):
    """Intensité de réflexion (effort), limitée à ce que le modèle choisi accepte."""

    def __init__(self, hub, on_change):
        super().__init__()
        self.hub = hub
        self.on_change = on_change
        self.effort = ''
        self.model = ''
        self.add_css_class('flat')
        self.add_css_class('picker')
        box = Gtk.Box(spacing=6)
        box.append(_lbl('Réflexion', 'dim-label'))
        self.name = _lbl('')
        box.append(self.name)
        box.append(Gtk.Image.new_from_icon_name('pan-down-symbolic'))
        self.set_child(box)
        self.pop = Gtk.Popover()
        self.set_popover(self.pop)
        self.pop.connect('show', lambda _p: self._build())
        self._label()

    def levels(self):
        info = self.hub.model_info(self.model or 'default') or {}
        return info.get('supportedEffortLevels') or []

    def set_value(self, model, effort):
        self.model = model or ''
        self.effort = effort or ''
        self.set_visible(bool(self.levels()))
        self._label()

    def _label(self):
        self.name.set_text(effort_label(self.effort))
        self.set_tooltip_text(f'Intensité de réflexion : {effort_label(self.effort)}\n{EFFORT_DESC.get(self.effort, "")}')

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        box.set_size_request(300, -1)
        box.append(_lbl('Intensité de réflexion', 'heading', 'pophead'))
        lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lst.add_css_class('boxed-list')
        lv = self.levels()
        for key, name in EFFORTS:
            if key and key not in lv:
                continue
            r = Gtk.ListBoxRow()
            rb = Gtk.Box(spacing=10, margin_top=7, margin_bottom=7, margin_start=10, margin_end=10)
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            col.append(_lbl(name))
            col.append(_lbl(EFFORT_DESC.get(key, ''), 'caption', 'dim-label'))
            rb.append(col)
            chk = Gtk.Image.new_from_icon_name('object-select-symbolic')
            chk.set_opacity(1 if key == self.effort else 0)
            rb.append(chk)
            r.set_child(rb)
            r.value = key
            lst.append(r)
        lst.connect('row-activated', self._pick)
        box.append(lst)
        self.pop.set_child(box)

    def _pick(self, _l, row):
        self.effort = row.value
        self._label()
        self.on_change(self.effort)
        self.pop.popdown()


# ================================================================ sélecteur de mode

MODE_ICON = {'default': 'dialog-question-symbolic', 'acceptEdits': 'document-edit-symbolic', 'auto': 'emblem-system-symbolic',
             'plan': 'view-list-bullet-symbolic', 'bypassPermissions': 'dialog-warning-symbolic'}


class ModePicker(Gtk.MenuButton):
    def __init__(self, on_change):
        super().__init__()
        self.on_change = on_change
        self.mode = 'default'
        self.add_css_class('flat')
        self.add_css_class('picker')
        box = Gtk.Box(spacing=6)
        self.icon = Gtk.Image()
        box.append(self.icon)
        self.name = _lbl('')
        box.append(self.name)
        box.append(Gtk.Image.new_from_icon_name('pan-down-symbolic'))
        self.set_child(box)
        self.pop = Gtk.Popover()
        self.set_popover(self.pop)
        self.pop.connect('show', lambda _p: self._build())
        self._label()

    def set_value(self, mode):
        self.mode = mode or 'default'
        self._label()

    def _label(self):
        m = next((x for x in MODES if x[0] == self.mode), MODES[0])
        self.name.set_text(m[1])
        self.icon.set_from_icon_name(MODE_ICON.get(m[0], 'dialog-question-symbolic'))
        self.set_tooltip_text(f'Autorisations : {m[2]}\nMaj+Tab pour changer')
        if m[0] == 'bypassPermissions':
            self.add_css_class('danger')
        else:
            self.remove_css_class('danger')

    def _build(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        box.set_size_request(320, -1)
        box.append(_lbl('Autorisations', 'heading', 'pophead'))
        lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lst.add_css_class('boxed-list')
        for key, name, desc in MODES:
            r = Gtk.ListBoxRow()
            rb = Gtk.Box(spacing=10, margin_top=7, margin_bottom=7, margin_start=10, margin_end=10)
            rb.append(Gtk.Image.new_from_icon_name(MODE_ICON.get(key)))
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            col.append(_lbl(name, 'error' if key == 'bypassPermissions' else ''))
            dl = _lbl(desc, 'caption', 'dim-label')
            dl.set_wrap(True)
            dl.set_max_width_chars(36)
            col.append(dl)
            rb.append(col)
            chk = Gtk.Image.new_from_icon_name('object-select-symbolic')
            chk.set_opacity(1 if key == self.mode else 0)
            rb.append(chk)
            r.set_child(rb)
            r.value = key
            lst.append(r)
        lst.connect('row-activated', lambda _l, r: self._set(r.value, close=True))
        box.append(lst)
        self.pop.set_child(box)

    def _set(self, key, close=False):
        self.mode = key
        self._label()
        self.on_change(key)
        if close:
            self.pop.popdown()

    def cycle(self):
        keys = [m[0] for m in MODES if m[0] != 'bypassPermissions']
        i = keys.index(self.mode) if self.mode in keys else -1
        self._set(keys[(i + 1) % len(keys)])
        return next(m[1] for m in MODES if m[0] == self.mode)


# ================================================================ index des fichiers (pour « @ »)

_FILES = {}
SKIP = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'dist', 'build', '.next', 'target', '.cache', '.idea', '.mypy_cache'}


def project_files(cwd, cb):
    ent = _FILES.get(cwd)
    if ent and time.time() - ent[0] < 60:
        cb(ent[1])
        return

    def work():
        files = []
        try:
            out = subprocess.run(['git', '-C', cwd, 'ls-files', '-co', '--exclude-standard'], capture_output=True, timeout=5)
            if out.returncode == 0:
                files = [l for l in out.stdout.decode('utf-8', 'replace').split('\n') if l][:30000]
        except Exception:
            pass
        if not files:
            base = len(cwd) + 1
            for root, dirs, names in os.walk(cwd):
                dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith('.')]
                for n in names:
                    files.append(os.path.join(root, n)[base:])
                if len(files) > 20000:
                    break
        _FILES[cwd] = (time.time(), files)
        GLib.idle_add(lambda: (cb(files), False)[1])
    threading.Thread(target=work, daemon=True).start()


def rank_files(files, q, limit=40):
    q = q.lower()
    if not q:
        return sorted(files, key=lambda f: (f.count('/'), f))[:limit]
    scored = []
    for f in files:
        fl = f.lower()
        b = os.path.basename(fl)
        if q in fl:
            score = (0 if b.startswith(q) else 1 if q in b else 2, len(f))
            scored.append((score, f))
    scored.sort()
    return [f for _, f in scored[:limit]]


# ================================================================ autocomplétion

class Completer:
    """Popover de suggestions au-dessus de la zone de saisie."""

    def __init__(self, anchor, on_accept):
        self.on_accept = on_accept
        self.pop = Gtk.Popover(autohide=False, has_arrow=False, position=Gtk.PositionType.TOP)
        self.pop.add_css_class('completer')
        self.pop.set_parent(anchor)
        self.pop.set_halign(Gtk.Align.START)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(300)
        sw.set_size_request(460, -1)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE)
        self.list.connect('row-activated', lambda _l, r: self.on_accept(r.item))
        sw.set_child(self.list)
        self.sw = sw
        self.pop.set_child(sw)
        self.items = []

    @property
    def visible(self):
        return self.pop.get_visible()

    def show(self, items, title=None):
        self.items = items
        c = self.list.get_first_child()
        while c:
            n = c.get_next_sibling()
            self.list.remove(c)
            c = n
        if not items:
            self.hide()
            return
        for it in items:
            r = Gtk.ListBoxRow()
            b = Gtk.Box(spacing=10, margin_top=5, margin_bottom=5, margin_start=8, margin_end=8)
            b.append(Gtk.Image.new_from_icon_name(it.get('icon', 'system-run-symbolic')))
            t = _lbl(it['title'], 'monospace' if it.get('mono') else '', ellipsize=True)
            t.set_max_width_chars(34)
            b.append(t)
            if it.get('hint'):
                b.append(_lbl(it['hint'], 'dim-label', 'caption'))
            if it.get('subtitle'):
                s = _lbl(it['subtitle'], 'dim-label', 'caption', ellipsize=True)
                s.set_hexpand(True)
                s.set_xalign(1)
                b.append(s)
            r.set_child(b)
            r.item = it
            self.list.append(r)
        self.list.select_row(self.list.get_row_at_index(0))
        if not self.pop.get_visible():
            self.pop.popup()

    def hide(self):
        if self.pop.get_visible():
            self.pop.popdown()

    def move(self, d):
        r = self.list.get_selected_row()
        i = (r.get_index() if r else -1) + d
        i = max(0, min(len(self.items) - 1, i))
        row = self.list.get_row_at_index(i)
        if row:
            self.list.select_row(row)
            adj = self.sw.get_vadjustment()
            h = row.get_height() or 30
            top = i * h
            if top < adj.get_value():
                adj.set_value(top)
            elif top + h > adj.get_value() + adj.get_page_size():
                adj.set_value(top + h - adj.get_page_size())

    def accept(self):
        r = self.list.get_selected_row()
        if r:
            self.on_accept(r.item)
            return True
        return False
