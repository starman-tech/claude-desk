# Claude Desk

Une interface de bureau native (GTK 4 / libadwaita) pour **Claude Code** sous Linux : des conversations et des projets côte à côte, des agents en parallèle, plusieurs comptes Claude, un terminal et un lecteur de fichiers intégrés.

*A native Linux desktop app (GTK 4 / libadwaita) for Claude Code: chats and projects side by side, parallel agents, multiple Claude accounts, built-in terminal and file viewer. The interface is in French.*

## Ce qu'elle fait

- **Chats et projets** : un chat sans projet, ou une conversation dans un dossier. L'appli devine le projet à partir de ta demande (« on bosse sur mon-site… »).
- **Plusieurs tâches en parallèle** : une vue d'ensemble de ce qui tourne, de ce qui attend ta réponse et des agents actifs.
- **Plusieurs comptes Claude** : tu changes de compte en un clic. Chaque compte a sa connexion, son historique et ses limites, et chaque conversation garde son compte.
- **Rendu riche** : Markdown, code copiable en un clic, tableaux, images, et formulaires, graphiques et tableaux de bord natifs que Claude peut afficher dans le chat.
- **Lecteur de fichiers** à côté du chat : PDF, images, Markdown, code, CSV. Les fichiers texte s'y modifient.
- **Terminal intégré** par projet (Ctrl+J).
- **Dictée vocale** (Ctrl+Maj+M) avec la Web Speech API de Chrome.
- **Mémoire de projet** : un journal `.claude/journal.md` tenu automatiquement, et l'historique des conversations du dossier donné à Claude au démarrage.
- **Pages** : Statistiques d'usage, Claude (personnalité `CLAUDE.md`, mémoire, skills), GitHub (stats, dépôts, un chat dédié), serveurs MCP.
- **Économe** : pas de rendu inutile, et les processus inactifs sont libérés au bout de 10 min.

## Prérequis

- Linux avec **GTK 4** et **libadwaita ≥ 1.5** : Ubuntu 24.04+, Debian 13, Fedora 40+, Arch…
- **Claude Code** : https://docs.claude.com/claude-code. L'installateur peut l'installer pour toi.
- En option :
  - VTE pour GTK 4 (terminal intégré) ;
  - `poppler-utils` (PDF) ;
  - `git` ;
  - `gh` (page GitHub) ;
  - Google Chrome ou Chromium (dictée).

## Installer

```bash
git clone https://github.com/starman-tech/claude-desk.git
cd claude-desk
./install.sh
```

L'installateur vérifie les bibliothèques et propose d'installer ce qui manque (apt, dnf, pacman ou zypper, avec ton accord). Il installe Claude Code s'il est absent, puis copie l'appli dans `~/.local/share/claude-desk`. Enfin, il ajoute le raccourci au menu des applications et la commande `claude-desk`.

## Comptes Claude

En bas de la barre latérale, le menu du compte te permet de **changer de compte** ou d'en **ajouter un**. Un nouveau compte a son propre dossier de configuration (`~/.config/claude-desk/accounts/<nom>`, via `CLAUDE_CONFIG_DIR`). La connexion se fait dans le terminal intégré. Tu peux partager avec lui tes réglages (`CLAUDE.md`, skills, plugins…). Le compte principal reste `~/.claude`.

## Personnaliser la carte des projets

Par défaut, la carte de l'accueil regroupe les dossiers où Claude Code a déjà servi. Pour ton propre rangement, crée `~/.config/claude-desk/carte.json` :

```json
[
  {"group": "CODE", "each": "~/Code"},
  {"group": "ÉLECTRONIQUE", "title": "Réalisés", "path": "~/Electronique/Realises"},
  {"group": "AILLEURS", "title": "Ailleurs", "path": "~", "items": [{"name": "Documents", "path": "~/Documents"}]},
  {"private": ["Secret"]}
]
```

Pour les descriptions des projets, l'appli lit `~/.config/claude-desk/descriptions.tsv` (`nom<TAB>description`). Sinon, elle prend la première ligne du README de chaque projet.

## Vie privée

- Tout passe par Claude Code, avec ton compte. L'appli ne contacte aucun autre service, sauf :
  - la **dictée**, qui utilise la reconnaissance vocale de Chrome (serveurs de Google) ;
  - la page **GitHub**, qui utilise `gh`.
- Les mini-applis HTML (bloc ```` ```live ````) s'ouvrent dans ton navigateur si le bac à sable de WebKit n'est pas disponible. C'est le cas sur Ubuntu 24.04, où AppArmor le bloque.

## Désinstaller

```bash
~/.local/share/claude-desk/uninstall.sh            # retire l'appli
~/.local/share/claude-desk/uninstall.sh --purge    # et ses réglages et comptes ajoutés
```

Claude Code, `~/.claude` et tes conversations ne sont jamais touchés.

## Développement

- `dev/run.sh script.py` lance une instance invisible (backend broadway, configuration séparée) qui exécute un script de test.
- `dev/bench.py` mesure la reprise d'une conversation et le streaming.
- `CLAUDE.md` décrit l'architecture et les règles de performance.
