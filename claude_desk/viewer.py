"""Visionneuse de fichiers : panneau latéral à onglets qui ouvre n'importe quel fichier dans l'appli.

PDF (pages rendues par pdftoppm, ou PDF.js de WebKit), pages web, Markdown, images, CSV, dossiers,
et texte ou code modifiable (Ctrl+S). Les fichiers inconnus ou binaires donnent une simple carte.

    pane = FilePane(on_close=..., toast=..., open_external=...)
    pane.open('/chemin/fichier.py:120')     # « :ligne » facultatif
"""
import csv
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import traceback
import weakref

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('Graphene', '1.0')
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk, Pango  # noqa: E402

try:
    gi.require_version('GdkPixbuf', '2.0')
    from gi.repository import GdkPixbuf  # noqa: E402
except (ImportError, ValueError):
    GdkPixbuf = None

try:
    from . import markdown as _md
except Exception:   # module chargé hors du paquet
    _md = None

HOME = os.path.expanduser('~')
TEXT_MAX = 5 * 1024 * 1024       # au-delà : lecture seule tronquée, sur demande
TRUNC = 1024 * 1024             # taille du début affiché
HL_MAX = 200 * 1024              # coloration syntaxique seulement en dessous
IMG_MAX = 80 * 1024 * 1024
IMG_SIDE = 8192                  # au-delà, l'image est réduite au chargement
IMG_PIXELS = 50_000_000
CSV_ROWS = 10000
CSV_COLS = 60
DIR_MAX = 1500
MAX_TABS = 10
PDF_PAGES_MAX = 3000

PDF_EXT = {'pdf'}
HTML_EXT = {'html', 'htm', 'xhtml'}
MD_EXT = {'md', 'markdown', 'mdown', 'mkd', 'mdx'}
IMG_EXT = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'tif', 'tiff', 'avif', 'jxl', 'heic', 'tga'}
CSV_EXT = {'csv', 'tsv'}
NET_SCHEMES = {'http', 'https', 'ftp', 'mailto', 'tel', 'sms', 'ws', 'wss', 'irc', 'magnet'}

PDF_CACHE = os.path.join(HOME, '.cache', 'claude-desk', 'pdf')


# ---------------------------------------------------------------- WebKit (facultatif)
# Jamais d'import direct de WebKit : sur Ubuntu 24.04 son bac à sable (bwrap) est refusé par AppArmor et
# WebKit fait alors abort(), ce qui tue toute l'appli. live.webkit() le vérifie avant et renvoie None.

try:
    from .live import webkit as _live_webkit
    from .live import NO_WEBKIT
except Exception:      # module chargé hors du paquet : pas de vue web
    _live_webkit = None
    NO_WEBKIT = 'La vue web intégrée est indisponible ici.'


def webkit():
    """Le module WebKit 6.0 s'il est utilisable sans risque, sinon None (jamais d'exception)."""
    try:
        return _live_webkit() if _live_webkit else None
    except Exception:
        return None


_SESSION = []


def _session():
    if not _SESSION:
        _SESSION.append(webkit().NetworkSession.new_ephemeral())
    return _SESSION[0]


PDFTOPPM = shutil.which('pdftoppm')
PDFINFO = shutil.which('pdfinfo')


# ---------------------------------------------------------------- formats

def tilde(p):
    return '~' + p[len(HOME):] if p and p.startswith(HOME) else (p or '')


def human_size(n):
    if n < 1024:
        return f'{n} octet' + ('s' if n > 1 else '')
    x = float(n)
    for u in ('Ko', 'Mo', 'Go', 'To'):
        x /= 1024
        if x < 1024 or u == 'To':
            s = f'{x:.1f}'.rstrip('0').rstrip('.') if x < 100 else f'{x:.0f}'
            return f'{s.replace(".", ",")} {u}'


def human_date(ts):
    return time.strftime('%d/%m/%Y à %H:%M', time.localtime(ts)) if ts else '?'


def _ext(path):
    return os.path.splitext(path)[1][1:].lower()


def _esc(s):
    return GLib.markup_escape_text(s or '', -1)


def _norm(path):
    """Chemin absolu propre + numéro de ligne éventuel (« fichier.py:12 » ou « fichier.py:12:5 »)."""
    if not path:
        return None, None
    path = str(path).strip()
    if path.startswith('file://'):
        try:
            path = GLib.filename_from_uri(path)[0]
        except GLib.Error:
            path = path[7:]
    path = os.path.abspath(os.path.expanduser(path))
    line = None
    if not os.path.exists(path):
        m = re.match(r'^(.*?):(\d+)(?::\d+)?$', path)
        if m and os.path.exists(m.group(1)):
            path, line = m.group(1), int(m.group(2))
    if len(path) > 1:
        path = path.rstrip('/')
    return path, line


def _icon_for(path, kind=None):
    if kind == 'dir':
        return Gio.ThemedIcon.new('folder-symbolic')
    try:
        ct = Gio.content_type_guess(os.path.basename(path or ''), None)[0]
        return Gio.content_type_get_symbolic_icon(ct)
    except Exception:
        return Gio.ThemedIcon.new('text-x-generic-symbolic')


def _launch_file(path, parent, toast=None, folder=False):
    lau = Gtk.FileLauncher.new(Gio.File.new_for_path(path))

    def done(src, res):
        try:
            (src.open_containing_folder_finish if folder else src.launch_finish)(res)
        except GLib.Error as e:
            if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED) and \
                    not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED) and toast:
                toast(f'Impossible d’ouvrir : {e.message}')
    try:
        (lau.open_containing_folder if folder else lau.launch)(parent, None, done)
    except Exception as e:
        if toast:
            toast(f'Impossible d’ouvrir : {e}')


def _launch_uri(uri, parent, toast=None):
    def done(src, res):
        try:
            src.launch_finish(res)
        except GLib.Error as e:
            if toast and not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                toast(f'Impossible d’ouvrir : {e.message}')
    from .live import open_uri
    if not open_uri(uri) and toast:
        toast('Impossible d’ouvrir ce fichier')


# ---------------------------------------------------------------- lecture (dans un thread)

def _decode(data):
    if data.startswith(b'\xef\xbb\xbf'):
        return data[3:].decode('utf-8', 'replace'), 'utf-8-sig'
    if data[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return data.decode('utf-16', 'replace'), 'utf-16'
    try:
        return data.decode('utf-8'), 'utf-8'
    except UnicodeDecodeError as e:
        if e.start >= len(data) - 4:      # caractère coupé en fin de lecture tronquée
            return data.decode('utf-8', 'ignore'), 'utf-8'
        return data.decode('latin-1'), 'latin-1'


def _is_binary(head):
    if not head or head[:2] in (b'\xff\xfe', b'\xfe\xff'):
        return False
    if b'\0' in head:
        return True
    ctrl = sum(1 for b in head if b < 9 or 13 < b < 32)
    return ctrl > len(head) * 0.1


def _list_dir(path):
    out = []
    with os.scandir(path) as it:
        for e in it:
            try:
                isdir = e.is_dir()
            except OSError:
                isdir = False
            try:
                st = e.stat()
                size, mt = st.st_size, st.st_mtime
            except OSError:
                size, mt = 0, 0
            out.append((e.name, isdir, size, mt))
    out.sort(key=lambda x: (not x[1], x[0].startswith('.'), x[0].lower()))
    return out[:DIR_MAX], len(out)


def _pdf_count_raw(path):
    """Nombre de pages sans pdfinfo : compte les objets /Type /Page (approximatif, mais suffisant)."""
    with open(path, 'rb') as f:
        data = f.read(64 * 1024 * 1024)
    m = re.findall(rb'/Count\s+(\d+)', data)
    n = len(re.findall(rb'/Type\s*/Page(?![a-zA-Z])', data))
    if m:
        n = max(n, max(int(x) for x in m))
    return n


def _pdf_info(path):
    """{'pages': [(largeur, hauteur) en points, …]} ou {'error': …}. Appelé dans un thread."""
    if not PDFINFO:
        n = min(_pdf_count_raw(path), PDF_PAGES_MAX)
        return {'pages': [(595.0, 842.0)] * n, 'guess': True} if n else {'error': 'PDF sans page lisible'}

    def run(*a):
        p = subprocess.run([PDFINFO, *a, path], capture_output=True, timeout=30)
        return p.returncode, p.stdout.decode('utf-8', 'replace'), p.stderr.decode('utf-8', 'replace')
    code, out, err = run()
    if code:
        lines = [x for x in err.strip().splitlines() if x.strip()]
        return {'error': lines[-1] if lines else 'PDF illisible'}
    m = re.search(r'^Pages:\s+(\d+)', out, re.M)
    n = min(int(m.group(1)) if m else 0, PDF_PAGES_MAX)
    if not n:
        return {'error': 'PDF sans page'}
    sizes, rots = {}, {}
    code, out, _err = run('-f', '1', '-l', str(n))
    for m in re.finditer(r'^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)', out, re.M):
        sizes[int(m.group(1))] = (float(m.group(2)), float(m.group(3)))
    for m in re.finditer(r'^Page\s+(\d+) rot:\s+(\d+)', out, re.M):
        rots[int(m.group(1))] = int(m.group(2))
    last = (595.0, 842.0)
    pages = []
    for i in range(1, n + 1):
        w, h = sizes.get(i, last)
        last = (w, h)
        if rots.get(i, 0) % 180 == 90:
            w, h = h, w
        pages.append((max(w, 1.0), max(h, 1.0)))
    return {'pages': pages}


def _pdf_cache_dir(path):
    """~/.cache/claude-desk/pdf/<empreinte>/ : l'empreinte change quand le fichier change."""
    st = os.stat(path)
    key = f'{os.path.realpath(path)}|{st.st_size}|{st.st_mtime_ns}'
    d = os.path.join(PDF_CACHE, hashlib.sha1(key.encode('utf-8', 'surrogateescape')).hexdigest()[:20])
    os.makedirs(d, exist_ok=True)
    os.utime(d)
    return d


_PRUNED = []


def _pdf_cache_prune():
    """Garde le cache des pages PDF raisonnable : supprime ce qui n'a pas servi depuis 30 jours, et les plus
    anciens dossiers au-delà de 400 Mo. Lancé une fois par session, dans un thread."""
    try:
        ents = []
        for e in os.scandir(PDF_CACHE):
            if e.is_dir():
                size = sum(f.stat().st_size for f in os.scandir(e.path) if f.is_file())
                ents.append((e.stat().st_mtime, size, e.path))
        ents.sort(reverse=True)
        now, total = time.time(), 0
        for mt, size, d in ents:
            total += size
            if now - mt > 30 * 86400 or total > 400 * 1024 * 1024:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def _pdf_render(path, cache, page, dpi):
    """Rend une page (1 = première) en PNG dans le cache ; renvoie le chemin du PNG ou None."""
    out = os.path.join(cache, f'p{page}-{dpi}.png')
    if os.path.exists(out):
        return out
    tmp = os.path.join(cache, f'.tmp-{page}-{dpi}-{threading.get_ident()}')
    p = subprocess.run([PDFTOPPM, '-png', '-r', str(dpi), '-f', str(page), '-l', str(page), '-singlefile',
                        path, tmp], capture_output=True, timeout=90)
    if p.returncode == 0 and os.path.exists(tmp + '.png'):
        os.replace(tmp + '.png', out)
        return out
    try:
        os.unlink(tmp + '.png')
    except OSError:
        pass
    return None


def _parse_csv(text, ext):
    sample = text[:20000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters='\t' if ext == 'tsv' else ',;\t|')
    except csv.Error:
        dialect = csv.excel_tab if ext == 'tsv' else csv.excel
    rows, total = [], 0
    try:
        for row in csv.reader(text.splitlines(), dialect):
            total += 1
            if len(rows) <= CSV_ROWS:
                rows.append(row)
    except csv.Error as e:
        return {'error': str(e), 'rows': rows, 'total': total}
    return {'rows': rows, 'total': total}


def _type_desc(path, head=None):
    """Description lisible du type (« Exécutable », « Archive ZIP »…), devinée au besoin d'après le contenu."""
    try:
        ct = Gio.content_type_guess(path, head)[0]
        if Gio.content_type_is_unknown(ct) and head:
            ct = Gio.content_type_guess(None, head)[0]
        if Gio.content_type_is_unknown(ct):
            return 'Fichier binaire' if head else 'Fichier'
        return Gio.content_type_get_description(ct)
    except Exception:
        return 'Fichier'


def _load_image(path):
    """(texture, note) ; dans un thread. Les très grandes images sont réduites par GdkPixbuf au chargement
    (une photo de 100 mégapixels pèserait 400 Mo en mémoire graphique)."""
    w = h = 0
    if GdkPixbuf is not None:
        try:
            _fmt, w, h = GdkPixbuf.Pixbuf.get_file_info(path)
        except Exception:
            w = h = 0
    try:
        if w and h and (max(w, h) > IMG_SIDE or w * h > IMG_PIXELS):
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, IMG_SIDE, IMG_SIDE, True)
            return Gdk.Texture.new_for_pixbuf(pb), f'réduite ({w} × {h} à l’origine)'
        return Gdk.Texture.new_from_filename(path), None
    except GLib.Error:
        pass
    if GdkPixbuf is not None:      # formats que seul un module GdkPixbuf sait lire
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file(path)
            return Gdk.Texture.new_for_pixbuf(pb), None
        except GLib.Error as e:
            return None, f'Image illisible ici ({e.message})'
    return None, None


def _probe(path, truncated=False):
    """Analyse un fichier et lit ce qu'il faut pour l'afficher. Appelé hors du thread principal."""
    r = {'path': path, 'name': os.path.basename(path) or path}
    try:
        st = os.stat(path)
    except FileNotFoundError:
        r['kind'] = 'missing'
        return r
    except OSError as e:
        r.update(kind='error', error=e.strerror or str(e))
        return r
    r.update(size=st.st_size, mtime=st.st_mtime, stamp=(st.st_mtime_ns, st.st_size))
    if stat.S_ISDIR(st.st_mode):
        try:
            r['entries'], r['total'] = _list_dir(path)
            r['kind'] = 'dir'
        except OSError as e:
            r.update(kind='error', error=e.strerror or str(e))
        return r
    ext = _ext(path)
    r['type'] = _type_desc(path)
    if not stat.S_ISREG(st.st_mode):
        r['kind'] = 'binary'
        return r
    if ext in PDF_EXT:
        r['kind'] = 'pdf'
        if PDFTOPPM:
            try:
                r['pdf'] = _pdf_info(path)
                if 'pages' in r['pdf']:
                    r['pdf']['cache'] = _pdf_cache_dir(path)
                    if not _PRUNED:
                        _PRUNED.append(1)
                        threading.Thread(target=_pdf_cache_prune, daemon=True).start()
            except Exception as e:
                r['pdf'] = {'error': str(e)}
        return r
    if ext in IMG_EXT and ext != 'svg':
        if st.st_size > IMG_MAX:
            r.update(kind='binary', note='Image trop lourde pour l’aperçu')
            return r
        tex, note = _load_image(path)
        if tex is None:
            r.update(kind='binary', note=note or 'Image illisible ici')
        else:
            r.update(kind='image', texture=tex, imgnote=note)
        return r
    try:
        with open(path, 'rb') as f:
            head = f.read(8192)
            if _is_binary(head):
                r['kind'] = 'binary'
                r['type'] = _type_desc(path, head)
                return r
            if st.st_size > TEXT_MAX:
                truncated = True       # trop gros : début seulement, en lecture seule
            data = head + (f.read(max(0, TRUNC - len(head))) if truncated else f.read())
    except OSError as e:
        r.update(kind='error', error=e.strerror or str(e))
        return r
    text, enc = _decode(data)
    if truncated:
        cut = text.rfind('\n')
        if cut > 0:
            text = text[:cut + 1]
        r.update(readonly=True, truncated=True)
    crlf = '\r\n' in text[:200000]
    if crlf:
        text = text.replace('\r\n', '\n')
    r.update(text=text, enc=enc, crlf=crlf)
    r['longline'] = any(len(x) > 3000 for x in text.split('\n')) if len(text) > 3000 else False
    if truncated:
        r['kind'] = 'text'
    elif ext == 'svg':
        r['kind'] = 'image'
        try:
            r['texture'] = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
        except GLib.Error:
            r['texture'] = None
    elif ext in MD_EXT:
        r['kind'] = 'md'
    elif ext in HTML_EXT:
        r['kind'] = 'html'
    elif ext in CSV_EXT:
        r['kind'] = 'csv'
        r['table'] = _parse_csv(text, ext)
    else:
        r['kind'] = 'text'
    r['lang'] = _lang_for(path, text)
    if r['lang'] and len(text) <= HL_MAX and not r['longline']:
        r['spans'] = _spans(text, r['lang'])
    return r


# ---------------------------------------------------------------- coloration syntaxique (regex)

_EXT_LANG = {
    'py': 'py', 'pyw': 'py', 'pyi': 'py',
    'c': 'c', 'h': 'c', 'ino': 'c', 'pde': 'c',
    'cpp': 'cpp', 'cc': 'cpp', 'cxx': 'cpp', 'hpp': 'cpp', 'hh': 'cpp', 'hxx': 'cpp',
    'js': 'js', 'mjs': 'js', 'cjs': 'js', 'jsx': 'js', 'ts': 'js', 'tsx': 'js', 'jsonc': 'js', 'php': 'js', 'gjs': 'js',
    'java': 'java', 'kt': 'java', 'kts': 'java', 'cs': 'java', 'swift': 'java', 'dart': 'java', 'scala': 'java',
    'go': 'go', 'rs': 'rs',
    'sh': 'sh', 'bash': 'sh', 'zsh': 'sh', 'fish': 'sh', 'pl': 'sh', 'r': 'sh', 'cmake': 'sh', 'mk': 'sh',
    'json': 'json', 'geojson': 'json', 'ipynb': 'json',
    'yaml': 'yaml', 'yml': 'yaml',
    'toml': 'ini', 'ini': 'ini', 'cfg': 'ini', 'conf': 'ini', 'desktop': 'ini', 'service': 'ini',
    'properties': 'ini', 'env': 'ini',
    'css': 'css', 'scss': 'css', 'less': 'css',
    'html': 'html', 'htm': 'html', 'xhtml': 'html', 'xml': 'html', 'svg': 'html', 'ui': 'html', 'vue': 'html',
    'md': 'md', 'markdown': 'md', 'mdown': 'md', 'mkd': 'md', 'mdx': 'md',
    'sql': 'sql', 'lua': 'lua', 'rb': 'rb',
}
_NAME_LANG = {'Makefile': 'sh', 'makefile': 'sh', 'GNUmakefile': 'sh', 'Dockerfile': 'sh', 'CMakeLists.txt': 'sh',
              '.bashrc': 'sh', '.zshrc': 'sh', '.profile': 'sh', '.bash_profile': 'sh', '.gitignore': 'sh',
              '.env': 'ini', '.gitconfig': 'ini', '.editorconfig': 'ini'}


def _lang_for(path, text):
    name = os.path.basename(path)
    if name in _NAME_LANG:
        return _NAME_LANG[name]
    lang = _EXT_LANG.get(_ext(path))
    if lang:
        return lang
    if text.startswith('#!'):
        first = text[:120].split('\n', 1)[0]
        if 'python' in first:
            return 'py'
        if 'node' in first or 'gjs' in first:
            return 'js'
        if re.search(r'\b(ba|z|da|k)?sh\b', first):
            return 'sh'
    return None


_DQ = r'"(?:\\.|[^"\\\n])*"?'
_SQ = r"'(?:\\.|[^'\\\n])*'"
_BT = r'`(?:\\.|[^`\\])*`?'
_PY3 = r'[rRbBuUfF]{0,2}(?:"""[\s\S]*?(?:"""|\Z)|\'\'\'[\s\S]*?(?:\'\'\'|\Z))'
_HASH = r'(?:^|(?<=\s))#[^\n]*'

_C_KW = ('auto break case char const continue default do double else enum extern float for goto if inline int long '
         'register return short signed sizeof static struct switch typedef union unsigned void volatile while bool '
         'true false NULL nullptr uint8_t uint16_t uint32_t uint64_t int8_t int16_t int32_t int64_t size_t byte '
         'boolean String HIGH LOW INPUT OUTPUT INPUT_PULLUP')
_CPP_KW = _C_KW + (' class namespace public private protected template typename virtual override new delete this '
                   'using constexpr noexcept operator friend explicit try catch throw static_cast dynamic_cast '
                   'reinterpret_cast const_cast std')
_SPEC = {
    'py': dict(com=[r'#[^\n]*'], strs=[_PY3, r'[rRbBuUfF]{0,2}' + _DQ, r'[rRbBuUfF]{0,2}' + _SQ],
               extra=[r'(?P<deco>^[ \t]*@[\w.]+)'],
               kw='False None True and as assert async await break class continue def del elif else except finally '
                  'for from global if import in is lambda nonlocal not or pass raise return try while with yield '
                  'match case self cls print'),
    'c': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'//[^\n]*'], strs=[_DQ, _SQ], extra=[r'(?P<pre>^[ \t]*#[ \t]*\w+)'],
              kw=_C_KW),
    'cpp': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'//[^\n]*'], strs=[_DQ, _SQ], extra=[r'(?P<pre>^[ \t]*#[ \t]*\w+)'],
                kw=_CPP_KW),
    'js': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'//[^\n]*'], strs=[_DQ, _SQ, _BT],
               kw='async await break case catch class const continue debugger default delete do else export extends '
                  'finally for from function if import in instanceof let new of return static super switch this '
                  'throw try typeof var void while with yield true false null undefined interface type enum '
                  'implements private public protected readonly as declare namespace'),
    'java': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'//[^\n]*'], strs=[_DQ, _SQ], extra=[r'(?P<deco>@\w+)'],
                 kw='abstract boolean break byte case catch char class const continue default do double else enum '
                    'extends final finally float for if implements import instanceof int interface long native new '
                    'package private protected public return short static super switch synchronized this throw '
                    'throws try void volatile while true false null var val fun when object override using '
                    'namespace struct let func guard self in is'),
    'go': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'//[^\n]*'], strs=[_DQ, _SQ, _BT],
               kw='break case chan const continue default defer else fallthrough for func go goto if import '
                  'interface map package range return select struct switch type var true false nil'),
    'rs': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'//[^\n]*'], strs=[_DQ, r"'(?:\\.|[^'\\\n])'"],
               extra=[r'(?P<deco>#!?\[[^\]\n]*\])'],
               kw='as async await break const continue crate dyn else enum extern false fn for if impl in let loop '
                  'match mod move mut pub ref return self Self static struct super trait true type unsafe use where '
                  'while Some None Ok Err'),
    'sh': dict(com=[_HASH], strs=[_DQ, _SQ], extra=[r'(?P<var>\$\{?[\w@#?*!-]+\}?)'],
               kw='if then else elif fi for while until do done case esac function in return local export source '
                  'alias unset readonly declare set shift exit echo cd sudo'),
    'json': dict(com=[], strs=[_DQ], extra=[r'(?P<key>"(?:\\.|[^"\\\n])*"(?=\s*:))'], kw='true false null', fn=False),
    'yaml': dict(com=[_HASH], strs=[_DQ, _SQ], extra=[r'(?P<key>^[ \t-]*[\w.\-/ ]+?(?=[ \t]*:(?:[ \t]|$)))'],
                 kw='true false null yes no on off True False', fn=False),
    'ini': dict(com=[r'^[ \t]*[#;][^\n]*', r'(?<=\s)#[^\n]*'], strs=[_DQ, _SQ],
                extra=[r'(?P<sec>^[ \t]*\[[^\]\n]*\])', r'(?P<key>^[ \t]*[\w.\-]+(?=[ \t]*=))'],
                kw='true false', fn=False),
    'css': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)'], strs=[_DQ, _SQ],
                extra=[r'(?P<at>@[\w-]+)', r'(?P<hex>#[0-9a-fA-F]{3,8}\b)', r'(?P<key>[\w-]+(?=[ \t]*:[^;{}\n]*;))'],
                kw='important inherit initial none auto'),
    'html': dict(com=[r'<!--[\s\S]*?(?:-->|\Z)'], strs=[_DQ, r"(?<==)'[^'\n]*'"],
                 extra=[r'(?P<tag></?[A-Za-z][\w:.-]*|/?>)', r'(?P<attr>\b[\w:-]+(?==))', r'(?P<ent>&\w+;)'],
                 kw='', num=False, fn=False),
    'md': dict(com=[r'<!--[\s\S]*?(?:-->|\Z)'], strs=[],
               extra=[r'(?P<fence>^[ \t]*```[\s\S]*?(?:^[ \t]*```[^\n]*|\Z))', r'(?P<head>^#{1,6}[ \t][^\n]*)',
                      r'(?P<code>`[^`\n]+`)', r'(?P<link>!?\[[^\]\n]*\]\([^)\n]*\))', r'(?P<bold>\*\*[^*\n]+\*\*)',
                      r'(?P<li>^[ \t]*(?:[-*+]|\d+[.)])(?=[ \t]))'],
               kw='', num=False, fn=False),
    'sql': dict(com=[r'/\*[\s\S]*?(?:\*/|\Z)', r'--[^\n]*'], strs=[_SQ, _DQ], ikw=True,
                kw='select from where insert into values update set delete create table drop alter index join left '
                   'right inner outer on group by order having limit as and or not null is in like primary key '
                   'foreign references distinct union all case when then else end begin commit integer text real '
                   'default unique view if exists'),
    'lua': dict(com=[r'--\[\[[\s\S]*?(?:\]\]|\Z)', r'--[^\n]*'], strs=[_DQ, _SQ],
                kw='and break do else elseif end false for function goto if in local nil not or repeat return then '
                   'true until while self'),
    'rb': dict(com=[_HASH], strs=[_DQ, _SQ], extra=[r'(?P<sym>:\w+)'],
               kw='begin end def class module if elsif else unless while until do return yield self nil true false '
                  'require puts and or not then case when in rescue ensure raise attr_accessor'),
}
_TAGMAP = {'com': 'com', 'str': 'str', 'kw': 'kw', 'num': 'num', 'fn': 'fn', 'deco': 'fn', 'pre': 'kw', 'key': 'fn',
           'sec': 'kw', 'at': 'kw', 'hex': 'num', 'tag': 'kw', 'attr': 'fn', 'ent': 'num', 'head': 'kw',
           'fence': 'str', 'code': 'str', 'link': 'fn', 'bold': 'kw', 'li': 'num', 'var': 'fn', 'sym': 'num'}
_RX = {}


def _rx(lang):
    if lang not in _RX:
        s = _SPEC[lang]
        parts = list(s.get('extra', []))
        if s.get('com'):
            parts.append('(?P<com>' + '|'.join(s['com']) + ')')
        if s.get('strs'):
            parts.append('(?P<str>' + '|'.join(s['strs']) + ')')
        if s.get('kw'):
            words = '|'.join(re.escape(w) for w in sorted(set(s['kw'].split()), key=len, reverse=True))
            parts.append(r'(?P<kw>' + ('(?i:' if s.get('ikw') else '(?:') + r'\b(?:' + words + r')\b))')
        if s.get('num', True):
            parts.append(r'(?P<num>\b(?:0[xX][0-9a-fA-F_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)')
        if s.get('fn', True):
            parts.append(r'(?P<fn>\b[A-Za-z_]\w*(?=[ \t]*\())')
        _RX[lang] = re.compile('|'.join(parts), re.M)
    return _RX[lang]


def _spans(text, lang):
    out = []
    for m in _rx(lang).finditer(text):
        g = m.lastgroup
        if g and m.end() > m.start():
            out.append((m.start(), m.end(), _TAGMAP[g]))
            if len(out) > 60000:
                break
    return out


_COLORS = {  # palette « Lagon », assombrie pour le thème clair
    True: {'kw': '#c792ea', 'str': '#81C995', 'com': '#8b949e', 'num': '#FBC02D', 'fn': '#4cb8e0'},
    False: {'kw': '#8e44ad', 'str': '#2f8a4e', 'com': '#8a8a8a', 'num': '#a87400', 'fn': '#1f7fa8'},
}
_EDITORS = weakref.WeakSet()
_STYLE_HOOK = []


def _dark():
    try:
        return Adw.StyleManager.get_default().get_dark()
    except Exception:
        return False


def _restyle(*_a):
    for ed in list(_EDITORS):
        ed.recolor()


# ---------------------------------------------------------------- éditeur de texte

class _Gutter(Gtk.Widget):
    """Numéros de ligne, dessinés à côté du TextView (fenêtre de gauche)."""

    def __init__(self, view):
        super().__init__()
        self.view = view
        self.add_css_class('fp-gutter')

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            n = max(3, len(str(self.view.get_buffer().get_line_count())))
            w = self.create_pango_layout('0' * n).get_pixel_size()[0] + 18
            return w, w, -1, -1
        return 0, 0, -1, -1

    def do_snapshot(self, snap):
        v = self.view
        buf = v.get_buffer()
        rect = v.get_visible_rect()
        it, _top = v.get_line_at_y(rect.y)
        cur = buf.get_iter_at_mark(buf.get_insert()).get_line()
        width = self.get_width()
        color = self.get_color()
        dim = color.copy()
        dim.alpha = color.alpha * 0.42
        layout = self.create_pango_layout('')
        bottom = rect.y + rect.height
        for _ in range(2000):
            y, h = v.get_line_yrange(it)
            if y > bottom:
                break
            _wx, wy = v.buffer_to_window_coords(Gtk.TextWindowType.LEFT, 0, y)
            n = it.get_line()
            layout.set_text(str(n + 1), -1)
            lw, _lh = layout.get_pixel_size()
            snap.save()
            snap.translate(Graphene.Point().init(width - lw - 10, wy))
            snap.append_layout(layout, color if n == cur else dim)
            snap.restore()
            if not it.forward_line():
                break


class _Editor(Gtk.ScrolledWindow):
    def __init__(self):
        super().__init__(vexpand=True, hexpand=True)
        self.buf = Gtk.TextBuffer()
        self.view = Gtk.TextView(buffer=self.buf, monospace=True, left_margin=8, right_margin=12, top_margin=6,
                                 bottom_margin=48, wrap_mode=Gtk.WrapMode.NONE)
        self.view.add_css_class('fp-editor')
        self.set_child(self.view)
        self.gutter = _Gutter(self.view)
        self.view.set_gutter(Gtk.TextWindowType.LEFT, self.gutter)
        self.ver = 0
        self.lang = None
        self.hl_gen = 0
        self._hl_timer = 0
        self._loading = False
        self._digits = 0
        self.tags = {n: self.buf.create_tag('fp-' + n) for n in ('kw', 'str', 'com', 'num', 'fn')}
        self.tags['com'].props.style = Pango.Style.ITALIC
        self.recolor()
        _EDITORS.add(self)
        if not _STYLE_HOOK:
            try:
                _STYLE_HOOK.append(Adw.StyleManager.get_default().connect('notify::dark', _restyle))
            except Exception:
                _STYLE_HOOK.append(None)
        self.buf.connect('changed', self._changed)
        self.buf.connect('mark-set', self._mark_set)
        self.get_vadjustment().connect('value-changed', lambda *_: self.gutter.queue_draw())
        self.view.connect('realize', lambda *_: self._set_tabs())

    def _set_tabs(self):
        w = self.view.create_pango_layout('    ').get_pixel_size()[0]
        if w > 0:
            ta = Pango.TabArray.new(1, True)
            ta.set_tab(0, Pango.TabAlign.LEFT, w)
            self.view.set_tabs(ta)

    def recolor(self):
        pal = _COLORS[_dark()]
        for n, t in self.tags.items():
            t.props.foreground = pal[n]

    def _mark_set(self, buf, _it, mark):
        if mark == buf.get_insert():
            self.gutter.queue_draw()

    def _changed(self, buf):
        self.ver += 1
        d = len(str(buf.get_line_count()))
        if d != self._digits:
            self._digits = d
            self.gutter.queue_resize()
        self.gutter.queue_draw()
        if not self._loading and self.lang:
            self._schedule_hl(450)

    def get_text(self):
        s, e = self.buf.get_bounds()
        return self.buf.get_text(s, e, True)

    def set_content(self, text, lang=None, spans=None, readonly=False, longline=False):
        self.hl_gen += 1
        self._loading = True
        self.buf.begin_irreversible_action()
        self.buf.set_text(text, -1)
        self.buf.end_irreversible_action()
        self._loading = False
        self.buf.set_modified(False)
        self.buf.place_cursor(self.buf.get_start_iter())
        self.view.set_editable(not readonly)
        self.view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR if longline else Gtk.WrapMode.NONE)
        self.lang = lang if (lang and len(text) <= HL_MAX and not longline) else None
        if spans and self.lang:
            self._apply(spans)
        elif self.lang:
            self._schedule_hl(30)
        self.gutter.queue_resize()

    def _schedule_hl(self, delay):
        if self._hl_timer:
            GLib.source_remove(self._hl_timer)
        self._hl_timer = GLib.timeout_add(delay, self._run_hl)

    def _run_hl(self):
        self._hl_timer = 0
        if not self.lang:
            return False
        text = self.get_text()
        if len(text) > HL_MAX:
            self._clear_tags()
            return False
        self.hl_gen += 1
        gen, ver, lang = self.hl_gen, self.ver, self.lang

        def work():
            try:
                sp = _spans(text, lang)
            except Exception:
                traceback.print_exc()
                return
            GLib.idle_add(self._apply_if, gen, ver, sp)
        threading.Thread(target=work, daemon=True).start()
        return False

    def _apply_if(self, gen, ver, sp):
        if gen == self.hl_gen and ver == self.ver:
            self._apply(sp)
        return False

    def _clear_tags(self):
        s, e = self.buf.get_bounds()
        for t in self.tags.values():
            self.buf.remove_tag(t, s, e)

    def _apply(self, sp):
        modified = self.buf.get_modified()
        self._clear_tags()
        at = self.buf.get_iter_at_offset
        for a, b, name in sp:
            self.buf.apply_tag(self.tags[name], at(a), at(b))
        if self.buf.get_modified() != modified:
            self.buf.set_modified(modified)

    def state(self):
        return {'scroll': self.get_vadjustment().get_value(),
                'cursor': self.buf.get_iter_at_mark(self.buf.get_insert()).get_offset()}

    def restore(self, st):
        def go():
            n = self.buf.get_char_count()
            self.buf.place_cursor(self.buf.get_iter_at_offset(min(st.get('cursor', 0), n)))
            adj = self.get_vadjustment()
            adj.set_value(min(st.get('scroll', 0), max(0, adj.get_upper() - adj.get_page_size())))
            return False
        GLib.timeout_add(60, go)

    def goto_line(self, line):
        res = self.buf.get_iter_at_line(max(0, line - 1))
        it = res[1] if isinstance(res, tuple) else res
        end = it.copy()
        if not end.ends_line():
            end.forward_to_line_end()
        self.buf.select_range(it, end)

        def go():
            self.view.scroll_to_mark(self.buf.get_insert(), 0.0, True, 0.0, 0.3)
            return False
        GLib.timeout_add(80, go)


# ---------------------------------------------------------------- images et PDF (zoom)

ZOOMS = (0.1, 0.25, 0.33, 0.5, 0.67, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0)


class _Pic(Gtk.Picture):
    """Gtk.Picture dont on peut imposer la taille exacte (zoom)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.req = None

    def set_req(self, req):
        self.req = req
        self.queue_resize()

    def do_measure(self, orientation, for_size):
        if self.req:
            v = self.req[0] if orientation == Gtk.Orientation.HORIZONTAL else self.req[1]
            return v, v, -1, -1
        res = Gtk.Picture.do_measure(self, orientation, for_size)
        return res[0], res[1], -1, -1


class _ZoomView(Gtk.ScrolledWindow):
    def __init__(self, on_zoom=None):
        super().__init__(vexpand=True, hexpand=True)
        self.zoom = None       # None = ajusté à la place disponible
        self.on_zoom = on_zoom
        self._acc = 0.0
        sc = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        sc.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        sc.connect('scroll', self._scroll)
        self.add_controller(sc)

    def _scroll(self, ctrl, _dx, dy):
        if not ctrl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return False
        self._acc += dy
        if abs(self._acc) >= 1:
            self.step(-1 if self._acc > 0 else 1)
            self._acc = 0.0
        return True

    def scale_now(self):
        return 1.0

    def step(self, d):
        cur = self.zoom or self.scale_now()
        if d > 0:
            z = next((x for x in ZOOMS if x > cur * 1.01), ZOOMS[-1])
        else:
            z = next((x for x in reversed(ZOOMS) if x < cur * 0.99), ZOOMS[0])
        self.set_zoom(z)

    def set_zoom(self, z):
        self.zoom = z
        self.apply()
        if self.on_zoom:
            self.on_zoom(self.label())

    def label(self):
        return 'Ajusté' if self.zoom is None else f'{round(self.zoom * 100)} %'

    def apply(self):
        pass


class _ImageView(_ZoomView):
    def __init__(self, on_zoom=None):
        super().__init__(on_zoom)
        self.add_css_class('fp-image')
        self.pic = _Pic(can_shrink=True, content_fit=Gtk.ContentFit.SCALE_DOWN, hexpand=True, vexpand=True)
        self.set_child(self.pic)
        self.w = self.h = 1

    def set_texture(self, tex):
        self.pic.set_paintable(tex)
        self.w, self.h = max(1, tex.get_width()), max(1, tex.get_height())
        self.zoom = None
        self.apply()

    def scale_now(self):
        aw, ah = self.get_width(), self.get_height()
        if aw <= 1 or ah <= 1:
            return 1.0
        return min(1.0, aw / self.w, ah / self.h)

    def apply(self):
        if self.zoom is None:
            self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
            self.pic.set_content_fit(Gtk.ContentFit.SCALE_DOWN)
            self.pic.set_halign(Gtk.Align.FILL)
            self.pic.set_valign(Gtk.Align.FILL)
            self.pic.set_req(None)
        else:
            self.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            self.pic.set_content_fit(Gtk.ContentFit.FILL)
            self.pic.set_halign(Gtk.Align.CENTER)
            self.pic.set_valign(Gtk.Align.CENTER)
            self.pic.set_req((max(1, int(self.w * self.zoom)), max(1, int(self.h * self.zoom))))


class _PdfView(_ZoomView):
    """Pages rendues à la demande par pdftoppm (dans un thread), seulement celles qu'on voit."""
    PX = 96 / 72        # 100 % = 96 points par pouce

    def __init__(self, on_zoom=None, on_page=None):
        super().__init__(on_zoom)
        self.add_css_class('fp-pdf')
        self.on_page = on_page
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12, margin_bottom=24,
                           margin_start=12, margin_end=12)
        self.set_child(self.box)
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.pics, self.sizes, self.loaded = [], [], {}
        self.path = None
        self.gen = 0
        self._upd = 0
        self._cv = threading.Condition()
        self._jobs = []
        self._alive = True
        self._worker = None
        self._page = 0
        adj = self.get_vadjustment()
        adj.connect('value-changed', lambda *_: self.schedule())
        adj.connect('changed', lambda *_: self.schedule())

    def set_doc(self, path, sizes, cache, guess=False):
        self.gen += 1
        self.path = path
        self.cache = cache
        self.guess = guess
        self.sizes = list(sizes)
        self.loaded = {}
        while (c := self.box.get_first_child()):
            self.box.remove(c)
        self.pics = []
        for w, h in sizes:
            p = _Pic(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN, hexpand=True)
            p.set_paintable(Gdk.Paintable.new_empty(int(w), int(h)))
            p.add_css_class('fp-page')
            self.box.append(p)
            self.pics.append(p)
        self.zoom = None
        self.apply()
        self.schedule()

    def stop(self):
        self.gen += 1
        with self._cv:
            self._alive = False
            self._jobs = []
            self._cv.notify_all()

    def scale_now(self):
        if self.pics and self.pics[0].get_width() > 1:
            return self.pics[0].get_width() / (self.sizes[0][0] * self.PX)
        return 1.0

    def apply(self):
        fit = self.zoom is None
        self.set_policy(Gtk.PolicyType.NEVER if fit else Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        for p, (w, h) in zip(self.pics, self.sizes):
            p.set_halign(Gtk.Align.FILL if fit else Gtk.Align.CENTER)
            p.set_content_fit(Gtk.ContentFit.CONTAIN if fit else Gtk.ContentFit.FILL)
            p.set_req(None if fit else (max(1, int(w * self.PX * self.zoom)), max(1, int(h * self.PX * self.zoom))))
        self.schedule()

    def schedule(self):
        if not self._upd:
            self._upd = GLib.timeout_add(60, self._update)

    def _dpi(self, i):
        w = self.pics[i].get_width() or self.get_width() or 600
        dpi = w * max(1, self.get_scale_factor()) * 72 / self.sizes[i][0]
        return int(min(288, max(36, (dpi // 12 + 1) * 12)))

    def _update(self):
        self._upd = 0
        if not self.pics or not self._alive:
            return False
        adj = self.get_vadjustment()
        top, bot = adj.get_value(), adj.get_value() + adj.get_page_size()
        vis, first = [], None
        for i, p in enumerate(self.pics):
            ok, r = p.compute_bounds(self.box)
            if not ok:
                continue
            y0, y1 = r.get_y(), r.get_y() + r.get_height()
            if first is None and y1 > top + 30:
                first = i
            if y1 >= top - 300 and y0 <= bot + 300:
                vis.append(i)
            elif y0 > bot + 300:
                break
        if first is not None and first != self._page:
            self._page = first
        if self.on_page:
            self.on_page((first or 0) + 1, len(self.pics))
        jobs = []
        for i in vis:
            dpi = self._dpi(i)
            if self.loaded.get(i, 0) < dpi * 0.85:
                jobs.append((self.gen, i, dpi, self.path, self.cache))
        mid = first or 0
        jobs.sort(key=lambda j: abs(j[1] - mid))
        with self._cv:
            self._jobs = jobs
            self._cv.notify_all()
        if jobs and self._worker is None:
            self._worker = threading.Thread(target=self._run, daemon=True)
            self._worker.start()
        if len(self.loaded) > 14:       # libère la mémoire des pages lointaines
            for i in sorted(self.loaded, key=lambda k: -abs(k - mid)):
                if len(self.loaded) <= 10:
                    break
                if i not in vis:
                    w, h = self.sizes[i]
                    self.pics[i].set_paintable(Gdk.Paintable.new_empty(int(w), int(h)))
                    del self.loaded[i]
        return False

    def _run(self):
        while True:
            with self._cv:
                while not self._jobs and self._alive:
                    self._cv.wait()
                if not self._alive:
                    return
                gen, i, dpi, path, cache = self._jobs.pop(0)
            if gen != self.gen:
                continue
            tex = None
            try:
                png = _pdf_render(path, cache, i + 1, dpi)
                if png:
                    tex = Gdk.Texture.new_from_filename(png)
            except Exception:
                traceback.print_exc()
            GLib.idle_add(self._done, gen, i, dpi, tex)

    def _done(self, gen, i, dpi, tex):
        if gen != self.gen or i >= len(self.pics):
            return False
        if tex is None:
            self.loaded[i] = 10 ** 6       # échec : ne pas réessayer en boucle
            return False
        if self.guess:                     # tailles inconnues (sans pdfinfo) : déduites de l'image
            w, h = tex.get_width() * 72 / dpi, tex.get_height() * 72 / dpi
            if abs(w / h - self.sizes[i][0] / self.sizes[i][1]) > 0.01:
                self.sizes[i] = (w, h)
                if self.zoom is not None:
                    self.pics[i].set_req((max(1, int(w * self.PX * self.zoom)), max(1, int(h * self.PX * self.zoom))))
        self.pics[i].set_paintable(tex)
        self.loaded[i] = dpi
        return False


# ---------------------------------------------------------------- un onglet

def _status(icon, title, desc='', buttons=()):
    sp = Adw.StatusPage(icon_name=icon, title=title, description=_esc(desc), vexpand=True)
    sp.add_css_class('compact')
    if buttons:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER)
        for i, (label, cb) in enumerate(buttons):
            b = Gtk.Button(label=label)
            b.add_css_class('pill')
            if i == 0:
                b.add_css_class('suggested-action')
            b.connect('clicked', lambda _b, f=cb: f())
            box.append(b)
        sp.set_child(box)
    return sp


def _tbtn(icon, tip, cb):
    b = Gtk.Button(icon_name=icon, tooltip_text=tip)
    b.add_css_class('flat')
    b.connect('clicked', lambda _b: cb())
    return b


class _Tab(Gtk.Box):
    def __init__(self, pane):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.pane = pane
        self.page = None
        self.path = None
        self.kind = None
        self.r = {}
        self.hist, self.hpos = [], -1
        self.gen = 0
        self._ready = 0
        self.disk = None
        self.mon = None
        self._mon_timer = 0
        self.mode = None
        self.modes = []
        self.editable = self.readonly = self.truncated = False
        self.enc, self.crlf = 'utf-8', False
        self.editor = self.web = self.md_sw = self.img = self.pdf = None
        self.csv_sw = self.dir_sw = None
        self._pv = {}
        self._syncing = False
        self._md_gen = 0
        self._banner_cb = None
        self.info = self.zoom_lbl = None
        self.tools = Gtk.Box(spacing=4)
        self.tools.add_css_class('fp-tools')
        self.banner = Adw.Banner()
        self.banner.connect('button-clicked', lambda *_: self._banner_cb and self._banner_cb())
        self.append(self.banner)
        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        self.append(self.stack)
        sp = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, valign=Gtk.Align.CENTER,
                     halign=Gtk.Align.CENTER)
        # roue arrêtée par défaut : elle ne tourne que pendant qu'elle est affichée (règle de perf)
        self.spinner = Gtk.Spinner(spinning=False, width_request=24, height_request=24)
        sp.append(self.spinner)
        lab = Gtk.Label(label='Chargement…')
        lab.add_css_class('dim-label')
        sp.append(lab)
        self.stack.add_named(sp, 'loading')
        self.stack.add_named(Gtk.Box(), 'blank')
        self.stack.set_visible_child_name('blank')
        self.stack.connect('notify::visible-child', self._stack_changed)
        self._disk_note = None

    # ---- état

    def name(self):
        return os.path.basename(self.path or '') or (self.path or 'Fichier')

    def is_dirty(self):
        return bool(self.editable and self.editor and self.editor.buf.get_modified())

    def discard(self):
        if self.editor:
            self.editor.buf.set_modified(False)

    def gicon(self):
        return _icon_for(self.path, self.kind)

    def _toast(self, msg):
        self.pane._toast(msg)

    # ---- chargement

    def load(self, path, push=True, keep=None, truncated=False, line=None):
        self.gen += 1
        gen = self.gen
        if push:
            self.hist = self.hist[:self.hpos + 1] + [path]
            self.hpos = len(self.hist) - 1
        if path != self.path:
            self._pv = {}
        self.path = path
        self._disk_note = None
        self._watch(path)
        self.pane._sync(self)
        GLib.timeout_add(200, self._show_loading, gen)

        def work():
            try:
                r = _probe(path, truncated)
            except Exception as e:
                traceback.print_exc()
                r = {'path': path, 'name': os.path.basename(path), 'kind': 'error', 'error': str(e)}
            GLib.idle_add(self._show, gen, r, keep, line)
        threading.Thread(target=work, daemon=True).start()

    def reload(self, keep_view=True):
        if self.path:
            self.load(self.path, push=False, keep=self._keep() if keep_view else None, truncated=self.truncated)

    def go_to(self, j):
        self.hpos = j
        self.load(self.hist[j], push=False)

    def _keep(self):
        k = {'mode': self.mode}
        if self.editor and self.r.get('text') is not None:
            k.update(self.editor.state())
        sw = {'md': self.md_sw, 'dir': self.dir_sw, 'pdf': self.pdf, 'csv': self.csv_sw}.get(self.kind)
        if sw is not None:
            k['pscroll'] = sw.get_vadjustment().get_value()
        return k

    def _stack_changed(self, *_a):
        self.spinner.set_spinning(self.stack.get_visible_child_name() == 'loading' and self.get_mapped())

    def do_unmap(self):
        self.spinner.set_spinning(False)
        Gtk.Box.do_unmap(self)

    def do_map(self):
        Gtk.Box.do_map(self)
        self._stack_changed()

    def _show_loading(self, gen):
        if gen == self.gen and self._ready != gen:
            self.stack.set_visible_child_name('loading')
        return False

    def _show(self, gen, r, keep, line):
        if gen != self.gen:
            return False
        self._ready = gen
        try:
            self._show_inner(r, keep or {}, line)
        except Exception as e:
            traceback.print_exc()
            self._card('dialog-error-symbolic', 'Affichage impossible', str(e), open_btn=True)
        self.pane._sync(self)
        return False

    def _clear_tools(self):
        while (c := self.tools.get_first_child()):
            self.tools.remove(c)
        self.info = None
        self.zoom_lbl = None

    def _info(self, text):
        if self.info is None:
            self.info = Gtk.Label(ellipsize=Pango.EllipsizeMode.END)
            self.info.add_css_class('fp-info')
            self.tools.append(self.info)
        self.info.set_text(text)

    def _show_inner(self, r, keep, line):
        self.r = r
        self.kind = k = r['kind']
        self.disk = r.get('stamp')
        self.readonly = bool(r.get('readonly'))
        self.truncated = bool(r.get('truncated'))
        self.editable = 'text' in r and not self.readonly
        self._pv = {}
        self._clear_tools()
        self.modes = []
        if 'text' in r:
            ed = self._ensure_editor()
            ed.set_content(r['text'], r.get('lang'), r.get('spans'), self.readonly, r.get('longline'))
            self.enc, self.crlf = r['enc'], r['crlf']
            r['_ver0'] = ed.ver
            if keep.get('cursor') is not None:
                ed.restore(keep)
            if line:
                ed.goto_line(line)
        self._update_banner()
        if k == 'dir':
            self._show_dir(r, keep)
        elif k == 'missing':
            self._card('dialog-question-symbolic', 'Fichier introuvable', tilde(r['path']))
        elif k == 'error':
            self._card('dialog-error-symbolic', 'Lecture impossible', r.get('error', ''), open_btn=True)
        elif k == 'binary':
            desc = f'{r.get("type", "Fichier")}\n{human_size(r.get("size", 0))} · modifié le {human_date(r.get("mtime"))}'
            if r.get('note'):
                desc = r['note'] + '\n' + desc
            self._card('application-x-executable-symbolic', r['name'], desc, open_btn=True)
            self._set_card_icon(r['path'])
        elif k == 'pdf':
            self._show_pdf(r, keep)
        else:
            self.modes = {'md': [('preview', 'Aperçu'), ('source', 'Source')],
                          'html': [('preview', 'Aperçu'), ('source', 'Source')] if webkit() else [],
                          'csv': [('table', 'Tableau'), ('source', 'Texte')],
                          'image': [('preview', 'Image'), ('source', 'Source')] if 'text' in r else [],
                          'text': []}.get(k, [])
            if self.modes:
                self._mode_toggle()
            default = self.modes[0][0] if self.modes else ('source' if 'text' in r else 'preview')
            if k == 'image' and r.get('texture') is None and 'text' in r:
                default = 'source'
            want = keep.get('mode')
            mode = want if want in [m for m, _l in self.modes] else default
            self._set_mode(mode, keep=keep)

    def _ensure_editor(self):
        if self.editor is None:
            self.editor = _Editor()
            self.editor.buf.connect('modified-changed', lambda *_: (self.pane._sync(self), self._update_banner()))
            self.stack.add_named(self.editor, 'source')
        return self.editor

    def _banner(self, title, button=None, cb=None):
        if not title:
            self.banner.set_revealed(False)
            self._banner_cb = None
            return
        self.banner.set_title(_esc(title))
        self.banner.set_button_label(button or None)
        self._banner_cb = cb
        self.banner.set_revealed(True)

    def _update_banner(self, *_a):
        """Un seul bandeau, le plus important : fichier supprimé > changé sur le disque > modifications non
        enregistrées > fichier tronqué."""
        dirty = self.is_dirty()
        note = self._disk_note
        if note == 'deleted':
            if dirty:
                self._banner('Le fichier a été supprimé ou déplacé : tes modifications ne sont que dans cet onglet',
                             'Enregistrer', self.save)
            else:
                self._banner('Le fichier a été supprimé ou déplacé', 'Fermer', lambda: self.pane._close_tab(self))
        elif note == 'changed' and dirty:
            self._banner('Le fichier a changé sur le disque pendant que tu le modifiais', 'Recharger',
                         self.pane._reload_clicked)
        elif dirty:
            self._banner('Modifications non enregistrées', 'Enregistrer', self.save)
        elif self.truncated:
            self._banner(f'Début du fichier seulement ({human_size(TRUNC)} sur '
                         f'{human_size(self.r.get("size", 0))}), en lecture seule', 'Ouvrir ailleurs',
                         self.pane._open_default)
        else:
            self._banner(None)

    def _replace(self, name, widget):
        old = self.stack.get_child_by_name(name)
        if old is not None:
            self.stack.remove(old)
        self.stack.add_named(widget, name)
        self.stack.set_visible_child(widget)

    def _card(self, icon, title, desc='', buttons=(), open_btn=False):
        btns = list(buttons)
        if open_btn and self.path and os.path.exists(self.path):
            label = 'Ouvrir dans le navigateur' if self.kind == 'html' else 'Ouvrir avec l’appli par défaut'
            btns.insert(0 if self.kind == 'html' else len(btns),
                        (label, self.pane._open_browser if self.kind == 'html' else self.pane._open_default))
        self._replace('card', _status(icon, title, desc, btns))

    def _set_card_icon(self, path):
        sp = self.stack.get_child_by_name('card')
        try:
            ct = Gio.content_type_guess(path, None)[0]
            names = Gio.content_type_get_symbolic_icon(ct).get_names()
            theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
            for n in names:
                if theme.has_icon(n):
                    sp.set_icon_name(n)
                    break
        except Exception:
            pass

    # ---- modes (aperçu / source / tableau)

    def _mode_toggle(self):
        box = Gtk.Box()
        box.add_css_class('linked')
        self._mode_btns = {}
        first = None
        for key, label in self.modes:
            b = Gtk.ToggleButton(label=label)
            b.add_css_class('fp-seg')
            if first is None:
                first = b
            else:
                b.set_group(first)
            b.connect('toggled', self._mode_toggled, key)
            self._mode_btns[key] = b
            box.append(b)
        self.tools.append(box)

    def _mode_toggled(self, b, key):
        if b.get_active() and not self._syncing and key != self.mode:
            try:
                self._set_mode(key, user=True)
            except Exception:
                traceback.print_exc()

    def _set_mode(self, mode, keep=None, user=False):
        keep = keep or {}
        self.mode = mode
        self._syncing = True
        for key, b in getattr(self, '_mode_btns', {}).items():
            if self.modes:
                b.set_active(key == mode)
        self._syncing = False
        k = self.kind
        # nettoie les outils propres au mode précédent (garde la bascule)
        keepw = self.tools.get_first_child() if self.modes else None
        c = self.tools.get_first_child()
        while c:
            nxt = c.get_next_sibling()
            if c is not keepw:
                self.tools.remove(c)
            c = nxt
        self.info = None
        self.zoom_lbl = None
        if mode == 'source':
            self.stack.set_visible_child(self.editor)
            n = self.editor.buf.get_line_count()
            extra = []
            if self.enc not in ('utf-8', 'utf-8-sig'):
                extra.append(self.enc.upper())
            if self.crlf:
                extra.append('CRLF')
            self._info(' · '.join([f'{n} ligne' + ('s' if n > 1 else '')] + extra))
            if k == 'html':
                b = Gtk.Button(tooltip_text='Ouvrir la page dans le navigateur', valign=Gtk.Align.CENTER,
                               child=Adw.ButtonContent(icon_name='web-browser-symbolic', label='Navigateur'))
                b.add_css_class('flat')
                b.add_css_class('fp-seg')
                b.connect('clicked', lambda _b: self.pane._open_browser())
                self.tools.append(b)
            if user:
                self.editor.view.grab_focus()
        elif k == 'md':
            self._render_md(keep.get('pscroll'))
        elif k == 'html':
            self._render_html()
        elif k == 'csv':
            self._render_csv(keep.get('pscroll'))
        elif k == 'image':
            self._show_image(self.r)

    # ---- Markdown

    def _render_md(self, pscroll=None):
        if self.md_sw is None:
            self.md_sw = Gtk.ScrolledWindow(vexpand=True, hexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
            self.md_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=14, margin_bottom=40,
                                  margin_start=18, margin_end=18)
            self.md_box.add_css_class('fp-md')
            clamp = Adw.Clamp(maximum_size=820, tightening_threshold=600, child=self.md_box)
            self.md_sw.set_child(clamp)
            self.stack.add_named(self.md_sw, 'md')
        self.stack.set_visible_child(self.md_sw)
        ver = self.editor.ver
        if self._pv.get('md') == ver:
            return
        self._pv['md'] = ver
        text = self.editor.get_text()
        self._md_gen += 1
        gen = self._md_gen
        while (c := self.md_box.get_first_child()):
            self.md_box.remove(c)
        if _md is None:
            lab = Gtk.Label(label=text, xalign=0, wrap=True, selectable=True)
            self.md_box.append(lab)
            return
        blocks = _md.split_blocks(text)
        ctx = {'cwd': os.path.dirname(self.path), 'toast': self._toast, 'on_link': self._link,
               'key': 'viewer:' + self.path}
        state = {'i': 0}

        def step():
            if gen != self._md_gen:
                return False
            end = min(len(blocks), state['i'] + 30)
            for b in blocks[state['i']:end]:
                try:
                    self.md_box.append(_md.build(b, ctx))
                except Exception:
                    traceback.print_exc()
                    self.md_box.append(Gtk.Label(label=b, xalign=0, wrap=True, selectable=True))
            state['i'] = end
            if end < len(blocks):
                return True
            if pscroll:
                GLib.timeout_add(80, lambda: (self.md_sw.get_vadjustment().set_value(pscroll), False)[1])
            return False
        if step():
            GLib.idle_add(step)

    def _link(self, uri):
        """Lien cliqué dans un aperçu : web -> navigateur, fichier local -> ouvert ici."""
        try:
            scheme = GLib.Uri.peek_scheme(uri) or ''
            if uri.startswith('#'):
                return True
            if scheme and scheme != 'file':
                _launch_uri(uri, self.get_root())
                return True
            p = uri.split('#', 1)[0]
            if scheme == 'file':
                p = GLib.filename_from_uri(p)[0]
            else:
                p = GLib.Uri.unescape_string(p) or p
                p = os.path.normpath(os.path.join(os.path.dirname(self.path), os.path.expanduser(p)))
            self.pane._navigate(self, p)
        except Exception:
            traceback.print_exc()
        return True

    # ---- HTML (WebKit)

    def _web_view(self):
        if self.web is None:
            WK = webkit()
            v = WK.WebView(network_session=_session())
            s = v.get_settings()
            s.set_enable_javascript(True)
            s.set_enable_developer_extras(False)
            s.set_enable_back_forward_navigation_gestures(False)
            v.connect('decide-policy', self._decide)
            v.connect('web-process-terminated', self._web_crashed)
            v.set_vexpand(True)
            v.set_hexpand(True)
            self.web = v
            self.stack.add_named(v, 'web')
        return self.web

    def _decide(self, view, decision, dtype):
        WK = webkit()
        try:
            if dtype == WK.PolicyDecisionType.RESPONSE:
                if not decision.is_mime_type_supported():
                    decision.ignore()        # pas de téléchargement
                    return True
                return False
            action = decision.get_navigation_action()
            uri = action.get_request().get_uri() or ''
            scheme = (GLib.Uri.peek_scheme(uri) or '').lower()
            user = action.is_user_gesture() or action.get_navigation_type() == WK.NavigationType.LINK_CLICKED
            if scheme in NET_SCHEMES:
                decision.ignore()
                if user:
                    _launch_uri(uri, self.get_root())
                return True
            if scheme == 'file':
                p = GLib.filename_from_uri(uri.split('#', 1)[0])[0]
                if os.path.normpath(p) != os.path.normpath(self.path or '') and user:
                    decision.ignore()
                    self.pane._navigate(self, p)
                    return True
            if dtype == WK.PolicyDecisionType.NEW_WINDOW_ACTION:
                decision.ignore()
                return True
        except Exception:
            traceback.print_exc()
        return False

    def _web_crashed(self, view, reason):
        self._card('dialog-warning-symbolic', 'L’aperçu s’est arrêté', 'Le moteur web a planté.',
                   buttons=[('Réessayer', lambda: self.reload())], open_btn=True)

    def _no_web(self, what):
        why = NO_WEBKIT
        btns = []
        if self.modes:
            btns.append(('Voir la source', lambda: self._set_mode('source', user=True)))
        self._card('web-browser-symbolic', f'Aperçu {what} indisponible', why, buttons=btns, open_btn=True)

    def _render_html(self):
        if not webkit():
            self._no_web('web')
            return
        v = self._web_view()
        self.stack.set_visible_child(v)
        ver = self.editor.ver if self.editor else 0
        if self._pv.get('html') == ver:
            return
        self._pv['html'] = ver
        uri = Gio.File.new_for_path(self.path).get_uri()
        if self.is_dirty():
            v.load_html(self.editor.get_text(), uri)     # aperçu des modifications non enregistrées
        else:
            v.load_uri(uri)

    # ---- PDF

    def _show_pdf(self, r, keep):
        info = r.get('pdf')
        if info and info.get('pages'):
            if self.pdf is None:
                self.pdf = _PdfView(on_zoom=self._zoom_label, on_page=self._page_label)
                self.stack.add_named(self.pdf, 'pdf')
            self.stack.set_visible_child(self.pdf)
            self.pdf.set_doc(r['path'], info['pages'], info['cache'], info.get('guess', False))
            self._zoom_tools(self.pdf)
            self._info(f'{len(info["pages"])} page' + ('s' if len(info['pages']) > 1 else ''))
            if keep.get('pscroll'):
                GLib.timeout_add(120, lambda: (self.pdf.get_vadjustment().set_value(keep['pscroll']), False)[1])
        elif info and info.get('error'):
            self._card('x-office-document-symbolic', r['name'], f'PDF illisible : {info["error"]}', open_btn=True)
        elif webkit():
            v = self._web_view()
            self.stack.set_visible_child(v)
            v.load_uri(Gio.File.new_for_path(r['path']).get_uri())
        else:
            self._card('x-office-document-symbolic', r['name'],
                       'Aperçu PDF indisponible : pdftoppm est absent (paquet poppler-utils).', open_btn=True)

    def _page_label(self, cur, n):
        if self.info is not None:
            self.info.set_text(f'Page {cur} / {n}')

    # ---- images

    def _show_image(self, r):
        tex = r.get('texture')
        if tex is None:
            self._card('image-x-generic-symbolic', r['name'], 'Image illisible ici.', open_btn=True)
            return
        if self.img is None:
            self.img = _ImageView(on_zoom=self._zoom_label)
            self.stack.add_named(self.img, 'image')
        if self.img.pic.get_paintable() is not tex:
            self.img.set_texture(tex)
        self.stack.set_visible_child(self.img)
        self._zoom_tools(self.img)
        self._info(f'{tex.get_width()} × {tex.get_height()}' + (f' · {r["imgnote"]}' if r.get('imgnote') else ''))

    def _zoom_tools(self, view):
        box = Gtk.Box()
        box.add_css_class('linked')
        box.append(_tbtn('zoom-out-symbolic', 'Réduire (Ctrl + molette)', lambda: view.step(-1)))
        self.zoom_lbl = Gtk.Button(label=view.label(), tooltip_text='Ajuster / taille réelle')
        self.zoom_lbl.add_css_class('flat')
        self.zoom_lbl.add_css_class('fp-zoomlbl')
        self.zoom_lbl.connect('clicked', lambda _b: view.set_zoom(1.0 if view.zoom is None else None))
        box.append(self.zoom_lbl)
        box.append(_tbtn('zoom-in-symbolic', 'Agrandir (Ctrl + molette)', lambda: view.step(1)))
        self.tools.append(box)

    def _zoom_label(self, text):
        if self.zoom_lbl is not None:
            self.zoom_lbl.set_label(text)

    # ---- CSV

    def _render_csv(self, pscroll=None):
        ver = self.editor.ver
        if self._pv.get('csv') == ver and self.csv_sw is not None:
            self.stack.set_visible_child(self.csv_sw)
            self._csv_info(self._pv.get('csv_table'))
            return
        self._pv['csv'] = ver
        if ver == self.r.get('_ver0') and 'table' in self.r:
            self._csv_show(self.r['table'], pscroll)
            return
        text, ext, gen = self.editor.get_text(), _ext(self.path), self.gen

        def work():
            t = _parse_csv(text, ext)
            GLib.idle_add(lambda: (gen == self.gen and self.mode == 'table' and self._csv_show(t), False)[1])
        threading.Thread(target=work, daemon=True).start()

    def _csv_info(self, t):
        if not t:
            return
        rows = t['rows']
        ncol = max((len(x) for x in rows), default=0)
        n = max(0, t['total'] - 1)
        txt = f'{n} ligne' + ('s' if n > 1 else '') + f' × {ncol} colonne' + ('s' if ncol > 1 else '')
        if t['total'] > len(rows):
            txt += f' (les {CSV_ROWS} premières)'
        self._info(txt)

    def _csv_show(self, t, pscroll=None):
        self._pv['csv_table'] = t
        rows = t['rows']
        head, body = (rows[0], rows[1:]) if rows else ([], [])
        ncol = min(CSV_COLS, max((len(x) for x in rows), default=0))
        cv = Gtk.ColumnView(show_row_separators=True, show_column_separators=True, reorderable=False)
        cv.add_css_class('data-table')
        cv.add_css_class('fp-csv')
        model = Gtk.StringList.new([str(i) for i in range(len(body))])
        cv.set_model(Gtk.NoSelection(model=model))

        def setup(_f, item):
            lab = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=40)
            item.set_child(lab)

        for c in range(ncol):
            f = Gtk.SignalListItemFactory()
            f.connect('setup', setup)

            def bind(_f, item, c=c):
                row = body[int(item.get_item().get_string())]
                val = row[c] if c < len(row) else ''
                item.get_child().set_text(val.replace('\n', ' ⏎ '))
            f.connect('bind', bind)
            title = (head[c] if c < len(head) else '') or f'Colonne {c + 1}'
            col = Gtk.ColumnViewColumn(title=title, factory=f, resizable=True)
            cv.append_column(col)
        sw = Gtk.ScrolledWindow(vexpand=True, hexpand=True, child=cv)
        self.csv_sw = sw
        self._replace('csv', sw)
        self._csv_info(t)
        if t.get('error'):
            self._toast(f'CSV mal formé : {t["error"]}')
        if pscroll:
            GLib.timeout_add(120, lambda: (sw.get_vadjustment().set_value(pscroll), False)[1])

    # ---- dossiers

    def _show_dir(self, r, keep):
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class('fp-dir')
        lb.connect('row-activated', lambda _lb, row: self.pane._navigate(self, row.fp_path))
        parent = os.path.dirname(r['path'])
        if parent and parent != r['path']:
            lb.append(self._dir_row(parent, '..', True, None, None, 'go-up-symbolic'))
        for name, isdir, size, mt in r['entries']:
            lb.append(self._dir_row(os.path.join(r['path'], name), name, isdir, size, mt))
        n = r['total']
        if n > len(r['entries']):
            row = Gtk.ListBoxRow(activatable=False, selectable=False)
            lab = Gtk.Label(label=f'… et {n - len(r["entries"])} autres', xalign=0)
            lab.add_css_class('dim-label')
            row.set_child(lab)
            lb.append(row)
        sw = Gtk.ScrolledWindow(vexpand=True, hexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=lb)
        self.dir_sw = sw
        self._replace('dir', sw)
        self._info(f'{n} élément' + ('s' if n > 1 else '') if n else 'Dossier vide')
        if keep.get('pscroll'):
            GLib.timeout_add(80, lambda: (sw.get_vadjustment().set_value(keep['pscroll']), False)[1])

    def _dir_row(self, path, name, isdir, size, mt, icon=None):
        row = Gtk.ListBoxRow()
        row.fp_path = path
        box = Gtk.Box(spacing=10)
        box.add_css_class('fp-dirrow')
        img = Gtk.Image.new_from_icon_name(icon) if icon else Gtk.Image.new_from_gicon(
            _icon_for(name, 'dir' if isdir else None))
        box.append(img)
        lab = Gtk.Label(label=name, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.MIDDLE)
        if name.startswith('.') and name != '..':
            lab.add_css_class('dim-label')
        box.append(lab)
        if mt is not None:
            meta = Gtk.Label(label=('' if isdir else human_size(size) + ' · ') + time.strftime('%d/%m/%y', time.localtime(mt)))
            meta.add_css_class('fp-info')
            box.append(meta)
        row.set_child(box)
        row.set_tooltip_text(path)
        return row

    # ---- enregistrement

    def save(self):
        if not self.editable or not self.editor or not self.path:
            return False
        text = self.editor.get_text()
        if self.crlf:
            text = text.replace('\n', '\r\n')
        note = ''
        try:
            data = text.encode(self.enc)
        except (UnicodeEncodeError, LookupError):
            data, self.enc, note = text.encode('utf-8'), 'utf-8', ' (en UTF-8)'
        err = _write(self.path, data)
        if err:
            self._toast(f'Impossible d’enregistrer : {err}')
            return False
        try:
            st = os.stat(self.path)
            self.disk = (st.st_mtime_ns, st.st_size)
        except OSError:
            self.disk = None
        self._disk_note = None
        self.editor.buf.set_modified(False)
        self._update_banner()
        self._pv.pop('html', None)
        self._toast(f'« {self.name()} » enregistré{note}')
        self.pane._sync(self)
        return True

    # ---- surveillance du disque

    def _watch(self, path):
        if self.mon is not None and getattr(self.mon, 'fp_path', None) == path:
            return
        self._unwatch()
        try:
            mon = Gio.File.new_for_path(path).monitor(Gio.FileMonitorFlags.WATCH_MOVES, None)
            mon.set_rate_limit(300)
            mon.fp_path = path
            mon.connect('changed', self._on_disk)
            self.mon = mon
        except GLib.Error:
            self.mon = None

    def _unwatch(self):
        if self.mon is not None:
            self.mon.cancel()
            self.mon = None

    def _on_disk(self, _mon, _f, _o, ev):
        if ev in (Gio.FileMonitorEvent.ATTRIBUTE_CHANGED, Gio.FileMonitorEvent.PRE_UNMOUNT):
            return
        if self._mon_timer:
            GLib.source_remove(self._mon_timer)
        self._mon_timer = GLib.timeout_add(350, self._check_disk)

    def _check_disk(self):
        self._mon_timer = 0
        if not self.path:
            return False
        try:
            if self.kind == 'dir':
                self.reload()
                return False
            try:
                st = os.stat(self.path)
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
            if stamp == self.disk:
                return False
            if stamp is None:
                self.disk = None
                if self.kind != 'missing':
                    self._disk_note = 'deleted'
                    self._update_banner()
                return False
            if self.is_dirty():
                self._disk_note = 'changed'
                self._update_banner()
                return False
            self.reload()
        except Exception:
            traceback.print_exc()
        return False

    def _force_reload(self):
        self.discard()
        self.reload()

    def cleanup(self):
        self.gen += 1
        self._unwatch()
        if self._mon_timer:
            GLib.source_remove(self._mon_timer)
            self._mon_timer = 0
        if self.pdf is not None:
            self.pdf.stop()
        if self.web is not None:
            try:
                self.web.stop_loading()
            except Exception:
                pass


def _write(path, data):
    """Écriture atomique (fichier temporaire puis renommage), droits conservés. Renvoie un message d'erreur ou None."""
    target = os.path.realpath(path)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(target) + '.', suffix='~',
                                   dir=os.path.dirname(target))
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(target):
            shutil.copymode(target, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, target)
        return None
    except OSError:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        try:     # dossier non modifiable mais fichier modifiable : écriture directe
            with open(target, 'wb') as f:
                f.write(data)
            return None
        except OSError as e:
            return e.strerror or str(e)


# ---------------------------------------------------------------- le panneau

class FilePane(Gtk.Box):
    """Panneau latéral de fichiers (onglets). Voir le docstring du module."""

    def __init__(self, on_close=None, toast=None, open_external=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class('fp-pane')
        self.set_size_request(300, -1)
        self.on_close = on_close
        self.toast_cb = toast
        self.open_external = open_external
        self._dialog = None

        # en-tête : précédent/suivant, nom + chemin, fermer
        head = Gtk.Box(spacing=4)
        head.add_css_class('fp-header')
        nav = Gtk.Box()
        nav.add_css_class('linked')
        self.back = _tbtn('go-previous-symbolic', 'Précédent (Alt + ←)', lambda: self._go(-1))
        self.fwd = _tbtn('go-next-symbolic', 'Suivant (Alt + →)', lambda: self._go(1))
        nav.append(self.back)
        nav.append(self.fwd)
        head.append(nav)
        self.icon = Gtk.Image.new_from_icon_name('text-x-generic-symbolic')
        self.icon.add_css_class('fp-icon')
        head.append(self.icon)
        tb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        row = Gtk.Box(spacing=6)
        self.title = Gtk.Label(label='Fichiers', xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.title.add_css_class('fp-title')
        row.append(self.title)
        self.dirty_pill = Gtk.Label(label='modifié', visible=False, valign=Gtk.Align.CENTER)
        self.dirty_pill.add_css_class('fp-pill')
        self.dirty_pill.add_css_class('fp-dirty')
        row.append(self.dirty_pill)
        self.ro_pill = Gtk.Label(label='lecture seule', visible=False, valign=Gtk.Align.CENTER)
        self.ro_pill.add_css_class('fp-pill')
        row.append(self.ro_pill)
        tb.append(row)
        self.sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.START)
        self.sub.add_css_class('fp-path')
        tb.append(self.sub)
        head.append(tb)
        head.append(_tbtn('window-close-symbolic', 'Fermer le panneau', self._request_close))
        self.append(head)

        # barre d'outils : outils de l'onglet | enregistrer, recharger, ouvrir…
        bar = Gtk.Box(spacing=2)
        bar.add_css_class('fp-toolbar')
        self.slot = Gtk.Box(hexpand=True)
        bar.append(self.slot)
        self.save_btn = Gtk.Button(label='Enregistrer', tooltip_text='Enregistrer (Ctrl + S)', visible=False,
                                   valign=Gtk.Align.CENTER)
        self.save_btn.add_css_class('suggested-action')
        self.save_btn.add_css_class('fp-save')
        self.save_btn.connect('clicked', lambda _b: self.save())
        bar.append(self.save_btn)
        self.acts = [
            _tbtn('view-refresh-symbolic', 'Recharger', self._reload_clicked),
            _tbtn('document-open-symbolic', 'Ouvrir avec l’appli par défaut', self._open_default),
            _tbtn('text-editor-symbolic', 'Ouvrir dans VS Code', lambda: self._external('code')),
            _tbtn('folder-open-symbolic', 'Ouvrir le dossier', self._open_folder),
        ]
        for b in self.acts:
            bar.append(b)
        more = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        pop = Gtk.Popover(child=more)
        for label, cb in (('Ouvrir un terminal ici', lambda: self._external('terminal')),
                          ('Copier le chemin', self._copy_path)):
            b = Gtk.Button(label=label)
            b.add_css_class('flat')
            b.get_child().set_xalign(0)
            b.connect('clicked', lambda _b, f=cb: (pop.popdown(), f()))
            more.append(b)
        self.more = Gtk.MenuButton(icon_name='view-more-symbolic', popover=pop, tooltip_text='Plus')
        self.more.add_css_class('flat')
        bar.append(self.more)
        self.append(bar)

        # onglets
        self.tv = Adw.TabView(vexpand=True)
        try:
            self.tv.set_shortcuts(Adw.TabViewShortcuts.NONE)    # pas de raccourcis globaux à la fenêtre
        except Exception:
            pass
        self.tv.connect('close-page', self._on_close_page)
        self.tv.connect('notify::selected-page', lambda *_: self._sync())
        tabs = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bar2 = Adw.TabBar(view=self.tv, autohide=True)
        bar2.add_css_class('fp-tabbar')
        tabs.append(bar2)
        tabs.append(self.tv)
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(_status('document-open-symbolic', 'Aucun fichier ouvert',
                                     'Clique sur un fichier dans la conversation pour l’afficher ici.'), 'empty')
        self.stack.add_named(tabs, 'tabs')
        self.stack.set_visible_child_name('empty')
        self.append(self.stack)

        sc = Gtk.ShortcutController(scope=Gtk.ShortcutScope.LOCAL)
        for trig, fn in (('<Control>s', lambda: self.save()), ('<Alt>Left', lambda: self._go(-1)),
                         ('<Alt>Right', lambda: self._go(1)), ('F5', self._reload_clicked)):
            sc.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(trig),
                                             Gtk.CallbackAction.new(lambda *_a, f=fn: (f(), True)[1])))
        self.add_controller(sc)
        self._sync()

    # ---- API publique

    def open(self, path, line=None):
        """Ouvre un fichier ou un dossier (nouvel onglet, ou celui qui l'affiche déjà)."""
        try:
            path, l2 = _norm(path)
            if not path:
                return
            line = line or l2
            for t in self._tabs():
                if t.path == path:
                    self.tv.set_selected_page(t.page)
                    if line and t.editor and t.r.get('text') is not None:
                        if t.mode != 'source' and t.modes:
                            t._set_mode('source')
                        t.editor.goto_line(line)
                    return
            tab = _Tab(self)
            tab.page = self.tv.append(tab)
            tab.page.set_title(os.path.basename(path) or path)
            self.tv.set_selected_page(tab.page)
            self.stack.set_visible_child_name('tabs')
            tab.load(path, line=line)
            self._trim()
        except Exception as e:
            traceback.print_exc()
            self._toast(f'Impossible d’ouvrir : {e}')

    def current_path(self):
        t = self._cur()
        return t.path if t else None

    def reload(self):
        """Recharge l'onglet affiché. S'il a des modifications non enregistrées : bandeau, sans rien perdre."""
        t = self._cur()
        if not t:
            return
        if t.is_dirty():
            t._disk_note = 'changed'
            t._update_banner()
        else:
            t.reload()

    def save(self):
        t = self._cur()
        return bool(t and t.is_dirty() and t.save())

    def has_unsaved(self):
        return any(t.is_dirty() for t in self._tabs())

    def maybe_close(self, then=None):
        """Demande quoi faire des modifications non enregistrées, ferme tous les onglets, puis then()."""
        dirty = [t for t in self._tabs() if t.is_dirty()]

        def finish():
            for t in self._tabs():
                t.cleanup()
                t.discard()
            while self.tv.get_n_pages():
                self.tv.close_page(self.tv.get_nth_page(0))
            self.stack.set_visible_child_name('empty')
            self._sync()
            if then:
                then()
        if not dirty:
            finish()
            return
        if len(dirty) == 1:
            heading, body = 'Enregistrer les modifications ?', f'« {dirty[0].name()} » a été modifié.'
        else:
            heading, body = 'Enregistrer les modifications ?', f'{len(dirty)} fichiers ont été modifiés.'

        def resp(r):
            if r == 'save':
                if all(t.save() for t in dirty):
                    finish()
            elif r == 'discard':
                finish()
        self._ask(heading, body, [('cancel', 'Annuler'), ('discard', 'Fermer sans enregistrer'),
                                  ('save', 'Enregistrer' if len(dirty) == 1 else 'Tout enregistrer')], resp)

    # ---- interne

    def _tabs(self):
        return [self.tv.get_nth_page(i).get_child() for i in range(self.tv.get_n_pages())]

    def _cur(self):
        p = self.tv.get_selected_page()
        return p.get_child() if p else None

    def _toast(self, msg):
        if self.toast_cb:
            try:
                self.toast_cb(msg)
            except Exception:
                traceback.print_exc()

    def _ask(self, heading, body, responses, cb):
        d = Adw.AlertDialog(heading=heading, body=body)
        for rid, label in responses:
            d.add_response(rid, label)
        ids = [r for r, _l in responses]
        if 'discard' in ids:
            d.set_response_appearance('discard', Adw.ResponseAppearance.DESTRUCTIVE)
        if 'save' in ids:
            d.set_response_appearance('save', Adw.ResponseAppearance.SUGGESTED)
            d.set_default_response('save')
        d.set_close_response('cancel')

        def on_resp(_d, rid):
            self._dialog = None
            try:
                cb(rid)
            except Exception:
                traceback.print_exc()
        d.connect('response', on_resp)
        self._dialog = d
        d.present(self if self.get_root() else None)

    def _confirm(self, tab, then, cancel=None):
        """Si l'onglet a des modifications : Enregistrer / Ne pas enregistrer / Annuler, puis then()."""
        if not tab.is_dirty():
            then()
            return

        def resp(r):
            if r == 'save' and tab.save():
                then()
            elif r == 'discard':
                tab.discard()
                then()
            elif cancel:
                cancel()
        self._ask('Enregistrer les modifications ?', f'« {tab.name()} » a des modifications non enregistrées.',
                  [('cancel', 'Annuler'), ('discard', 'Ne pas enregistrer'), ('save', 'Enregistrer')], resp)

    def _on_close_page(self, tv, page):
        tab = page.get_child()

        def ok():
            tab.cleanup()
            tv.close_page_finish(page, True)
            if tv.get_n_pages() == 0:
                self.stack.set_visible_child_name('empty')
                self._sync()
        self._confirm(tab, ok, lambda: tv.close_page_finish(page, False))
        return True

    def _close_tab(self, tab):
        if tab.page is not None:
            self.tv.close_page(tab.page)

    def _trim(self):
        tabs = self._tabs()
        cur = self._cur()
        extra = len(tabs) - MAX_TABS
        for t in tabs:
            if extra <= 0:
                break
            if t is not cur and not t.is_dirty():
                self.tv.close_page(t.page)
                extra -= 1

    def _navigate(self, tab, path):
        path, line = _norm(path)
        if path:
            self._confirm(tab, lambda: tab.load(path, line=line))

    def _go(self, d):
        t = self._cur()
        if t and 0 <= t.hpos + d < len(t.hist):
            j = t.hpos + d
            self._confirm(t, lambda: t.go_to(j))

    def _reload_clicked(self):
        t = self._cur()
        if not t:
            return
        if t.is_dirty():
            self._ask('Recharger le fichier ?', 'Les modifications non enregistrées seront perdues.',
                      [('cancel', 'Annuler'), ('discard', 'Recharger')],
                      lambda r: r == 'discard' and t._force_reload())
        else:
            t.reload()

    def _open_default(self):
        p = self.current_path()
        if p:
            _launch_file(p, self.get_root(), self._toast)

    def _open_browser(self):
        p = self.current_path()
        if p:
            _launch_uri(Gio.File.new_for_path(p).get_uri(), self.get_root(), self._toast)

    def _open_folder(self):
        p = self.current_path()
        if not p:
            return
        if os.path.isdir(p):
            if self.open_external:
                self.open_external(p, 'folder')
            else:
                _launch_file(p, self.get_root(), self._toast)
        else:
            _launch_file(p, self.get_root(), self._toast, folder=True)

    def _external(self, how):
        p = self.current_path()
        if not p:
            return
        if how == 'terminal' and not os.path.isdir(p):
            p = os.path.dirname(p)
        if self.open_external:
            try:
                self.open_external(p, how)
            except Exception as e:
                self._toast(f'Impossible d’ouvrir : {e}')
        else:
            self._toast('Action indisponible')

    def _copy_path(self):
        p = self.current_path()
        if p:
            self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(p))
            self._toast('Chemin copié')

    def _sync(self, tab=None):
        """Met à jour l'en-tête (et le titre de l'onglet `tab`)."""
        if tab is not None and tab.page is not None:
            dirty = tab.is_dirty()
            tab.page.set_title(('• ' if dirty else '') + tab.name())
            tab.page.set_tooltip(_esc(tab.path or ''))
            tab.page.set_icon(tab.gicon())
        cur = self._cur()
        if tab is not None and tab is not cur:
            return
        t = cur
        if not t or not t.path:
            self.title.set_text('Fichiers')
            self.sub.set_text('')
            self.icon.set_from_icon_name('folder-documents-symbolic')
            for w in (self.back, self.fwd, *self.acts, self.more):
                w.set_sensitive(False)
            self.save_btn.set_visible(False)
            self.dirty_pill.set_visible(False)
            self.ro_pill.set_visible(False)
            if (c := self.slot.get_first_child()):
                self.slot.remove(c)
            return
        dirty = t.is_dirty()
        self.title.set_text(t.name())
        self.title.set_tooltip_text(t.path)
        self.sub.set_text(tilde(os.path.dirname(t.path)))
        self.sub.set_tooltip_text(t.path)
        self.icon.set_from_gicon(t.gicon())
        self.dirty_pill.set_visible(dirty)
        self.ro_pill.set_visible(t.readonly)
        self.save_btn.set_visible(t.editable)
        self.save_btn.set_sensitive(dirty)
        self.back.set_sensitive(t.hpos > 0)
        self.fwd.set_sensitive(t.hpos < len(t.hist) - 1)
        for w in (*self.acts, self.more):
            w.set_sensitive(True)
        c = self.slot.get_first_child()
        if c is not t.tools:
            if c is not None:
                self.slot.remove(c)
            if t.tools.get_parent() is not None:
                t.tools.get_parent().remove(t.tools)
            self.slot.append(t.tools)

    def _request_close(self):
        self.maybe_close(self.on_close)


CSS = """
.fp-pane { background-color: @view_bg_color; }
.fp-header { padding: 6px 6px 2px 6px; }
.fp-icon { opacity: 0.7; margin: 0 2px 0 4px; }
.fp-title { font-weight: bold; }
.fp-path { font-size: 0.8em; opacity: 0.6; }
.fp-pill { font-size: 0.72em; font-weight: bold; border-radius: 99px; padding: 1px 7px; background: alpha(currentColor, 0.1); }
.fp-pill.fp-dirty { background: alpha(#FBC02D, 0.28); }
.fp-toolbar { padding: 2px 6px 5px 6px; border-bottom: 1px solid alpha(currentColor, 0.1); }
.fp-toolbar button { min-height: 26px; min-width: 26px; padding: 2px 6px; }
.fp-toolbar button.fp-save { padding: 2px 10px; font-size: 0.9em; }
.fp-tools { margin-right: 4px; }
.fp-seg { font-size: 0.88em; padding: 2px 10px; }
.fp-zoomlbl { font-size: 0.85em; font-feature-settings: "tnum"; min-width: 52px; }
.fp-info { font-size: 0.8em; opacity: 0.6; margin: 0 6px; }
.fp-editor { font-size: 0.92em; }
.fp-editor text { background-color: @view_bg_color; }
.fp-editor text selection { background-color: alpha(@accent_bg_color, 0.3); }
.fp-gutter { background-color: alpha(currentColor, 0.035); border-right: 1px solid alpha(currentColor, 0.08); }
.fp-image { background-color: alpha(currentColor, 0.04); }
.fp-pdf { background-color: alpha(currentColor, 0.07); }
.fp-page { background-color: white; box-shadow: 0 1px 4px alpha(black, 0.28); }
.fp-dir row { padding: 0; }
.fp-dirrow { padding: 6px 12px; }
.fp-csv { font-size: 0.9em; }
.fp-md { font-size: 1em; }
"""
