#!/usr/bin/env bash
set -euo pipefail

LABEL="ai.100yen.resource-hog-watcher"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="${SCRIPT_DIR}/agent-resource-hog-watcher.py"
STATE_DIR="${HOME}/.agent-resource-hog-watcher"
INSTALLED_SCRIPT="${STATE_DIR}/bin/agent-resource-hog-watcher.py"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="${STATE_DIR}/logs"
ARCHIVE_DIR="${STATE_DIR}/archive/launchagents"

usage() {
  cat <<USAGE
Usage: $0 <command>

Commands:
  plist      Print the LaunchAgent plist to stdout.
  install    Write and load the LaunchAgent. Live mutation; requires --yes.
  unload     Unload the LaunchAgent but keep the plist. Live mutation; requires --yes.
  uninstall  Unload and archive the plist. Live mutation; requires --yes.
  status     Print plist/process/latest watcher status without launchctl.
  logs       Tail watcher logs.

Live mutation commands should be run only after explicit same-turn approval.
Generated LaunchAgents default to dry-run/observe mode. Set ARMED=1 only when
you intentionally want live termination behavior.
Set MAX_TIER, INTERVAL_SECONDS, BUNDLE_COOLDOWN_SECONDS, and MIN_BUNDLE_RSS_MB to tune generated plist defaults.
USAGE
}

cmd="${1:-}"
ack="${2:-}"

require_live_ack() {
  if [[ "${ack}" != "--yes" && "${MEMORY_PRESSURE_BREAKER_APPROVED:-}" != "1" ]]; then
    echo "Refusing live mutation without --yes or MEMORY_PRESSURE_BREAKER_APPROVED=1" >&2
    echo "This writes/loads ${PLIST} and uses launchctl." >&2
    exit 3
  fi
}

print_plist() {
  local script_path="${1}"
  local args=(
    --print-plist
    --interval "${INTERVAL_SECONDS:-2}"
    --max-tier "${MAX_TIER:-2}"
    --bundle-cooldown-seconds "${BUNDLE_COOLDOWN_SECONDS:-600}"
    --min-bundle-rss-mb "${MIN_BUNDLE_RSS_MB:-512}"
  )
  if [[ "${ARMED:-0}" == "1" ]]; then
    args+=(--armed)
  else
    args+=(--dry-run)
  fi
  /usr/bin/python3 "${script_path}" "${args[@]}"
}

case "${cmd}" in
  plist)
    print_plist "${SCRIPT}"
    ;;
  install)
    require_live_ack
    mkdir -p "${HOME}/Library/LaunchAgents" "${LOG_DIR}" "${STATE_DIR}/bin"
    cp "${SCRIPT}" "${INSTALLED_SCRIPT}"
    chmod 755 "${INSTALLED_SCRIPT}"
    print_plist "${INSTALLED_SCRIPT}" > "${PLIST}"
    /usr/bin/plutil -lint "${PLIST}"
    /bin/launchctl unload "${PLIST}" >/dev/null 2>&1 || true
    /bin/launchctl load "${PLIST}"
    /bin/launchctl start "${LABEL}" || true
    echo "Installed ${LABEL}"
    ;;
  unload)
    require_live_ack
    /bin/launchctl unload "${PLIST}" >/dev/null 2>&1 || true
    echo "Unloaded ${LABEL}"
    ;;
  uninstall)
    require_live_ack
    /bin/launchctl unload "${PLIST}" >/dev/null 2>&1 || true
    if [[ -f "${PLIST}" ]]; then
      mkdir -p "${ARCHIVE_DIR}"
      stamp="$(date +%Y%m%dT%H%M%S)"
      mv "${PLIST}" "${ARCHIVE_DIR}/${LABEL}.${stamp}.plist"
      echo "Archived plist to ${ARCHIVE_DIR}/${LABEL}.${stamp}.plist"
    else
      echo "No plist found at ${PLIST}"
    fi
    ;;
  status)
    if [[ -f "${PLIST}" ]]; then
      echo "plist: ${PLIST}"
    else
      echo "plist: not installed"
    fi
    pgrep -fl "agent-resource-hog-watcher.py" || true
    if [[ -f "${LOG_DIR}/resource-hog-watcher.status.json" ]]; then
      cat "${LOG_DIR}/resource-hog-watcher.status.json"
    fi
    ;;
  logs)
    tail -n 80 "${LOG_DIR}/resource-hog-watcher.log" 2>/dev/null || true
    tail -n 40 "${LOG_DIR}/resource-hog-watcher.stderr.log" 2>/dev/null || true
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
