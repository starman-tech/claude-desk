"""Mini-applis interactives dans le chat : un bloc ```live (HTML + CSS + JS) rendu dans une vue web
isolée. La page peut renvoyer un message à Claude avec `desk.send("texte")`."""
import hashlib
import json
import os

from gi.repository import GLib, Gtk

from .backend import CACHE_DIR

_WK = None


def open_uri(uri):
    """Ouvre une adresse ou un fichier local avec l'appli par défaut.
    (Gtk.UriLauncher échoue sans rien dire pour les fichiers locaux sur ce système : on passe par Gio, puis xdg-open.)"""
    from gi.repository import Gio
    try:
        if Gio.AppInfo.launch_default_for_uri(uri, None):
            return True
    except Exception:
        pass
    try:
        import subprocess
        subprocess.Popen(['xdg-open', uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception:
        return False


def webkit():
    """Le module WebKit, ou None s'il est absent OU si son bac à sable ne peut pas démarrer.
    Sur Ubuntu 24.04, bwrap est refusé aux programmes sans profil AppArmor et WebKit tue alors
    toute l'appli : on vérifie avant de créer la moindre vue web."""
    global _WK
    if _WK is None:
        _WK = False
        try:
            import subprocess
            sandbox_off = os.environ.get('WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS')
            ok = sandbox_off or subprocess.run(['bwrap', '--ro-bind', '/', '/', 'true'], capture_output=True,
                                               timeout=5).returncode == 0
            if ok:
                import gi
                gi.require_version('WebKit', '6.0')
                from gi.repository import WebKit as W
                _WK = W
        except Exception:
            _WK = False
    return _WK or None


NO_WEBKIT = ('La vue web intégrée est désactivée : le bac à sable de WebKit ne peut pas démarrer sur ce système '
             '(Ubuntu bloque bwrap). Ouvre-la dans le navigateur.')

LIVE_DIR = os.path.join(CACHE_DIR, 'live')
LANGS = ('live', 'html-live', 'app')

# Pont entre la page et Claude Desk : dans la vue intégrée (WebKit) par messageHandlers ; ouverte dans un
# navigateur, par une petite porte HTTP locale (127.0.0.1, jeton aléatoire propre à chaque mini-appli).
BRIDGE = """
<script>
(function () {
  var wk = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.desk;
  if (!wk) document.documentElement.classList.add('standalone');
  function note(t, ok) {
    var n = document.getElementById('__desk_note');
    if (!n) { n = document.createElement('div'); n.id = '__desk_note'; document.body.appendChild(n); }
    n.textContent = t; n.className = ok ? 'ok' : 'err'; n.style.opacity = 1;
    clearTimeout(n._t); n._t = setTimeout(function () { n.style.opacity = 0; }, 2600);
  }
  window.desk = {
    send: function (text) {
      var s = String(text);
      if (wk) { wk.postMessage(JSON.stringify({send: s})); return; }
      fetch('%(url)s', {method: 'POST', body: s})
        .then(function (r) { note(r.ok ? 'Envoyé à Claude ✓' : 'Cette mini-appli n’est plus reliée à la conversation', r.ok); })
        .catch(function () { note('Claude Desk est fermé ou a redémarré : relance la mini-appli depuis le chat', false); });
    },
    resize: function (h) { if (wk) wk.postMessage(JSON.stringify({height: h})); }
  };
  new ResizeObserver(function () { desk.resize(document.documentElement.scrollHeight); }).observe(document.documentElement);
  window.addEventListener('load', function () { desk.resize(document.documentElement.scrollHeight); });
})();
</script>
"""

BASE_CSS = """
<style>
:root { color-scheme: light dark; --blue:#1f9cc4; --green:#81C995; --yellow:#FBC02D; --purple:#c792ea; --red:#e5534b; --orange:#f0883e; }
html, body { margin: 0; padding: 0; background: transparent; font-family: Inter, Cantarell, system-ui, sans-serif; }
body { padding: 14px; color: %(fg)s; }
button { font: inherit; border: 0; border-radius: 8px; padding: 6px 12px; background: var(--blue); color: white; cursor: pointer; }
button:hover { filter: brightness(1.1); }
html.standalone { background: %(bg)s; min-height: 100%%; }
html.standalone body { max-width: 900px; margin: 0 auto; padding: 28px; }
#__desk_note { position: fixed; bottom: 14px; left: 50%%; transform: translateX(-50%%); padding: 8px 14px; border-radius: 8px;
  color: white; background: #1f9cc4; transition: opacity .3s; font-size: 14px; }
#__desk_note.err { background: #e5534b; }
input, select, textarea { font: inherit; border-radius: 6px; border: 1px solid #8884; padding: 4px 8px; background: #8881; color: inherit; }
</style>
"""


_SERVER = None
_ROUTES = {}


def _port():
    """Petite porte HTTP locale qui reçoit les desk.send() des mini-applis ouvertes dans le navigateur."""
    global _SERVER
    if _SERVER is None:
        import http.server
        import threading

        class Handler(http.server.BaseHTTPRequestHandler):
            def _cors(self, code):
                self.send_response(code)
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Access-Control-Allow-Methods', 'POST')
                self.send_header('Access-Control-Allow-Headers', 'content-type')
                self.end_headers()

            def do_OPTIONS(self):
                self._cors(204)

            def do_POST(self):
                cb = _ROUTES.get(self.path.strip('/'))
                n = min(int(self.headers.get('Content-Length') or 0), 200_000)
                body = self.rfile.read(n).decode('utf-8', 'replace').strip()
                self._cors(200 if cb else 404)
                if cb and body:
                    GLib.idle_add(lambda: (cb(f'[Mini-appli] {body}'), False)[1])

            def log_message(self, *_a):
                pass
        _SERVER = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=_SERVER.serve_forever, daemon=True).start()
    return _SERVER.server_address[1]


def page(src, dark=True, url=''):
    fg = '#e6f1f6' if dark else '#1d2a31'
    head = BASE_CSS % {'fg': fg, 'bg': '#041d2b' if dark else '#f6f8fa'} + BRIDGE % {'url': url}
    low = src.lower()
    if '<head>' in low:
        i = low.index('<head>') + 6
        return src[:i] + head + src[i:]
    if '<html' in low:
        return head + src
    return f'<!doctype html><html><head><meta charset="utf-8">{head}</head><body>{src}</body></html>'


def live_block(src, ctx, streaming):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.add_css_class('card')
    box.add_css_class('liveblock')
    head = Gtk.Box(spacing=6)
    head.add_css_class('livehead')
    ic = Gtk.Image.new_from_icon_name('applications-engineering-symbolic')
    ic.add_css_class('accent')
    head.append(ic)
    t = Gtk.Label(label='Mini-appli', xalign=0, hexpand=True)
    t.add_css_class('caption-heading')
    head.append(t)
    box.append(head)
    if streaming:
        sp = Gtk.Box(spacing=8, margin_start=12, margin_bottom=12, margin_top=6)
        sp.append(Gtk.Spinner(spinning=True))
        l = Gtk.Label(label='Claude écrit la mini-appli…', xalign=0)
        l.add_css_class('dim-label')
        sp.append(l)
        box.append(sp)
        return box
    os.makedirs(LIVE_DIR, exist_ok=True)
    import secrets
    token = secrets.token_urlsafe(18)
    url = ''
    if ctx.get('submit'):
        try:
            url = f'http://127.0.0.1:{_port()}/{token}'
            _ROUTES[token] = ctx['submit']
        except OSError:
            url = ''
    path = os.path.join(LIVE_DIR, hashlib.sha1(src.encode()).hexdigest()[:16] + '.html')
    dark = Gtk.Settings.get_default().get_property('gtk-application-prefer-dark-theme')
    try:
        from gi.repository import Adw
        dark = Adw.StyleManager.get_default().get_dark()
    except Exception:
        pass
    with open(path, 'w', encoding='utf-8') as f:
        f.write(page(src, dark, url))
    for icon_name, tip, cb in (
        ('view-dual-symbolic', 'Ouvrir à côté du chat', lambda _b: ctx.get('open_file') and ctx['open_file'](path)),
        ('web-browser-symbolic', 'Ouvrir dans le navigateur', lambda _b: open_uri('file://' + path)),
        ('edit-copy-symbolic', 'Copier le code', lambda _b: _copy(src, ctx)),
    ):
        b = Gtk.Button(icon_name=icon_name, tooltip_text=tip)
        b.add_css_class('flat')
        b.add_css_class('small')
        b.connect('clicked', cb)
        head.append(b)
    if webkit() is None:
        # pas de vue web intégrée : la mini-appli s'ouvre dans le navigateur, reliée à la conversation
        row = Gtk.Box(spacing=10, margin_start=12, margin_end=12, margin_bottom=12, margin_top=4)
        b = Gtk.Button(label='Ouvrir la mini-appli')
        b.add_css_class('pill')
        b.add_css_class('suggested-action')
        b.connect('clicked', lambda _b: open_uri('file://' + path))
        row.append(b)
        l = Gtk.Label(label='Elle s’ouvre dans ton navigateur et peut m’envoyer ses résultats.', xalign=0, wrap=True, hexpand=True)
        l.add_css_class('dim-label')
        l.add_css_class('caption')
        row.append(l)
        box.append(row)
        return box
    if str(ctx.get('key', '')).startswith('h'):
        # conversation reprise : chaque vue web est un processus, on ne lance que sur demande
        b = Gtk.Button(label='Lancer la mini-appli', halign=Gtk.Align.START, margin_start=12, margin_bottom=12, margin_top=4)
        b.add_css_class('pill')

        def run(_b):
            box.remove(b)
            _attach_view(box, path, ctx)
        b.connect('clicked', run)
        box.append(b)
        return box
    _attach_view(box, path, ctx)
    return box


def _attach_view(box, path, ctx):
    WebKit = webkit()
    ucm = WebKit.UserContentManager()
    view = WebKit.WebView(user_content_manager=ucm)
    view.set_background_color(_rgba(0, 0, 0, 0))
    st = view.get_settings()
    st.set_enable_developer_extras(False)
    st.set_allow_file_access_from_file_urls(True)
    view.set_size_request(-1, 120)
    view.add_css_class('liveview')
    state = {'h': 0}

    def on_msg(_m, value):
        try:
            data = json.loads(value.to_string())
        except Exception:
            return
        if 'height' in data:
            h = max(80, min(900, int(data['height'] or 0) + 4))
            if h != state['h']:
                state['h'] = h
                view.set_size_request(-1, h)
        if data.get('send') and ctx.get('submit'):
            ctx['submit'](f"[Mini-appli] {data['send']}")
    ucm.register_script_message_handler('desk', None)
    ucm.connect('script-message-received::desk', on_msg)

    def decide(_v, decision, dtype):
        if dtype == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
            uri = decision.get_navigation_action().get_request().get_uri()
            if uri.startswith(('http://', 'https://')) and decision.get_navigation_action().is_user_gesture():
                decision.ignore()
                open_uri(uri)
                return True
        return False
    view.connect('decide-policy', decide)
    view.load_uri('file://' + path)
    box.append(view)


def _rgba(r, g, b, a):
    from gi.repository import Gdk
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = r, g, b, a
    return c


def _copy(src, ctx):
    from gi.repository import Gdk
    Gdk.Display.get_default().get_clipboard().set_content(Gdk.ContentProvider.new_for_value(src))
    if ctx.get('toast'):
        ctx['toast']('Code copié')
