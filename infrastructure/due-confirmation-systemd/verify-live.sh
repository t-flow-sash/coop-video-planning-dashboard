#!/usr/bin/env bash
set -Eeuo pipefail
expect_armed=false
if [[ "${1:-}" == --expect-armed ]]; then expect_armed=true; shift; fi
(($# == 0)) || { echo "Usage: $0 [--expect-armed]" >&2; exit 64; }
[[ $EUID -eq 0 ]] || { echo "verify requires root" >&2; exit 1; }
config=/etc/coop-due-confirmation-live
runtime_state=/var/lib/coop-due-confirmation-live
state="$runtime_state/state"
for path in "$config" "$runtime_state" /usr/local/libexec/coop-due-confirmation-live /usr/local/share/doc/coop-due-confirmation-live; do
  [[ "$(stat -c '%U:%G %a' "$path")" == "root:root 700" || "$(stat -c '%U:%G %a' "$path")" == "root:root 755" ]]
done
[[ "$(stat -c '%U:%G %a' "$state")" == "UNKNOWN:UNKNOWN 700" || "$(stat -c '%u:%g %a' "$state")" == "10001:10001 700" ]]
for file in image.env activation.env provider.env; do
  [[ "$(stat -c '%U:%G %a' "$config/$file")" == "root:root 600" ]]
done
[[ "$(stat -c '%U:%G %a' "$config/case-mapping.json")" == "root:root 644" ]]
[[ "$(stat -c '%U:%G %a' /usr/local/libexec/coop-due-confirmation-live/run)" == "root:root 755" ]]
[[ "$(stat -c '%U:%G %a' /etc/systemd/system/due-confirmation-live.service)" == "root:root 644" ]]
[[ "$(stat -c '%U:%G %a' /etc/systemd/system/due-confirmation-live.timer)" == "root:root 644" ]]
image_id=""; source_revision=""
while IFS='=' read -r key value; do
  case "$key" in IMAGE_ID) image_id="$value" ;; SOURCE_REVISION) source_revision="$value" ;; *) exit 1 ;; esac
done < "$config/image.env"
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ && "$source_revision" =~ ^[0-9a-f]{40}$ ]]
[[ "$(docker image inspect --format '{{.Id}}' "$image_id")" == "$image_id" ]]
[[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")" == "$source_revision" ]]
[[ "$(docker run --rm --network none --read-only --entrypoint cat "$image_id" /app/image-source-revision)" == "$source_revision" ]]
systemd-analyze verify /etc/systemd/system/due-confirmation-live.service /etc/systemd/system/due-confirmation-live.timer
if $expect_armed; then
  [[ "$(<"$config/activation.env")" == $'DUE_CONFIRMATION_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA='"$source_revision" ]]
  [[ -f "$config/armed" && "$(stat -c '%U:%G %a' "$config/armed")" == "root:root 600" ]]
else
  [[ "$(<"$config/activation.env")" == $'DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=' ]]
  [[ ! -e "$config/armed" ]]
  [[ "$(systemctl show --property=UnitFileState --value due-confirmation-live.timer)" == disabled ]]
  [[ "$(systemctl show --property=ActiveState --value due-confirmation-live.timer)" == inactive ]]
  [[ "$(systemctl show --property=ActiveState --value due-confirmation-live.service)" == inactive ]]
fi
printf 'Live contract verified; armed=%s; SOURCE_REVISION=%s; IMAGE_ID=%s\n' "$expect_armed" "$source_revision" "$image_id"
