"""Fenêtre et application Claude Desk (GTK4 / libadwaita)."""
import os
import re
import subprocess
import sys
import time
from collections import OrderedDict

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from . import accounts, projmap  # noqa: E402
from .backend import CHATS_DIR, CLAUDE_BIN, EFFORTS, MODES, STATUS, Hub, default_model_name, is_chat, short, tilde  # noqa: E402
from .widgets import (ActivityPanel, AgentCard, Composer, Dot, EditCard, PermissionCard, SUGGEST, TextMessage,  # noqa: E402
                      ThinkingRow, ToolGroup, UserMessage, ago, clear, copy_text, error_box, icon, lbl, note, progress,
                      result_line, ticker)

APP_ID = os.environ.get('CLAUDE_DESK_APPID', 'io.github.claudedesk.ClaudeDesk')
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

CHAT_SUGGEST = [('Crée-moi une petite application', 'applications-engineering-symbolic'),
                ('Aide-moi à écrire un script', 'utilities-terminal-symbolic'),
                ('Explique-moi un concept', 'help-about-symbolic'),
                ('Analyse un fichier que je vais joindre', 'mail-attachment-symbolic')]


def capabilities(win, session=None, on_use=None):
    """Page « Skills & serveurs »."""
    try:
        from .capabilities import capabilities_dialog
    except Exception as e:
        win.toast(f'Page indisponible : {e}')
        return
    capabilities_dialog(win, win.hub, session, on_use)


# ================================================================ barre latérale

class Sidebar(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.hub = win.hub
        self.expanded = set(self.hub.cfg.get('expanded', []))
        self.more = set()
        self.query = ''

        self.search = Gtk.SearchEntry(placeholder_text='Rechercher (Ctrl+K)', margin_start=10, margin_end=10, margin_bottom=6)
        self.search.connect('search-changed', self._on_search)
        self.append(self.search)
        quick = Gtk.Box(spacing=4, margin_start=10, margin_end=10, margin_bottom=6, homogeneous=True)
        quick.add_css_class('quickbar')
        for ic, tip, act, css in (('view-grid-symbolic', 'Accueil et carte des projets (Ctrl+1)', 'win.overview', 'q-blue'),
                                  ('power-profile-performance-symbolic', 'Statistiques (Ctrl+Maj+S)', 'win.insights', 'q-yellow'),
                                  ('user-info-symbolic', 'Claude : personnalité, mémoire, skills (Ctrl+Maj+B)', 'win.brain', 'q-purple'),
                                  ('folder-publicshare-symbolic', 'GitHub (Ctrl+Maj+G)', 'win.github', 'q-green')):
            b = Gtk.Button(icon_name=ic, tooltip_text=tip, action_name=act)
            b.add_css_class('flat')
            b.add_css_class(css)
            quick.append(b)
        self.append(quick)

        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class('navigation-sidebar')
        self.list.connect('row-activated', self._activated)
        sw.set_child(self.list)
        self.append(sw)

        foot = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_start=12, margin_end=12, margin_top=10, margin_bottom=12)
        foot.add_css_class('sidefoot')
        self.acc_btn = Gtk.MenuButton(tooltip_text='Compte Claude utilisé pour les nouvelles conversations')
        self.acc_btn.add_css_class('flat')
        self.acc_btn.add_css_class('accountbtn')
        ab = Gtk.Box(spacing=10)
        ab.append(icon('avatar-default-symbolic', 'accent'))
        acol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.acc_name = lbl('', ellipsize=True)
        self.acc_sub = lbl('', 'caption', 'dim-label', ellipsize=True)
        acol.append(self.acc_name)
        acol.append(self.acc_sub)
        ab.append(acol)
        ab.append(icon('pan-down-symbolic', 'dim-label', size=12))
        self.acc_btn.set_child(ab)
        self.acc_pop = Gtk.Popover()
        self.acc_btn.set_popover(self.acc_pop)
        self.acc_pop.connect('show', lambda _p: self._account_menu())
        foot.append(self.acc_btn)
        aw = Gtk.Box(spacing=10)
        self.aw_icon = icon('weather-clear-night-symbolic', 'dim-label')
        aw.append(self.aw_icon)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        col.append(lbl('Continuer capot fermé'))
        self.aw_sub = lbl('', 'caption', 'dim-label', wrap=True)
        col.append(self.aw_sub)
        aw.append(col)
        self.aw_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.aw_switch.set_tooltip_text('Empêche la mise en veille quand tu fermes le capot, uniquement pendant que Claude travaille')
        self.aw_switch.connect('notify::active', self._awake_toggled)
        aw.append(self.aw_switch)
        foot.append(aw)
        self.usage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        foot.append(self.usage)
        self.append(Gtk.Separator())
        self.append(foot)
        self._muting = False
        self._pending = False
        self.sub_labels = {}
        self.rebuild()
        self.update_footer()

    def _on_search(self, e):
        self.query = e.get_text().strip().lower()
        if self.query:
            for p in self.hub.cfg['projects']:
                self.hub.load_history(p['path'])
        self.rebuild()

    def _awake_toggled(self, sw, _p):
        if self._muting:
            return
        self.hub.set_cfg('keepAwake', sw.get_active())
        self.win.toast('Le PC restera éveillé capot fermé pendant que Claude travaille' if sw.get_active()
                       else 'Capot fermé : le PC se met en veille (tout reprend à la réouverture)')

    def _account_menu(self):
        cfg = self.hub.cfg
        cur = cfg.get('account') or 'default'
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        box.set_size_request(270, -1)
        box.append(lbl('Compte Claude', 'heading'))
        for a in accounts.all_accounts(cfg):
            b = Gtk.Button()
            b.add_css_class('flat')
            r = Gtk.Box(spacing=10)
            r.append(icon('object-select-symbolic' if a['id'] == cur else 'avatar-default-symbolic',
                          'accent' if a['id'] == cur else 'dim-label'))
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            col.append(lbl(a['name'], ellipsize=True))
            email = cfg.get('defaultEmail') if a['id'] == 'default' else a.get('email')
            ok = accounts.logged_in(cfg, a['id'])
            col.append(lbl(email or ('Connecté' if ok else 'Pas encore connecté'), 'caption', 'dim-label' if ok else 'warning', ellipsize=True))
            r.append(col)
            b.set_child(r)
            b.connect('clicked', lambda _b, aid=a['id']: (self.acc_pop.popdown(), self.win.switch_account(aid)))
            box.append(b)
        box.append(Gtk.Separator(margin_top=4, margin_bottom=4))
        add = Gtk.Button(label='Ajouter un compte…')
        add.add_css_class('flat')
        add.connect('clicked', lambda _b: (self.acc_pop.popdown(), self.win.add_account_dialog()))
        box.append(add)
        man = Gtk.Button(label='Gérer les comptes…')
        man.add_css_class('flat')
        man.connect('clicked', lambda _b: (self.acc_pop.popdown(), self.win.app.preferences('accounts')))
        box.append(man)
        self.acc_pop.set_child(box)

    def update_footer(self):
        hub = self.hub
        a = accounts.by_id(hub.cfg, hub.cfg.get('account') or 'default')
        self.acc_name.set_text(a['name'])
        email = hub.cfg.get('defaultEmail') if a['id'] == 'default' else a.get('email')
        acc = hub.meta.get('account') or {}
        self.acc_sub.set_text(acc.get('email') or email or ('Connecté' if accounts.logged_in(hub.cfg, a['id']) else 'Clique pour te connecter'))
        self._muting = True
        self.aw_switch.set_active(hub.cfg['keepAwake'])
        self._muting = False
        if not hub.cfg['keepAwake']:
            sub = 'Désactivé : capot fermé = pause'
        elif hub.inhibit:
            n = hub.busy_count()
            sub = f'PC maintenu éveillé · {n} tâche{"s" if n > 1 else ""}'
        else:
            sub = 'S’activera dès que Claude travaille'
        self.aw_sub.set_text(sub)
        for c in ('accent', 'dim-label'):
            self.aw_icon.remove_css_class(c)
        self.aw_icon.add_css_class('accent' if hub.inhibit else 'dim-label')
        clear(self.usage)
        names = {'five_hour': 'Limite 5 h', 'seven_day': 'Limite 7 jours', 'seven_day_opus': '7 j Opus', 'seven_day_sonnet': '7 j Sonnet'}
        for k, v in (hub.usage or {}).items():
            if k not in names:
                continue
            pct = round((v.get('pct') or 0) * 100)
            r = Gtk.Box(spacing=8)
            r.append(lbl(names[k], 'caption', 'dim-label'))
            bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
            bar.add_css_class('thin')
            bar.set_fraction(min(1, pct / 100))
            if pct > 85:
                bar.add_css_class('error')
            r.append(bar)
            r.append(lbl(f'{pct} %', 'caption', 'dim-label', 'numeric'))
            r.set_tooltip_text('Utilisation de ton abonnement Claude')
            self.usage.append(r)

    def save_expanded(self):
        self.hub.cfg['expanded'] = sorted(self.expanded)
        self.hub.save()

    # -- rendu
    def rebuild(self):
        if not self._pending:
            self._pending = True
            GLib.idle_add(self._rebuild)

    def _row(self, child, kind, **data):
        r = Gtk.ListBoxRow()
        r.set_child(child)
        r.kind = kind
        r.data = data
        self.list.append(r)
        return r

    def _section(self, title, button=None):
        head = Gtk.Box(margin_top=14, margin_start=6, spacing=4)
        head.append(lbl(title, 'caption-heading', 'dim-label', ellipsize=True))
        head.append(Gtk.Box(hexpand=True))
        if button:
            head.append(button)
        r = Gtk.ListBoxRow(activatable=False, selectable=False)
        r.set_child(head)
        r.kind = 'label'
        self.list.append(r)

    def _small_btn(self, icon_name, tip, cb):
        b = Gtk.Button(icon_name=icon_name, tooltip_text=tip)
        b.add_css_class('flat')
        b.add_css_class('rowbtn')
        b.connect('clicked', lambda _b: cb())
        return b

    def _dimrow(self, text, indent=22):
        b = Gtk.Box(margin_start=indent)
        b.append(lbl(text, 'caption', 'dim-label'))
        return b

    def _sub(self, s):
        sub = self.hub.project_name(s.cwd)
        wd = getattr(s, 'workdir', None)
        if wd and wd != s.cwd:
            sub += ' → ' + os.path.basename(wd)
        if s.status != 'idle':
            sub += ' · ' + (s.activity or STATUS[s.status] if s.status == 'running' else STATUS[s.status])
        return sub

    def update_activity(self, s):
        l = self.sub_labels.get(s.id)
        if l is not None:
            l.set_text(self._sub(s))

    def _session_row(self, s, cur):
        b = Gtk.Box(spacing=10)
        b.append(Dot(s.status))
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        col.append(lbl(s.title, ellipsize=True))
        sl = lbl(self._sub(s), 'caption', 'dim-label', ellipsize=True)
        self.sub_labels[s.id] = sl
        wd = getattr(s, 'workdir', None)
        r_tip = s.title + '\n' + tilde(s.cwd) + (f'\nClaude travaille dans {tilde(wd)}' if wd and wd != s.cwd else '')
        col.append(sl)
        b.append(col)
        r = self._row(b, 'session', sid=s.id)
        r.set_tooltip_text(r_tip)
        if cur is s:
            r.add_css_class('current')
        return r

    def _history_row(self, path, h, indent=22):
        hb = Gtk.Box(spacing=8, margin_start=indent)
        t = lbl(h['title'], 'dim-label' if indent else '', ellipsize=True)
        t.set_hexpand(True)
        hb.append(t)
        hb.append(lbl(ago(h['mtime']), 'caption', 'dim-label'))
        r = self._row(hb, 'history', path=path, id=h['id'])
        r.set_tooltip_text(f"{h['title']}\nReprendre cette conversation")
        return r

    def _rebuild(self):
        self._pending = False
        self.sub_labels = {}
        clear(self.list)
        hub = self.hub
        cur = self.win.current
        sessions = sorted(hub.sessions.values(), key=lambda s: -s.created)

        b = Gtk.Box(spacing=12)
        b.append(icon('view-grid-symbolic'))
        b.append(lbl('Vue d’ensemble'))
        b.append(Gtk.Box(hexpand=True))
        waiting = sum(1 for s in sessions if s.status == 'waiting')
        busy = sum(1 for s in sessions if s.status == 'running')
        if waiting or busy:
            badge = lbl(str(waiting or busy), 'badge', 'warning' if waiting else 'accent', 'numeric')
            badge.set_tooltip_text(f'{waiting} attendent ta réponse' if waiting else f'{busy} en cours')
            b.append(badge)
        r = self._row(b, 'overview')
        if cur is None:
            r.add_css_class('current')

        if self.query:
            self._search_rows(sessions)
            return False

        live = [s for s in sessions if s.events or s.proc or s is cur]
        if live:
            self._section(f'En cours · {len(live)}')
            for s in live:
                self._session_row(s, cur)

        self._section('Chats', self._small_btn('list-add-symbolic', 'Nouveau chat sans projet (Ctrl+T)', self.win.new_chat))
        if hub.chats is None:
            hub.load_chats()
            self._row(self._dimrow('Chargement…', 6), 'none')
        else:
            live_ids = {s.claude_id for s in sessions if s.claude_id}
            chats = [c for c in hub.chats if c['id'] not in live_ids]
            n = 40 if '__chats__' in self.more else 5
            for c in chats[:n]:
                self._history_row(c['path'], c, indent=0)
            if len(chats) > n:
                self._row(self._dimrow(f'Afficher plus ({len(chats) - n})', 6), 'more', path='__chats__')
            if not chats:
                self._row(self._dimrow('Pour discuter ou créer une app sans projet', 6), 'new-chat')

        self._section('Projets', self._small_btn('folder-new-symbolic', 'Ajouter un projet', self.win.add_project_dialog))
        if not hub.cfg['projects']:
            b2 = Gtk.Box(spacing=8, margin_start=6)
            b2.append(icon('list-add-symbolic', 'accent'))
            b2.append(lbl('Ajouter un projet', 'accent'))
            self._row(b2, 'add-project')
        known = {p['path'] for p in hub.cfg['projects']}
        extra = []
        for s in sessions:
            if s.cwd not in known and not is_chat(s.cwd) and s.cwd not in [e['path'] for e in extra]:
                extra.append({'path': s.cwd, 'name': os.path.basename(s.cwd) or s.cwd})
        for p in hub.cfg['projects'] + extra:
            path = p['path']
            plive = [s for s in sessions if s.cwd == path]
            open_ = path in self.expanded
            b = Gtk.Box(spacing=8)
            b.append(icon('pan-down-symbolic' if open_ else 'pan-end-symbolic', 'dim-label', size=14))
            name = lbl(p['name'], ellipsize=True)
            name.set_hexpand(True)
            b.append(name)
            st = next((x for x in ('waiting', 'running', 'error') if any(s.status == x for s in plive)), None)
            if st:
                b.append(Dot(st))
            b.append(self._small_btn('list-add-symbolic', 'Nouvelle conversation dans ce projet',
                                     lambda path=path: self.win.new_conversation(path)))
            menu = Gio.Menu()
            for label, act in (('Nouvelle conversation', 'win.project-new'), ('Ouvrir le dossier', 'win.project-folder'),
                               ('Ouvrir dans VS Code', 'win.project-code'), ('Ouvrir un terminal ici', 'win.project-term'),
                               ('Retirer de la liste', 'win.project-remove')):
                it = Gio.MenuItem.new(label, None)
                it.set_action_and_target_value(act, GLib.Variant('s', path))
                menu.append_item(it)
            mb = Gtk.MenuButton(icon_name='view-more-symbolic', menu_model=menu, tooltip_text='Plus d’actions')
            mb.add_css_class('flat')
            mb.add_css_class('rowbtn')
            b.append(mb)
            r = self._row(b, 'project', path=path)
            r.set_tooltip_text(tilde(path))
            if not open_:
                continue
            hist = hub.history.get(path)
            if hist is None:
                hub.load_history(path)
                self._row(self._dimrow('Chargement…'), 'none')
                continue
            live_ids = {s.claude_id for s in plive if s.claude_id}
            past = [h for h in hist if h['id'] not in live_ids]
            n = 40 if path in self.more else 5
            for h in past[:n]:
                self._history_row(path, h)
            if len(past) > n:
                self._row(self._dimrow(f'Afficher plus ({len(past) - n})'), 'more', path=path)
            if not past:
                self._row(self._dimrow('Aucune autre conversation'), 'none')
        return False

    def _search_rows(self, sessions):
        q = self.query
        found = 0
        for s in sessions:
            if q in s.title.lower():
                self._session_row(s, self.win.current)
                found += 1
        pools = [(c['path'], 'Chat', [c]) for c in (self.hub.chats or [])]
        pools += [(p['path'], p['name'], self.hub.history.get(p['path']) or []) for p in self.hub.cfg['projects']]
        for path, pname, hist in pools:
            for h in hist:
                if q in h['title'].lower():
                    b = Gtk.Box(spacing=10)
                    col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
                    col.append(lbl(h['title'], ellipsize=True))
                    col.append(lbl(f"{pname} · {ago(h['mtime'])}", 'caption', 'dim-label'))
                    b.append(col)
                    self._row(b, 'history', path=path, id=h['id'])
                    found += 1
                    if found > 80:
                        return
        if not found:
            self._row(self._dimrow('Aucun résultat', 6), 'none')

    def _activated(self, _l, r):
        k, d = getattr(r, 'kind', None), getattr(r, 'data', {})
        if k == 'overview':
            self.win.show_overview()
        elif k == 'project':
            if d['path'] in self.expanded:
                self.expanded.discard(d['path'])
            else:
                self.expanded.add(d['path'])
                self.hub.load_history(d['path'])
            self.save_expanded()
            self.rebuild()
        elif k == 'session':
            s = self.hub.sessions.get(d['sid'])
            if s:
                self.win.open_session(s)
        elif k == 'history':
            self.win.resume(d['path'], d['id'])
        elif k == 'more':
            self.more.add(d['path'])
            self.rebuild()
        elif k == 'add-project':
            self.win.add_project_dialog()
        elif k == 'new-chat':
            self.win.new_chat()

    def reveal(self, s):
        if s and not is_chat(s.cwd) and s.cwd not in self.expanded:
            self.expanded.add(s.cwd)
            self.save_expanded()
        self.rebuild()


# ================================================================ conversation

class ChatPage(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.hub = win.hub
        self.s = None
        self.stick = True
        self.drafts = {}

        self.ov = Gtk.Overlay(vexpand=True)
        self.sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.clamp = Adw.Clamp(maximum_size=880, tightening_threshold=720)
        self.msgs = self._new_msgs()
        self.clamp.set_child(self.msgs)
        self.sw.set_child(self.clamp)
        self.cache = OrderedDict()   # vues déjà construites des dernières conversations : y revenir est instantané
        self.ov.set_child(self.sw)
        self.down = Gtk.Button(icon_name='go-down-symbolic', tooltip_text='Aller en bas', halign=Gtk.Align.END, valign=Gtk.Align.END,
                               margin_end=20, margin_bottom=12)
        self.down.add_css_class('osd')
        self.down.add_css_class('circular')
        self.down.set_visible(False)
        self.down.connect('clicked', lambda _b: self.scroll_bottom(True))
        self.ov.add_overlay(self.down)
        self.append(self.ov)
        adj = self.sw.get_vadjustment()
        adj.connect('value-changed', self._scrolled)
        adj.connect('notify::upper', self._grew)

        cc = Adw.Clamp(maximum_size=880, tightening_threshold=720)
        self.composer = Composer(win, self.hub, self._send, self._stop)
        self.composer.on_settings = self._settings
        self.composer.on_local_command = self._local_command
        self.composer.get_session = lambda: self.s
        self.composer.get_cwd = lambda: self.s.cwd if self.s else None
        cc.set_child(self.composer)
        cc.set_hexpand(True)
        cbox = Gtk.Box(margin_start=18, margin_end=18, margin_bottom=14, margin_top=4)
        cbox.append(cc)
        self.append(cbox)

        dt = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        dt.connect('drop', lambda _t, v, _x, _y: (self.composer.add_files([f.get_path() for f in v.get_files()]), True)[1])
        self.add_controller(dt)

        self.working = None
        self.welcome = None
        self.tool_group = {}
        self.texts = {}
        self.agents = {}
        self.perms = {}
        self.limit = self.LIMIT
        self.skel = None
        self._build = 0
        self.building = False
        self.backlog = []

    LIMIT = 60
    CACHE = 6
    VIEW = ('msgs', 'tool_group', 'texts', 'agents', 'perms', 'working', 'welcome', 'limit', 'stick')

    @staticmethod
    def _new_msgs():
        return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_top=20, margin_bottom=20, margin_start=18, margin_end=18)

    def _stash(self):
        if not self.s or self.s.id not in self.hub.sessions:
            return
        v = {k: getattr(self, k) for k in self.VIEW}
        v['scroll'] = self.sw.get_vadjustment().get_value()
        if self.working is not None:
            v['work'] = (self.work_lbl, self.work_time)
        self.cache[self.s.id] = v
        self.cache.move_to_end(self.s.id)
        while len(self.cache) > self.CACHE:
            self.cache.popitem(last=False)

    def invalidate(self, s):
        """Une conversation en arrière-plan a changé : sa vue sera reconstruite à la prochaine ouverture."""
        self.cache.pop(s.id, None)

    def ctx(self):
        return {'on_link': self.win.on_link, 'toast': self.win.toast, 'cwd': self.s.cwd if self.s else None,
                'submit': lambda t: self._send(t, []), 'open_file': self.win.open_file}

    # -- défilement
    def _scrolled(self, adj):
        bottom = adj.get_value() + adj.get_page_size() >= adj.get_upper() - 40
        self.stick = bottom
        self.down.set_visible(not bottom)

    def _grew(self, adj, _p):
        if self.stick:
            GLib.idle_add(self.scroll_bottom)

    def scroll_bottom(self, force=False):
        adj = self.sw.get_vadjustment()
        adj.set_value(adj.get_upper() - adj.get_page_size())
        if force:
            self.stick = True
        return False

    # -- session
    def show(self, s):
        prev = self.s
        if prev is not None and prev is not s:
            self.drafts[prev.id] = (self.composer.get_text(), list(self.composer.attachments))
        if prev is not s:
            text, atts = self.drafts.pop(s.id, ('', []))
            self.composer.set_text(text)
            self.composer.attachments = []
            self.composer.add_files([a['path'] for a in atts])
        if prev is not s:
            self._stash()
        self.s = s
        self.composer.set_values(s.model, s.mode, s.effort)
        v = self.cache.pop(s.id, None) if prev is not s else None
        if v and not s.loading:
            for k in self.VIEW:
                setattr(self, k, v[k])
            if 'work' in v:
                self.work_lbl, self.work_time = v['work']
            self.clamp.set_child(self.msgs)
            self.on_session()
            if self.stick:
                GLib.idle_add(self.scroll_bottom, True)
            else:
                GLib.idle_add(lambda y=v['scroll']: (self.sw.get_vadjustment().set_value(y), False)[1])
            self._fade()
        elif prev is not s or not s.loading:
            self.msgs = self._new_msgs()
            self.clamp.set_child(self.msgs)
            self._reset_view()
            self.stick = True
            self.limit = self.LIMIT
            self.render_all()
            self.on_session()
        GLib.idle_add(self.composer.focus)

    def _reset_view(self):
        self._build += 1          # annule une construction progressive en cours
        self.building = False
        self.backlog = []
        self.tool_group, self.texts, self.agents, self.perms = {}, {}, {}, {}
        self.working = None
        self.welcome = None
        self._skeleton(False)

    def _fade(self):
        """Petite apparition en fondu de la conversation (relancée à chaque ouverture)."""
        m = self.msgs
        m.remove_css_class('fadein')
        GLib.idle_add(lambda: (m.add_css_class('fadein'), False)[1])

    def _skeleton(self, on=True):
        """Squelette animé affiché pendant la lecture de l'historique ou la construction de la vue."""
        if not on:
            if self.skel is not None:
                self.ov.remove_overlay(self.skel)
                self.skel = None
            return
        if self.skel is not None:
            return
        clamp = Adw.Clamp(maximum_size=880, tightening_threshold=720, valign=Gtk.Align.START)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, margin_top=26, margin_start=18, margin_end=18)
        for kind, widths in (('me', [240]), ('ai', [520, 460, 300]), ('card', [600]), ('ai', [480, 380]), ('me', [180])):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                          halign=Gtk.Align.END if kind == 'me' else Gtk.Align.FILL)
            for w in widths:
                b = Gtk.Box(halign=Gtk.Align.END if kind == 'me' else Gtk.Align.START)
                b.set_size_request(w, 38 if kind == 'card' else (30 if kind == 'me' else 14))
                b.add_css_class('skel')
                b.add_css_class('skel-' + kind)
                col.append(b)
            box.append(col)
        clamp.set_child(box)
        clamp.set_can_target(False)
        self.skel = clamp
        self.ov.add_overlay(clamp)

    def on_loaded(self, s):
        self.invalidate(s)
        if s is self.s:
            self.limit = self.LIMIT
            self.stick = True
            self.render_all()
            self.on_session()

    CHUNK = 18

    def render_all(self, limit=None):
        """Construit la vue de la conversation. Courte : d'un coup. Longue : par petits paquets entre deux images,
        sous un squelette animé, puis apparition en fondu (l'interface ne se fige jamais)."""
        if limit:
            self.limit = limit
        clear(self.msgs)
        self._reset_view()
        s = self.s
        if s.loading:
            self.msgs.add_css_class('building')
            self._skeleton(True)
            return
        visible = [e for e in s.events if e['k'] not in ('tool_done', 'perm_done', 'agent_done')]
        if not visible:
            self.msgs.remove_css_class('building')
            self._welcome()
            self._update_working()
            self._fade()
            return
        done = {e['id']: e for e in s.events if e['k'] == 'tool_done'}
        pdone = {e['reqId']: e for e in s.events if e['k'] == 'perm_done'}
        start = 0
        if len(visible) > self.limit:
            start = len(visible) - self.limit
            b = Gtk.Button(label=f'Afficher plus ({start} éléments plus anciens)', halign=Gtk.Align.CENTER)
            b.add_css_class('pill')
            b.add_css_class('small')
            b.connect('clicked', lambda _b: self._more())
            self.msgs.append(b)
        items = visible[start:]
        if len(items) <= self.CHUNK:
            for e in items:
                self._add(e, done.get(e.get('id')), pdone.get(e.get('reqId')))
            self._built()
            return
        self.building = True
        self.msgs.add_css_class('building')
        self._skeleton(True)
        bid = self._build

        def step(i=0):
            if bid != self._build:          # une autre conversation a été ouverte entre-temps
                return False
            for e in items[i:i + self.CHUNK]:
                self._add(e, done.get(e.get('id')), pdone.get(e.get('reqId')))
            if i + self.CHUNK < len(items):
                GLib.idle_add(step, i + self.CHUNK, priority=GLib.PRIORITY_DEFAULT_IDLE)
            else:
                self.building = False
                for ev in self.backlog:     # ce qui est arrivé pendant la construction
                    self._add(ev)
                self.backlog = []
                self._built()
            return False
        GLib.idle_add(step, 0, priority=GLib.PRIORITY_DEFAULT_IDLE)

    def _built(self):
        cb, self._after_build = getattr(self, '_after_build', None), None
        if cb:
            cb()
        self._update_working()
        self.msgs.remove_css_class('building')
        self._skeleton(False)
        self._fade()
        if self.stick:
            GLib.idle_add(self.scroll_bottom, True)
            GLib.timeout_add(120, self.scroll_bottom, True)

    def _more(self):
        """Charge des éléments plus anciens sans perdre sa place dans la lecture."""
        adj = self.sw.get_vadjustment()
        from_bottom = adj.get_upper() - adj.get_value()
        self.stick = False

        def restore():
            adj.set_value(max(0, adj.get_upper() - from_bottom))
            return False
        self._after_build = lambda: GLib.timeout_add(60, restore)
        self.render_all(self.limit + 120)

    def _welcome(self):
        chat = is_chat(self.s.cwd)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=56, halign=Gtk.Align.CENTER)
        box.add_css_class('welcome')
        box.append(icon(APP_ID, size=48))
        box.append(lbl('Nouveau chat' if chat else f'Nouvelle conversation · {self.hub.project_name(self.s.cwd)}',
                       'title-2', xalign=0.5, wrap=True))
        sub = ('Pose une question ou demande une app. Claude a son propre dossier pour ce chat '
               f'({tilde(self.s.cwd)}) et peut y créer ce qu’il veut.') if chat else \
              'Claude peut lire, modifier et lancer ce dont il a besoin dans ce projet. Le menu des autorisations, en bas, règle ce qu’il peut faire sans te demander.'
        t = lbl(sub, 'dim-label', xalign=0.5, wrap=True)
        t.set_max_width_chars(70)
        box.append(t)
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2, min_children_per_line=1,
                           homogeneous=True, margin_top=12)
        flow.set_column_spacing(8)
        flow.set_row_spacing(8)
        for text, ic in (CHAT_SUGGEST if chat else SUGGEST):
            b = Gtk.Button()
            b.add_css_class('suggestion')
            bb = Gtk.Box(spacing=10)
            bb.append(icon(ic, 'dim-label'))
            bb.append(lbl(text, wrap=True))
            b.set_child(bb)
            if text.startswith('Analyse un fichier'):
                b.connect('clicked', lambda _b: self.composer.pick_files())
            elif chat:
                b.connect('clicked', lambda _b, t=text: (self.composer.set_text(t + ' : '), self.composer.focus(),
                                                         self.composer.buf.place_cursor(self.composer.buf.get_end_iter())))
            else:
                b.connect('clicked', lambda _b, t=text: self._send(t, []))
            flow.append(b)
        box.append(flow)
        self.msgs.append(box)
        self.welcome = box

    def _last_content(self):
        last = self.msgs.get_last_child()
        if last is not None and last is self.working:
            last = last.get_prev_sibling()
        return last

    def _add(self, e, done=None, pdone=None):
        k = e['k']
        if k in ('tool_done', 'perm_done', 'agent_done'):
            if k == 'tool_done' and e['id'] in self.tool_group:
                self.tool_group[e['id']].set_done(e['id'], e)
            elif k == 'perm_done' and e['reqId'] in self.perms:
                self.perms[e['reqId']].mark_done(e['decision'])
            return
        if self.welcome is not None:
            if self.welcome.get_parent() is self.msgs:
                self.msgs.remove(self.welcome)
            self.welcome = None
        if k == 'tool':
            if e.get('diff'):
                w = EditCard(e, self.s.cwd, self.win.open_file, done)
                self.tool_group[e['id']] = w
                self._append(w)
                return
            g = self._last_content()
            if not isinstance(g, ToolGroup):
                g = ToolGroup()
                self._append(g)
            g.add(e, done)
            self.tool_group[e['id']] = g
            return
        w = None
        if k == 'user':
            w = UserMessage(e)
        elif k == 'text':
            w = TextMessage(e, self.ctx())
            self.texts[e['id']] = w
        elif k == 'thinking':
            w = ThinkingRow(e)
            self.texts[e['id']] = w
        elif k == 'agent':
            a = self.s.agents.get(e['id']) or {'id': e['id'], 'desc': 'Agent', 'type': '', 'status': 'done', 'steps': 0}
            w = AgentCard(a)
            self.agents[e['id']] = w
        elif k == 'perm':
            w = PermissionCard(e, self._answer, self.ctx())
            self.perms[e['reqId']] = w
            if pdone:
                w.mark_done(pdone['decision'])
        elif k == 'result':
            for t in self.texts.values():
                if isinstance(t, TextMessage):
                    t.finish()
            w = result_line(e, self._copy_last)
        elif k == 'error':
            w = error_box(e['text'])
        elif k == 'note':
            w = note(e['text'])
        if w:
            self._append(w)

    def _append(self, w):
        if self.working is not None and self.working.get_parent() is self.msgs:
            prev = self.working.get_prev_sibling()
            if prev:
                self.msgs.insert_child_after(w, prev)
            else:
                self.msgs.prepend(w)
        else:
            self.msgs.append(w)

    def _update_working(self):
        s = self.s
        if self.working is not None and self.working.get_parent() not in (None, self.msgs):
            self.working = None             # ligne d'une autre conversation : on n'y touche pas
        if s and s.status == 'running':
            if not self.working:
                self.working = Gtk.Box(spacing=10)
                self.working.add_css_class('working')
                self.working.append(Gtk.Spinner(spinning=True))
                self.work_lbl = lbl('', 'dim-label', ellipsize=True)
                self.working.append(self.work_lbl)
                self.work_time = lbl('', 'dim-label', 'numeric')
                self.working.append(self.work_time)
                self.msgs.append(self.working)
            elif self.msgs.get_last_child() is not self.working:
                self.msgs.remove(self.working)
                self.msgs.append(self.working)
            self.work_lbl.set_text(s.activity or 'Travaille…')
            ticker().label(self.work_time, s.turn_start)
        elif self.working:
            if self.working.get_parent() is self.msgs:
                self.msgs.remove(self.working)
            self.working = None

    def _copy_last(self):
        parts = []
        for e in reversed(self.s.events):
            if e['k'] == 'user':
                break
            if e['k'] == 'text' and e.get('text', '').strip():
                parts.append(e['text'])
        copy_text('\n\n'.join(reversed(parts)))
        self.win.toast('Réponse copiée')

    # -- événements du moteur
    def on_event(self, ev):
        if self.building:
            self.backlog.append(ev)
            return
        self._add(ev)

    def on_delta(self, ev):
        w = self.texts.get(ev['id'])
        if w:
            w.update()

    def on_agent(self, a):
        w = self.agents.get(a['id'])
        if w:
            w.update(a)

    def on_session(self):
        s = self.s
        self.composer.set_busy(s.busy)
        self.composer.set_context(s.ctx_tokens, s.ctx_window)
        self._update_working()

    def on_activity(self):
        if self.working is not None and self.s:
            self.work_lbl.set_text(self.s.activity or 'Travaille…')

    # -- actions
    def _send(self, text, atts):
        if not self.s:
            return False
        self.stick = True
        self.s.send(text, atts)
        return True

    def _stop(self):
        if self.s:
            self.s.stop()
            self.win.toast('Arrêt demandé…')

    def _settings(self, **kw):
        if self.s:
            self.s.apply_settings(**kw)
            self.win._update_header()

    def _local_command(self, name):
        if name == 'clear':
            if is_chat(self.s.cwd):
                self.win.new_chat()
            else:
                self.win.new_conversation(self.s.cwd)
            return True
        if name == 'model':
            self.composer.model.popup()
            return True
        return False

    def _answer(self, req, decision, answers, msg):
        if self.s:
            self.s.answer(req, decision, answers, msg)


# ================================================================ carte des projets

def map_section(win, cards, on_pick):
    """La carte de tous les projets, rangés comme sur le disque. Chaque groupe reçoit une couleur (g-0 … g-4)."""
    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
    groups = []
    for c in cards:
        if c['group'] not in groups:
            groups.append(c['group'])
    for g in groups:
        cs = [c for c in cards if c['group'] == g]
        n = sum(len(c['items']) for c in cs)
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, min_children_per_line=1, max_children_per_line=4,
                           homogeneous=False, valign=Gtk.Align.START)
        flow.set_column_spacing(12)
        flow.set_row_spacing(12)
        for c in cs:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.START)
            card.add_css_class('mapcard')
            card.add_css_class(f'g-{groups.index(g) % 5}')
            t = lbl(c['title'], 'maptitle', ellipsize=True)
            card.append(t)
            card.append(lbl(tilde(c['path']), 'caption', 'dim-label', ellipsize=True))
            items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=6)
            for it in c['items']:
                b = Gtk.Button()
                b.add_css_class('flat')
                b.add_css_class('mapitem')
                row = Gtk.Box(spacing=8)
                row.append(lbl(it['name'], 'mapname'))
                d = lbl(it['desc'], 'caption', 'dim-label', ellipsize=True)
                d.set_hexpand(True)
                row.append(d)
                b.set_child(row)
                b.set_tooltip_text(f"{it['name']}\n{tilde(it['path'])}" + (f"\n{it['desc']}" if it['desc'] else ''))
                b.connect('clicked', lambda _b, it=it, g=g: on_pick(dict(it, group=g)))
                items.append(b)
            card.append(items)
            flow.append(card)
        head = Gtk.Box(spacing=10)
        head.append(lbl(g, 'mapgroup', f'g-{groups.index(g) % 5}'))
        head.append(lbl(f'{n} dossier{"s" if n > 1 else ""}', 'caption', 'dim-label'))
        if g == 'ARCHIVES':
            exp = Gtk.Expander(child=flow)
            exp.set_label_widget(head)
            root.append(exp)
        else:
            root.append(head)
            root.append(flow)
    return root


def project_dialog(win, item):
    """Fiche d'un projet : actions, journal de travail de Claude, conversations du dossier et des sous-dossiers."""
    path = item['path']
    dlg = Adw.Dialog(title=item['name'], content_width=640, content_height=700)
    tv = Adw.ToolbarView()
    tv.add_top_bar(Adw.HeaderBar())
    page = Adw.PreferencesPage()
    g = Adw.PreferencesGroup(title=item['name'], description=GLib.markup_escape_text(
        (item.get('desc') + '\n' if item.get('desc') else '') + tilde(path)))
    row = Gtk.Box(spacing=8, margin_top=6)
    b = Gtk.Button(label='Nouvelle conversation ici')
    b.add_css_class('suggested-action')
    b.add_css_class('pill')
    b.connect('clicked', lambda _b: (dlg.close(), win.new_conversation(win._ensure_project(path))))
    row.append(b)
    for ic, tip, how in (('folder-open-symbolic', 'Ouvrir le dossier', 'folder'), ('text-editor-symbolic', 'Ouvrir dans VS Code', 'code'),
                         ('utilities-terminal-symbolic', 'Ouvrir un terminal ici', 'terminal')):
        bb = Gtk.Button(icon_name=ic, tooltip_text=tip, valign=Gtk.Align.CENTER)
        bb.add_css_class('circular')
        bb.connect('clicked', lambda _b, how=how: (dlg.close(), win.open_terminal(path, new=True)) if how == 'terminal'
                   else win.app.open_path(path, how))
        row.append(bb)
    if hasattr(win, 'open_file'):
        bb = Gtk.Button(icon_name='view-dual-symbolic', tooltip_text='Parcourir dans l’appli', valign=Gtk.Align.CENTER)
        bb.add_css_class('circular')
        bb.connect('clicked', lambda _b: (dlg.close(), win.open_file(path)))
        row.append(bb)
    g.add(row)
    page.add(g)
    gj = Adw.PreferencesGroup(title='Journal de Claude', description='Ce que Claude a fait ici récemment (fichier .claude/journal.md)')
    entries = projmap.journal_tail(path, 6)
    if entries:
        for title, lines in reversed(entries):
            r = Adw.ExpanderRow(title=GLib.markup_escape_text(title))
            body = lbl('\n'.join(l.replace('**', '').lstrip('- ') for l in lines), 'dim-label', wrap=True, selectable=True)
            body.set_margin_start(12)
            body.set_margin_end(12)
            body.set_margin_top(6)
            body.set_margin_bottom(8)
            r.add_row(body)
            gj.add(r)
    else:
        gj.add(Adw.ActionRow(title='Pas encore de journal', subtitle='Il se remplit tout seul quand Claude modifie des fichiers ici.'))
    page.add(gj)
    gh = Adw.PreferencesGroup(title='Conversations', description='Dans ce dossier et ses sous-dossiers')
    wait = Adw.ActionRow(title='Recherche…')
    gh.add(wait)
    page.add(gh)
    tv.set_content(page)
    dlg.set_child(tv)

    def got(hist):
        gh.remove(wait)
        if not hist:
            gh.add(Adw.ActionRow(title='Aucune conversation Claude ici pour l’instant'))
        for h in hist[:25]:
            sub = ago(h['mtime'])
            if h['cwd'] != path:
                sub += ' · ' + h['cwd'][len(path) + 1:]
            r = Adw.ActionRow(title=GLib.markup_escape_text(h['title']), subtitle=GLib.markup_escape_text(sub))
            r.add_suffix(icon('go-next-symbolic', 'dim-label'))
            r.set_activatable(True)
            r.connect('activated', lambda _r, h=h: (dlg.close(), win.resume(win._ensure_project(h['cwd'], quiet=True), h['id'])))
            gh.add(r)
        return False

    def work():
        try:
            res = projmap.related_history(path, 40)
        except Exception:
            res = []
        GLib.idle_add(got, res)
    import threading
    threading.Thread(target=work, daemon=True).start()
    dlg.present(win)


def project_context(hub, s):
    """Texte ajouté au prompt système : où trouver la carte, et ce qui s'est passé récemment dans ce projet."""
    out = ['', '',
           f"Project map: all of the user's projects (name, path, one-line description) are listed in {projmap.MAP_FILE}. "
           'Read it when the user mentions a project by name or you need to locate one of their folders.',
           'Work journal: every project keeps a log of past Claude work in `.claude/journal.md` (written automatically by '
           'Claude Desk after each task that changed files). Check its last entries when you need to know what was done recently.']
    if is_chat(s.cwd):
        return '\n'.join(out)
    try:
        hist = projmap.related_history(s.cwd, 8)
    except Exception:
        hist = []
    hist = [h for h in hist if h['id'] != s.claude_id]
    if hist:
        out.append('Recent Claude conversations in this folder and its subfolders (newest first; transcripts are in '
                   '~/.claude/projects/<encoded path>/<id>.jsonl if you need details):')
        for h in hist[:8]:
            where = '' if h['cwd'] == s.cwd else f" [{h['cwd'][len(s.cwd) + 1:]}]"
            out.append(f"- {time.strftime('%Y-%m-%d', time.localtime(h['mtime']))} · {h['title']}{where} (id {h['id'][:8]})")
    entries = projmap.journal_tail(s.cwd, 4)
    if entries:
        out.append('Last entries of this project\'s work journal:')
        for title, lines in entries:
            out.append(f'- {title}: ' + ' '.join(l.replace('**', '').lstrip('- ') for l in lines if not l.startswith('- Conversation'))[:300])
    return '\n'.join(out)


# ================================================================ vue d'ensemble

class OverviewPage(Gtk.Box):
    def __init__(self, win):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.hub = win.hub
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=1060, tightening_threshold=800)
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=26, margin_top=26, margin_bottom=30, margin_start=24, margin_end=24)
        clamp.set_child(self.box)
        sw.set_child(clamp)
        self.append(sw)

        start = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        head.append(lbl('Nouvelle tâche', 'title-2'))
        head.append(lbl('Choisis un projet, ou « Chat » pour travailler sans projet, puis décris la tâche. Tu peux en lancer plusieurs : elles tournent en parallèle.',
                        'dim-label', wrap=True))
        start.append(head)
        self.setup = Adw.Banner(revealed=False)
        self.setup.connect('button-clicked', lambda _b: self._setup_action())
        start.append(self.setup)
        self.composer = Composer(win, self.hub, self._launch, with_project=True,
                                 placeholder='Décris ce que Claude doit faire…   « / » commandes · « @ » fichiers')
        self.composer.get_cwd = self._cwd
        self.composer.set_values(self.hub.cfg['defaultModel'], self.hub.cfg['defaultMode'], self.hub.cfg.get('defaultEffort', ''))
        start.append(self.composer)
        self.detect = Gtk.Box(spacing=8)
        self.detect.add_css_class('detect')
        self.detect_icon = icon('find-location-symbolic', 'accent', size=14)
        self.detect.append(self.detect_icon)
        self.detect_lbl = lbl('', 'caption', ellipsize=True)
        self.detect_lbl.set_hexpand(True)
        self.detect.append(self.detect_lbl)
        self.detect.set_visible(False)
        start.append(self.detect)
        self.detected = None
        self._detect_src = 0
        self.composer.buf.connect('changed', lambda *_: self._schedule_detect())
        self.composer.project.connect('notify::selected', lambda *_: self._schedule_detect())
        self.open_after = Gtk.CheckButton(label='Ouvrir la conversation après le lancement')
        self.open_after.set_active(bool(self.hub.cfg.get('openAfterLaunch', False)))
        self.open_after.connect('toggled', lambda c: self.hub.set_cfg('openAfterLaunch', c.get_active()))
        start.append(self.open_after)
        self.box.append(start)

        self.map_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        mh = Gtk.Box(spacing=8)
        mh.append(lbl('Carte des projets', 'title-3'))
        mh.append(Gtk.Box(hexpand=True))
        rb = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Relire les dossiers')
        rb.add_css_class('flat')
        rb.connect('clicked', lambda _b: self.win.pmap.load(force=True))
        mh.append(rb)
        self.map_box.append(mh)
        self.map_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.map_box.append(self.map_body)
        self.win.pmap.listeners.append(self._map_changed)
        self.stats = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, min_children_per_line=2, max_children_per_line=4, homogeneous=True)
        self.stats.set_column_spacing(12)
        self.stats.set_row_spacing(12)
        self.box.append(self.stats)
        self.live_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.live_box.append(lbl('En cours', 'heading'))
        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3, min_children_per_line=1, homogeneous=True)
        self.flow.set_column_spacing(12)
        self.flow.set_row_spacing(12)
        self.live_box.append(self.flow)
        self.box.append(self.live_box)
        self.recent_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.box.append(self.recent_box)
        self.box.insert_child_after(self.map_box, self.live_box)
        self._map_changed()
        self._pending = False
        self.projects_sig = None
        self.refresh()

    def _targets(self):
        return [{'path': '__auto__', 'name': 'Projet détecté'}, {'path': None, 'name': 'Chat (sans projet)'}] + self.hub.cfg['projects']

    def _cwd(self):
        t = self._targets()
        i = self.composer.project.get_selected()
        p = t[i]['path'] if 0 <= i < len(t) else None
        if p == '__auto__':
            return self.detected['path'] if self.detected else None
        return p

    def _setup_state(self):
        """Premier lancement : Claude Code absent ou compte pas connecté."""
        import shutil
        if not (os.path.exists(CLAUDE_BIN) or shutil.which(CLAUDE_BIN)):
            return 'install', 'Claude Code n’est pas installé : Claude Desk en a besoin pour fonctionner.', 'Comment faire'
        aid = self.hub.cfg.get('account') or 'default'
        if not accounts.logged_in(self.hub.cfg, aid) and not (self.hub.meta.get('account') or {}).get('email'):
            return 'login', 'Ce compte Claude n’est pas encore connecté.', 'Se connecter'
        return None, '', ''

    def _setup_action(self):
        kind = self._setup_state()[0]
        if kind == 'install':
            from .live import open_uri
            open_uri('https://docs.claude.com/claude-code')
            self.win.toast('Installe Claude Code (curl -fsSL https://claude.ai/install.sh | bash), puis relance Claude Desk')
        elif kind == 'login':
            self.win.login_account(self.hub.cfg.get('account') or 'default')

    def _map_changed(self):
        clear(self.map_body)
        if self.win.pmap.cards:
            self.map_body.append(map_section(self.win, self.win.pmap.cards, lambda it: project_dialog(self.win, it)))
        elif self.win.pmap.loaded_at:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            box.append(lbl('Ta carte se remplira toute seule avec les dossiers où tu travailles avec Claude. '
                           'Tu peux aussi ajouter un projet, ou décrire ton rangement dans ~/.config/claude-desk/carte.json.',
                           'dim-label', wrap=True))
            b = Gtk.Button(label='Ajouter un projet', halign=Gtk.Align.START)
            b.add_css_class('pill')
            b.connect('clicked', lambda _b: self.win.add_project_dialog())
            box.append(b)
            self.map_body.append(box)
        else:
            self.map_body.append(lbl('Lecture des dossiers…', 'dim-label'))
        self._schedule_detect()

    def _schedule_detect(self):
        if self._detect_src:
            GLib.source_remove(self._detect_src)
        self._detect_src = GLib.timeout_add(250, self._detect)

    def _detect(self):
        """« Projet détecté » : le projet est deviné d'après le texte (nom ou description), avant même l'envoi."""
        self._detect_src = 0
        t = self._targets()
        i = self.composer.project.get_selected()
        auto = 0 <= i < len(t) and t[i]['path'] == '__auto__'
        text = self.composer.get_text().strip()
        if not auto or not text:
            self.detected = None
            self.detect.set_visible(False)
            return False
        it, _score = projmap.find_project(text, self.win.pmap.items, [p['path'] for p in self.hub.cfg['projects']])
        self.detected = it
        if it:
            self.detect_lbl.set_markup(f'Projet : <b>{GLib.markup_escape_text(it["name"])}</b>   '
                                       f'<span alpha="60%">{GLib.markup_escape_text(tilde(it["path"]))}</span>')
            self.detect_icon.set_from_icon_name('folder-symbolic')
        else:
            self.detect_lbl.set_markup('Aucun projet reconnu : ce sera un <b>chat</b>. Écris le nom du projet pour travailler dedans.')
            self.detect_icon.set_from_icon_name('user-available-symbolic')
        self.detect.set_visible(True)
        return False

    def _launch(self, text, atts):
        if not text and not atts:
            return False
        t = self._targets()
        target = t[min(max(0, self.composer.project.get_selected()), len(t) - 1)]
        self.hub.cfg['lastProject'] = target['path'] or '__chat__'
        if target['path'] == '__auto__':
            self._detect()
            it = self.detected
            target = {'path': self.win._ensure_project(it['path'], quiet=True), 'name': it['name']} if it else \
                {'path': None, 'name': 'Chat'}
        path = target['path'] or self.hub.new_chat_dir()
        model, mode, effort = self.composer.values()
        s = self.hub.new_session(path, model, mode)
        s.effort = effort
        s.send(text, atts)
        if self.open_after.get_active():
            self.win.open_session(s)
        else:
            self.win.toast(f'Tâche lancée · {target["name"]}')
        return True

    def refresh(self, slow=False):
        if not self._pending:
            self._pending = True
            GLib.timeout_add(600 if slow else 150, self._render)

    def _render(self):
        self._pending = False
        hub = self.hub
        kind, text, btn = self._setup_state()
        self.setup.set_title(text)
        self.setup.set_button_label(btn or None)
        self.setup.set_revealed(bool(kind))
        targets = self._targets()
        sig = tuple(p['path'] for p in targets)
        if sig != self.projects_sig:
            self.projects_sig = sig
            self.composer.project.set_model(Gtk.StringList.new([p['name'] for p in targets]))
            idx = 0   # « Projet détecté » : il suffit d'écrire le nom du projet dans la demande
            self.composer.project.set_selected(idx)
        sessions = [s for s in hub.sessions.values() if s.events or s.proc]
        clear(self.stats)
        self.stats.set_visible(bool(sessions))
        agents_running = sum(1 for s in sessions for a in s.agents.values() if a['status'] == 'running')
        waiting = sum(1 for s in sessions if s.status == 'waiting')
        for n, t, css in ((sum(1 for s in sessions if s.status == 'running'), 'en cours', ''),
                          (waiting, 'attendent ta réponse', 'warning' if waiting else ''),
                          (agents_running, 'agents actifs', ''),
                          (len(sessions), 'conversations ouvertes', '')):
            c = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            c.add_css_class('card')
            c.add_css_class('stat')
            c.append(lbl(str(n), 'stat-num', 'numeric', css))
            c.append(lbl(t, 'dim-label', 'caption'))
            self.stats.append(c)
        clear(self.flow)
        order = {'waiting': 0, 'running': 1, 'error': 2, 'idle': 3}
        sessions.sort(key=lambda s: (order[s.status], -s.last_active))
        self.live_box.set_visible(bool(sessions))
        for s in sessions:
            self.flow.append(self._card(s))
        clear(self.recent_box)
        recent = []
        live_ids = {s.claude_id for s in hub.sessions.values() if s.claude_id}
        for c in hub.chats or []:
            recent.append((c['mtime'], c['path'], 'Chat', c))
        for p in hub.cfg['projects']:
            hist = hub.history.get(p['path'])
            if hist is None:
                hub.load_history(p['path'])
                continue
            for h in hist[:6]:
                recent.append((h['mtime'], p['path'], p['name'], h))
        recent = [r for r in sorted(recent, key=lambda x: -x[0]) if r[3]['id'] not in live_ids][:8]
        if recent:
            self.recent_box.append(lbl('Reprendre', 'heading'))
            lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lst.add_css_class('boxed-list')
            for _m, path, pname, h in recent:
                r = Adw.ActionRow(title=GLib.markup_escape_text(h['title']), subtitle=GLib.markup_escape_text(f'{pname} · {ago(h["mtime"])}'))
                r.add_prefix(icon('user-available-symbolic' if pname == 'Chat' else 'folder-symbolic', 'dim-label'))
                r.add_suffix(icon('go-next-symbolic', 'dim-label'))
                r.set_activatable(True)
                r.connect('activated', lambda _r, path=path, sid=h['id']: self.win.resume(path, sid))
                lst.append(r)
            self.recent_box.append(lst)
        elif not sessions and not hub.cfg['projects']:
            st = Adw.StatusPage(icon_name='folder-symbolic', title='Bienvenue',
                                description='Lance un chat ci-dessus, ou ajoute un projet (un dossier de ton PC) pour que Claude travaille dessus.')
            b = Gtk.Button(label='Ajouter un projet', halign=Gtk.Align.CENTER)
            b.add_css_class('pill')
            b.connect('clicked', lambda _b: self.win.add_project_dialog())
            st.set_child(b)
            self.recent_box.append(st)
        return False

    def _card(self, s):
        hub = self.hub
        b = Gtk.Button()
        b.add_css_class('card')
        b.add_css_class('sessioncard')
        if s.status == 'waiting':
            b.add_css_class('waiting')
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        top = Gtk.Box(spacing=8)
        top.append(lbl(hub.project_name(s.cwd), 'caption', 'dim-label', ellipsize=True))
        top.append(Gtk.Box(hexpand=True))
        top.append(Dot(s.status))
        top.append(lbl(STATUS[s.status], 'caption', {'waiting': 'warning', 'error': 'error', 'running': 'accent'}.get(s.status, 'dim-label')))
        col.append(top)
        col.append(lbl(s.title, 'heading', ellipsize=True))
        last = next((e['text'] for e in reversed(s.events) if e['k'] == 'text' and e.get('text', '').strip()), '')
        act = s.activity if s.status != 'idle' else (short(last.replace('#', '').replace('*', '').replace('`', ''), 140) if last else 'Prêt')
        col.append(lbl(act or STATUS[s.status], 'dim-label', ellipsize=True, lines=2, wrap=True))
        agents = list(s.agents.values())
        if agents:
            n_done = sum(1 for x in agents if x['status'] != 'running')
            h = Gtk.Box()
            h.append(lbl(f'{len(agents) - n_done} agent(s) en cours' if n_done < len(agents) else 'Agents terminés', 'caption', 'dim-label'))
            h.append(Gtk.Box(hexpand=True))
            h.append(lbl(f'{n_done}/{len(agents)}', 'caption', 'dim-label', 'numeric'))
            col.append(h)
            bar = Gtk.ProgressBar()
            bar.add_css_class('thin')
            bar.set_fraction(n_done / len(agents))
            if n_done == len(agents):
                bar.add_css_class('success')
            col.append(bar)
        elif s.status == 'running':
            col.append(progress())
        foot = Gtk.Box()
        tl = lbl('', 'caption', 'dim-label', 'numeric')
        if s.turn_start:
            ticker().label(tl, s.turn_start)
        else:
            tl.set_text(ago(s.last_active))
        foot.append(tl)
        foot.append(Gtk.Box(hexpand=True))
        if s.files:
            foot.append(lbl(f'{len(s.files)} fichier(s) modifié(s)', 'caption', 'dim-label'))
        col.append(foot)
        b.set_child(col)
        b.connect('clicked', lambda _b: self.win.open_session(s))
        return b


# ================================================================ fenêtre

class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Claude Desk')
        self.app = app
        self.hub = app.hub
        self.current = None
        self.pmap = projmap.ProjectMap()
        from . import markdown as _md
        _md.TOAST = self.toast   # « Copié : … » quand on clique un code dans le texte
        self.hub.context_provider = lambda s: project_context(self.hub, s)
        w, h = self.hub.cfg.get('winSize', [1360, 860])
        self.set_default_size(w, h)
        self.set_size_request(380, 400)
        if self.hub.cfg.get('winMax'):
            self.maximize()

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)

        self.sidebar = Sidebar(self)
        side_tv = Adw.ToolbarView()
        side_hb = Adw.HeaderBar()
        side_hb.set_title_widget(Adw.WindowTitle(title='Claude Desk'))
        nb = Gtk.Button(icon_name='list-add-symbolic', tooltip_text='Nouveau chat (Ctrl+T)')
        nb.connect('clicked', lambda _b: self.new_chat())
        side_hb.pack_start(nb)
        menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append('Nouveau chat', 'win.new-chat')
        sec.append('Nouvelle conversation dans le projet', 'win.new')
        sec.append('Ajouter un projet…', 'win.add-project')
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append('Ouvrir un fichier à côté du chat…', 'win.open-file')
        sec.append('Statistiques', 'win.insights')
        sec.append('Claude : personnalité, mémoire, skills', 'win.brain')
        sec.append('GitHub', 'win.github')
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append('Serveurs MCP & commandes', 'win.capabilities')
        sec.append('Préférences', 'app.preferences')
        sec.append('Raccourcis clavier', 'win.shortcuts')
        sec.append('À propos de Claude Desk', 'app.about')
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append('Quitter', 'app.quit')
        menu.append_section(None, sec)
        mb = Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=menu, tooltip_text='Menu principal', primary=True)
        side_hb.pack_end(mb)
        side_tv.add_top_bar(side_hb)
        side_tv.set_content(self.sidebar)
        side_page = Adw.NavigationPage(title='Claude Desk', child=side_tv)

        self.title = Adw.WindowTitle(title='Vue d’ensemble')
        content_tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        hb.set_title_widget(self.title)
        cap = Gtk.Button(icon_name='applications-engineering-symbolic', tooltip_text='Skills & serveurs (Ctrl+Maj+K)')
        cap.connect('clicked', lambda _b: self.activate_action('win.capabilities', None))
        hb.pack_start(cap)
        self.panel_btn = Gtk.ToggleButton(icon_name='sidebar-show-right-symbolic', tooltip_text='Panneau d’activité (F9)')
        hb.pack_end(self.panel_btn)
        tb = Gtk.Button(icon_name='utilities-terminal-symbolic', tooltip_text='Terminal du projet (Ctrl+J)')
        tb.connect('clicked', lambda _b: self.toggle_terminal())
        hb.pack_end(tb)
        omenu = Gio.Menu()
        s1 = Gio.Menu()
        s1.append('Renommer…', 'win.rename')
        s1.append('Exporter en Markdown…', 'win.export')
        s1.append('Compacter le contexte', 'win.compact')
        s1.append('Copier l’identifiant de session', 'win.copy-id')
        omenu.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append('Ouvrir le dossier', 'win.open-folder')
        s2.append('Ouvrir dans VS Code', 'win.open-code')
        s2.append('Ouvrir un terminal ici', 'win.open-term')
        omenu.append_section(None, s2)
        s3 = Gio.Menu()
        s3.append('Fermer la conversation', 'win.close-session')
        omenu.append_section(None, s3)
        self.conv_menu = Gtk.MenuButton(icon_name='view-more-symbolic', menu_model=omenu, tooltip_text='Actions de la conversation')
        hb.pack_end(self.conv_menu)
        content_tv.add_top_bar(hb)
        self.banner = Adw.Banner(title='')
        self.banner.set_button_label('Voir')
        self.banner.connect('button-clicked', lambda _b: self._open_waiting())
        content_tv.add_top_bar(self.banner)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.overview = OverviewPage(self)
        self.chat = ChatPage(self)
        self.stack.add_named(self.overview, 'overview')
        self.stack.add_named(self.chat, 'chat')
        # lecteur de fichiers à côté du chat (PDF, HTML, images, code…), créé à la première ouverture
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True)
        self.paned.set_start_child(self.stack)
        self.paned.set_resize_start_child(True)
        self.paned.set_shrink_start_child(False)
        self.files = None
        # terminaux intégrés sous le chat (VTE), créés à la première ouverture
        self.vpaned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, wide_handle=True)
        self.vpaned.set_start_child(self.paned)
        self.vpaned.set_resize_start_child(True)
        self.vpaned.set_shrink_start_child(False)
        self.terms = None
        content_tv.set_content(self.vpaned)

        self.panel = ActivityPanel(app)
        panel_tv = Adw.ToolbarView()
        phb = Adw.HeaderBar()
        phb.set_title_widget(Adw.WindowTitle(title='Activité'))
        panel_tv.add_top_bar(phb)
        panel_tv.set_content(self.panel)

        self.osv = Adw.OverlaySplitView(sidebar_position=Gtk.PackType.END)
        self.osv.set_content(content_tv)
        self.osv.set_sidebar(panel_tv)
        self.osv.set_max_sidebar_width(340)
        self.osv.set_min_sidebar_width(280)
        self.osv.set_sidebar_width_fraction(0.27)
        self.osv.set_show_sidebar(self.hub.cfg.get('panel', True))
        self.osv.bind_property('show-sidebar', self.panel_btn, 'active', GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        content_page = Adw.NavigationPage(title='Contenu', child=self.osv)

        self.nsv = Adw.NavigationSplitView()
        self.nsv.set_sidebar(side_page)
        self.nsv.set_content(content_page)
        self.nsv.set_min_sidebar_width(250)
        self.nsv.set_max_sidebar_width(320)
        self.toasts.set_child(self.nsv)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse('max-width: 1100sp'))
        bp.add_setter(self.osv, 'collapsed', True)
        bp.add_setter(self.osv, 'show-sidebar', False)
        self.add_breakpoint(bp)
        bp2 = Adw.Breakpoint.new(Adw.BreakpointCondition.parse('max-width: 860sp'))
        bp2.add_setter(self.osv, 'collapsed', True)
        bp2.add_setter(self.osv, 'show-sidebar', False)
        bp2.add_setter(self.nsv, 'collapsed', True)
        self.add_breakpoint(bp2)

        self._actions()
        self.pmap.load()
        GLib.timeout_add_seconds(90, lambda: (self._github_sync(), False)[1])
        GLib.timeout_add_seconds(1800, self._github_sync)
        self.hub.on(self._hub)
        self.connect('close-request', self._close_request)
        self.show_overview()

    def _actions(self):
        def add(name, cb, param=None, accels=()):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new(param) if param else None)
            a.connect('activate', cb)
            self.add_action(a)
            if accels:
                self.app.set_accels_for_action(f'win.{name}', list(accels))
            return a
        add('new-chat', lambda *_: self.new_chat(), accels=['<Control>t'])
        add('new', lambda *_: self.new_conversation(), accels=['<Control>n'])
        add('add-project', lambda *_: self.add_project_dialog(), accels=['<Control><Shift>n'])
        add('overview', lambda *_: self.show_overview(), accels=['<Control>1', '<Alt>Home'])
        add('search', lambda *_: (self.nsv.set_show_content(False), self.sidebar.search.grab_focus()), accels=['<Control>k', '<Control>f'])
        add('panel', lambda *_: self.osv.set_show_sidebar(not self.osv.get_show_sidebar()), accels=['F9'])
        add('attach', lambda *_: self._composer().pick_files(), accels=['<Control>o'])
        add('focus-input', lambda *_: self._composer().focus(), accels=['<Control>l'])
        add('close-session', lambda *_: self.close_current(), accels=['<Control>w'])
        add('rename', lambda *_: self.rename_dialog(), accels=['F2'])
        add('export', lambda *_: self.export_dialog(), accels=['<Control>e'])
        add('compact', lambda *_: self.current and self.current.send('/compact'))
        add('copy-id', lambda *_: self._copy_id())
        add('capabilities', lambda *_: capabilities(self, self.current, self._use_command), accels=['<Control><Shift>k'])
        add('open-folder', lambda *_: self.current and self.app.open_path(self.current.cwd, 'folder'))
        add('open-code', lambda *_: self.current and self.app.open_path(self.current.cwd, 'code'))
        add('open-term', lambda *_: self.open_terminal(self.current.cwd if self.current else None, new=True))
        add('terminal', lambda *_: self.toggle_terminal(), accels=['<Control>j'])
        add('shortcuts', lambda *_: self.shortcuts_dialog(), accels=['<Control>question'])
        add('open-file', lambda *_: self.open_file_dialog(), accels=['<Control>p'])
        add('dictate', lambda *_: self._composer().toggle_mic(), accels=['<Control><Shift>m'])
        add('insights', lambda *_: self.module_page('insights'), accels=['<Control><Shift>s'])
        add('brain', lambda *_: self.module_page('brain'), accels=['<Control><Shift>b'])
        add('github', lambda *_: self.module_page('github'), accels=['<Control><Shift>g'])
        add('next', lambda *_: self._cycle(1), accels=['<Control>Page_Down', '<Control>Tab'])
        add('prev', lambda *_: self._cycle(-1), accels=['<Control>Page_Up', '<Control><Shift>Tab'])
        add('project-new', lambda _a, v: self.new_conversation(v.get_string()), 's')
        add('project-folder', lambda _a, v: self.app.open_path(v.get_string(), 'folder'), 's')
        add('project-code', lambda _a, v: self.app.open_path(v.get_string(), 'code'), 's')
        add('project-term', lambda _a, v: self.open_terminal(v.get_string(), new=True), 's')
        add('project-remove', lambda _a, v: self._remove_project(v.get_string()), 's')

    def open_file(self, path):
        """Ouvre un fichier (ou un dossier) dans le lecteur à côté du chat."""
        if not path:
            return
        try:
            from .viewer import FilePane, CSS as VCSS
        except Exception as e:
            print('lecteur indisponible :', e)
            self.app.open_path(path, 'code' if os.path.isfile(path) else 'folder')
            return
        if self.files is None:
            self.app.add_css(VCSS)
            try:
                self.files = FilePane(on_close=self.close_files, toast=self.toast, open_external=self.app.open_path)
            except Exception as e:
                print('lecteur indisponible :', e)
                self.app.open_path(path, 'code' if os.path.isfile(path) else 'folder')
                return
            self.files.set_size_request(360, -1)
            self.paned.set_end_child(self.files)
            self.paned.set_resize_end_child(True)
            self.paned.set_shrink_end_child(False)
        if not self.files.get_visible() or self.paned.get_position() <= 0:
            self.files.set_visible(True)
            w = self.paned.get_width() or 1000
            self.paned.set_position(int(w * 0.52))
        try:
            self.files.open(path)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.toast(f'Impossible d’afficher ce fichier : {e}')

    def switch_account(self, aid):
        if aid == (self.hub.cfg.get('account') or 'default'):
            return
        self.hub.set_account(aid)
        a = accounts.by_id(self.hub.cfg, aid)
        if not accounts.logged_in(self.hub.cfg, aid):
            self.toast(f'« {a["name"]} » n’est pas encore connecté : connexion dans le terminal')
            self.login_account(aid)
        else:
            self.toast(f'Compte actif : {a["name"]} (les nouvelles conversations l’utilisent)')

    def login_account(self, aid):
        """Connexion d'un compte : Claude Code tourne dans le terminal intégré, avec le dossier de ce compte."""
        a = accounts.by_id(self.hub.cfg, aid)
        env = accounts.env_for(self.hub.cfg, aid, {})
        from .backend import CLAUDE_BIN
        t = self._term_pane()
        if t is None:
            self.toast('Terminal intégré indisponible : lance « CLAUDE_CONFIG_DIR=' + accounts.dir_of(self.hub.cfg, aid) + ' claude »')
            return
        self.open_terminal(os.path.expanduser('~'))
        t.open(os.path.expanduser('~'), f'Connexion · {a["name"]}', new=True, command=[CLAUDE_BIN, '/login'], env_extra=env)
        self.toast('Suis les étapes dans le terminal, puis ferme-le (Ctrl+Maj+W)')

    def add_account_dialog(self):
        d = Adw.AlertDialog(heading='Ajouter un compte Claude',
                            body='Chaque compte a sa propre connexion, son historique et ses limites. '
                                 'Tu peux partager tes réglages (CLAUDE.md, skills, plugins…) avec lui.')
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        e = Gtk.Entry(placeholder_text='Nom (ex. Travail, Perso…)', activates_default=True)
        box.append(e)
        share = Gtk.CheckButton(label='Partager mes réglages et mes skills avec ce compte', active=True)
        box.append(share)
        d.set_extra_child(box)
        d.add_response('cancel', 'Annuler')
        d.add_response('ok', 'Ajouter et se connecter')
        d.set_response_appearance('ok', Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response('ok')

        def resp(_d, r):
            if r != 'ok' or not e.get_text().strip():
                return
            acc = accounts.create(self.hub.cfg, e.get_text(), share.get_active())
            self.hub.save()
            self.hub.set_account(acc['id'])
            self.login_account(acc['id'])
        d.connect('response', resp)
        d.present(self)

    def open_file_dialog(self):
        fd = Gtk.FileDialog(title='Ouvrir un fichier à côté du chat')
        if self.current:
            fd.set_initial_folder(Gio.File.new_for_path(self.current.cwd))

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            self.open_file(f.get_path())
        fd.open(self, None, done)

    def module_page(self, name):
        """Pages Statistiques, Claude (personnalité, mémoire, skills) et GitHub."""
        try:
            if name == 'insights':
                from .insights import insights_page, CSS
                self.app.add_css(CSS)
                from .charts import CSS as CCSS
                self.app.add_css(CCSS)
                insights_page(self, self.hub, on_open=lambda cwd, sid: self.resume(self._ensure_project(cwd, quiet=True), sid))
            elif name == 'brain':
                from . import brain
                from .brain import brain_page, CSS
                brain.CLAUDE_DIR = accounts.claude_home()
                self.app.add_css(CSS)
                brain_page(self, self.hub, cwd=self.current.cwd if self.current and not is_chat(self.current.cwd) else None,
                           on_use=self._use_command)
            elif name == 'github':
                from . import github
                github.github_page(self, self.hub.cfg, self.hub.save, lambda: [p['path'] for p in self.hub.cfg['projects']],
                                   self.start_github_chat)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.toast(f'Page indisponible : {e}')

    def start_github_chat(self, prompt=None, show=True):
        """Le « Chat GitHub » : une conversation dédiée à ton GitHub, dans ~/Claude/GitHub."""
        from . import github
        d = github.ensure_github_chat_dir()
        if not any(p['path'] == d for p in self.hub.cfg['projects']):
            self.hub.cfg['projects'].append({'path': d, 'name': 'GitHub'})
            self.hub.save()
            self.hub.emit('global')
        live = [x for x in self.hub.sessions.values() if x.cwd == d]
        s = next((x for x in live if not x.busy), None) if prompt else (live[0] if live else None)
        if s is None:
            s = self.hub.new_session(d)
        if prompt:
            s.send(prompt)
        if show:
            self.open_session(s)
        return s

    def _github_sync(self):
        """Synchronisation GitHub automatique (si activée dans la page GitHub)."""
        try:
            from . import github
            if github.due_for_sync(self.hub.cfg):
                github.mark_synced(self.hub.cfg)
                self.hub.save()
                self.start_github_chat(github.SYNC_PROMPT, show=False)
                self.toast('Synchronisation GitHub lancée en arrière-plan')
        except Exception:
            import traceback
            traceback.print_exc()
        return True

    def _term_pane(self):
        if self.terms is None:
            try:
                from .terminal import TerminalPane, CSS as TCSS, available
            except Exception as e:
                self.toast(f'Terminal intégré indisponible : {e}')
                return None
            if not available():
                return None
            self.app.add_css(TCSS)
            self.terms = TerminalPane(env=self.hub.env, on_close=self.hide_terminal, toast=self.toast)
            self.terms.set_size_request(-1, 140)
            self.vpaned.set_end_child(self.terms)
            self.vpaned.set_resize_end_child(False)
            self.vpaned.set_shrink_end_child(False)
        return self.terms

    def open_terminal(self, cwd=None, new=False):
        """Terminal dans le dossier du projet, sous le chat."""
        t = self._term_pane()
        if t is None:
            if cwd:
                self.app.open_path(cwd, 'terminal')
            return
        if not cwd:
            cwd = self.current.cwd if self.current else os.path.expanduser('~')
        name = self.hub.project_name(cwd) if not is_chat(cwd) else 'chat'
        if not t.get_visible() or self.vpaned.get_position() >= self.vpaned.get_height() - 20:
            t.set_visible(True)
            h = self.vpaned.get_height() or 800
            self.vpaned.set_position(int(h * 0.62))
        t.open(cwd, name, new=new)

    def toggle_terminal(self):
        t = self.terms
        if t is not None and t.get_visible() and t.count():
            self.hide_terminal()
        else:
            self.open_terminal(self.current.cwd if self.current else None)

    def hide_terminal(self):
        if self.terms is not None:
            self.terms.set_visible(False)
            self._composer().focus()

    def close_files(self):
        if self.files is not None:
            self.files.set_visible(False)

    def _composer(self):
        return self.chat.composer if self.current else self.overview.composer

    def _copy_id(self):
        if self.current and self.current.claude_id:
            copy_text(self.current.claude_id)
            self.toast('Identifiant copié')

    def _use_command(self, text):
        c = self._composer()
        c.set_text(text)
        c.focus()
        c.buf.place_cursor(c.buf.get_end_iter())

    def _cycle(self, d):
        ss = sorted([s for s in self.hub.sessions.values() if s.events or s.proc], key=lambda s: s.created)
        if not ss:
            return
        i = ss.index(self.current) if self.current in ss else -1
        self.open_session(ss[(i + d) % len(ss)])

    def toast(self, text):
        t = Adw.Toast.new(text)
        t.set_timeout(3)
        self.toasts.add_toast(t)

    # -- navigation
    def show_overview(self):
        self._drop_empty()
        self.current = None
        self.stack.set_visible_child_name('overview')
        self.panel.show(None)
        self.sidebar.rebuild()
        self.overview.refresh()
        self._update_header()
        self.nsv.set_show_content(True)
        GLib.idle_add(self.overview.composer.focus)

    def open_session(self, s):
        if self.current is not s:
            self._drop_empty()
        self.current = s
        self.chat.show(s)
        self.stack.set_visible_child_name('chat')
        self.panel.show(s)
        self.sidebar.reveal(s)
        self._update_header()
        self.nsv.set_show_content(True)
        self.present()

    def _drop_empty(self):
        """Une conversation jamais utilisée disparaît quand on la quitte (et le dossier vide d'un chat aussi)."""
        s = self.current
        if s and not s.events and not s.proc and s.id in self.hub.sessions:
            self.hub.sessions.pop(s.id, None)
            if is_chat(s.cwd):
                try:
                    os.rmdir(s.cwd)
                except OSError:
                    pass
            self.hub.emit('removed', s)

    def new_chat(self):
        self.open_session(self.hub.new_session(self.hub.new_chat_dir()))

    def new_conversation(self, path=None):
        if not path:
            path = self.current.cwd if self.current else self.hub.cfg.get('lastProject')
            if not path and self.hub.cfg['projects']:
                path = self.hub.cfg['projects'][0]['path']
        if not path or path == '__chat__' or is_chat(path):
            self.new_chat()
            return
        s = self.hub.new_session(path)
        self.hub.cfg['lastProject'] = path
        self.open_session(s)

    def resume(self, path, sid):
        self.open_session(self.hub.new_session(path, resume=sid))

    def close_current(self):
        s = self.current
        if not s:
            return
        if s.busy:
            d = Adw.AlertDialog(heading='Fermer cette conversation ?',
                                body='Claude est en train de travailler : fermer arrête la tâche en cours. La conversation reste dans l’historique.')
            d.add_response('cancel', 'Annuler')
            d.add_response('close', 'Arrêter et fermer')
            d.set_response_appearance('close', Adw.ResponseAppearance.DESTRUCTIVE)
            d.connect('response', lambda _d, r: r == 'close' and self._do_close(s))
            d.present(self)
        else:
            self._do_close(s)

    def _do_close(self, s):
        self.hub.close_session(s)
        if is_chat(s.cwd):
            self.hub.load_chats()
        if self.current is s:
            self.current = None
            self.show_overview()

    def _remove_project(self, path):
        self.hub.remove_project(path)
        self.toast('Projet retiré de la liste (aucun fichier supprimé)')

    def _open_waiting(self):
        s = next((s for s in self.hub.sessions.values() if s.status == 'waiting' and s is not self.current), None)
        if s:
            self.open_session(s)

    def _update_header(self):
        s = self.current
        if s:
            self.title.set_title(s.title)
            info = self.hub.model_info(s.model or 'default') or {}
            model = info.get('displayName') or s.model or ''
            if (s.model or 'default') == 'default':
                model = default_model_name(info)
            wd = s.workdir if s.workdir and s.workdir != s.cwd else None
            where = f'{self.hub.project_name(s.cwd)} → {tilde(wd)}' if wd else tilde(s.cwd)
            acc = '' if s.account == 'default' else f'{accounts.by_id(self.hub.cfg, s.account)["name"]}  ·  '
            self.title.set_subtitle(f'{acc}{where}  ·  {model}  ·  {STATUS[s.status]}')
            self.conv_menu.set_visible(True)
        else:
            self.title.set_title('Vue d’ensemble')
            n = self.hub.busy_count()
            self.title.set_subtitle(f'{n} tâche{"s" if n > 1 else ""} en cours' if n else '')
            self.conv_menu.set_visible(False)
        others = [x for x in self.hub.sessions.values() if x.status == 'waiting' and x is not s]
        if others and s:
            n = len(others)
            self.banner.set_title(f'{n} autre{"s" if n > 1 else ""} conversation{"s" if n > 1 else ""} attend{"ent" if n > 1 else ""} ta réponse')
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)

    # -- dialogues
    def rename_dialog(self):
        s = self.current
        if not s:
            return
        d = Adw.AlertDialog(heading='Renommer la conversation')
        e = Gtk.Entry(text=s.title, activates_default=True)
        d.set_extra_child(e)
        d.add_response('cancel', 'Annuler')
        d.add_response('ok', 'Renommer')
        d.set_response_appearance('ok', Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response('ok')

        def resp(_d, r):
            if r == 'ok':
                self.hub.rename(s, e.get_text().strip())
                if is_chat(s.cwd):
                    self.hub.load_chats()
                self.sidebar.rebuild()
                self._update_header()
        d.connect('response', resp)
        d.present(self)

    def export_dialog(self):
        s = self.current
        if not s:
            return
        fd = Gtk.FileDialog(title='Exporter la conversation')
        safe = ''.join(c if c.isalnum() or c in ' -_' else '_' for c in s.title)[:60].strip() or 'conversation'
        fd.set_initial_name(f'{safe}.md')

        def done(dlg, res):
            try:
                f = dlg.save_finish(res)
            except GLib.Error:
                return
            lines = [f'# {s.title}', '', f'_{self.hub.project_name(s.cwd)} — exporté le {time.strftime("%d/%m/%Y %H:%M")}_', '']
            for e in s.events:
                if e['k'] == 'user':
                    lines += ['## Moi', '', e.get('text', ''), '']
                    for a in e.get('attachments') or []:
                        lines.append(f'- pièce jointe : {a.get("path") or a.get("name")}')
                elif e['k'] == 'text' and e.get('text', '').strip():
                    lines += ['## Claude', '', e['text'], '']
                elif e['k'] == 'tool':
                    lines.append(f'> {e.get("label", "")}')
            with open(f.get_path(), 'w') as fh:
                fh.write('\n'.join(lines))
            self.toast('Conversation exportée')
        fd.save(self, None, done)

    def add_project_dialog(self):
        dlg = Adw.Dialog(title='Ajouter un projet', content_width=520, content_height=560)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        g1 = Adw.PreferencesGroup(title='Choisir un dossier', description='Un projet est un dossier de ton PC sur lequel Claude va travailler.')
        pick = Adw.ActionRow(title='Parcourir…', subtitle='Ouvre le sélecteur de dossiers')
        pick.add_prefix(icon('folder-open-symbolic'))
        pick.add_suffix(icon('go-next-symbolic', 'dim-label'))
        pick.set_activatable(True)

        def choose(_r):
            fd = Gtk.FileDialog(title='Choisir le dossier du projet')

            def done(d, res):
                try:
                    f = d.select_folder_finish(res)
                except GLib.Error:
                    return
                self._add_project(f.get_path())
                dlg.close()
            fd.select_folder(self, None, done)
        pick.connect('activated', choose)
        g1.add(pick)
        page.add(g1)
        g2 = Adw.PreferencesGroup(title='Dossiers où tu as déjà utilisé Claude Code')
        spinner_row = Adw.ActionRow(title='Recherche…')
        g2.add(spinner_row)
        page.add(g2)
        tv.set_content(page)
        dlg.set_child(tv)

        def found(items):
            g2.remove(spinner_row)
            items = [it for it in items if not is_chat(it['path'])]
            if not items:
                g2.add(Adw.ActionRow(title='Rien de nouveau trouvé'))
            for it in items[:30]:
                r = Adw.ActionRow(title=GLib.markup_escape_text(it['name']), subtitle=GLib.markup_escape_text(tilde(it['path'])))
                r.add_prefix(icon('folder-symbolic', 'dim-label'))
                r.add_suffix(lbl(f"{it['count']} conv.", 'caption', 'dim-label'))
                r.set_activatable(True)
                r.connect('activated', lambda _r, p=it['path']: (self._add_project(p), dlg.close()))
                g2.add(r)
        self.hub.discover(found)
        dlg.present(self)

    def _ensure_project(self, path, quiet=False):
        """Ajoute le dossier à la barre latérale s'il n'y est pas (projet ouvert depuis la carte ou détecté)."""
        if is_chat(path) or any(p['path'] == path for p in self.hub.cfg['projects']):
            return path
        try:
            path = self.hub.add_project(path)
        except ValueError:
            return path
        if not quiet:
            self.toast(f'« {os.path.basename(path)} » ajouté à tes projets')
        return path

    def _journal(self, s):
        """Fin d'une tâche qui a modifié des fichiers d'un projet : une entrée dans son journal."""
        if is_chat(s.cwd) or not os.path.isdir(s.cwd):
            return
        files, summary, prompt = [], '', ''
        for e in reversed(s.events):
            if e['k'] == 'user':
                prompt = e.get('text', '')
                break
            if e['k'] == 'tool' and e.get('diff') and e['diff'].get('path'):
                if e['diff']['path'] not in files:
                    files.insert(0, e['diff']['path'])
            elif e['k'] == 'text' and not summary and e.get('text', '').strip():
                summary = re.sub(r'[#*`>|]', '', e['text']).strip()
        if files:
            projmap.journal_append(s.cwd, s.title, prompt, files, summary, s.claude_id)

    def _add_project(self, path):
        try:
            p = self.hub.add_project(path)
        except ValueError as e:
            self.toast(str(e))
            return
        self.sidebar.expanded.add(p)
        self.sidebar.save_expanded()
        self.hub.load_history(p)
        self.toast(f'Projet « {os.path.basename(p)} » ajouté')

    def shortcuts_dialog(self):
        dlg = Adw.Dialog(title='Raccourcis clavier', content_width=480, content_height=600)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        for title, items in (
            ('Conversations', [('Ctrl+T', 'Nouveau chat (sans projet)'), ('Ctrl+N', 'Nouvelle conversation dans le projet'),
                               ('Ctrl+W', 'Fermer la conversation'), ('F2', 'Renommer'), ('Ctrl+E', 'Exporter en Markdown'),
                               ('Ctrl+Tab', 'Conversation suivante'), ('Ctrl+1', 'Vue d’ensemble'), ('Ctrl+K', 'Rechercher')]),
            ('Écrire', [('Entrée', 'Envoyer'), ('Maj+Entrée', 'Nouvelle ligne'), ('/', 'Commandes et skills'), ('@', 'Citer un fichier du projet'),
                        ('Maj+Tab', 'Changer le mode d’autorisation'), ('Ctrl+O', 'Joindre des fichiers'),
                        ('Ctrl+V', 'Coller une image ou un fichier'), ('Échap', 'Arrêter Claude')]),
            ('Pages', [('Ctrl+Maj+M', 'Dicter à la voix'), ('Ctrl+J', 'Terminal du projet (sous le chat)'), ('Ctrl+Maj+T', 'Nouvel onglet de terminal'),
                       ('Ctrl+Maj+C / V', 'Copier / coller dans le terminal'), ('Ctrl+P', 'Ouvrir un fichier à côté du chat'), ('Ctrl+Maj+S', 'Statistiques'),
                       ('Ctrl+Maj+B', 'Claude : personnalité, mémoire, skills'), ('Ctrl+Maj+G', 'GitHub')]),
            ('Fenêtre', [('F9', 'Panneau d’activité'), ('Ctrl+Maj+K', 'Serveurs MCP & commandes'), ('Ctrl+Maj+N', 'Ajouter un projet'),
                         ('Ctrl+,', 'Préférences'), ('Ctrl+Q', 'Quitter')]),
        ):
            g = Adw.PreferencesGroup(title=title)
            for k, d in items:
                r = Adw.ActionRow(title=d)
                r.add_suffix(lbl(k, 'dim-label', 'monospace'))
                g.add(r)
            page.add(g)
        tv.set_content(page)
        dlg.set_child(tv)
        dlg.present(self)

    # -- moteur
    def _hub(self, kind, *a):
        s = a[0] if a else None
        cur = self.current
        if kind == 'activity':
            if s is cur:
                self.chat.on_activity()
            self.sidebar.update_activity(s)
            if not cur:
                self.overview.refresh(slow=True)
            return
        if kind == 'workdir':
            self.sidebar.update_activity(s)
            if s is cur:
                self._update_header()
                self.panel.refresh()
            return
        if kind == 'loaded':
            self.chat.on_loaded(s)
            if s is cur:
                self._update_header()
                self.panel.refresh()
            self.sidebar.rebuild()
            return
        if s is not None and s is not cur and kind in ('event', 'delta', 'agent', 'session'):
            self.chat.invalidate(s)
        if kind == 'event':
            if a[1]['k'] == 'result' and a[1].get('ok'):
                self._journal(s)
            if s is cur:
                self.chat.on_event(a[1])
            if a[1]['k'] in ('agent', 'perm', 'result', 'tool'):
                self.panel.refresh()
            if not cur:
                self.overview.refresh()
            if a[1]['k'] == 'user':
                self.sidebar.rebuild()
        elif kind == 'delta':
            if s is cur:
                self.chat.on_delta(a[1])
        elif kind == 'agent':
            if s is cur:
                self.chat.on_agent(a[1])
            self.panel.refresh()
            if not cur:
                self.overview.refresh()
        elif kind == 'session':
            if s is cur:
                self.chat.on_session()
            self.panel.refresh()
            self.sidebar.rebuild()
            self.overview.refresh()
            self._update_header()
            if s.status == 'idle' and is_chat(s.cwd) and s.claude_id and not any(c['id'] == s.claude_id for c in self.hub.chats or []):
                self.hub.load_chats()
        elif kind in ('added', 'removed'):
            self.sidebar.rebuild()
            self.overview.refresh()
            self.panel.refresh()
            self._update_header()
        elif kind in ('history', 'chats'):
            self.sidebar.rebuild()
            self.overview.refresh()
        elif kind == 'global':
            self.sidebar.update_footer()
            self.sidebar.rebuild()
            self.overview.refresh()
        elif kind == 'meta':
            if cur:
                self.chat.composer.set_values(cur.model, cur.mode, cur.effort)
            m, mo, ef = self.overview.composer.values()
            self.overview.composer.set_values(m, mo, ef)
            self._update_header()
            self.panel.refresh()
        elif kind == 'tick':
            if not cur:
                self.overview.refresh()
        elif kind == 'images':
            if s is cur:
                self.panel.refresh()
        elif kind == 'account':
            self.sidebar.update_footer()
            self.sidebar.rebuild()
            self.overview.refresh()
            self._update_header()
        elif kind == 'notify':
            self.app.notify(s, a[1], a[2])

    def on_link(self, uri):
        if uri.startswith(('http://', 'https://', 'mailto:')):
            from .live import open_uri
            open_uri(uri)
            return True
        path = uri.split('#')[0]
        if path.startswith('file://'):
            path = GLib.filename_from_uri(path)[0]
        if not path.startswith('/') and self.current:
            path = os.path.normpath(os.path.join(self.current.cwd, path))
        if os.path.exists(path):
            self.open_file(path)
        else:
            self.toast(f'Introuvable : {path}')
        return True

    def _close_request(self, _w):
        if not self.is_maximized():
            self.hub.cfg['winSize'] = [self.get_width(), self.get_height()]
        self.hub.cfg['winMax'] = self.is_maximized()
        if not self.osv.get_collapsed():
            self.hub.cfg['panel'] = self.osv.get_show_sidebar()
        self.hub.save()
        busy = self.hub.busy_count()
        if busy and self.hub.cfg['runInBackground']:
            self.set_visible(False)
            self.app.background_notice(busy)
            return True
        if busy:
            self.app.request_quit()
            return True
        self.app.really_quit()
        return True


# ================================================================ application

class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None
        self.hub = None
        GLib.set_application_name('Claude Desk')

    def do_startup(self):
        Adw.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(APP_ID)
        css = Gtk.CssProvider()
        css.load_from_path(os.path.join(ROOT, 'style.css'))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # style.css rechargé à chaud : une retouche de style s'affiche sans relancer l'appli
        self._css_mon = Gio.File.new_for_path(os.path.join(ROOT, 'style.css')).monitor_file(Gio.FileMonitorFlags.NONE, None)
        self._css_mon.connect('changed', lambda _m, _f, _o, ev: ev == Gio.FileMonitorEvent.CHANGES_DONE_HINT
                              and css.load_from_path(os.path.join(ROOT, 'style.css')))
        self.hub = Hub()
        ticker()

        def add(name, cb, accels=(), param=None):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new(param) if param else None)
            a.connect('activate', cb)
            self.add_action(a)
            if accels:
                self.set_accels_for_action(f'app.{name}', list(accels))
        add('quit', lambda *_: self.request_quit(), ['<Control>q'])
        add('preferences', lambda *_: self.preferences(), ['<Control>comma'])
        add('about', lambda *_: self.about())
        add('open-session', self._open_session_action, param='s')
        add('show', lambda *_: self.activate())
        GLib.timeout_add_seconds(60, self._idle_check)

    def do_activate(self):
        if not self.win:
            self.win = Window(self)
        self.win.set_visible(True)
        self.win.present()
        hook = os.environ.get('CLAUDE_DESK_TEST')
        if hook and not getattr(self, '_hooked', False):
            self._hooked = True
            exec(compile(open(hook).read(), hook, 'exec'), {'app': self, 'win': self.win, 'hub': self.hub, 'GLib': GLib, 'Gtk': Gtk})

    def add_css(self, text):
        """CSS d'un module chargé à la demande (lecteur, GitHub, statistiques…)."""
        if not text or text in getattr(self, '_css_loaded', set()):
            return
        self._css_loaded = getattr(self, '_css_loaded', set()) | {text}
        css = Gtk.CssProvider()
        try:
            css.load_from_string(text)
        except AttributeError:
            css.load_from_data(text, -1)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def open_path(self, path, how='folder'):
        if how == 'code':
            cmd = ['/snap/bin/code' if os.path.exists('/snap/bin/code') else 'code', path]
        elif how == 'terminal':
            cmd = ['gnome-terminal', f'--working-directory={path}']
        else:
            Gtk.FileLauncher.new(Gio.File.new_for_path(path)).launch(self.win, None, None)
            return
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=self.hub.env())
        except Exception as e:
            self.win.toast(f'Impossible d’ouvrir : {e}')

    def notify(self, s, title, kind):
        if not self.hub.cfg.get('notifications', True):
            return
        if self.win and self.win.is_active() and self.win.current is s:
            return
        n = Gio.Notification.new(f'{self.hub.project_name(s.cwd)} — {title}')
        n.set_body(s.title)
        if kind == 'attention':
            n.set_priority(Gio.NotificationPriority.HIGH)
        n.set_default_action(f"app.open-session('{s.id}')")
        self.send_notification(f'session-{s.id}', n)

    def background_notice(self, busy):
        n = Gio.Notification.new('Claude Desk continue en arrière-plan')
        n.set_body(f'{busy} tâche{"s" if busy > 1 else ""} en cours. Tu seras prévenu quand ce sera fini.')
        n.set_default_action('app.show')
        self.send_notification('background', n)

    def _open_session_action(self, _a, v):
        self.activate()
        s = self.hub.sessions.get(v.get_string())
        if s:
            self.win.open_session(s)

    def _idle_check(self):
        if self.win and not self.win.get_visible() and not self.hub.any_proc():
            self.really_quit()
        return True

    def request_quit(self):
        busy = self.hub.busy_count()
        if not busy or not self.win:
            self.really_quit()
            return
        self.win.set_visible(True)
        self.win.present()
        d = Adw.AlertDialog(heading='Quitter Claude Desk ?',
                            body=f'{busy} tâche{"s" if busy > 1 else ""} en cours ser{"ont" if busy > 1 else "a"} arrêtée{"s" if busy > 1 else ""}. Les conversations restent dans l’historique.')
        d.add_response('cancel', 'Annuler')
        d.add_response('quit', 'Quitter')
        d.set_response_appearance('quit', Adw.ResponseAppearance.DESTRUCTIVE)
        d.connect('response', lambda _d, r: r == 'quit' and self.really_quit())
        d.present(self.win)

    def really_quit(self):
        if self.win and self.win.terms is not None:
            self.win.terms.shutdown()
        self.hub.shutdown()
        self.hub.save()
        self.quit()

    def preferences(self, show=None):
        hub = self.hub
        dlg = Adw.PreferencesDialog(title='Préférences')
        page = Adw.PreferencesPage(title='Général', icon_name='preferences-system-symbolic')
        g = Adw.PreferencesGroup(title='Nouvelles conversations')
        models = hub.models()
        vals = [('' if x['value'] == 'default' else x['value']) for x in models]
        m = Adw.ComboRow(title='Modèle par défaut', model=Gtk.StringList.new(['Par défaut (recommandé)' if x['value'] == 'default' else (x.get('displayName') or x['value']) for x in models]))
        m.set_selected(vals.index(hub.cfg['defaultModel']) if hub.cfg['defaultModel'] in vals else 0)
        m.connect('notify::selected', lambda r, _p: hub.set_cfg('defaultModel', vals[r.get_selected()]))
        g.add(m)
        ef = Adw.ComboRow(title='Réflexion par défaut', model=Gtk.StringList.new([x[1] for x in EFFORTS]))
        ekeys = [x[0] for x in EFFORTS]
        ef.set_selected(ekeys.index(hub.cfg.get('defaultEffort', '')) if hub.cfg.get('defaultEffort', '') in ekeys else 0)
        ef.connect('notify::selected', lambda r, _p: hub.set_cfg('defaultEffort', EFFORTS[r.get_selected()][0]))
        g.add(ef)
        md = Adw.ComboRow(title='Autorisations par défaut', model=Gtk.StringList.new([x[1] for x in MODES]))
        mkeys = [x[0] for x in MODES]
        md.set_selected(mkeys.index(hub.cfg['defaultMode']) if hub.cfg['defaultMode'] in mkeys else 0)
        md.set_subtitle(MODES[md.get_selected()][2])

        def mode_changed(r, _p):
            hub.set_cfg('defaultMode', MODES[r.get_selected()][0])
            r.set_subtitle(MODES[r.get_selected()][2])
        md.connect('notify::selected', mode_changed)
        g.add(md)
        page.add(g)
        g = Adw.PreferencesGroup(title='Fonctionnement')
        for key, title, sub in (
            ('runInBackground', 'Continuer en arrière-plan', 'Fermer la fenêtre ne stoppe pas les tâches en cours'),
            ('keepAwake', 'Continuer capot fermé', 'Empêche la mise en veille pendant que Claude travaille (branche le chargeur)'),
            ('notifications', 'Notifications', 'Prévenir quand une tâche se termine ou que Claude a besoin de toi'),
        ):
            r = Adw.SwitchRow(title=title, subtitle=sub)
            r.set_active(bool(hub.cfg.get(key)))
            r.connect('notify::active', lambda r, _p, key=key: hub.set_cfg(key, r.get_active()))
            g.add(r)
        r = Adw.ActionRow(title='Dossier des chats', subtitle=GLib.markup_escape_text(tilde(CHATS_DIR)))
        b = Gtk.Button(icon_name='folder-open-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Ouvrir')
        b.add_css_class('flat')
        b.connect('clicked', lambda _b: (os.makedirs(CHATS_DIR, exist_ok=True), self.open_path(CHATS_DIR)))
        r.add_suffix(b)
        g.add(r)
        page.add(g)
        g = Adw.PreferencesGroup(title='Projets', description='Retirer un projet ne supprime aucun fichier.')
        for p in hub.cfg['projects']:
            r = Adw.ActionRow(title=GLib.markup_escape_text(p['name']), subtitle=GLib.markup_escape_text(tilde(p['path'])))
            b = Gtk.Button(icon_name='edit-delete-symbolic', tooltip_text='Retirer de la liste', valign=Gtk.Align.CENTER)
            b.add_css_class('flat')

            def rm(_b, p=p, r=r, g=g):
                hub.remove_project(p['path'])
                g.remove(r)
            b.connect('clicked', rm)
            r.add_suffix(b)
            g.add(r)
        page.add(g)
        acc = hub.meta.get('account') or {}
        if acc:
            g = Adw.PreferencesGroup(title='Compte Claude')
            g.add(Adw.ActionRow(title=GLib.markup_escape_text(acc.get('subscriptionType') or 'Claude'),
                                subtitle=GLib.markup_escape_text(acc.get('email') or '')))
            page.add(g)
        dlg.add(page)
        acc_page = self._accounts_page(dlg)
        dlg.add(acc_page)
        if show == 'accounts':
            dlg.set_visible_page(acc_page)
        dlg.present(self.win)

    def _accounts_page(self, dlg):
        """Préférences › Comptes : plusieurs comptes Claude, chacun avec sa connexion et son historique."""
        hub = self.hub
        page = Adw.PreferencesPage(title='Comptes', icon_name='system-users-symbolic')
        g = Adw.PreferencesGroup(title='Comptes Claude',
                                 description='Le compte actif sert aux nouvelles conversations ; chaque conversation garde le sien. '
                                             'Chaque compte a sa connexion, son historique et ses limites d’usage.')
        cur = hub.cfg.get('account') or 'default'

        def rebuild():
            dlg.close()
            GLib.idle_add(lambda: (self.preferences('accounts'), False)[1])

        for a in accounts.all_accounts(hub.cfg):
            email = hub.cfg.get('defaultEmail') if a['id'] == 'default' else a.get('email')
            ok = accounts.logged_in(hub.cfg, a['id'])
            sub = (email or ('Connecté' if ok else 'Pas encore connecté')) + '\n' + tilde(accounts.dir_of(hub.cfg, a['id']))
            r = Adw.ActionRow(title=GLib.markup_escape_text(a['name'] + ('  (actif)' if a['id'] == cur else '')),
                              subtitle=GLib.markup_escape_text(sub))
            r.add_prefix(icon('object-select-symbolic' if a['id'] == cur else 'avatar-default-symbolic',
                              'accent' if a['id'] == cur else 'dim-label'))
            if a['id'] != cur:
                b = Gtk.Button(label='Utiliser', valign=Gtk.Align.CENTER)
                b.connect('clicked', lambda _b, aid=a['id']: (self.win.switch_account(aid), rebuild()))
                r.add_suffix(b)
            lb = Gtk.Button(label='Se reconnecter' if ok else 'Se connecter', valign=Gtk.Align.CENTER)
            if not ok:
                lb.add_css_class('suggested-action')
            else:
                lb.add_css_class('flat')
            lb.connect('clicked', lambda _b, aid=a['id']: (dlg.close(), self.win.login_account(aid)))
            r.add_suffix(lb)
            if a['id'] != 'default':
                rm = Gtk.Button(icon_name='user-trash-symbolic', valign=Gtk.Align.CENTER,
                                tooltip_text='Retirer de la liste (le dossier du compte est conservé)')
                rm.add_css_class('flat')

                def remove(_b, aid=a['id']):
                    if (hub.cfg.get('account') or 'default') == aid:
                        hub.set_account('default')
                    accounts.remove(hub.cfg, aid)
                    hub.save()
                    hub.emit('account')
                    rebuild()
                rm.connect('clicked', remove)
                r.add_suffix(rm)
            g.add(r)
        page.add(g)
        g2 = Adw.PreferencesGroup()
        add = Adw.ButtonRow(title='Ajouter un compte…') if hasattr(Adw, 'ButtonRow') else None
        if add is None:
            add = Adw.ActionRow(title='Ajouter un compte…', activatable=True)
            add.add_prefix(icon('list-add-symbolic', 'accent'))
            add.connect('activated', lambda _r: (dlg.close(), self.win.add_account_dialog()))
        else:
            add.connect('activated', lambda _r: (dlg.close(), self.win.add_account_dialog()))
        g2.add(add)
        page.add(g2)
        return page

    def about(self):
        d = Adw.AboutDialog(application_name='Claude Desk', application_icon=APP_ID, version='3.0',
                            developer_name='Fait sur mesure avec Claude Code',
                            comments='Une interface native et légère pour Claude Code : chats, projets, agents en parallèle.')
        d.present(self.win)


def main():
    app = App()
    return app.run(sys.argv)
