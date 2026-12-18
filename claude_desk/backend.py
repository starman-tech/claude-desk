"""Moteur de Claude Desk : pilote le CLI Claude Code, garde l'état des conversations."""
import base64
import hashlib
import json
import mimetypes
import os
import re
import signal
import subprocess
import threading
import time
import traceback
import uuid
from datetime import datetime

from gi.repository import GLib

from . import accounts

HOME = os.path.expanduser('~')
CFG_DIR = os.environ.get('CLAUDE_DESK_CONFIG_DIR') or os.path.join(HOME, '.config', 'claude-desk')
CFG_FILE = os.path.join(CFG_DIR, 'config.json')
CACHE_DIR = os.path.join(HOME, '.cache', 'claude-desk')
PROJECTS_DIR = os.path.join(HOME, '.claude', 'projects')   # compte principal ; voir accounts.projects_dir()
CHATS_DIR = os.path.join(HOME, 'Claude', 'Chats')   # un dossier par chat « sans projet »
IDLE_PROC_S = 10 * 60   # un processus claude inactif (~300 Mo) est libéré au bout de 10 min ; il repart au message suivant
MAX_EVENTS = 800
IMAGE_MAX_BYTES = 3_700_000

# Liste de secours ; la vraie liste vient de Claude Code (requête « initialize »)
FALLBACK_MODELS = [
    {'value': 'default', 'displayName': 'Par défaut (recommandé)', 'description': '', 'supportedEffortLevels': ['low', 'medium', 'high', 'xhigh', 'max']},
    {'value': 'opus', 'displayName': 'Opus', 'description': '', 'supportedEffortLevels': ['low', 'medium', 'high', 'xhigh', 'max']},
    {'value': 'sonnet', 'displayName': 'Sonnet', 'description': '', 'supportedEffortLevels': ['low', 'medium', 'high', 'xhigh', 'max']},
    {'value': 'haiku', 'displayName': 'Haiku', 'description': '', 'supportedEffortLevels': ['low', 'medium', 'high', 'xhigh', 'max']},
]
MODELS = [('', 'Par défaut'), ('opus', 'Opus'), ('sonnet', 'Sonnet'), ('haiku', 'Haiku')]
EFFORTS = [('', 'Auto'), ('low', 'Faible'), ('medium', 'Moyenne'), ('high', 'Élevée'), ('xhigh', 'Très élevée'), ('max', 'Maximale')]
LOCAL_COMMANDS = [
    {'name': 'clear', 'description': 'Nouvelle conversation dans ce projet (repart de zéro)', 'argumentHint': ''},
    {'name': 'model', 'description': 'Choisir le modèle et l’effort', 'argumentHint': ''},
]
DEFAULT_COMMANDS = [
    {'name': 'compact', 'description': 'Résume la conversation pour libérer du contexte', 'argumentHint': '[consignes]'},
    {'name': 'context', 'description': 'Affiche l’utilisation du contexte', 'argumentHint': ''},
    {'name': 'cost', 'description': 'Coût et durée de la session', 'argumentHint': ''},
    {'name': 'init', 'description': 'Crée un CLAUDE.md pour ce projet', 'argumentHint': ''},
    {'name': 'review', 'description': 'Relecture de code', 'argumentHint': ''},
]


APPEND_PROMPT = """You are running inside Claude Desk, a native desktop app (GTK) used as a graphical front-end for Claude Code instead of a terminal. Your replies are rendered as Markdown, with these extra capabilities:
- Showing images: put an image on its own line as Markdown, e.g. ![short description](/absolute/path/to/image.png). Local files and https URLs work. You can create images (charts, plots, rendered diagrams, screenshots) and show them this way. Images the user attaches are sent to you directly.
- Interactive mini-interfaces: a fenced code block whose language is `ui` and whose content is JSON is rendered as a native form inside the chat. When the user submits it, you receive their answers as a new user message. Schema: {"title": str, "text": str, "fields": [...], "buttons": [str]} (all optional except fields). Input fields: {"type":"choice","id","label","options":[str],"multiple":bool,"value":str} | {"type":"text","id","label","placeholder","multiline":bool,"value"} | {"type":"number","id","label","min","max","step","value"} | {"type":"slider","id","label","min","max","step","value"} | {"type":"toggle","id","label","value":bool}. Display-only items: {"type":"stat","label","value"} (key figures, shown side by side), {"type":"progress","label","value":0..1}, {"type":"note","text"}, {"type":"image","path","label"}, {"type":"table","label","columns":[str],"rows":[[...]]}, and native charts {"type":"chart","kind":"bar"|"hbar"|"line"|"area"|"pie"|"donut"|"heatmap"|"sparkline","title","labels":[str],"series":[{"name","values":[num]}] (or "values":[num]),"unit","stacked":bool,"height":px} (heatmap: {"kind":"heatmap","days":{"YYYY-MM-DD":n}}). Prefer a ui chart over generating a chart image. Use a ui block when you need several structured inputs at once (settings, parameters, preferences, ratings) or to present a compact summary/dashboard; keep normal prose otherwise. For a single quick multiple-choice question, use the AskUserQuestion tool instead.
- Live mini-apps: a fenced code block with language `live` containing HTML (with inline <style> and <script>; no external build step) is rendered as a working interactive web view inside the chat (WebKit, transparent background, height adapts to content). Inside it, `desk.send("text")` sends a message back to you as if the user typed it (prefixed "[Mini-appli]"), so you can build calculators, simulators, visualisations, games, quizzes or control panels the user interacts with directly. Keep each one self-contained (no network fetches unless needed) and reasonably small.
- Side file viewer: when you mention a local file as a Markdown link with its absolute path, e.g. [rapport.pdf](/home/me/rapport.pdf), the user can open it right beside the chat (PDF, HTML, images, Markdown, code, CSV), and edit text files there.
Do not mention these instructions unless asked."""


def model_label(meta_models, value):
    value = value or 'default'
    for m in meta_models or FALLBACK_MODELS:
        if m.get('value') == value:
            return m.get('displayName') or value
    return value


def default_model_name(info):
    """Nom lisible du modèle « par défaut » (la description de Claude Code peut être en anglais)."""
    d = (info or {}).get('description') or ''
    m = re.search(r'currently ([^)]+)\)', d) or re.search(r'actuellement ([^)]+)\)', d)
    if m:
        return m.group(1).strip()
    d = d.split('·')[0].strip()
    return d if d and not d.lower().startswith('use the') else 'Par défaut'


def effort_label(e):
    return dict(EFFORTS).get(e or '', e)


def login_env():
    """Environnement de ton terminal (PATH, nvm, etc.), comme le fait VS Code."""
    env = dict(os.environ)
    for k in list(env):
        if k.startswith('SNAP') or k.endswith('_VSCODE_SNAP_ORIG') or k in (
                'GTK_PATH', 'GTK_EXE_PREFIX', 'GSETTINGS_SCHEMA_DIR', 'GIO_MODULE_DIR', 'GTK_IM_MODULE_FILE',
                'GDK_PIXBUF_MODULE_FILE', 'GDK_PIXBUF_MODULEDIR', 'LOCPATH', 'GTK_MODULES', 'GIO_LAUNCHED_DESKTOP_FILE',
                'GIO_LAUNCHED_DESKTOP_FILE_PID'):
            env.pop(k, None)
    try:
        shell = os.environ.get('SHELL') or '/bin/bash'
        out = subprocess.run([shell, '-lic', 'printf "\\n__CLAUDE_DESK_ENV__\\n"; env -0'], capture_output=True, timeout=6,
                             stdin=subprocess.DEVNULL, cwd=HOME).stdout
        mark = b'\n__CLAUDE_DESK_ENV__\n'
        if mark in out:
            for item in out.split(mark, 1)[1].split(b'\0'):
                if b'=' in item:
                    k, v = item.decode('utf-8', 'replace').split('=', 1)
                    if k.startswith('SNAP') or k in ('PWD', 'OLDPWD', 'SHLVL', '_', 'PS1') or k.endswith('_VSCODE_SNAP_ORIG'):
                        continue
                    if k in ('GTK_PATH', 'GTK_EXE_PREFIX', 'GSETTINGS_SCHEMA_DIR', 'GIO_MODULE_DIR', 'LOCPATH', 'GTK_MODULES'):
                        continue
                    env[k] = v
    except Exception:
        pass
    local_bin = os.path.join(HOME, '.local/bin')
    if local_bin not in env.get('PATH', '').split(':'):
        env['PATH'] = local_bin + ':' + env.get('PATH', '')
    env.pop('CLAUDE_DESK_TEST', None)
    env.pop('CLAUDE_DESK_APPID', None)
    env.pop('CLAUDE_DESK_CONFIG_DIR', None)
    return env


def diff_data(name, inp):
    """Données de diff pour les outils qui modifient des fichiers."""
    inp = inp or {}
    if name == 'Edit':
        return {'path': inp.get('file_path', ''), 'hunks': [[inp.get('old_string', ''), inp.get('new_string', '')]]}
    if name == 'MultiEdit':
        return {'path': inp.get('file_path', ''), 'hunks': [[e.get('old_string', ''), e.get('new_string', '')] for e in inp.get('edits') or []]}
    if name == 'Write':
        return {'path': inp.get('file_path', ''), 'hunks': [['', inp.get('content', '')]], 'new': True}
    return None
MODES = [
    ('default', 'Demander', 'Claude demande avant chaque action sensible'),
    ('acceptEdits', 'Modifs auto', 'Modifie les fichiers sans demander, demande pour le reste'),
    ('auto', 'Auto', 'Claude décide seul de ce qui est sûr'),
    ('plan', 'Plan d’abord', 'Propose un plan à valider avant d’agir'),
    ('bypassPermissions', 'Accès total', 'Agit sans jamais demander'),
]
STATUS = {'idle': 'Prêt', 'running': 'Travaille', 'waiting': 'Attend ta réponse', 'error': 'Erreur'}


def find_claude():
    for p in (os.path.join(HOME, '.local/bin/claude'), '/usr/local/bin/claude', '/usr/bin/claude'):
        if os.path.exists(p):
            return p
    return 'claude'


CLAUDE_BIN = find_claude()


def encode_cwd(p):
    return re.sub(r'[^a-zA-Z0-9]', '-', p)


def short(s, n=120):
    s = re.sub(r'\s+', ' ', str(s or '')).strip()
    return s if len(s) <= n else s[:n - 1] + '…'


def rel(cwd, p):
    p = p or ''
    return p[len(cwd) + 1:] if cwd and p.startswith(cwd + '/') else p


def tilde(p):
    return '~' + p[len(HOME):] if p.startswith(HOME) else p


def describe_tool(name, i, cwd):
    """-> (catégorie, libellé lisible, commande éventuelle)"""
    i = i or {}
    if name == 'Read':
        return 'read', f"Lit {rel(cwd, i.get('file_path'))}", None
    if name == 'Write':
        return 'write', f"Crée {rel(cwd, i.get('file_path'))}", None
    if name in ('Edit', 'MultiEdit'):
        return 'edit', f"Modifie {rel(cwd, i.get('file_path'))}", None
    if name == 'NotebookEdit':
        return 'edit', f"Modifie {rel(cwd, i.get('notebook_path'))}", None
    if name == 'Bash':
        d = i.get('description')
        return 'term', short(d, 90) if d else f"Commande : {short(i.get('command'), 80)}", i.get('command')
    if name == 'Grep':
        return 'search', f"Cherche « {short(i.get('pattern'), 50)} »", None
    if name == 'Glob':
        return 'search', f"Liste {short(i.get('pattern'), 60)}", None
    if name == 'WebSearch':
        return 'web', f"Recherche web : {short(i.get('query'), 70)}", None
    if name == 'WebFetch':
        return 'web', f"Lit {short(i.get('url'), 70)}", None
    if name == 'Skill':
        return 'other', f"Compétence {i.get('skill', '')}", None
    if name == 'ToolSearch':
        return 'other', 'Charge des outils', None
    if name == 'TodoWrite':
        return 'list', 'Met à jour la liste de tâches', None
    if name == 'AskUserQuestion':
        return 'ask', 'Te pose une question', None
    if name == 'ExitPlanMode':
        return 'list', 'Propose un plan', None
    if name.startswith('mcp__'):
        parts = name.split('__')
        srv = (parts[1] if len(parts) > 1 else '').replace('claude_ai_', '').replace('_', ' ')
        tool = (parts[2] if len(parts) > 2 else '').replace('-', ' ').replace('_', ' ')
        return 'plug', f"{srv} · {tool}", None
    return 'other', name, None


IMG_EXT = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg')
_MD_IMG = re.compile(r'!\[[^\]]*\]\(([^)\s]+)')
_PATH_IMG = re.compile(r"(?:^|[\s'\"=])((?:/|~/)[^\s'\"<>|;&]+\.(?:png|jpe?g|gif|webp))", re.I)
SHOTS_DIR = os.path.join(CACHE_DIR, 'shots')


def save_image_block(b):
    """Image renvoyée par un outil (capture d'écran MCP, navigateur…) : enregistrée pour la galerie."""
    src = b.get('source') or {}
    if src.get('type') != 'base64' or not src.get('data'):
        return None
    ext = {'image/jpeg': '.jpg', 'image/gif': '.gif', 'image/webp': '.webp'}.get(src.get('media_type'), '.png')
    data = src['data']
    name = hashlib.sha1(data[:4096].encode() + str(len(data)).encode()).hexdigest()[:16] + ext
    path = os.path.join(SHOTS_DIR, name)
    if not os.path.exists(path):
        try:
            os.makedirs(SHOTS_DIR, exist_ok=True)
            with open(path, 'wb') as f:
                f.write(base64.b64decode(data))
        except Exception:
            return None
    return path


def images_in(name, inp, cwd):
    """Images qu'un appel d'outil regarde ou produit : [(chemin, étiquette)]."""
    inp = inp or {}
    out = []
    if name == 'Read' and str(inp.get('file_path', '')).lower().endswith(IMG_EXT):
        out.append((inp['file_path'], 'regardée'))
    elif name == 'Write' and str(inp.get('file_path', '')).lower().endswith(IMG_EXT):
        out.append((inp['file_path'], 'créée'))
    elif name == 'Bash':
        for m in _PATH_IMG.finditer(inp.get('command') or ''):
            out.append((os.path.expanduser(m.group(1)), 'commande'))
    return out


_ROOTS = {}
_ROOT_MARKS = ('.git', 'package.json', 'pyproject.toml', 'Cargo.toml', 'go.mod', 'platformio.ini', 'CMakeLists.txt', 'CLAUDE.md')


def project_root(path):
    """Dossier « projet » d'un fichier : le premier parent qui ressemble à un projet (.git, package.json…),
    sinon son dossier. None pour ce qui n'est pas du travail (~/.claude, /tmp, le dossier personnel lui-même)."""
    if not path or not path.startswith('/'):
        return None
    if path.startswith((os.path.join(HOME, '.claude') + '/', '/tmp/', '/proc/', '/dev/', '/usr/', '/etc/')):
        return None
    d = path if os.path.isdir(path) else os.path.dirname(path)
    if d in _ROOTS:
        return _ROOTS[d]
    cur, found = d, None
    while cur and cur not in ('/', HOME) and cur.startswith(HOME + '/'):
        if any(os.path.exists(os.path.join(cur, m)) for m in _ROOT_MARKS):
            found = cur
            break
        cur = os.path.dirname(cur)
    res = found or (d if d not in ('/', HOME) else None)
    _ROOTS[d] = res
    return res


_CD = re.compile(r'(?:^|[;&|]\s*|\s)cd\s+("?)(~?/[^\s;&|"]+)\1')


def touched_paths(name, inp):
    """Chemins qu'un appel d'outil touche (pour savoir où Claude travaille vraiment)."""
    inp = inp or {}
    out = []
    for k in ('file_path', 'notebook_path', 'path'):
        if isinstance(inp.get(k), str):
            out.append(inp[k])
    if name == 'Bash':
        out += [m.group(2) for m in _CD.finditer(inp.get('command') or '')]
    return [os.path.expanduser(p) for p in out]


def is_agent_tool(n):
    return n in ('Agent', 'Task')


FILE_TOOLS = {'Write': 'file_path', 'Edit': 'file_path', 'MultiEdit': 'file_path', 'NotebookEdit': 'notebook_path'}


def result_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return '\n'.join(b.get('text', '') if b.get('type') == 'text' else ('[image]' if b.get('type') == 'image' else '')
                         for b in c if isinstance(b, dict))
    return ''


def is_injected(t):
    return bool(re.match(r'^\s*<[a-z_-]+[\s>]', t or '', re.I)) or (t or '').lstrip().startswith('Caveat:')


# ---------------------------------------------------------------- pièces jointes

def attachment_for(path):
    mime = mimetypes.guess_type(path)[0] or 'application/octet-stream'
    kind = 'image' if mime in ('image/png', 'image/jpeg', 'image/gif', 'image/webp') else 'file'
    return {'path': path, 'name': os.path.basename(path), 'mime': mime, 'kind': kind}


def image_block(att):
    data = open(att['path'], 'rb').read()
    mime = att['mime']
    if len(data) > IMAGE_MAX_BYTES:  # trop lourde pour l'API : on la réduit
        from gi.repository import GdkPixbuf
        pb = GdkPixbuf.Pixbuf.new_from_file(att['path'])
        w, h = pb.get_width(), pb.get_height()
        scale = min(1.0, 1800 / max(w, h))
        pb = pb.scale_simple(max(1, int(w * scale)), max(1, int(h * scale)), GdkPixbuf.InterpType.BILINEAR)
        ok, data = pb.save_to_bufferv('jpeg', ['quality'], ['85'])
        mime = 'image/jpeg'
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': mime, 'data': base64.b64encode(data).decode()}}


# ---------------------------------------------------------------- configuration

def load_cfg():
    c = {}
    try:
        with open(CFG_FILE) as f:
            c = json.load(f)
    except Exception:
        pass
    c.setdefault('projects', [])
    c.setdefault('keepAwake', False)
    c.setdefault('defaultModel', '')
    c.setdefault('defaultMode', 'default')
    c.setdefault('runInBackground', True)
    c.setdefault('notifications', True)
    c.setdefault('defaultEffort', '')
    c.setdefault('meta', {})
    c.setdefault('titles', {})
    c.pop('token', None)
    return c


# ---------------------------------------------------------------- session

class Session:
    def __init__(self, hub, cwd, model=None, mode=None, resume=None):
        self.hub = hub
        self.id = str(uuid.uuid4())
        self.cwd = cwd
        self.model = hub.cfg['defaultModel'] if model is None else model
        self.mode = mode or hub.cfg['defaultMode']
        self.effort = hub.cfg.get('defaultEffort', '')
        self.commands = None
        self.ctx_tokens = 0
        self.ctx_window = 0
        self.restart_after_turn = False
        self.claude_id = resume
        self.title = 'Nouvelle conversation'
        self.status = 'idle'
        self.activity = ''
        self.proc = None
        self.events = []
        self.agents = {}
        self.files = []
        self.todos = None
        self.perms = {}
        self.cost = 0.0
        self.cost_base = 0.0
        self.created = time.time()
        self.last_active = time.time()
        self.turn_start = None
        self.streamed = set()
        self.text_by_key = {}
        self.cur_msg = None
        self.stderr = ''
        self.tool_owner = {}
        self.stopping = False
        self.real_model = None
        self.loading = False
        self.account = hub.cfg.get('account') or 'default'   # compte Claude de cette conversation
        self.images = []        # [{'path', 'how', 'ts'}] : tout ce que Claude a regardé, montré ou produit
        self.workdir = None     # dossier où Claude travaille vraiment (d'après les fichiers qu'il touche)
        self.recent_roots = []
        self.pending_imgs = {}  # id d'outil -> images à vérifier quand il a fini

    # -- utilitaires
    @property
    def busy(self):
        return self.status in ('running', 'waiting')

    def changed(self):
        self.last_active = time.time()
        self.hub.emit('session', self)
        self.hub.update_awake()

    def set_status(self, st=None, activity=None):
        if st is None or st == self.status:
            # simple changement d'activité (« Rédige… », « Lit x ») : mise à jour légère, sans tout reconstruire
            if activity is not None and activity != self.activity:
                self.activity = activity
                self.last_active = time.time()
                self.hub.emit('activity', self)
            return
        self.status = st
        if activity is not None:
            self.activity = activity
        self.changed()

    def emit(self, ev):
        ev.setdefault('ts', time.time())
        self.events.append(ev)
        if len(self.events) > MAX_EVENTS:
            del self.events[:len(self.events) - MAX_EVENTS]
        self.hub.emit('event', self, ev)

    def touch(self, path, quiet=False):
        """Note un chemin touché ; le dossier de travail est le projet le plus touché parmi les 40 derniers."""
        root = project_root(path)
        if not root:
            return
        self.recent_roots = (self.recent_roots + [root])[-40:]
        counts = {}
        for r in self.recent_roots:
            counts[r] = counts.get(r, 0) + 1
        best = max(counts, key=lambda r: (counts[r], self.recent_roots[::-1].index(r) * -1))
        if best != self.workdir:
            self.workdir = best
            if not quiet:
                self.hub.emit('workdir', self)

    def add_image(self, path, how):
        if not path:
            return
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.normpath(os.path.join(self.cwd, path))
        if any(i['path'] == path for i in self.images) or not os.path.isfile(path):
            return
        self.images.append({'path': path, 'how': how, 'ts': time.time()})
        self.hub.emit('images', self)

    def add_file(self, f):
        if f and f not in self.files:
            self.files.append(f)

    def write(self, obj):
        p = self.proc
        if not p or p.stdin.closed:
            return
        try:
            p.stdin.write((json.dumps(obj) + '\n').encode())
            p.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    # -- processus
    def start(self):
        args = [CLAUDE_BIN, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                '--include-partial-messages', '--permission-prompt-tool', 'stdio', '--permission-mode', self.mode or 'default']
        if self.mode == 'bypassPermissions':
            args.append('--allow-dangerously-skip-permissions')
        if self.model and self.model != 'default':
            args += ['--model', self.model]
        if self.effort:
            args += ['--effort', self.effort]
        extra = ''
        if self.hub.context_provider:
            try:
                extra = self.hub.context_provider(self) or ''
            except Exception:
                traceback.print_exc()
        args += ['--setting-sources', 'user,project,local', '--thinking-display', 'summarized',
                 '--append-system-prompt', APPEND_PROMPT + extra]
        if self.claude_id:
            args += ['--resume', self.claude_id]
        env = accounts.env_for(self.hub.cfg, self.account, self.hub.env())
        try:
            p = subprocess.Popen(args, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env, start_new_session=True)
        except Exception as e:
            self.emit({'k': 'error', 'text': f"Impossible de lancer Claude : {e}"})
            self.set_status('error', '')
            return False
        self.proc = p
        self.stderr = ''
        self.cost_base = self.cost
        self.stopping = False
        threading.Thread(target=self._read_out, args=(p,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(p,), daemon=True).start()
        self.init_req = 'init-' + uuid.uuid4().hex[:8]
        self.write({'type': 'control_request', 'request_id': self.init_req, 'request': {'subtype': 'initialize'}})
        return True

    def _read_out(self, p):
        for raw in p.stdout:
            raw = raw.strip()
            if not raw:
                continue
            try:
                e = json.loads(raw)
            except Exception:
                continue
            GLib.idle_add(self._dispatch, p, e)
        code = p.wait()
        GLib.idle_add(self._on_exit, p, code)

    def _read_err(self, p):
        for raw in p.stderr:
            self.stderr = (self.stderr + raw.decode('utf-8', 'replace'))[-4000:]

    def _dispatch(self, p, e):
        if p is self.proc:
            try:
                self.handle(e)
            except Exception:
                traceback.print_exc()
        return False

    def _on_exit(self, p, code):
        if p is not self.proc:
            return False
        self.proc = None
        for req in list(self.perms):
            self.emit({'k': 'perm_done', 'reqId': req, 'decision': 'cancel'})
        self.perms.clear()
        if code not in (0, -15, 143) and not self.stopping:
            self.emit({'k': 'error', 'text': f"Claude s’est arrêté (code {code}). {short(self.stderr, 400)}"})
            self.finish_agents('stopped')
            self.set_status('error', '')
        elif self.busy:
            self.finish_agents('stopped')
            self.turn_start = None
            self.set_status('idle', '')
        else:
            self.changed()
        self.stopping = False
        return False

    def _kill(self, p):
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except Exception:
            try:
                p.terminate()
            except Exception:
                pass

    # -- actions
    def send(self, text, attachments=()):
        text = text.strip()
        if not text and not attachments:
            return
        if not self.proc and not self.start():
            return
        if self.title == 'Nouvelle conversation':
            self.title = short(text or attachments[0]['name'], 60)
        content = []
        files = []
        for a in attachments:
            if a['kind'] == 'image':
                self.add_image(a['path'], 'jointe')
                try:
                    content.append(image_block(a))
                    continue
                except Exception:
                    pass
            files.append(a['path'])
        full = text
        if files:
            full += ('\n\n' if full else '') + 'Fichiers joints :\n' + '\n'.join(f'- {f}' for f in files)
        if full:
            content.append({'type': 'text', 'text': full})
        self.emit({'k': 'user', 'text': text, 'attachments': list(attachments)})
        self.write({'type': 'user', 'message': {'role': 'user', 'content': content}})
        if not self.busy:
            self.turn_start = time.time()
        self.set_status('running', 'Réflexion…')

    def stop(self):
        p = self.proc
        if not p:
            return
        self.stopping = True
        self.write({'type': 'control_request', 'request_id': str(uuid.uuid4()), 'request': {'subtype': 'interrupt'}})

        def force():
            if self.proc is p and self.status == 'running':
                self._kill(p)
            return False
        GLib.timeout_add_seconds(5, force)

    def release(self):
        p = self.proc
        if not p:
            return
        self.stopping = True
        try:
            p.stdin.close()
        except Exception:
            pass

        def force():
            if self.proc is p:
                self._kill(p)
            return False
        GLib.timeout_add_seconds(4, force)

    def kill(self):
        if self.proc:
            self.stopping = True
            self._kill(self.proc)

    def apply_settings(self, model=None, mode=None, effort=None):
        changed = (model is not None and model != self.model) or (mode is not None and mode != self.mode) \
            or (effort is not None and effort != self.effort)
        effort_changed = effort is not None and effort != self.effort
        if model is not None:
            self.model = model
        if mode is not None:
            self.mode = mode
        if effort is not None:
            self.effort = effort
        if not changed:
            return
        if self.proc and not self.busy:
            self.release()  # relancé avec les nouveaux réglages au prochain message
        elif self.proc:
            if effort_changed:
                self.restart_after_turn = True
            if mode is not None:
                self.write({'type': 'control_request', 'request_id': str(uuid.uuid4()),
                            'request': {'subtype': 'set_permission_mode', 'mode': mode}})
            if model is not None:
                self.write({'type': 'control_request', 'request_id': str(uuid.uuid4()),
                            'request': {'subtype': 'set_model', 'model': model or 'default'}})
        self.changed()

    def answer(self, req_id, decision, answers=None, message=None):
        req = self.perms.pop(req_id, None)
        if req is None:
            return False
        if decision == 'deny':
            resp = {'behavior': 'deny', 'message': message or "L’utilisateur a refusé cette action."}
        else:
            inp = dict(req['input'] or {})
            if answers:
                inp['answers'] = answers
            resp = {'behavior': 'allow', 'updatedInput': inp}
            if decision == 'always' and req.get('suggestions'):
                resp['updatedPermissions'] = req['suggestions']
        self.write({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': req_id, 'response': resp}})
        self.emit({'k': 'perm_done', 'reqId': req_id, 'decision': decision})
        self.set_status('waiting' if self.perms else 'running', 'Attend ta réponse' if self.perms else 'Reprend…')
        return True

    def finish_agents(self, status):
        for a in self.agents.values():
            if a['status'] == 'running':
                a['status'] = status
                a['ended'] = time.time()
                self.hub.emit('agent', self, a)

    def agent_for(self, parent):
        a = self.agents.get(parent)
        if a:
            return a
        owner = self.tool_owner.get(parent)
        return self.agents.get(owner) if owner else None

    # -- flux du CLI
    def handle(self, e):
        t = e.get('type')
        if t == 'control_response':
            r = e.get('response') or {}
            if r.get('request_id') == getattr(self, 'init_req', None):
                data = r.get('response') or {}
                if data.get('commands'):
                    self.commands = data['commands']
                self.hub.update_meta(data)
                self.changed()
            return
        if t == 'system':
            st = e.get('subtype') or ''
            if st == 'init':
                self.claude_id = e.get('session_id') or self.claude_id
                if e.get('permissionMode'):
                    self.mode = e['permissionMode']
                self.real_model = e.get('model')
                self.changed()
            elif st == 'status' and e.get('status') == 'compacting':
                self.set_status(activity='Compacte la conversation…')
            elif st.startswith('task_'):
                a = self.agents.get(e.get('tool_use_id') or e.get('task_id'))
                if a:
                    if e.get('description'):
                        a['last'] = short(e['description'], 100)
                    s2 = str(e.get('status') or '')
                    if st == 'task_notification' or re.search(r'complet|fail|stop', s2):
                        a['status'] = 'error' if re.search(r'fail|error', s2) else 'done'
                        a['ended'] = time.time()
                    self.hub.emit('agent', self, a)
        elif t == 'stream_event':
            if e.get('parent_tool_use_id'):
                return
            ev = e.get('event') or {}
            et = ev.get('type')
            if et == 'message_start':
                self.cur_msg = (ev.get('message') or {}).get('id')
            mid = e.get('api_message_id') or self.cur_msg
            if et == 'content_block_start':
                cb = ev.get('content_block') or {}
                if cb.get('type') == 'text':
                    key = f"{mid}:{ev.get('index')}"
                    self.streamed.add(mid)
                    tev = {'k': 'text', 'id': key, 'text': cb.get('text') or ''}
                    self.text_by_key[key] = tev
                    self.emit(tev)
                    self.set_status(activity='Rédige…')
                elif cb.get('type') == 'thinking':
                    key = f"{mid}:{ev.get('index')}"
                    tev = {'k': 'thinking', 'id': key, 'text': cb.get('thinking') or ''}
                    self.text_by_key[key] = tev
                    self.emit(tev)
                    self.set_status(activity='Réflexion…')
                elif cb.get('type') == 'tool_use':
                    self.set_status(activity='Prépare un agent…' if is_agent_tool(cb.get('name')) else 'Prépare une action…')
            elif et == 'content_block_delta' and (ev.get('delta') or {}).get('type') in ('text_delta', 'thinking_delta'):
                tev = self.text_by_key.get(f"{mid}:{ev.get('index')}")
                d = ev['delta']
                piece = d.get('text') if d.get('type') == 'text_delta' else d.get('thinking')
                if tev is not None and piece:
                    tev['text'] += piece
                    self.hub.emit('delta', self, tev)
        elif t == 'assistant':
            m = e.get('message') or {}
            parent = e.get('parent_tool_use_id')
            u = m.get('usage') or {}
            if not parent and u:
                tot = (u.get('input_tokens') or 0) + (u.get('cache_read_input_tokens') or 0) + \
                      (u.get('cache_creation_input_tokens') or 0) + (u.get('output_tokens') or 0)
                if tot:
                    self.ctx_tokens = tot
            for b in m.get('content') or []:
                bt = b.get('type')
                if parent:
                    a = self.agent_for(parent)
                    if not a:
                        continue
                    if bt == 'tool_use':
                        self.tool_owner[b.get('id')] = a['id']
                        a['steps'] += 1
                        a['last'] = describe_tool(b.get('name', ''), b.get('input'), self.cwd)[1]
                        for p in touched_paths(b.get('name', ''), b.get('input')):
                            self.touch(p)
                        fk = FILE_TOOLS.get(b.get('name'))
                        if fk and (b.get('input') or {}).get(fk):
                            self.add_file(b['input'][fk])
                        self.hub.emit('agent', self, a)
                    elif bt == 'text' and (b.get('text') or '').strip():
                        a['last'] = short(b['text'], 100)
                        self.hub.emit('agent', self, a)
                    continue
                if bt == 'text':
                    for src in _MD_IMG.findall(b.get('text') or ''):
                        if not src.startswith(('http://', 'https://')):
                            self.add_image(src[7:] if src.startswith('file://') else src, 'montrée')
                    if m.get('id') not in self.streamed and (b.get('text') or '').strip():
                        self.emit({'k': 'text', 'id': f"{m.get('id')}:{uuid.uuid4().hex[:6]}", 'text': b['text']})
                elif bt == 'tool_use':
                    name, inp = b.get('name', ''), b.get('input') or {}
                    if is_agent_tool(name):
                        a = {'id': b['id'], 'desc': inp.get('description') or 'Agent', 'type': inp.get('subagent_type') or 'general-purpose',
                             'status': 'running', 'started': time.time(), 'ended': None, 'steps': 0, 'last': 'Démarre…',
                             'bg': bool(inp.get('run_in_background'))}
                        self.agents[b['id']] = a
                        self.emit({'k': 'agent', 'id': b['id']})
                        self.hub.emit('agent', self, a)
                        self.set_status(activity=f"Agent : {short(a['desc'], 50)}")
                    else:
                        cat, label, cmd = describe_tool(name, inp, self.cwd)
                        for p in touched_paths(name, inp):
                            self.touch(p)
                        imgs = images_in(name, inp, self.cwd)
                        if imgs:
                            self.pending_imgs[b['id']] = imgs
                        self.emit({'k': 'tool', 'id': b['id'], 'name': name, 'cat': cat, 'label': label,
                                   'input': short(json.dumps(inp, ensure_ascii=False), 2000), 'diff': diff_data(name, inp)})
                        fk = FILE_TOOLS.get(name)
                        if fk and inp.get(fk):
                            self.add_file(inp[fk])
                        if name == 'TodoWrite' and isinstance(inp.get('todos'), list):
                            self.todos = inp['todos']
                        self.set_status(activity=label)
        elif t == 'user':
            if e.get('parent_tool_use_id'):
                return
            c = (e.get('message') or {}).get('content')
            if not isinstance(c, list):
                return
            for b in c:
                if b.get('type') != 'tool_result':
                    continue
                tid = b.get('tool_use_id')
                a = self.agents.get(tid)
                txt = result_text(b.get('content'))
                if a:
                    if a['bg'] and re.search(r'launched|background|async', txt, re.I) and not b.get('is_error'):
                        a['last'] = 'Tourne en arrière-plan'
                    else:
                        a['status'] = 'error' if b.get('is_error') else 'done'
                        a['ended'] = time.time()
                        a['result'] = short(txt, 300)
                    self.hub.emit('agent', self, a)
                else:
                    for path, how in self.pending_imgs.pop(tid, []):
                        self.add_image(path, how)
                    if isinstance(b.get('content'), list):
                        for blk in b['content']:
                            if isinstance(blk, dict) and blk.get('type') == 'image':
                                self.add_image(save_image_block(blk), 'capture')
                    self.emit({'k': 'tool_done', 'id': tid, 'ok': not b.get('is_error'), 'out': short(txt, 2000)})
        elif t == 'control_request':
            r = e.get('request') or {}
            if r.get('subtype') == 'can_use_tool':
                tool = r.get('tool_name', '')
                cat, label, cmd = describe_tool(tool, r.get('input'), self.cwd)
                self.perms[e['request_id']] = {'input': r.get('input'), 'suggestions': r.get('permission_suggestions')}
                reason = r.get('decision_reason')
                self.emit({'k': 'perm', 'reqId': e['request_id'], 'tool': tool, 'label': label, 'cmd': cmd,
                           'diff': diff_data(tool, r.get('input')),
                           'reason': reason if isinstance(reason, str) else '', 'input': r.get('input') or {},
                           'canAlways': bool(r.get('permission_suggestions'))})
                ask = tool == 'AskUserQuestion'
                self.set_status('waiting', 'Te pose une question' if ask else 'Attend ton autorisation')
                self.hub.emit('notify', self, 'Claude te pose une question' if ask else f"Autorisation demandée : {label}", 'attention')
            else:
                self.write({'type': 'control_response', 'response': {'subtype': 'error', 'request_id': e.get('request_id'),
                                                                     'error': 'non pris en charge'}})
        elif t == 'result':
            ok = e.get('subtype') == 'success' and not e.get('is_error')
            if isinstance(e.get('total_cost_usd'), (int, float)):
                self.cost = self.cost_base + e['total_cost_usd']
            mu = e.get('modelUsage') or {}
            wins = [v.get('contextWindow') for v in mu.values() if isinstance(v, dict) and v.get('contextWindow')]
            if wins:
                self.ctx_window = max(wins)
            if e.get('local_command') or str(e.get('result') or '').startswith('## Context Usage'):
                m = re.search(r'Tokens:\*\*\s*([\d.]+)k\s*/\s*([\d.]+)(k|m)', str(e.get('result') or ''))
                if m:
                    self.ctx_tokens = int(float(m.group(1)) * 1000)
            dur = (time.time() - self.turn_start) if self.turn_start else (e.get('duration_ms') or 0) / 1000
            self.emit({'k': 'result', 'ok': ok, 'dur': dur, 'err': '' if ok else short(e.get('result') or e.get('subtype'), 300)})
            for a in self.agents.values():
                if a['status'] == 'running' and not a['bg']:
                    a['status'] = 'done'
                    a['ended'] = time.time()
                    self.hub.emit('agent', self, a)
            self.perms.clear()
            self.turn_start = None
            self.stopping = False
            self.set_status('idle', '')
            if self.restart_after_turn:
                self.restart_after_turn = False
                self.release()
            if dur > 15:
                self.hub.emit('notify', self, 'Terminé' if ok else 'Arrêté avec une erreur', 'done')
        elif t == 'rate_limit_event':
            w = (e.get('rate_limit_info') or {}).get('unifiedWindows')
            if w:
                self.hub.usage = {k: {'pct': v.get('utilization') or 0, 'resetsAt': v.get('resetsAt')} for k, v in w.items()}
                self.hub.emit('global')


# ---------------------------------------------------------------- historique

def _read_head(path, n):
    with open(path, 'rb') as f:
        return f.read(n).decode('utf-8', 'replace')


def _read_tail(path, n):
    with open(path, 'rb') as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        return f.read().decode('utf-8', 'replace')


def _first_prompt(text):
    for line in text.split('\n'):
        if '"type":"user"' not in line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get('isSidechain') or d.get('isMeta'):
            continue
        c = (d.get('message') or {}).get('content')
        parts = [c] if isinstance(c, str) else [b.get('text', '') for b in (c or []) if isinstance(b, dict) and b.get('type') == 'text']
        for p in parts:
            if p and not is_injected(p):
                return p
    return ''


def _json_str(raw):
    try:
        return json.loads(f'"{raw}"')
    except Exception:
        return raw


def list_history(cwd):
    d = os.path.join(accounts.projects_dir(), encode_cwd(cwd))
    try:
        names = [n for n in os.listdir(d) if n.endswith('.jsonl')]
    except OSError:
        return []
    items = []
    for n in names:
        f = os.path.join(d, n)
        try:
            st = os.stat(f)
        except OSError:
            continue
        if st.st_size > 200:
            items.append((st.st_mtime, f, n[:-6]))
    items.sort(reverse=True)
    out = []
    for mtime, f, sid in items[:60]:
        title = ''
        try:
            tail = _read_tail(f, 96 * 1024)
            m = re.findall(r'"aiTitle":"((?:[^"\\]|\\.)*)"', tail)
            if m:
                title = _json_str(m[-1])
            if not title:
                m = re.findall(r'"lastPrompt":"((?:[^"\\]|\\.)*)"', tail)
                if m:
                    title = _json_str(m[-1])
            if not title:
                title = _first_prompt(_read_head(f, 256 * 1024))
        except Exception:
            pass
        out.append({'id': sid, 'title': short(TITLES.get(sid) or title or 'Conversation', 70), 'mtime': mtime})
    return out


TITLES = {}


def is_chat(cwd):
    return bool(cwd) and os.path.dirname(cwd) == CHATS_DIR


def list_chats():
    """Chats sans projet : un dossier par chat dans ~/Claude/Chats."""
    out = []
    try:
        names = os.listdir(CHATS_DIR)
    except OSError:
        return out
    for n in names:
        d = os.path.join(CHATS_DIR, n)
        if not os.path.isdir(d):
            continue
        hist = list_history(d)
        if not hist:
            try:
                if not os.listdir(d):
                    os.rmdir(d)  # chat jamais utilisé et vide
            except OSError:
                pass
            continue
        h = hist[0]
        out.append({'path': d, 'id': h['id'], 'title': h['title'], 'mtime': h['mtime']})
    out.sort(key=lambda x: -x['mtime'])
    return out


def load_transcript(s, sid):
    f = os.path.join(accounts.projects_dir(getattr(s, 'account_dir', None)), encode_cwd(s.cwd), sid + '.jsonl')
    size = os.path.getsize(f)
    text = _read_tail(f, 8 * 1024 * 1024) if size > 8 * 1024 * 1024 else open(f, encoding='utf-8', errors='replace').read()
    evs = []
    img_list = []
    title = None
    for line in text.split('\n'):
        if not line.startswith('{'):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get('isSidechain') or d.get('isMeta'):
            continue
        ts = None
        if d.get('timestamp'):
            try:
                ts = datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp()
            except Exception:
                ts = None
        typ = d.get('type')
        if typ == 'user':
            c = (d.get('message') or {}).get('content')
            if isinstance(c, str):
                if not is_injected(c):
                    evs.append({'k': 'user', 'text': c, 'ts': ts, 'attachments': []})
                continue
            if not isinstance(c, list):
                continue
            texts = [b.get('text', '') for b in c if b.get('type') == 'text' and not is_injected(b.get('text', ''))]
            imgs = sum(1 for b in c if b.get('type') == 'image')
            if texts or imgs:
                evs.append({'k': 'user', 'text': '\n'.join(texts), 'ts': ts,
                            'attachments': [{'name': 'image', 'kind': 'image', 'path': ''}] * imgs})
            for b in c:
                if b.get('type') == 'tool_result':
                    tid = b.get('tool_use_id')
                    if tid in s.agents:
                        a = s.agents[tid]
                        a['status'] = 'error' if b.get('is_error') else 'done'
                        a['ended'] = ts
                    else:
                        evs.append({'k': 'tool_done', 'id': tid, 'ok': not b.get('is_error'), 'out': short(result_text(b.get('content')), 800)})
        elif typ == 'assistant':
            for b in (d.get('message') or {}).get('content') or []:
                if b.get('type') == 'text' and (b.get('text') or '').strip():
                    evs.append({'k': 'text', 'id': f"h{len(evs)}", 'text': b['text'], 'ts': ts})
                    for src in _MD_IMG.findall(b['text']):
                        if not src.startswith(('http://', 'https://')):
                            img_list.append((src[7:] if src.startswith('file://') else src, 'montrée', ts))
                elif b.get('type') == 'tool_use':
                    name, inp = b.get('name', ''), b.get('input') or {}
                    for path, how in images_in(name, inp, s.cwd):
                        img_list.append((path, how, ts))
                    s.touched = (getattr(s, 'touched', []) + touched_paths(name, inp))[-60:]
                    if is_agent_tool(name):
                        s.agents[b['id']] = {'id': b['id'], 'desc': inp.get('description') or 'Agent', 'type': inp.get('subagent_type') or 'general-purpose',
                                             'status': 'done', 'started': ts, 'ended': ts, 'steps': 0, 'last': '', 'bg': False}
                        evs.append({'k': 'agent', 'id': b['id'], 'ts': ts})
                    else:
                        cat, label, cmd = describe_tool(name, inp, s.cwd)
                        evs.append({'k': 'tool', 'id': b['id'], 'name': name, 'cat': cat, 'label': label,
                                    'input': short(json.dumps(inp, ensure_ascii=False), 800), 'ts': ts})
                        fk = FILE_TOOLS.get(name)
                        if fk and inp.get(fk):
                            s.add_file(inp[fk])
        elif typ == 'ai-title' and d.get('aiTitle'):
            title = d['aiTitle']
    seen = set()
    s.images = []
    for path, how, ts in img_list:
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            path = os.path.normpath(os.path.join(s.cwd, path))
        if path not in seen and os.path.isfile(path):
            seen.add(path)
            s.images.append({'path': path, 'how': how, 'ts': ts or 0})
    finished = {e['id'] for e in evs if e['k'] == 'tool_done'}
    evs += [{'k': 'tool_done', 'id': e['id'], 'ok': True, 'out': ''} for e in evs if e['k'] == 'tool' and e['id'] not in finished]
    s.events = evs[-MAX_EVENTS:]
    first = next((e['text'] for e in evs if e['k'] == 'user' and e['text']), '')
    s.title = short(TITLES.get(sid) or title or first or 'Conversation', 60)
    s.events.insert(0, {'k': 'note', 'text': 'Conversation reprise depuis l’historique'})


def discover_projects(known):
    out = []
    try:
        dirs = os.listdir(accounts.projects_dir())
    except OSError:
        return out
    for d in dirs:
        full = os.path.join(accounts.projects_dir(), d)
        try:
            files = [n for n in os.listdir(full) if n.endswith('.jsonl')]
        except OSError:
            continue
        if not files:
            continue
        best = max(files, key=lambda n: os.path.getmtime(os.path.join(full, n)))
        try:
            m = re.search(r'"cwd":"((?:[^"\\]|\\.)*)"', _read_head(os.path.join(full, best), 128 * 1024))
        except Exception:
            continue
        if not m:
            continue
        cwd = _json_str(m.group(1))
        if cwd in known or cwd.startswith('/tmp/') or not os.path.isdir(cwd) or encode_cwd(cwd) != d:
            continue
        out.append({'path': cwd, 'name': os.path.basename(cwd) or cwd, 'mtime': os.path.getmtime(os.path.join(full, best)),
                    'count': len(files)})
    out.sort(key=lambda x: -x['mtime'])
    return out


# ---------------------------------------------------------------- hub

class Hub:
    """État global partagé par l'interface : sessions, réglages, maintien éveillé."""

    def __init__(self):
        self.cfg = load_cfg()
        self.sessions = {}
        self.listeners = []
        self.usage = None
        self.inhibit = None
        self.history = {}
        self._env = None
        self.meta = self.cfg.get('meta') or {}
        TITLES.update(self.cfg.get('titles') or {})
        self.chats = None
        accounts.set_active(accounts.dir_of(self.cfg, self.cfg.get('account')))
        self.context_provider = None   # fn(session) -> texte ajouté au prompt système (carte, journal, historique du projet)
        self.save()
        threading.Thread(target=self._prepare, daemon=True).start()
        GLib.timeout_add_seconds(60, self._maintain)

    def env(self):
        if self._env is None:
            self._env = login_env()
        return dict(self._env)

    def _prepare(self):
        """Au démarrage : récupère l'environnement du terminal et la liste des modèles/commandes."""
        self._env = login_env()
        try:
            aid = self.cfg.get('account') or 'default'
            p = subprocess.Popen([CLAUDE_BIN, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
                                  '--verbose', '--setting-sources', 'user,project,local'],
                                 cwd=HOME, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 env=accounts.env_for(self.cfg, aid, self.env()), start_new_session=True)
            p.stdin.write((json.dumps({'type': 'control_request', 'request_id': 'probe',
                                       'request': {'subtype': 'initialize'}}) + '\n').encode())
            p.stdin.flush()
            deadline = time.time() + 40
            for raw in p.stdout:
                if time.time() > deadline:
                    break
                try:
                    e = json.loads(raw)
                except Exception:
                    continue
                if e.get('type') == 'control_response':
                    data = (e.get('response') or {}).get('response') or {}
                    GLib.idle_add(lambda d=data, a=aid: (self.update_meta(d, a), False)[1])
                    break
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:
                p.kill()
        except Exception:
            traceback.print_exc()

    def update_meta(self, data, aid=None):
        acc = data.get('account') or {}
        if aid and acc:   # on retient l'adresse de chaque compte pour l'afficher
            for a in self.cfg.get('accounts') or []:
                if a.get('id') == aid and a.get('email') != acc.get('email'):
                    a['email'] = acc.get('email')
                    a['plan'] = acc.get('subscriptionType')
            if aid == 'default':
                self.cfg['defaultEmail'] = acc.get('email')
        changed = False
        for k in ('models', 'commands', 'agents', 'account', 'available_output_styles'):
            if data.get(k) and data.get(k) != self.meta.get(k):
                self.meta[k] = data[k]
                changed = True
        if changed:
            self.cfg['meta'] = self.meta
            self.save()
            self.emit('meta')

    def models(self):
        return self.meta.get('models') or FALLBACK_MODELS

    # -- comptes Claude
    def set_account(self, aid):
        """Change le compte actif : nouvelles conversations, historique, chats et limites suivent ce compte."""
        if aid == (self.cfg.get('account') or 'default'):
            return
        self.cfg['account'] = aid
        accounts.set_active(accounts.dir_of(self.cfg, aid))
        self.meta.pop('account', None)
        self.usage = None
        self.history = {}
        self.chats = None
        self.save()
        threading.Thread(target=self._prepare, daemon=True).start()
        self.load_chats()
        self.emit('global')
        self.emit('account')

    def model_info(self, value):
        value = value or 'default'
        return next((m for m in self.models() if m.get('value') == value), None)

    def commands_for(self, s=None):
        cmds = (s.commands if s and s.commands else None) or self.meta.get('commands') or DEFAULT_COMMANDS
        names = {c['name'] for c in cmds}
        return LOCAL_COMMANDS + [c for c in cmds if c['name'] not in ('clear', 'model')] + \
            [c for c in DEFAULT_COMMANDS if c['name'] not in names]

    def on(self, cb):
        self.listeners.append(cb)

    def emit(self, kind, *args):
        for cb in list(self.listeners):
            try:
                cb(kind, *args)
            except Exception:
                traceback.print_exc()

    def save(self):
        os.makedirs(CFG_DIR, exist_ok=True)
        tmp = CFG_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CFG_FILE)

    def set_cfg(self, key, value):
        self.cfg[key] = value
        self.save()
        self.update_awake()
        self.emit('global')

    # -- chats sans projet
    def new_chat_dir(self):
        os.makedirs(CHATS_DIR, exist_ok=True)
        base = time.strftime('%Y-%m-%d_%H%M%S')
        d = os.path.join(CHATS_DIR, base)
        i = 1
        while os.path.exists(d):
            i += 1
            d = os.path.join(CHATS_DIR, f'{base}_{i}')
        os.makedirs(d)
        return d

    def load_chats(self):
        def work():
            res = list_chats()
            GLib.idle_add(lambda: (self._chats_done(res), False)[1])
        threading.Thread(target=work, daemon=True).start()

    def _chats_done(self, res):
        self.chats = res
        self.emit('chats')

    def rename(self, s, title):
        title = short(title, 80)
        if not title:
            return
        s.title = title
        if s.claude_id:
            self.cfg['titles'][s.claude_id] = title
            TITLES[s.claude_id] = title
            self.save()
            self.history.pop(s.cwd, None)
            self.load_history(s.cwd, force=True)
        s.changed()

    # -- projets
    def project_name(self, cwd):
        if is_chat(cwd):
            return 'Chat'
        for p in self.cfg['projects']:
            if p['path'] == cwd:
                return p['name']
        return os.path.basename(cwd) or cwd

    def add_project(self, path):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            raise ValueError('Dossier introuvable')
        if not any(p['path'] == path for p in self.cfg['projects']):
            self.cfg['projects'].insert(0, {'path': path, 'name': os.path.basename(path) or path})
            self.save()
            self.emit('global')
        return path

    def remove_project(self, path):
        self.cfg['projects'] = [p for p in self.cfg['projects'] if p['path'] != path]
        self.save()
        self.emit('global')

    def load_history(self, cwd, force=False):
        if cwd in self.history and not force:
            return

        def work():
            res = list_history(cwd)
            GLib.idle_add(done, res)

        def done(res):
            self.history[cwd] = res
            self.emit('history', cwd)
            return False
        if cwd not in self.history:
            self.history[cwd] = None
        threading.Thread(target=work, daemon=True).start()

    def discover(self, cb):
        known = {p['path'] for p in self.cfg['projects']}

        def work():
            res = discover_projects(known)
            GLib.idle_add(lambda: (cb(res), False)[1])
        threading.Thread(target=work, daemon=True).start()

    # -- sessions
    def new_session(self, cwd, model=None, mode=None, resume=None):
        if resume:
            for s in self.sessions.values():
                if s.claude_id == resume:
                    return s
        s = Session(self, cwd, model, mode, resume)
        if resume:
            # l'historique (parfois des centaines de Mo) est lu hors du fil de l'interface
            s.loading = True
            h = next((x for x in (self.history.get(cwd) or []) if x['id'] == resume), None)
            if h:
                s.title = h['title']

            class Shadow:   # le thread remplit une copie ; l'interface ne voit jamais un état à moitié lu
                pass
            sh = Shadow()
            sh.cwd, sh.agents, sh.files, sh.events, sh.title = cwd, {}, [], [], s.title
            sh.account_dir = accounts.dir_of(self.cfg, s.account)
            sh.add_file = lambda f: f and f not in sh.files and sh.files.append(f)

            def work():
                try:
                    load_transcript(sh, resume)
                except Exception:
                    traceback.print_exc()
                    sh.events = [{'k': 'note', 'text': 'Historique illisible, la conversation reprend quand même.'}]
                GLib.idle_add(done)

            def done():
                s.loading = False
                s.events = sh.events + s.events   # ce qui a pu être envoyé pendant le chargement reste à la fin
                s.agents = {**sh.agents, **s.agents}
                s.images = getattr(sh, 'images', []) + s.images
                for p in getattr(sh, 'touched', []):
                    s.touch(p, quiet=True)
                for f in sh.files:
                    s.add_file(f)
                if s.title in ('Nouvelle conversation', h and h['title']) and sh.title:
                    s.title = sh.title
                self.emit('loaded', s)
                return False
            threading.Thread(target=work, daemon=True).start()
        self.sessions[s.id] = s
        self.emit('added', s)
        return s

    def close_session(self, s):
        s.kill()
        self.sessions.pop(s.id, None)
        self.history.pop(s.cwd, None)
        self.emit('removed', s)
        self.update_awake()
        self.load_history(s.cwd, force=True)

    def busy_count(self):
        return sum(1 for s in self.sessions.values() if s.busy)

    def any_proc(self):
        return any(s.proc for s in self.sessions.values())

    # -- capot fermé
    def update_awake(self):
        want = self.cfg['keepAwake'] and self.busy_count() > 0
        if want and not self.inhibit:
            try:
                self.inhibit = subprocess.Popen(
                    ['systemd-inhibit', '--what=sleep:idle:handle-lid-switch', '--who=Claude Desk',
                     '--why=Des agents Claude travaillent', '--mode=block', 'sleep', 'infinity'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            except Exception:
                self.inhibit = None
            self.emit('global')
        elif not want and self.inhibit:
            try:
                os.killpg(self.inhibit.pid, signal.SIGTERM)
            except Exception:
                pass
            self.inhibit = None
            self.emit('global')

    def _maintain(self):
        now = time.time()
        for s in list(self.sessions.values()):
            if s.proc and s.status == 'idle' and now - s.last_active > IDLE_PROC_S:
                s.release()
        self.emit('tick')
        return True

    def shutdown(self):
        for s in self.sessions.values():
            s.kill()
        if self.inhibit:
            try:
                os.killpg(self.inhibit.pid, signal.SIGTERM)
            except Exception:
                pass
            self.inhibit = None
