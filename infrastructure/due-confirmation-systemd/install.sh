#!/usr/bin/env bash
set -Eeuo pipefail

root=/
image_id=""
source_revision=""
usage() { echo "Usage: $0 [--root DIR] --image-id sha256:<64-hex> --source-revision <40-hex>" >&2; }
while (($#)); do
  case "$1" in
    --root) root="${2:-}"; shift 2 ;;
    --image-id) image_id="${2:-}"; shift 2 ;;
    --source-revision) source_revision="${2:-}"; shift 2 ;;
    *) usage; exit 64 ;;
  esac
done
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ && "$source_revision" =~ ^[0-9a-f]{40}$ ]] || { usage; exit 64; }
[[ "$root" == /* ]]
root="$(realpath -e -- "$root")"
[[ -d "$root" ]]
if [[ "$root" != / ]] && [[ -n "$(find "$root" -type l -print -quit)" ]]; then
  echo "sandbox root must not contain symlinks" >&2
  exit 1
fi
base="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
prefix="${root%/}"
[[ -n "$prefix" ]] || prefix=/
config_uid=0
config_gid=0
state_uid=10001
state_gid=10001
if [[ "$root" != / ]] && [[ "$EUID" -ne 0 ]]; then
  # Unprivileged CI sandbox: preserve the caller while still verifying modes,
  # layout, idempotency, and units. Real host installs retain fixed owners.
  config_uid="$EUID"
  config_gid="$(id -g)"
  state_uid="$config_uid"
  state_gid="$config_gid"
fi
path() { printf '%s%s' "${prefix%/}" "$1"; }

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

if [[ "$root" == / ]]; then
  [[ $EUID -eq 0 ]] || { echo "Host installation requires root" >&2; exit 1; }
  stop_installed_units
  [[ "$(docker image inspect --format '{{.Id}}' "$image_id")" == "$image_id" ]]
  [[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")" == "$source_revision" ]]
  [[ "$(docker run --rm --network none --read-only --entrypoint cat "$image_id" /app/image-source-revision)" == "$source_revision" ]]
fi

install -d -o "$config_uid" -g "$config_gid" -m 0700 "$(path /etc/coop-due-confirmation)"
install -d -o "$config_uid" -g "$config_gid" -m 0700 "$(path /var/lib/coop-due-confirmation)"
install -d -o "$state_uid" -g "$state_gid" -m 0700 "$(path /var/lib/coop-due-confirmation/state)"
install -d -o "$config_uid" -g "$config_gid" -m 0755 "$(path /usr/local/libexec/coop-due-confirmation)"
install -d -o "$config_uid" -g "$config_gid" -m 0755 "$(path /usr/local/share/doc/coop-due-confirmation)"
install -d -o "$config_uid" -g "$config_gid" -m 0755 "$(path /etc/systemd/system)"
install -o "$config_uid" -g "$config_gid" -m 0600 "$base/case-mapping.fixture.json" "$(path /etc/coop-due-confirmation/case-mapping.json)"
install -o "$config_uid" -g "$config_gid" -m 0600 "$base/fixture.json" "$(path /etc/coop-due-confirmation/fixture.json)"
umask 077
metadata="$(path /etc/coop-due-confirmation/image.env)"
printf 'IMAGE_ID=%s\nSOURCE_REVISION=%s\n' "$image_id" "$source_revision" > "${metadata}.tmp"
chmod 0600 "${metadata}.tmp"
chown "$config_uid:$config_gid" "${metadata}.tmp"
mv -f -- "${metadata}.tmp" "$metadata"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/run-fixture-shadow" "$(path /usr/local/libexec/coop-due-confirmation/run-fixture-shadow)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$base/README.md" "$(path /usr/local/share/doc/coop-due-confirmation/README.md)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$base/due-confirmation-fixture-shadow.service" "$(path /etc/systemd/system/due-confirmation-fixture-shadow.service)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$base/due-confirmation-fixture-shadow.timer" "$(path /etc/systemd/system/due-confirmation-fixture-shadow.timer)"
rm -f -- "$(path /etc/coop-due-confirmation/fixture-shadow.enabled)" "$(path /var/lib/coop-due-confirmation/verified-at)"
printf '0\n' > "$(path /var/lib/coop-due-confirmation/fixture-success-count)"
chown "$config_uid:$config_gid" "$(path /var/lib/coop-due-confirmation/fixture-success-count)"
chmod 0600 "$(path /var/lib/coop-due-confirmation/fixture-success-count)"
if [[ "$root" == / ]]; then
  systemctl daemon-reload
fi
printf 'Installed disabled fixture-shadow for %s (%s)\n' "$source_revision" "$image_id"
