"""Page « GitHub » : connexion, statistiques, dépôts, modifications de Claude et Chat GitHub."""
import json
import math
import os
import re
import subprocess
import threading
import time
from datetime import date, datetime

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

HOME = os.path.expanduser('~')
GITHUB_CHAT_DIR = os.path.join(HOME, 'Claude', 'GitHub')
CACHE_FILE = os.path.join(HOME, '.cache', 'claude-desk', 'github.json')
CACHE_TTL = 15 * 60
def _scan_roots():
    """Où chercher des clones locaux : les dossiers de la carte des projets et les dossiers de code usuels."""
    roots = []
    try:
        from . import projmap
        roots += [c['path'] for c in projmap.scan()]
        roots += [os.path.join(HOME, r) for r in projmap.COMMON_ROOTS]
    except Exception:
        pass
    seen, out = set(), []
    for r in roots:
        if r and r != HOME and r not in seen and os.path.isdir(r):
            seen.add(r)
            out.append(r)
    return out
SCAN_DEPTH = 3          # racine/catégorie/projet/sous-projet (« 2 niveaux » sous chaque catégorie)
SKIP_DIRS = {'node_modules', '__pycache__', 'venv', '.venv', 'env', 'build', 'dist', 'target', 'site-packages'}

# palette « Lagon »
BLUE, GREEN, YELLOW, PURPLE, RED, DEEP = '#1f9cc4', '#81C995', '#FBC02D', '#c792ea', '#e5534b', '#041d2b'
LANG_COLORS = [BLUE, GREEN, YELLOW, PURPLE, RED]
HEAT_COLOR = GREEN
HEAT_ALPHA = [0.0, 0.32, 0.52, 0.76, 1.0]

MOIS = ['janv.', 'févr.', 'mars', 'avr.', 'mai', 'juin', 'juil.', 'août', 'sept.', 'oct.', 'nov.', 'déc.']
FREQS = [('daily', 'Tous les jours'), ('weekly', 'Toutes les semaines')]

QUICK_ACTIONS = [
    ('Fais le point sur mes dépôts', 'view-list-bullet-symbolic',
     'Fais le point sur mes dépôts GitHub : pour chacun, son état (dernière activité, PR et issues ouvertes, '
     'clone local avec des changements non poussés). Termine par une courte liste de ce que tu me conseilles de faire.'),
    ('Mets à jour les README de mes dépôts', 'document-edit-symbolic',
     'Vérifie les README de mes dépôts GitHub et propose des mises à jour là où ils sont absents, vides ou dépassés. '
     'Montre-moi chaque changement et demande-moi avant de pousser quoi que ce soit (de préférence sur une branche avec une PR).'),
    ('Vérifie les PR et issues ouvertes', 'mail-unread-symbolic',
     'Vérifie les pull requests et les issues ouvertes sur mes dépôts GitHub (et celles qui me concernent ailleurs). '
     'Résume-les, classe-les par urgence et propose une réponse ou une action pour chacune, sans rien publier sans mon accord.'),
    ('Synchronise mes projets locaux avec GitHub', 'emblem-synchronizing-symbolic',
     'Synchronise mes projets locaux avec GitHub : trouve les dépôts locaux qui ont des modifications non commitées '
     'ou des commits non poussés, résume ce qui traîne, propose des messages de commit, puis demande-moi avant chaque commit et chaque push.'),
]

SYNC_PROMPT = (
    'Synchronisation automatique GitHub.\n\n'
    '1. Fais l’inventaire de mes dépôts locaux (les projets connus de Claude Desk, la carte des projets '
    '~/.config/claude-desk/CARTE.md et ~/Claude/GitHub/repos) dont l’origine est sur GitHub.\n'
    '2. Pour chacun, regarde s’il y a des modifications non commitées, des commits non poussés, ou un retard sur GitHub '
    '(git fetch, sans rien modifier).\n'
    '3. Fais-moi un résumé court : un tableau dépôt / état / ce que tu proposes (message de commit, push, pull).\n'
    '4. Ne pousse RIEN tout seul : demande-moi d’abord, dépôt par dépôt, avant chaque commit et chaque push. '
    'S’il n’y a rien à faire, dis-le simplement.\n'
    '5. Note ce que tu as réellement fait dans JOURNAL.md.'
)

CLAUDE_MD = """# Chat GitHub de l'utilisateur

Tu es l'agent GitHub de l'utilisateur. Ce dossier ({dir}) est ton espace de travail permanent :
cette conversation sert uniquement à son GitHub et aux modifications que tu y fais.

## Outils
- Utilise `gh` (déjà connecté à son compte) et `git`.
- Commence par `gh auth status` si tu as un doute sur le compte connecté.

## Règles
- Avant de pousser quoi que ce soit, décris précisément ce que tu vas pousser : dépôt, branche, fichiers, message de commit.
- Demande TOUJOURS confirmation avant une action irréversible ou publique : push sur `main` (ou la branche par défaut),
  force-push, suppression (dépôt, branche, release, fichier), passage d'un dépôt en public, création d'une release,
  fermeture ou commentaire public sur une issue ou une PR.
- Quand c'est pertinent, préfère une branche suivie d'une pull request plutôt qu'un push direct sur `main`.
- Ne mets jamais de secrets (.env, clés, mots de passe) dans un commit.
- Termine tes messages de commit par la ligne :
  `Co-Authored-By: Claude <noreply@anthropic.com>` (la page GitHub de Claude Desk s'en sert pour lister tes changements).

## Clones
- S'il existe déjà un clone local du dépôt (voir la carte des projets ~/.config/claude-desk/CARTE.md), travaille dedans.
- Sinon, clone-le dans `{dir}/repos/` (`gh repo clone PROPRIÉTAIRE/NOM {dir}/repos/NOM`).

## Journal
Après chaque action faite sur GitHub (push, PR, issue, release, réglage…), ajoute une ligne à la fin de
`{dir}/JOURNAL.md`, exactement sous cette forme :

    - AAAA-MM-JJ HH:MM · propriétaire/dépôt · ce que tu as fait, en une phrase · lien

Exemple :

    - 2026-12-16 14:32 · moncompte/mon-projet · README mis à jour (installation) · https://github.com/moncompte/mon-projet/pull/18

## Ton
Réponds en français, simplement, et commence par la conclusion.
"""

JOURNAL_HEAD = """# Journal du Chat GitHub

Une ligne par action faite sur GitHub : date · dépôt · action · lien.

"""

CSS = """
.gh-tile { padding: 12px 14px; border-radius: 12px; }
.gh-tile .gh-num { font-size: 1.9em; font-weight: 800; }
.gh-tile .gh-cap { font-size: 0.85em; }
.gh-tile.gh-blue .gh-num { color: #1f9cc4; }
.gh-tile.gh-green .gh-num { color: #81C995; }
.gh-tile.gh-yellow .gh-num { color: #FBC02D; }
.gh-tile.gh-purple .gh-num { color: #c792ea; }
.gh-card { padding: 14px 16px; border-radius: 12px; }
.gh-legend { font-size: 0.85em; }
.gh-pct { font-size: 0.85em; opacity: 0.7; }
.gh-tag { font-size: 0.8em; background: alpha(currentColor, 0.08); border-radius: 5px; padding: 1px 6px; }
.gh-tag.gh-private { background: alpha(#FBC02D, 0.18); }
.gh-tag.gh-public { background: alpha(#1f9cc4, 0.18); }
.gh-star { font-size: 0.85em; }
.gh-error { background: alpha(#e5534b, 0.10); border-radius: 10px; padding: 10px 12px; }
.gh-hero { padding: 16px 18px; border-radius: 14px; background: alpha(#1f9cc4, 0.10); }
.gh-hero .gh-hero-title { font-weight: 800; font-size: 1.2em; }
.gh-mono { font-family: monospace; font-size: 0.85em; }
"""

_css_loaded = False


# ================================================================ outils

def _ensure_css():
    global _css_loaded
    if _css_loaded:
        return
    _css_loaded = True
    try:
        p = Gtk.CssProvider()
        p.load_from_string(CSS) if hasattr(p, 'load_from_string') else p.load_from_data(CSS, -1)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), p, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    except Exception:
        pass


def _env_of(win):
    hub = getattr(win, 'hub', None)
    if hub is not None and hasattr(hub, 'env'):
        try:
            return hub.env()
        except Exception:
            pass
    return dict(os.environ)


def _run(cmd, env=None, timeout=30, cwd=None):
    """Lance une commande ; renvoie (code, sortie, erreur). Ne lève jamais d'exception."""
    try:
        p = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, '', f'Le programme « {cmd[0]} » est introuvable.'
    except subprocess.TimeoutExpired:
        return 124, '', f'« {" ".join(cmd[:3])} » n’a pas répondu à temps ({timeout} s).'
    except Exception as e:
        return 1, '', str(e)


def _err_text(err, default='La commande a échoué.'):
    lines = [l.strip() for l in (err or '').splitlines() if l.strip()]
    if not lines:
        return default
    text = ' '.join(lines[-2:])
    if 'could not resolve host' in text.lower() or 'dial tcp' in text.lower() or 'connection' in text.lower():
        return 'GitHub est injoignable : vérifie ta connexion internet.'
    if 'auth' in text.lower() and 'login' in text.lower():
        return 'Tu n’es pas connecté à GitHub.'
    return text[:300]


def _ts(iso):
    try:
        return datetime.fromisoformat((iso or '').replace('Z', '+00:00')).timestamp()
    except Exception:
        return 0


def _ago(ts):
    if not ts:
        return ''
    d = time.time() - ts
    if d < 60:
        return 'à l’instant'
    if d < 3600:
        return f'il y a {int(d // 60)} min'
    if d < 86400:
        return f'il y a {int(d // 3600)} h'
    if d < 172800:
        return 'hier'
    if d < 30 * 86400:
        return f'il y a {int(d // 86400)} jours'
    t = time.localtime(ts)
    y = f' {t.tm_year}' if t.tm_year != time.localtime().tm_year else ''
    return f'le {t.tm_mday} {MOIS[t.tm_mon - 1]}{y}'


def _rgba(hexcol, alpha=1.0):
    h = hexcol.lstrip('#')
    return int(h[0:2], 16) / 255, int(h[2:4], 16) / 255, int(h[4:6], 16) / 255, alpha


def _lbl(text='', *css, xalign=0.0, wrap=False, ellipsize=False):
    w = Gtk.Label(label=text, xalign=xalign)
    if wrap:
        w.set_wrap(True)
        w.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if ellipsize:
        w.set_ellipsize(Pango.EllipsizeMode.END)
    for c in css:
        if c:
            w.add_css_class(c)
    return w


def _clear(box):
    c = box.get_first_child()
    while c:
        n = c.get_next_sibling()
        box.remove(c)
        c = n


def _row(title, subtitle='', lines=1):
    r = Adw.ActionRow()
    r.set_use_markup(False)
    r.set_title(title or '')
    r.set_subtitle(subtitle or '')
    r.set_subtitle_lines(lines)
    r.set_title_lines(1)
    return r


def _tag(text, *css):
    t = _lbl(text, 'gh-tag', *css)
    t.set_valign(Gtk.Align.CENTER)
    return t


def _open_uri(win, uri):
    try:
        Gtk.UriLauncher.new(uri).launch(win, None, None)
    except Exception:
        pass


def _toast(win, text):
    try:
        if hasattr(win, 'toast'):
            win.toast(text)
    except Exception:
        pass


def _slug(url):
    """URL distante → 'propriétaire/dépôt' (minuscules) si c'est GitHub, sinon None."""
    m = re.search(r'github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$', (url or '').strip())
    return f'{m.group(1)}/{m.group(2)}'.lower() if m else None


# ================================================================ Chat GitHub (dossier, journal, synchro)

def _journal_path():
    return os.path.join(GITHUB_CHAT_DIR, 'JOURNAL.md')


def ensure_github_chat_dir() -> str:
    """Crée le dossier du Chat GitHub (avec CLAUDE.md, JOURNAL.md et repos/) s'il manque. Renvoie son chemin."""
    d = GITHUB_CHAT_DIR
    os.makedirs(os.path.join(d, 'repos'), exist_ok=True)
    cm = os.path.join(d, 'CLAUDE.md')
    if not os.path.exists(cm):
        with open(cm, 'w', encoding='utf-8') as f:
            f.write(CLAUDE_MD.format(dir=d.replace(HOME, '~', 1) if d.startswith(HOME) else d))
    jp = os.path.join(d, 'JOURNAL.md')
    if not os.path.exists(jp):
        with open(jp, 'w', encoding='utf-8') as f:
            f.write(JOURNAL_HEAD)
    return d


def read_journal(limit=12):
    """Dernières entrées de JOURNAL.md, les plus récentes d'abord : [{date, repo, action, url}]."""
    try:
        with open(_journal_path(), encoding='utf-8') as f:
            lines = f.read().splitlines()
    except Exception:
        return []
    out = []
    for line in lines:
        s = line.strip()
        if not s.startswith(('-', '*')):
            continue
        s = s.lstrip('-* ').strip()
        if not s:
            continue
        parts = [p.strip() for p in re.split(r'\s+[·|]\s+', s)]
        e = {'date': '', 'repo': '', 'action': s, 'url': ''}
        m = re.search(r'https?://\S+', s)
        if m:
            e['url'] = m.group(0).rstrip(').,>')
        if len(parts) >= 3:
            e['date'], e['repo'] = parts[0], parts[1]
            e['action'] = ' · '.join(p for p in parts[2:] if not p.startswith('http')) or parts[2]
        out.append(e)
    return out[::-1][:limit]


def _sync_cfg(cfg):
    g = cfg.setdefault('github', {})
    g.setdefault('auto_sync', False)
    g.setdefault('sync_freq', 'weekly')
    g.setdefault('last_sync', 0)
    return g


def due_for_sync(cfg) -> bool:
    """Vrai si la synchronisation automatique est activée et que la dernière date d'au moins un jour
    (quotidienne) ou une semaine (hebdomadaire)."""
    g = (cfg or {}).get('github') or {}
    if not g.get('auto_sync'):
        return False
    period = 86400 if g.get('sync_freq') == 'daily' else 7 * 86400
    try:
        last = float(g.get('last_sync') or 0)
    except Exception:
        last = 0
    return time.time() - last >= period - 60


def mark_synced(cfg):
    """À appeler quand une synchronisation (auto ou manuelle) est lancée."""
    _sync_cfg(cfg)['last_sync'] = time.time()


# ================================================================ données (threads)

GQL = """
query($cursor: String) { viewer { login name url
  repositories(first: 100, after: $cursor, ownerAffiliations: OWNER, orderBy: {field: PUSHED_AT, direction: DESC}) {
    totalCount pageInfo { hasNextPage endCursor }
    nodes { name nameWithOwner url isPrivate isFork isArchived stargazerCount forkCount pushedAt description
      primaryLanguage { name }
      languages(first: 15, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name } } } } }
  contributionsCollection { contributionCalendar { totalContributions weeks { contributionDays { date contributionCount } } } }
}
prs: search(query: "is:open is:pr archived:false involves:@me", type: ISSUE, first: 25) {
  issueCount nodes { ... on PullRequest { title url number updatedAt isDraft repository { nameWithOwner } } } }
issues: search(query: "is:open is:issue archived:false involves:@me", type: ISSUE, first: 25) {
  issueCount nodes { ... on Issue { title url number updatedAt repository { nameWithOwner } } } }
}
"""

GQL_MORE = """
query($cursor: String) { viewer { repositories(first: 100, after: $cursor, ownerAffiliations: OWNER,
    orderBy: {field: PUSHED_AT, direction: DESC}) { pageInfo { hasNextPage endCursor }
    nodes { name nameWithOwner url isPrivate isFork isArchived stargazerCount forkCount pushedAt description
      primaryLanguage { name }
      languages(first: 15, orderBy: {field: SIZE, direction: DESC}) { edges { size node { name } } } } } } }
"""


def check_auth(env):
    """→ {'ok': bool, 'login': str, 'error': str}"""
    rc, out, err = _run(['gh', 'auth', 'status', '--hostname', 'github.com'], env, timeout=10)
    text = (out or '') + (err or '')
    m = re.search(r'account\s+(\S+)', text) or re.search(r'Logged in to \S+ as (\S+)', text)
    if rc == 0:
        return {'ok': True, 'login': m.group(1) if m else '', 'error': ''}
    if rc == 127:
        return {'ok': False, 'login': '', 'error': 'Le programme gh (GitHub CLI) n’est pas installé.', 'missing': True}
    if rc == 124:
        return {'ok': False, 'login': '', 'error': _err_text(err)}
    return {'ok': False, 'login': '', 'error': 'Tu n’es pas connecté à GitHub.' if 'not logged' in text.lower()
            or 'no accounts' in text.lower() or 'gh auth login' in text else _err_text(text)}


def _gql(env, query, cursor=None, timeout=40):
    cmd = ['gh', 'api', 'graphql', '-f', f'query={query}']
    if cursor:
        cmd += ['-f', f'cursor={cursor}']
    rc, out, err = _run(cmd, env, timeout=timeout)
    if rc != 0 and not out.strip():
        raise RuntimeError(_err_text(err, 'GitHub n’a pas répondu.'))
    try:
        d = json.loads(out)
    except Exception:
        raise RuntimeError('Réponse de GitHub illisible.')
    if d.get('errors') and not d.get('data'):
        raise RuntimeError(str(d['errors'][0].get('message', 'Erreur GitHub'))[:300])
    return d.get('data') or {}


def fetch_stats(env):
    """Statistiques complètes (bloquant, à lancer dans un thread). Ne lève pas d'exception :
    renvoie un dict avec 'error' si quelque chose échoue."""
    out = {'time': time.time(), 'error': '', 'commits_error': ''}
    try:
        d = _gql(env, GQL)
        v = d.get('viewer') or {}
        repos = v.get('repositories') or {}
        nodes = list(repos.get('nodes') or [])
        page = repos.get('pageInfo') or {}
        n = 0
        while page.get('hasNextPage') and n < 9:
            n += 1
            more = (_gql(env, GQL_MORE, page.get('endCursor')).get('viewer') or {}).get('repositories') or {}
            nodes += more.get('nodes') or []
            page = more.get('pageInfo') or {}
        out['login'] = v.get('login') or ''
        out['name'] = v.get('name') or ''
        out['url'] = v.get('url') or ''
        out['repos'] = [{
            'name': r.get('name'), 'full': r.get('nameWithOwner'), 'url': r.get('url'),
            'private': bool(r.get('isPrivate')), 'fork': bool(r.get('isFork')), 'archived': bool(r.get('isArchived')),
            'stars': r.get('stargazerCount') or 0, 'forks': r.get('forkCount') or 0,
            'pushed': _ts(r.get('pushedAt')), 'desc': r.get('description') or '',
            'lang': (r.get('primaryLanguage') or {}).get('name') or '',
            'langs': [(e['node']['name'], e['size']) for e in ((r.get('languages') or {}).get('edges') or [])],
        } for r in nodes if r]
        cal = ((v.get('contributionsCollection') or {}).get('contributionCalendar') or {})
        out['contrib_total'] = cal.get('totalContributions') or 0
        out['weeks'] = [[(dd['date'], dd['contributionCount']) for dd in w.get('contributionDays') or []]
                        for w in cal.get('weeks') or []]

        def items(key):
            s = d.get(key) or {}
            return s.get('issueCount') or 0, [{
                'title': i.get('title') or '', 'url': i.get('url') or '', 'number': i.get('number'),
                'repo': (i.get('repository') or {}).get('nameWithOwner') or '', 'updated': _ts(i.get('updatedAt')),
                'draft': bool(i.get('isDraft'))} for i in s.get('nodes') or [] if i]
        out['prs_total'], out['prs'] = items('prs')
        out['issues_total'], out['issues'] = items('issues')
    except Exception as e:
        out['error'] = str(e) or 'Impossible de lire tes données GitHub.'
        return out
    # commits co-écrits avec Claude
    rc, txt, err = _run(['gh', 'search', 'commits', 'Co-Authored-By: Claude', f'--author={out["login"] or "@me"}',
                         '--sort', 'committer-date', '--order', 'desc', '--limit', '30',
                         '--json', 'sha,commit,repository,url'], env, timeout=30)
    commits = []
    if rc == 0:
        try:
            for c in json.loads(txt or '[]'):
                msg = (c.get('commit') or {}).get('message') or ''
                if 'co-authored-by: claude' not in msg.lower():
                    continue
                commits.append({
                    'sha': (c.get('sha') or '')[:7], 'url': c.get('url') or '',
                    'title': msg.splitlines()[0] if msg else '',
                    'repo': (c.get('repository') or {}).get('fullName') or '',
                    'date': _ts(((c.get('commit') or {}).get('committer') or {}).get('date')),
                })
        except Exception:
            out['commits_error'] = 'Réponse illisible pour les commits.'
    else:
        out['commits_error'] = _err_text(err, 'Recherche des commits impossible.')
    out['commits'] = commits
    return out


def _candidate_dirs(project_paths):
    seen, dirs = set(), []

    def add(p):
        try:
            p = os.path.realpath(p)
        except Exception:
            return
        if p not in seen and os.path.isdir(p):
            seen.add(p)
            dirs.append(p)
    for p in project_paths or []:
        if p:
            add(os.path.expanduser(p))

    def walk(d, depth):
        if depth > SCAN_DEPTH:
            return
        try:
            entries = list(os.scandir(d))
        except Exception:
            return
        if any(e.name == '.git' for e in entries):
            add(d)
            return
        for e in entries:
            if e.name.startswith('.') or e.name in SKIP_DIRS:
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    walk(e.path, depth + 1)
            except Exception:
                pass
    for root in _scan_roots():
        walk(root, 0)
    walk(os.path.join(GITHUB_CHAT_DIR, 'repos'), 0)
    return dirs


def _origin_of(path, env):
    """URL de « origin » : lue dans .git/config (rapide), sinon `git remote get-url origin`."""
    cfgp = os.path.join(path, '.git', 'config')
    if os.path.isfile(cfgp):
        try:
            with open(cfgp, encoding='utf-8', errors='replace') as f:
                txt = f.read()
            m = re.search(r'\[remote "origin"\]([^\[]*)', txt)
            if m:
                u = re.search(r'^\s*url\s*=\s*(\S+)', m.group(1), re.M)
                if u:
                    return u.group(1)
            return ''
        except Exception:
            pass
    rc, out, _ = _run(['git', '-C', path, 'remote', 'get-url', 'origin'], env, timeout=5)
    return out.strip() if rc == 0 else ''


def find_local_clones(project_paths, env=None):
    """{'propriétaire/dépôt' (minuscules): chemin local} pour les clones trouvés."""
    clones = {}
    for d in _candidate_dirs(project_paths):
        s = _slug(_origin_of(d, env))
        if s and s not in clones:
            clones[s] = d
    return clones


def _load_cache():
    try:
        with open(CACHE_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) and d.get('repos') is not None else None
    except Exception:
        return None


def _save_cache(d):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        tmp = CACHE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(d, f)
        os.replace(tmp, CACHE_FILE)
    except Exception:
        pass


def _bg(work, done, alive):
    """Lance work() dans un thread et appelle done(résultat) dans la boucle GTK si la page est encore ouverte."""
    def run():
        try:
            res = work()
        except Exception as e:
            res = e
        GLib.idle_add(lambda: (alive() and done(res), False)[1])
    threading.Thread(target=run, daemon=True).start()


# ================================================================ dessins

def _fg(widget):
    try:
        c = widget.get_color()
        return c.red, c.green, c.blue
    except Exception:
        return 0.5, 0.5, 0.5


def _rounded(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class Heatmap(Gtk.DrawingArea):
    """Graphe des contributions de l'année (53 semaines × 7 jours), façon GitHub."""
    CELL, GAP, LEFT, TOP = 11, 3, 30, 16

    def __init__(self, weeks):
        super().__init__()
        self.weeks = weeks or []
        nonzero = sorted(c for w in self.weeks for _, c in w if c > 0)
        if nonzero:
            q = lambda f: nonzero[min(len(nonzero) - 1, int(f * len(nonzero)))]
            self.th = [q(0.25), q(0.5), q(0.75)]
        else:
            self.th = [1, 2, 3]
        step = self.CELL + self.GAP
        self.set_content_width(self.LEFT + max(53, len(self.weeks)) * step)
        self.set_content_height(self.TOP + 7 * step)
        self.set_halign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)
        self.set_has_tooltip(True)
        self.connect('query-tooltip', self._tip)

    def level(self, c):
        if c <= 0:
            return 0
        if c <= self.th[0]:
            return 1
        if c <= self.th[1]:
            return 2
        if c <= self.th[2]:
            return 3
        return 4

    @staticmethod
    def _row_of(ds):
        try:
            return (date.fromisoformat(ds).weekday() + 1) % 7     # dimanche en haut, comme GitHub
        except Exception:
            return 0

    def _draw(self, _a, cr, _w, _h):
        fr, fg, fb = _fg(self)
        step = self.CELL + self.GAP
        cr.select_font_face('Sans')
        cr.set_font_size(10)
        # jours
        cr.set_source_rgba(fr, fg, fb, 0.6)
        for row, name in ((1, 'lun.'), (3, 'mer.'), (5, 'ven.')):
            cr.move_to(0, self.TOP + row * step + self.CELL - 2)
            cr.show_text(name)
        # mois
        last_m, last_x = None, -99
        for i, w in enumerate(self.weeks):
            if not w:
                continue
            m = w[0][0][5:7]
            if m != last_m:
                x = self.LEFT + i * step
                tw = cr.text_extents(MOIS[int(m) - 1]).x_advance
                if i > 0 and x - last_x >= 3 * step and x + tw <= self.get_width():
                    cr.move_to(x, self.TOP - 5)
                    cr.show_text(MOIS[int(m) - 1])
                    last_x = x
                last_m = m
        # cases
        hr, hg, hb, _ = _rgba(HEAT_COLOR)
        for i, w in enumerate(self.weeks):
            for ds, c in w:
                x = self.LEFT + i * step
                y = self.TOP + self._row_of(ds) * step
                lv = self.level(c)
                _rounded(cr, x, y, self.CELL, self.CELL, 2.5)
                if lv == 0:
                    cr.set_source_rgba(fr, fg, fb, 0.08)
                else:
                    cr.set_source_rgba(hr, hg, hb, HEAT_ALPHA[lv])
                cr.fill()

    def _tip(self, _w, x, y, _kb, tooltip):
        step = self.CELL + self.GAP
        i = int((x - self.LEFT) // step)
        row = int((y - self.TOP) // step)
        if x < self.LEFT or y < self.TOP or not (0 <= i < len(self.weeks)):
            return False
        for ds, c in self.weeks[i]:
            if self._row_of(ds) == row:
                try:
                    dd = date.fromisoformat(ds)
                    when = f'{dd.day} {MOIS[dd.month - 1]} {dd.year}'
                except Exception:
                    when = ds
                n = 'Aucune contribution' if c == 0 else f'{c} contribution{"s" if c > 1 else ""}'
                tooltip.set_text(f'{n} le {when}')
                return True
        return False


def _heat_legend():
    box = Gtk.Box(spacing=3, halign=Gtk.Align.END)
    box.append(_lbl('Moins', 'gh-legend', 'dim-label'))
    for lv in range(5):
        da = Gtk.DrawingArea(content_width=11, content_height=11, valign=Gtk.Align.CENTER)

        def draw(a, cr, w, h, lv=lv):
            _rounded(cr, 0, 0, w, h, 2.5)
            if lv == 0:
                fr, fg, fb = _fg(a)
                cr.set_source_rgba(fr, fg, fb, 0.08)
            else:
                cr.set_source_rgba(*_rgba(HEAT_COLOR, HEAT_ALPHA[lv]))
            cr.fill()
        da.set_draw_func(draw)
        box.append(da)
    box.append(_lbl('Plus', 'gh-legend', 'dim-label'))
    return box


def aggregate_languages(repos, top=5):
    """[(nom, pourcentage, couleur)] sur tous les dépôts (hors forks), les petits regroupés dans « Autres »."""
    tot = {}
    for r in repos or []:
        if r.get('fork'):
            continue
        for name, size in r.get('langs') or []:
            tot[name] = tot.get(name, 0) + (size or 0)
    s = sum(tot.values())
    if not s:
        return []
    items = sorted(tot.items(), key=lambda kv: -kv[1])
    out = [(n, 100 * v / s, LANG_COLORS[i % len(LANG_COLORS)]) for i, (n, v) in enumerate(items[:top])]
    rest = sum(v for _, v in items[top:])
    if rest:
        out.append((f'Autres ({len(items) - top})', 100 * rest / s, None))
    return out


class LangBar(Gtk.DrawingArea):
    """Barre colorée empilée des langages."""

    def __init__(self, langs):
        super().__init__(content_height=10, hexpand=True)
        self.langs = langs
        self.set_draw_func(self._draw)

    def _draw(self, _a, cr, w, h):
        fr, fg, fb = _fg(self)
        _rounded(cr, 0, 0, w, h, h / 2)
        cr.clip()
        x = 0.0
        n = len(self.langs)
        for i, (_n, pct, col) in enumerate(self.langs):
            seg = w * pct / 100
            if col:
                cr.set_source_rgba(*_rgba(col))
            else:
                cr.set_source_rgba(fr, fg, fb, 0.3)
            cr.rectangle(x, 0, max(0.0, seg - (2 if i < n - 1 else 0)), h)
            cr.fill()
            x += seg


def _dot(col, size=10):
    da = Gtk.DrawingArea(content_width=size, content_height=size, valign=Gtk.Align.CENTER)

    def draw(a, cr, w, h):
        cr.arc(w / 2, h / 2, min(w, h) / 2, 0, 2 * math.pi)
        if col:
            cr.set_source_rgba(*_rgba(col))
        else:
            fr, fg, fb = _fg(a)
            cr.set_source_rgba(fr, fg, fb, 0.3)
        cr.fill()
    da.set_draw_func(draw)
    return da


# ================================================================ page

def github_page(win, cfg, save_cfg, project_paths, start_chat):
    """Ouvre la page GitHub (Adw.Dialog) présentée sur win.
    cfg: dict persistant (cfg['github']) ; save_cfg(): persiste ; project_paths(): dossiers projets ;
    start_chat(prompt|None): ouvre/lance le Chat GitHub avec ce prompt."""
    _ensure_css()
    gcfg = _sync_cfg(cfg)
    env = _env_of(win)
    dlg = Adw.Dialog(title='GitHub', content_width=900, content_height=720)
    st = {'alive': True, 'auth': None, 'data': _load_cache(), 'clones': {}, 'loading': False, 'clones_done': False,
          'cloning': set(), 'query': ''}
    dlg.connect('closed', lambda *_: st.update(alive=False))
    alive = lambda: st['alive']

    def chat(prompt):
        try:
            start_chat(prompt)
        except Exception as e:
            _toast(win, f'Impossible d’ouvrir le Chat GitHub : {e}')
            return
        dlg.close()

    # -- squelette : trois onglets
    def page_box():
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=840, tightening_threshold=600)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20, margin_top=16, margin_bottom=24,
                      margin_start=20, margin_end=20)
        clamp.set_child(box)
        sw.set_child(clamp)
        return sw, box

    ov_sw, ov = page_box()
    rp_outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    search = Gtk.SearchEntry(placeholder_text='Rechercher un dépôt', margin_top=12, margin_bottom=4,
                             margin_start=20, margin_end=20)
    rp_sw, rp = page_box()
    rp_outer.append(search)
    rp_outer.append(rp_sw)
    ch_sw, ch = page_box()

    stack = Adw.ViewStack()
    stack.add_titled_with_icon(ov_sw, 'overview', 'Vue d’ensemble', 'view-grid-symbolic')
    stack.add_titled_with_icon(rp_outer, 'repos', 'Dépôts', 'folder-symbolic')
    stack.add_titled_with_icon(ch_sw, 'chat', 'Chat GitHub', 'user-available-symbolic')

    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar()
    hb.set_title_widget(Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE))
    refresh_btn = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Actualiser')
    spinner = Gtk.Spinner()
    hb.pack_start(refresh_btn)
    hb.pack_start(spinner)
    tv.add_top_bar(hb)
    tv.set_content(stack)
    dlg.set_child(tv)
    dlg._gh = {'stack': stack, 'overview': ov, 'repos': rp, 'chat': ch, 'state': st}

    # -- briques communes
    def error_box(text, retry=True):
        b = Gtk.Box(spacing=10)
        b.add_css_class('gh-error')
        b.append(Gtk.Image.new_from_icon_name('dialog-warning-symbolic'))
        b.append(_lbl(text, wrap=True, xalign=0))
        b.get_last_child().set_hexpand(True)
        if retry:
            rb = Gtk.Button(label='Réessayer', valign=Gtk.Align.CENTER)
            rb.connect('clicked', lambda _b: refresh(force=True))
            b.append(rb)
        return b

    def loading_row(text):
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class('boxed-list')
        r = _row(text)
        r.add_prefix(Gtk.Spinner(spinning=True))
        lb.append(r)
        return lb

    def open_local(path, how):
        app = getattr(win, 'app', None)
        if app is not None and hasattr(app, 'open_path'):
            app.open_path(path, how)
        else:
            try:
                Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(win, None, None)
            except Exception:
                pass

    def clone(repo):
        full = repo['full']
        if full in st['cloning']:
            return
        dest = os.path.join(GITHUB_CHAT_DIR, 'repos', repo['name'])
        if os.path.exists(dest):
            _toast(win, f'Le dossier {dest.replace(HOME, "~")} existe déjà.')
            return
        st['cloning'].add(full)
        _toast(win, f'Clonage de {repo["name"]}…')
        render_repos()

        def work():
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            return _run(['gh', 'repo', 'clone', full, dest], env, timeout=300)

        def done(res):
            st['cloning'].discard(full)
            if isinstance(res, Exception) or res[0] != 0:
                msg = str(res) if isinstance(res, Exception) else _err_text(res[2])
                _toast(win, f'Clonage impossible : {msg}')
            else:
                st['clones'][full.lower()] = dest
                _toast(win, f'{repo["name"]} est cloné dans {dest.replace(HOME, "~")}')
            render_all()
        _bg(work, done, alive)

    def repo_row(r):
        desc = r['desc'] if len(r['desc']) <= 90 else r['desc'][:88].rstrip() + '…'
        sub = [desc] if desc else []
        meta = []
        if r.get('lang'):
            meta.append(r['lang'])
        if r.get('pushed'):
            meta.append(f'poussé {_ago(r["pushed"])}')
        if r.get('fork'):
            meta.append('fork')
        if r.get('archived'):
            meta.append('archivé')
        row = _row(r['name'], '\n'.join(sub + ['  ·  '.join(meta)]), lines=2)
        row.set_tooltip_text(f'Ouvrir {r["full"]} sur github.com')
        row.set_activatable(True)
        row.connect('activated', lambda _r: _open_uri(win, r['url']))
        if r.get('stars'):
            row.add_suffix(_lbl(f'★ {r["stars"]}', 'gh-star', 'dim-label'))
        row.add_suffix(_tag('Privé', 'gh-private') if r['private'] else _tag('Public', 'gh-public'))
        local = st['clones'].get((r['full'] or '').lower())
        if local:
            mb = Gtk.MenuButton(icon_name='folder-open-symbolic', valign=Gtk.Align.CENTER,
                                tooltip_text=f'Clone local : {local.replace(HOME, "~")}')
            mb.add_css_class('flat')
            pop = Gtk.Popover()
            pb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            pb.append(_lbl(local.replace(HOME, '~'), 'dim-label', 'gh-mono', ellipsize=True))
            for label, how in (('Ouvrir le dossier', 'folder'), ('Ouvrir dans VS Code', 'code'), ('Ouvrir un terminal', 'terminal')):
                b = Gtk.Button(label=label)
                b.add_css_class('flat')
                b.get_child().set_xalign(0)
                b.connect('clicked', lambda _b, h=how: (pop.popdown(), open_local(local, h)))
                pb.append(b)
            pop.set_child(pb)
            mb.set_popover(pop)
            row.add_suffix(mb)
        elif r['full'] in st['cloning']:
            row.add_suffix(Gtk.Spinner(spinning=True, valign=Gtk.Align.CENTER))
        elif st['clones_done']:
            b = Gtk.Button(icon_name='folder-download-symbolic', valign=Gtk.Align.CENTER,
                           tooltip_text=f'Cloner dans {os.path.join(GITHUB_CHAT_DIR, "repos").replace(HOME, "~")}')
            b.add_css_class('flat')
            b.connect('clicked', lambda _b: clone(r))
            row.add_suffix(b)
        row.add_suffix(Gtk.Image.new_from_icon_name('adw-external-link-symbolic'))
        return row

    def link_row(title, subtitle, url, icon_name=None):
        row = _row(title, subtitle)
        row.set_activatable(True)
        row.set_tooltip_text(url)
        row.connect('activated', lambda _r: _open_uri(win, url))
        if icon_name:
            row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))
        row.add_suffix(Gtk.Image.new_from_icon_name('adw-external-link-symbolic'))
        return row

    # -- connexion
    def auth_group():
        a = st['auth']
        g = Adw.PreferencesGroup(title='Connexion GitHub')
        if a is None:
            r = _row('Vérification de la connexion…')
            r.add_prefix(Gtk.Spinner(spinning=True))
            g.add(r)
            return g
        if a['ok']:
            d = st['data'] or {}
            who = a.get('login') or d.get('login') or ''
            r = _row(f'Connecté en tant que {who}' if who else 'Connecté à GitHub',
                     'Les commandes gh et git de Claude utilisent ce compte.')
            r.add_prefix(Gtk.Image.new_from_icon_name('emblem-ok-symbolic'))
            if d.get('url') or who:
                b = Gtk.Button(label='Mon profil', valign=Gtk.Align.CENTER)
                b.add_css_class('flat')
                b.connect('clicked', lambda _b: _open_uri(win, d.get('url') or f'https://github.com/{who}'))
                r.add_suffix(b)
            g.add(r)
            return g
        r = _row(a.get('error') or 'Tu n’es pas connecté à GitHub.',
                 'Installe-le avec « sudo apt install gh ».' if a.get('missing') else
                 'Connecte-toi dans le navigateur : un terminal s’ouvre, suis les instructions puis reviens ici.', lines=2)
        r.add_prefix(Gtk.Image.new_from_icon_name('dialog-warning-symbolic'))
        g.add(r)
        bb = Gtk.Box(spacing=8, margin_top=10)
        if not a.get('missing'):
            lb = Gtk.Button(label='Se connecter à GitHub')
            lb.add_css_class('suggested-action')
            lb.add_css_class('pill')
            lb.connect('clicked', lambda _b: login())
            bb.append(lb)
        vb = Gtk.Button(label='Vérifier de nouveau')
        vb.add_css_class('pill')
        vb.connect('clicked', lambda _b: refresh(force=True))
        bb.append(vb)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(g)
        box.append(bb)
        return box

    def login():
        cmd = ['gnome-terminal', '--title=Connexion à GitHub', '--', 'bash', '-c',
               'gh auth login --web --hostname github.com --git-protocol https; echo; '
               'read -r -p "C’est fini : appuie sur Entrée pour fermer, puis « Vérifier de nouveau »."']
        try:
            subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except Exception as e:
            _toast(win, f'Impossible d’ouvrir un terminal : {e}')

    # -- onglet Vue d'ensemble
    def tile(num, cap, sub, color):
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        b.add_css_class('card')
        b.add_css_class('gh-tile')
        b.add_css_class(f'gh-{color}')
        b.append(_lbl(cap, 'gh-cap', 'dim-label'))
        b.append(_lbl(str(num), 'gh-num'))
        b.append(_lbl(sub, 'gh-cap', 'dim-label', wrap=True))
        return b

    def section(title, child, desc=None):
        b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        b.append(_lbl(title, 'heading'))
        if desc:
            b.append(_lbl(desc, 'dim-label', wrap=True))
        b.append(child)
        return b

    def render_overview():
        _clear(ov)
        ov.append(auth_group())
        a, d = st['auth'], st['data']
        if a is not None and not a['ok']:
            return
        if d is None or not d.get('repos') and d.get('error'):
            if d and d.get('error'):
                ov.append(error_box(d['error']))
            else:
                ov.append(loading_row('Lecture de tes données GitHub…'))
            return
        if d.get('error'):
            ov.append(error_box(f'Données affichées du {_ago(d.get("time", 0))} : {d["error"]}'))
        repos = d.get('repos') or []
        pub = sum(1 for r in repos if not r['private'])
        stars = sum(r['stars'] for r in repos)
        top = max(repos, key=lambda r: r['stars'], default=None)
        tiles = Gtk.Box(spacing=12, homogeneous=True)
        tiles.append(tile(len(repos), 'Dépôts', f'{pub} publics · {len(repos) - pub} privés', 'blue'))
        tiles.append(tile(stars, 'Étoiles', f'dont {top["stars"]} sur {top["name"]}' if top and top['stars'] else 'aucune pour l’instant', 'yellow'))
        tiles.append(tile(d.get('contrib_total', 0), 'Contributions', 'sur les 12 derniers mois', 'green'))
        tiles.append(tile(d.get('prs_total', 0) + d.get('issues_total', 0), 'Ouvertes',
                          f'{d.get("prs_total", 0)} PR · {d.get("issues_total", 0)} issues', 'purple'))
        ov.append(tiles)

        # graphe des contributions
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class('card')
        card.add_css_class('gh-card')
        hm_sw = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True)
        hm = Heatmap(d.get('weeks') or [])
        hm_sw.set_child(hm)
        card.append(hm_sw)
        foot = Gtk.Box(spacing=8)
        foot.append(_lbl(f'{d.get("contrib_total", 0)} contributions sur les 12 derniers mois', 'gh-legend', 'dim-label', ellipsize=True))
        foot.get_last_child().set_hexpand(True)
        foot.append(_heat_legend())
        card.append(foot)
        ov.append(section('Contributions', card))
        dlg._gh['heatmap'] = hm

        # langages
        langs = aggregate_languages(repos)
        if langs:
            lc = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            lc.add_css_class('card')
            lc.add_css_class('gh-card')
            lc.append(LangBar(langs))
            fb = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=18, row_spacing=6,
                             max_children_per_line=6, homogeneous=False)
            for name, pct, col in langs:
                it = Gtk.Box(spacing=6)
                it.append(_dot(col))
                it.append(_lbl(name, 'gh-legend'))
                it.append(_lbl(f'{pct:.1f} %'.replace('.', ','), 'gh-pct'))
                fb.append(it)
            lc.append(fb)
            ov.append(section('Langages', lc, 'Part de chaque langage dans le code de tes dépôts (hors forks).'))

        # dépôts récents
        recent = sorted(repos, key=lambda r: -r['pushed'])[:6]
        if recent:
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lb.add_css_class('boxed-list')
            for r in recent:
                lb.append(repo_row(r))
            ov.append(section('Récemment poussés', lb))

        # PR et issues
        items = [('pr', i) for i in d.get('prs') or []] + [('issue', i) for i in d.get('issues') or []]
        items.sort(key=lambda t: -t[1]['updated'])
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class('boxed-list')
        if not items:
            r = _row('Rien d’ouvert', 'Aucune pull request ni issue ouverte qui te concerne.')
            r.add_prefix(Gtk.Image.new_from_icon_name('emblem-ok-symbolic'))
            lb.append(r)
        for kind, i in items[:12]:
            what = ('PR brouillon' if i.get('draft') else 'PR') if kind == 'pr' else 'Issue'
            lb.append(link_row(i['title'], f'{what} #{i["number"]}  ·  {i["repo"]}  ·  {_ago(i["updated"])}', i['url'],
                               'merge-symbolic' if kind == 'pr' else 'dialog-information-symbolic'))
        ov.append(section(f'Pull requests et issues ouvertes  ·  {d.get("prs_total", 0)} PR, {d.get("issues_total", 0)} issues', lb))
        ov.append(_lbl(f'Mis à jour {_ago(d.get("time", 0))}.', 'dim-label', 'gh-legend', xalign=0.5))

    # -- onglet Dépôts
    def render_repos():
        _clear(rp)
        a, d = st['auth'], st['data']
        if a is not None and not a['ok']:
            rp.append(Adw.StatusPage(icon_name='dialog-warning-symbolic', title='Pas connecté à GitHub',
                                     description='Connecte-toi depuis l’onglet « Vue d’ensemble ».'))
            return
        if not d or not d.get('repos'):
            rp.append(error_box(d['error']) if d and d.get('error') else loading_row('Lecture de tes dépôts…'))
            return
        q = st['query']
        repos = [r for r in d['repos'] if not q or q in f'{r["full"]} {r["desc"]} {r["lang"]}'.lower()]
        if not repos:
            rp.append(_lbl('Aucun dépôt ne correspond.', 'dim-label', xalign=0.5))
            return
        n_local = sum(1 for r in repos if (r['full'] or '').lower() in st['clones'])
        groups = [('Dépôts publics', [r for r in repos if not r['private']]),
                  ('Dépôts privés', [r for r in repos if r['private']])]
        for title, rs in groups:
            if not rs:
                continue
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lb.add_css_class('boxed-list')
            for r in rs:
                lb.append(repo_row(r))
            rp.append(section(f'{title}  ·  {len(rs)}', lb))
        hint = (f'{n_local} dépôt{"s" if n_local > 1 else ""} avec un clone local (icône dossier). '
                if st['clones_done'] else 'Recherche des clones locaux… ')
        rp.append(_lbl(hint + 'Clique sur une ligne pour l’ouvrir sur github.com.', 'dim-label', 'gh-legend', xalign=0.5, wrap=True))

    def on_search(_e):
        st['query'] = search.get_text().strip().lower()
        render_repos()
    search.connect('search-changed', on_search)

    # -- onglet Chat GitHub
    def render_chat():
        _clear(ch)
        hero = Gtk.Box(spacing=14)
        hero.add_css_class('gh-hero')
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        col.append(_lbl('Chat GitHub', 'gh-hero-title'))
        col.append(_lbl('Une conversation dédiée à ton GitHub. Claude y utilise gh et git, décrit ce qu’il va pousser '
                        'et te demande avant toute action publique ou irréversible.', 'dim-label', wrap=True))
        col.append(_lbl(f'Dossier : {GITHUB_CHAT_DIR.replace(HOME, "~")}', 'dim-label', 'gh-mono'))
        hero.append(col)
        ob = Gtk.Button(label='Ouvrir le chat', valign=Gtk.Align.CENTER)
        ob.add_css_class('suggested-action')
        ob.add_css_class('pill')
        ob.connect('clicked', lambda _b: chat(None))
        hero.append(ob)
        ch.append(hero)

        g = Adw.PreferencesGroup(title='Actions rapides', description='Démarre le Chat GitHub avec cette demande.')
        for title, icon_name, prompt in QUICK_ACTIONS:
            r = _row(title, prompt, lines=2)
            r.add_prefix(Gtk.Image.new_from_icon_name(icon_name))
            r.add_suffix(Gtk.Image.new_from_icon_name('go-next-symbolic'))
            r.set_activatable(True)
            r.connect('activated', lambda _r, p=prompt: chat(p))
            g.add(r)
        ch.append(g)

        # modifications de Claude
        g = Adw.PreferencesGroup(title='Modifications de Claude sur GitHub',
                                 description='Ce que Claude a noté dans son journal, et tes commits co-écrits avec Claude.')
        jb = Gtk.Button(icon_name='x-office-document-symbolic', tooltip_text='Ouvrir JOURNAL.md', valign=Gtk.Align.CENTER)
        jb.add_css_class('flat')
        jb.set_sensitive(os.path.exists(_journal_path()))
        jb.connect('clicked', lambda _b: open_local(_journal_path(), 'code'))
        g.set_header_suffix(jb)
        journal = read_journal(10)
        jx = Adw.ExpanderRow(title='Journal du Chat GitHub', expanded=bool(journal))
        jx.set_use_markup(False)
        jx.set_subtitle(f'{len(journal)} dernière{"s" if len(journal) > 1 else ""} action{"s" if len(journal) > 1 else ""}'
                        if journal else 'Vide pour l’instant : Claude y notera ses actions.')
        jx.add_prefix(Gtk.Image.new_from_icon_name('document-edit-symbolic'))
        if not journal:
            jx.set_enable_expansion(False)
        for e in journal:
            sub = '  ·  '.join(x for x in (e['date'], e['repo']) if x)
            if e['url']:
                jx.add_row(link_row(e['action'], sub, e['url']))
            else:
                jx.add_row(_row(e['action'], sub))
        g.add(jx)
        d = st['data'] or {}
        commits = d.get('commits') or []
        cx = Adw.ExpanderRow(title='Commits co-écrits avec Claude', expanded=bool(commits))
        cx.set_use_markup(False)
        cx.add_prefix(Gtk.Image.new_from_icon_name('emblem-system-symbolic'))
        if d.get('commits_error'):
            cx.set_subtitle(f'Recherche impossible : {d["commits_error"]}')
            cx.set_enable_expansion(False)
        elif not st['data']:
            cx.set_subtitle('Recherche en cours…')
            cx.set_enable_expansion(False)
        elif not commits:
            cx.set_subtitle('Aucun commit avec « Co-Authored-By: Claude » trouvé.')
            cx.set_enable_expansion(False)
        else:
            repos_n = len({c['repo'] for c in commits})
            cx.set_subtitle(f'{len(commits)} commit{"s" if len(commits) > 1 else ""} récent{"s" if len(commits) > 1 else ""} '
                            f'dans {repos_n} dépôt{"s" if repos_n > 1 else ""}')
            for c in commits[:15]:
                cx.add_row(link_row(c['title'], f'{c["repo"]}  ·  {c["sha"]}  ·  {_ago(c["date"])}', c['url']))
        g.add(cx)
        ch.append(g)

        # synchronisation automatique
        g = Adw.PreferencesGroup(title='Synchronisation automatique',
                                 description='Claude fait régulièrement l’inventaire de tes projets locaux non poussés et '
                                             'te demande avant de pousser quoi que ce soit.')
        sw = Adw.SwitchRow(title='Synchronisation automatique', active=bool(gcfg.get('auto_sync')))
        sw.set_subtitle('Lance le Chat GitHub tout seul à la fréquence choisie')
        combo = Adw.ComboRow(title='Fréquence', model=Gtk.StringList.new([f[1] for f in FREQS]))
        keys = [f[0] for f in FREQS]
        combo.set_selected(keys.index(gcfg.get('sync_freq')) if gcfg.get('sync_freq') in keys else 1)
        combo.set_sensitive(sw.get_active())
        last = gcfg.get('last_sync') or 0
        lr = _row('Dernière synchronisation', _ago(last) if last else 'jamais')
        nb = Gtk.Button(label='Lancer maintenant', valign=Gtk.Align.CENTER)
        lr.add_suffix(nb)

        def on_switch(*_a):
            gcfg['auto_sync'] = sw.get_active()
            combo.set_sensitive(sw.get_active())
            save_cfg()

        def on_freq(*_a):
            i = combo.get_selected()
            if 0 <= i < len(keys):
                gcfg['sync_freq'] = keys[i]
                save_cfg()

        def on_now(_b):
            mark_synced(cfg)
            save_cfg()
            chat(SYNC_PROMPT)
        sw.connect('notify::active', on_switch)
        combo.connect('notify::selected', on_freq)
        nb.connect('clicked', on_now)
        g.add(sw)
        g.add(combo)
        g.add(lr)
        ch.append(g)

    def render_all():
        if not st['alive']:
            return
        render_overview()
        render_repos()
        render_chat()

    # -- chargement
    def set_busy(on):
        st['loading'] = on
        spinner.set_spinning(on)
        spinner.set_visible(on)
        refresh_btn.set_sensitive(not on)

    def refresh(force=False):
        if st['loading']:
            return
        set_busy(True)
        if force:
            st['auth'] = None
            render_overview()

        def work():
            a = check_auth(env)
            data = None
            cached = st['data']
            if a['ok'] and (force or not cached or time.time() - cached.get('time', 0) > CACHE_TTL or cached.get('error')):
                data = fetch_stats(env)
            return a, data

        def done(res):
            set_busy(False)
            if isinstance(res, Exception):
                st['auth'] = {'ok': False, 'login': '', 'error': str(res)}
            else:
                a, data = res
                st['auth'] = a
                if data is not None:
                    if data.get('error') and st['data'] and st['data'].get('repos'):
                        keep = dict(st['data'])
                        keep['error'] = data['error']
                        st['data'] = keep
                    else:
                        st['data'] = data
                        if not data.get('error'):
                            _save_cache(data)
            render_all()
        _bg(work, done, alive)

    def scan_clones():
        paths = []
        try:
            paths = list(project_paths() or [])
        except Exception:
            pass

        def done(res):
            st['clones'] = res if isinstance(res, dict) else {}
            st['clones_done'] = True
            render_overview()
            render_repos()
        _bg(lambda: find_local_clones(paths, env), done, alive)

    refresh_btn.connect('clicked', lambda _b: (refresh(force=True), scan_clones()))
    spinner.set_visible(False)
    render_all()
    refresh()
    scan_clones()
    dlg.present(win)
    return dlg
