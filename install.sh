#!/usr/bin/env bash
# Installe Claude Desk pour l'utilisateur courant (aucun fichier système modifié, sauf les paquets que tu acceptes).
#   ./install.sh          installation guidée
#   ./install.sh --yes    répond oui à tout (paquets compris)
#   ./install.sh --no-deps  n'installe aucun paquet, vérifie seulement
set -u
APP_ID="io.github.claudedesk.ClaudeDesk"
SRC="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
DEST="$DATA/claude-desk"
BIN="$HOME/.local/bin"
YES=0; NODEPS=0
for a in "$@"; do
  case "$a" in
    --yes|-y) YES=1 ;;
    --no-deps) NODEPS=1 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
  esac
done

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
ask()  { [ "$YES" = 1 ] && return 0; read -r -p "  $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]; }

# ---------------------------------------------------------------- gestionnaire de paquets
PM=""
for p in apt-get dnf pacman zypper; do command -v "$p" >/dev/null 2>&1 && { PM="$p"; break; }; done
pkgs_required() {
  case "$PM" in
    apt-get) echo "python3-gi gir1.2-gtk-4.0 gir1.2-adw-1" ;;
    dnf)     echo "python3-gobject gtk4 libadwaita" ;;
    pacman)  echo "python-gobject gtk4 libadwaita" ;;
    zypper)  echo "python3-gobject typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1" ;;
  esac
}
pkgs_optional() {
  case "$PM" in
    apt-get) echo "gir1.2-vte-3.91 poppler-utils git" ;;
    dnf)     echo "vte291-gtk4 poppler-utils git" ;;
    pacman)  echo "vte4 poppler git" ;;
    zypper)  echo "typelib-1_0-Vte-3_91 poppler-tools git" ;;
  esac
}
install_pkgs() {
  case "$PM" in
    apt-get) sudo apt-get update -qq && sudo apt-get install -y "$@" ;;
    dnf)     sudo dnf install -y "$@" ;;
    pacman)  sudo pacman -S --needed --noconfirm "$@" ;;
    zypper)  sudo zypper install -y "$@" ;;
    *)       return 1 ;;
  esac
}

check_gi() {  # $1 = espace de noms, $2 = version
  python3 -c "import gi; gi.require_version('$1', '$2'); from gi.repository import $1" >/dev/null 2>&1
}
adw_ok() {
  python3 - <<'EOF' >/dev/null 2>&1
import gi
gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')
from gi.repository import Adw
assert (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 5)
EOF
}

bold "Claude Desk · installation"

# ---------------------------------------------------------------- 1. dépendances obligatoires
bold "1. Bibliothèques nécessaires (Python, GTK 4, libadwaita ≥ 1.5)"
if command -v python3 >/dev/null && check_gi Gtk 4.0 && adw_ok; then
  ok "GTK 4 et libadwaita sont là"
else
  warn "il manque GTK 4 / libadwaita ≥ 1.5 pour Python ($(pkgs_required))"
  if [ "$NODEPS" = 0 ] && [ -n "$PM" ] && ask "Les installer maintenant (sudo $PM) ?"; then
    install_pkgs $(pkgs_required) || { echo "Échec de l'installation des paquets."; exit 1; }
  fi
  if ! (check_gi Gtk 4.0 && adw_ok); then
    echo "Claude Desk a besoin de GTK 4 et libadwaita 1.5 ou plus (Ubuntu 24.04+, Fedora 40+, Debian 13, Arch…)."
    exit 1
  fi
  ok "GTK 4 et libadwaita installés"
fi

# ---------------------------------------------------------------- 2. options conseillées
bold "2. Options conseillées"
missing=()
check_gi Vte 3.91 && ok "terminal intégré (VTE)" || { warn "terminal intégré indisponible (VTE pour GTK 4)"; missing+=(vte); }
command -v pdftoppm >/dev/null && ok "lecture des PDF (poppler)" || { warn "PDF : poppler-utils manquant"; missing+=(pdf); }
command -v git >/dev/null && ok "git" || { warn "git manquant"; missing+=(git); }
if [ ${#missing[@]} -gt 0 ] && [ "$NODEPS" = 0 ] && [ -n "$PM" ]; then
  ask "Installer les options manquantes ($(pkgs_optional)) ?" && install_pkgs $(pkgs_optional) || true
fi
command -v gh >/dev/null && ok "GitHub CLI (page GitHub)" || warn "page GitHub : installe « gh » si tu veux tes stats GitHub (https://cli.github.com)"
for c in google-chrome google-chrome-stable chromium chromium-browser brave-browser; do
  command -v "$c" >/dev/null && { CHROME="$c"; break; }
done
[ -n "${CHROME:-}" ] && ok "dictée vocale ($CHROME)" || warn "dictée vocale : elle utilise la Web Speech API de Google Chrome ou Chromium"

# ---------------------------------------------------------------- 3. Claude Code
bold "3. Claude Code (le moteur)"
if command -v claude >/dev/null || [ -x "$HOME/.local/bin/claude" ]; then
  ok "Claude Code est installé"
else
  warn "Claude Code n'est pas installé"
  if [ "$NODEPS" = 0 ] && ask "L'installer avec l'installateur officiel (curl -fsSL https://claude.ai/install.sh | bash) ?"; then
    curl -fsSL https://claude.ai/install.sh | bash || warn "échec : voir https://docs.claude.com/claude-code"
  else
    echo "    Installe-le plus tard : https://docs.claude.com/claude-code"
  fi
fi

# ---------------------------------------------------------------- 4. fichiers de l'appli
bold "4. Installation de l'appli"
mkdir -p "$DEST" "$BIN" "$DATA/applications" "$DATA/icons/hicolor/scalable/apps"
if [ "$SRC" != "$DEST" ]; then
  rm -rf "$DEST/claude_desk"
  cp -a "$SRC/claude_desk" "$SRC/claude-desk" "$SRC/style.css" "$SRC/data" "$DEST/"
  for f in README.md LICENSE install.sh uninstall.sh; do [ -f "$SRC/$f" ] && cp -a "$SRC/$f" "$DEST/"; done
  find "$DEST/claude_desk" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null
  ok "copiée dans ${DEST/#$HOME/~}"
else
  ok "déjà en place dans ${DEST/#$HOME/~}"
fi
chmod +x "$DEST/claude-desk"
ln -sf "$DEST/claude-desk" "$BIN/claude-desk"
cp -f "$DEST/data/$APP_ID.svg" "$DATA/icons/hicolor/scalable/apps/$APP_ID.svg"
cat > "$DATA/applications/$APP_ID.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Claude Desk
GenericName=Agents Claude Code
Comment=Projets, conversations et agents Claude Code en parallèle
Exec=$DEST/claude-desk
Icon=$APP_ID
Terminal=false
Categories=Development;GTK;
StartupNotify=true
StartupWMClass=$APP_ID
Keywords=claude;ai;agent;code;
EOF
command -v update-desktop-database >/dev/null && update-desktop-database "$DATA/applications" >/dev/null 2>&1
command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -f -t "$DATA/icons/hicolor" >/dev/null 2>&1
ok "raccourci dans le menu des applications et commande « claude-desk »"
case ":$PATH:" in *":$BIN:"*) ;; *) warn "${BIN/#$HOME/~} n'est pas dans ton PATH : lance l'appli depuis le menu, ou ajoute-le." ;; esac

bold "C'est prêt."
echo "  Lance « Claude Desk » depuis le menu des applications (ou « claude-desk » dans un terminal)."
echo "  Premier lancement : si Claude Code n'est pas connecté, ouvre Préférences › Comptes › Se connecter."
