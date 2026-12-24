#!/usr/bin/env bash
# Installs Fluorite for Wayland for the current user, next to the X11 version. Run it again to update.
#   ./install.sh [--pywm DIRECTORY|URL] [--no-session] [--skip-packages]
#   ./install.sh uninstall
set -euo pipefail

SRC=$(cd "$(dirname "$0")" && pwd)
DATA=${XDG_DATA_HOME:-$HOME/.local/share}/fluorite-wayland
CONF=${XDG_CONFIG_HOME:-$HOME/.config}/fluorite
BIN=$HOME/.local/bin
SESSION=/usr/share/wayland-sessions/fluorite.desktop
LOG=$DATA/install.log
MARK="Installed by fluorite-next"
# That of the time when this was a folder of the X11 version
OLD_MARK="Installed by Fluorite's wayland/install.sh"
PYWM_REPO=https://github.com/newm-next/pywm-next.git

PYWM='' ADD_SESSION=yes PACKAGES=yes ACTION=install
while [ $# -gt 0 ]; do
    case $1 in
    install) ;;
    uninstall) ACTION=uninstall ;;
    --pywm) PYWM=${2:?--pywm needs a directory or url}; shift ;;
    --no-session) ADD_SESSION='' ;;
    --skip-packages) PACKAGES='' ;;
    *) sed -n '2,4p' "$0" | cut -c3-; [ "$1" = --help ] || [ "$1" = -h ]; exit ;;
    esac
    shift
done

step() { printf '\033[0;34m🦁 [INFO]\033[0m %s\n' "$*"; }
die() { printf '\033[0;31m🦁 [ERROR]\033[0m %s\n' "$*" >&2; exit 1; }
as_root() { if command -v sudo > /dev/null; then sudo "$@"; else doas "$@"; fi; }
logged() { "$@" >> "$LOG" 2>&1 || { tail -n 25 "$LOG" >&2; die "Failed: $* - see $LOG"; }; }
[ "$(id -u)" != 0 ] || die "Please run this as your user, not as root"

if [ $ACTION = uninstall ]; then
    for f in "$BIN/fluorite-wayland" "$BIN/fluorite-msg"; do
        if grep -qsF -e "$MARK" -e "$OLD_MARK" "$f"; then rm "$f"; fi
    done
    if grep -qsF -e "$MARK" -e "$OLD_MARK" "$SESSION"; then as_root rm "$SESSION"; fi
    rm -rf "$DATA"
    step "Removed. The configuration in $CONF has been kept"
    exit
fi

if [ -n "$PACKAGES" ]; then
    if command -v pacman > /dev/null; then
        step "Packages"
        # shellcheck disable=SC2046
        missing=$(pacman -T git gcc meson ninja pkgconf hwdata wayland wayland-protocols libinput libxkbcommon pixman libdrm mesa seatd \
            libliftoff libdisplay-info xorg-xwayland xcb-util-wm xcb-util-errors xcb-util-renderutil \
            python python-pip python-setuptools python-cairo python-numpy python-imageio python-pycparser python-evdev python-pam) || true
        # shellcheck disable=SC2086
        [ -z "$missing" ] || as_root pacman -S --needed $missing
    else
        step "Not Arch Linux: The requirements of pywm have to be installed already, as well as cairo, pam, imageio and numpy for Python"
    fi
fi

mkdir -p "$DATA" "$BIN" "$CONF"
: > "$LOG"
if [ -z "$PYWM" ]; then
    PYWM=$PYWM_REPO
    if [ -f "$SRC/../pywm-next/meson.build" ]; then PYWM=$(cd "$SRC/../pywm-next" && pwd); fi
fi
step "pywm from $PYWM (this takes a minute)"
if [ ! -d "$PYWM" ]; then
    rm -rf "$DATA/pywm"
    logged git clone --recursive "$PYWM" "$DATA/pywm"
    PYWM=$DATA/pywm
fi

# The previous version stays usable if this fails
rm -rf "$DATA/new" "$DATA/build"
logged python3 -m venv --system-site-packages "$DATA/new"
mkdir "$DATA/build"
cp -r "$PYWM" "$DATA/build/pywm"
rm -rf "$DATA/build/pywm/build" "$DATA"/build/pywm/pywm/_pywm*.so
logged "$DATA/new/bin/python" -m pip install --no-build-isolation --no-deps --disable-pip-version-check "$DATA/build/pywm"
cp -r "$SRC/fluorite_wayland" "$DATA/new/fluorite_wayland"
rm -rf "$DATA/build" "$DATA/new/fluorite_wayland/__pycache__"
logged env -C "$DATA/new" "$DATA/new/bin/python" -c "import fluorite_wayland.compositor"
rm -rf "$DATA/venv"
mv "$DATA/new" "$DATA/venv"

launcher() {
    printf '#!/bin/sh\n# %s\n%sPYTHONPATH="%s" exec "%s" -m %s "$@"\n' "$MARK" "${3:-}" "$DATA/venv" "$DATA/venv/bin/python" "$2" > "$BIN/$1"
    chmod +x "$BIN/$1"
}
# Started by the login screen: Keep the output, that of the previous session as well
launcher fluorite-wayland fluorite_wayland "if [ ! -t 2 ] && [ \$# = 0 ]; then
    if [ -f '$DATA/session.log' ]; then mv -f '$DATA/session.log' '$DATA/session.log.old'; fi
    exec > '$DATA/session.log' 2>&1
fi
"
launcher fluorite-msg fluorite_wayland.ctl

if [ ! -e "$CONF/fluorite.conf" ]; then
    cp "$SRC/fluorite_wayland/default.conf" "$CONF/fluorite.conf"
    step "New configuration: $CONF/fluorite.conf"
else
    step "Shortcuts are those of your $CONF/fluorite.conf"
fi
if [ ! -e "$CONF/wayland.conf" ]; then
    x11() { { localectl status 2> /dev/null || true; } | sed -n "s/^ *X11 $1: *//p"; }
    layout=$(x11 Layout) variant=$(x11 Variant)
    case $layout in '(unset)'|'') layout=us variant='' ;; esac
    sed "s/@LAYOUT@/$layout/; s/@VARIANT@/$variant/" "$SRC/wayland.conf" > "$CONF/wayland.conf"
    if [ -e "$HOME/.Xresources" ]; then
        # those are taken from there instead
        sed -i '/^# Instead of ~\/.Xresources/d; /^colors {/,/^}/d; /^layout {/,/^}/d; /^border {/,/^}/ { /^\t\(width\|focused\|unfocused\)\t/d }' "$CONF/wayland.conf"
    fi
    step "New configuration: $CONF/wayland.conf (keyboard: $layout $variant)"
fi

# Colors, borders and gaps of the X11 version, unless there are some already
if [ -e "$HOME/.Xresources" ]; then step "Colors and gaps of the X11 version: $("$BIN/fluorite-wayland" --import-xresources)"; fi

if [ -n "$ADD_SESSION" ]; then
    file=$DATA/fluorite.desktop
    printf '# %s\n[Desktop Entry]\nName=Fluorite (Wayland)\nComment=Dynamic tiling with some eye candy\nExec=%s\nType=Application\nDesktopNames=fluorite\n' \
        "$MARK" "$BIN/fluorite-wayland" > "$file"
    cmp -s "$file" "$SESSION" || { step "Adding Fluorite to the login screen"; as_root install -Dm644 "$file" "$SESSION"; }
fi

"$BIN/fluorite-wayland" --check || true
step "Done. Choose Fluorite (Wayland) on the login screen, run $BIN/fluorite-wayland from a tty, or in a window of your current session"
