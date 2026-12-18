"""Carte des projets, détection du projet dans une demande, historique Claude d'un dossier et de ses
sous-dossiers, et journal de travail des projets.

La carte se décrit dans ~/.config/claude-desk/carte.json (facultatif) :
  [{"group": "CODING", "each": "~/Code"},                       une carte par sous-dossier de ~/Code
   {"group": "PERSO", "title": "Réalisés", "path": "~/Projets"}, une carte : les sous-dossiers de ~/Projets
   {"group": "AILLEURS", "title": "Ailleurs", "items": [{"name": "Documents", "path": "~/Documents", "desc": "…"}]},
   {"private": ["Secret"]}]                                      dossiers à ne pas ouvrir
Sans ce fichier, la carte est construite toute seule à partir des dossiers où Claude Code a déjà servi."""
import json
import os
import re
import threading
import time
import unicodedata

from gi.repository import GLib

from . import accounts
from .backend import CFG_DIR, HOME, encode_cwd, is_chat, list_history, short, tilde

LAYOUT_FILE = os.path.join(CFG_DIR, 'carte.json')
DESC_FILES = [os.path.join(CFG_DIR, 'descriptions.tsv'), f'{HOME}/.config/carte/descriptions.tsv']
MAP_FILE = os.path.join(CFG_DIR, 'CARTE.md')     # lue par Claude quand on parle d'un autre projet
NE_PAS_OUVRIR = set()
JOURNAL = os.path.join('.claude', 'journal.md')   # journal de travail tenu dans chaque projet
COMMON_ROOTS = ['Projects', 'projects', 'Projets', 'code', 'Code', 'dev', 'Dev', 'src', 'git', 'repos', 'Documents/GitHub', 'workspace']


# ---------------------------------------------------------------- carte

def _descriptions():
    """nom<TAB>description, dans ~/.config/claude-desk/descriptions.tsv (ou l'ancien ~/.config/carte/)."""
    d = {}
    for path in DESC_FILES:
        try:
            for line in open(path, encoding='utf-8'):
                if line.startswith('#') or '\t' not in line:
                    continue
                k, v = line.rstrip('\n').split('\t', 1)
                d.setdefault(k, v)
        except OSError:
            pass
    return d


def _readme_line(path):
    for r in ('README.md', 'README.fr.md', 'readme.md', 'DOC/README.md'):
        p = os.path.join(path, r)
        if os.path.isfile(p):
            try:
                with open(p, encoding='utf-8', errors='ignore') as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith(('#', '<', '!', '[', '|', '-', '>', '`')):
                            return re.sub(r'[*_`]', '', line)[:140]
            except OSError:
                pass
    return ''


def _dirs(d):
    try:
        return sorted((e for e in os.listdir(d) if not e.startswith('.') and not e.endswith('.md')
                       and os.path.isdir(os.path.join(d, e))), key=str.lower)
    except OSError:
        return []


def _x(p):
    return os.path.expanduser(p)


def _card(group, title, folder, names=None, desc=None):
    desc = desc if desc is not None else {}
    items = []
    for n in (names if names is not None else _dirs(folder)):
        p = os.path.join(folder, n)
        d = desc.get(n) or ('' if n in NE_PAS_OUVRIR else _readme_line(p))
        items.append({'name': n, 'path': p, 'desc': d})
    return {'group': group, 'title': title, 'path': folder, 'items': items}


def _from_layout(layout, desc):
    cards = []
    for e in layout:
        if not isinstance(e, dict):
            continue
        if e.get('private'):
            NE_PAS_OUVRIR.update(e['private'])
            continue
        g = str(e.get('group') or 'PROJETS').upper()
        if e.get('each'):
            root = _x(e['each'])
            for t in _dirs(root):
                if t in NE_PAS_OUVRIR:
                    cards.append({'group': g, 'title': t, 'path': os.path.join(root, t),
                                  'items': [{'name': t, 'path': os.path.join(root, t), 'desc': 'privé'}]})
                else:
                    cards.append(_card(g, (e.get('prefix') or '') + t, os.path.join(root, t), desc=desc))
        elif e.get('items') and isinstance(e['items'][0], dict):
            cards.append({'group': g, 'title': e.get('title') or g, 'path': _x(e.get('path') or '~'),
                          'items': [{'name': i.get('name', ''), 'path': _x(i.get('path', '')), 'desc': i.get('desc', '')}
                                    for i in e['items'] if os.path.exists(_x(i.get('path', '')))]})
        elif e.get('path') and os.path.isdir(_x(e['path'])):
            names = e.get('items') or ([x for x in _dirs(_x(e['path'])) if x not in (e.get('exclude') or [])])
            cards.append(_card(g, e.get('title') or os.path.basename(_x(e['path'])), _x(e['path']), names, desc))
    return [c for c in cards if c['items']]


def _known_folders():
    """Dossiers où Claude Code a déjà travaillé (tous comptes de la config active)."""
    out = set()
    root = accounts.projects_dir()
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for n in names:
        cwd = _cwd_of(n)
        if cwd and os.path.isdir(cwd) and cwd != HOME and not is_chat(cwd) and not cwd.startswith('/tmp'):
            out.add(cwd)
    return out


def _auto(desc, extra=()):
    """Carte automatique : les dossiers connus de Claude Code et des dossiers de code usuels, rangés par parent."""
    folders = set(_known_folders()) | {p for p in extra if os.path.isdir(p)}
    for r in COMMON_ROOTS:
        base = os.path.join(HOME, r)
        for n in _dirs(base):
            folders.add(os.path.join(base, n))
    by_parent = {}
    for f in folders:
        by_parent.setdefault(os.path.dirname(f), []).append(os.path.basename(f))
    cards = []
    for parent, names in sorted(by_parent.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        title = tilde(parent) if parent != HOME else 'Dossier personnel'
        cards.append(_card('PROJETS', os.path.basename(parent) or title, parent, sorted(set(names), key=str.lower), desc))
    return cards


def scan(extra=()):
    """-> [{'group', 'title', 'path', 'items': [{'name', 'path', 'desc'}]}]"""
    desc = _descriptions()
    NE_PAS_OUVRIR.clear()
    try:
        with open(LAYOUT_FILE, encoding='utf-8') as f:
            layout = json.load(f)
    except (OSError, ValueError):
        layout = None
    cards = _from_layout(layout, desc) if isinstance(layout, list) else []
    return cards or _auto(desc, extra)


def write_map_file(cards):
    lines = ['# Carte des projets', '',
             f'_Mise à jour automatique par Claude Desk le {time.strftime("%d/%m/%Y %H:%M")}._ '
             'Chaque projet : nom — chemin — description. Le journal de travail d’un projet est dans `<projet>/.claude/journal.md`.', '']
    for c in cards:
        lines.append(f'## {c["group"]} · {c["title"]} ({tilde(c["path"])})')
        for it in c['items']:
            lines.append(f'- **{it["name"]}** — {tilde(it["path"])}' + (f' — {it["desc"]}' if it['desc'] else ''))
        lines.append('')
    os.makedirs(CFG_DIR, exist_ok=True)
    tmp = MAP_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    os.replace(tmp, MAP_FILE)


class ProjectMap:
    """Carte chargée en arrière-plan ; cb() appelé sur le fil de l'interface quand elle est prête."""

    def __init__(self):
        self.cards = []
        self.items = []
        self.listeners = []
        self.loading = False
        self.loaded_at = 0

    def load(self, force=False):
        if self.loading or (not force and time.time() - self.loaded_at < 600):
            return
        self.loading = True

        def work():
            try:
                cards = scan()
                write_map_file(cards)
            except Exception:
                cards = self.cards
            GLib.idle_add(done, cards)

        def done(cards):
            self.cards = cards
            self.items = [dict(it, group=c['group'], card=c['title']) for c in cards for it in c['items']]
            self.loading = False
            self.loaded_at = time.time()
            for cb in list(self.listeners):
                cb()
            return False
        threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- détection du projet dans une demande

def _norm(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()


STOP = set('le la les un une des de du et ou a au aux en sur dans pour par avec mon ma mes ton ta tes son sa ses ce cet cette '
           'qui que quoi est sont fait faire projet app appli code fichier fichiers truc'.split())


def find_project(text, items, known=()):
    """Projet le plus probable cité dans la demande -> (item, score) ou (None, 0).
    Un nom de projet écrit tel quel (« mon-site », « robot », « budget app ») suffit ; la description départage."""
    t = ' ' + _norm(text) + ' '
    words = set(t.split()) - STOP
    best, best_score = None, 0
    pool = list(items) + [{'name': os.path.basename(p), 'path': p, 'desc': ''} for p in known
                          if not any(i['path'] == p for i in items)]
    for it in pool:
        n = _norm(it['name'])
        if not n or it['name'] in NE_PAS_OUVRIR:
            continue
        score = 0
        if f' {n} ' in t:
            score = 10 + len(n)
        elif len(n) >= 5 and n.replace(' ', '') in t.replace(' ', ''):
            score = 6 + len(n)
        else:
            parts = [p for p in n.split() if len(p) >= 4 and p not in STOP and not p.isdigit()]
            hit = [p for p in parts if f' {p} ' in t]
            if parts and len(hit) == len(parts):
                score = 5 + len(n)
            elif any(len(p) >= 5 for p in hit):
                score = 4 + max(len(p) for p in hit) // 2
        if score and it.get('group') == 'ARCHIVES':
            score -= 3
        if not score and it.get('desc'):
            dw = set(_norm(it['desc']).split()) - STOP
            common = {w for w in words & dw if len(w) >= 4}
            score = 1 + 2 * len(common) if len(common) >= 2 else 0
        if score > best_score:
            best, best_score = it, score
    return (best, best_score) if best_score >= 4 else (None, 0)


# ---------------------------------------------------------------- historique d'un dossier et de ses sous-dossiers

def related_dirs(path):
    """Dossiers d'historique Claude Code de ce dossier et de tous ses sous-dossiers."""
    enc = encode_cwd(path)
    try:
        names = os.listdir(accounts.projects_dir())
    except OSError:
        return []
    return [n for n in names if n == enc or n.startswith(enc + '-')]


def _cwd_of(dirname):
    """Retrouve le vrai chemin d'un dossier d'historique (le nom encodé perd les « / »)."""
    d = os.path.join(accounts.projects_dir(), dirname)
    try:
        files = sorted((f for f in os.listdir(d) if f.endswith('.jsonl')), key=lambda f: -os.path.getmtime(os.path.join(d, f)))
    except OSError:
        return None
    for f in files[:3]:
        try:
            with open(os.path.join(d, f), 'rb') as fh:
                m = re.search(rb'"cwd":"((?:[^"\\]|\\.)*)"', fh.read(128 * 1024))
            if m:
                return json.loads(b'"' + m.group(1) + b'"')
        except (OSError, ValueError):
            continue
    return None


def related_history(path, limit=30):
    """Conversations Claude de ce dossier et de ses sous-dossiers, les plus récentes d'abord."""
    out = []
    for dn in related_dirs(path):
        cwd = _cwd_of(dn)
        if not cwd or not (cwd == path or cwd.startswith(path.rstrip('/') + '/')):
            continue
        for h in list_history(cwd):
            out.append(dict(h, cwd=cwd))
    out.sort(key=lambda h: -h['mtime'])
    return out[:limit]


# ---------------------------------------------------------------- journal de travail

def journal_path(cwd):
    return os.path.join(cwd, JOURNAL)


def journal_append(cwd, title, prompt, files, summary, sid=None):
    """Ajoute une entrée au journal du projet (écrit par Claude Desk à chaque tour qui modifie des fichiers)."""
    p = journal_path(cwd)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        new = not os.path.exists(p)
        rel = [f[len(cwd) + 1:] if f.startswith(cwd + '/') else tilde(f) for f in files]
        lines = []
        if new:
            lines += ['# Journal de travail de Claude', '',
                      'Tenu automatiquement par Claude Desk : une entrée par tâche qui a modifié des fichiers. '
                      'Les plus récentes sont en bas.', '']
        lines.append(f'## {time.strftime("%Y-%m-%d %H:%M")} · {short(title, 90)}')
        if prompt:
            lines.append(f'- **Demande** : {short(prompt, 300)}')
        if summary:
            lines.append(f'- **Résultat** : {short(summary, 400)}')
        if rel:
            shown = ', '.join(f'`{r}`' for r in rel[:12]) + (f' … (+{len(rel) - 12})' if len(rel) > 12 else '')
            lines.append(f'- **Fichiers** : {shown}')
        if sid:
            lines.append(f'- Conversation : `{sid}`')
        lines.append('')
        with open(p, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        return True
    except OSError:
        return False


def journal_tail(cwd, n=8):
    """Les n dernières entrées du journal : [(titre, [lignes])]."""
    try:
        with open(journal_path(cwd), encoding='utf-8', errors='replace') as f:
            text = f.read()[-60000:]
    except OSError:
        return []
    entries = []
    for block in re.split(r'\n(?=## )', text):
        if block.startswith('## '):
            head, *rest = block.strip().split('\n')
            entries.append((head[3:].strip(), [r for r in rest if r.strip()]))
    return entries[-n:]
