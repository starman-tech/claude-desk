"""Comptes Claude multiples.

Claude Code range tout (identifiants, historique, réglages) dans un dossier de configuration : ~/.claude par
défaut, ou celui de la variable CLAUDE_CONFIG_DIR. Un compte de Claude Desk = un dossier de configuration.
Le compte principal utilise ~/.claude ; les autres vivent dans ~/.config/claude-desk/accounts/<id>/ et peuvent
partager les réglages du principal (CLAUDE.md, settings.json, skills, agents, commandes, plugins) par liens."""
import json
import os
import re

HOME = os.path.expanduser('~')
DEFAULT_DIR = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(HOME, '.claude')
SHARED = ('CLAUDE.md', 'settings.json', 'skills', 'agents', 'commands', 'plugins', 'output-styles')

_ACTIVE = {'dir': DEFAULT_DIR}


def claude_home(account_dir=None):
    """Dossier de configuration de Claude Code pour un compte (par défaut : le compte actif)."""
    return account_dir or _ACTIVE['dir']


def projects_dir(account_dir=None):
    return os.path.join(claude_home(account_dir), 'projects')


def set_active(account_dir):
    _ACTIVE['dir'] = account_dir or DEFAULT_DIR


def default_account():
    return {'id': 'default', 'name': 'Compte principal', 'dir': None}


def all_accounts(cfg):
    acc = cfg.get('accounts') or []
    if not any(a.get('id') == 'default' for a in acc):
        acc = [default_account()] + acc
    return acc


def by_id(cfg, aid):
    return next((a for a in all_accounts(cfg) if a['id'] == aid), default_account())


def dir_of(cfg, aid):
    a = by_id(cfg, aid)
    return a.get('dir') or DEFAULT_DIR


def env_for(cfg, aid, env):
    """Environnement d'un processus claude pour ce compte."""
    d = by_id(cfg, aid).get('dir')
    if d:
        env['CLAUDE_CONFIG_DIR'] = d
    elif os.environ.get('CLAUDE_CONFIG_DIR'):
        env['CLAUDE_CONFIG_DIR'] = os.environ['CLAUDE_CONFIG_DIR']
    else:
        env.pop('CLAUDE_CONFIG_DIR', None)
    return env


def logged_in(cfg, aid):
    """Vrai si ce compte a des identifiants enregistrés (Linux : .credentials.json dans son dossier)."""
    d = dir_of(cfg, aid)
    if os.path.exists(os.path.join(d, '.credentials.json')):
        return True
    try:   # connexion par clé d'API ou ancienne installation : le fichier de config garde le compte
        with open(os.path.join(d, '.claude.json') if by_id(cfg, aid).get('dir') else os.path.join(HOME, '.claude.json')) as f:
            data = json.load(f)
        return bool(data.get('oauthAccount') or data.get('primaryApiKey'))
    except (OSError, ValueError):
        return False


def create(cfg, name, share=True, base_dir=None):
    """Nouveau compte : son dossier, avec les réglages du compte principal partagés si demandé."""
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'compte'
    ids = {a['id'] for a in all_accounts(cfg)}
    aid, i = slug, 2
    while aid in ids:
        aid, i = f'{slug}-{i}', i + 1
    root = base_dir or os.path.join(HOME, '.config', 'claude-desk', 'accounts')
    d = os.path.join(root, aid)
    os.makedirs(d, exist_ok=True)
    if share:
        for item in SHARED:
            src, dst = os.path.join(DEFAULT_DIR, item), os.path.join(d, item)
            if os.path.exists(src) and not os.path.lexists(dst):
                try:
                    os.symlink(src, dst)
                except OSError:
                    pass
    acc = {'id': aid, 'name': name.strip() or aid, 'dir': d}
    cfg['accounts'] = [a for a in all_accounts(cfg)] + [acc]
    return acc


def remove(cfg, aid):
    """Retire un compte de la liste (son dossier est laissé en place : rien n'est supprimé)."""
    if aid == 'default':
        return
    cfg['accounts'] = [a for a in all_accounts(cfg) if a['id'] != aid]
    if cfg.get('account') == aid:
        cfg['account'] = 'default'
