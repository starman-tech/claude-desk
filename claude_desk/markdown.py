"""Rendu Markdown -> widgets GTK natifs : texte, code, tableaux, images, mini-interfaces (blocs ```ui)."""
import hashlib
import json
import os
import re
import threading
import urllib.parse
import urllib.request

from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from .backend import CACHE_DIR


def esc(s):
    return GLib.markup_escape_text(s, -1)


_CODE = re.compile(r'`([^`\n]+)`')


def inline(s):
    codes = []

    def keep(m):
        codes.append(m.group(1))
        return f'{len(codes) - 1}'

    s = _CODE.sub(keep, s)
    s = esc(s)
    s = re.sub(r'\*\*([^*\n]+?)\*\*', r'<b>\1</b>', s)
    s = re.sub(r'__([^_\n]+?)__', r'<b>\1</b>', s)
    s = re.sub(r'(^|[\s(])\*([^*\n]+?)\*(?=[\s).,;:!?]|$)', r'\1<i>\2</i>', s)
    s = re.sub(r'~~([^~\n]+?)~~', r'<s>\1</s>', s)
    s = re.sub(r'!?\[([^\]\n]+)\]\(([^)\s]+)\)', lambda m: f'<a href="{m.group(2).replace(chr(34), "&quot;")}">{m.group(1)}</a>', s)
    s = re.sub(r'(^|\s)(https?://[^\s<]+[^\s<.,;:!?)])', lambda m: f'{m.group(1)}<a href="{m.group(2)}">{m.group(2)}</a>', s)
    def code(mm):
        c = codes[int(mm.group(1))]
        span = f'<span font_family="monospace" background="#888888" bgalpha="22%"> {esc(c)} </span>'
        before = s[:mm.start()]
        if before.count('<a ') > before.count('</a>'):   # déjà dans un lien : pas de lien imbriqué
            return span
        return f'<a href="copy:{urllib.parse.quote(c, safe="")}" title="Cliquer pour copier">{span}</a>'
    s = re.sub('(\\d+)', code, s)
    return s


_LINK_TAGS = re.compile(r'</?a\b[^>]*>')
TOAST = None   # fonction toast(texte) de la fenêtre, posée au démarrage


def copy_to_clipboard(text, what='Copié'):
    Gdk.Display.get_default().get_clipboard().set_content(Gdk.ContentProvider.new_for_value(text))
    if TOAST:
        TOAST(f'{what} : {text if len(text) <= 60 else text[:57] + "…"}' if what == 'Copié' else what)


def _copy_link(_lbl, uri):
    if uri.startswith('copy:'):
        copy_to_clipboard(urllib.parse.unquote(uri[5:]))
        return True
    return False


def _label(markup, css=(), plain=None):
    lbl = Gtk.Label(xalign=0, wrap=True, selectable=True)
    lbl.connect('activate-link', _copy_link)
    lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    try:
        # Pango ne connaît pas <a> (c'est GtkLabel qui gère les liens) : on vérifie le reste sans eux
        Pango.parse_markup(_LINK_TAGS.sub('', markup), -1, '\0')
        lbl.set_markup(markup)
    except GLib.Error:
        lbl.set_text(plain if plain is not None else re.sub(r'<[^>]+>', '', markup))
    for c in css:
        lbl.add_css_class(c)
    lbl.set_can_focus(False)
    return lbl


# ---------------------------------------------------------------- code

def _code_block(code, lang, ctx):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.add_css_class('codeblock')
    head = Gtk.Box(spacing=6)
    head.add_css_class('codehead')
    lang_lbl = Gtk.Label(label=lang or 'code', xalign=0, hexpand=True)
    lang_lbl.add_css_class('caption')
    lang_lbl.add_css_class('dim-label')
    head.append(lang_lbl)
    copy = Gtk.Button(tooltip_text='Copier tout le bloc')
    copy.add_css_class('flat')
    copy.add_css_class('copybtn')
    cbox = Gtk.Box(spacing=6)
    cic = Gtk.Image.new_from_icon_name('edit-copy-symbolic')
    clb = Gtk.Label(label='Copier')
    cbox.append(cic)
    cbox.append(clb)
    copy.set_child(cbox)

    def do_copy(_b):
        Gdk.Display.get_default().get_clipboard().set_content(Gdk.ContentProvider.new_for_value(code))
        cic.set_from_icon_name('object-select-symbolic')
        clb.set_text('Copié')
        copy.add_css_class('copied')

        def back():
            cic.set_from_icon_name('edit-copy-symbolic')
            clb.set_text('Copier')
            copy.remove_css_class('copied')
            return False
        GLib.timeout_add(1600, back)
    copy.connect('clicked', do_copy)
    head.append(copy)
    box.append(head)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.AUTOMATIC, vscrollbar_policy=Gtk.PolicyType.NEVER)
    sw.set_propagate_natural_height(True)
    lbl = Gtk.Label(label=code, xalign=0, yalign=0, selectable=True)
    lbl.add_css_class('monospace')
    lbl.add_css_class('codetext')
    lbl.set_can_focus(False)
    sw.set_child(lbl)
    box.append(sw)
    return box


# ---------------------------------------------------------------- tableaux

def _table(head, rows):
    grid = Gtk.Grid()
    grid.add_css_class('mdtable')

    def cell(markup, plain, css):
        # le texte passe à la ligne (avant : coupé par « … », illisible)
        w = _label(markup, css, plain)
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        w.set_max_width_chars(48)
        w.set_valign(Gtk.Align.START)
        return w
    for c, txt in enumerate(head):
        grid.attach(cell(f'<b>{inline(txt)}</b>', txt, ('cell', 'head')), c, 0, 1, 1)
    for r, row in enumerate(rows, 1):
        for c in range(len(head)):
            txt = row[c] if c < len(row) else ''
            grid.attach(cell(inline(txt), txt, ('cell',)), c, r, 1, 1)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.AUTOMATIC, vscrollbar_policy=Gtk.PolicyType.NEVER)
    sw.set_propagate_natural_height(True)
    sw.set_propagate_natural_width(True)
    sw.set_child(grid)
    sw.set_halign(Gtk.Align.START)
    return sw


# ---------------------------------------------------------------- images

def resolve_path(src, cwd):
    if src.startswith('file://'):
        src = GLib.filename_from_uri(src)[0]
    src = os.path.expanduser(src)
    if not os.path.isabs(src) and cwd:
        src = os.path.normpath(os.path.join(cwd, src))
    return src


def image_widget(src, alt, ctx, max_w=560, max_h=420):
    """Image affichée dans le chat (fichier local ou URL) ; clic = ouvrir en grand."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, halign=Gtk.Align.START)
    box.add_css_class('mdimage')
    pic = Gtk.Picture()
    pic.set_content_fit(Gtk.ContentFit.CONTAIN)
    pic.set_can_shrink(True)
    pic.add_css_class('thumb')
    frame = Gtk.Button()
    frame.add_css_class('flat')
    frame.add_css_class('imagebtn')
    frame.set_child(pic)
    frame.set_tooltip_text((alt + '\n' if alt else '') + 'Cliquer pour ouvrir en grand')
    box.append(frame)
    if alt:
        cap = Gtk.Label(label=alt, xalign=0, wrap=True)
        cap.add_css_class('caption')
        cap.add_css_class('dim-label')
        box.append(cap)
    state = {'path': None}

    def fail(msg):
        if frame.get_parent():
            box.remove(frame)
        e = Gtk.Label(label=f'{msg} : {src}', xalign=0, wrap=True)
        e.add_css_class('dim-label')
        box.prepend(e)

    def show(path):
        try:
            tex = Gdk.Texture.new_from_filename(path)
        except GLib.Error:
            fail('Image illisible')
            return False
        w, h = tex.get_width(), tex.get_height()
        scale = min(1.0, max_w / max(1, w), max_h / max(1, h))
        pic.set_paintable(tex)
        pic.set_size_request(int(w * scale), int(h * scale))
        state['path'] = path
        return False

    def opened(_b):
        if state['path']:
            Gtk.FileLauncher.new(Gio.File.new_for_path(state['path'])).launch(None, None, None)
    frame.connect('clicked', opened)

    if src.startswith(('http://', 'https://')):
        os.makedirs(CACHE_DIR, exist_ok=True)
        ext = os.path.splitext(src.split('?')[0])[1][:6] or '.img'
        target = os.path.join(CACHE_DIR, 'web-' + hashlib.sha1(src.encode()).hexdigest()[:16] + ext)
        if os.path.exists(target):
            show(target)
        else:
            pic.set_size_request(200, 120)

            def dl():
                try:
                    req = urllib.request.Request(src, headers={'User-Agent': 'ClaudeDesk/2'})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        data = r.read(15 * 1024 * 1024 + 1)
                    if len(data) > 15 * 1024 * 1024:
                        raise ValueError('trop lourde')
                    with open(target, 'wb') as f:
                        f.write(data)
                    GLib.idle_add(show, target)
                except Exception:
                    GLib.idle_add(lambda: (fail('Image introuvable'), False)[1])
            threading.Thread(target=dl, daemon=True).start()
    else:
        path = resolve_path(src, ctx.get('cwd'))
        if os.path.isfile(path):
            show(path)
        else:
            fail('Image introuvable')
    return box


# ---------------------------------------------------------------- mini-interfaces (```ui)

SUBMITTED = {}


def ui_block(raw, ctx, streaming):
    try:
        spec = json.loads(raw)
        if not isinstance(spec, dict):
            raise ValueError
    except Exception:
        w = Gtk.Box(spacing=8)
        w.add_css_class('card')
        w.add_css_class('uiform')
        w.append(Gtk.Spinner(spinning=streaming))
        l = Gtk.Label(label='Préparation de l’interface…' if streaming else 'Interface illisible', xalign=0)
        l.add_css_class('dim-label')
        w.append(l)
        return w
    key = ctx.get('key', '') + ':' + hashlib.sha1(raw.encode()).hexdigest()[:10]
    return UiForm(spec, ctx, key)


class UiForm(Gtk.Box):
    """Petite interface native proposée par Claude ; la réponse lui est renvoyée comme message."""

    def __init__(self, spec, ctx, key):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.add_css_class('card')
        self.add_css_class('uiform')
        self.spec, self.ctx, self.key = spec, ctx, key
        self.getters = []
        if spec.get('title'):
            t = Gtk.Label(label=str(spec['title']), xalign=0, wrap=True)
            t.add_css_class('title-4')
            self.append(t)
        if spec.get('text'):
            self.append(_label(inline(str(spec['text'])), ('dim-label',), str(spec['text'])))
        stats = []
        for f in spec.get('fields') or spec.get('items') or []:
            if not isinstance(f, dict):
                continue
            if f.get('type') == 'stat':
                stats.append(f)
                continue
            if stats:
                self.append(self._stats(stats))
                stats = []
            w = self._field(f)
            if w:
                self.append(w)
        if stats:
            self.append(self._stats(stats))
        btns = spec.get('buttons') or ([spec['submit']] if spec.get('submit') else None)
        if btns is None and self.getters:
            btns = ['Envoyer']
        if btns and ctx.get('submit'):
            row = Gtk.Box(spacing=8, margin_top=2)
            for i, b in enumerate(btns):
                bt = Gtk.Button(label=str(b))
                if i == 0:
                    bt.add_css_class('suggested-action')
                bt.connect('clicked', lambda _b, b=b: self._submit(str(b)))
                row.append(bt)
            self.done = Gtk.Label(xalign=0)
            self.done.add_css_class('dim-label')
            row.append(self.done)
            self.append(row)
            if key in SUBMITTED:
                self._lock(SUBMITTED[key])

    def _stats(self, items):
        fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4, min_children_per_line=1, homogeneous=True)
        fb.set_column_spacing(10)
        fb.set_row_spacing(10)
        for f in items:
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            b.add_css_class('uistat')
            v = Gtk.Label(label=str(f.get('value', '')), xalign=0)
            v.add_css_class('title-2')
            b.append(v)
            if f.get('label'):
                l = Gtk.Label(label=str(f['label']), xalign=0, wrap=True)
                l.add_css_class('dim-label')
                l.add_css_class('caption')
                b.append(l)
            fb.append(b)
        return fb

    def _labeled(self, f, child, inline_=False):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if inline_ else Gtk.Orientation.VERTICAL, spacing=12 if inline_ else 6)
        if f.get('label'):
            l = Gtk.Label(label=str(f['label']), xalign=0, wrap=True, hexpand=inline_)
            if not inline_:
                l.add_css_class('heading')
            box.append(l)
        box.append(child)
        return box

    def _field(self, f):
        t = f.get('type', 'text')
        label = str(f.get('label') or f.get('id') or t)
        if t == 'choice':
            opts = [str(o) for o in f.get('options') or []]
            multi = bool(f.get('multiple'))
            box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=8)
            box.set_column_spacing(6)
            box.set_row_spacing(6)
            group = None
            btns = []
            for o in opts:
                b = Gtk.ToggleButton(label=o)
                b.add_css_class('choice')
                if not multi:
                    if group:
                        b.set_group(group)
                    else:
                        group = b
                box.append(b)
                btns.append((o, b))
            if f.get('value') in opts:
                dict(btns)[f['value']].set_active(True)
            self.getters.append((label, lambda: ', '.join(o for o, b in btns if b.get_active())))
            return self._labeled(f, box)
        if t == 'text':
            if f.get('multiline'):
                tv = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
                tv.add_css_class('uitext')
                tv.set_size_request(-1, 72)
                if f.get('value'):
                    tv.get_buffer().set_text(str(f['value']))
                self.getters.append((label, lambda: tv.get_buffer().get_text(*tv.get_buffer().get_bounds(), False)))
                return self._labeled(f, tv)
            e = Gtk.Entry(placeholder_text=str(f.get('placeholder') or ''))
            if f.get('value'):
                e.set_text(str(f['value']))
            self.getters.append((label, e.get_text))
            return self._labeled(f, e)
        if t in ('number', 'slider'):
            lo, hi = float(f.get('min', 0)), float(f.get('max', 100))
            step = float(f.get('step', 1)) or 1
            val = float(f.get('value', lo))
            integral = float(step).is_integer() and float(lo).is_integer()

            def fmt(v):
                return str(int(round(v))) if integral else f'{v:g}'
            if t == 'slider':
                sc = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
                sc.set_value(val)
                sc.set_draw_value(True)
                sc.set_digits(0 if integral else 2)
                sc.set_hexpand(True)
                self.getters.append((label, lambda: fmt(sc.get_value())))
                return self._labeled(f, sc)
            sp = Gtk.SpinButton.new_with_range(lo, hi, step)
            sp.set_value(val)
            sp.set_valign(Gtk.Align.CENTER)
            self.getters.append((label, lambda: fmt(sp.get_value())))
            return self._labeled(f, sp, inline_=True)
        if t == 'toggle':
            sw = Gtk.Switch(active=bool(f.get('value')), valign=Gtk.Align.CENTER)
            self.getters.append((label, lambda: 'oui' if sw.get_active() else 'non'))
            return self._labeled(f, sw, inline_=True)
        if t == 'progress':
            pb = Gtk.ProgressBar(show_text=True)
            v = float(f.get('value', 0))
            pb.set_fraction(max(0, min(1, v if v <= 1 else v / 100)))
            pb.set_text(f'{round(pb.get_fraction() * 100)} %')
            return self._labeled(f, pb)
        if t == 'note':
            return _label(inline(str(f.get('text', ''))), ('dim-label',), str(f.get('text', '')))
        if t == 'chart':
            try:
                from .charts import chart_widget
                return chart_widget(f, int(f.get('height') or 220))
            except Exception as e:
                return _label(esc(f'Graphique illisible : {e}'), ('dim-label',))
        if t == 'table':
            head = [str(h) for h in f.get('columns') or []]
            rows = [[str(c) for c in r] for r in f.get('rows') or [] if isinstance(r, list)]
            if head:
                return self._labeled(f, _table(head, rows))
            return None
        if t == 'image':
            return image_widget(str(f.get('path') or f.get('url') or ''), str(f.get('label') or ''), self.ctx)
        return None

    def _submit(self, button):
        lines = [f'[Réponse à « {self.spec.get("title") or "formulaire"} »]']
        for label, get in self.getters:
            v = (get() or '').strip()
            lines.append(f'- {label} : {v if v else "(vide)"}')
        lines.append(f'Bouton : {button}')
        SUBMITTED[self.key] = button
        self._lock(button)
        self.ctx['submit']('\n'.join(lines))

    def _lock(self, button):
        for c in self._walk(self):
            if isinstance(c, (Gtk.Button, Gtk.Entry, Gtk.TextView, Gtk.Scale, Gtk.SpinButton, Gtk.Switch)):
                c.set_sensitive(False)
        if hasattr(self, 'done'):
            self.done.set_text(f'Envoyé · {button}')

    def _walk(self, w):
        c = w.get_first_child()
        while c:
            yield c
            yield from self._walk(c)
            c = c.get_next_sibling()


# ---------------------------------------------------------------- construction

_LI = re.compile(r'^(\s*)([-*+]|\d+[.)])\s+(.*)$')
_IMG_LINE = re.compile(r'^\s*!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)\s*$')


_FENCE = re.compile(r'^\s*(```|~~~)')


def split_blocks(text):
    """Découpe un message en blocs indépendants (séparés par des lignes vides hors code),
    pour ne reconstruire que ce qui change pendant l'écriture. Une liste coupée par une ligne vide
    reste d'un seul tenant (numérotation)."""
    blocks, cur, fence = [], [], None
    for line in (text or '').replace('\r', '').split('\n'):
        m = _FENCE.match(line)
        if fence:
            cur.append(line)
            if m and m.group(1) == fence:
                fence = None
            continue
        if m:
            fence = m.group(1)
            cur.append(line)
            continue
        if not line.strip():
            if cur:
                blocks.append(cur)
                cur = []
            continue
        if not cur and blocks and _LI.match(line) and (_LI.match(blocks[-1][-1]) or re.match(r'^\s{2,}\S', blocks[-1][-1])):
            cur = blocks.pop() + ['']   # suite de la même liste
        cur.append(line)
    if cur:
        blocks.append(cur)
    return ['\n'.join(b) for b in blocks]


def build(text, ctx=None, streaming=False):
    """Rendu d'un texte Markdown. ctx : on_link, toast, cwd, submit(texte), key."""
    ctx = ctx or {}
    on_link = ctx.get('on_link')
    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    root.add_css_class('md')
    L = (text or '').replace('\r', '').split('\n')
    para = []

    def connect(lbl):
        if on_link:
            lbl.connect('activate-link', lambda _l, uri: on_link(uri))

    def flush():
        if para:
            lbl = _label('\n'.join(inline(p) for p in para), plain='\n'.join(para))
            connect(lbl)
            root.append(lbl)
            para.clear()

    i = 0
    while i < len(L):
        line = L[i]
        fence = re.match(r'^\s*(```|~~~)\s*([\w+#.-]*)', line)
        if fence:
            flush()
            buf = []
            i += 1
            closed = False
            while i < len(L):
                if L[i].strip().startswith(fence.group(1)):
                    closed = True
                    break
                buf.append(L[i])
                i += 1
            lang = fence.group(2).lower()
            if lang in ('ui', 'claude-ui', 'form'):
                root.append(ui_block('\n'.join(buf), ctx, streaming and not closed))
            elif lang in ('live', 'html-live', 'app'):
                from .live import live_block
                root.append(live_block('\n'.join(buf), ctx, streaming and not closed))
            else:
                root.append(_code_block('\n'.join(buf), fence.group(2), ctx))
            i += 1
            continue
        im = _IMG_LINE.match(line)
        if im:
            flush()
            root.append(image_widget(im.group(2), im.group(1), ctx))
            i += 1
            continue
        hd = re.match(r'^(#{1,6})\s+(.*)$', line)
        if hd:
            flush()
            level = len(hd.group(1))
            lbl = _label(inline(hd.group(2)), ('title-4' if level <= 1 else 'heading', 'mdhead'))
            connect(lbl)
            root.append(lbl)
            i += 1
            continue
        if re.match(r'^\s*\|.*\|\s*$', line) and i + 1 < len(L) and re.match(r'^\s*\|?\s*:?-{2,}', L[i + 1]):
            flush()

            def row(r):
                return [c.strip() for c in r.strip().strip('|').split('|')]
            head = row(line)
            i += 2
            rows = []
            while i < len(L) and re.match(r'^\s*\|.*\|\s*$', L[i]):
                rows.append(row(L[i]))
                i += 1
            root.append(_table(head, rows))
            continue
        m = _LI.match(line)
        if m:
            flush()
            lst = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            n = 0
            while i < len(L):
                m = _LI.match(L[i])
                if m:
                    n += 1
                    depth = min(3, len(m.group(1)) // 2)
                    item = m.group(3)
                    bullet = f'{n}.' if re.match(r'\d', m.group(2)) else '•'
                    if item.startswith('[ ] '):
                        bullet, item = '☐', item[4:]
                    elif item[:4].lower() == '[x] ':
                        bullet, item = '☑', item[4:]
                    while i + 1 < len(L) and L[i + 1].strip() and re.match(r'^\s{2,}\S', L[i + 1]) and not _LI.match(L[i + 1]):
                        i += 1
                        item += ' ' + L[i].strip()
                    rowb = Gtk.Box(spacing=8, margin_start=4 + depth * 18)
                    b = Gtk.Label(label=bullet, xalign=1, yalign=0)
                    b.add_css_class('dim-label')
                    b.set_size_request(16, -1)
                    rowb.append(b)
                    t = _label(inline(item), plain=item)
                    t.set_hexpand(True)
                    connect(t)
                    rowb.append(t)
                    lst.append(rowb)
                    i += 1
                elif not L[i].strip() and i + 1 < len(L) and _LI.match(L[i + 1]):
                    i += 1
                else:
                    break
            root.append(lst)
            continue
        if re.match(r'^\s*>', line):
            flush()
            buf = []
            while i < len(L) and re.match(r'^\s*>', L[i]):
                buf.append(re.sub(r'^\s*>\s?', '', L[i]))
                i += 1
            q = build('\n'.join(buf), ctx, streaming)
            q.add_css_class('quote')
            root.append(q)
            continue
        if re.match(r'^\s*([-*_])(\s*\1){2,}\s*$', line):
            flush()
            root.append(Gtk.Separator(margin_top=4, margin_bottom=4))
            i += 1
            continue
        if not line.strip():
            flush()
            i += 1
            continue
        para.append(line)
        i += 1
    flush()
    return root
