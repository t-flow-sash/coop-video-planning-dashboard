#!/usr/bin/env bash
set -Eeuo pipefail

record=false
expect_enabled=false
while (($#)); do
  case "$1" in
    --record) record=true; shift ;;
    --expect-enabled) expect_enabled=true; shift ;;
    *) echo "Usage: $0 [--record] [--expect-enabled]" >&2; exit 64 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "verify requires root" >&2; exit 1; }
config=/etc/coop-due-confirmation
runtime_state=/var/lib/coop-due-confirmation
state="$runtime_state/state"
for item in "$config" "$runtime_state" "$state" "$runtime_state/fixture-success-count" "$config/case-mapping.json" "$config/fixture.json" "$config/image.env"; do
  [[ -e "$item" ]]
done
[[ "$(stat -c '%U:%G %a' "$config")" == "root:root 700" ]]
[[ "$(stat -c '%U:%G %a' "$runtime_state")" == "root:root 700" ]]
[[ "$(stat -c '%u:%g %a' "$state")" == "10001:10001 700" ]]
[[ "$(stat -c '%U:%G %a' "$runtime_state/fixture-success-count")" == "root:root 600" ]]
for file in case-mapping.json fixture.json image.env; do
  [[ "$(stat -c '%U:%G %a' "$config/$file")" == "root:root 600" ]]
done
python3 - "$config/case-mapping.json" "$config/fixture.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1], encoding="utf-8")) == {"schema_version": 4, "cases": []}
assert json.load(open(sys.argv[2], encoding="utf-8")) == {"tasks": {}, "threads": {}}
PY
image_id=""
source_revision=""
while IFS='=' read -r key value; do
  case "$key" in
    IMAGE_ID) image_id="$value" ;;
    SOURCE_REVISION) source_revision="$value" ;;
  esac
done < "$config/image.env"
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ && "$source_revision" =~ ^[0-9a-f]{40}$ ]]
[[ "$(docker image inspect --format '{{.Id}}' "$image_id")" == "$image_id" ]]
[[ "$(docker image inspect --format '{{.Config.User}}' "$image_id")" == "app" ]]
[[ "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")" == "$source_revision" ]]
[[ "$(docker run --rm --network none --read-only --entrypoint cat "$image_id" /app/image-source-revision)" == "$source_revision" ]]
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --entrypoint /bin/sh "$image_id" -c 'test "$(id -u)" = 10001 && ! touch /probe'
systemd-analyze verify /etc/systemd/system/due-confirmation-fixture-shadow.service \
  /etc/systemd/system/due-confirmation-fixture-shadow.timer
if [[ -f "$state/state.sqlite3" ]]; then
  [[ "$(stat -c '%u:%g %a' "$state/state.sqlite3")" == "10001:10001 600" ]]
  python3 - "$state/state.sqlite3" <<'PY'
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
assert con.execute("PRAGMA user_version").fetchone()[0] == 5
for table in ("observations", "transitions", "outbox"):
    assert con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
con.close()
PY
fi
if $expect_enabled; then
  [[ -f "$config/fixture-shadow.enabled" ]]
  [[ "$(systemctl show --property=LoadState --value due-confirmation-fixture-shadow.timer)" == loaded ]]
  [[ "$(systemctl show --property=UnitFileState --value due-confirmation-fixture-shadow.timer)" == enabled ]]
  [[ "$(systemctl show --property=ActiveState --value due-confirmation-fixture-shadow.timer)" == active ]]
else
  [[ ! -e "$config/fixture-shadow.enabled" ]]
  [[ "$(systemctl show --property=LoadState --value due-confirmation-fixture-shadow.timer)" == loaded ]]
  [[ "$(systemctl show --property=UnitFileState --value due-confirmation-fixture-shadow.timer)" == disabled ]]
  [[ "$(systemctl show --property=ActiveState --value due-confirmation-fixture-shadow.timer)" == inactive ]]
fi
if $record; then
  [[ -f "$state/state.sqlite3" ]]
  count="$(<"$runtime_state/fixture-success-count")"
  [[ "$count" =~ ^[0-9]+$ && "$count" -ge 2 ]]
  printf '%s source=%s image=%s successes=%s\n' "$(date --iso-8601=seconds)" "$source_revision" "$image_id" "$count" > "$runtime_state/verified-at"
  chown root:root "$runtime_state/verified-at"
  chmod 0600 "$runtime_state/verified-at"
fi
printf 'fixture-shadow verification PASS source=%s image=%s\n' "$source_revision" "$image_id"
