#!/usr/bin/env bash
set -euo pipefail

# Block Bench setup script
# Installs system dependencies, downloads block_bench.py if needed, and sets up .venv.

REPO_RAW="https://raw.githubusercontent.com/ultran1te/block-bench/main"
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
else
    SCRIPT_DIR="$PWD"
fi
VENV_DIR="${SCRIPT_DIR}/.venv"
INSTALL_PG=true

# Colors (disabled when stdout is not a TTY or NO_COLOR is set)
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
    BOLD=$'\033[1m'
    DIM=$'\033[2m'
    RED=$'\033[31m'
    GREEN=$'\033[32m'
    YELLOW=$'\033[33m'
    CYAN=$'\033[36m'
    RESET=$'\033[0m'
else
    BOLD="" DIM="" RED="" GREEN="" YELLOW="" CYAN="" RESET=""
fi

info()  { printf '%s==>%s %s\n' "${CYAN}${BOLD}" "${RESET}" "$*"; }
ok()    { printf '%s[ok]%s %s\n' "${GREEN}${BOLD}" "${RESET}" "$*"; }
warn()  { printf '%s[warn]%s %s\n' "${YELLOW}${BOLD}" "${RESET}" "$*" >&2; }
err()   { printf '%s[error]%s %s\n' "${RED}${BOLD}" "${RESET}" "$*" >&2; }
die()   { err "$*"; exit 1; }

usage() {
    cat <<EOF
Usage: block-setup.sh [options]

Install system dependencies and create the Python .venv for block-bench.

Options:
  --no-pg, --raw-only   Skip installing/starting PostgreSQL (for --type raw only)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-pg|--raw-only)
            INSTALL_PG=false
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            err "Unknown option: $1"
            usage >&2
            exit 1
            ;;
    esac
done

# Ensure Linux
if [[ "$(uname -s)" != "Linux" ]]; then
    die "block-setup.sh is for Linux hosts. (You can still run 'block_bench.py --report' anywhere with a Python .venv and requirements.txt.)"
fi

# Privilege helper (safe under `set -u` on all bash versions)
if [[ "${EUID}" -ne 0 ]] && ! command -v sudo >/dev/null 2>&1; then
    die "This script needs root privileges to install packages. Run as root or install sudo."
fi

run_root() {
    if [[ "${EUID}" -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

run_as_postgres() {
    if [[ "${EUID}" -eq 0 ]]; then
        su - postgres -s /bin/sh -c "$*"
    else
        sudo -u postgres "$@"
    fi
}

# Detect distro info for display
DISTRO_NAME="Linux"
if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    DISTRO_NAME="${PRETTY_NAME:-${NAME:-Linux}}"
fi

# Detect package manager
PKG_MGR=""
for mgr in apt-get dnf yum pacman zypper apk; do
    if command -v "$mgr" >/dev/null 2>&1; then
        PKG_MGR="$mgr"
        break
    fi
done

[[ -n "$PKG_MGR" ]] || die "Unsupported distro (${DISTRO_NAME}): no supported package manager found (apt-get, dnf, yum, pacman, zypper, apk)."

info "Detected ${BOLD}${DISTRO_NAME}${RESET} (package manager: ${PKG_MGR})"

install_packages_apt() {
    local pkgs=(fio sysstat python3 python3-venv python3-pip)
    local opt_pkgs=(bpftrace)
    if [[ "$INSTALL_PG" == true ]]; then
        pkgs+=(postgresql postgresql-contrib)
    fi

    info "Updating apt package index..."
    run_root apt-get update -qq

    info "Installing packages: ${pkgs[*]}"
    run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${pkgs[@]}"

    info "Installing optional eBPF tracer: ${opt_pkgs[*]}"
    if ! run_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${opt_pkgs[@]}"; then
        warn "Could not install bpftrace. block_bench.py will still work (eBPF tracing will be skipped)."
    fi

    if [[ "$INSTALL_PG" == true ]] && command -v systemctl >/dev/null 2>&1; then
        run_root systemctl enable --now postgresql >/dev/null 2>&1 || true
    fi
}

install_packages_rpm() {
    local mgr="$1"
    local pkgs=(fio sysstat python3 python3-pip)
    if [[ "$INSTALL_PG" == true ]]; then
        pkgs+=(postgresql-server postgresql-contrib)
    fi

    info "Installing packages via ${mgr}: ${pkgs[*]}"
    run_root "$mgr" install -y "${pkgs[@]}"

    info "Installing optional eBPF tracer: bpftrace"
    if ! run_root "$mgr" install -y bpftrace; then
        warn "Could not install bpftrace (on RHEL/Rocky/Alma you may need EPEL). block_bench.py will still work without eBPF."
    fi

    if [[ "$INSTALL_PG" == true ]]; then
        if [[ ! -f /var/lib/pgsql/data/PG_VERSION ]]; then
            if command -v postgresql-setup >/dev/null 2>&1; then
                info "Initializing PostgreSQL data directory..."
                run_root postgresql-setup --initdb
            elif [[ -x /usr/bin/postgresql-setup ]]; then
                info "Initializing PostgreSQL data directory..."
                run_root /usr/bin/postgresql-setup --initdb
            fi
        fi
        if command -v systemctl >/dev/null 2>&1; then
            run_root systemctl enable --now postgresql >/dev/null 2>&1 || true
        fi
    fi
}

install_packages_pacman() {
    local pkgs=(fio sysstat python python-pip)
    if [[ "$INSTALL_PG" == true ]]; then
        pkgs+=(postgresql)
    fi

    info "Installing packages via pacman: ${pkgs[*]}"
    run_root pacman -Sy --noconfirm --needed "${pkgs[@]}"

    info "Installing optional eBPF tracer: bpftrace"
    if ! run_root pacman -S --noconfirm --needed bpftrace; then
        warn "Could not install bpftrace. block_bench.py will still work without eBPF."
    fi

    if [[ "$INSTALL_PG" == true ]]; then
        if [[ ! -f /var/lib/postgres/data/PG_VERSION ]]; then
            info "Initializing PostgreSQL data directory..."
            run_as_postgres initdb -D /var/lib/postgres/data
        fi
        if command -v systemctl >/dev/null 2>&1; then
            run_root systemctl enable --now postgresql >/dev/null 2>&1 || true
        fi
    fi
}

install_packages_zypper() {
    local pkgs=(fio sysstat python3 python3-pip)
    if [[ "$INSTALL_PG" == true ]]; then
        pkgs+=(postgresql-server postgresql-contrib)
    fi

    info "Installing packages via zypper: ${pkgs[*]}"
    run_root zypper --non-interactive install --no-recommends "${pkgs[@]}"

    info "Installing optional eBPF tracer: bpftrace"
    if ! run_root zypper --non-interactive install --no-recommends bpftrace; then
        warn "Could not install bpftrace. block_bench.py will still work without eBPF."
    fi

    if [[ "$INSTALL_PG" == true ]] && command -v systemctl >/dev/null 2>&1; then
        run_root systemctl enable --now postgresql >/dev/null 2>&1 || true
    fi
}

install_packages_apk() {
    local pkgs=(fio sysstat python3 py3-pip)
    if [[ "$INSTALL_PG" == true ]]; then
        pkgs+=(postgresql postgresql-contrib)
        warn "Alpine does not use systemd; '--type pg' restarts require systemd (raw mode works normally)."
    fi

    info "Installing packages via apk: ${pkgs[*]}"
    run_root apk add --no-cache "${pkgs[@]}"

    if ! run_root apk add --no-cache bpftrace 2>/dev/null; then
        warn "Could not install bpftrace on Alpine. block_bench.py will still work without eBPF."
    fi
}

case "$PKG_MGR" in
    apt-get) install_packages_apt ;;
    dnf|yum) install_packages_rpm "$PKG_MGR" ;;
    pacman)  install_packages_pacman ;;
    zypper)  install_packages_zypper ;;
    apk)     install_packages_apk ;;
esac

# Verify Python 3.10+
PYTHON_BIN="$(command -v python3 || true)"
[[ -n "$PYTHON_BIN" ]] || die "python3 not found after package installation."

if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    PY_VER="$("$PYTHON_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
    die "Python 3.10+ is required (found ${PY_VER})."
fi

# Fetch block_bench.py if running standalone via curl | bash
if [[ ! -f "${SCRIPT_DIR}/block_bench.py" ]]; then
    info "Downloading block_bench.py to ${SCRIPT_DIR}..."
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "${REPO_RAW}/block_bench.py" -o "${SCRIPT_DIR}/block_bench.py"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "${SCRIPT_DIR}/block_bench.py" "${REPO_RAW}/block_bench.py"
    else
        die "Neither curl nor wget found to download block_bench.py."
    fi
    chmod +x "${SCRIPT_DIR}/block_bench.py"
fi

# Create & populate virtual environment
info "Setting up Python virtual environment in ${VENV_DIR}..."
"$PYTHON_BIN" -m venv "$VENV_DIR"

"${VENV_DIR}/bin/pip" install --quiet --upgrade pip
if [[ -f "${SCRIPT_DIR}/requirements.txt" ]]; then
    "${VENV_DIR}/bin/pip" install --quiet -r "${SCRIPT_DIR}/requirements.txt"
else
    "${VENV_DIR}/bin/pip" install --quiet "rich>=13.0.0" "plotext>=5.2.0,<6.0.0"
fi

# Summary
echo
ok "${BOLD}Setup complete!${RESET}"
printf '  %s%-12s%s %s\n' "$DIM" "python:" "$RESET" "$("${VENV_DIR}/bin/python" --version 2>&1)"
printf '  %s%-12s%s %s\n' "$DIM" "fio:" "$RESET" "$(fio --version 2>/dev/null || echo 'not found')"
printf '  %s%-12s%s %s\n' "$DIM" "bpftrace:" "$RESET" "$(bpftrace --version 2>/dev/null || echo 'not installed (optional)')"
if [[ "$INSTALL_PG" == true ]]; then
    printf '  %s%-12s%s %s\n' "$DIM" "pgbench:" "$RESET" "$(pgbench --version 2>/dev/null || echo 'not found')"
fi

echo
printf '%sNext steps:%s\n' "${BOLD}" "${RESET}"
printf '  sudo %s %s --help\n' ".venv/bin/python" "block_bench.py"
printf '  sudo %s %s --device /dev/sdb\n' ".venv/bin/python" "block_bench.py"
if [[ "$INSTALL_PG" == true ]]; then
    printf '  sudo %s %s --type all --device /dev/sdb --runtime 30\n' ".venv/bin/python" "block_bench.py"
fi
