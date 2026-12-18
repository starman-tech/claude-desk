# Exécuté dans l'appli par le crochet CLAUDE_DESK_TEST : mesure les temps de réponse.
import os, time, json, sys, cProfile, pstats, io
from claude_desk import backend
OUT = os.environ.get('BENCH_OUT', '/tmp/cdbench/result.txt')
log = open(OUT, 'w')
def P(*a):
    print(*a, file=log, flush=True)

ctx = GLib.MainContext.default()
def pump(max_s=5):
    t = time.perf_counter()
    while ctx.pending() and time.perf_counter() - t < max_s:
        ctx.iteration(False)

def targets():
    out = []
    for p in hub.cfg['projects']:
        d = os.path.join(backend.PROJECTS_DIR, backend.encode_cwd(p['path']))
        try:
            for n in os.listdir(d):
                if n.endswith('.jsonl'):
                    f = os.path.join(d, n)
                    out.append((os.path.getsize(f), p['path'], n[:-6]))
        except OSError:
            pass
    out.sort(reverse=True)
    return out

def run():
    pump(3)
    P('projets:', len(hub.cfg['projects']))
    t = time.perf_counter(); win.sidebar._rebuild(); P(f'sidebar._rebuild: {1000*(time.perf_counter()-t):.0f} ms')
    t = time.perf_counter(); win.overview._render(); P(f'overview._render: {1000*(time.perf_counter()-t):.0f} ms')
    tg = targets()
    pick = tg[:3] + tg[len(tg)//2:len(tg)//2+2]
    prof = cProfile.Profile()
    for size, path, sid in pick:
        t0 = time.perf_counter()
        prof.enable()
        win.resume(path, sid)
        prof.disable()
        while win.current.loading: ctx.iteration(True)
        t1 = time.perf_counter()
        pump(10)
        t2 = time.perf_counter()
        s = win.current
        P(f'resume {size/1e6:.1f} Mo ({len(s.events)} évts): sync {1000*(t1-t0):.0f} ms, +boucle {1000*(t2-t1):.0f} ms')
        t0 = time.perf_counter(); win.show_overview(); pump(5); P(f'  retour vue d’ensemble: {1000*(time.perf_counter()-t0):.0f} ms')
        t0 = time.perf_counter(); win.open_session(s); pump(10); P(f'  réouverture (déjà chargée): {1000*(time.perf_counter()-t0):.0f} ms')
    # streaming simulé : 3000 deltas sur un long message
    s = win.current
    ev = {'k': 'text', 'id': 'bench', 'text': ''}
    s.emit(ev)
    chunk = 'Voici **du texte** avec `du code` et une liste :\n- un\n- deux\n\n'
    prof2 = cProfile.Profile()
    t0 = time.perf_counter()
    prof2.enable()
    for i in range(400):
        ev['text'] += chunk
        hub.emit('delta', s, ev)
        s.set_status(activity=f'Rédige… {i}')
        end = time.perf_counter() + 0.02
        while time.perf_counter() < end:
            ctx.iteration(False)
    prof2.disable()
    P(f'streaming 400 deltas (8 s réels attendus): {time.perf_counter()-t0:.1f} s')
    for name, pr in (('resume', prof), ('streaming', prof2)):
        sio = io.StringIO()
        pstats.Stats(pr, stream=sio).sort_stats('cumulative').print_stats(25)
        P(f'===== profil {name}'); P(sio.getvalue()[:6000])
    log.close()
    app.really_quit()
    return False

GLib.timeout_add(2500, run)
