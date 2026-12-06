#!/usr/bin/env bash
set -Eeuo pipefail
expectation=disarmed
case "${1:-}" in
  --expect-armed) expectation=armed; shift ;;
  --expect-enabled) expectation=enabled; shift ;;
  "") ;;
  *) echo "Usage: $0 [--expect-armed|--expect-enabled]" >&2; exit 64 ;;
esac
(($# == 0)) || { echo "Usage: $0 [--expect-armed|--expect-enabled]" >&2; exit 64; }
[[ $EUID -eq 0 ]] || { echo "verify requires root" >&2; exit 1; }
config=/etc/coop-due-confirmation-live
runtime=/run/coop-due-confirmation-live
install -d -o root -g root -m 0700 "$runtime"
/usr/local/libexec/coop-due-confirmation-live/verify-installation /
/usr/local/libexec/coop-due-confirmation-live/validate-provider-env "$config/provider.env"
image_id=""
source_revision=""
declare -A metadata_seen=()
while IFS='=' read -r key value; do
  case "$key" in
    IMAGE_ID|SOURCE_REVISION) ;;
    *) exit 1 ;;
  esac
  [[ -z "${metadata_seen[$key]+x}" ]] || exit 1
  metadata_seen[$key]=1
  if [[ "$key" == IMAGE_ID ]]; then image_id="$value"; else source_revision="$value"; fi
done < "$config/image.env"
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ && "$source_revision" =~ ^[0-9a-f]{40}$ ]]
[[ "$(docker image inspect --format '{{.Id}}' "$image_id")" == "$image_id" ]]
[[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")" == "$source_revision" ]]
[[ "$(docker run --rm --network none --read-only --entrypoint cat "$image_id" /app/image-source-revision)" == "$source_revision" ]]
systemd-analyze verify /etc/systemd/system/due-confirmation-live.service /etc/systemd/system/due-confirmation-live.timer
if [[ "$expectation" == disarmed ]]; then
  /usr/local/libexec/coop-due-confirmation-live/validate-activation shadow "$config" "$source_revision" "$runtime"
  /usr/local/libexec/coop-due-confirmation-live/verify-live-unit-state disarmed \
    "$(systemctl show --property=UnitFileState --value due-confirmation-live.timer)" \
    "$(systemctl show --property=ActiveState --value due-confirmation-live.timer)" \
    "$(systemctl show --property=ActiveState --value due-confirmation-live.service)" \
    "$(systemctl show --property=Result --value due-confirmation-live.service)"
else
  /usr/local/libexec/coop-due-confirmation-live/validate-activation live "$config" "$source_revision" "$runtime"
  [[ "$(stat -c '%u:%g %a' "$config/armed")" == "0:0 600" ]]
fi
if [[ "$expectation" == enabled ]]; then
  /usr/local/libexec/coop-due-confirmation-live/verify-live-unit-state enabled \
    "$(systemctl show --property=LoadState --value due-confirmation-live.timer)" \
    "$(systemctl show --property=UnitFileState --value due-confirmation-live.timer)" \
    "$(systemctl show --property=ActiveState --value due-confirmation-live.timer)" \
    "$(systemctl show --property=SubState --value due-confirmation-live.timer)" \
    "$(systemctl show --property=Result --value due-confirmation-live.timer)" \
    "$(systemctl show --property=LoadState --value due-confirmation-live.service)" \
    "$(systemctl show --property=ActiveState --value due-confirmation-live.service)" \
    "$(systemctl show --property=SubState --value due-confirmation-live.service)" \
    "$(systemctl show --property=Result --value due-confirmation-live.service)"
fi
printf 'Live contract verified; expectation=%s; SOURCE_REVISION=%s; IMAGE_ID=%s\n' "$expectation" "$source_revision" "$image_id"
