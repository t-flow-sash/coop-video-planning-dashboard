#!/usr/bin/env bash
set -Eeuo pipefail
base="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d)"
cleanup() { rm -rf -- "$tmp"; }
trap cleanup EXIT INT TERM
"$base/install.sh" --root "$tmp" \
  --image-id "sha256:$(printf '2%.0s' {1..64})" \
  --source-revision "$(printf '1%.0s' {1..40})" >/dev/null
install -d -m 0755 "$tmp/bin"
install -m 0755 /bin/true "$tmp/bin/true"
printf '[Unit]\nDescription=validation stub\n' > "$tmp/etc/systemd/system/sysinit.target"
printf '[Unit]\nDescription=validation stub\n' > "$tmp/etc/systemd/system/timers.target"
printf '[Service]\nType=oneshot\nExecStart=/bin/true\n' > "$tmp/etc/systemd/system/docker.service"
printf '{"schema_version":4,"cases":[]}\n' > "$tmp/live-mapping.json"
printf 'VIKUNJA_TOKEN=placeholder\n' > "$tmp/live-provider.env"
"$base/install-live.sh" --root "$tmp" \
  --image-id "sha256:$(printf '2%.0s' {1..64})" \
  --source-revision "$(printf '1%.0s' {1..40})" \
  --mapping "$tmp/live-mapping.json" --provider-env "$tmp/live-provider.env" >/dev/null
systemd-analyze verify --root="$tmp" \
  due-confirmation-fixture-shadow.service due-confirmation-fixture-shadow.timer \
  due-confirmation-live.service due-confirmation-live.timer
# Keep all executable runtime artifacts in the syntax/static-check surface.
bash -n "$base/run-live"
