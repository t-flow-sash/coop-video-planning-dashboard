#!/usr/bin/env bash
set -Eeuo pipefail
[[ $EUID -eq 0 ]] || { echo "enable requires root" >&2; exit 1; }
verified=/var/lib/coop-due-confirmation/verified-at
count_file=/var/lib/coop-due-confirmation/fixture-success-count
[[ -s "$verified" ]] || { echo "verified-at is missing; run two manual fixture polls and verify.sh --record" >&2; exit 1; }
count="$(<"$count_file")"
[[ "$count" =~ ^[0-9]+$ && "$count" -ge 2 ]] || { echo "fixture-success-count must be at least 2" >&2; exit 1; }
install -o root -g root -m 0600 /dev/null /etc/coop-due-confirmation/fixture-shadow.enabled
systemctl enable --now due-confirmation-fixture-shadow.timer
systemctl is-enabled --quiet due-confirmation-fixture-shadow.timer
systemctl is-active --quiet due-confirmation-fixture-shadow.timer
printf 'Fixture-only sendless timer enabled; no live service is installed.\n'
