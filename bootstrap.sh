#!/usr/bin/env sh
# ═══════════════════════════════════════════════════════════════
#  Prism32 Universal Bootstrap Installer
#  Auto-detects platform and installs Prism32 + dependencies
#
#  Usage:
#    curl -fsSL https://raw.githubusercontent.com/MegaDyneSystems/prism32/main/bootstrap.sh | sh
#    wget -qO- https://raw.githubusercontent.com/MegaDyneSystems/prism32/main/bootstrap.sh | sh
#
#  Or save and run:
#    sh bootstrap.sh
# ═══════════════════════════════════════════════════════════════
set -eu

REPO="https://github.com/MegaDyneSystems/prism32"
RAW="https://raw.githubusercontent.com/MegaDyneSystems/prism32/main"
# Bundled plugins shipped in the repo's plugins/ dir — the no-git direct
# download path fetches these by name (keep in sync with the repo).
BUNDLED_PLUGINS="chrome_browser.py desktop_control.py firefox_browser.py mcp_client.py social_agent.py web_scraper.py"

# If HOME directory doesn't exist (common on Synology/NAS devices), use a writable fallback
# On some NAS devices /tmp is mounted noexec and cleared on reboot, so prefer persistent locations
if [ ! -d "$HOME" ] || [ ! -w "$HOME" ]; then
  _find_exec_home() {
    # Direct execution probe: `sh <file>` only proves READ permission —
    # noexec mounts still allow the interpreter to read the script — so
    # it used to bless noexec /tmp as a "working" home and the wrapper
    # install then silently failed there.
    _probe_exec() {
      printf '#!/bin/sh\nexit 0\n' > "$1/.exec_test.$$" 2>/dev/null || return 1
      chmod +x "$1/.exec_test.$$" 2>/dev/null || return 1
      if "$1/.exec_test.$$" >/dev/null 2>&1; then
        rm -f "$1/.exec_test.$$"
        return 0
      fi
      rm -f "$1/.exec_test.$$"
      return 1
    }
    # Persistent candidates first. /volume1/homes/<user> is the REAL DSM
    # home: $HOME dangles via /var/services/homes (homes service off)
    # while the volume copy lives on, exec-capable and persistent.
    # /tmp is LAST: tmpfs, noexec on DSM, wiped on reboot.
    _user="$(id -un 2>/dev/null || true)"
    if [ -n "$_user" ]; then
      _cands="/volume1/homes/$_user /volume1/prism32 /volume1/@apphome/prism32 /volume1/@tmp/prism32 /tmp /root"
    else
      _cands="/volume1/prism32 /volume1/@apphome/prism32 /volume1/@tmp/prism32 /tmp /root"
    fi
    for candidate in $_cands; do
      mkdir -p "$candidate" 2>/dev/null || continue
      [ -w "$candidate" ] || continue
      if _probe_exec "$candidate"; then
        echo "$candidate"
        return 0
      fi
    done
    # Nothing passed the exec probe (e.g. only /tmp exists and it is
    # noexec): a Python-only install still works from a non-exec dir —
    # install.sh has its own noexec wrapper check — so accept a plain
    # writable dir, still preferring persistent volume locations.
    for candidate in $_cands; do
      mkdir -p "$candidate" 2>/dev/null || continue
      [ -w "$candidate" ] || continue
      echo "$candidate"
      return 0
    done
    # Last-resort fallback must NOT fail: HOME=$(…) under set -eu kills
    # the whole script on exactly the no-exec-home boxes this serves.
    echo "/root"
    return 0
  }
  HOME=$(_find_exec_home)
  export HOME
fi

RUNTIME_DIR="$HOME/.prism32"

# ── ANSI ──
# Colors only on a real terminal with NO_COLOR unset; curl|sh pipes
# and CI logs stay plain ASCII.
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  RST='\033[0m'; BLD='\033[1m'; DIM='\033[2m'
  G='\033[92m'; Y='\033[93m'; CY='\033[96m'; R='\033[91m'
else
  RST=''; BLD=''; DIM=''; G=''; Y=''; CY=''; R=''
fi

# printf %b emitters: POSIX sh (dash/busybox ash) agree on %b where
# echo -e behavior varies; message text passes through untouched.
emit()  { printf '%b\n' "$*"; }
log()   { emit "$*"; }
ok()    { emit "  ${G}✔${RST} $*"; }
warn()  { emit "  ${Y}⚠${RST} $*"; }
fail()  { emit "  ${R}✗${RST} $*"; }
header(){ printf '\n%b\n' "  ${CY}${BLD}── $* ──${RST}"; }

# Download one file: curl → wget → python3 urllib. Success = non-empty file.
_dl() {
  # _dl <url> <dest>
  rm -f "$2" 2>/dev/null || true
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 15 -o "$2" "$1" 2>/dev/null
  elif command -v wget >/dev/null 2>&1; then
    wget -q -T 20 -O "$2" "$1" 2>/dev/null
  elif [ -n "${PY3:-}" ]; then
    "$PY3" - "$1" "$2" <<'PYEOF' 2>/dev/null
import sys, urllib.request
urllib.request.urlretrieve(sys.argv[1], sys.argv[2])
PYEOF
  else
    return 1
  fi
  [ -s "$2" ]
}

# Run the repo installer from $CLONE_DIR. install.sh is bash-only — on
# boxes without bash (some minimal BSDs), place the runtime copy
# directly instead of dying.
_run_installer() {
  cd "$CLONE_DIR" || return 1
  if command -v bash >/dev/null 2>&1; then
    bash install.sh -y
  else
    mkdir -p "$RUNTIME_DIR/plugins" 2>/dev/null || true
    if cp "$CLONE_DIR/prism32.py" "$RUNTIME_DIR/prism32.py"; then
      ok "Installed $RUNTIME_DIR/prism32.py"
    fi
    for p in $BUNDLED_PLUGINS; do
      [ -f "$CLONE_DIR/plugins/$p" ] && cp "$CLONE_DIR/plugins/$p" "$RUNTIME_DIR/plugins/$p" 2>/dev/null
    done
    warn "bash not found — run with: ${PY3:-python3} $RUNTIME_DIR/prism32.py"
  fi
}

# Direct-download install: fetch prism32.py + install.sh + bundled
# plugins from raw.githubusercontent — no git needed. Serves machines
# where git is absent OR broken (Synology DSM ships a git without the
# https remote helper, so `git clone` dies with "remote-https is not a
# git command" — git being PRESENT used to block the direct path).
# Returns nonzero when the download itself cannot be completed.
_direct_download_install() {
  warn "$1 — downloading Prism32 directly from GitHub..."
  mkdir -p "$CLONE_DIR" "$CLONE_DIR/plugins" "$RUNTIME_DIR" 2>/dev/null || true
  _dl "$RAW/prism32.py" "$CLONE_DIR/prism32.py" || { fail "Could not download prism32.py"; return 1; }
  _dl "$RAW/install.sh" "$CLONE_DIR/install.sh" || { fail "Could not download install.sh"; return 1; }
  for p in $BUNDLED_PLUGINS; do
    _dl "$RAW/plugins/$p" "$CLONE_DIR/plugins/$p" || warn "Plugin not downloaded: $p"
  done
  _run_installer
}

echo ""
emit "  ${CY}${BLD}══════════════════════════════════════════════════════════${RST}"
emit "  ${CY}${BLD}            Prism32 Universal Bootstrap Installer${RST}"
emit "  ${CY}${BLD}                MegaDyne Systems (MDS) Edition${RST}"
emit "  ${CY}${BLD}══════════════════════════════════════════════════════════${RST}"
echo ""

# ── Detect platform ──
header "Detecting Platform"

OS="$(uname -s)"
ARCH="$(uname -m)"

echo -e "  ${DIM}OS:${RST}    $OS"
echo -e "  ${DIM}Arch:${RST}  $ARCH"

# Find Python 3
PY3=""
# `|| true` inside the substitution is load-bearing: a failed command
# substitution in a plain assignment makes the whole script exit under
# set -eu, so the FIRST missing candidate used to kill the bootstrap
# silently (NetBSD: no `python3` in PATH, only /usr/pkg/bin/python3.12).
for py in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 python3.8 python3.7 \
         /usr/pkg/bin/python3 /usr/pkg/bin/python3.12 /usr/pkg/bin/python3.11 \
         /usr/local/bin/python3 /usr/local/bin/python3.11; do
  _p="$(command -v "$py" 2>/dev/null || true)"
  if [ -n "$_p" ] && [ -x "$_p" ]; then
    PY3="$_p"
    break
  fi
done

# ── Crosh (ChromeOS developer shell) ──
# Crosh has no Python, no apt, no git. But it can launch Crostini.
if [ -n "${CROS_WORKON:-}" ] || [ "$(basename "${SHELL:-}")" = "crosh" ] || \
   (command -v help >/dev/null 2>&1 && ! command -v ls >/dev/null 2>&1) 2>/dev/null; then
  ok "Platform: ChromeOS Crosh shell"
  echo -e "  ${DIM}Crosh has no Python. Bootstrapping into Crostini (Linux container)...${RST}"
  echo ""

  # Try to start Crostini VM (termina) and enter the container (penguin)
  if command -v vmc >/dev/null 2>&1; then
    ok "Starting Crostini VM..."
    vmc start termina 2>/dev/null || true
    # Enter the container and run the bootstrap inside it
    echo -e "  ${DIM}Installing Prism32 inside Crostini...${RST}"
    vmc container termina -- penguin -- sh -c \
      "curl -fsSL https://raw.githubusercontent.com/MegaDyneSystems/prism32/main/bootstrap.sh | sh" 2>/dev/null || \
    {
      warn "Could not enter Crostini container automatically."
      echo ""
      echo -e "  ${BLD}Manual steps:${RST}"
      echo -e "  1. Open the Terminal app (not Crosh) — this starts Crostini"
      echo -e "  2. Run this in the Terminal app:"
      echo -e "     ${CY}curl -fsSL https://raw.githubusercontent.com/MegaDyneSystems/prism32/main/bootstrap.sh | sh${RST}"
    }
    exit 0
  fi

  # Developer Mode: try 'shell' command for root bash
  if command -v shell >/dev/null 2>&1; then
    ok "Developer Mode detected. Launching root shell..."
    echo -e "  ${DIM}Run this in the root shell:${RST}"
    echo -e "  ${CY}curl -fsSL https://raw.githubusercontent.com/MegaDyneSystems/prism32/main/bootstrap.sh | sh${RST}"
    exit 0
  fi

  # No Crostini, no Dev Mode — give instructions
  warn "No Crostini or Developer Mode detected."
  echo ""
  echo -e "  ${BLD}To install Prism32 on ChromeOS:${RST}"
  echo -e "  1. Enable Linux apps: Settings → Linux development environment → Turn on"
  echo -e "  2. Open the Terminal app (starts Crostini)"
  echo -e "  3. Run: ${CY}curl -fsSL https://raw.githubusercontent.com/MegaDyneSystems/prism32/main/bootstrap.sh | sh${RST}"
  echo ""
  echo -e "  ${DIM}Or if you have Developer Mode enabled:${RST}"
  echo -e "  ${DIM}Type 'shell' in Crosh, then run the bootstrap command above.${RST}"
  exit 0
fi

# ── Termux / Android ──
if [ -n "${TERMUX_VERSION:-}" ] || [ -d "/data/data/com.termux" ]; then
  ok "Platform: Android (Termux)"
  if [ -z "$PY3" ]; then
    warn "Installing Python..."
    pkg install -y python git
    PY3="python3"
  fi
  if ! command -v git >/dev/null 2>&1; then
    pkg install -y git
  fi
  # Clone and install
  CLONE_DIR="$HOME/prism32"
  if [ -d "$CLONE_DIR/.git" ]; then
    ok "Updating existing clone..."
    # hard-sync: a pull silently no-ops on a dirty clone (install.sh chmod +x
      # makes prism32.py 755) and would install a stale version
      git -C "$CLONE_DIR" fetch origin 2>/dev/null \
        && git -C "$CLONE_DIR" reset --hard origin/main 2>/dev/null || true
  else
    git clone --depth 1 "$REPO" "$CLONE_DIR"
  fi
  _run_installer
  exit 0
fi

# ── OpenWrt ──
if [ -f "/etc/openwrt_release" ]; then
  ok "Platform: OpenWrt"
  if [ -z "$PY3" ]; then
    if command -v opkg >/dev/null 2>&1; then
      opkg update
      opkg install python3-light python3-openssl git-http
    elif command -v apk >/dev/null 2>&1; then
      apk add python3 git-http
    fi
    PY3="python3"
  fi
  CLONE_DIR="$HOME/prism32"
  if [ -d "$CLONE_DIR/.git" ]; then
    # hard-sync: a pull silently no-ops on a dirty clone (install.sh chmod +x
      # makes prism32.py 755) and would install a stale version
      git -C "$CLONE_DIR" fetch origin 2>/dev/null \
        && git -C "$CLONE_DIR" reset --hard origin/main 2>/dev/null || true
  else
    git clone --depth 1 "$REPO" "$CLONE_DIR" 2>/dev/null || {
      # Clone failed (network/auth) — fall back to direct download.
      # (Not necessarily "git not available" — don't mislabel the cause.)
      warn "git clone failed — downloading files directly..."
      mkdir -p "$RUNTIME_DIR"
      wget -qO- "$RAW/prism32.py" > "$RUNTIME_DIR/prism32.py" 2>/dev/null || \
        curl -fsSL "$RAW/prism32.py" > "$RUNTIME_DIR/prism32.py"
      wget -qO- "$RAW/openwrt-install.sh" > "/tmp/prism32-install.sh" 2>/dev/null || \
        curl -fsSL "$RAW/openwrt-install.sh" > "/tmp/prism32-install.sh"
      # Low-RAM embedded check: compile .pyc if possible, else warn
      _RAM_KB=$(awk '/MemTotal/{print $2}' /proc/meminfo 2>/dev/null || echo 0)
      if [ "$_RAM_KB" -gt 0 ] && [ "$_RAM_KB" -lt 65536 ]; then
        warn "Low RAM detected (~$((_RAM_KB / 1024)) MB). Parser may OOM on first run."
        warn "Compile .pyc on a host with more RAM, then copy prism32.pyc to this device."
      else
        "$PY3" -c "import py_compile, sys; py_compile.compile(sys.argv[1], doraise=True)" "$RUNTIME_DIR/prism32.py" 2>/dev/null || true
      fi
      sh /tmp/prism32-install.sh -y
      exit 0
    }
  fi
  cd "$CLONE_DIR"
  sh openwrt-install.sh -y
  exit 0
fi

# ── macOS ──
if [ "$OS" = "Darwin" ]; then
  ok "Platform: macOS"
  if [ -z "$PY3" ]; then
    warn "Python 3 not found. Installing via Homebrew..."
    if ! command -v brew >/dev/null 2>&1; then
      /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    fi
    brew install python git
    PY3="python3"
  fi
  # macOS SSL fix
  "$PY3" -c "import urllib.request; urllib.request.urlopen('https://google.com', timeout=3)" 2>/dev/null || {
    warn "Fixing SSL certificates..."
    "$PY3" -m pip install --upgrade certifi 2>/dev/null || true
  }
  CLONE_DIR="$HOME/prism32"
  if [ -d "$CLONE_DIR/.git" ]; then
    ok "Updating existing clone..."
    # hard-sync: a pull silently no-ops on a dirty clone (install.sh chmod +x
      # makes prism32.py 755) and would install a stale version
      git -C "$CLONE_DIR" fetch origin 2>/dev/null \
        && git -C "$CLONE_DIR" reset --hard origin/main 2>/dev/null || true
  else
    git clone --depth 1 "$REPO" "$CLONE_DIR"
  fi
  _run_installer
  exit 0
fi

# ── Linux (generic) ──
if [ "$OS" = "Linux" ]; then
  ok "Platform: Linux"

  # Check for package managers and install Python+git if needed
  if [ -z "$PY3" ]; then
    warn "Python 3 not found, installing..."
    # Root containers have no sudo binary — check id first or set -e dies.
    _S=""
    [ "$(id -u)" = "0" ] || _S="sudo"
    if command -v apt-get >/dev/null 2>&1; then
      $_S apt-get update -qq && $_S apt-get install -y python3 git
    elif command -v dnf >/dev/null 2>&1; then
      $_S dnf install -y python3 git
    elif command -v yum >/dev/null 2>&1; then
      $_S yum install -y python3 git
    elif command -v pacman >/dev/null 2>&1; then
      $_S pacman -S --noconfirm python git
    elif command -v zypper >/dev/null 2>&1; then
      $_S zypper install -y python3 git
    elif command -v apk >/dev/null 2>&1; then
      $_S apk add python3 git
    elif command -v emerge >/dev/null 2>&1; then
      $_S emerge python git
    elif command -v xbps-install >/dev/null 2>&1; then
      $_S xbps-install -y python3 git
    elif command -v pkg >/dev/null 2>&1; then
      # FreeBSD/TrueOS
      $_S pkg install -y python3 git
    else
      fail "No recognized package manager found."
      echo -e "  ${DIM}Install Python 3.7+ and git manually, then run:${RST}"
      echo -e "  ${DIM}git clone $REPO ~/prism32 && cd ~/prism32 && bash install.sh -y${RST}"
      exit 1
    fi
    PY3="python3"
  fi

  if ! command -v git >/dev/null 2>&1; then
    # Try to install git without sudo (may already be available on some systems)
    if command -v apt-get >/dev/null 2>&1; then $_S apt-get install -y git
    elif command -v dnf >/dev/null 2>&1; then $_S dnf install -y git
    elif command -v pacman >/dev/null 2>&1; then $_S pacman -S --noconfirm git
    fi
  fi

  # If git is available, clone the repo; otherwise download files directly
  CLONE_DIR="$HOME/prism32"
  if command -v git >/dev/null 2>&1; then
    if [ -d "$CLONE_DIR/.git" ]; then
      ok "Updating existing clone..."
      # hard-sync: a pull silently no-ops on a dirty clone (install.sh chmod +x
      # makes prism32.py 755) and would install a stale version.
      if git -C "$CLONE_DIR" fetch origin 2>/dev/null; then
        git -C "$CLONE_DIR" reset --hard origin/main 2>/dev/null || true
        _run_installer
      elif _direct_download_install "git fetch failed"; then
        :
      else
        # Offline everywhere — a stale local install still beats none; say so.
        warn "Could not reach GitHub — installing from local clone (may be stale)"
        _run_installer
      fi
    elif git clone --depth 1 "$REPO" "$CLONE_DIR" 2>/dev/null; then
      _run_installer
    else
      # Clone failed (network/auth/broken git) — fall back to direct
      # download. (Not necessarily "git not available" — Synology's git
      # lacks remote-https; don't mislabel the cause.)
      _direct_download_install "git clone failed"
    fi
  else
    # No git — download prism32.py + install.sh + plugins directly
    _direct_download_install "git not available"
  fi
  exit 0
fi

# ── FreeBSD / BSD ──
if [ "$OS" = "FreeBSD" ] || [ "$OS" = "OpenBSD" ] || [ "$OS" = "NetBSD" ] || [ "$OS" = "DragonFly" ]; then
  ok "Platform: BSD ($OS)"
  if [ -z "$PY3" ]; then
    # Privilege strategy: sudo when present, root runs directly, and
    # try su -c as a last resort (NetBSD boxes often have no sudo; a
    # failed install must not kill the script under set -e).
    _as_root=""
    if command -v sudo >/dev/null 2>&1; then _as_root="sudo"
    elif [ "$(id -u)" = "0" ]; then _as_root=""
    elif command -v su >/dev/null 2>&1; then _as_root="__su__"
    fi
    if command -v pkg >/dev/null 2>&1; then
      if [ "$_as_root" = "__su__" ]; then su root -c "pkg install -y python3 git" || warn "pkg install failed — install python3 manually and rerun"
      elif [ -z "$_as_root" ]; then pkg install -y python3 git || warn "pkg install failed — install python3 manually and rerun"
      else sudo pkg install -y python3 git || warn "pkg install failed — install python3 manually and rerun"; fi
    elif command -v pkgin >/dev/null 2>&1; then
      if [ "$_as_root" = "__su__" ]; then su root -c "pkgin -y install python3 git" || warn "pkgin install failed — install python3 manually and rerun"
      elif [ -z "$_as_root" ]; then pkgin -y install python3 git || warn "pkgin install failed — install python3 manually and rerun"
      else sudo pkgin install python3 git || warn "pkgin install failed — install python3 manually and rerun"; fi
    elif command -v pkg_add >/dev/null 2>&1; then
      if [ "$_as_root" = "__su__" ]; then su root -c "pkg_add python3 git" || warn "pkg_add failed — install python3 manually and rerun"
      elif [ -z "$_as_root" ]; then pkg_add python3 git || warn "pkg_add failed — install python3 manually and rerun"
      else sudo pkg_add python3 git || warn "pkg_add failed — install python3 manually and rerun"; fi
    fi
    PY3="${PY3:-python3}"
  fi
  CLONE_DIR="$HOME/prism32"
  if [ -d "$CLONE_DIR/.git" ]; then
    # hard-sync: a pull silently no-ops on a dirty clone (install.sh chmod +x
    # makes prism32.py 755) and would install a stale version. A failed
    # fetch must not reset against a stale ref either — direct download
    # keeps the update honest when git cannot reach GitHub.
    if git -C "$CLONE_DIR" fetch origin 2>/dev/null; then
      git -C "$CLONE_DIR" reset --hard origin/main 2>/dev/null || true
      _run_installer
    elif _direct_download_install "git fetch failed"; then
      :
    else
      warn "Could not reach GitHub — installing from local clone (may be stale)"
      _run_installer
    fi
  elif git clone --depth 1 "$REPO" "$CLONE_DIR" 2>/dev/null; then
    _run_installer
  else
    # Clone failed (no git, or git present but broken for https — same
    # direct-download fallback as the Linux branch; BSD boxes without
    # bash get a runtime-only install inside).
    _direct_download_install "git clone failed"
  fi
  exit 0
fi

# ── Fallback: download prism32.py directly ──
warn "Unrecognized platform: $OS"
echo -e "  ${DIM}Attempting direct download of prism32.py...${RST}"
mkdir -p "$RUNTIME_DIR"
if command -v wget >/dev/null 2>&1; then
  wget -qO- "$RAW/prism32.py" > "$RUNTIME_DIR/prism32.py"
elif command -v curl >/dev/null 2>&1; then
  curl -fsSL "$RAW/prism32.py" > "$RUNTIME_DIR/prism32.py"
elif [ -n "$PY3" ]; then
  "$PY3" -c "
import urllib.request
urllib.request.urlretrieve('$RAW/prism32.py', '$RUNTIME_DIR/prism32.py')
"
else
  fail "Cannot download — no wget, curl, or python3 available."
  echo -e "  ${DIM}Download manually from: $RAW/prism32.py${RST}"
  exit 1
fi

if [ -s "$RUNTIME_DIR/prism32.py" ]; then
  ok "Downloaded to $RUNTIME_DIR/prism32.py"
  echo -e "\n  ${CY}Run with: python3 $RUNTIME_DIR/prism32.py${RST}\n"
else
  fail "Download failed"
  exit 1
fi
