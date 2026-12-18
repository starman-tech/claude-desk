"""Page « Skills & serveurs » : skills, serveurs MCP, agents et commandes de Claude Code."""
import json
import os
import queue
import signal
import subprocess
import threading
import time

from gi.repository import Adw, GLib, Gtk

from .backend import CLAUDE_BIN, HOME, short
from .widgets import Dot, clear, icon, lbl

CONNECTORS_URL = 'https://claude.ai/settings/connectors'

MCP_STATUS = {
    'connected': ('Connecté', 'done'),
    'pending': ('Connexion…', 'running'),
    'failed': ('Échec', 'error'),
    'needs-auth': ('Autorisation requise', 'waiting'),
    'disabled': ('Désactivé', 'idle'),
}
MCP_SCOPE = {
    'claudeai': 'Connecteurs claude.ai',
    'user': 'Serveurs personnels',
    'project': 'Serveurs du projet',
    'local': 'Serveurs locaux (ce projet)',
    'enterprise': 'Serveurs de l’organisation',
    'managed': 'Serveurs de l’organisation',
    'dynamic': 'Serveurs ajoutés par des plugins',
    'plugin': 'Serveurs ajoutés par des plugins',
}


# ================================================================ sonde Claude Code (processus éphémère)

def _probe(env, cwd, actions, cb, wait_connect=True, timeout=45):
    """Lance un `claude -p` éphémère, envoie « initialize », puis les actions demandées
    (liste de dicts de requête de contrôle), puis interroge « mcp_status » jusqu'à ce que
    plus aucun serveur ne soit « pending » (ou délai écoulé). Appelle cb(serveurs | None)
    dans la boucle GTK."""

    def work():
        servers = None
        p = None
        try:
            p = subprocess.Popen(
                [CLAUDE_BIN, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                 '--setting-sources', 'user,project,local'],
                cwd=cwd if cwd and os.path.isdir(cwd) else HOME, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            replies = queue.Queue()

            def reader():
                for raw in p.stdout:
                    try:
                        e = json.loads(raw)
                    except Exception:
                        continue
                    if e.get('type') == 'control_response':
                        replies.put(e.get('response') or {})
                replies.put(None)
            threading.Thread(target=reader, daemon=True).start()
            deadline = time.time() + timeout
            n = [0]

            def ask(req):
                n[0] += 1
                rid = f'desk-{n[0]}'
                p.stdin.write((json.dumps({'type': 'control_request', 'request_id': rid, 'request': req}) + '\n').encode())
                p.stdin.flush()
                while time.time() < deadline:
                    try:
                        r = replies.get(timeout=max(0.1, deadline - time.time()))
                    except queue.Empty:
                        return None
                    if r is None:
                        return None
                    if r.get('request_id') == rid:
                        return r
                return None

            if ask({'subtype': 'initialize'}) is None:
                raise RuntimeError('pas de réponse')
            for a in actions:
                ask(a)
            while time.time() < deadline:
                r = ask({'subtype': 'mcp_status'})
                if r is None:
                    break
                servers = (r.get('response') or {}).get('mcpServers') or []
                if not wait_connect or not any(s.get('status') == 'pending' for s in servers):
                    break
                time.sleep(2)
        except Exception:
            servers = servers if servers else None
        finally:
            if p:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        GLib.idle_add(lambda: (cb(servers), False)[1])

    threading.Thread(target=work, daemon=True).start()


def fetch_mcp_status(env, cwd, cb):
    """État des serveurs MCP (liste de dicts : name, status, scope, transport, tools…) → cb(liste | None)."""
    _probe(env, cwd, [], cb)


def mcp_action(env, cwd, cb, subtype, server, enabled=None):
    """« mcp_toggle » (enabled) ou « mcp_reconnect », puis état à jour → cb(liste | None)."""
    req = {'subtype': subtype, 'serverName': server}
    if subtype == 'mcp_toggle':
        req['enabled'] = bool(enabled)
    _probe(env, cwd, [req], cb)


# ================================================================ helpers d'interface

def _row(title, subtitle='', tooltip=None):
    r = Adw.ActionRow()
    r.set_use_markup(False)
    r.set_title(title)
    r.set_subtitle(subtitle or '')
    r.set_subtitle_lines(2)
    if tooltip:
        r.set_tooltip_text(tooltip)
    return r


def _tag(text):
    t = lbl(text, 'tag')
    t.set_valign(Gtk.Align.CENTER)
    return t


def _use_button(cb):
    b = Gtk.Button(label='Utiliser', valign=Gtk.Align.CENTER)
    b.add_css_class('flat')
    b.connect('clicked', lambda _b: cb())
    return b


def _searchable_page(placeholder, groups, empty_title, empty_desc):
    """Page avec recherche + listes groupées. groups = [(titre, [(ligne, texte_recherche)])]."""
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    total = sum(len(items) for _, items in groups)
    if not total:
        outer.append(Adw.StatusPage(icon_name='system-search-symbolic', title=empty_title, description=empty_desc, vexpand=True))
        return outer
    search = Gtk.SearchEntry(placeholder_text=placeholder, margin_top=10, margin_bottom=4, margin_start=18, margin_end=18)
    outer.append(search)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    clamp = Adw.Clamp(maximum_size=760)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=8, margin_bottom=18, margin_start=18, margin_end=18)
    lists = []
    for title, items in groups:
        if not items:
            continue
        g = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        head = lbl(f'{title}  ·  {len(items)}', 'heading')
        g.append(head)
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class('boxed-list')
        for row, text in items:
            row.search_text = text.lower()
            lb.append(row)
        g.append(lb)
        box.append(g)
        lists.append((g, lb))
    none = lbl('Aucun résultat', 'dim-label', xalign=0.5)
    none.set_visible(False)
    box.append(none)
    clamp.set_child(box)
    sw.set_child(clamp)
    outer.append(sw)

    def changed(_e):
        q = search.get_text().strip().lower()
        shown = 0
        for g, lb in lists:
            n = 0
            r = lb.get_first_child()
            while r:
                ok = not q or q in getattr(r, 'search_text', '')
                r.set_visible(ok)
                n += ok
                r = r.get_next_sibling()
            g.set_visible(n > 0)
            shown += n
        none.set_visible(shown == 0)
    search.connect('search-changed', changed)
    return outer


# ================================================================ dialogue

def capabilities_dialog(win, hub, session=None, on_use_command=None):
    meta = getattr(hub, 'meta', None) or {}
    cmds = (session.commands if session is not None and getattr(session, 'commands', None) else None) or meta.get('commands') or []
    agents = meta.get('agents') or []
    cwd = session.cwd if session is not None else HOME

    dlg = Adw.Dialog(title='Skills & serveurs', content_width=720, content_height=680)

    def use(text):
        dlg.close()
        if on_use_command:
            on_use_command(text)

    # -- Skills (non intégrés) et Commandes (intégrées)
    skills, builtins = [], []
    for c in cmds:
        name = c.get('name') or ''
        if not name:
            continue
        desc = c.get('description') or ''
        hint = c.get('argumentHint') or ''
        r = _row('/' + name, short(desc, 160), desc or None)
        if c.get('builtin'):
            builtins.append((c, r))
        else:
            src = f"Plugin {name.split(':', 1)[0]}" if ':' in name else 'Personnel'
            r.add_suffix(_tag(src))
            skills.append((c, r))
        if hint:
            r.add_suffix(lbl(hint, 'caption', 'dim-label', ellipsize=True))
        if on_use_command:
            r.add_suffix(_use_button(lambda n=name: use('/' + n + ' ')))
            r.set_activatable(True)
            r.connect('activated', lambda _r, n=name: use('/' + n + ' '))
        aliases = ' '.join(c.get('aliases') or [])
        r.search_key = f'{name} {aliases} {desc}'

    plug = [(r, r.search_key) for c, r in skills if ':' in c['name']]
    mine = [(r, r.search_key) for c, r in skills if ':' not in c['name']]
    skills_page = _searchable_page('Rechercher un skill', [('Tes skills et commandes', mine), ('Plugins', plug)],
                                   'Aucun skill', 'Ajoute des skills dans ~/.claude/skills ou installe des plugins.')
    cmd_page = _searchable_page('Rechercher une commande', [('Commandes de Claude Code', [(r, r.search_key) for _, r in builtins])],
                                'Aucune commande', 'La liste s’affichera après le premier lancement de Claude Code.')

    # -- Agents
    agent_rows = []
    for a in agents:
        name = a.get('name') or ''
        desc = a.get('description') or ''
        r = _row(name, short(desc, 160), desc or None)
        r.add_prefix(icon('avatar-default-symbolic', 'dim-label'))
        if a.get('model'):
            r.add_suffix(_tag(str(a['model'])))
        if on_use_command:
            text = f'Utilise l’agent « {name} » pour : '
            r.add_suffix(_use_button(lambda t=text: use(t)))
        agent_rows.append((r, f'{name} {desc}'))
    agents_page = _searchable_page('Rechercher un agent', [('Agents disponibles', agent_rows)], 'Aucun agent',
                                   'Ajoute des agents dans ~/.claude/agents.')

    # -- Serveurs MCP
    mcp_page = _mcp_page(win, hub, session, cwd)

    stack = Adw.ViewStack()
    stack.add_titled_with_icon(skills_page, 'skills', 'Skills', 'starred-symbolic')
    stack.add_titled_with_icon(mcp_page, 'mcp', 'Serveurs MCP', 'network-server-symbolic')
    stack.add_titled_with_icon(agents_page, 'agents', 'Agents', 'avatar-default-symbolic')
    stack.add_titled_with_icon(cmd_page, 'commands', 'Commandes', 'utilities-terminal-symbolic')

    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar()
    hb.set_title_widget(Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE))
    tv.add_top_bar(hb)
    tv.set_content(stack)
    dlg.set_child(tv)
    dlg.present(win)
    return dlg


def _mcp_page(win, hub, session, cwd):
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    clamp = Adw.Clamp(maximum_size=760)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=14, margin_bottom=18, margin_start=18, margin_end=18)
    clamp.set_child(box)
    sw.set_child(clamp)
    outer.append(sw)
    state = {'busy': False}

    def env():
        try:
            return hub.env()
        except Exception:
            return dict(os.environ)

    def loading(text='Connexion aux serveurs… (jusqu’à 45 s)'):
        clear(box)
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class('boxed-list')
        r = Adw.ActionRow()
        r.set_use_markup(False)
        r.set_title(text)
        r.add_prefix(Gtk.Spinner(spinning=True))
        lb.append(r)
        box.append(lb)

    def refresh(*_a):
        if state['busy']:
            return
        state['busy'] = True
        loading()
        fetch_mcp_status(env(), cwd, show)

    def act(subtype, name, enabled=None):
        if state['busy']:
            return
        state['busy'] = True
        loading('Mise à jour…' if subtype == 'mcp_toggle' else f'Reconnexion de « {name} »…')
        # la conversation ouverte en profite tout de suite
        if session is not None and getattr(session, 'proc', None):
            req = {'subtype': subtype, 'serverName': name}
            if subtype == 'mcp_toggle':
                req['enabled'] = bool(enabled)
            try:
                session.write({'type': 'control_request', 'request_id': f'desk-mcp-{time.time():.0f}', 'request': req})
            except Exception:
                pass
        mcp_action(env(), cwd, show, subtype, name, enabled)

    def show(servers):
        state['busy'] = False
        clear(box)
        head = Gtk.Box(spacing=10)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        col.append(lbl('Serveurs MCP', 'title-4'))
        col.append(lbl('Les outils externes que Claude peut utiliser (Gmail, Notion, bases de données…).', 'dim-label', wrap=True))
        head.append(col)
        rb = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Actualiser', valign=Gtk.Align.CENTER)
        rb.add_css_class('flat')
        rb.connect('clicked', refresh)
        head.append(rb)
        box.append(head)
        if servers is None:
            st = Adw.StatusPage(icon_name='dialog-warning-symbolic', title='État indisponible',
                                description='Claude Code n’a pas répondu. Vérifie ta connexion puis réessaie.')
            b = Gtk.Button(label='Réessayer', halign=Gtk.Align.CENTER)
            b.add_css_class('pill')
            b.connect('clicked', refresh)
            st.set_child(b)
            box.append(st)
        elif not servers:
            box.append(Adw.StatusPage(icon_name='network-server-symbolic', title='Aucun serveur MCP',
                                      description='Ajoute-en un avec « claude mcp add » dans un terminal, ou connecte des connecteurs sur claude.ai.'))
        else:
            by_scope = {}
            for s in servers:
                by_scope.setdefault(s.get('scope') or 'other', []).append(s)
            order = ['local', 'project', 'user', 'claudeai', 'dynamic', 'plugin', 'enterprise', 'managed']
            for scope in sorted(by_scope, key=lambda k: order.index(k) if k in order else 99):
                g = Adw.PreferencesGroup(title=MCP_SCOPE.get(scope, f'Autres ({scope})'))
                if scope == 'claudeai' and any(s.get('status') == 'needs-auth' for s in by_scope[scope]):
                    g.set_description('Les connecteurs « Autorisation requise » s’activent dans les réglages des connecteurs sur claude.ai.')
                for s in sorted(by_scope[scope], key=lambda s: s.get('name', '').lower()):
                    g.add(_server_row(win, s, act))
                box.append(g)
        # aide
        g = Adw.PreferencesGroup(title='Ajouter ou retirer un serveur')
        r = Adw.ActionRow(title='Dans un terminal : claude mcp add / claude mcp remove',
                          subtitle='Les changements s’appliquent aux conversations suivantes.')
        r.set_use_markup(False)
        tb = Gtk.Button(label='Ouvrir un terminal', valign=Gtk.Align.CENTER)
        tb.connect('clicked', lambda _b: win.app.open_path(HOME, 'terminal'))
        r.add_suffix(tb)
        g.add(r)
        r2 = Adw.ActionRow(title='Connecteurs claude.ai', subtitle='Gmail, Drive, Notion… se gèrent sur claude.ai.')
        r2.set_use_markup(False)
        ob = Gtk.Button(label='Ouvrir', valign=Gtk.Align.CENTER)
        ob.connect('clicked', lambda _b: Gtk.UriLauncher.new(CONNECTORS_URL).launch(win, None, None))
        r2.add_suffix(ob)
        g.add(r2)
        box.append(g)
        return False

    refresh()
    return outer


def _server_row(win, s, act):
    name = s.get('name') or '?'
    status = s.get('status') or 'pending'
    label, dot = MCP_STATUS.get(status, (status, 'idle'))
    tools = s.get('tools') or []
    bits = [label]
    if tools:
        bits.append(f'{len(tools)} outil{"s" if len(tools) > 1 else ""}')
    info = s.get('serverInfo') or {}
    if info.get('version'):
        bits.append(f"v{info['version']}")
    transport = s.get('transport') or (s.get('config') or {}).get('type')
    if transport and transport != 'claudeai-proxy':
        bits.append(transport)
    if s.get('error'):
        bits.append(short(str(s['error']), 80))
    row = Adw.ExpanderRow()
    row.set_use_markup(False)
    row.set_title(name)
    row.set_subtitle('  ·  '.join(bits))
    row.add_prefix(Dot(dot))
    if status == 'needs-auth' and s.get('scope') == 'claudeai':
        b = Gtk.Button(label='Autoriser…', valign=Gtk.Align.CENTER, tooltip_text='Ouvre les connecteurs sur claude.ai')
        b.connect('clicked', lambda _b: Gtk.UriLauncher.new(CONNECTORS_URL).launch(win, None, None))
        row.add_suffix(b)
    elif status in ('failed', 'needs-auth', 'connected'):
        b = Gtk.Button(icon_name='view-refresh-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Reconnecter')
        b.add_css_class('flat')
        b.connect('clicked', lambda _b: act('mcp_reconnect', name))
        row.add_suffix(b)
    sw = Gtk.Switch(active=status != 'disabled', valign=Gtk.Align.CENTER, tooltip_text='Activer / désactiver ce serveur')
    sw.connect('state-set', lambda _w, on: (act('mcp_toggle', name, on), False)[1])
    row.add_suffix(sw)
    if tools:
        for t in tools[:80]:
            tr = Adw.ActionRow()
            tr.set_use_markup(False)
            tr.set_title(t.get('name', ''))
            tr.set_subtitle(short(t.get('description') or '', 120))
            row.add_row(tr)
        if len(tools) > 80:
            row.add_row(Adw.ActionRow(title=f'… et {len(tools) - 80} autres'))
    else:
        row.set_enable_expansion(False)
    return row
