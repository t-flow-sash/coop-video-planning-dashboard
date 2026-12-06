#!/usr/bin/env bash
set -Eeuo pipefail
root=/
image_id=""
source_revision=""
mapping=""
provider_env=""
usage() { echo "Usage: $0 [--root DIR] --image-id sha256:<64-hex> --source-revision <40-hex> --mapping FILE --provider-env FILE" >&2; }
while (($#)); do
  case "$1" in
    --root) root="${2:-}"; shift 2 ;;
    --image-id) image_id="${2:-}"; shift 2 ;;
    --source-revision) source_revision="${2:-}"; shift 2 ;;
    --mapping) mapping="${2:-}"; shift 2 ;;
    --provider-env) provider_env="${2:-}"; shift 2 ;;
    *) usage; exit 64 ;;
  esac
done
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ && "$source_revision" =~ ^[0-9a-f]{40}$ ]] || { usage; exit 64; }
[[ -f "$mapping" && ! -L "$mapping" && -f "$provider_env" && ! -L "$provider_env" ]] || { usage; exit 64; }
base="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"$base/validate-provider-env" "$provider_env"
expected_manifest="$base/expected-release.sha256"
[[ -f "$expected_manifest" && ! -L "$expected_manifest" ]] || { echo "reviewed release manifest missing" >&2; exit 1; }
expected_source() {
  case "$1" in
    usr/local/libexec/coop-due-confirmation-live/run) printf '%s/run-live' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot) printf '%s/prepare-runtime-snapshot' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/validate-activation) printf '%s/validate-live-activation' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/validate-provider-env) printf '%s/validate-provider-env' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/verify-installation) printf '%s/verify-installation' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/verify-live-unit-state) printf '%s/verify-live-unit-state' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/verify-live) printf '%s/verify-live.sh' "$base" ;;
    usr/local/share/doc/coop-due-confirmation-live/README.md) printf '%s/README-live.md' "$base" ;;
    etc/systemd/system/due-confirmation-live.service) printf '%s/due-confirmation-live.service' "$base" ;;
    etc/systemd/system/due-confirmation-live.timer) printf '%s/due-confirmation-live.timer' "$base" ;;
    *) return 1 ;;
  esac
}
declare -A release_seen=()
release_count=0
while read -r expected_hash destination extra; do
  [[ -z "$extra" && "$expected_hash" =~ ^[0-9a-f]{64}$ ]] || { echo "reviewed release manifest invalid" >&2; exit 1; }
  source_file="$(expected_source "$destination")" || { echo "reviewed release manifest path invalid" >&2; exit 1; }
  [[ -z "${release_seen[$destination]+x}" ]] || { echo "reviewed release manifest duplicate" >&2; exit 1; }
  [[ "$(sha256sum -- "$source_file")" == "$expected_hash  $source_file" ]] || { echo "source artifact does not match reviewed release manifest: $destination" >&2; exit 1; }
  release_seen[$destination]=1
  ((release_count += 1))
done < "$expected_manifest"
[[ "$release_count" -eq 10 ]] || { echo "reviewed release manifest incomplete" >&2; exit 1; }
root="$(realpath -e -- "$root")"
if [[ "$root" != / ]] && [[ -n "$(find "$root" -type l -print -quit)" ]]; then
  echo "sandbox root must not contain symlinks" >&2
  exit 1
fi
prefix="${root%/}"
[[ -n "$prefix" ]] || prefix=/
config_uid=0
config_gid=0
state_uid=10001
state_gid=10001
if [[ "$root" != / && "$EUID" -ne 0 ]]; then
  config_uid="$EUID"; config_gid="$(id -g)"; state_uid="$config_uid"; state_gid="$config_gid"
fi
path() { printf '%s%s' "${prefix%/}" "$1"; }
stop_installed_live_units() {
  local unit load active
  for unit in due-confirmation-live.timer due-confirmation-live.service; do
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
    [[ "$active" == inactive ]] || { echo "$unit remains active" >&2; exit 1; }
  done
}
if [[ "$root" == / ]]; then
  [[ $EUID -eq 0 ]] || { echo "Host installation requires root" >&2; exit 1; }
  stop_installed_live_units
  [[ "$(docker image inspect --format '{{.Id}}' "$image_id")" == "$image_id" ]]
  [[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")" == "$source_revision" ]]
  [[ "$(docker run --rm --network none --read-only --entrypoint cat "$image_id" /app/image-source-revision)" == "$source_revision" ]]
fi
install -d -o "$config_uid" -g "$config_gid" -m 0700 "$(path /etc/coop-due-confirmation-live)"
install -d -o "$config_uid" -g "$config_gid" -m 0700 "$(path /var/lib/coop-due-confirmation-live)"
install -d -o "$state_uid" -g "$state_gid" -m 0700 "$(path /var/lib/coop-due-confirmation-live/state)"
install -d -o "$config_uid" -g "$config_gid" -m 0755 "$(path /usr/local/libexec/coop-due-confirmation-live)" "$(path /usr/local/share/doc/coop-due-confirmation-live)" "$(path /etc/systemd/system)"
install -o "$config_uid" -g "$config_gid" -m 0600 "$mapping" "$(path /etc/coop-due-confirmation-live/case-mapping.json)"
install -o "$config_uid" -g "$config_gid" -m 0600 "$provider_env" "$(path /etc/coop-due-confirmation-live/provider.env)"
umask 077
printf 'IMAGE_ID=%s\nSOURCE_REVISION=%s\n' "$image_id" "$source_revision" > "$(path /etc/coop-due-confirmation-live/image.env.tmp)"
printf 'DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n' > "$(path /etc/coop-due-confirmation-live/activation.env.tmp)"
chown "$config_uid:$config_gid" "$(path /etc/coop-due-confirmation-live/image.env.tmp)" "$(path /etc/coop-due-confirmation-live/activation.env.tmp)"
chmod 0600 "$(path /etc/coop-due-confirmation-live/image.env.tmp)" "$(path /etc/coop-due-confirmation-live/activation.env.tmp)"
mv -f -- "$(path /etc/coop-due-confirmation-live/image.env.tmp)" "$(path /etc/coop-due-confirmation-live/image.env)"
mv -f -- "$(path /etc/coop-due-confirmation-live/activation.env.tmp)" "$(path /etc/coop-due-confirmation-live/activation.env)"
rm -f -- "$(path /etc/coop-due-confirmation-live/armed)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/run-live" "$(path /usr/local/libexec/coop-due-confirmation-live/run)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/prepare-runtime-snapshot" "$(path /usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/validate-live-activation" "$(path /usr/local/libexec/coop-due-confirmation-live/validate-activation)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/validate-provider-env" "$(path /usr/local/libexec/coop-due-confirmation-live/validate-provider-env)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/verify-installation" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-installation)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/verify-live-unit-state" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-live-unit-state)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$base/verify-live.sh" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-live)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$base/README-live.md" "$(path /usr/local/share/doc/coop-due-confirmation-live/README.md)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$base/due-confirmation-live.service" "$(path /etc/systemd/system/due-confirmation-live.service)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$base/due-confirmation-live.timer" "$(path /etc/systemd/system/due-confirmation-live.timer)"
manifest_tmp="$(path /etc/coop-due-confirmation-live/expected-release.sha256.tmp)"
runtime_manifest_tmp="$(path /etc/coop-due-confirmation-live/runtime-inputs.sha256.tmp)"
install -o "$config_uid" -g "$config_gid" -m 0600 "$expected_manifest" "$manifest_tmp"
(
  cd "$root"
  sha256sum \
    etc/coop-due-confirmation-live/case-mapping.json \
    etc/coop-due-confirmation-live/provider.env \
    etc/coop-due-confirmation-live/image.env > "$runtime_manifest_tmp"
)
chown "$config_uid:$config_gid" "$manifest_tmp" "$runtime_manifest_tmp"
chmod 0600 "$manifest_tmp" "$runtime_manifest_tmp"
mv -f -- "$manifest_tmp" "$(path /etc/coop-due-confirmation-live/expected-release.sha256)"
mv -f -- "$runtime_manifest_tmp" "$(path /etc/coop-due-confirmation-live/runtime-inputs.sha256)"
if [[ "$root" == / ]]; then systemctl daemon-reload; fi
printf 'Installed dormant live contract for %s (%s); timer remains disabled.\n' "$source_revision" "$image_id"
