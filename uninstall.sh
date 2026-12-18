#!/usr/bin/env bash
# Désinstalle Claude Desk. Ne touche JAMAIS à Claude Code, à ~/.claude (connexions, historique) ni à ~/Claude/Chats.
#   ./uninstall.sh          retire l'appli (demande avant d'effacer ses fichiers)
#   ./uninstall.sh --purge  efface aussi ses réglages (~/.config/claude-desk) et son cache
set -u
APP_ID="io.github.claudedesk.ClaudeDesk"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DEST="$DATA/claude-desk"
PURGE=0; [ "${1:-}" = "--purge" ] && PURGE=1
ask() { read -r -p "$1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]; }

rm -f "$HOME/.local/bin/claude-desk" \
      "$DATA/applications/$APP_ID.desktop" \
      "$DATA/icons/hicolor/scalable/apps/$APP_ID.svg"
command -v update-desktop-database >/dev/null && update-desktop-database "$DATA/applications" >/dev/null 2>&1
echo "Raccourci, commande et icône retirés."

if [ -d "$DEST/claude_desk" ] && ask "Effacer les fichiers de l'appli (${DEST/#$HOME/~}/claude_desk, lanceur, style) ?"; then
  rm -rf "$DEST/claude_desk" "$DEST/claude-desk" "$DEST/style.css" "$DEST/data"
  echo "Fichiers de l'appli effacés."
fi
if [ "$PURGE" = 1 ]; then
  rm -rf "$HOME/.config/claude-desk" "$HOME/.cache/claude-desk"
  echo "Réglages, comptes ajoutés et cache de Claude Desk effacés."
fi
echo "Claude Code, ~/.claude et tes conversations (~/Claude/Chats) n'ont pas été touchés."
