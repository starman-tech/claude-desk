"""Graphiques natifs (cairo dans un Gtk.DrawingArea), réutilisables partout.

    chart_widget(spec, height=200) -> Gtk.Widget

spec = {"type": "chart", "kind": "bar"|"hbar"|"line"|"area"|"pie"|"donut"|"heatmap"|"sparkline",
        "title": str?, "subtitle": str?, "labels": [str],
        "series": [{"name": str, "values": [num], "color": str?}]  ou  "values": [num],
        "unit": str?, "stacked": bool?}
heatmap : {"kind": "heatmap", "days": {"AAAA-MM-JJ": n}}  (calendrier sur 53 semaines)
          ou {"kind": "heatmap", "rows": [str], "cols": [str], "values": [[num]]}  (matrice)

Tout le travail de préparation se fait à la construction : draw() ne fait que dessiner.
Les données invalides affichent un message, jamais une exception.
"""
import datetime
import math

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import Adw, Gdk, GLib, Gtk, Pango, PangoCairo  # noqa: E402

PALETTE = ['#1f9cc4', '#81C995', '#FBC02D', '#c792ea', '#e5534b', '#f0883e', '#8a8fa3']  # palette « Lagon »
KINDS = ('bar', 'hbar', 'line', 'area', 'pie', 'donut', 'heatmap', 'sparkline')
MONTHS = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.']
WEEKDAYS = ['lun.', 'mar.', 'mer.', 'jeu.', 'ven.', 'sam.', 'dim.']
NBSP = ' '

CSS = """
.ch-chart { }
.ch-title { font-weight: 600; }
.ch-subtitle { font-size: 0.88em; opacity: 0.65; }
.ch-error { font-size: 0.9em; opacity: 0.75; padding: 10px 12px; border-radius: 8px; background: alpha(currentColor, 0.05); }
"""


# ================================================================ formats

def fmt_num(v, compact=False):
    """Nombre à la française : 1 234 · 12,5 · 12,3 k · 4,2 M."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return '–'
    if math.isnan(v) or math.isinf(v):
        return '–'
    a = abs(v)
    if compact and a >= 1000:
        for d, suf in ((1e12, 'T'), (1e9, 'Md'), (1e6, 'M'), (1e3, 'k')):
            if a >= d:
                x = v / d
                s = f'{x:.1f}' if abs(x) < 100 else f'{x:.0f}'
                s = s.rstrip('0').rstrip('.') if '.' in s else s
                return s.replace('.', ',').replace('-', '−') + NBSP + suf
    if a >= 100 or v == int(v):
        s = f'{round(v):,}'.replace(',', NBSP)
    elif a >= 10:
        s = f'{v:.1f}'
    elif a >= 0.01:
        s = f'{v:.2f}'
    else:
        s = f'{v:.3g}'
    if '.' in s:
        s = s.rstrip('0').rstrip('.').replace('.', ',')
    return s.replace('-', '−')


def fmt_pct(x):
    """Pourcentage à la française : 42 %, 7,5 %, < 0,1 %."""
    if x <= 0:
        return '0' + NBSP + '%'
    if x < 0.1:
        return '<' + NBSP + '0,1' + NBSP + '%'
    s = f'{x:.0f}' if x >= 10 else f'{x:.1f}'.rstrip('0').rstrip('.').replace('.', ',')
    return s + NBSP + '%'


def fmt_val(v, unit='', compact=False):
    s = fmt_num(v, compact)
    return f'{s}{NBSP}{unit}' if unit and s != '–' else s


def nice_ticks(lo, hi, n=4):
    """Graduations « rondes » couvrant [lo, hi] (pas de 1, 2, 2,5 ou 5 × 10^k)."""
    if not (math.isfinite(lo) and math.isfinite(hi)):
        lo, hi = 0.0, 1.0
    if hi <= lo:
        hi = lo + (abs(lo) or 1.0)
    raw = (hi - lo) / max(1, n)
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if step >= raw * 0.999:
            break
    a = math.floor(lo / step + 1e-9) * step
    b = math.ceil(hi / step - 1e-9) * step
    ticks = []
    t = a
    while t <= b + step * 0.5 and len(ticks) < 50:
        ticks.append(0.0 if abs(t) < step * 1e-9 else t)
        t += step
    return ticks


NAMED = {'blue': PALETTE[0], 'bleu': PALETTE[0], 'green': PALETTE[1], 'vert': PALETTE[1], 'yellow': PALETTE[2],
         'jaune': PALETTE[2], 'purple': PALETTE[3], 'violet': PALETTE[3], 'red': PALETTE[4], 'rouge': PALETTE[4],
         'orange': PALETTE[5], 'grey': PALETTE[6], 'gray': PALETTE[6], 'gris': PALETTE[6]}


def _rgba(s, fallback):
    """Couleur cairo (r, g, b). Accepte #hex, rgb(), les noms CSS, et les noms de la palette
    (« green », « vert », « @desk_green »…) qui donnent les teintes Lagon."""
    c = Gdk.RGBA()
    if isinstance(s, str):
        k = s.strip().lower().lstrip('@')
        k = k[5:] if k.startswith('desk_') else k
        if k in NAMED:
            c.parse(NAMED[k])
            return (c.red, c.green, c.blue)
        if c.parse(s.strip()):
            return (c.red, c.green, c.blue)
    c.parse(fallback)
    return (c.red, c.green, c.blue)


def _num(v):
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        f = float(v)
        return f if math.isfinite(f) else None
    if isinstance(v, str):
        try:
            f = float(v.replace(',', '.').replace(NBSP, '').replace(' ', ''))
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


# ================================================================ normalisation (à la construction)

class SpecError(ValueError):
    pass


def _normalize(spec):
    if not isinstance(spec, dict):
        raise SpecError('la description du graphique doit être un objet JSON')
    kind = str(spec.get('kind') or 'bar').lower().strip()
    aliases = {'column': 'bar', 'columns': 'bar', 'barh': 'hbar', 'horizontal': 'hbar', 'pie': 'pie', 'doughnut': 'donut',
               'calendar': 'heatmap', 'spark': 'sparkline'}
    kind = aliases.get(kind, kind)
    if kind not in KINDS:
        raise SpecError(f'type de graphique inconnu : « {kind} »')
    d = {'kind': kind, 'unit': str(spec.get('unit') or ''), 'stacked': bool(spec.get('stacked')),
         'title': str(spec.get('title') or ''), 'subtitle': str(spec.get('subtitle') or '')}

    if kind == 'heatmap':
        if isinstance(spec.get('days'), dict):
            return _norm_calendar(spec, d)
        return _norm_matrix(spec, d)

    labels = spec.get('labels')
    raw_series = spec.get('series')
    top_vals = spec.get('values', spec.get('data'))
    if raw_series is None and isinstance(top_vals, dict):
        # {"values": {"lun": 3, "mar": 5}} : les clés servent d'étiquettes
        if not isinstance(labels, list):
            labels = list(top_vals.keys())
        top_vals = list(top_vals.values())
    if raw_series is None and isinstance(top_vals, list) and top_vals and all(isinstance(v, dict) for v in top_vals):
        # [{"label": "lun", "value": 3}, …]
        if not isinstance(labels, list):
            labels = [v.get('label', v.get('x', v.get('name', ''))) for v in top_vals]
        top_vals = [v.get('value', v.get('y')) for v in top_vals]
    if raw_series is None and top_vals is not None:
        raw_series = [{'name': spec.get('name') or d['title'] or '', 'values': top_vals, 'color': spec.get('color')}]
    if isinstance(raw_series, dict):
        raw_series = [{'name': k, 'values': v} for k, v in raw_series.items()]
    if not isinstance(raw_series, list) or not raw_series:
        raise SpecError('aucune série de valeurs')
    series = []
    for i, s in enumerate(raw_series):
        if isinstance(s, list):
            s = {'values': s}
        if not isinstance(s, dict):
            raise SpecError(f'série n° {i + 1} illisible')
        vals = s.get('values', s.get('data'))
        if not isinstance(vals, list):
            raise SpecError(f'série n° {i + 1} : « values » doit être une liste')
        nums = [_num(v) for v in vals]
        series.append({'name': str(s.get('name') or (f'Série {i + 1}' if len(raw_series) > 1 else '')),
                       'values': nums, 'color': s.get('color')})
    n = max(len(s['values']) for s in series)
    if n == 0:
        raise SpecError('aucune valeur à afficher')
    if not isinstance(labels, list):
        labels = []
    labels = ['' if x is None else str(x) for x in labels[:n]] + [str(i + 1) for i in range(len(labels), n)]
    for s in series:
        s['values'] = s['values'] + [None] * (n - len(s['values']))
    if all(v is None for s in series for v in s['values']):
        raise SpecError('aucune valeur numérique')

    if kind in ('pie', 'donut'):
        vals = [max(0.0, v or 0.0) for v in series[0]['values']]
        items = list(zip(labels, vals))
        if sum(vals) <= 0:
            raise SpecError('le total des valeurs est nul')
        colors = [s.get('color') for s in series] if len(series) > 1 else []
        # au-delà de 7 parts, les plus petites sont regroupées dans « Autres »
        if len(items) > 7:
            order = sorted(range(len(items)), key=lambda i: -items[i][1])
            keep = sorted(order[:6])
            rest = sum(items[i][1] for i in order[6:])
            items = [items[i] for i in keep] + [('Autres', rest)]
            idx = keep + [None]
        else:
            idx = list(range(len(items)))
        slices = []
        for j, ((lab, v), oi) in enumerate(zip(items, idx)):
            col = None
            if oi is not None and oi < len(colors):
                col = colors[oi]
            fallback = PALETTE[-1] if oi is None else PALETTE[j % len(PALETTE)]
            slices.append({'label': lab, 'value': v, 'color': _rgba(col, fallback)})
        d['slices'] = slices
        d['total'] = sum(v for _, v in items)
        return d

    for i, s in enumerate(series):
        s['rgb'] = _rgba(s.get('color'), PALETTE[i % len(PALETTE)])
    d['labels'] = labels
    d['series'] = series
    d['n'] = n
    if d['stacked'] and len(series) > 1 and kind in ('bar', 'hbar', 'area'):
        pos = [sum(max(0.0, s['values'][i] or 0.0) for s in series) for i in range(n)]
        neg = [sum(min(0.0, s['values'][i] or 0.0) for s in series) for i in range(n)]
        lo, hi = min(neg + [0.0]), max(pos + [0.0])
    else:
        d['stacked'] = False
        flat = [v for s in series for v in s['values'] if v is not None]
        lo, hi = min(flat), max(flat)
        if kind in ('bar', 'hbar', 'area'):
            lo, hi = min(lo, 0.0), max(hi, 0.0)
        elif kind == 'line' and lo >= 0 and (lo < (hi - lo) * 0.6 or hi == lo):
            lo = 0.0  # proche de zéro : on part de zéro, plus honnête
    if hi == lo:
        hi = lo + (abs(lo) or 1.0)
    d['lo'], d['hi'] = lo, hi
    if kind != 'sparkline':
        ticks = nice_ticks(lo, hi, 4 if kind != 'hbar' else 4)
        d['ticks'] = ticks
        d['lo'], d['hi'] = ticks[0], ticks[-1]
    return d


def _norm_calendar(spec, d):
    days = {}
    for k, v in (spec.get('days') or {}).items():
        try:
            dt = datetime.date.fromisoformat(str(k)[:10])
        except ValueError:
            continue
        x = _num(v)
        if x is not None:
            days[dt] = days.get(dt, 0.0) + x
    end = datetime.date.today()
    if spec.get('end'):
        try:
            end = datetime.date.fromisoformat(str(spec['end'])[:10])
        except ValueError:
            pass
    start = end - datetime.timedelta(days=end.weekday() + 52 * 7)   # lundi, 53 colonnes
    cells = []
    t = start
    while t <= end:
        col = (t - start).days // 7
        cells.append((col, t.weekday(), t, days.get(t, 0.0)))
        t += datetime.timedelta(days=1)
    nz = sorted(v for *_x, v in cells if v > 0)
    if nz:
        q = [nz[min(len(nz) - 1, int(len(nz) * p))] for p in (0.25, 0.5, 0.75)]
    else:
        q = [1, 2, 3]
    d.update(mode='calendar', cells=cells, q=q, ncols=cells[-1][0] + 1, start=start,
             rgb=_rgba(spec.get('color'), PALETTE[0]), total=sum(v for *_x, v in cells))
    return d


def _norm_matrix(spec, d):
    vals = spec.get('values')
    if not isinstance(vals, list) or not vals or not all(isinstance(r, list) for r in vals):
        raise SpecError('heatmap : il faut « days » (dates → nombre) ou « values » (matrice)')
    nr = len(vals)
    nc = max(len(r) for r in vals)
    if nc == 0:
        raise SpecError('heatmap : matrice vide')
    m = [[_num(v) for v in r] + [None] * (nc - len(r)) for r in vals]
    rows = [str(x) for x in (spec.get('rows') or [])][:nr]
    rows += [str(i + 1) for i in range(len(rows), nr)]
    cols = [str(x) for x in (spec.get('cols') or spec.get('labels') or [])][:nc]
    cols += [str(i + 1) for i in range(len(cols), nc)]
    flat = [v for r in m for v in r if v is not None]
    if not flat:
        raise SpecError('heatmap : aucune valeur numérique')
    d.update(mode='matrix', m=m, rows=rows, cols=cols, lo=min(flat), hi=max(flat),
             rgb=_rgba(spec.get('color'), PALETTE[0]))
    return d


# ================================================================ dessin

class _Paint:
    """Petits outils de dessin : texte PangoCairo et couleurs du thème."""

    def __init__(self, widget, cr):
        self.w = widget
        self.cr = cr
        c = widget.get_color()
        self.fg = (c.red, c.green, c.blue)
        self.dark_fg = (0.2126 * c.red + 0.7152 * c.green + 0.0722 * c.blue) < 0.5   # thème clair
        base = widget.get_pango_context().get_font_description()
        self.base_size = base.get_size() or 11 * Pango.SCALE
        self.fonts = {}
        for key, scale, weight in (('small', 0.82, Pango.Weight.NORMAL), ('normal', 0.92, Pango.Weight.NORMAL),
                                   ('bold', 0.92, Pango.Weight.SEMIBOLD), ('big', 1.35, Pango.Weight.BOLD)):
            f = base.copy()
            f.set_size(int(self.base_size * scale))
            f.set_weight(weight)
            self.fonts[key] = f
        self.small_h = self.measure('0', 'small')[1]

    def color(self, rgb, a=1.0):
        self.cr.set_source_rgba(rgb[0], rgb[1], rgb[2], a)

    def ink(self, a=1.0):
        self.color(self.fg, a)

    def layout(self, text, font='small', max_w=None):
        lay = PangoCairo.create_layout(self.cr)
        lay.set_font_description(self.fonts[font])
        lay.set_text(text, -1)
        if max_w is not None and max_w > 0:
            lay.set_width(int(max_w * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        return lay

    def measure(self, text, font='small'):
        lay = PangoCairo.create_layout(self.cr)
        lay.set_font_description(self.fonts[font])
        lay.set_text(text, -1)
        w, h = lay.get_pixel_size()
        return w, h

    def text(self, x, y, text, font='small', align='left', valign='top', alpha=0.7, max_w=None, rgb=None, wrap=False):
        lay = self.layout(text, font, max_w)
        if wrap and max_w:
            lay.set_ellipsize(Pango.EllipsizeMode.NONE)
            lay.set_wrap(Pango.WrapMode.WORD_CHAR)

        w, h = lay.get_pixel_size()
        if align == 'center':
            x -= w / 2
        elif align == 'right':
            x -= w
        if valign == 'middle':
            y -= h / 2
        elif valign == 'bottom':
            y -= h
        self.color(rgb or self.fg, alpha)
        self.cr.move_to(round(x), round(y))
        PangoCairo.show_layout(self.cr, lay)
        return w, h

    def rrect(self, x, y, w, h, r, top=True, bottom=True, left=True, right=True):
        """Rectangle à coins arrondis (on choisit quels coins)."""
        cr = self.cr
        r = max(0.0, min(r, w / 2, h / 2))
        tl = r if (top and left) else 0
        tr = r if (top and right) else 0
        br = r if (bottom and right) else 0
        bl = r if (bottom and left) else 0
        cr.new_sub_path()
        cr.arc(x + w - tr, y + tr, tr, -math.pi / 2, 0) if tr else cr.move_to(x + w, y)
        cr.arc(x + w - br, y + h - br, br, 0, math.pi / 2) if br else cr.line_to(x + w, y + h)
        cr.arc(x + bl, y + h - bl, bl, math.pi / 2, math.pi) if bl else cr.line_to(x, y + h)
        cr.arc(x + tl, y + tl, tl, math.pi, 3 * math.pi / 2) if tl else cr.line_to(x, y)
        cr.close_path()

    def bubble(self, x, y, lines, W, H):
        """Infobulle dessinée : lines = [(texte, rgb_pastille | None, gras)]. Placée près de (x, y), dans le cadre."""
        pad = 8
        lays = []
        tw, th = 0, 0
        for text, sw, bold in lines:
            lay = self.layout(text, 'bold' if bold else 'normal')
            w, h = lay.get_pixel_size()
            w += 14 if sw else 0
            lays.append((lay, w, h, sw))
            tw = max(tw, w)
            th += h + 2
        bw, bh = tw + 2 * pad, th + 2 * pad - 2
        bx = x + 14
        if bx + bw > W - 2:
            bx = x - 14 - bw
        bx = max(2, min(bx, W - bw - 2))
        by = y - bh - 10
        if by < 2:
            by = y + 16
        by = max(2, min(by, H - bh - 2))
        bg = self.fg
        txt = (1, 1, 1) if self.dark_fg else (0.08, 0.08, 0.1)
        self.cr.save()
        self.rrect(bx, by, bw, bh, 7)
        self.color(bg, 0.92)
        self.cr.fill()
        cy = by + pad
        for lay, w, h, sw in lays:
            cx = bx + pad
            if sw:
                self.cr.arc(cx + 4, cy + h / 2, 4, 0, 2 * math.pi)
                self.color(sw)
                self.cr.fill()
                cx += 14
            self.color(txt, 1)
            self.cr.move_to(round(cx), round(cy))
            PangoCairo.show_layout(self.cr, lay)
            cy += h + 2
        self.cr.restore()


class Chart(Gtk.DrawingArea):
    """Un graphique. set_spec(spec) pour changer les données."""

    def __init__(self, spec, height=200):
        super().__init__(hexpand=True)
        self.add_css_class('ch-area')
        try:
            h = float(height)
            h = 200 if not math.isfinite(h) else h
        except (TypeError, ValueError):
            h = 200
        self.req_height = int(max(16, min(h, 2000)))
        self.hover = None      # (index, x, y)
        self.regions = []      # zones de survol calculées au dernier dessin
        self.mouse = None
        self.set_spec(spec)
        self.set_draw_func(self._draw)
        mo = Gtk.EventControllerMotion()
        mo.connect('motion', self._on_motion)
        mo.connect('leave', self._on_leave)
        self.add_controller(mo)
        self._style_handler = None
        self._fit_pending = False
        self.connect('resize', self._on_resize)
        self.connect('realize', self._on_realize)
        self.connect('unrealize', self._on_unrealize)

    # -- données
    def set_spec(self, spec):
        self.error = None
        self.d = None
        try:
            self.d = _normalize(spec)
        except SpecError as e:
            self.error = f'Graphique impossible : {e}.'
        except Exception as e:  # jamais d'exception visible
            self.error = f'Graphique impossible : données illisibles ({type(e).__name__}).'
        self.hover = None
        self._fit_height()
        self.queue_draw()

    def _fit_height(self):
        h = self.req_height
        d = self.d
        if d is None:
            h = min(h, 80)
        elif d['kind'] == 'hbar':
            n = d['n']
            legend = 26 if len(d['series']) > 1 else 0
            row = max(22, min(34, (h - 30 - legend) / max(1, n)))
            h = int(n * row + 30 + legend)
        elif d['kind'] == 'heatmap' and d.get('mode') == 'calendar':
            h = min(h, 7 * 19 + 52)
        elif d['kind'] in ('pie', 'donut'):
            try:
                nh = self.create_pango_layout('Ag').get_pixel_size()[1]
            except Exception:
                nh = 18
            h = max(h, int(len(d['slices']) * (nh + 4) + 8))
        self.set_content_height(h)
        self.set_content_width(60 if d is None or d['kind'] == 'sparkline' else 160)

    def _on_resize(self, _w, width, _height):
        # calendrier : la hauteur suit la largeur (des cases carrées, sans vide en dessous)
        d = self.d
        if d is None or d['kind'] != 'heatmap' or d.get('mode') != 'calendar' or width <= 0:
            return
        try:
            sh = self.create_pango_layout('0').get_pixel_size()[1] * 0.85
            left = self.create_pango_layout('mer.').get_pixel_size()[0] * 0.85 + 8
        except Exception:
            sh, left = 14, 30
        step = min(19.0, (width - left - 2) / d['ncols'])
        want = int(min(self.req_height, (sh + 6) + 7 * step + (sh + 10) + 2))
        if abs(want - self.get_content_height()) > 1 and not self._fit_pending:
            self._fit_pending = True

            def apply():
                self._fit_pending = False
                self.set_content_height(max(40, want))
                return False
            GLib.idle_add(apply)

    # -- thème : redessiner quand clair/sombre change
    def _on_realize(self, _w):
        try:
            sm = Adw.StyleManager.get_default()
            self._style_handler = sm.connect('notify::dark', lambda *_a: self.queue_draw())
        except Exception:
            self._style_handler = None

    def _on_unrealize(self, _w):
        if self._style_handler:
            try:
                Adw.StyleManager.get_default().disconnect(self._style_handler)
            except Exception:
                pass
            self._style_handler = None

    # -- survol
    def _on_motion(self, _c, x, y):
        self.mouse = (x, y)
        hit = None
        for r in self.regions:
            kind = r[0]
            if kind == 'rect':
                _k, rx, ry, rw, rh, idx = r
                if rx <= x < rx + rw and ry <= y < ry + rh:
                    hit = idx
                    break
            elif kind == 'arc':
                _k, cx, cy, r0, r1, a0, a1, idx = r
                dx, dy = x - cx, y - cy
                dist = math.hypot(dx, dy)
                if r0 <= dist <= r1 + 6:
                    ang = math.atan2(dy, dx)
                    while ang < a0:
                        ang += 2 * math.pi
                    if ang <= a1:
                        hit = idx
                        break
        new = None if hit is None else (hit, x, y)
        if (new is None) != (self.hover is None) or new is not None:
            self.hover = new
            self.queue_draw()

    def _on_leave(self, _c):
        self.mouse = None
        if self.hover is not None:
            self.hover = None
            self.queue_draw()

    # -- dessin
    def _draw(self, _area, cr, W, H):
        self.regions = []
        try:
            p = _Paint(self, cr)
            if self.error or self.d is None:
                p.text(8, H / 2, self.error or 'Aucune donnée.', 'normal', 'left', 'middle', 0.6, max_w=W - 16, wrap=True)
                return
            k = self.d['kind']
            if k in ('bar', 'line', 'area'):
                self._draw_xy(p, W, H)
            elif k == 'hbar':
                self._draw_hbar(p, W, H)
            elif k in ('pie', 'donut'):
                self._draw_pie(p, W, H)
            elif k == 'heatmap':
                if self.d['mode'] == 'calendar':
                    self._draw_calendar(p, W, H)
                else:
                    self._draw_matrix(p, W, H)
            elif k == 'sparkline':
                self._draw_spark(p, W, H)
        except Exception as e:  # garde-fou : un message plutôt qu'une trace
            try:
                cr.new_path()
                p = _Paint(self, cr)
                p.text(W / 2, H / 2, f'Graphique impossible ({type(e).__name__}).', 'normal', 'center', 'middle', 0.6)
            except Exception:
                pass

    def _legend(self, p, items, x0, y0, max_w):
        """Légende horizontale (pastille + nom), retour à la ligne si besoin. Renvoie la hauteur utilisée."""
        x, y = x0, y0
        lh = p.small_h + 6
        for name, rgb in items:
            w = p.measure(name, 'small')[0] + 22
            if x > x0 and x + w > x0 + max_w:
                x = x0
                y += lh
            p.cr.save()
            p.rrect(x, y + (p.small_h - 9) / 2 + 0.5, 9, 9, 2.5)
            p.color(rgb)
            p.cr.fill()
            p.cr.restore()
            p.text(x + 14, y, name, 'small', alpha=0.8)
            x += w
        return y - y0 + lh

    def _xlabels_step(self, p, labels, slot):
        mw = max((p.measure(s, 'small')[0] for s in labels[:: max(1, len(labels) // 40)]), default=10)
        return max(1, math.ceil((mw + 10) / max(1.0, slot)))

    def _draw_xy(self, p, W, H):
        d = self.d
        cr = p.cr
        series, labels, n, unit = d['series'], d['labels'], d['n'], d['unit']
        ticks, lo, hi = d['ticks'], d['lo'], d['hi']
        tick_txt = [fmt_val(t, '', compact=max(abs(lo), abs(hi)) >= 10000) for t in ticks]
        pad_l = max(p.measure(s, 'small')[0] for s in tick_txt) + 10
        pad_r = 8
        top = 6
        if len(series) > 1:
            top += self._legend(p, [(s['name'], s['rgb']) for s in series], pad_l, 2, W - pad_l - pad_r) + 4
        else:
            top += p.small_h / 2
        bottom = H - p.small_h - 8
        pw = max(10.0, W - pad_l - pad_r)
        ph = max(10.0, bottom - top)

        def Y(v):
            return bottom - (v - lo) / (hi - lo) * ph

        # grille et graduations
        cr.set_line_width(1)
        for t, s in zip(ticks, tick_txt):
            y = round(Y(t)) + 0.5
            p.ink(0.22 if t == 0 else 0.09)
            cr.move_to(pad_l, y)
            cr.line_to(W - pad_r, y)
            cr.stroke()
            p.text(pad_l - 6, y, s, 'small', 'right', 'middle', 0.6)
        slot = pw / n
        bar_kind = d['kind'] == 'bar'

        def X(i):
            return pad_l + slot * (i + 0.5) if bar_kind else pad_l + (pw * i / (n - 1) if n > 1 else pw / 2)

        # étiquettes de l'axe x
        step = self._xlabels_step(p, labels, slot if bar_kind else pw / max(1, n - 1 if n > 1 else 1))
        last_right = -1e9
        for i in range(0, n, step):
            x = X(i)
            w = p.measure(labels[i], 'small')[0]
            xx = min(max(x, pad_l + w / 2), W - pad_r - w / 2)
            if xx - w / 2 < last_right + 4:
                continue
            p.text(xx, bottom + 5, labels[i], 'small', 'center', 'top', 0.6)
            last_right = xx + w / 2

        hov = self.hover[0] if self.hover else None
        if hov is not None and hov < n:
            p.ink(0.06 if bar_kind else 0.25)
            if bar_kind:
                cr.rectangle(pad_l + slot * hov, top, slot, ph)
                cr.fill()
            else:
                x = round(X(hov)) + 0.5
                cr.move_to(x, top)
                cr.line_to(x, bottom)
                cr.stroke()

        if bar_kind:
            ns = 1 if d['stacked'] else len(series)
            group_w = min(slot * 0.78, 24.0 * ns + 2 * (ns - 1)) if ns > 1 else min(slot * 0.72, 28.0)
            gap = 2 if ns > 1 else 0
            bw = max(1.0, (group_w - gap * (ns - 1)) / ns)
            r = min(4.0, bw / 2.5)
            y0 = Y(0)
            for i in range(n):
                gx = pad_l + slot * i + (slot - group_w) / 2
                pos_acc, neg_acc = 0.0, 0.0
                for j, s in enumerate(series):
                    v = s['values'][i]
                    if not v:
                        continue
                    if d['stacked']:
                        if v >= 0:
                            a, b = pos_acc, pos_acc + v
                            pos_acc = b
                        else:
                            a, b = neg_acc, neg_acc + v
                            neg_acc = b
                        x = gx
                    else:
                        a, b = 0.0, v
                        x = gx + j * (bw + gap)
                    ya, yb = Y(a), Y(b)
                    yt, yb2 = min(ya, yb), max(ya, yb)
                    h = yb2 - yt
                    if d['stacked'] and j > 0 and a != 0:
                        # écart de 2 px entre segments empilés
                        if v > 0:
                            yb2 -= 1
                        else:
                            yt += 1
                        h = yb2 - yt
                    if h < 0.5:
                        h = 0.5 if not d['stacked'] else 0
                        if not h:
                            continue
                    is_top = (not d['stacked']) or all(not (series[k]['values'][i] or 0) or
                                                      (series[k]['values'][i] > 0) != (v > 0) for k in range(j + 1, len(series)))
                    up = b >= a
                    p.rrect(x, yt, bw, h, r if is_top else 0, top=up, bottom=not up)
                    p.color(s['rgb'], 1.0 if hov in (None, i) else 0.55)
                    cr.fill()
            self.regions = [('rect', pad_l + slot * i, top, slot, ph + p.small_h + 8, i) for i in range(n)]
        else:
            # aires puis lignes
            area = d['kind'] == 'area'
            acc = [0.0] * n
            stacks = []
            for s in series:
                pts = []
                for i, v in enumerate(s['values']):
                    if v is None:
                        pts.append(None)
                        continue
                    base = acc[i] if d['stacked'] else 0.0
                    pts.append((X(i), Y(base + v), Y(base)))
                    if d['stacked']:
                        acc[i] = base + v
                stacks.append(pts)
            for s, pts in zip(series, stacks):
                segs = _segments(pts)
                if area:
                    for seg in segs:
                        cr.move_to(seg[0][0], seg[0][1])
                        for x, y, _b in seg[1:]:
                            cr.line_to(x, y)
                        for x, _y, b in reversed(seg):
                            cr.line_to(x, b)
                        cr.close_path()
                        p.color(s['rgb'], 0.30 if d['stacked'] else 0.14)
                        cr.fill()
            cr.set_line_width(2)
            cr.set_line_join(1)  # ROUND
            cr.set_line_cap(1)
            for s, pts in zip(series, stacks):
                for seg in _segments(pts):
                    if len(seg) == 1:
                        cr.arc(seg[0][0], seg[0][1], 3, 0, 2 * math.pi)
                        p.color(s['rgb'])
                        cr.fill()
                        continue
                    cr.move_to(seg[0][0], seg[0][1])
                    for x, y, _b in seg[1:]:
                        cr.line_to(x, y)
                    p.color(s['rgb'])
                    cr.stroke()
            if hov is not None and hov < n:
                for s, pts in zip(series, stacks):
                    pt = pts[hov]
                    if pt:
                        cr.arc(pt[0], pt[1], 6, 0, 2 * math.pi)
                        ring = (1, 1, 1) if p.dark_fg else (0.12, 0.12, 0.13)
                        cr.set_source_rgba(*ring, 1.0)
                        cr.fill()
                        cr.arc(pt[0], pt[1], 4, 0, 2 * math.pi)
                        p.color(s['rgb'])
                        cr.fill()
            half = (pw / (n - 1) / 2) if n > 1 else pw / 2
            self.regions = [('rect', X(i) - half, top, 2 * half, ph + p.small_h + 8, i) for i in range(n)]

        if hov is not None and hov < n and self.mouse:
            lines = [(labels[hov], None, True)]
            for s in series:
                v = s['values'][hov]
                name = f"{s['name']} : " if s['name'] and len(series) > 1 else ''
                lines.append((name + fmt_val(v, unit), s['rgb'], False))
            if d['stacked'] and len(series) > 1:
                tot = sum(s['values'][hov] or 0 for s in series)
                lines.append(('Total : ' + fmt_val(tot, unit), None, False))
            p.bubble(self.mouse[0], self.mouse[1], lines, W, H)

    def _draw_hbar(self, p, W, H):
        d = self.d
        cr = p.cr
        series, labels, n, unit = d['series'], d['labels'], d['n'], d['unit']
        lo, hi = d['lo'], d['hi']
        top = 2
        if len(series) > 1:
            top += self._legend(p, [(s['name'], s['rgb']) for s in series], 0, 0, W) + 4
        bottom = H - p.small_h - 8
        row = (bottom - top) / max(1, n)
        lab_w = min(max(p.measure(s, 'normal')[0] for s in labels) + 4, W * 0.38)
        totals = []
        for i in range(n):
            if d['stacked']:
                totals.append(sum(s['values'][i] or 0 for s in series))
            else:
                totals.append(max((s['values'][i] for s in series if s['values'][i] is not None), default=0))
        val_txt = [fmt_num(t, compact=abs(t) >= 100000) for t in totals]   # l'unité est dans l'infobulle
        val_w = max(p.measure(s, 'small')[0] for s in val_txt) + 8
        x0 = lab_w + 10
        pw = max(10.0, W - x0 - val_w - 4)

        def X(v):
            return x0 + (v - lo) / (hi - lo) * pw

        ticks = d['ticks']
        cr.set_line_width(1)
        last_r = -1e9
        for t in ticks:
            x = round(X(t)) + 0.5
            p.ink(0.22 if t == 0 else 0.08)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()
            s = fmt_val(t, '', compact=max(abs(lo), abs(hi)) >= 10000)
            w = p.measure(s, 'small')[0]
            if x - w / 2 > last_r + 6 and x + w / 2 <= W:
                p.text(x, bottom + 4, s, 'small', 'center', 'top', 0.55)
                last_r = x + w / 2
        hov = self.hover[0] if self.hover else None
        ns = 1 if d['stacked'] else len(series)
        thick_total = min(row * 0.66, 18.0 * ns + 2 * (ns - 1))
        bh = max(2.0, (thick_total - 2 * (ns - 1)) / ns)
        for i in range(n):
            yc = top + row * (i + 0.5)
            if hov == i:
                p.ink(0.06)
                p.rrect(0, top + row * i, W, row, 6)
                cr.fill()
            p.text(lab_w, yc, labels[i], 'normal', 'right', 'middle', 0.85, max_w=lab_w)
            acc = 0.0
            y = yc - thick_total / 2
            for j, s in enumerate(series):
                v = s['values'][i]
                if not v:
                    if not d['stacked']:
                        y += bh + 2
                    continue
                a, b = (acc, acc + v) if d['stacked'] else (0.0, v)
                xa, xb = X(a), X(b)
                xl, xr = min(xa, xb), max(xa, xb)
                if d['stacked'] and j > 0 and a:
                    xl += 1 if v > 0 else 0
                    xr -= 1 if v < 0 else 0
                last = (not d['stacked']) or all(not (series[k]['values'][i] or 0) for k in range(j + 1, len(series)))
                p.rrect(xl, y, max(1.0, xr - xl), bh, min(4.0, bh / 2) if last else 0, left=v < 0, right=v >= 0)
                p.color(s['rgb'], 1.0 if hov in (None, i) else 0.55)
                cr.fill()
                if d['stacked']:
                    acc = b
                else:
                    y += bh + 2
            tip = X(totals[i]) if totals[i] >= 0 else X(0)
            p.text(tip + 6, yc, val_txt[i], 'small', 'left', 'middle', 0.75)
        self.regions = [('rect', 0, top + row * i, W, row, i) for i in range(n)]
        if hov is not None and hov < n and self.mouse:
            lines = [(labels[hov], None, True)]
            for s in series:
                name = f"{s['name']} : " if s['name'] and len(series) > 1 else ''
                lines.append((name + fmt_val(s['values'][hov], unit), s['rgb'], False))
            p.bubble(self.mouse[0], self.mouse[1], lines, W, H)

    def _draw_pie(self, p, W, H):
        d = self.d
        cr = p.cr
        slices, total, unit = d['slices'], d['total'], d['unit']
        hov = self.hover[0] if self.hover else None
        pct = [s['value'] / total * 100 for s in slices]
        pct_txt = [fmt_pct(x) for x in pct]
        # légende à droite (ou dessous si c'est étroit)
        nh = p.measure('Ag', 'normal')[1]
        lh = min(nh + 8, max(nh, (H - 4) / max(1, len(slices))))
        name_w = max(p.measure(s['label'], 'normal')[0] for s in slices)
        pw_max = max(p.measure(t, 'small')[0] for t in pct_txt)
        leg_w = min(16 + name_w + 14 + pw_max + 4, W * 0.55)
        side = W - leg_w - 16 >= min(H, 120)
        if side:
            R = max(10.0, min(H / 2 - 6, (W - leg_w - 24) / 2))
            cx, cy = R + 6, H / 2
            lx, ly = cx + R + 22, H / 2 - lh * len(slices) / 2
            lw = W - lx - 2
        else:
            leg_h = lh * len(slices)
            R = max(10.0, min((H - leg_h - 12) / 2, W / 2 - 6))
            cx, cy = W / 2, R + 4
            lx, ly = max(4, W / 2 - leg_w / 2), cy + R + 10
            lw = min(leg_w, W - lx - 2)
        r_in = R * 0.6 if d['kind'] == 'donut' else 0.0
        a = -math.pi / 2
        gap = 0.012 if len(slices) > 1 else 0
        for i, s in enumerate(slices):
            span = s['value'] / total * 2 * math.pi
            if span <= 0:
                continue
            a0, a1 = a + gap, a + span - gap
            if a1 <= a0:
                a0, a1 = a, a + span
            rr = R + (4 if hov == i else 0)
            cr.new_path()
            if r_in:
                cr.arc(cx, cy, rr, a0, a1)
                cr.arc_negative(cx, cy, r_in, a1, a0)
            else:
                cr.move_to(cx, cy)
                cr.arc(cx, cy, rr, a0, a1)
            cr.close_path()
            p.color(s['color'], 1.0 if hov in (None, i) else 0.5)
            cr.fill()
            self.regions.append(('arc', cx, cy, r_in, R, a, a + span, i))
            a += span
        if r_in > 14:
            # total au centre, en plus petit s'il ne tient pas dans le trou
            big = fmt_val(total, '', compact=total >= 10000)
            font = 'big'
            if p.measure(big, font)[0] > r_in * 1.7:
                font = 'bold'
            fh = p.measure(big, font)[1]
            if p.measure(big, font)[0] <= r_in * 1.8:
                sub = unit or 'total'
                if r_in > fh * 1.4 and p.measure(sub, 'small')[0] <= r_in * 1.7:
                    p.text(cx, cy + 1, big, font, 'center', 'bottom', 0.9)
                    p.text(cx, cy + 1, sub, 'small', 'center', 'top', 0.6)
                else:
                    p.text(cx, cy, big, font, 'center', 'middle', 0.9)
        for i, s in enumerate(slices):
            y = ly + i * lh
            p.rrect(lx, y + (lh - 10) / 2, 10, 10, 2.5)
            p.color(s['color'], 1.0 if hov in (None, i) else 0.5)
            cr.fill()
            p.text(lx + 16, y + lh / 2, s['label'], 'normal', 'left', 'middle', 0.85, max_w=max(20, lw - 16 - pw_max - 8))
            p.text(lx + lw, y + lh / 2, pct_txt[i], 'small', 'right', 'middle', 0.6)
            self.regions.append(('rect', lx, y, lw, lh, i))
        if hov is not None and self.mouse:
            s = slices[hov]
            p.bubble(self.mouse[0], self.mouse[1],
                     [(s['label'], s['color'], True), (f"{fmt_val(s['value'], unit)}  ·  {pct_txt[hov]}", None, False)], W, H)

    def _draw_calendar(self, p, W, H):
        d = self.d
        cr = p.cr
        cells, ncols, q, rgb, unit = d['cells'], d['ncols'], d['q'], d['rgb'], d['unit']
        left = p.measure('mer.', 'small')[0] + 8
        top = p.small_h + 6
        legend_h = p.small_h + 10
        step = min(19.0, (W - left - 2) / ncols, (H - top - legend_h) / 7)
        gap = 3 if step >= 10 else 2 if step >= 6 else 1
        cs = max(1.0, step - gap)
        grid_w = step * ncols
        x0 = left + max(0.0, (W - left - grid_w) / 2)
        hov = self.hover[0] if self.hover else None

        def level(v):
            if v <= 0:
                return 0
            if v <= q[0]:
                return 1
            if v <= q[1]:
                return 2
            if v <= q[2]:
                return 3
            return 4
        alphas = [0, 0.32, 0.55, 0.78, 1.0]
        # mois en haut, à la colonne où le mois commence
        last_x = -1e9
        for col, row, dt, v in cells:
            if dt.day == 1:
                x = x0 + col * step
                if x > last_x + 6 and x + 20 < W:
                    w, _h = p.text(x, 0, MONTHS[dt.month - 1], 'small', alpha=0.6)
                    last_x = x + w
        for row in (0, 2, 4):
            p.text(x0 - 6, top + row * step + cs / 2, WEEKDAYS[row], 'small', 'right', 'middle', 0.55)
        for i, (col, row, dt, v) in enumerate(cells):
            x, y = x0 + col * step, top + row * step
            p.rrect(x, y, cs, cs, min(3.0, cs / 3.5))
            lv = level(v)
            if lv == 0:
                p.ink(0.08)
            else:
                p.color(rgb, alphas[lv])
            cr.fill()
            if hov == i:
                cr.set_line_width(1.5)
                p.rrect(x - 1, y - 1, cs + 2, cs + 2, min(3.5, cs / 3))
                p.ink(0.8)
                cr.stroke()
            self.regions.append(('rect', x - gap / 2, y - gap / 2, step, step, i))
        # légende Moins … Plus
        ly = top + 7 * step + 4
        rx = x0 + grid_w - gap
        w_plus = p.measure('Plus', 'small')[0]
        rx -= w_plus
        p.text(rx, ly, 'Plus', 'small', alpha=0.55)
        sq = min(cs, 11)
        for lv in range(4, -1, -1):
            rx -= sq + 3
            p.rrect(rx, ly + (p.small_h - sq) / 2, sq, sq, 2.5)
            if lv == 0:
                p.ink(0.08)
            else:
                p.color(rgb, alphas[lv])
            cr.fill()
        p.text(rx - 5, ly, 'Moins', 'small', 'right', alpha=0.55)
        if d.get('total'):
            p.text(x0, ly, f"{fmt_val(d['total'], unit)} sur l’année", 'small', alpha=0.55)
        if hov is not None and hov < len(cells) and self.mouse:
            _c, _r, dt, v = cells[hov]
            date = f'{WEEKDAYS[dt.weekday()]} {dt.day} {MONTHS[dt.month - 1]} {dt.year}'
            p.bubble(self.mouse[0], self.mouse[1], [(date, None, True), (fmt_val(v, unit) if v else 'Aucune activité', None, False)], W, H)

    def _draw_matrix(self, p, W, H):
        d = self.d
        cr = p.cr
        m, rows, cols, lo, hi, rgb, unit = d['m'], d['rows'], d['cols'], d['lo'], d['hi'], d['rgb'], d['unit']
        left = min(max(p.measure(s, 'small')[0] for s in rows) + 8, W * 0.3)
        top = p.small_h + 6
        nr, nc = len(rows), len(cols)
        cw = (W - left) / nc
        ch = (H - top) / nr
        gap = 2 if min(cw, ch) > 6 else 1
        step_lab = self._xlabels_step(p, cols, cw)
        for j in range(0, nc, step_lab):
            p.text(left + cw * (j + 0.5), 0, cols[j], 'small', 'center', alpha=0.6, max_w=cw * step_lab)
        hov = self.hover[0] if self.hover else None
        for i in range(nr):
            p.text(left - 6, top + ch * (i + 0.5), rows[i], 'small', 'right', 'middle', 0.6, max_w=left - 6)
            for j in range(nc):
                v = m[i][j]
                x, y = left + cw * j, top + ch * i
                p.rrect(x + gap / 2, y + gap / 2, cw - gap, ch - gap, min(3.0, cw / 4, ch / 4))
                if v is None:
                    p.ink(0.04)
                else:
                    t = (v - lo) / (hi - lo) if hi > lo else 1.0
                    if t <= 0 and lo >= 0 and v == 0:
                        p.ink(0.08)
                    else:
                        p.color(rgb, 0.15 + 0.85 * t)
                cr.fill()
                idx = i * nc + j
                if hov == idx:
                    cr.set_line_width(1.5)
                    p.rrect(x + gap / 2, y + gap / 2, cw - gap, ch - gap, min(3.0, cw / 4, ch / 4))
                    p.ink(0.8)
                    cr.stroke()
                self.regions.append(('rect', x, y, cw, ch, idx))
        if hov is not None and self.mouse:
            i, j = divmod(hov, nc)
            p.bubble(self.mouse[0], self.mouse[1], [(f'{rows[i]} · {cols[j]}', None, True), (fmt_val(m[i][j], unit), None, False)], W, H)

    def _draw_spark(self, p, W, H):
        d = self.d
        cr = p.cr
        s = d['series'][0]
        vals, n, lo, hi = s['values'], d['n'], d['lo'], d['hi']
        pad = 4

        def X(i):
            return pad + ((W - 2 * pad) * i / (n - 1) if n > 1 else (W - 2 * pad) / 2)

        def Y(v):
            return H - pad - (v - lo) / (hi - lo) * (H - 2 * pad)
        pts = [(X(i), Y(v), Y(max(lo, 0) if lo < 0 < hi else lo)) if v is not None else None for i, v in enumerate(vals)]
        for seg in _segments(pts):
            if len(seg) > 1:
                cr.move_to(seg[0][0], seg[0][1])
                for x, y, _b in seg[1:]:
                    cr.line_to(x, y)
                for x, _y, b in reversed(seg):
                    cr.line_to(x, b)
                cr.close_path()
                p.color(s['rgb'], 0.14)
                cr.fill()
        cr.set_line_width(1.75)
        cr.set_line_join(1)
        cr.set_line_cap(1)
        for seg in _segments(pts):
            cr.move_to(seg[0][0], seg[0][1])
            for x, y, _b in seg[1:]:
                cr.line_to(x, y)
            p.color(s['rgb'])
            cr.stroke()
        last = next((i for i in range(n - 1, -1, -1) if pts[i]), None)
        hov = self.hover[0] if self.hover else None
        for i in ([last] if last is not None else []) + ([hov] if hov is not None and pts[hov] else []):
            cr.arc(pts[i][0], pts[i][1], 3, 0, 2 * math.pi)
            p.color(s['rgb'])
            cr.fill()
        half = (W - 2 * pad) / max(1, n - 1) / 2
        self.regions = [('rect', X(i) - half, 0, 2 * half, H, i) for i in range(n)]
        if hov is not None and self.mouse:
            p.bubble(self.mouse[0], self.mouse[1], [(f"{d['labels'][hov]} : {fmt_val(vals[hov], d['unit'])}", None, False)], W, H)


def _segments(pts):
    """Découpe une liste de points (ou None) en morceaux continus."""
    segs, cur = [], []
    for pt in pts:
        if pt is None:
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(pt)
    if cur:
        segs.append(cur)
    return segs


# ================================================================ API

def chart_widget(spec, height=200):
    """Widget prêt à l'emploi : titre (facultatif) + graphique. Ne lève jamais d'exception."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    box.add_css_class('ch-chart')
    try:
        title = str((spec or {}).get('title') or '') if isinstance(spec, dict) else ''
        sub = str((spec or {}).get('subtitle') or '') if isinstance(spec, dict) else ''
        kind = str((spec or {}).get('kind') or '') if isinstance(spec, dict) else ''
        if title and kind != 'sparkline':
            t = Gtk.Label(label=title, xalign=0, wrap=True)
            t.add_css_class('ch-title')
            box.append(t)
        if sub and kind != 'sparkline':
            s = Gtk.Label(label=sub, xalign=0, wrap=True)
            s.add_css_class('ch-subtitle')
            box.append(s)
        ch = Chart(spec, height)
        box.chart = ch
        if ch.d is None:
            # données inutilisables : un message lisible (sélectionnable) plutôt qu'un cadre vide
            row = Gtk.Box(spacing=8)
            row.add_css_class('ch-error')
            img = Gtk.Image.new_from_icon_name('dialog-information-symbolic')
            img.set_valign(Gtk.Align.START)
            row.append(img)
            msg = Gtk.Label(label=ch.error or 'Aucune donnée.', xalign=0, wrap=True, hexpand=True)
            msg.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            row.append(msg)
            box.append(row)
        else:
            box.append(ch)
            ch.update_property([Gtk.AccessibleProperty.LABEL], [title or 'Graphique'])
    except Exception as e:
        err = Gtk.Label(label=f'Graphique impossible ({type(e).__name__}).', xalign=0, wrap=True)
        err.add_css_class('ch-error')
        box.append(err)
        box.chart = None
    return box
