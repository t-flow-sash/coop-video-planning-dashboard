#!/usr/bin/env bash
set -Eeuo pipefail
purge=false
if [[ "${1:-}" == --purge-state ]]; then purge=true; shift; fi
(($# == 0)) || { echo "Usage: $0 [--purge-state]" >&2; exit 64; }
[[ $EUID -eq 0 ]] || { echo "uninstall requires root" >&2; exit 1; }
stop_installed_units() {
  local unit load active
  for unit in due-confirmation-fixture-shadow.timer due-confirmation-fixture-shadow.service; do
    load="$(systemctl show --property=LoadState --value "$unit")"
    case "$load" in
      not-found) ;;
      loaded)
        if [[ "$unit" == *.timer ]]; then
          systemctl disable --now "$unit"
        else
          systemctl stop "$unit"
        fi
        ;;
      *) echo "unexpected LoadState=$load for $unit" >&2; exit 1 ;;
    esac
    active="$(systemctl show --property=ActiveState --value "$unit")"
    [[ "$active" == inactive ]] || {
      [[ "$unit" == *.timer ]] && echo "fixture timer remains active" >&2
      [[ "$unit" == *.service ]] && echo "fixture service remains active" >&2
      exit 1
    }
  done
}
stop_installed_units
containers="$(docker ps -aq --filter label=com.tflow.coop.due-confirmation=fixture-shadow)"
if [[ -n "$containers" ]]; then
  echo "fixture-owned container still exists after service stop" >&2
  exit 1
fi
rm -f -- /etc/coop-due-confirmation/fixture-shadow.enabled
rm -f -- /etc/systemd/system/due-confirmation-fixture-shadow.service \
  /etc/systemd/system/due-confirmation-fixture-shadow.timer
rm -rf -- /usr/local/libexec/coop-due-confirmation /usr/local/share/doc/coop-due-confirmation
rm -rf -- /etc/coop-due-confirmation
systemctl daemon-reload
systemctl reset-failed due-confirmation-fixture-shadow.service >/dev/null 2>&1 || true
if $purge; then
  rm -rf -- /var/lib/coop-due-confirmation
else
  echo "State preserved at /var/lib/coop-due-confirmation (use --purge-state for explicit deletion)."
fi
