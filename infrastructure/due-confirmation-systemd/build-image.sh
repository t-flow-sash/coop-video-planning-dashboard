#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
  echo "Usage: $0 --source-revision <40-hex> [--output <attestation.env>]" >&2
}

source_revision=""
output=""
while (($#)); do
  case "$1" in
    --source-revision) source_revision="${2:-}"; shift 2 ;;
    --output) output="${2:-}"; shift 2 ;;
    *) usage; exit 64 ;;
  esac
done
[[ "$source_revision" =~ ^[0-9a-f]{40}$ ]] || { usage; exit 64; }
repo="$(git rev-parse --show-toplevel)"
git -C "$repo" cat-file -e "${source_revision}^{commit}"
if [[ "$source_revision" == "$(git -C "$repo" rev-parse HEAD)" ]]; then
  git -C "$repo" diff-index --quiet HEAD --
  [[ -z "$(git -C "$repo" ls-files --others --exclude-standard)" ]] || {
    echo "Refusing to attest a dirty source tree" >&2
    exit 1
  }
fi

tmp="$(mktemp -d)"
cleanup() { rm -rf -- "$tmp"; }
trap cleanup EXIT INT TERM
git -C "$repo" archive "$source_revision" | tar -x -C "$tmp"
tag="coop-due-confirmation:build-${source_revision:0:12}"
docker build --pull=false --build-arg "SOURCE_REVISION=$source_revision" \
  --tag "$tag" --file "$tmp/apps/api/Dockerfile" "$tmp/apps/api"
image_id="$(docker image inspect --format '{{.Id}}' "$tag")"
label="$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")"
embedded="$(docker run --rm --network none --read-only --entrypoint cat "$image_id" /app/image-source-revision)"
configured_user="$(docker image inspect --format '{{.Config.User}}' "$image_id")"
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$label" == "$source_revision" && "$embedded" == "$source_revision" ]]
[[ -n "$configured_user" && "$configured_user" != 0 && "$configured_user" != root ]]
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --entrypoint /bin/sh "$image_id" \
  -c 'test "$(id -u)" = 10001 && ! touch /read-only-rootfs-probe'
tree="$(git -C "$repo" rev-parse "${source_revision}^{tree}")"
printf 'SOURCE_REVISION=%s\nSOURCE_TREE=%s\nIMAGE_ID=%s\n' "$source_revision" "$tree" "$image_id"
if [[ -n "$output" ]]; then
  output_dir="$(dirname "$output")"
  [[ -d "$output_dir" && ! -L "$output_dir" ]]
  temp_output="$(mktemp --tmpdir="$output_dir" .due-attestation.XXXXXX)"
  umask 077
  printf 'SOURCE_REVISION=%s\nSOURCE_TREE=%s\nIMAGE_ID=%s\n' \
    "$source_revision" "$tree" "$image_id" > "$temp_output"
  chmod 0600 "$temp_output"
  mv -f -- "$temp_output" "$output"
fi
