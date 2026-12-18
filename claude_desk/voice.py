"""Dictée vocale par la Web Speech API de Chrome.

GTK n'a pas de reconnaissance vocale : une petite fenêtre Chrome (--app) ouvre une page servie en local
(http://127.0.0.1:47913, port fixe pour que Chrome retienne l'autorisation du micro). La page écoute avec
webkitSpeechRecognition et renvoie le texte au fil de l'eau ; Claude Desk peut lui demander de s'arrêter."""
import http.server
import json
import os
import queue
import secrets
import shutil
import subprocess
import threading
import urllib.parse

from gi.repository import GLib

PORT = 47913
_SERVER = None
_SESSIONS = {}   # jeton -> Dictation


PAGE = r"""<!doctype html><html lang="fr"><head><meta charset="utf-8"><title>Claude Desk · dictée</title>
<style>
:root { color-scheme: dark; }
html, body { margin: 0; height: 100%; background: #041d2b; color: #e6f1f6; font: 15px Inter, Cantarell, system-ui, sans-serif; }
body { display: flex; flex-direction: column; padding: 18px 20px; box-sizing: border-box; gap: 12px; }
.top { display: flex; align-items: center; gap: 12px; }
.mic { width: 44px; height: 44px; border-radius: 50%; background: #1f9cc4; display: grid; place-items: center; flex: none; }
.mic.on { animation: pulse 1.2s ease-in-out infinite; background: #e5534b; }
@keyframes pulse { 0%,100% { box-shadow: 0 0 0 0 rgba(229,83,75,.55); } 50% { box-shadow: 0 0 0 12px rgba(229,83,75,0); } }
.state { font-weight: 600; } .hint { opacity: .6; font-size: 13px; }
#txt { flex: 1; overflow: auto; font-size: 17px; line-height: 1.4; } #txt i { opacity: .55; }
button { font: inherit; border: 0; border-radius: 8px; padding: 7px 14px; background: #1f9cc4; color: #fff; cursor: pointer; }
button.sec { background: #ffffff1a; }
.err { color: #ff7b72; }
</style></head><body>
<div class="top"><div class="mic" id="mic"><svg width="20" height="20" viewBox="0 0 24 24" fill="#fff"><path d="M12 14a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V21h2v-3.08A7 7 0 0 0 19 11h-2z"/></svg></div>
<div><div class="state" id="state">Démarrage…</div><div class="hint">Le texte s'écrit dans Claude Desk</div></div></div>
<div id="txt"></div>
<div class="top"><button id="stop">Terminer</button><button class="sec" id="send">Terminer et envoyer</button></div>
<script>
const T = new URLSearchParams(location.search).get('t');
const $ = id => document.getElementById(id);
let final = '', interim = '', stopped = false, sendAfter = false;
function post(extra) {
  fetch('/voice/text?t=' + T, {method: 'POST', body: JSON.stringify(Object.assign({final, interim}, extra || {}))}).catch(() => {});
}
function show() { $('txt').innerHTML = final.replace(/</g, '&lt;') + ' <i>' + interim.replace(/</g, '&lt;') + '</i>'; }
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!SR) { $('state').textContent = 'Ce navigateur ne gère pas la Web Speech API (utilise Google Chrome).'; $('state').className = 'err'; }
else {
  const R = new SR(); R.lang = 'fr-FR'; R.continuous = true; R.interimResults = true;
  R.onstart = () => { $('state').textContent = 'Je t\'écoute…'; $('mic').classList.add('on'); };
  R.onresult = e => {
    interim = '';
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const t = e.results[i][0].transcript;
      if (e.results[i].isFinal) final += (final && !final.endsWith(' ') ? ' ' : '') + t.trim(); else interim += t;
    }
    show(); post();
  };
  R.onerror = e => {
    if (e.error === 'no-speech') return;
    $('state').textContent = e.error === 'not-allowed' ? 'Micro refusé : autorise-le (icône à gauche de l\'adresse).' : 'Erreur : ' + e.error;
    $('state').className = 'err';
  };
  R.onend = () => {
    if (!stopped) { try { R.start(); } catch (_) {} return; }
    $('mic').classList.remove('on'); $('state').textContent = 'Terminé';
    interim = ''; post({done: true, send: sendAfter});
    setTimeout(() => window.close(), 250);
  };
  const stop = send => { sendAfter = !!send; stopped = true; try { R.stop(); } catch (_) { R.onend(); } };
  $('stop').onclick = () => stop(false);
  $('send').onclick = () => stop(true);
  document.addEventListener('keydown', e => { if (e.key === 'Escape') stop(false); if (e.key === 'Enter') stop(true); });
  const es = new EventSource('/voice/events?t=' + T);
  es.onmessage = m => { if (m.data === 'stop') stop(false); };
  window.addEventListener('beforeunload', () => { if (!stopped) post({done: true}); });
  R.start();
}
</script></body></html>"""


class Dictation:
    """Une séance de dictée. on_text(final, interim) et on_end(send) sont appelés sur le fil de l'interface."""

    def __init__(self, on_text, on_end):
        self.token = secrets.token_urlsafe(16)
        self.on_text, self.on_end = on_text, on_end
        self.events = queue.Queue()
        self.ended = False

    def stop(self):
        self.events.put('stop')

    def _finish(self, send):
        if not self.ended:
            self.ended = True
            _SESSIONS.pop(self.token, None)
            self.on_end(send)


class Handler(http.server.BaseHTTPRequestHandler):
    def _session(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return _SESSIONS.get((q.get('t') or [''])[0])

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        d = self._session()
        if path == '/voice' and d:
            body = PAGE.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == '/voice/events' and d:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            try:
                while not d.ended:
                    try:
                        ev = d.events.get(timeout=15)
                    except queue.Empty:
                        ev = None
                    self.wfile.write(f'data: {ev or "ping"}\n\n'.encode())
                    self.wfile.flush()
            except OSError:
                pass
        else:
            self.send_error(404)

    def do_POST(self):
        d = self._session()
        n = min(int(self.headers.get('Content-Length') or 0), 100_000)
        raw = self.rfile.read(n)
        self.send_response(204 if d else 404)
        self.end_headers()
        if not d:
            return
        try:
            data = json.loads(raw.decode('utf-8', 'replace'))
        except ValueError:
            return
        final, interim = str(data.get('final') or ''), str(data.get('interim') or '')
        GLib.idle_add(lambda: (d.on_text(final, interim), False)[1])
        if data.get('done'):
            GLib.idle_add(lambda: (d._finish(bool(data.get('send'))), False)[1])

    def log_message(self, *_a):
        pass


def _server():
    global _SERVER, PORT
    if _SERVER is None:
        try:
            _SERVER = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
        except OSError:      # port pris : un port libre (Chrome redemandera l'autorisation du micro)
            _SERVER = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            PORT = _SERVER.server_address[1]
        _SERVER.daemon_threads = True
        threading.Thread(target=_SERVER.serve_forever, daemon=True).start()
    return PORT


def chrome():
    for name in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'brave-browser', 'microsoft-edge'):
        p = shutil.which(name)
        if p:
            return p
    return None


def start(on_text, on_end, env=None):
    """Ouvre la fenêtre de dictée. Renvoie la Dictation, ou lève RuntimeError avec un message clair."""
    exe = chrome()
    if not exe:
        raise RuntimeError('La dictée utilise la Web Speech API de Google Chrome, qui n’est pas installé.')
    port = _server()
    d = Dictation(on_text, on_end)
    _SESSIONS[d.token] = d
    url = f'http://127.0.0.1:{port}/voice?t={d.token}'
    subprocess.Popen([exe, f'--app={url}', '--window-size=480,300'], env=env or dict(os.environ),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return d
