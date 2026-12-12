#!/usr/bin/env bash
set -Eeuo pipefail

NAMESPACE="${NAMESPACE:-coop-prod}"
DUMP="${1:-}"
CONFIRM="${2:-}"
RECONCILE_ATTEMPTS="${RECONCILE_ATTEMPTS:-120}"
RECONCILE_POLL_SECONDS="${RECONCILE_POLL_SECONDS:-5}"
LOCK_NAME="coop-postgres-restore-lock"
HOST_GMAIL_VIKUNJA_CONFIG="${COOP_RESTORE_HOST_GMAIL_VIKUNJA_CONFIG:-/etc/coop-gmail-vikunja}"
HOST_GMAIL_VIKUNJA_QUARANTINE="${COOP_RESTORE_HOST_GMAIL_VIKUNJA_QUARANTINE:-/usr/local/libexec/coop-gmail-vikunja/quarantine}"
HOST_GMAIL_VIKUNJA_VERIFY="${COOP_RESTORE_HOST_GMAIL_VIKUNJA_VERIFY:-/usr/local/libexec/coop-gmail-vikunja/verify}"
HOST_DIALOG_CONFIG="${COOP_RESTORE_HOST_DIALOG_CONFIG:-/etc/coop-vikunja-dialog}"
HOST_DIALOG_QUARANTINE="${COOP_RESTORE_HOST_DIALOG_QUARANTINE:-/usr/local/libexec/coop-vikunja-dialog/quarantine}"
HOST_DIALOG_VERIFY="${COOP_RESTORE_HOST_DIALOG_VERIFY:-/usr/local/libexec/coop-vikunja-dialog/verify-quarantine}"
for host_path in \
  "$HOST_GMAIL_VIKUNJA_CONFIG" \
  "$HOST_GMAIL_VIKUNJA_QUARANTINE" \
  "$HOST_GMAIL_VIKUNJA_VERIFY" \
  "$HOST_DIALOG_CONFIG" \
  "$HOST_DIALOG_QUARANTINE" \
  "$HOST_DIALOG_VERIFY"; do
  [[ "$host_path" == /* ]] || {
    echo "Host Gmail-Vikunja paths must be absolute." >&2
    exit 2
  }
done
[[ "$DUMP" =~ ^(daily|weekly|pre-restore)-[0-9]{8}T[0-9]{6}Z\.dump$ ]] || {
  echo "Usage: $0 <daily|weekly|pre-restore>-YYYYMMDDTHHMMSSZ.dump --yes" >&2
  exit 2
}
[[ "$CONFIRM" == "--yes" ]] || { echo "Restore is destructive; pass --yes." >&2; exit 2; }
command -v kubectl >/dev/null || { echo "kubectl is required" >&2; exit 127; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 127; }
command -v curl >/dev/null || { echo "curl is required" >&2; exit 127; }

# A host-local Slice A installation is an independent writer boundary. Quarantine
# it before any Kubernetes/restore mutation and never clear it automatically.
if [[ -e "$HOST_DIALOG_CONFIG" ]]; then
  [[ -x "$HOST_DIALOG_QUARANTINE" && -x "$HOST_DIALOG_VERIFY" ]] || {
    echo "Host dialog installation exists without quarantine helpers." >&2
    exit 6
  }
  "$HOST_DIALOG_QUARANTINE" set
  "$HOST_DIALOG_VERIFY"
fi
if [[ -e "$HOST_GMAIL_VIKUNJA_CONFIG" ]]; then
  [[ -x "$HOST_GMAIL_VIKUNJA_QUARANTINE" \
    && -x "$HOST_GMAIL_VIKUNJA_VERIFY" ]] || {
    echo "Host Gmail-Vikunja installation exists without quarantine helpers." >&2
    exit 6
  }
  "$HOST_GMAIL_VIKUNJA_QUARANTINE" set
  "$HOST_GMAIL_VIKUNJA_VERIFY" disarmed
fi

readonly suspend_order=(
  kustomization/coop-root
  gitrepository/coop-video-planning
  kustomization/coop-backup
  kustomization/coop-ingress
  kustomization/coop-apps
  kustomization/coop-migration
  kustomization/coop-import
  kustomization/coop-semantic
  kustomization/coop-gmail-vikunja
  kustomization/coop-database
)
readonly resume_order=(
  gitrepository/coop-video-planning
  kustomization/coop-database
  kustomization/coop-migration
  kustomization/coop-import
  kustomization/coop-semantic
  kustomization/coop-gmail-vikunja
  kustomization/coop-apps
  kustomization/coop-ingress
  kustomization/coop-backup
  kustomization/coop-root
)
declare -A was_suspended=()
pod=""
lock_acquired=false
lock_uid=""
lock_resource_version=""
restore_succeeded=false
maintenance_started=false

suspend_resource() {
  local resource="$1" kind name
  kind="${resource%%/*}"
  name="${resource#*/}"
  kubectl -n flux-system patch "$kind" "$name" --type=merge \
    -p '{"spec":{"suspend":true}}' >/dev/null
}

wait_for_flux_quiescence() {
  local resource="$1" kind name resource_json attempt
  kind="${resource%%/*}"
  name="${resource#*/}"
  for ((attempt = 1; attempt <= RECONCILE_ATTEMPTS; attempt++)); do
    resource_json="$(kubectl -n flux-system get "$kind" "$name" -o json)"
    if python3 -c '
import json, sys
obj = json.load(sys.stdin)
generation = obj.get("metadata", {}).get("generation")
observed_generation = obj.get("status", {}).get("observedGeneration")
reconciling = any(
    condition.get("type") == "Reconciling" and condition.get("status") == "True"
    for condition in (obj.get("status", {}).get("conditions") or [])
)
acknowledged = (
    isinstance(generation, int)
    and isinstance(observed_generation, int)
    and observed_generation >= generation
)
raise SystemExit(0 if acknowledged and not reconciling else 1)
' <<<"$resource_json"; then
      return 0
    fi
    sleep "$RECONCILE_POLL_SECONDS"
  done
  echo "Timed out waiting for Flux quiescence of ${resource}." >&2
  return 10
}

verify_delta_quarantine() {
  local delta_json
  delta_json="$(kubectl -n "$NAMESPACE" get cronjob gmail-import-delta -o json)"
  python3 -c '
import json, sys
obj = json.load(sys.stdin)
annotations = obj.get("metadata", {}).get("annotations") or {}
valid = (
    obj.get("spec", {}).get("suspend") is True
    and annotations.get("kustomize.toolkit.fluxcd.io/reconcile") == "disabled"
)
raise SystemExit(0 if valid else 1)
' <<<"$delta_json"
}

verify_semantic_quarantine() {
  local worker_json
  worker_json="$(kubectl -n "$NAMESPACE" get cronjob gmail-semantic-worker -o json)"
  python3 -c '
import json, sys
obj = json.load(sys.stdin)
raise SystemExit(0 if obj.get("spec", {}).get("suspend") is True
    and (obj.get("metadata", {}).get("annotations") or {}).get(
        "kustomize.toolkit.fluxcd.io/reconcile") == "disabled" else 1)
' <<<"$worker_json"
}

verify_gmail_vikunja_quarantine() {
  local worker_json
  worker_json="$(kubectl -n "$NAMESPACE" get cronjob gmail-vikunja-writer \
    --ignore-not-found -o json)" || return 1
  # A never-reconciled, suspended Flux slice legitimately has no child object.
  [[ -n "$worker_json" ]] || return 0
  python3 -c '
import json, sys
obj = json.load(sys.stdin)
raise SystemExit(0 if obj.get("spec", {}).get("suspend") is True
    and (obj.get("metadata", {}).get("annotations") or {}).get(
        "kustomize.toolkit.fluxcd.io/reconcile") == "disabled" else 1)
' <<<"$worker_json"
}

verify_gmail_vikunja_database_activation_quarantine() {
  local job_json
  job_json="$(kubectl -n "$NAMESPACE" get cronjob gmail-vikunja-database-activate \
    --ignore-not-found -o json)" || return 1
  [[ -n "$job_json" ]] || return 0
  python3 -c '
import json, sys
obj = json.load(sys.stdin)
raise SystemExit(0 if obj.get("spec", {}).get("suspend") is True
    and (obj.get("metadata", {}).get("annotations") or {}).get(
        "kustomize.toolkit.fluxcd.io/reconcile") == "disabled" else 1)
' <<<"$job_json"
}

lock_identity_matches() {
  local lock_json="$1"
  python3 -c '
import json, sys
obj = json.load(sys.stdin)
valid = (
    obj.get("metadata", {}).get("uid") == sys.argv[1]
    and obj.get("metadata", {}).get("resourceVersion") == sys.argv[2]
    and obj.get("data", {}).get("holder") == sys.argv[3]
)
raise SystemExit(0 if valid else 1)
' "$lock_uid" "$lock_resource_version" "$lock_holder" <<<"$lock_json"
}

verify_lock_ownership() {
  local lock_json
  lock_json="$(kubectl -n "$NAMESPACE" get configmap "$LOCK_NAME" -o json)" || return 1
  lock_identity_matches "$lock_json"
}

delete_owned_lock() {
  local proxy_dir proxy_socket proxy_pid delete_options attempt status=0
  proxy_dir="$(mktemp -d)"
  proxy_socket="${proxy_dir}/kubernetes.sock"
  kubectl proxy --unix-socket="$proxy_socket" --api-prefix=/ \
    >"${proxy_dir}/proxy.log" 2>&1 &
  proxy_pid=$!
  for ((attempt = 1; attempt <= 50; attempt++)); do
    [[ -S "$proxy_socket" ]] && break
    if ! kill -0 "$proxy_pid" 2>/dev/null; then
      status=1
      break
    fi
    sleep 0.1
  done
  if [[ ! -S "$proxy_socket" ]]; then
    status=1
  fi
  if ((status == 0)); then
    delete_options="$(python3 -c '
import json, sys
print(json.dumps({
    "apiVersion": "v1",
    "kind": "DeleteOptions",
    "preconditions": {"uid": sys.argv[1], "resourceVersion": sys.argv[2]},
}))
' "$lock_uid" "$lock_resource_version")" || status=1
  fi
  if ((status == 0)) && ! curl --silent --show-error --fail-with-body \
    --unix-socket "$proxy_socket" -X DELETE \
    -H 'Content-Type: application/json' --data-binary @- \
    "http://localhost/api/v1/namespaces/${NAMESPACE}/configmaps/${LOCK_NAME}" \
    <<<"$delete_options" >/dev/null; then
    status=1
  fi
  kill "$proxy_pid" >/dev/null 2>&1 || true
  wait "$proxy_pid" >/dev/null 2>&1 || true
  rm -rf "$proxy_dir"
  return "$status"
}

verify_api_pods_absent() {
  local selector='app.kubernetes.io/name=coop-api' pods_json
  local absence_proven=true
  if ! kubectl -n "$NAMESPACE" delete pods -l "$selector" \
    --wait=true --timeout=180s >/dev/null 2>&1; then
    absence_proven=false
  fi
  if ! kubectl -n "$NAMESPACE" wait --for=delete pod -l "$selector" \
    --timeout=180s >/dev/null 2>&1; then
    absence_proven=false
  fi
  if ! pods_json="$(kubectl -n "$NAMESPACE" get pods -l "$selector" -o json)"; then
    absence_proven=false
  elif ! python3 -c '
import json, sys
pods = json.load(sys.stdin).get("items")
raise SystemExit(0 if isinstance(pods, list) and not pods else 1)
' <<<"$pods_json"; then
    # The unfiltered list includes terminating Pods. Any item is unsafe.
    absence_proven=false
  fi
  [[ "$absence_proven" == true ]]
}

fail_closed() {
  local resource kind name cronjob
  local quarantine_proven=true
  # Quarantine before and after draining. A reconcile that already observed the
  # active desired state can otherwise overwrite the first emergency patch.
  if ! kubectl -n "$NAMESPACE" patch cronjob gmail-import-delta --type=merge \
    -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  for resource in "${suspend_order[@]}"; do
    if ! suspend_resource "$resource" >/dev/null 2>&1; then
      quarantine_proven=false
    fi
  done
  for resource in "${suspend_order[@]}"; do
    if ! wait_for_flux_quiescence "$resource" >/dev/null 2>&1; then
      quarantine_proven=false
    fi
  done
  for resource in "${suspend_order[@]}"; do
    kind="${resource%%/*}"
    name="${resource#*/}"
    if [[ "$(kubectl -n flux-system get "$kind" "$name" -o jsonpath='{.spec.suspend}' 2>/dev/null || true)" != true ]]; then
      quarantine_proven=false
    fi
  done
  for cronjob in postgres-backup coop-seed gmail-import-full gmail-import-bootstrap gmail-import-delta gmail-semantic-worker; do
    if ! kubectl -n "$NAMESPACE" patch cronjob "$cronjob" --type=merge \
      -p '{"spec":{"suspend":true}}' >/dev/null 2>&1; then
      quarantine_proven=false
    fi
    if [[ "$(kubectl -n "$NAMESPACE" get cronjob "$cronjob" -o jsonpath='{.spec.suspend}' 2>/dev/null || true)" != true ]]; then
      quarantine_proven=false
    fi
  done
  if ! kubectl -n "$NAMESPACE" patch cronjob gmail-import-delta --type=merge \
    -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! verify_delta_quarantine >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! kubectl -n "$NAMESPACE" patch cronjob gmail-semantic-worker --type=merge \
    -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! verify_semantic_quarantine >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  local gmail_vikunja_writer_name gmail_vikunja_activation_name
  if ! gmail_vikunja_writer_name="$(kubectl -n "$NAMESPACE" get cronjob \
    gmail-vikunja-writer --ignore-not-found -o name)"; then
    quarantine_proven=false
  elif [[ -n "$gmail_vikunja_writer_name" ]]; then
    if ! kubectl -n "$NAMESPACE" patch cronjob gmail-vikunja-writer --type=merge \
      -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null 2>&1; then
      quarantine_proven=false
    fi
  fi
  if ! verify_gmail_vikunja_quarantine >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! gmail_vikunja_activation_name="$(kubectl -n "$NAMESPACE" get cronjob \
    gmail-vikunja-database-activate --ignore-not-found -o name)"; then
    quarantine_proven=false
  elif [[ -n "$gmail_vikunja_activation_name" ]]; then
    if ! kubectl -n "$NAMESPACE" patch cronjob gmail-vikunja-database-activate --type=merge \
      -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null 2>&1; then
      quarantine_proven=false
    fi
  fi
  if ! verify_gmail_vikunja_database_activation_quarantine >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! kubectl -n "$NAMESPACE" scale deployment/coop-api --replicas=0 >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! kubectl -n "$NAMESPACE" rollout status deployment/coop-api --timeout=180s >/dev/null 2>&1; then
    quarantine_proven=false
  fi
  if ! verify_api_pods_absent; then
    quarantine_proven=false
  fi
  if [[ "$(kubectl -n "$NAMESPACE" get deployment coop-api -o jsonpath='{.spec.replicas}' 2>/dev/null || true)" != 0 ]]; then
    quarantine_proven=false
  fi
  [[ "$quarantine_proven" == true ]]
}

cleanup() {
  local status=$?
  trap - EXIT
  if [[ -n "$pod" ]]; then
    kubectl -n "$NAMESPACE" delete pod "$pod" --ignore-not-found --wait=false >/dev/null 2>&1 || true
  fi
  if [[ "$maintenance_started" == true && "$restore_succeeded" != true ]]; then
    if fail_closed; then
      echo "Restore failed: Flux root, source, workload Kustomizations, schedulers, and coop-api are verified suspended/stopped." >&2
    else
      if verify_lock_ownership; then
        echo "Restore failed and could not prove the fail-closed quarantine; the restore lock remains held for operator containment." >&2
        lock_acquired=false
      else
        echo "Restore failed, quarantine is unproven, and restore lock ownership was lost; refusing to claim containment." >&2
      fi
    fi
  fi
  if [[ "$lock_acquired" == true ]]; then
    if ! verify_lock_ownership; then
      echo "Restore lock ownership was lost; refusing to delete an unverified lock (fail-closed)." >&2
      if ((status == 0)); then
        status=11
      fi
    elif ! delete_owned_lock; then
      echo "Restore lock deletion failed its UID precondition or resourceVersion precondition; a changed lock was preserved (fail-closed)." >&2
      if ((status == 0)); then
        status=11
      fi
    fi
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

lock_holder="$(date -u +%Y%m%dT%H%M%S)-$$-${RANDOM}"
if ! lock_create_json="$(kubectl -n "$NAMESPACE" create configmap "$LOCK_NAME" \
  --from-literal="holder=${lock_holder}" -o json)"; then
  echo "Could not acquire cluster-wide PostgreSQL restore lock; another restore may be running." >&2
  exit 8
fi
if ! read -r lock_uid lock_resource_version < <(python3 -c '
import json, sys
obj = json.load(sys.stdin)
uid = obj.get("metadata", {}).get("uid")
resource_version = obj.get("metadata", {}).get("resourceVersion")
holder = obj.get("data", {}).get("holder")
if (
    not isinstance(uid, str)
    or not uid
    or not isinstance(resource_version, str)
    or not resource_version
    or holder != sys.argv[1]
):
    raise SystemExit(1)
print(uid, resource_version)
' "$lock_holder" <<<"$lock_create_json") || ! verify_lock_ownership; then
  echo "Could not verify ownership of PostgreSQL restore lock; refusing to continue or delete it." >&2
  exit 8
fi
lock_acquired=true

replicas="$(kubectl -n "$NAMESPACE" get deployment coop-api -o jsonpath='{.spec.replicas}')"
for resource in "${suspend_order[@]}"; do
  kind="${resource%%/*}"
  name="${resource#*/}"
  was_suspended["$resource"]="$(kubectl -n flux-system get "$kind" "$name" -o jsonpath='{.spec.suspend}')"
  if [[ "${was_suspended[$resource]}" == true \
    && "$resource" != kustomization/coop-semantic \
    && "$resource" != kustomization/coop-gmail-vikunja ]]; then
    echo "Refusing restore because dependency ${resource} was already suspended." >&2
    exit 9
  fi
done
backup_cron_was_suspended="$(kubectl -n "$NAMESPACE" get cronjob postgres-backup -o jsonpath='{.spec.suspend}')"

# Enter maintenance before querying any active workload. If any operation below
# fails, the EXIT trap retries the complete fail-closed boundary.
maintenance_started=true
for resource in "${suspend_order[@]}"; do
  suspend_resource "$resource"
done
for resource in "${suspend_order[@]}"; do
  kind="${resource%%/*}"
  name="${resource#*/}"
  [[ "$(kubectl -n flux-system get "$kind" "$name" -o jsonpath='{.spec.suspend}')" == true ]] || {
    echo "Failed to verify suspension of ${resource}." >&2
    exit 5
  }
done
# spec.suspend prevents new reconciles but does not cancel one already applying
# objects. Drain every in-flight Flux operation, then re-read all suspension
# boundaries before touching CronJobs or querying PostgreSQL writers.
for resource in "${suspend_order[@]}"; do
  wait_for_flux_quiescence "$resource"
done
for resource in "${suspend_order[@]}"; do
  kind="${resource%%/*}"
  name="${resource#*/}"
  [[ "$(kubectl -n flux-system get "$kind" "$name" -o jsonpath='{.spec.suspend}')" == true ]] || {
    echo "Flux boundary ${resource} changed while draining reconciliation." >&2
    exit 5
  }
done
# CronJobs remain live objects after their owning Flux Kustomization is
# suspended. Close every schedule race explicitly before the first writer
# query; seed and every Gmail collector are never resumed here.
for cronjob in postgres-backup coop-seed gmail-import-full gmail-import-bootstrap gmail-import-delta gmail-semantic-worker gmail-vikunja-writer; do
  if [[ "$cronjob" == gmail-vikunja-writer ]] \
    && ! kubectl -n "$NAMESPACE" get cronjob "$cronjob" -o name >/dev/null 2>&1; then
    continue
  fi
  kubectl -n "$NAMESPACE" patch cronjob "$cronjob" --type=merge \
    -p '{"spec":{"suspend":true}}' >/dev/null
  [[ "$(kubectl -n "$NAMESPACE" get cronjob "$cronjob" -o jsonpath='{.spec.suspend}')" == true ]] || {
    echo "Failed to verify suspension of cronjob/${cronjob}." >&2
    exit 5
  }
done

# The reviewed desired state now activates Delta. During restore the live CronJob
# must remain suspended while coop-import is reconciled. Flux's resource-level
# quarantine prevents both apply and prune until separately reviewed post-restore
# DB/checkpoint/evidence attestation explicitly authorizes removal and restart.
kubectl -n "$NAMESPACE" patch cronjob gmail-import-delta --type=merge \
  -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null
verify_delta_quarantine || {
  echo "Failed to establish Flux quarantine for cronjob/gmail-import-delta." >&2
  exit 5
}
kubectl -n "$NAMESPACE" patch cronjob gmail-semantic-worker --type=merge \
  -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null
verify_semantic_quarantine || {
  echo "Failed to establish Flux quarantine for cronjob/gmail-semantic-worker." >&2
  exit 5
}
gmail_vikunja_writer_name="$(kubectl -n "$NAMESPACE" get cronjob gmail-vikunja-writer \
  --ignore-not-found -o name)" || {
  echo "Could not determine cronjob/gmail-vikunja-writer state." >&2
  exit 5
}
if [[ -n "$gmail_vikunja_writer_name" ]]; then
  kubectl -n "$NAMESPACE" patch cronjob gmail-vikunja-writer --type=merge \
    -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null
fi
verify_gmail_vikunja_quarantine || {
  echo "Failed to establish Flux quarantine for cronjob/gmail-vikunja-writer." >&2
  exit 5
}
gmail_vikunja_activation_name="$(kubectl -n "$NAMESPACE" get cronjob \
  gmail-vikunja-database-activate --ignore-not-found -o name)" || {
  echo "Could not determine cronjob/gmail-vikunja-database-activate state." >&2
  exit 5
}
if [[ -n "$gmail_vikunja_activation_name" ]]; then
  kubectl -n "$NAMESPACE" patch cronjob gmail-vikunja-database-activate --type=merge \
    -p '{"metadata":{"annotations":{"kustomize.toolkit.fluxcd.io/reconcile":"disabled"}},"spec":{"suspend":true}}' >/dev/null
fi
verify_gmail_vikunja_database_activation_quarantine || {
  echo "Failed to quarantine cronjob/gmail-vikunja-database-activate." >&2
  exit 5
}

assert_no_active_writers() {
  local jobs_json dangerous_jobs
  if ! jobs_json="$(kubectl -n "$NAMESPACE" get jobs \
    -l coop.example.com/postgres-client=true -o json)"; then
    echo "Could not determine active PostgreSQL writer Jobs; refusing restore." >&2
    return 6
  fi
  if ! dangerous_jobs="$(python3 -c '
import json, sys
jobs = json.load(sys.stdin).get("items", [])
for job in jobs:
    conditions = job.get("status", {}).get("conditions") or []
    terminal = any(
        condition.get("type") in {"Complete", "Failed"} and condition.get("status") == "True"
        for condition in conditions
    )
    if not terminal:
        print(job.get("metadata", {}).get("name", "<unnamed-job>"))
' <<<"$jobs_json")"; then
    echo "Could not parse PostgreSQL writer Job status; refusing restore." >&2
    return 6
  fi
  if [[ -n "$dangerous_jobs" ]]; then
    echo "Refusing restore while an active or pending PostgreSQL writer Job exists: ${dangerous_jobs//$'\n'/, }." >&2
    return 4
  fi
}

assert_no_active_writers
kubectl -n "$NAMESPACE" scale deployment/coop-api --replicas=0
kubectl -n "$NAMESPACE" rollout status deployment/coop-api --timeout=180s
verify_api_pods_absent || {
  echo "coop-api Pods, including terminating Pods, did not become absent; refusing restore." >&2
  exit 7
}
# Close the boundary against a Job which appeared while an already-running
# reconciliation was winding down after suspension.
assert_no_active_writers
[[ "$(kubectl -n "$NAMESPACE" get deployment coop-api -o jsonpath='{.spec.replicas}')" == 0 ]] || {
  echo "coop-api did not remain scaled to zero; refusing restore." >&2
  exit 7
}

pod="$(kubectl -n "$NAMESPACE" create -f - -o jsonpath='{.metadata.name}' <<'YAML'
apiVersion: v1
kind: Pod
metadata:
  generateName: coop-restore-
  labels:
    app.kubernetes.io/name: coop-restore
    coop.example.com/postgres-client: "true"
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 70
    runAsGroup: 70
    fsGroup: 70
    seccompProfile: {type: RuntimeDefault}
  containers:
    - name: restore
      image: docker.io/library/postgres:17-alpine@sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24
      command: ["sleep", "3600"]
      env:
        - {name: PGHOST, value: postgres}
        - name: PGDATABASE
          valueFrom:
            secretKeyRef: {name: coop-runtime, key: POSTGRES_DB}
        - name: PGUSER
          valueFrom:
            secretKeyRef: {name: coop-runtime, key: POSTGRES_USER}
        - name: PGPASSWORD
          valueFrom:
            secretKeyRef: {name: coop-runtime, key: POSTGRES_PASSWORD}
      resources:
        requests: {cpu: 100m, memory: 128Mi}
        limits: {cpu: "1", memory: 512Mi}
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: {drop: ["ALL"]}
      volumeMounts:
        - {name: backups, mountPath: /backups}
        - {name: tmp, mountPath: /tmp}
  volumes:
    - name: backups
      persistentVolumeClaim: {claimName: postgres-backups}
    - name: tmp
      emptyDir: {}
YAML
)"
kubectl -n "$NAMESPACE" wait --for=condition=Ready "pod/${pod}" --timeout=180s

# The single-quoted script is intentionally evaluated inside the restore pod.
# shellcheck disable=SC2016
kubectl -n "$NAMESPACE" exec "$pod" -- sh -ec '
  set -eu
  dump="/backups/$1"
  test -f "$dump"
  pg_restore --list "$dump" >/dev/null
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  tmp="/backups/.pre-restore-${stamp}.dump.tmp"
  trap '\''rm -f "$tmp"'\'' EXIT INT TERM
  pg_dump --format=custom --no-owner --no-acl --file="$tmp"
  pg_restore --list "$tmp" >/dev/null
  mv "$tmp" "/backups/pre-restore-${stamp}.dump"
  trap - EXIT INT TERM
  psql --dbname="$PGDATABASE" --set=ON_ERROR_STOP=1 --command="SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid();"
  pg_restore --clean --if-exists --no-owner --no-acl --exit-on-error --single-transaction --dbname="$PGDATABASE" "$dump"
' sh "$DUMP"

fresh_reconcile_observed() {
  local resource_json="$1" expected_generation="$2" requested_at="$3"
  python3 -c '
import json, sys
obj = json.load(sys.stdin)
status = obj.get("status") or {}
conditions = status.get("conditions") or []
ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
try:
    observed = int(status.get("observedGeneration", 0))
    expected = int(sys.argv[1])
except (TypeError, ValueError):
    raise SystemExit(1)
request_handled = not sys.argv[2] or status.get("lastHandledReconcileAt") == sys.argv[2]
valid = observed >= expected and request_handled and ready
raise SystemExit(0 if valid else 1)
' "$expected_generation" "$requested_at" <<<"$resource_json"
}

resume_and_reconcile() {
  local resource="$1" kind name requested_at expected_generation resource_json attempt
  kind="${resource%%/*}"
  name="${resource#*/}"
  expected_generation="$(kubectl -n flux-system patch "$kind" "$name" --type=merge \
    -p '{"spec":{"suspend":false}}' -o jsonpath='{.metadata.generation}')"
  requested_at=""
  # coop-root manages its own manifest. A dynamic requestedAt annotation can
  # be removed by that self-reconcile before the controller records it. Its
  # suspend transition still increments generation, so fresh observedGeneration
  # plus Ready is the strict, race-free completion proof for this one resource.
  if [[ "$resource" != kustomization/coop-root ]]; then
    requested_at="$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)"
    kubectl -n flux-system annotate --overwrite "$resource" \
      "reconcile.fluxcd.io/requestedAt=${requested_at}" >/dev/null
  fi
  for ((attempt = 1; attempt <= RECONCILE_ATTEMPTS; attempt++)); do
    resource_json="$(kubectl -n flux-system get "$kind" "$name" -o json)"
    if fresh_reconcile_observed "$resource_json" "$expected_generation" "$requested_at"; then
      return 0
    fi
    sleep "$RECONCILE_POLL_SECONDS"
  done
  echo "Timed out waiting for fresh reconciliation of ${resource}." >&2
  return 10
}

for resource in "${resume_order[@]}"; do
  if [[ "$resource" == kustomization/coop-semantic || "$resource" == kustomization/coop-gmail-vikunja ]]; then
    # Writer quarantines remain suspended pending separate post-restore review.
    verify_semantic_quarantine || {
      echo "Flux quarantine for cronjob/gmail-semantic-worker was lost." >&2
      exit 5
    }
    verify_gmail_vikunja_quarantine || {
      echo "Flux quarantine for cronjob/gmail-vikunja-writer was lost." >&2
      exit 5
    }
    continue
  fi
  resume_and_reconcile "$resource"
  if [[ "$resource" == kustomization/coop-import ]]; then
    verify_delta_quarantine || {
      echo "Flux quarantine for cronjob/gmail-import-delta was lost during coop-import reconciliation." >&2
      exit 5
    }
  fi
  if [[ "$resource" == kustomization/coop-apps ]]; then
    kubectl -n "$NAMESPACE" scale deployment/coop-api --replicas="${replicas:-2}"
    kubectl -n "$NAMESPACE" rollout status deployment/coop-api --timeout=300s
  fi
done
if [[ "$backup_cron_was_suspended" == true ]]; then
  cron_suspend=true
else
  cron_suspend=false
fi
kubectl -n "$NAMESPACE" patch cronjob postgres-backup --type=merge \
  -p "{\"spec\":{\"suspend\":${cron_suspend}}}" >/dev/null
verify_delta_quarantine || {
  echo "Flux quarantine for cronjob/gmail-import-delta did not survive reconciliation." >&2
  exit 5
}
verify_semantic_quarantine || {
  echo "Flux quarantine for cronjob/gmail-semantic-worker did not survive reconciliation." >&2
  exit 5
}
verify_gmail_vikunja_quarantine || {
  echo "Flux quarantine for cronjob/gmail-vikunja-writer did not survive reconciliation." >&2
  exit 5
}
verify_gmail_vikunja_database_activation_quarantine || {
  echo "Flux quarantine for cronjob/gmail-vikunja-database-activate did not survive reconciliation." >&2
  exit 5
}
restore_succeeded=true
echo "Restore completed from ${DUMP}; API replicas restored to ${replicas}."
