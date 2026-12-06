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
expected_manifest="$base/expected-release.sha256"
[[ -f "$expected_manifest" && ! -L "$expected_manifest" ]] || { echo "reviewed release manifest missing" >&2; exit 1; }
source_snapshot_root="$(mktemp -d "${TMPDIR:-/tmp}/coop-due-confirmation-release.XXXXXX")"
source_snapshot="$source_snapshot_root/release"
cleanup_source_snapshot() {
  chmod -R u+w -- "$source_snapshot_root" 2>/dev/null || true
  rm -rf -- "$source_snapshot_root"
}
trap cleanup_source_snapshot EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
chmod 0700 "$source_snapshot_root"
install -d -o "$EUID" -g "$(id -g)" -m 0700 "$source_snapshot"
install -o "$EUID" -g "$(id -g)" -m 0400 "$expected_manifest" "$source_snapshot/expected-release.sha256"
expected_source() {
  case "$1" in
    usr/local/libexec/coop-due-confirmation-live/run) printf '%s/run-live' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot) printf '%s/prepare-runtime-snapshot' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/verify-runtime-snapshot) printf '%s/verify-runtime-snapshot' "$base" ;;
    usr/local/libexec/coop-due-confirmation-live/cleanup-runtime-snapshot) printf '%s/cleanup-runtime-snapshot' "$base" ;;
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
  [[ -f "$source_file" && ! -L "$source_file" ]] || { echo "release source invalid: $destination" >&2; exit 1; }
  install -D -o "$EUID" -g "$(id -g)" -m 0400 "$source_file" "$source_snapshot/$destination"
  release_seen[$destination]=1
  ((release_count += 1))
done < "$source_snapshot/expected-release.sha256"
[[ "$release_count" -eq 12 ]] || { echo "reviewed release manifest incomplete" >&2; exit 1; }
(
  cd "$source_snapshot"
  sha256sum --strict --check expected-release.sha256
)
chmod 0444 "$source_snapshot/expected-release.sha256"
while IFS= read -r -d '' source_file; do
  case "$source_file" in
    "$source_snapshot"/usr/local/libexec/*) chmod 0555 "$source_file" ;;
    *) chmod 0444 "$source_file" ;;
  esac
done < <(find "$source_snapshot" -type f ! -name expected-release.sha256 -print0)
while IFS= read -r -d '' source_dir; do
  chmod 0555 "$source_dir"
done < <(find "$source_snapshot" -depth -type d -print0)
# VERIFIED_SOURCE_SNAPSHOT_BOUNDARY
"$source_snapshot/usr/local/libexec/coop-due-confirmation-live/validate-provider-env" "$provider_env"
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
transaction_backup="$(mktemp -d "${TMPDIR:-/tmp}/coop-due-confirmation-rollback.XXXXXX")"
chmod 0700 "$transaction_backup"
transaction_committed=false
transaction_paths=(
  /etc/coop-due-confirmation-live
  /usr/local/libexec/coop-due-confirmation-live
  /usr/local/share/doc/coop-due-confirmation-live
  /etc/systemd/system/due-confirmation-live.service
  /etc/systemd/system/due-confirmation-live.timer
)
for relative in "${transaction_paths[@]}"; do
  target="$(path "$relative")"
  backup="$transaction_backup$relative"
  if [[ -e "$target" || -L "$target" ]]; then
    mkdir -p -- "$(dirname "$backup")"
    cp -a -- "$target" "$backup"
    printf 'present\n' > "$transaction_backup${relative}.state"
  else
    mkdir -p -- "$(dirname "$transaction_backup${relative}.state")"
    printf 'missing\n' > "$transaction_backup${relative}.state"
  fi
done
metadata_paths=(
  /var/lib/coop-due-confirmation-live/state
  /var/lib/coop-due-confirmation-live
)
for relative in "${metadata_paths[@]}"; do
  target="$(path "$relative")"
  mkdir -p -- "$(dirname "$transaction_backup${relative}.metadata")"
  if [[ -d "$target" && ! -L "$target" ]]; then
    stat -c 'present %u %g %a' -- "$target" > "$transaction_backup${relative}.metadata"
  else
    printf 'missing\n' > "$transaction_backup${relative}.metadata"
  fi
done
finish_install_transaction() {
  local status=$? relative target backup state uid gid mode
  trap - EXIT INT TERM
  if [[ "$transaction_committed" != true ]]; then
    for relative in "${transaction_paths[@]}"; do
      target="$(path "$relative")"
      backup="$transaction_backup$relative"
      state="$(<"$transaction_backup${relative}.state")"
      rm -rf -- "$target"
      if [[ "$state" == present ]]; then
        mkdir -p -- "$(dirname "$target")"
        cp -a -- "$backup" "$target"
      fi
    done
    for relative in "${metadata_paths[@]}"; do
      target="$(path "$relative")"
      read -r state uid gid mode < "$transaction_backup${relative}.metadata"
      if [[ "$state" == present ]]; then
        chown "$uid:$gid" "$target"
        chmod "$mode" "$target"
      else
        rmdir -- "$target" 2>/dev/null || true
      fi
    done
    if [[ "$root" == / ]]; then systemctl daemon-reload >/dev/null 2>&1 || true; fi
  fi
  rm -rf -- "$transaction_backup"
  cleanup_source_snapshot
  exit "$status"
}
trap finish_install_transaction EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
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
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/run" "$(path /usr/local/libexec/coop-due-confirmation-live/run)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot" "$(path /usr/local/libexec/coop-due-confirmation-live/prepare-runtime-snapshot)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/verify-runtime-snapshot" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-runtime-snapshot)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/cleanup-runtime-snapshot" "$(path /usr/local/libexec/coop-due-confirmation-live/cleanup-runtime-snapshot)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/validate-activation" "$(path /usr/local/libexec/coop-due-confirmation-live/validate-activation)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/validate-provider-env" "$(path /usr/local/libexec/coop-due-confirmation-live/validate-provider-env)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/verify-installation" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-installation)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/verify-live-unit-state" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-live-unit-state)"
install -o "$config_uid" -g "$config_gid" -m 0755 "$source_snapshot/usr/local/libexec/coop-due-confirmation-live/verify-live" "$(path /usr/local/libexec/coop-due-confirmation-live/verify-live)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$source_snapshot/usr/local/share/doc/coop-due-confirmation-live/README.md" "$(path /usr/local/share/doc/coop-due-confirmation-live/README.md)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$source_snapshot/etc/systemd/system/due-confirmation-live.service" "$(path /etc/systemd/system/due-confirmation-live.service)"
install -o "$config_uid" -g "$config_gid" -m 0644 "$source_snapshot/etc/systemd/system/due-confirmation-live.timer" "$(path /etc/systemd/system/due-confirmation-live.timer)"
manifest_tmp="$(path /etc/coop-due-confirmation-live/expected-release.sha256.tmp)"
runtime_manifest_tmp="$(path /etc/coop-due-confirmation-live/runtime-inputs.sha256.tmp)"
install -o "$config_uid" -g "$config_gid" -m 0600 "$source_snapshot/expected-release.sha256" "$manifest_tmp"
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
"$(path /usr/local/libexec/coop-due-confirmation-live/verify-installation)" "$root"
if [[ "$root" == / ]]; then systemctl daemon-reload; fi
transaction_committed=true
printf 'Installed dormant live contract for %s (%s); timer remains disabled.\n' "$source_revision" "$image_id"
