"""Page « Claude » : personnalité et préférences, mémoire locale, skills (et agents, commandes).

    brain_page(win, hub, cwd=None, on_use=None)

- Personnalité : ~/.claude/CLAUDE.md (consignes globales) et le CLAUDE.md du projet, style de
  réponse (outputStyle) et modèle par défaut lus dans ~/.claude/settings.json.
- Mémoire : ~/.claude/projects/<cwd encodé>/memory/*.md (frontmatter name/description/metadata.type)
  et leur index MEMORY.md.
- Skills : ~/.claude/skills, skills du compte (skills/synced), plugins, projet ; agents et commandes.

Toute écriture fait d'abord une copie .bak. settings.json n'est modifié que pour la clé choisie.
Les chemins dérivent de CLAUDE_DIR (surchargeable pour les tests).
"""
import datetime
import json
import os
import re
import shutil
import threading
import time

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from .backend import CACHE_DIR, HOME, encode_cwd, short
from .widgets import clear, icon, lbl

try:
    import yaml as _yaml
except Exception:  # PyYAML absent : on se débrouille avec le petit lecteur ci-dessous
    _yaml = None

CLAUDE_DIR = os.path.join(HOME, '.claude')
TRASH_DIR = os.path.join(CACHE_DIR, 'corbeille')   # les mémoires supprimées y sont gardées

MEM_TYPES = [
    ('user', 'Toi', 'Qui tu es, tes goûts, ta façon de travailler'),
    ('feedback', 'Retours', 'Ce que tu as demandé ou corrigé'),
    ('project', 'Projet', 'État, décisions et contexte des projets'),
    ('reference', 'Références', 'Liens, ressources, endroits où chercher'),
]
MEM_LABEL = {k: v for k, v, _d in MEM_TYPES}

CSS = """
.br-editor, .br-editor text { font-family: monospace; font-size: 0.95em; }
.br-editor { padding: 10px 12px; }
.br-editor-frame { border-radius: 10px; border: 1px solid alpha(currentColor, 0.12); background: @view_bg_color; }
.br-status { font-size: 0.85em; opacity: 0.65; }
.br-status.dirty { color: #f0883e; opacity: 1; }
.br-tag { font-size: 0.78em; border-radius: 5px; padding: 1px 7px; background: alpha(currentColor, 0.08); }
.br-tag.user { background: alpha(#1f9cc4, 0.18); }
.br-tag.feedback { background: alpha(#81C995, 0.22); }
.br-tag.project { background: alpha(#FBC02D, 0.22); }
.br-tag.reference { background: alpha(#c792ea, 0.22); }
.br-tag.skill { background: alpha(#1f9cc4, 0.18); }
.br-tag.agent { background: alpha(#c792ea, 0.22); }
.br-tag.command { background: alpha(#81C995, 0.22); }
.br-head { font-weight: 700; }
.br-path { font-size: 0.82em; opacity: 0.55; }
.br-switch > button { padding: 2px 12px; }
"""


# ================================================================ chemins

def _p(*parts):
    return os.path.join(CLAUDE_DIR, *parts)


def global_md():
    return _p('CLAUDE.md')


def settings_path():
    return _p('settings.json')


def project_md(cwd):
    if not cwd:
        return None
    for c in (os.path.join(cwd, 'CLAUDE.md'), os.path.join(cwd, '.claude', 'CLAUDE.md')):
        if os.path.isfile(c):
            return c
    return os.path.join(cwd, 'CLAUDE.md')


def tilde(p):
    return '~' + p[len(HOME):] if p and p.startswith(HOME + '/') else p


# ================================================================ fichiers

def read_text(path, limit=4_000_000):
    try:
        with open(path, 'rb') as f:
            return f.read(limit).decode('utf-8', 'replace')
    except OSError:
        return None


def write_text(path, text):
    """Écrit avec une copie .bak de l'ancienne version, de façon atomique. Lève OSError en cas d'échec."""
    real = os.path.realpath(path)
    d = os.path.dirname(real)
    os.makedirs(d, exist_ok=True)
    if os.path.isfile(real):
        shutil.copy2(real, real + '.bak')
    tmp = f'{real}.tmp-desk'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    try:
        st = os.stat(real)
        os.chmod(tmp, st.st_mode & 0o7777)
    except OSError:
        pass
    os.replace(tmp, real)


def split_frontmatter(text):
    """→ (dict, corps). Lit le YAML s'il est valide, sinon un petit lecteur tolérant (« clé: valeur »)."""
    if not text or not text.startswith('---'):
        return {}, text or ''
    m = re.match(r'^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)', text, re.S)
    if not m:
        return {}, text
    raw, body = m.group(1), text[m.end():]
    if _yaml is not None:
        try:
            d = _yaml.safe_load(raw)
            if isinstance(d, dict):
                return d, body
        except Exception:
            pass
    return _loose_yaml(raw), body


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        try:
            return json.loads(v)
        except Exception:
            return v[1:-1]
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def _loose_yaml(raw):
    out = {}
    cur_map = None
    block_key, block_lines, block_target = None, [], None
    lines = raw.splitlines()

    def flush():
        nonlocal block_key, block_lines
        if block_key is not None:
            block_target[block_key] = ' '.join(x.strip() for x in block_lines if x.strip())
        block_key, block_lines = None, []
    for line in lines:
        if block_key is not None:
            if line.startswith(' ') or not line.strip():
                block_lines.append(line)
                continue
            flush()
        m = re.match(r'^(\s*)([A-Za-z0-9_.-]+)\s*:\s*(.*)$', line)
        if not m:
            continue
        ind, k, v = len(m.group(1)), m.group(2), m.group(3)
        target = out if ind == 0 else (cur_map if cur_map is not None else out)
        if ind == 0:
            cur_map = None
        if v.strip() in ('', '|', '>', '|-', '>-', '|+', '>+'):
            if v.strip() == '' and ind == 0:
                cur_map = {}
                out[k] = cur_map
            else:
                block_key, block_lines, block_target = k, [], target
            continue
        target[k] = _unquote(v)
    flush()
    return out


def _desc(fm, body=''):
    d = fm.get('description') if isinstance(fm, dict) else None
    if isinstance(d, str) and d.strip():
        return re.sub(r'\s+', ' ', d).strip()
    for line in (body or '').splitlines():
        s = line.strip().lstrip('#').strip()
        if s:
            return s
    return ''


# ================================================================ settings.json (une seule clé)

def read_settings():
    t = read_text(settings_path())
    if t is None:
        return {}
    try:
        d = json.loads(t)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def set_setting(key, value):
    """Modifie UNE clé de premier niveau de settings.json (value None = retirer la clé).
    Édition textuelle minimale (le reste du fichier reste identique à l'octet près), vérifiée en relisant :
    si une autre clé changerait, on n'écrit rien. Lève ValueError/OSError avec un message clair."""
    path = settings_path()
    raw = read_text(path)
    if raw is None:
        raw = ''
    try:
        old = json.loads(raw) if raw.strip() else {}
    except Exception:
        raise ValueError('settings.json n’est pas un JSON valide : il n’a pas été modifié')
    if not isinstance(old, dict):
        raise ValueError('settings.json a une forme inattendue : il n’a pas été modifié')
    want = dict(old)
    if value is None:
        want.pop(key, None)
    else:
        want[key] = value
    if want == old:
        return
    new = None
    kq = re.escape(json.dumps(key))
    pat = re.compile(r'^  ' + kq + r'\s*:\s*("(?:[^"\\]|\\.)*"|null|true|false|-?\d+(?:\.\d+)?)(\s*,?)[ \t]*$', re.M)
    m = pat.search(raw)
    if value is not None and m:
        new = raw[:m.start(1)] + json.dumps(value, ensure_ascii=False) + raw[m.end(1):]
    elif value is not None and key not in old:
        b = re.match(r'^\s*\{[ \t]*\r?\n', raw)
        if b and old:
            new = raw[:b.end()] + f'  {json.dumps(key)}: {json.dumps(value, ensure_ascii=False)},\n' + raw[b.end():]
    elif value is None and m:
        line_start = raw.rfind('\n', 0, m.start()) + 1
        line_end = raw.find('\n', m.end())
        line_end = len(raw) if line_end < 0 else line_end + 1
        cand = raw[:line_start] + raw[line_end:]
        new = re.sub(r',(\s*)\}\s*$', r'\1}\n', cand) if not m.group(2).strip() else cand
    ok = False
    if new is not None:
        try:
            ok = json.loads(new) == want
        except Exception:
            ok = False
    if not ok:
        new = json.dumps(want, indent=2, ensure_ascii=False) + '\n'
        if json.loads(new) != want:
            raise ValueError('modification impossible sans risque')
    write_text(path, new)


# ================================================================ mémoire

def _project_cwd(pdir):
    """Retrouve le dossier réel d'un projet en lisant le début d'un transcript."""
    try:
        names = sorted((n for n in os.listdir(pdir) if n.endswith('.jsonl')),
                       key=lambda n: -os.path.getmtime(os.path.join(pdir, n)))
    except OSError:
        names = []
    for n in names[:3]:
        try:
            with open(os.path.join(pdir, n), 'rb') as f:
                head = f.read(256 * 1024).decode('utf-8', 'replace')
        except OSError:
            continue
        m = re.search(r'"cwd":"((?:[^"\\]|\\.)*)"', head)
        if m:
            try:
                return json.loads(f'"{m.group(1)}"')
            except Exception:
                return m.group(1)
    return ''


def _index_titles(memdir):
    """MEMORY.md → {fichier: titre}."""
    t = read_text(os.path.join(memdir, 'MEMORY.md')) or ''
    out = {}
    for m in re.finditer(r'\[([^\]]+)\]\(([^)\s]+\.md)\)', t):
        out[os.path.basename(m.group(2))] = m.group(1)
    return out


def list_memories():
    """[{proj, project, cwd, dir, files: [{path, file, name, title, desc, type, text}]}] — lecture disque : à appeler dans un thread."""
    root = _p('projects')
    out = []
    try:
        projs = sorted(os.listdir(root), key=lambda n: (os.path.islink(os.path.join(root, n)), n))
    except OSError:
        return out
    seen = set()
    for proj in projs:
        md = os.path.join(root, proj, 'memory')
        if not os.path.isdir(md):
            continue
        rp = os.path.realpath(md)
        if rp in seen:
            continue
        seen.add(rp)
        titles = _index_titles(md)
        files = []
        try:
            names = sorted(os.listdir(md))
        except OSError:
            continue
        for n in names:
            if not n.endswith('.md') or n == 'MEMORY.md':
                continue
            path = os.path.join(md, n)
            text = read_text(path, 400_000)
            if text is None:
                continue
            fm, body = split_frontmatter(text)
            meta = fm.get('metadata') if isinstance(fm.get('metadata'), dict) else {}
            typ = str(meta.get('type') or fm.get('type') or '').strip().lower()
            files.append({'path': path, 'file': n, 'name': str(fm.get('name') or n[:-3]),
                          'title': titles.get(n) or str(fm.get('name') or n[:-3]),
                          'desc': _desc(fm, body), 'type': typ, 'text': text})
        cwd = _project_cwd(os.path.join(root, proj))
        out.append({'proj': proj, 'cwd': cwd, 'dir': md, 'files': files,
                    'project': _proj_name(cwd, proj)})
    return out


def _proj_name(cwd, proj):
    if cwd == HOME:
        return 'Dossier personnel'
    if cwd:
        return os.path.basename(cwd.rstrip('/')) or cwd
    return proj.rsplit('-', 1)[-1] or proj


def slugify(s):
    import unicodedata
    s = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode()
    s = re.sub(r'[^a-zA-Z0-9]+', '-', s).strip('-').lower()
    return s[:60] or 'memoire'


def create_memory(memdir, title, desc, typ, content):
    """Crée une mémoire (frontmatter comme Claude Code) et l'ajoute à MEMORY.md. → chemin du fichier."""
    os.makedirs(memdir, exist_ok=True)
    slug = slugify(title)
    path = os.path.join(memdir, slug + '.md')
    i = 2
    while os.path.exists(path):
        path = os.path.join(memdir, f'{slug}-{i}.md')
        i += 1
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + \
        f'{datetime.datetime.now().microsecond // 1000:03d}Z'
    desc1 = re.sub(r'\s+', ' ', desc or title).strip()
    text = (f'---\nname: {os.path.basename(path)[:-3]}\n'
            f'description: {json.dumps(desc1, ensure_ascii=False)}\n'
            f'metadata: \n  node_type: memory\n  type: {typ}\n  modified: {now}\n---\n\n'
            f'{(content or "").strip()}\n')
    write_text(path, text)
    idx = os.path.join(memdir, 'MEMORY.md')
    cur = read_text(idx) or ''
    line = f'- [{title.strip()}]({os.path.basename(path)}) — {short(desc1, 150)}\n'
    if cur and not cur.endswith('\n'):
        cur += '\n'
    write_text(idx, cur + line)
    return path


def delete_memory(path):
    """Déplace la mémoire dans la corbeille de Claude Desk et retire sa ligne de MEMORY.md."""
    memdir = os.path.dirname(path)
    n = os.path.basename(path)
    os.makedirs(TRASH_DIR, exist_ok=True)
    dest = os.path.join(TRASH_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{os.path.basename(os.path.dirname(memdir))}-{n}")
    shutil.move(path, dest)
    idx = os.path.join(memdir, 'MEMORY.md')
    cur = read_text(idx)
    if cur is not None:
        lines = cur.splitlines(keepends=True)
        keep = [ln for ln in lines if f']({n})' not in ln]
        if len(keep) != len(lines):
            write_text(idx, ''.join(keep))
    return dest


# ================================================================ skills, agents, commandes

def _plugin_name(root):
    t = read_text(os.path.join(root, '.claude-plugin', 'plugin.json'))
    if t:
        try:
            n = json.loads(t).get('name')
            if n:
                return str(n)
        except Exception:
            pass
    return re.sub(r'~g\d+$', '', os.path.basename(root.rstrip('/')))


def _plugin_roots():
    """Dossiers des plugins installés : synchronisés depuis le compte, cache classique, et activés dans settings."""
    roots = []
    synced = _p('plugins', 'synced')
    for bucket in _ls(synced):
        b = os.path.join(synced, bucket)
        for d in _ls(b):
            r = os.path.join(b, d)
            if os.path.isdir(r) and not d.startswith('.'):
                roots.append(r)
    cache = _p('plugins', 'cache')
    for market in _ls(cache):
        for plug in _ls(os.path.join(cache, market)):
            pd = os.path.join(cache, market, plug)
            vers = [v for v in _ls(pd) if os.path.isdir(os.path.join(pd, v))]
            if os.path.isdir(os.path.join(pd, 'skills')) or os.path.isdir(os.path.join(pd, '.claude-plugin')):
                roots.append(pd)
            elif vers:
                vers.sort(key=lambda v: os.path.getmtime(os.path.join(pd, v)))
                roots.append(os.path.join(pd, vers[-1]))
    enabled = read_settings().get('enabledPlugins') or {}
    if isinstance(enabled, dict):
        for spec, on in enabled.items():
            if not on or '@' not in str(spec):
                continue
            name, market = str(spec).split('@', 1)
            for sub in ('plugins', 'external_plugins'):
                r = _p('plugins', 'marketplaces', market, sub, name)
                if os.path.isdir(r):
                    roots.append(r)
                    break
    return roots


def _ls(d):
    try:
        return sorted(os.listdir(d))
    except OSError:
        return []


def _skill_item(path, source, group, invoke_prefix='', editable=True):
    text = read_text(path, 200_000)
    if text is None:
        return None
    fm, body = split_frontmatter(text)
    name = str(fm.get('name') or os.path.basename(os.path.dirname(path)))
    return {'kind': 'skill', 'name': name, 'desc': _desc(fm, body), 'path': path, 'source': source, 'group': group,
            'invoke': invoke_prefix + name, 'editable': editable}


def _md_items(d, kind, source, group, prefix='', editable=True, recursive=False):
    out = []
    if not os.path.isdir(d):
        return out
    for dp, dn, fn in os.walk(d):
        dn[:] = [x for x in dn if not x.startswith('.')] if recursive else []
        for n in sorted(fn):
            if not n.endswith('.md'):
                continue
            path = os.path.join(dp, n)
            text = read_text(path, 200_000)
            if text is None:
                continue
            fm, body = split_frontmatter(text)
            rel = os.path.relpath(path, d)[:-3].replace(os.sep, ':')
            name = str(fm.get('name') or rel) if kind == 'agent' else rel
            out.append({'kind': kind, 'name': name, 'desc': _desc(fm, body), 'path': path, 'source': source,
                        'group': group, 'invoke': prefix + name, 'editable': editable,
                        'model': str(fm.get('model') or '') if kind == 'agent' else ''})
    return out


def list_skills(cwd=None, known_commands=None):
    """Tous les skills, agents et commandes installés (lecture disque : à appeler dans un thread)."""
    items = []
    # -- les tiens
    sk = _p('skills')
    for d in _ls(sk):
        f = os.path.join(sk, d, 'SKILL.md')
        if os.path.isfile(f):
            it = _skill_item(f, 'Personnel', 'mine')
            if it:
                items.append(it)
    # -- skills du compte claude.ai (synchronisés)
    syn = os.path.join(sk, 'synced')
    for bucket in _ls(syn):
        for d in _ls(os.path.join(syn, bucket)):
            f = os.path.join(syn, bucket, d, 'SKILL.md')
            if os.path.isfile(f):
                it = _skill_item(f, 'Compte claude.ai', 'account', editable=False)
                if it:
                    items.append(it)
    # -- plugins (un même plugin peut exister en plusieurs versions « ~gN » : on garde la plus récente)
    best = {}
    for root in _plugin_roots():
        pname = _plugin_name(root)
        sdir = os.path.join(root, 'skills')
        for d in _ls(sdir):
            f = os.path.join(sdir, d, 'SKILL.md')
            if not os.path.isfile(f):
                continue
            it = _skill_item(f, f'Plugin {pname}', 'plugin', pname + ':', editable=False)
            if not it:
                continue
            key = ('skill', pname, it['name'])
            mt = os.path.getmtime(f)
            if key not in best or mt > best[key][0]:
                best[key] = (mt, it)
        for kind, sub in (('agent', 'agents'), ('command', 'commands')):
            for it in _md_items(os.path.join(root, sub), kind, f'Plugin {pname}', 'plugin', pname + ':', editable=False):
                key = (kind, pname, it['name'])
                mt = os.path.getmtime(it['path'])
                if key not in best or mt > best[key][0]:
                    best[key] = (mt, it)
    items += [it for _mt, it in best.values()]
    # -- projet
    if cwd:
        psk = os.path.join(cwd, '.claude', 'skills')
        for d in _ls(psk):
            f = os.path.join(psk, d, 'SKILL.md')
            if os.path.isfile(f):
                it = _skill_item(f, 'Projet', 'project')
                if it:
                    items.append(it)
        items += _md_items(os.path.join(cwd, '.claude', 'agents'), 'agent', 'Projet', 'project')
        items += _md_items(os.path.join(cwd, '.claude', 'commands'), 'command', 'Projet', 'project', recursive=True)
    # -- agents et commandes personnels
    items += _md_items(_p('agents'), 'agent', 'Personnel', 'mine')
    items += _md_items(_p('commands'), 'command', 'Personnel', 'mine', recursive=True)
    # nom réellement reconnu par Claude Code (d'après la liste qu'il a envoyée, si on l'a)
    if known_commands:
        known = set(known_commands)
        for it in items:
            if it['kind'] == 'agent' or it['invoke'] in known:
                continue
            for cand in (it['name'], it['invoke'].split(':')[-1]):
                if cand in known:
                    it['invoke'] = cand
                    break
    items.sort(key=lambda it: (it['kind'] != 'skill', it['group'], it['name'].lower()))
    return items


SKILL_TEMPLATE = """---
name: {name}
description: {desc}
---

# {title}

Explique ici à Claude ce que fait ce skill, quand l'utiliser et comment s'y prendre.

## Étapes

1. …
2. …

## À éviter

- …
"""


def create_skill(name, desc):
    name = slugify(name)
    d = _p('skills', name)
    path = os.path.join(d, 'SKILL.md')
    if os.path.exists(path):
        raise ValueError(f'un skill « {name} » existe déjà')
    desc = re.sub(r'\s+', ' ', desc or '').strip() or f'Décris en une phrase quand utiliser {name}.'
    write_text(path, SKILL_TEMPLATE.format(name=name, desc=json.dumps(desc, ensure_ascii=False),
                                           title=name.replace('-', ' ').capitalize()))
    return path


# ================================================================ interface : éditeur

def _bg(fn, cb):
    """Lance fn() dans un thread, puis cb(résultat, erreur) dans la boucle GTK."""
    def work():
        try:
            r, e = fn(), None
        except Exception as ex:
            r, e = None, ex
        GLib.idle_add(lambda: (cb(r, e), False)[1])
    threading.Thread(target=work, daemon=True).start()


class Editor(Gtk.Box):
    """Éditeur Markdown en monospace : Ctrl+S ou bouton Enregistrer, copie .bak avant d'écrire."""

    def __init__(self, path, readonly=False, on_saved=None, toast=None, placeholder=''):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, vexpand=True)
        self.path = path
        self.readonly = readonly
        self.on_saved = on_saved
        self.toast = toast or (lambda _t: None)
        self.loaded = ''
        self.buf = Gtk.TextBuffer()
        self.view = Gtk.TextView(buffer=self.buf, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                 editable=not readonly, vexpand=True, top_margin=10, bottom_margin=10,
                                 left_margin=12, right_margin=12)
        self.view.add_css_class('br-editor')
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.view)
        sw.add_css_class('br-editor-frame')
        self.append(sw)
        foot = Gtk.Box(spacing=8)
        self.status = lbl('', 'br-status', ellipsize=True)
        self.status.set_hexpand(True)
        foot.append(self.status)
        self.save_btn = Gtk.Button(label='Enregistrer', tooltip_text='Enregistrer (Ctrl+S)')
        self.save_btn.add_css_class('suggested-action')
        self.save_btn.connect('clicked', lambda _b: self.save())
        if not readonly:
            foot.append(self.save_btn)
        self.append(foot)
        self.placeholder = placeholder
        sc = Gtk.ShortcutController(scope=Gtk.ShortcutScope.LOCAL)
        sc.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string('<Control>s'),
                                     action=Gtk.CallbackAction.new(lambda *_a: (self.save(), True)[1])))
        self.view.add_controller(sc)
        self.buf.connect('changed', lambda _b: self._update())
        self.load(path)

    def load(self, path):
        self.path = path
        t = read_text(path) if path else None
        self.exists = t is not None
        self.loaded = t or ''
        self.buf.set_text(self.loaded)
        self._update()

    def text(self):
        return self.buf.get_text(self.buf.get_start_iter(), self.buf.get_end_iter(), False)

    def dirty(self):
        return not self.readonly and self.text() != self.loaded

    def _update(self):
        if self.readonly:
            self.status.set_text(f'Lecture seule · {tilde(self.path)}')
            return
        d = self.dirty()
        self.save_btn.set_sensitive(d)
        if d:
            self.status.set_text('Modifications non enregistrées')
            self.status.add_css_class('dirty')
        else:
            self.status.remove_css_class('dirty')
            where = tilde(self.path or '')
            self.status.set_text(where if self.exists else f'{self.placeholder or "Nouveau fichier"} · {where}')

    def save(self):
        if self.readonly or not self.path or not self.dirty():
            return True
        t = self.text()
        try:
            write_text(self.path, t)
        except OSError as e:
            self.toast(f'Enregistrement impossible : {e.strerror or e}')
            return False
        self.loaded = t
        self.exists = True
        self._update()
        self.toast('Enregistré (l’ancienne version est dans .bak)')
        if self.on_saved:
            self.on_saved(self.path)
        return True


def _confirm(parent, title, body, ok_label, cb, destructive=True):
    """Demande une confirmation (Adw.AlertDialog) ; cb() si oui."""
    d = Adw.AlertDialog(heading=title, body=body)
    d.add_response('cancel', 'Annuler')
    d.add_response('ok', ok_label)
    d.set_response_appearance('ok', Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    d.set_default_response('cancel')
    d.set_close_response('cancel')
    d.connect('response', lambda _d, r: cb() if r == 'ok' else None)
    d.present(parent)


def _tag(text, kind=''):
    t = lbl(text, 'br-tag', kind)
    t.set_valign(Gtk.Align.CENTER)
    return t


def _search_filter(entry, rows_getter, groups_getter=None, none_label=None):
    """Filtre des lignes (attribut search_text) selon la recherche ; cache les groupes vides."""
    def changed(_e):
        q = entry.get_text().strip().lower()
        words = q.split()
        shown = 0
        for r in rows_getter():
            ok = all(w in getattr(r, 'search_text', '') for w in words)
            r.set_visible(ok)
            shown += ok
        if groups_getter:
            for g, rows, exp in groups_getter():
                n = sum(1 for r in rows if r.get_visible())
                g.set_visible(n > 0)
                if exp is not None and words:
                    exp.set_expanded(n > 0)
        if none_label is not None:
            none_label.set_visible(shown == 0)
    entry.connect('search-changed', changed)
    return changed


# ================================================================ dialogue

def brain_page(win, hub, cwd=None, on_use=None):
    """Présente la page « Claude » (Adw.Dialog à onglets) sur win."""
    meta = getattr(hub, 'meta', None) or {}
    dlg = Adw.Dialog(title='Claude', content_width=920, content_height=740)
    toasts = Adw.ToastOverlay()
    nav = Adw.NavigationView()
    toasts.set_child(nav)
    dlg.set_child(toasts)

    def toast(text):
        t = Adw.Toast(title=text)
        t.set_timeout(3)
        toasts.add_toast(t)

    def use(text):
        dlg.close()
        if on_use:
            try:
                on_use(text)
            except Exception:
                pass

    stack = Adw.ViewStack()
    persona = _persona_page(dlg, hub, cwd, toast)
    stack.add_titled_with_icon(persona, 'persona', 'Personnalité', 'user-info-symbolic')
    mem = _memory_page(dlg, nav, cwd, toast)
    stack.add_titled_with_icon(mem, 'memory', 'Mémoire', 'emblem-documents-symbolic')
    skills = _skills_page(dlg, nav, meta, cwd, toast, use if on_use else None)
    stack.add_titled_with_icon(skills, 'skills', 'Skills', 'starred-symbolic')

    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar()
    hb.set_title_widget(Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE))
    tv.add_top_bar(hb)
    tv.set_content(stack)
    root = Adw.NavigationPage(title='Claude', tag='root', child=tv)
    nav.add(root)
    dlg.brain_stack = stack   # pour l'intégration et les tests
    dlg.brain_nav = nav

    def on_close_attempt(_d):
        eds = [getattr(nav.get_visible_page(), 'editor', None), getattr(persona, 'editor', None)]
        if any(e is not None and e.dirty() for e in eds):
            _confirm(dlg, 'Modifications non enregistrées', 'Fermer sans enregistrer ?', 'Fermer sans enregistrer',
                     lambda: dlg.force_close())
        else:
            dlg.force_close()
    dlg.set_can_close(False)
    dlg.connect('close-attempt', on_close_attempt)
    dlg.present(win)
    return dlg


def _open_editor(dlg, nav, title, path, toast, readonly=False, on_saved=None, on_delete=None, note=None):
    """Pousse une page d'édition dans la navigation. on_delete(page) ajoute un bouton Supprimer."""
    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar(show_back_button=False)
    back = Gtk.Button(icon_name='go-previous-symbolic', tooltip_text='Retour')
    hb.pack_start(back)
    tw = Adw.WindowTitle(title=title, subtitle=tilde(path))
    hb.set_title_widget(tw)
    tv.add_top_bar(hb)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12, margin_bottom=12, margin_start=16, margin_end=16)
    if note:
        n = lbl(note, 'dim-label', wrap=True)
        box.append(n)
    ed = Editor(path, readonly=readonly, on_saved=on_saved, toast=toast)
    box.append(ed)
    tv.set_content(box)
    page = Adw.NavigationPage(title=title, child=tv)
    page.editor = ed
    if on_delete:
        db = Gtk.Button(icon_name='user-trash-symbolic', tooltip_text='Supprimer')
        db.add_css_class('destructive-action')
        db.connect('clicked', lambda _b: on_delete(page))
        hb.pack_end(db)

    def go_back(_b=None):
        if ed.dirty():
            d = Adw.AlertDialog(heading='Enregistrer les modifications ?', body='Tu as modifié ce fichier.')
            d.add_response('cancel', 'Annuler')
            d.add_response('discard', 'Ignorer')
            d.add_response('save', 'Enregistrer')
            d.set_response_appearance('discard', Adw.ResponseAppearance.DESTRUCTIVE)
            d.set_response_appearance('save', Adw.ResponseAppearance.SUGGESTED)
            d.set_default_response('save')
            d.set_close_response('cancel')

            def resp(_d, r):
                if r == 'save' and ed.save():
                    nav.pop()
                elif r == 'discard':
                    ed.loaded = ed.text()   # on oublie les modifications
                    nav.pop()
            d.connect('response', resp)
            d.present(dlg)
        else:
            nav.pop()
    back.connect('clicked', go_back)
    sc = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
    sc.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string('<Alt>Left'),
                                 action=Gtk.CallbackAction.new(lambda *_a: (go_back(), True)[1])))
    page.add_controller(sc)
    page.set_can_pop(False)   # le retour passe par go_back (pour ne rien perdre)
    nav.push(page)
    GLib.idle_add(lambda: (ed.view.grab_focus(), False)[1])
    return page


# ---------------------------------------------------------------- Personnalité

def _persona_page(dlg, hub, cwd, toast):
    meta = getattr(hub, 'meta', None) or {}
    outer = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=14, margin_bottom=18, margin_start=18, margin_end=18)
    outer.set_child(box)
    settings = read_settings()

    # -- réglages
    g = Adw.PreferencesGroup(title='Réglages de Claude Code',
                             description='Lus dans ~/.claude/settings.json. Seule la clé choisie est modifiée ; une copie .bak est faite avant.')
    styles = [s for s in (meta.get('available_output_styles') or []) if isinstance(s, str)]
    cur_style = settings.get('outputStyle') or 'default'
    style_label = {'default': 'Par défaut'}
    if styles:
        if cur_style not in styles:
            styles.append(cur_style)
        row = Adw.ComboRow(title='Style de réponse', subtitle='La façon dont Claude formule ses réponses')
        row.set_model(Gtk.StringList.new([style_label.get(s, s) for s in styles]))
        row.set_selected(styles.index(cur_style))
        state = {'cur': cur_style}

        def on_style(r, _p):
            i = r.get_selected()
            if i < 0 or i >= len(styles):
                return
            v = styles[i]
            if v == state['cur']:
                return
            try:
                set_setting('outputStyle', v)
                state['cur'] = v
                toast(f'Style de réponse : {style_label.get(v, v)} (pour les prochaines conversations)')
            except (OSError, ValueError) as e:
                toast(f'Impossible de changer le style : {e}')
                r.set_selected(styles.index(state['cur']))
        row.connect('notify::selected', on_style)
    else:
        row = Adw.ActionRow(title='Style de réponse', subtitle=style_label.get(cur_style, cur_style))
        row.set_tooltip_text('La liste des styles apparaîtra après le premier lancement de Claude Code.')
    g.add(row)
    model = settings.get('model') or ''
    try:
        from .insights import model_name
        mlabel = model_name(model) if model else 'Par défaut'
    except Exception:
        mlabel = model or 'Par défaut'
    mrow = Adw.ActionRow(title='Modèle par défaut', subtitle=f'{mlabel}  ·  {model}' if model else mlabel)
    mrow.set_subtitle_selectable(True)
    g.add(mrow)
    if settings.get('effortLevel'):
        g.add(Adw.ActionRow(title='Effort de réflexion', subtitle=str(settings['effortLevel'])))
    box.append(g)

    # -- consignes (CLAUDE.md)
    head = Gtk.Box(spacing=10)
    col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
    col.append(lbl('Tes consignes', 'title-4'))
    desc = lbl('', 'dim-label', wrap=True)
    col.append(desc)
    head.append(col)
    files = [('global', 'Toutes les conversations', global_md(),
              'Ce que Claude lit au début de chaque conversation : qui tu es, ta façon de travailler, tes règles.')]
    pmd = project_md(cwd) if cwd else None
    if pmd:
        files.append(('project', 'Ce projet', pmd, f'Consignes propres au projet « {os.path.basename(cwd.rstrip("/")) or cwd} ».'))
    ed = Editor(files[0][2], toast=toast, placeholder='Pas encore de consignes : écris-les ici')
    ed.set_size_request(-1, 380)
    desc.set_text(files[0][3])
    if len(files) > 1:
        sw = Gtk.Box(css_classes=['linked', 'br-switch'], valign=Gtk.Align.CENTER)
        first = None
        for key, label, path, d in files:
            b = Gtk.ToggleButton(label=label)
            if first is None:
                first = b
                b.set_active(True)
            else:
                b.set_group(first)

            def on_t(btn, path=path, d=d):
                if not btn.get_active() or ed.path == path:
                    return
                if ed.dirty() and not ed.save():
                    return
                ed.load(path)
                desc.set_text(d)
            b.connect('toggled', on_t)
            sw.append(b)
        head.append(sw)
    box.append(head)
    box.append(ed)
    outer.editor = ed
    return outer


# ---------------------------------------------------------------- Mémoire

def _memory_page(dlg, nav, cwd, toast):
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    top = Gtk.Box(spacing=8, margin_top=10, margin_bottom=4, margin_start=18, margin_end=18)
    search = Gtk.SearchEntry(placeholder_text='Chercher dans toutes les mémoires (titre, description, contenu)', hexpand=True)
    top.append(search)
    new_btn = Gtk.Button(label='Nouvelle mémoire', css_classes=['suggested-action'])
    top.append(new_btn)
    outer.append(top)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=8, margin_bottom=18, margin_start=18, margin_end=18)
    sw.set_child(box)
    outer.append(sw)
    state = {'data': [], 'rows': [], 'groups': []}
    none = lbl('Aucune mémoire ne correspond.', 'dim-label', xalign=0.5)
    _search_filter(search, lambda: state['rows'], lambda: state['groups'], none)

    def loading():
        clear(box)
        r = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER, margin_top=40)
        r.append(Gtk.Image.new_from_icon_name("content-loading-symbolic"))  # pas de roue active cachée (CPU)
        r.append(lbl('Lecture des mémoires…', 'dim-label'))
        box.append(r)

    def refresh():
        loading()
        _bg(list_memories, show)

    def show(data, err):
        clear(box)
        state['rows'], state['groups'] = [], []
        if err is not None:
            box.append(Adw.StatusPage(icon_name='dialog-warning-symbolic', title='Mémoire illisible',
                                      description=f'Impossible de lire les mémoires ({type(err).__name__}).'))
            return
        data = [p for p in (data or []) if p['files']]
        state['data'] = data
        total = sum(len(p['files']) for p in data)
        if not total:
            box.append(Adw.StatusPage(icon_name='emblem-documents-symbolic', title='Pas encore de mémoire',
                                      description='Claude retient ici ce qu’il apprend sur toi et tes projets. '
                                                  'Tu peux aussi créer une mémoire toi-même.'))
            return
        intro = lbl(f'{total} mémoires dans {len(data)} projets. Claude les relit au début des conversations du projet concerné.',
                    'dim-label', wrap=True)
        box.append(intro)
        here = encode_cwd(cwd) if cwd else None
        data.sort(key=lambda p: (p['proj'] != here and p['cwd'] != cwd, -len(p['files']), p['project'].lower()))
        for p in data:
            g = Adw.PreferencesGroup(title=p['project'] + ('  ·  ce projet' if (p['cwd'] == cwd and cwd) else ''),
                                     description=tilde(p['cwd']) if p['cwd'] else p['proj'])
            g_rows = []
            by = {}
            for f in p['files']:
                by.setdefault(f['type'] if f['type'] in MEM_LABEL else 'other', []).append(f)
            order = [k for k, _l, _d in MEM_TYPES] + ['other']
            for k in order:
                fs = by.get(k)
                if not fs:
                    continue
                exp = Adw.ExpanderRow(title=f"{MEM_LABEL.get(k, 'Autres')}  ·  {len(fs)}",
                                      subtitle=next((d for kk, _l, d in MEM_TYPES if kk == k), ''))
                exp.set_expanded(len(p['files']) <= 6)
                exp_rows = []
                for f in sorted(fs, key=lambda f: f['title'].lower()):
                    r = Adw.ActionRow(use_markup=False, activatable=True)
                    r.set_title(f['title'])
                    r.set_subtitle(short(f['desc'], 180))
                    r.set_use_markup(False)
                    r.set_title_lines(1)
                    r.set_subtitle_lines(2)
                    r.set_tooltip_text(f['file'])
                    r.add_suffix(_tag(MEM_LABEL.get(f['type'], f['type'] or '?'), f['type']))
                    r.add_suffix(icon('go-next-symbolic', 'dim-label'))
                    r.search_text = ' '.join([f['title'], f['desc'], f['text'], f['type'], MEM_LABEL.get(f['type'], ''),
                                              p['project']]).lower()
                    r.connect('activated', lambda _r, f=f: open_mem(f))
                    exp.add_row(r)
                    exp_rows.append(r)
                    state['rows'].append(r)
                g.add(exp)
                state['groups'].append((exp, exp_rows, exp))
                g_rows += exp_rows
            box.append(g)
            state['groups'].append((g, g_rows, None))
        none.set_visible(False)
        box.append(none)
        if search.get_text():
            search.emit('search-changed')

    def open_mem(f):
        def on_delete(page):
            def really():
                try:
                    dest = delete_memory(f['path'])
                except OSError as e:
                    toast(f'Suppression impossible : {e.strerror or e}')
                    return
                page.editor.loaded = page.editor.text()
                page.set_can_pop(True)
                nav.pop()
                toast(f'Mémoire supprimée (copie gardée dans {tilde(os.path.dirname(dest))})')
                refresh()
            _confirm(dlg, 'Supprimer cette mémoire ?', f'« {f["title"]} » sera retirée de la mémoire de Claude et de MEMORY.md.',
                     'Supprimer', really)
        _open_editor(dlg, nav, f['title'], f['path'], toast, on_saved=lambda _p: refresh(), on_delete=on_delete)

    def new_memory(_b):
        projects = []
        if cwd:
            projects.append((os.path.basename(cwd.rstrip('/')) or cwd, os.path.join(CLAUDE_DIR, 'projects', encode_cwd(cwd), 'memory')))
        for p in state['data']:
            if not any(os.path.realpath(d) == os.path.realpath(p['dir']) for _n, d in projects):
                projects.append((p['project'], p['dir']))
        if not projects:
            projects.append(('Dossier personnel', os.path.join(CLAUDE_DIR, 'projects', encode_cwd(HOME), 'memory')))
        _new_memory_dialog(dlg, projects, toast, lambda path: (refresh(), None))
    new_btn.connect('clicked', new_memory)
    refresh()
    outer.refresh = refresh
    return outer


def _new_memory_dialog(parent, projects, toast, done):
    d = Adw.Dialog(title='Nouvelle mémoire', content_width=560, content_height=600)
    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
    cancel = Gtk.Button(label='Annuler')
    cancel.connect('clicked', lambda _b: d.close())
    hb.pack_start(cancel)
    ok = Gtk.Button(label='Créer', css_classes=['suggested-action'], sensitive=False)
    hb.pack_end(ok)
    tv.add_top_bar(hb)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)
    g = Adw.PreferencesGroup()
    prow = Adw.ComboRow(title='Projet')
    prow.set_model(Gtk.StringList.new([n for n, _d in projects]))
    g.add(prow)
    trow = Adw.ComboRow(title='Type')
    trow.set_model(Gtk.StringList.new([f'{l} — {ds}' for _k, l, ds in MEM_TYPES]))
    trow.set_selected(1)
    g.add(trow)
    title = Adw.EntryRow(title='Titre (court)')
    g.add(title)
    desc = Adw.EntryRow(title='Description (une phrase)')
    g.add(desc)
    box.append(g)
    box.append(lbl('Contenu', 'heading'))
    buf = Gtk.TextBuffer()
    tvw = Gtk.TextView(buffer=buf, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR, vexpand=True,
                       top_margin=8, bottom_margin=8, left_margin=10, right_margin=10)
    tvw.add_css_class('br-editor')
    sw = Gtk.ScrolledWindow(vexpand=True, css_classes=['br-editor-frame'], min_content_height=160)
    sw.set_child(tvw)
    box.append(sw)
    box.append(lbl('Astuce : écris la règle, puis « Pourquoi : … » et « Comment l’appliquer : … », comme Claude le fait.',
                   'dim-label', 'caption', wrap=True))
    tv.set_content(box)
    d.set_child(tv)

    def valid(*_a):
        ok.set_sensitive(bool(title.get_text().strip()))
    title.connect('changed', valid)

    def create(_b):
        i = prow.get_selected()
        memdir = projects[i][1] if 0 <= i < len(projects) else projects[0][1]
        typ = MEM_TYPES[max(0, trow.get_selected())][0]
        content = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        try:
            path = create_memory(memdir, title.get_text(), desc.get_text(), typ, content)
        except OSError as e:
            toast(f'Création impossible : {e.strerror or e}')
            return
        d.close()
        toast('Mémoire créée et ajoutée à MEMORY.md')
        done(path)
    ok.connect('clicked', create)
    d.present(parent)
    return d


# ---------------------------------------------------------------- Skills

GROUPS = [('mine', 'Tes skills'), ('project', 'Ce projet'), ('account', 'Skills de ton compte claude.ai'), ('plugin', 'Plugins')]
KIND_LABEL = {'skill': 'Skill', 'agent': 'Agent', 'command': 'Commande'}


def _skills_page(dlg, nav, meta, cwd, toast, use):
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    top = Gtk.Box(spacing=8, margin_top=10, margin_bottom=4, margin_start=18, margin_end=18)
    search = Gtk.SearchEntry(placeholder_text='Rechercher un skill, un agent ou une commande', hexpand=True)
    top.append(search)
    new_btn = Gtk.Button(label='Nouveau skill', css_classes=['suggested-action'])
    top.append(new_btn)
    outer.append(top)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=8, margin_bottom=18, margin_start=18, margin_end=18)
    sw.set_child(box)
    outer.append(sw)
    state = {'rows': [], 'groups': []}
    none = lbl('Aucun résultat.', 'dim-label', xalign=0.5)
    _search_filter(search, lambda: state['rows'], lambda: state['groups'], none)
    known = [c.get('name') for c in (meta.get('commands') or []) if isinstance(c, dict) and c.get('name')]

    def refresh():
        clear(box)
        r = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER, margin_top=40)
        r.append(Gtk.Image.new_from_icon_name("content-loading-symbolic"))  # pas de roue active cachée (CPU)
        r.append(lbl('Recherche des skills installés…', 'dim-label'))
        box.append(r)
        _bg(lambda: list_skills(cwd, known), show)

    def show(items, err):
        clear(box)
        state['rows'], state['groups'] = [], []
        if err is not None:
            box.append(Adw.StatusPage(icon_name='dialog-warning-symbolic', title='Liste indisponible',
                                      description=f'Impossible de lire les skills ({type(err).__name__}).'))
            return
        items = items or []
        if not items:
            box.append(Adw.StatusPage(icon_name='starred-symbolic', title='Aucun skill',
                                      description='Crée ton premier skill avec « Nouveau skill », ou installe des plugins.'))
            return
        sections = []
        for gk, gt in GROUPS:
            its = [i for i in items if i['kind'] == 'skill' and i['group'] == gk]
            if its:
                sections.append((gt, its))
        ag = [i for i in items if i['kind'] == 'agent']
        if ag:
            sections.append(('Agents personnalisés', ag))
        cm = [i for i in items if i['kind'] == 'command']
        if cm:
            sections.append(('Commandes personnalisées', cm))
        for gt, its in sections:
            g = Adw.PreferencesGroup(title=f'{gt}  ·  {len(its)}')
            rows = []
            for it in its:
                r = _skill_row(it, use, lambda it=it: view(it))
                g.add(r)
                rows.append(r)
                state['rows'].append(r)
            box.append(g)
            state['groups'].append((g, rows, None))
        none.set_visible(False)
        box.append(none)
        if search.get_text():
            search.emit('search-changed')

    def view(it):
        note = None
        if not it['editable']:
            note = ('Ce skill est géré par un plugin ou par ton compte claude.ai : il est affiché en lecture seule, '
                    'car tes modifications seraient écrasées à la prochaine synchronisation.')
        _open_editor(dlg, nav, it['name'], it['path'], toast, readonly=not it['editable'], note=note,
                     on_saved=lambda _p: refresh())

    def new_skill(_b):
        _new_skill_dialog(dlg, toast, lambda path, name: (refresh(), _open_editor(dlg, nav, name, path, toast,
                                                                                 on_saved=lambda _p: refresh())))
    new_btn.connect('clicked', new_skill)
    refresh()
    outer.refresh = refresh
    return outer


def _skill_row(it, use, on_view):
    r = Adw.ActionRow(use_markup=False)
    r.set_title(it['name'])
    r.set_subtitle(short(it['desc'], 200))
    r.set_use_markup(False)
    r.set_subtitle_lines(2)
    if it['desc']:
        r.set_tooltip_text(short(it['desc'], 600))
    r.add_suffix(_tag(it['source'] if it['kind'] == 'skill' else f"{KIND_LABEL[it['kind']]} · {it['source']}", it['kind']))
    vb = Gtk.Button(label='Voir', valign=Gtk.Align.CENTER, tooltip_text=tilde(it['path']))
    vb.add_css_class('flat')
    vb.connect('clicked', lambda _b: on_view())
    r.add_suffix(vb)
    if use:
        if it['kind'] == 'agent':
            text = f'Utilise l’agent « {it["name"]} » pour : '
        else:
            text = '/' + it['invoke'] + ' '
        ub = Gtk.Button(label='Utiliser', valign=Gtk.Align.CENTER, tooltip_text=text.strip())
        ub.connect('clicked', lambda _b: use(text))
        r.add_suffix(ub)
    r.search_text = ' '.join([it['name'], it['invoke'], it['desc'], it['source'], KIND_LABEL[it['kind']]]).lower()
    return r


def _new_skill_dialog(parent, toast, done):
    d = Adw.Dialog(title='Nouveau skill', content_width=520, content_height=340)
    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
    cancel = Gtk.Button(label='Annuler')
    cancel.connect('clicked', lambda _b: d.close())
    hb.pack_start(cancel)
    ok = Gtk.Button(label='Créer', css_classes=['suggested-action'], sensitive=False)
    hb.pack_end(ok)
    tv.add_top_bar(hb)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12, margin_bottom=16, margin_start=16, margin_end=16)
    g = Adw.PreferencesGroup(description='Un skill, ce sont des instructions que Claude suit quand tu tapes /nom ou quand la description correspond à ta demande.')
    name = Adw.EntryRow(title='Nom (ex. : resume-cours)')
    g.add(name)
    desc = Adw.EntryRow(title='Quand l’utiliser (une phrase)')
    g.add(desc)
    box.append(g)
    hint = lbl('', 'dim-label', 'caption', wrap=True)
    box.append(hint)
    tv.set_content(box)
    d.set_child(tv)

    def changed(*_a):
        slug = slugify(name.get_text()) if name.get_text().strip() else ''
        exists = bool(slug) and os.path.exists(_p('skills', slug))
        ok.set_sensitive(bool(slug) and not exists)
        if exists:
            hint.set_text(f'Un skill « {slug} » existe déjà.')
        elif slug:
            hint.set_text(f'Sera créé dans {tilde(_p("skills", slug, "SKILL.md"))} · s’utilise avec /{slug}')
        else:
            hint.set_text('')
    name.connect('changed', changed)

    def create(_b):
        try:
            path = create_skill(name.get_text(), desc.get_text())
        except (OSError, ValueError) as e:
            toast(f'Création impossible : {getattr(e, "strerror", None) or e}')
            return
        d.close()
        toast('Skill créé : complète ses instructions puis enregistre')
        done(path, slugify(name.get_text()))
    ok.connect('clicked', create)
    d.present(parent)
    return d
