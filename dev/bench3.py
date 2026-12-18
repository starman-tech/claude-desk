import os, time
from claude_desk import backend
OUT='/tmp/cdbench/result3.txt'; log=open(OUT,'w')
def P(*a): print(*a, file=log, flush=True)
def find(mb):
    for p in hub.cfg['projects']:
        d=os.path.join(backend.PROJECTS_DIR, backend.encode_cwd(p['path']))
        for n in os.listdir(d):
            f=os.path.join(d,n)
            if n.endswith('.jsonl') and abs(os.path.getsize(f)/1e6-mb)<0.2: return p['path'], n[:-6]
def walk(w, f):
    c=w.get_first_child()
    while c:
        f(c); walk(c,f); c=c.get_next_sibling()
steps=[]
def idle_cpu(label, then):
    t0=time.process_time()
    def end():
        P(f'{label}: CPU au repos {100*(time.process_time()-t0)/3:.0f} % (sur 3 s)'); then(); return False
    GLib.timeout_add(3000, end)
def s1():
    idle_cpu('vue d’ensemble, rien d’ouvert', s2)
def s2():
    path,sid=find(5.8); win.resume(path,sid); GLib.timeout_add(1500, lambda: (idle_cpu('conversation 375 évts ouverte', s3), False)[1])
def _x():
    idle_cpu('conversation 375 évts ouverte', s3)
def s3():
    walk(win.chat.msgs, lambda c: isinstance(c, Gtk.Spinner) and c.set_spinning(False))
    idle_cpu('même chose, spinners arrêtés', s4)
def s4():
    log.close(); app.really_quit()
GLib.timeout_add(3000, lambda: (s1(), False)[1])
