"""Terminaux intégrés (VTE, le moteur de GNOME Terminal) : un panneau sous le chat, un onglet par projet."""
import os

import gi

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

try:
    gi.require_version('Vte', '3.91')
    from gi.repository import Vte
except Exception:   # paquet gir1.2-vte-3.91 absent
    Vte = None

# couleurs « Lagon » (celles de la carte du bureau)
BG, FG = '#041d2b', '#e6f1f6'
PALETTE = ['#0b2a3a', '#e5534b', '#81C995', '#FBC02D', '#1f9cc4', '#c792ea', '#4fc1c1', '#c9d6dd',
           '#3d5a6a', '#ff7b72', '#a5e0b5', '#ffd866', '#58c4e6', '#dbb3f5', '#7fe0e0', '#ffffff']

CSS = """
.term-pane { background: #041d2b; }
.term-pane tabbar .box { background: transparent; }
.term-head { padding: 0 4px; background: alpha(currentColor, 0.04); }
.term-head button { min-height: 26px; min-width: 26px; }
.term-empty { padding: 30px; }
"""


def _rgba(h):
    c = Gdk.RGBA()
    c.parse(h)
    return c


def available():
    return Vte is not None


class TerminalPane(Gtk.Box):
    """Panneau de terminaux à onglets. open(cwd, title) ouvre (ou réutilise) un terminal dans ce dossier."""

    def __init__(self, env=None, on_close=None, toast=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class('term-pane')
        self.env = env or (lambda: dict(os.environ))
        self.on_close = on_close
        self.toast = toast or (lambda _t: None)
        self.view = Adw.TabView()
        self.view.connect('close-page', self._closing)
        self.view.connect('notify::selected-page', lambda *_: self._focus())
        bar = Adw.TabBar(view=self.view, autohide=False, expand_tabs=False)
        head = Gtk.Box(spacing=2)
        head.add_css_class('term-head')
        bar.set_hexpand(True)
        head.append(bar)
        add = Gtk.Button(icon_name='tab-new-symbolic', tooltip_text='Nouveau terminal (Ctrl+Maj+T)', valign=Gtk.Align.CENTER)
        add.add_css_class('flat')
        add.connect('clicked', lambda _b: self.open(self._cwd(), new=True))
        head.append(add)
        close = Gtk.Button(icon_name='go-down-symbolic', tooltip_text='Masquer les terminaux (Ctrl+J)', valign=Gtk.Align.CENTER)
        close.add_css_class('flat')
        close.connect('clicked', lambda _b: self.on_close and self.on_close())
        head.append(close)
        self.append(head)
        self.view.set_vexpand(True)
        self.append(self.view)
        self.default_cwd = os.path.expanduser('~')

    # -- onglets
    def _cwd(self):
        p = self.view.get_selected_page()
        return getattr(p, 'cwd', None) if p else self.default_cwd

    def _focus(self):
        p = self.view.get_selected_page()
        if p:
            GLib.idle_add(lambda: (p.get_child().grab_focus(), False)[1])

    def count(self):
        return self.view.get_n_pages()

    def open(self, cwd=None, title=None, new=False, command=None, env_extra=None):
        cwd = cwd if cwd and os.path.isdir(cwd) else self.default_cwd
        if not new and not command:
            for i in range(self.view.get_n_pages()):
                p = self.view.get_nth_page(i)
                if getattr(p, 'cwd', None) == cwd:
                    self.view.set_selected_page(p)
                    return p
        if Vte is None:
            self.toast('Terminal intégré indisponible (paquet gir1.2-vte-3.91 manquant)')
            return None
        term = Vte.Terminal()
        term.set_font(Pango.FontDescription.from_string('Monospace 11'))
        term.set_colors(_rgba(FG), _rgba(BG), [_rgba(c) for c in PALETTE])
        term.set_cursor_blink_mode(Vte.CursorBlinkMode.ON)
        term.set_scrollback_lines(10000)
        term.set_mouse_autohide(True)
        term.set_bold_is_bright(True)
        term.set_vexpand(True)
        term.set_hexpand(True)
        sw = Gtk.ScrolledWindow(child=term, hscrollbar_policy=Gtk.PolicyType.NEVER)
        page = self.view.append(sw)
        page.cwd = cwd
        page.term = term
        base = title or os.path.basename(cwd.rstrip('/')) or '~'
        page.set_title(base)
        page.set_tooltip(cwd)
        page.set_icon(Gio_icon('utilities-terminal-symbolic'))
        term.connect('child-exited', lambda *_: self.view.close_page(page) if page in self._pages() else None)
        for sig in ('window-title-changed', 'notify::window-title'):
            try:
                term.connect(sig, lambda t, *_a: self._retitle(page, base, t, None))
                break
            except TypeError:
                continue
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed', self._keys, term)
        term.add_controller(keys)
        env = self.env()
        env.update(env_extra or {})
        env['TERM'] = 'xterm-256color'
        env['COLORTERM'] = 'truecolor'
        envv = [f'{k}={v}' for k, v in env.items()]
        shell = env.get('SHELL') or '/bin/bash'
        argv = command if command else [shell]
        term.spawn_async(Vte.PtyFlags.DEFAULT, cwd, argv, envv, GLib.SpawnFlags.SEARCH_PATH,
                         None, None, -1, None, self._spawned, page)
        self.view.set_selected_page(page)
        return page

    def _pages(self):
        return [self.view.get_nth_page(i) for i in range(self.view.get_n_pages())]

    @staticmethod
    def _short(t, base):
        t = (t or '').strip()
        return (t if len(t) <= 28 else '…' + t[-27:]) or base

    def _retitle(self, page, base, term, _name):
        try:
            t = term.get_window_title()
        except Exception:
            t = None
        page.set_title(self._short(t, base))

    def _spawned(self, term, pid, error, page):
        if error is not None or pid == -1:
            self.toast(f'Impossible de lancer le terminal : {error.message if error else "erreur"}')
        else:
            page.pid = pid

    def _keys(self, _c, keyval, _code, state, term):
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if ctrl and shift and keyval in (Gdk.KEY_C, Gdk.KEY_c):
            term.copy_clipboard_format(Vte.Format.TEXT)
            return True
        if ctrl and shift and keyval in (Gdk.KEY_V, Gdk.KEY_v):
            term.paste_clipboard()
            return True
        if ctrl and shift and keyval in (Gdk.KEY_T, Gdk.KEY_t):
            self.open(self._cwd(), new=True)
            return True
        if ctrl and shift and keyval in (Gdk.KEY_W, Gdk.KEY_w):
            p = self.view.get_selected_page()
            if p:
                self.view.close_page(p)
            return True
        if ctrl and keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            term.set_font_scale(min(3, term.get_font_scale() + 0.1))
            return True
        if ctrl and keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            term.set_font_scale(max(0.5, term.get_font_scale() - 0.1))
            return True
        return False

    def _closing(self, view, page):
        pid = getattr(page, 'pid', None)
        if pid:
            try:
                os.kill(pid, 1)   # SIGHUP, comme à la fermeture d'un onglet de terminal
            except OSError:
                pass
        view.close_page_finish(page, True)
        if view.get_n_pages() == 0 and self.on_close:
            GLib.idle_add(lambda: (self.on_close(), False)[1])
        return Gdk.EVENT_STOP

    def shutdown(self):
        for p in self._pages():
            pid = getattr(p, 'pid', None)
            if pid:
                try:
                    os.kill(pid, 1)
                except OSError:
                    pass


def Gio_icon(name):
    from gi.repository import Gio
    return Gio.ThemedIcon.new(name)
