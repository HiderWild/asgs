#!/usr/bin/env bash
# Start the ASGS read-only product workbench or manage its autostart service.
#
# Thin wrapper over the native `asgs-workspace` CLI. It maps the flag interface
# to the equivalent subcommands, passes every extra argument through untouched,
# and prints a readable summary of the JSON result via
# scripts/format_asgs_output.py (stdin, stderr and the exit code are preserved).
#
#   start.sh                    -> asgs-workspace start
#   start.sh --background       -> asgs-workspace start
#   start.sh --foreground       -> asgs-workspace start
#                                  (ASGS has no separate interactive foreground
#                                  server; the API and UI always run as detached
#                                  loopback services)
#   start.sh --install-service  -> asgs-workspace install-service
#   start.sh --uninstall-service -> asgs-workspace uninstall-service
#   start.sh --status           -> asgs-workspace status
#   start.sh --service-run ...  -> asgs-workspace service-run ...
#   start.sh <subcommand> [args] -> asgs-workspace <subcommand> [args]
#
# The repository root is the script's directory; --project-root defaults to it
# for start/install/uninstall/service-run unless an explicit one is given.
#
# The autostart service is registered with the internal `service-run` entry and
# never invokes `--foreground`.
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

venv_bin=""
if [[ -x "$root/.venv/bin/asgs-workspace" ]]; then
    venv_bin="$root/.venv/bin/asgs-workspace"
elif [[ -x "$root/.venv/Scripts/asgs-workspace.exe" ]]; then
    venv_bin="$root/.venv/Scripts/asgs-workspace.exe"
fi

formatter_python=""
if [[ -x "$root/.venv/Scripts/python.exe" ]]; then
    formatter_python="$root/.venv/Scripts/python.exe"
elif [[ -x "$root/.venv/bin/python3" ]]; then
    formatter_python="$root/.venv/bin/python3"
fi
if [[ -z "$formatter_python" ]]; then
    formatter_python="python3"
fi
formatter="$root/scripts/format_asgs_output.py"

asgs() {
    if [[ -n "$venv_bin" ]]; then
        ( cd "$root" && "$venv_bin" "$@" 2>&1 | "$formatter_python" "$formatter" )
    else
        ( cd "$root" && uv run asgs-workspace "$@" 2>&1 | "$formatter_python" "$formatter" )
    fi
}

has_project_root=false
for arg in "$@"; do
    if [[ "$arg" == "--project-root" ]]; then
        has_project_root=true
        break
    fi
done

with_default_project_root() {
    if [[ "$has_project_root" == "true" ]]; then
        asgs "$@"
    else
        asgs "$@" --project-root "$root"
    fi
}

mode="${1:---background}"
shift 2>/dev/null || true

case "$mode" in
    --install-service)
        with_default_project_root install-service "$@"
        ;;
    --uninstall-service)
        with_default_project_root uninstall-service "$@"
        ;;
    --status)
        asgs status "$@"
        ;;
    --service-run)
        with_default_project_root service-run "$@"
        ;;
    --background)
        with_default_project_root start "$@"
        ;;
    --foreground)
        with_default_project_root start "$@"
        ;;
    --help|-h)
        cat <<'EOF'
usage: start.sh [--install-service|--uninstall-service|--status|--service-run|--background|--foreground] [args...]
       start.sh <asgs-workspace-subcommand> [args...]

  default / --background   start the background workbench
  --foreground             alias of start (ASGS has no separate foreground server)
  --install-service        register the autostart service
  --uninstall-service      stop and remove the autostart service
  --status                 read instance and service state
  --service-run            (internal) supervised service entry
EOF
        ;;
    *)
        asgs "$mode" "$@"
        ;;
esac
