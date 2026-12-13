#!/bin/bash
# Namestitev plugina Planet6 LightPassMixer za uporabnike (dvoklik v Finderju odpre Terminal).
# Najde vse *.bundle v isti mapi kot ta skripta in jih namesti v Arenino privzeto mapo
# ~/Documents/Resolume Arena/Extra Effects:
#   - novo kopijo najprej skopira (ditto) v zacasno mapo v ciljni mapi, ji odstrani karanteno
#     prenosa in preveri podpis; sele nato staro kopijo premakne v Kos in novo postavi na njeno
#     mesto, zato napaka na pol poti stare kopije ne pokvari;
#   - ce macOS premik v Kos zavrne (Terminal brez Full Disk Access), gre stara kopija v
#     ~/Documents/Resolume Arena/Replaced Plugins (izven map s plugini); nikoli rm;
#   - opozori na kopije istega plugina (isto ime ali CFBundleIdentifier) v drugih mapah, ki jih
#     Arena bere (PluginDirectories v Preferences/config.xml), a se jih ne dotakne;
#   - ce Arena tece, opozori, da jo je treba ponovno zagnati.
# Sporocila so v anglescini (za uporabnike), komentarji v slovenscini.
set -u

DIR="$(cd "$(dirname "$0")" && pwd)"
ARENA_DOCS="$HOME/Documents/Resolume Arena"
DEST="$ARENA_DOCS/Extra Effects"
TRASH="$HOME/.Trash"
BACKUP="$ARENA_DOCS/Replaced Plugins"
CONFIG="$ARENA_DOCS/Preferences/config.xml"
TMPD=""

# Okno Terminala ostane odprto, dokler uporabnik ne pritisne Enter (samo v interaktivnem zagonu)
finish() {
  local code=$?
  # zacasna mapa je nasa (mktemp v ciljni mapi); brisemo samo njo, nic drugega
  if [ -n "$TMPD" ] && [ -d "$TMPD" ]; then rm -rf "$TMPD"; fi
  echo
  if [ -t 0 ]; then read -r -p "Press Enter to close this window." _ || true; fi
  exit "$code"
}
trap finish EXIT

fail() { echo; echo "ERROR: $1"; echo "See INSTALL.txt for the manual install."; exit 1; }

# Enolicna pot za staro kopijo v mapi $1: ime, cas, PID ($$) in po potrebi stevec, zato se dva
# zagona v isti sekundi nikoli ne ugnezdita (mv v obstojeco mapo bi premaknil vanjo)
unique_path() {
  local dir="$1" base="$2" stamp p n=1
  stamp="$(date +%Y-%m-%d_%H%M%S)"
  p="$dir/$base (old $stamp-$$).bundle"
  while [ -e "$p" ] || [ -L "$p" ]; do
    n=$((n + 1))
    p="$dir/$base (old $stamp-$$-$n).bundle"
  done
  printf '%s\n' "$p"
}

# CFBundleIdentifier bundla (prazno, ce ga ni)
bundle_id() {
  /usr/libexec/PlistBuddy -c "Print :CFBundleIdentifier" "$1/Contents/Info.plist" 2> /dev/null || true
}

# Dodatne mape s plugini iz Arenine nastavitve (Preferences > Video > FreeFrame (FFGL) Plugin
# Directories): vrednosti <Value value="..."/> znotraj <ParamStrings name="PluginDirectories">
plugin_dirs() {
  [ -f "$CONFIG" ] || return 0
  awk '
    /<ParamStrings name="PluginDirectories">/ { inside = 1; next }
    inside && /<\/ParamStrings>/ { inside = 0 }
    inside && match($0, /value="[^"]*"/) { print substr($0, RSTART + 7, RLENGTH - 8) }
  ' "$CONFIG" | sed -e 's/&quot;/"/g' -e "s/&apos;/'/g" -e 's/&lt;/</g' -e 's/&gt;/>/g' -e 's/&amp;/\&/g'
}

echo "Planet6 LightPassMixer installer"
echo "================================"

# Bundli ob skripti (presledki v imenih in poteh so dovoljeni)
shopt -s nullglob
BUNDLES=("$DIR"/*.bundle)
shopt -u nullglob
[ ${#BUNDLES[@]} -gt 0 ] || fail "no .bundle found next to this installer in: $DIR"

ARENA_RUNNING=0
if pgrep -x "Arena" > /dev/null 2>&1; then
  ARENA_RUNNING=1
  echo "Note: Resolume Arena is running. It loads plugins only at startup,"
  echo "      so restart it after this install."
fi

mkdir -p "$DEST" || fail "cannot create $DEST"
echo "Install folder: $DEST"
echo

INSTALLED=()
REPLACED=()
for SRC in "${BUNDLES[@]}"; do
  NAME="$(basename "$SRC")"
  TARGET="$DEST/$NAME"
  echo "Installing $NAME"

  TMPD="$(mktemp -d "$DEST/.p6-install.XXXXXX")" || fail "cannot create a temporary folder in $DEST"
  ditto "$SRC" "$TMPD/$NAME" || fail "copy of $NAME failed"
  # karantena prenosa (brskalnik, Archive Utility) bi macOS blokirala ad-hoc podpisan bundle
  xattr -dr com.apple.quarantine "$TMPD/$NAME" 2> /dev/null || true
  if xattr -lr "$TMPD/$NAME" 2> /dev/null | grep -q "com.apple.quarantine"; then
    fail "could not remove the download quarantine from $NAME"
  fi
  codesign --verify --deep --strict "$TMPD/$NAME" > /dev/null 2>&1 \
    || fail "the signature of $NAME is not valid (damaged download?). Download the zip again."

  # staro kopijo istega bundla premakni v Kos; ce macOS to zavrne, v Replaced Plugins
  if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then
    BASE="${NAME%.bundle}"
    OLD=""
    if [ -d "$TRASH" ] && [ -w "$TRASH" ]; then
      OLD="$(unique_path "$TRASH" "$BASE")"
      if mv "$TARGET" "$OLD" 2> /dev/null; then
        echo "  older copy moved to the Trash"
      else
        OLD=""
      fi
    fi
    if [ -z "$OLD" ]; then
      mkdir -p "$BACKUP" || fail "cannot create $BACKUP for the old $NAME"
      OLD="$(unique_path "$BACKUP" "$BASE")"
      mv "$TARGET" "$OLD" || fail "cannot move the old $NAME out of $DEST"
      echo "  older copy moved to: $OLD"
      echo "  (macOS did not allow the Trash; you can delete that copy)"
    fi
    REPLACED+=("$NAME")
  fi
  mv "$TMPD/$NAME" "$TARGET" || fail "cannot move $NAME into $DEST"
  rmdir "$TMPD" 2> /dev/null || true
  TMPD=""
  echo "  installed, signature valid"
  INSTALLED+=("$NAME")
done

# Kopije istega plugina v drugih mapah, ki jih Arena bere: samo opozorilo, nic ne spreminjamo
DUPES=()
while IFS= read -r PD; do
  [ -n "$PD" ] && [ -d "$PD" ] || continue
  [ "$(cd "$PD" && pwd -P)" = "$(cd "$DEST" && pwd -P)" ] && continue
  for SRC in "${BUNDLES[@]}"; do
    NAME="$(basename "$SRC")"
    ID="$(bundle_id "$SRC")"
    shopt -s nullglob
    for OTHER in "$PD"/*.bundle; do
      if [ "$(basename "$OTHER")" = "$NAME" ] || { [ -n "$ID" ] && [ "$(bundle_id "$OTHER")" = "$ID" ]; }; then
        DUPES+=("$OTHER")
      fi
    done
    shopt -u nullglob
  done
done < <(plugin_dirs)

echo
echo "Done. Installed ${#INSTALLED[@]} plugin(s) into:"
echo "  $DEST"
for n in "${INSTALLED[@]}"; do echo "  - $n"; done
[ ${#REPLACED[@]} -eq 0 ] || echo "Replaced older copies: ${REPLACED[*]}"
if [ ${#DUPES[@]} -gt 0 ]; then
  echo
  echo "WARNING: other folders that Arena scans hold the same plugin:"
  for d in "${DUPES[@]}"; do echo "  - $d"; done
  echo "  Arena may load one of these instead of the copy just installed. They were"
  echo "  not changed. To use this version, remove them, or remove their folder in"
  echo "  Arena > Preferences > Video > FreeFrame (FFGL) Plugin Directories."
fi
echo
if [ "$ARENA_RUNNING" -eq 1 ]; then
  echo ">> Restart Resolume Arena now: quit it and start it again."
else
  echo ">> Restart Resolume Arena (start it now) to load the plugin."
fi
echo "   It is in Sources as \"P6 LightPassMixr\"."
echo "   If you keep plugins in another folder, add it in Arena > Preferences > Video >"
echo "   FreeFrame (FFGL) Plugin Directories, or copy the bundle there."
exit 0
