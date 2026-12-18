# Claude Desk

Interface native GTK4 + libadwaita (Python, PyGObject) pour Claude Code. Lancée par `./claude-desk`.

## Modules (`claude_desk/`)
- `app.py` : fenêtre, barre latérale, accueil (carte des projets, détection du projet), chat (vues mises en cache par conversation), intégration des pages.
- `backend.py` : pilote le CLI `claude` en stream-json, sessions, historique, `APPEND_PROMPT` (ce que Claude sait de l'interface).
- `widgets.py` : messages, outils, panneau d'activité (galerie d'images), zone de saisie.
- `markdown.py` : rendu Markdown natif, blocs ```ui (formulaires, stats, tableaux, graphiques), rendu par blocs (`split_blocks`).
- `live.py` : mini-applis ```live (WebKit, seulement si son bac à sable bwrap démarre : bloqué par AppArmor sur Ubuntu 24.04).
- `projmap.py` : carte des projets (`~/.config/claude-desk/carte.json`, sinon automatique), détection du projet, historique d'un dossier + sous-dossiers, journal `.claude/journal.md`.
- `accounts.py` : comptes Claude multiples (un dossier CLAUDE_CONFIG_DIR par compte, `projects_dir()` pour l'historique du compte actif).
- `terminal.py` (terminaux VTE), `voice.py` (dictée Web Speech API via Chrome), `viewer.py` (lecteur de fichiers), `github.py`, `insights.py` + `charts.py` (statistiques), `brain.py` (personnalité, mémoire, skills), `capabilities.py` (MCP).
- Rien de personnel dans le code : la carte se décrit dans `~/.config/claude-desk/carte.json` (sinon carte automatique).
- Distribution : `install.sh` / `uninstall.sh` (installation par utilisateur, APP_ID `io.github.claudedesk.ClaudeDesk`), `README.md`.

## Règles de performance (mesurées)
- Ne jamais laisser une `Gtk.Spinner` active cachée : utiliser `StateIcon` (une roue cachée active = 300 % de CPU).
- Pas de contenu lourd dans un `Gtk.Revealer` replié : le créer à l'ouverture (il est mesuré même replié).
- Les changements d'activité passent par l'événement léger `activity`, pas `session` (qui reconstruit la barre latérale).
- Entrées/sorties lourdes (transcripts, gh, stats) dans un thread + `GLib.idle_add`.

## Tester sans toucher à l'appli ouverte
`dev/run.sh [script.py]` lance une instance invisible (broadway, autre APP_ID, config copiée dans /tmp) et exécute le script
via le crochet `CLAUDE_DESK_TEST` (variables `app`, `win`, `hub`, `GLib`, `Gtk`). `dev/bench.py` mesure reprise et streaming,
`dev/bench3.py` le CPU au repos. Toujours `python3 -m py_compile claude_desk/*.py` avant de demander un redémarrage :
l'appli en cours d'exécution ne voit les changements qu'au relancement.
