"""Page « Statistiques » : ce que tu fais avec Claude, calculé à partir des transcripts JSONL.

    insights_page(win, hub, on_open=None)   # on_open(cwd, session_id) ouvre une conversation

Les transcripts (~/.claude/projects/*/*.jsonl et leurs sous-agents) sont lus en flux, ligne à
ligne, dans un thread. Un cache incrémental (~/.cache/claude-desk/insights.json) retient pour
chaque fichier sa taille, sa date et l'endroit où la lecture s'est arrêtée : on ne relit ensuite
que ce qui a été ajouté.
"""
import calendar
import datetime
import json
import os
import threading
import time

from gi.repository import Adw, GLib, Gtk

from . import accounts
from .backend import CACHE_DIR, CHATS_DIR, HOME, encode_cwd, is_injected, short
from .charts import MONTHS, PALETTE, chart_widget, fmt_num, fmt_val
from .widgets import clear, icon, lbl

CACHE_FILE = os.path.join(CACHE_DIR, 'insights.json')
CACHE_VERSION = 1
GAP_S = 10 * 60          # au-delà de 10 min sans message : c'est une pause
SLOT_S = 5 * 60          # le temps actif se compte par tranches de 5 min
PERIODS = [('7 jours', 7), ('30 jours', 30), ('1 an', 365), ('Tout', 0)]

CSS = """
.in-stat { padding: 14px 16px; }
.in-num { font-size: 1.75em; font-weight: 800; }
.in-lbl { font-weight: 600; }
.in-sub { font-size: 0.85em; opacity: 0.62; }
.in-card { padding: 14px 16px 12px 16px; }
.in-card-title { font-weight: 700; }
.in-card-sub { font-size: 0.85em; opacity: 0.62; }
.in-ic-0 { color: #1f9cc4; } .in-ic-1 { color: #81C995; } .in-ic-2 { color: #FBC02D; }
.in-ic-3 { color: #c792ea; } .in-ic-4 { color: #e5534b; } .in-ic-5 { color: #f0883e; }
.in-period > button { padding: 2px 12px; min-height: 28px; }
.in-foot { font-size: 0.8em; opacity: 0.5; }
.in-list row { min-height: 44px; }
"""

_LOCK = threading.Lock()


# ================================================================ lecture des transcripts

_TS = {}     # « AAAA-MM-JJTHH » → epoch de cette heure UTC
_HOUR = {}   # epoch // 3600 → (date locale, heure locale)


def _epoch(ts):
    k = ts[:13]
    b = _TS.get(k)
    if b is None:
        b = calendar.timegm((int(k[0:4]), int(k[5:7]), int(k[8:10]), int(k[11:13]), 0, 0))
        _TS[k] = b
    return b + int(ts[14:16]) * 60 + int(ts[17:19])


def _local(ep):
    eh = ep // 3600
    r = _HOUR.get(eh)
    if r is None:
        lt = time.localtime(eh * 3600)
        r = (f'{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}', lt.tm_hour)
        _HOUR[eh] = r
    return r


def _list_files(root=None):
    """[(chemin, dossier projet, id de session, principal?)] — principal = pas un sous-agent."""
    root = root or accounts.projects_dir()
    out = []
    try:
        projs = os.listdir(root)
    except OSError:
        return out
    # les dossiers qui sont des liens vers un autre dossier de projet viennent après : on ne lit chaque fichier qu'une fois
    projs.sort(key=lambda n: (os.path.islink(os.path.join(root, n)), n))
    real = set()

    def add(p, proj, sid, main):
        rp = os.path.realpath(p)
        if rp not in real:
            real.add(rp)
            out.append((p, proj, sid, main))
    for proj in projs:
        pd = os.path.join(root, proj)
        try:
            names = os.listdir(pd)
        except OSError:
            continue
        for n in names:
            p = os.path.join(pd, n)
            if n.endswith('.jsonl'):
                add(p, proj, n[:-6], True)
            else:
                sub = os.path.join(p, 'subagents')
                try:
                    subs = os.listdir(sub)
                except OSError:
                    continue
                for m in subs:
                    if m.endswith('.jsonl'):
                        add(os.path.join(sub, m), proj, n, False)
    return out


def _new_rec(proj, sid, main, num):
    return {'proj': proj, 'sid': sid, 'main': main, 'n': num, 'mtime': 0, 'size': 0, 'off': 0,
            'cwd': '', 'cwd0': '', 'title': '', 'ctitle': '',
            'lid': None, 'lu': [0, 0, 0, 0], 'lts': 0,
            'd': {},   # jour → [tes messages, réponses, sortie, entrée, cache lu, cache écrit, masque d'activité]
            'm': {},   # jour → {modèle: réponses}
            't': {}}   # jour → {outil: appels}


def _day(rec, day):
    r = rec['d'].get(day)
    if r is None:
        r = rec['d'][day] = [0, 0, 0, 0, 0, 0, 0]
    return r


def _mark(rec, ep):
    """Marque le temps actif : la tranche de 5 min de ep, et celles depuis le message précédent si l'écart est court."""
    last = rec['lts']
    first = ep // SLOT_S
    if last and 0 < ep - last <= GAP_S:
        first = last // SLOT_S
    for s in range(first, ep // SLOT_S + 1):
        t = s * SLOT_S
        day, hour = _local(t)
        _day(rec, day)[6] |= 1 << (hour * 12 + (t % 3600) // SLOT_S)
    if ep > last:
        rec['lts'] = ep


def _see_cwd(rec, d):
    if rec['cwd']:
        return
    c = d.get('cwd')
    if isinstance(c, str) and c:
        if not rec['cwd0']:
            rec['cwd0'] = c
        if encode_cwd(c) == rec['proj']:
            rec['cwd'] = c


def _owned(rec, seen, key):
    """Les conversations « bifurquées » (fork) recopient l'historique : chaque message n'est compté
    que dans le premier fichier où il apparaît."""
    o = seen.get(key)
    if o is None:
        seen[key] = rec['n']
        return True
    return o == rec['n']


def _process(rec, line, seen):
    if line.startswith(b'{"type":"'):
        if line.startswith(b'{"type":"ai-title"') or line.startswith(b'{"type":"custom-title"'):
            d = json.loads(line)
            if d.get('customTitle'):
                rec['ctitle'] = str(d['customTitle'])
            elif d.get('aiTitle'):
                rec['title'] = str(d['aiTitle'])
            return
        if not (line.startswith(b'{"type":"assistant"') or line.startswith(b'{"type":"user"')):
            return
    head = line[:700]
    if b'"role":"assistant"' in head or b'"type":"assistant"' in head:
        d = json.loads(line)
        if d.get('type') != 'assistant':
            return
        mid = (d.get('message') or {}).get('id')
        if isinstance(mid, str) and mid and not _owned(rec, seen, 'a' + mid[-16:]):
            return
        _assistant(rec, d)
    elif b'"type":"user"' in head:
        if b'"tool_result"' in head or b'"tool_use_id"' in head:
            return   # résultat d'outil : ni un message de toi, ni utile ici
        d = json.loads(line)
        if d.get('type') != 'user':
            return
        ts = d.get('timestamp')
        if isinstance(ts, str) and not _owned(rec, seen, 'u' + ts):
            return
        _user(rec, d)


def _assistant(rec, d):
    msg = d.get('message') or {}
    ts = d.get('timestamp')
    if not isinstance(ts, str) or len(ts) < 19:
        return
    ep = _epoch(ts)
    day, _h = _local(ep)
    side = (not rec['main']) or bool(d.get('isSidechain'))
    u = msg.get('usage') or {}
    vals = [int(u.get('input_tokens') or 0), int(u.get('output_tokens') or 0),
            int(u.get('cache_read_input_tokens') or 0), int(u.get('cache_creation_input_tokens') or 0)]
    mid = msg.get('id')
    row = _day(rec, day)
    if mid and mid == rec['lid']:
        # même réponse découpée en plusieurs lignes : on n'ajoute que la différence
        prev = rec['lu']
        delta = [max(0, v - p) for v, p in zip(vals, prev)]
        rec['lu'] = [max(v, p) for v, p in zip(vals, prev)]
    else:
        rec['lid'] = mid
        rec['lu'] = vals
        delta = vals
        if not side:
            row[1] += 1
        model = msg.get('model')
        if isinstance(model, str) and model and not model.startswith('<'):
            m = rec['m'].setdefault(day, {})
            m[model] = m.get(model, 0) + 1
    row[2] += delta[1]
    row[3] += delta[0]
    row[4] += delta[2]
    row[5] += delta[3]
    content = msg.get('content')
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get('type') == 'tool_use':
                name = str(b.get('name') or '?')
                t = rec['t'].setdefault(day, {})
                t[name] = t.get(name, 0) + 1
    if not side:
        _see_cwd(rec, d)
        _mark(rec, ep)


def _user(rec, d):
    if not rec['main'] or d.get('isSidechain') or d.get('isMeta'):
        return
    ts = d.get('timestamp')
    if not isinstance(ts, str) or len(ts) < 19:
        return
    c = (d.get('message') or {}).get('content')
    real = False
    if isinstance(c, str):
        real = bool(c.strip()) and (not is_injected(c) or c.lstrip().startswith('<command-name>'))
    elif isinstance(c, list):
        for b in c:
            if not isinstance(b, dict):
                continue
            ty = b.get('type')
            if ty == 'tool_result':
                return
            if ty == 'text':
                t = b.get('text') or ''
                if t.strip() and (not is_injected(t) or t.lstrip().startswith('<command-name>')):
                    real = True
            elif ty in ('image', 'document'):
                real = True
    if not real:
        return
    ep = _epoch(ts)
    day, _h = _local(ep)
    _day(rec, day)[0] += 1
    _see_cwd(rec, d)
    _mark(rec, ep)


def load_cache(path=None):
    path = path or CACHE_FILE
    try:
        with open(path, encoding='utf-8') as f:
            c = json.load(f)
        if c.get('version') == CACHE_VERSION and isinstance(c.get('files'), dict) and isinstance(c.get('seen'), dict):
            return c
    except Exception:
        pass
    return {'version': CACHE_VERSION, 'files': {}, 'seen': {}, 'next': 1}


def save_cache(cache, path=None):
    path = path or CACHE_FILE
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(cache, f, separators=(',', ':'), ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def scan(progress=None, cache_path=None, root=None):
    """Met le cache à jour (lecture incrémentale). progress(lus, à_lire) appelé de temps en temps.
    Renvoie (cache, infos) où infos = {'seconds', 'bytes', 'files'}."""
    t0 = time.time()
    with _LOCK:
        cache = load_cache(cache_path)
        listed = _list_files(root)
        present = {p for p, *_x in listed}
        if any(p not in present for p in cache['files']):
            # un transcript a disparu : on repart de zéro pour que les comptes restent justes
            cache = {'version': CACHE_VERSION, 'files': {}, 'seen': {}, 'next': 1}
        files, seen = cache['files'], cache['seen']
        todo = []
        for path, proj, sid, main in listed:
            try:
                st = os.stat(path)
            except OSError:
                continue
            rec = files.get(path)
            if rec is not None and rec.get('size') == st.st_size and rec.get('mtime') == st.st_mtime:
                continue
            if rec is None or st.st_size < rec.get('off', 0):
                num = rec['n'] if rec else cache['next']
                if not rec:
                    cache['next'] += 1
                rec = files[path] = _new_rec(proj, sid, main, num)
            todo.append((path, rec, st))
        todo.sort(key=lambda x: x[2].st_mtime)
        total = sum(max(0, st.st_size - rec['off']) for _p, rec, st in todo)
        done = 0
        last_report = 0.0
        if progress:
            progress(0, total)
        for path, rec, st in todo:
            off = rec['off']
            try:
                with open(path, 'rb') as f:
                    f.seek(off)
                    for line in f:
                        if not line.endswith(b'\n'):
                            break   # ligne en cours d'écriture : on la relira plus tard
                        off += len(line)
                        done += len(line)
                        try:
                            _process(rec, line, seen)
                        except Exception:
                            pass
                        if progress and done - last_report > 8_000_000:
                            last_report = done
                            progress(done, total)
            except OSError:
                pass
            rec['off'] = off
            rec['size'] = st.st_size
            rec['mtime'] = st.st_mtime
        if todo:
            save_cache(cache, cache_path)
        if progress:
            progress(total, total)
    return cache, {'seconds': time.time() - t0, 'bytes': total, 'files': len(todo)}


# ================================================================ agrégation

def model_name(m):
    """claude-opus-5-5 → Opus 5.5 ; claude-sonnet-4-5-20250929 → Sonnet 4.5."""
    parts = [p for p in str(m).replace('claude-', '', 1).split('-') if p and not (p.isdigit() and len(p) >= 8)]
    words = [p.capitalize() for p in parts if not p.isdigit()]
    nums = [p for p in parts if p.isdigit()]
    s = ' '.join(words)
    if nums:
        s = (s + ' ' if s else '') + '.'.join(nums)
    return s or str(m)


def tool_name(n):
    if n.startswith('mcp__'):
        parts = n.split('__')
        server = parts[1] if len(parts) > 1 else ''
        for pre in ('claude_ai_', 'plugin_', 'claude-in-'):
            if server.startswith(pre):
                server = server[len(pre):]
        server = server.replace('_', ' ').strip()
        tool = parts[2] if len(parts) > 2 else ''
        return f'{tool} · {server}' if tool else server
    return n


def _project_of(rec):
    cwd = rec.get('cwd') or rec.get('cwd0') or ''
    if cwd and os.path.dirname(cwd) == CHATS_DIR:
        return 'chats', 'Chats sans projet', cwd
    if cwd == HOME:
        return rec['proj'], 'Dossier personnel', cwd
    if cwd:
        return rec['proj'], os.path.basename(cwd.rstrip('/')) or cwd, cwd
    p = rec['proj']
    return p, p.rsplit('-', 1)[-1] or p, ''


def _popcount(x):
    return int(x).bit_count()


def aggregate(cache, days_back=0, today=None):
    """Chiffres pour une période (days_back jours, 0 = tout)."""
    today = today or datetime.date.today()
    start = (today - datetime.timedelta(days=days_back - 1)).isoformat() if days_back else ''
    tot = {'prompts': 0, 'replies': 0, 'out': 0, 'inp': 0, 'cr': 0, 'cc': 0}
    projects, models, tools = {}, {}, {}
    masks = {}            # jour → union des masques (période)
    daily_all = {}        # jour → messages (toute la période connue)
    convs = []
    for path, rec in cache['files'].items():
        cmsg = cslots = ctok = 0
        cdays = []
        for day, r in rec['d'].items():
            n = r[0] + r[1]
            if n:
                daily_all[day] = daily_all.get(day, 0) + n
            if day < start:
                continue
            tot['prompts'] += r[0]
            tot['replies'] += r[1]
            tot['out'] += r[2]
            tot['inp'] += r[3]
            tot['cr'] += r[4]
            tot['cc'] += r[5]
            if r[6]:
                masks[day] = masks.get(day, 0) | r[6]
                cslots += _popcount(r[6])
            cmsg += n
            ctok += r[2]
            if n:
                cdays.append(day)
        for day, ms in rec['m'].items():
            if day >= start:
                for k, v in ms.items():
                    models[k] = models.get(k, 0) + v
        for day, ts in rec['t'].items():
            if day >= start:
                for k, v in ts.items():
                    tools[k] = tools.get(k, 0) + v
        key, name, cwd = _project_of(rec)
        if cmsg:
            p = projects.setdefault(key, {'name': name, 'msgs': 0, 'convs': 0})
            p['msgs'] += cmsg
        if rec['main'] and cmsg and any(rec['d'][dd][0] for dd in cdays):
            projects[key]['convs'] += 1
            convs.append({'sid': rec['sid'], 'cwd': rec.get('cwd') or rec.get('cwd0') or '', 'project': name,
                          'title': rec.get('ctitle') or rec.get('title') or '', 'msgs': cmsg, 'slots': cslots,
                          'tokens': ctok, 'last': max(cdays), 'first': min(cdays)})
    hours = [0.0] * 24
    for m in masks.values():
        for h in range(24):
            hours[h] += _popcount((m >> (h * 12)) & 0xFFF) * SLOT_S / 3600
    active_h = sum(hours)
    # séries de jours consécutifs (sur tout l'historique)
    act = sorted(d for d, n in daily_all.items() if n)
    best = cur = 0
    prev = None
    for ds in act:
        dd = datetime.date.fromisoformat(ds)
        cur = cur + 1 if prev is not None and (dd - prev).days == 1 else 1
        best = max(best, cur)
        prev = dd
    streak = 0
    dset = set(act)
    d = today if today.isoformat() in dset else today - datetime.timedelta(days=1)
    while d.isoformat() in dset:
        streak += 1
        d -= datetime.timedelta(days=1)
    convs.sort(key=lambda c: -c['msgs'])
    return {'tot': tot, 'projects': sorted(projects.values(), key=lambda p: -p['msgs']), 'models': models,
            'tools': tools, 'hours': hours, 'active_h': active_h, 'daily': daily_all, 'streak': streak,
            'best': best, 'convs': convs, 'nconv': len(convs), 'active_days': sum(1 for d in masks if masks[d])}


# ================================================================ interface

def _date_fr(ds):
    try:
        d = datetime.date.fromisoformat(ds)
    except Exception:
        return ds
    y = '' if d.year == datetime.date.today().year else f' {d.year}'
    return f'{d.day} {MONTHS[d.month - 1]}{y}'


def _title(t):
    n = t.count('(fork)')
    if n:
        t = t.replace('(fork)', '').strip() + ' (copie)'
    return t


def _hours_fr(h):
    if h < 1:
        return f'{round(h * 60)} min'
    if h < 10:
        hh = int(h)
        mm = round((h - hh) * 60)
        return f'{hh} h {mm:02d}' if mm else f'{hh} h'
    return f'{fmt_num(round(h))} h'


def _plural(n, one, many):
    return f'{fmt_num(n)} {one if n == 1 else many}'


def _tile(icon_name, color_idx, value, label, sub):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    b.add_css_class('card')
    b.add_css_class('in-stat')
    head = Gtk.Box(spacing=6)
    head.append(icon(icon_name, f'in-ic-{color_idx}'))
    head.append(lbl(label, 'in-lbl', ellipsize=True))
    b.append(head)
    b.append(lbl(value, 'in-num', 'numeric'))
    b.append(lbl(sub, 'in-sub', wrap=True))
    return b


def _card(title, sub, child):
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True)
    b.add_css_class('card')
    b.add_css_class('in-card')
    head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
    head.append(lbl(title, 'in-card-title'))
    if sub:
        head.append(lbl(sub, 'in-card-sub', wrap=True))
    b.append(head)
    b.append(child)
    return b


def insights_page(win, hub, on_open=None):
    """Présente la page « Statistiques » (Adw.Dialog) sur win."""
    dlg = Adw.Dialog(title='Statistiques', content_width=980, content_height=760)
    state = {'cache': None, 'period': 30, 'info': None, 'busy': False, 'alive': True}

    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar()
    seg = Gtk.Box(css_classes=['linked', 'in-period'])
    toggles = []
    first = None
    for text, days in PERIODS:
        t = Gtk.ToggleButton(label=text)
        if first is None:
            first = t
        else:
            t.set_group(first)
        t.days = days
        toggles.append(t)
        seg.append(t)
    hb.set_title_widget(seg)
    refresh_btn = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Mettre à jour')
    hb.pack_start(refresh_btn)
    tv.add_top_bar(hb)

    stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
    # -- chargement
    load = Adw.StatusPage(icon_name='document-open-recent-symbolic', title='Lecture de tes conversations…',
                          description='La première fois, cela peut prendre quelques secondes. Ensuite, c’est instantané.')
    lbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER, width_request=360)
    bar = Gtk.ProgressBar(show_text=False)
    ptext = lbl('', 'dim-label', 'caption', 'numeric', xalign=0.5)
    lbox.append(bar)
    lbox.append(ptext)
    load.set_child(lbox)
    stack.add_named(load, 'load')
    # -- contenu
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=14, margin_bottom=18, margin_start=18, margin_end=18)
    sw.set_child(body)
    stack.add_named(sw, 'content')
    # -- vide / erreur
    empty = Adw.StatusPage(icon_name='dialog-information-symbolic', title='Pas encore de statistiques',
                           description='Discute un peu avec Claude : tes chiffres apparaîtront ici.')
    stack.add_named(empty, 'empty')
    tv.set_content(stack)
    dlg.set_child(tv)

    def open_conv(c):
        if on_open and c.get('cwd'):
            dlg.close()
            try:
                on_open(c['cwd'], c['sid'])
            except Exception:
                pass

    def render():
        cache = state['cache']
        if cache is None:
            return
        if not cache['files']:
            stack.set_visible_child_name('empty')
            return
        try:
            a = aggregate(cache, state['period'])
        except Exception as e:
            empty.set_title('Statistiques indisponibles')
            empty.set_description(f'Le calcul a échoué ({type(e).__name__}). Essaie « Mettre à jour ».')
            stack.set_visible_child_name('empty')
            return
        clear(body)
        tot = a['tot']
        pname = next(t for t, d in PERIODS if d == state['period'])
        per = 'depuis le début' if not state['period'] else f'sur {pname}' if state['period'] != 365 else 'sur un an'

        # chiffres clés
        fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True, min_children_per_line=3,
                         max_children_per_line=6, column_spacing=10, row_spacing=10)
        nproj = sum(1 for p in a['projects'] if p['convs'])
        inp_all = tot['inp'] + tot['cr'] + tot['cc']
        cache_pct = (tot['cr'] / inp_all * 100) if inp_all else 0
        tiles = [
            ('chat-message-new-symbolic', 0, fmt_num(a['nconv']), 'Conversations',
             f"dans {_plural(nproj, 'projet', 'projets')}"),
            ('mail-send-symbolic', 1, fmt_num(tot['prompts'] + tot['replies'], compact=True), 'Messages',
             f"{fmt_num(tot['prompts'])} de toi · {fmt_num(tot['replies'])} de Claude"),
            ('document-edit-symbolic', 2, fmt_num(tot['out'], compact=True), 'Tokens écrits', 'générés par Claude'),
            ('document-open-symbolic', 3, fmt_num(inp_all, compact=True), 'Tokens lus',
             f"dont {fmt_num(round(cache_pct))} % depuis le cache" if inp_all else 'contexte envoyé à Claude'),
            ('alarm-symbolic', 4, _hours_fr(a['active_h']), 'Temps actif',
             f"estimé sur {_plural(a['active_days'], 'jour', 'jours')}, pauses exclues"),
            ('starred-symbolic', 5, _plural(a['streak'], 'jour', 'jours'), 'Série en cours',
             f"record : {_plural(a['best'], 'jour', 'jours')} d’affilée"),
        ]
        for t in tiles:
            fb.append(_tile(*t))
        body.append(fb)

        # calendrier de l'année
        body.append(_card('Ton année avec Claude', 'Messages échangés chaque jour (les tiens et ceux de Claude)',
                          chart_widget({'kind': 'heatmap', 'days': a['daily'], 'unit': 'messages'}, 190)))

        grid = Gtk.Grid(column_spacing=14, row_spacing=14, column_homogeneous=True)
        body.append(grid)
        today = datetime.date.today()
        d30 = [today - datetime.timedelta(days=29 - i) for i in range(30)]
        g30 = chart_widget({'kind': 'bar', 'labels': [f'{d.day} {MONTHS[d.month - 1]}' for d in d30],
                            'values': [a['daily'].get(d.isoformat(), 0) for d in d30], 'unit': 'messages'}, 200)
        grid.attach(_card('30 derniers jours', 'Messages par jour', g30), 0, 0, 1, 1)
        hrs = chart_widget({'kind': 'bar', 'labels': [f'{h} h' for h in range(24)], 'unit': 'h',
                            'series': [{'name': 'Temps actif', 'values': [round(x, 2) for x in a['hours']], 'color': PALETTE[3]}]}, 200)
        grid.attach(_card('Heure de la journée', f'Temps actif par heure, {per}', hrs), 1, 0, 1, 1)

        projs = a['projects'][:10]
        if projs:
            pw = chart_widget({'kind': 'hbar', 'labels': [p['name'] for p in projs], 'values': [p['msgs'] for p in projs],
                               'unit': 'messages'}, 300)
        else:
            pw = lbl('Aucune activité sur cette période.', 'dim-label')
        grid.attach(_card('Projets', f'Les 10 plus actifs {per}, en messages', pw), 0, 1, 1, 1)

        mods = sorted(a['models'].items(), key=lambda kv: -kv[1])
        if mods:
            mw = chart_widget({'kind': 'donut', 'labels': [model_name(k) for k, _v in mods], 'values': [v for _k, v in mods],
                               'unit': 'réponses'}, 240)
        else:
            mw = lbl('Aucune réponse sur cette période.', 'dim-label')
        grid.attach(_card('Modèles', 'Réponses par modèle (sous-agents compris)', mw), 1, 1, 1, 1)

        tls = sorted(a['tools'].items(), key=lambda kv: -kv[1])[:12]
        if tls:
            tw = chart_widget({'kind': 'hbar', 'labels': [tool_name(k) for k, _v in tls], 'values': [v for _k, v in tls],
                               'unit': 'appels', 'series': [{'name': 'Appels', 'values': [v for _k, v in tls], 'color': PALETTE[1]}]}, 320)
        else:
            tw = lbl('Aucun outil utilisé sur cette période.', 'dim-label')
        grid.attach(_card('Outils les plus utilisés', 'Lectures, commandes, modifications… (sous-agents compris)', tw), 0, 2, 1, 1)

        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=['boxed-list', 'in-list'])
        for c in a['convs'][:10]:
            r = Adw.ActionRow()
            r.set_use_markup(False)
            r.set_title(short(_title(c['title']) or f"Conversation du {_date_fr(c['first'])}", 60))
            bits = [c['project'], _date_fr(c['last']), _plural(c['msgs'], 'message', 'messages')]
            if c['slots']:
                bits.append(_hours_fr(c['slots'] * SLOT_S / 3600))
            r.set_subtitle('  ·  '.join(bits))
            r.set_subtitle_lines(1)
            if on_open and c['cwd']:
                r.set_activatable(True)
                r.add_suffix(icon('go-next-symbolic', 'dim-label'))
                r.connect('activated', lambda _r, c=c: open_conv(c))
                r.set_tooltip_text('Ouvrir cette conversation')
            lb.append(r)
        if not a['convs']:
            lb = lbl('Aucune conversation sur cette période.', 'dim-label')
        grid.attach(_card('Conversations les plus longues', f'En nombre de messages, {per}', lb), 1, 2, 1, 1)

        info = state['info'] or {}
        foot = 'Chiffres calculés à partir des transcripts de Claude Code (~/.claude/projects).'
        if info.get('bytes'):
            foot += f" Dernière mise à jour : {fmt_val(info['bytes'] / 1e6, 'Mo', compact=False)} lus en {fmt_num(round(info['seconds'], 1))} s."
        body.append(lbl(foot, 'in-foot', wrap=True))
        stack.set_visible_child_name('content')

    def on_period(t):
        if t.get_active() and state['period'] != t.days:
            state['period'] = t.days
            render()

    for t in toggles:
        if t.days == state['period']:
            t.set_active(True)
        t.connect('toggled', on_period)

    def progress(done, total):
        def ui():
            if not state['alive']:
                return False
            if total:
                bar.set_fraction(min(1.0, done / total))
                ptext.set_text(f"{fmt_num(done / 1e6)} Mo sur {fmt_num(total / 1e6)} Mo")
            else:
                bar.pulse()
            return False
        GLib.idle_add(ui)

    def compute(*_a):
        if state['busy']:
            return
        state['busy'] = True
        refresh_btn.set_sensitive(False)
        if state['cache'] is None:
            stack.set_visible_child_name('load')

        def work():
            try:
                cache, info = scan(progress)
                err = None
            except Exception as e:
                cache, info, err = None, None, e

            def done():
                state['busy'] = False
                if not state['alive']:
                    return False
                refresh_btn.set_sensitive(True)
                if err is not None:
                    empty.set_title('Statistiques indisponibles')
                    empty.set_description(f'Impossible de lire les conversations ({type(err).__name__}).')
                    stack.set_visible_child_name('empty')
                    return False
                state['cache'], state['info'] = cache, info
                dlg.insights_info = info   # utile pour les tests
                render()
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    refresh_btn.connect('clicked', compute)
    dlg.connect('closed', lambda *_a: state.update(alive=False))
    dlg.present(win)
    compute()
    return dlg
