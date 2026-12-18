#!/usr/bin/env bash
# Universal Linux installer for Local AI Control.
# Supports Debian/Ubuntu/Mint/Pop!_OS, Arch/Manjaro/EndeavourOS, Fedora/RHEL/Rocky/Alma,
# openSUSE, Alpine, Void, immutable distros, and generic Linux systems via Python venv.

set -euo pipefail

APP_ID="local-ai-control"
APP_NAME="Local AI Control"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

MODE="user"          # user | system | prefix
CUSTOM_PREFIX=""
FORCE_VENV=0
SKIP_DEPS=0
SKIP_DESKTOP=0
UNINSTALL=0
ASSUME_YES=0
TMP_FILES=()

cleanup_tmp() {
    if [[ "${#TMP_FILES[@]}" -gt 0 ]]; then
        rm -f "${TMP_FILES[@]}" 2>/dev/null || true
    fi
}
trap cleanup_tmp EXIT

# --------------------------------------------------------------------------- helpers

if [[ -t 1 ]]; then
    C_BOLD=$'\033[1m'
    C_GREEN=$'\033[32m'
    C_YELLOW=$'\033[33m'
    C_RED=$'\033[31m'
    C_BLUE=$'\033[34m'
    C_RESET=$'\033[0m'
else
    C_BOLD="" C_GREEN="" C_YELLOW="" C_RED="" C_BLUE="" C_RESET=""
fi

info() { printf '%s[info]%s %s\n' "$C_BLUE" "$C_RESET" "$*"; }
ok()   { printf '%s[ ok ]%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '%s[warn]%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
err()  { printf '%s[err ]%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; }
die()  { err "$*"; exit 1; }

usage() {
    cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Install or uninstall Local AI Control on any Linux distribution.

Options:
  --user          Install for the current user in ~/.local (default; no root needed for app files)
  --system        Install system-wide in /usr/local (requires root/sudo)
  --prefix DIR    Install into a custom prefix (DIR/bin, DIR/share/local-ai-control, ...)
  --venv          Always install Python dependencies into an isolated virtual environment
  --no-deps       Do not install OS packages via the distribution package manager
  --no-desktop    Do not install the .desktop application menu entry
  --uninstall     Uninstall Local AI Control from the target location
  -y, --yes       Run package manager commands non-interactively
  -h, --help      Show this help message and exit

Examples:
  ./install.sh                    # Per-user install (recommended)
  ./install.sh --venv             # Per-user install using an isolated Python venv
  ./install.sh --system           # System-wide install into /usr/local
  ./install.sh --uninstall        # Remove per-user installation
EOF
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --user)
                MODE="user"
                ;;
            --system)
                MODE="system"
                ;;
            --prefix)
                [[ $# -ge 2 ]] || die "--prefix requires a directory argument"
                MODE="prefix"
                CUSTOM_PREFIX="$2"
                shift
                ;;
            --prefix=*)
                MODE="prefix"
                CUSTOM_PREFIX="${1#*=}"
                ;;
            --venv)
                FORCE_VENV=1
                ;;
            --no-deps)
                SKIP_DEPS=1
                ;;
            --no-desktop)
                SKIP_DESKTOP=1
                ;;
            --uninstall)
                UNINSTALL=1
                ;;
            -y|--yes)
                ASSUME_YES=1
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                die "Unknown option: $1 (try --help)"
                ;;
        esac
        shift
    done
}

resolve_paths() {
    case "$MODE" in
        user)
            BIN_DIR="${HOME}/.local/bin"
            DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
            APP_DIR="${DATA_HOME}/${APP_ID}"
            APPS_DIR="${DATA_HOME}/applications"
            NEED_ROOT_FOR_FILES=0
            ;;
        system)
            BIN_DIR="/usr/local/bin"
            APP_DIR="/usr/local/share/${APP_ID}"
            APPS_DIR="/usr/local/share/applications"
            NEED_ROOT_FOR_FILES=1
            ;;
        prefix)
            [[ -n "$CUSTOM_PREFIX" ]] || die "Empty --prefix path"
            CUSTOM_PREFIX="${CUSTOM_PREFIX%/}"
            BIN_DIR="${CUSTOM_PREFIX}/bin"
            APP_DIR="${CUSTOM_PREFIX}/share/${APP_ID}"
            APPS_DIR="${CUSTOM_PREFIX}/share/applications"
            if [[ -w "$CUSTOM_PREFIX" ]] || [[ ! -e "$CUSTOM_PREFIX" && -w "$(dirname -- "$CUSTOM_PREFIX")" ]]; then
                NEED_ROOT_FOR_FILES=0
            else
                NEED_ROOT_FOR_FILES=1
            fi
            ;;
    esac
    LAUNCHER_BIN="${BIN_DIR}/${APP_ID}"
    DESKTOP_FILE="${APPS_DIR}/${APP_ID}.desktop"
}

run_as_root() {
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    elif command -v doas >/dev/null 2>&1; then
        doas "$@"
    elif command -v pkexec >/dev/null 2>&1; then
        pkexec "$@"
    else
        die "Administrator privileges are required to run: $* (install sudo/doas or re-run as root)"
    fi
}

run_file_op() {
    if [[ "$NEED_ROOT_FOR_FILES" -eq 1 ]]; then
        run_as_root "$@"
    else
        "$@"
    fi
}

detect_distro() {
    DISTRO_NAME="Linux"
    DISTRO_ID="unknown"
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        DISTRO_NAME="${PRETTY_NAME:-${NAME:-Linux}}"
        DISTRO_ID="${ID:-unknown}"
    fi

    PKG_MGR="none"
    if [[ -f /run/ostree-booted ]] && command -v rpm-ostree >/dev/null 2>&1; then
        PKG_MGR="ostree"
    elif [[ "$DISTRO_ID" == "nixos" ]]; then
        PKG_MGR="nix"
    elif command -v apt-get >/dev/null 2>&1; then
        PKG_MGR="apt"
    elif command -v pacman >/dev/null 2>&1; then
        PKG_MGR="pacman"
    elif command -v dnf >/dev/null 2>&1; then
        PKG_MGR="dnf"
    elif command -v yum >/dev/null 2>&1; then
        PKG_MGR="yum"
    elif command -v zypper >/dev/null 2>&1; then
        PKG_MGR="zypper"
    elif command -v apk >/dev/null 2>&1; then
        PKG_MGR="apk"
    elif command -v xbps-install >/dev/null 2>&1; then
        PKG_MGR="xbps"
    elif command -v emerge >/dev/null 2>&1; then
        PKG_MGR="portage"
    fi
}

python_has_deps() {
    local py="$1"
    command -v "$py" >/dev/null 2>&1 || return 1
    "$py" -c 'import PySide6, psutil' >/dev/null 2>&1
}

python_version_ok() {
    local py="$1"
    command -v "$py" >/dev/null 2>&1 || return 1
    "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1
}

install_system_deps() {
    local yes_flag=()
    info "Detected OS: ${DISTRO_NAME} (package manager: ${PKG_MGR})"

    case "$PKG_MGR" in
        apt)
            [[ "$ASSUME_YES" -eq 1 ]] && yes_flag=(-y)
            info "Installing Python 3, venv/pip, and Qt6 runtime libraries via apt..."
            run_as_root apt-get update
            run_as_root apt-get install "${yes_flag[@]}" \
                python3 python3-venv python3-pip \
                libegl1 libxkbcommon0 libdbus-1-3 libfontconfig1
            # Package names vary across Debian/Ubuntu releases; install best-effort extras.
            run_as_root apt-get install "${yes_flag[@]}" libxcb-cursor0 2>/dev/null || true
            run_as_root apt-get install "${yes_flag[@]}" libgl1 2>/dev/null \
                || run_as_root apt-get install "${yes_flag[@]}" libgl1-mesa-glx 2>/dev/null || true
            ;;
        pacman)
            [[ "$ASSUME_YES" -eq 1 ]] && yes_flag=(--noconfirm)
            info "Installing Python 3, PySide6, and psutil via pacman..."
            run_as_root pacman -Sy --needed "${yes_flag[@]}" python pyside6 python-psutil
            ;;
        dnf|yum)
            [[ "$ASSUME_YES" -eq 1 ]] && yes_flag=(-y)
            info "Installing Python 3 and dependencies via ${PKG_MGR}..."
            if ! run_as_root "$PKG_MGR" install "${yes_flag[@]}" python3 python3-psutil python3-pyside6; then
                warn "Native python3-pyside6 package unavailable; installing venv + Qt6 runtime libs instead."
                run_as_root "$PKG_MGR" install "${yes_flag[@]}" \
                    python3 python3-pip libxkbcommon mesa-libEGL dbus-libs fontconfig
                run_as_root "$PKG_MGR" install "${yes_flag[@]}" xcb-util-cursor 2>/dev/null || true
            fi
            ;;
        zypper)
            local zyp_flags=()
            [[ "$ASSUME_YES" -eq 1 ]] && zyp_flags=(--non-interactive)
            info "Installing Python 3 and dependencies via zypper..."
            if ! run_as_root zypper "${zyp_flags[@]}" install python3 python3-psutil python3-pyside6; then
                warn "Native python3-pyside6 package unavailable; installing venv + Qt6 runtime libs instead."
                run_as_root zypper "${zyp_flags[@]}" install \
                    python3 python3-pip libxkbcommon0 Mesa-libEGL1 libdbus-1-3 fontconfig
                run_as_root zypper "${zyp_flags[@]}" install libxcb-cursor0 2>/dev/null || true
            fi
            ;;
        apk)
            info "Installing Python 3 and dependencies via apk..."
            run_as_root apk add --no-cache python3 py3-pip py3-psutil || true
            run_as_root apk add --no-cache py3-pyside6 2>/dev/null \
                || run_as_root apk add --no-cache mesa-egl libxkbcommon dbus-libs fontconfig 2>/dev/null || true
            ;;
        xbps)
            [[ "$ASSUME_YES" -eq 1 ]] && yes_flag=(-y)
            info "Installing Python 3 and dependencies via xbps-install..."
            run_as_root xbps-install -S "${yes_flag[@]}" \
                python3 python3-pip python3-psutil libxkbcommon mesa-dri xcb-util-cursor fontconfig
            ;;
        ostree)
            warn "Immutable OSTree system detected; skipping system package install and using Python venv."
            ;;
        nix)
            warn "NixOS detected; ensure python3, PySide6, and psutil are available in your environment or nix-shell."
            ;;
        portage)
            warn "Gentoo detected; ensure dev-lang/python, dev-python/pyside, and dev-python/psutil are emerged, or let venv install them."
            ;;
        *)
            warn "No supported package manager detected; will use existing python3 + virtual environment."
            ;;
    esac
}

refresh_desktop_caches() {
    if command -v update-desktop-database >/dev/null 2>&1; then
        if [[ "$NEED_ROOT_FOR_FILES" -eq 1 ]]; then
            run_as_root update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
        else
            update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
        fi
    fi
    if [[ "$NEED_ROOT_FOR_FILES" -eq 0 ]]; then
        if command -v kbuildsycoca6 >/dev/null 2>&1; then
            kbuildsycoca6 >/dev/null 2>&1 || true
        elif command -v kbuildsycoca5 >/dev/null 2>&1; then
            kbuildsycoca5 >/dev/null 2>&1 || true
        fi
    fi
}

do_uninstall() {
    info "Uninstalling ${APP_NAME} (${MODE} mode)..."
    local removed=0
    if [[ -e "$LAUNCHER_BIN" || -L "$LAUNCHER_BIN" ]]; then
        run_file_op rm -f "$LAUNCHER_BIN"
        ok "Removed launcher: $LAUNCHER_BIN"
        removed=1
    fi
    if [[ -e "$DESKTOP_FILE" || -L "$DESKTOP_FILE" ]]; then
        run_file_op rm -f "$DESKTOP_FILE"
        ok "Removed desktop entry: $DESKTOP_FILE"
        removed=1
    fi
    if [[ -d "$APP_DIR" ]]; then
        run_file_op rm -rf "$APP_DIR"
        ok "Removed application directory: $APP_DIR"
        removed=1
    fi
    refresh_desktop_caches
    if [[ "$removed" -eq 0 ]]; then
        warn "Nothing found to uninstall at ${APP_DIR} or ${LAUNCHER_BIN}."
    else
        ok "${APP_NAME} has been uninstalled."
    fi
}

setup_venv() {
    local venv_dir="${APP_DIR}/venv"
    local venv_flags=()
    if [[ "$FORCE_VENV" -eq 0 ]]; then
        # Reuse already-installed distro packages (e.g., psutil) when available.
        venv_flags=(--system-site-packages)
    fi

    info "Creating Python virtual environment at ${venv_dir}..."
    if [[ "$NEED_ROOT_FOR_FILES" -eq 1 ]]; then
        run_as_root python3 -m venv "${venv_flags[@]}" "$venv_dir" \
            || die "Failed to create venv. Make sure python3-venv is installed for your distro."
        info "Installing Python dependencies (PySide6, psutil) into virtual environment..."
        run_as_root "${venv_dir}/bin/python" -m pip install --upgrade pip >/dev/null 2>&1 || true
        run_as_root "${venv_dir}/bin/python" -m pip install -r "${APP_DIR}/requirements.txt"
    else
        python3 -m venv "${venv_flags[@]}" "$venv_dir" \
            || die "Failed to create venv. Make sure python3-venv is installed for your distro."
        info "Installing Python dependencies (PySide6, psutil) into virtual environment..."
        "${venv_dir}/bin/python" -m pip install --upgrade pip >/dev/null 2>&1 || true
        "${venv_dir}/bin/python" -m pip install -r "${APP_DIR}/requirements.txt"
    fi
    PYTHON_BIN="${venv_dir}/bin/python"
}

do_install() {
    [[ -f "${SCRIPT_DIR}/ai_control.py" ]] || die "ai_control.py not found in ${SCRIPT_DIR}"
    [[ -f "${SCRIPT_DIR}/requirements.txt" ]] || die "requirements.txt not found in ${SCRIPT_DIR}"

    detect_distro
    info "Installing ${APP_NAME} (${MODE} mode)..."

    # Step 1: Ensure Python 3 + dependencies
    local need_sys_deps=0
    if ! command -v python3 >/dev/null 2>&1; then
        need_sys_deps=1
    elif [[ "$FORCE_VENV" -eq 0 ]] && ! python_has_deps python3; then
        need_sys_deps=1
    elif [[ "$FORCE_VENV" -eq 1 ]]; then
        if ! python3 -m venv --help >/dev/null 2>&1; then
            need_sys_deps=1
        fi
    fi

    if [[ "$need_sys_deps" -eq 1 && "$SKIP_DEPS" -eq 0 ]]; then
        install_system_deps
    fi

    command -v python3 >/dev/null 2>&1 || die "python3 is not installed. Install Python 3.9+ and re-run."
    if ! python_version_ok python3; then
        die "Python 3.9 or newer is required (found: $(python3 --version 2>&1))."
    fi

    # Step 2: Copy application files
    run_file_op mkdir -p "$APP_DIR" "$BIN_DIR"
    run_file_op install -m 0755 "${SCRIPT_DIR}/ai_control.py" "${APP_DIR}/ai_control.py"
    run_file_op install -m 0644 "${SCRIPT_DIR}/requirements.txt" "${APP_DIR}/requirements.txt"

    # Step 3: Select system Python or create isolated venv
    if [[ "$FORCE_VENV" -eq 0 ]] && python_has_deps python3; then
        PYTHON_BIN="$(command -v python3)"
        ok "Using system Python (${PYTHON_BIN}) with installed PySide6 and psutil."
    else
        setup_venv
    fi

    # Verify imports
    if ! python_has_deps "$PYTHON_BIN"; then
        die "Verification failed: ${PYTHON_BIN} cannot import PySide6 and psutil."
    fi

    # Step 4: Install CLI wrapper
    local tmp_launcher
    tmp_launcher="$(mktemp)"
    TMP_FILES+=("$tmp_launcher")
    cat >"$tmp_launcher" <<EOF
#!/usr/bin/env sh
exec "${PYTHON_BIN}" "${APP_DIR}/ai_control.py" "\$@"
EOF
    run_file_op install -m 0755 "$tmp_launcher" "$LAUNCHER_BIN"
    ok "Installed executable: ${LAUNCHER_BIN}"

    # Step 5: Install .desktop menu launcher
    if [[ "$SKIP_DESKTOP" -eq 0 ]]; then
        run_file_op mkdir -p "$APPS_DIR"
        local tmp_desktop desktop_exec
        tmp_desktop="$(mktemp)"
        TMP_FILES+=("$tmp_desktop")
        if [[ "$LAUNCHER_BIN" == *" "* ]]; then
            desktop_exec="\"${LAUNCHER_BIN}\""
        else
            desktop_exec="${LAUNCHER_BIN}"
        fi
        if [[ -f "${SCRIPT_DIR}/packaging/${APP_ID}.desktop.in" ]]; then
            "$PYTHON_BIN" -c '
import sys
tmpl, dst, val = sys.argv[1], sys.argv[2], sys.argv[3]
with open(tmpl, "r", encoding="utf-8") as f:
    data = f.read()
with open(dst, "w", encoding="utf-8") as f:
    f.write(data.replace("@EXEC@", val))
' "${SCRIPT_DIR}/packaging/${APP_ID}.desktop.in" "$tmp_desktop" "$desktop_exec"
        else
            cat >"$tmp_desktop" <<EOF
[Desktop Entry]
Type=Application
Name=${APP_NAME}
GenericName=AI service manager
Comment=Start and stop local AI services (llama.cpp, OpenClaw, Ollama) and clean up leftover GPU/RAM use
Exec=${desktop_exec}
Icon=preferences-system-performance
Terminal=false
Categories=System;Monitor;
Keywords=llama;ollama;openclaw;gpu;vram;ai;llm;
StartupNotify=true
StartupWMClass=${APP_ID}
EOF
        fi
        run_file_op install -m 0644 "$tmp_desktop" "$DESKTOP_FILE"
        refresh_desktop_caches
        ok "Installed application launcher: ${DESKTOP_FILE}"
    fi

    # Step 6: Smoke check
    info "Running self-check (${LAUNCHER_BIN} --version)..."
    "$LAUNCHER_BIN" --version

    local uninstall_cmd="./uninstall.sh"
    if [[ "$MODE" == "system" ]]; then
        uninstall_cmd="./uninstall.sh --system"
    elif [[ "$MODE" == "prefix" ]]; then
        uninstall_cmd="./uninstall.sh --prefix ${CUSTOM_PREFIX}"
    fi

    printf '\n%s%s installed successfully!%s\n' "$C_BOLD$C_GREEN" "$APP_NAME" "$C_RESET"
    printf '  Run from terminal : %s\n' "$LAUNCHER_BIN"
    printf '  Quick diagnostics : %s --check\n' "$LAUNCHER_BIN"
    if [[ "$SKIP_DESKTOP" -eq 0 ]]; then
        printf '  Desktop menu      : Search for "%s"\n' "$APP_NAME"
    fi
    printf '  Uninstall anytime : %s\n' "$uninstall_cmd"

    if [[ ":$PATH:" != *":${BIN_DIR}:"* ]]; then
        printf '\n'
        warn "${BIN_DIR} is not currently in your PATH."
        warn "Add this line to ~/.bashrc or ~/.zshrc so you can run '${APP_ID}' directly:"
        # shellcheck disable=SC2016
        printf '  export PATH="%s:$PATH"\n' "$BIN_DIR"
    fi
}

main() {
    parse_args "$@"
    resolve_paths
    if [[ "$UNINSTALL" -eq 1 ]]; then
        do_uninstall
    else
        do_install
    fi
}

main "$@"
