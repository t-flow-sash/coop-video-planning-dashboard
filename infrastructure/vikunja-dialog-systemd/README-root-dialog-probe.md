# Unabhängige Root-Policy-Rotation: Dialog-Worker

Dieser Schritt gehört dem unabhängigen Platform-/Root-Policy-Owner, **nicht** dem Repo-Writer. Er wird erst für den finalen sauberen Commit ausgeführt.

## Gebundene Identität

Aus dem sauberen Checkout bestimmen:

```bash
commit=$(git rev-parse 'HEAD^{commit}')
tree=$(git rev-parse 'HEAD^{tree}')
root_manifest=$(git rev-parse 'HEAD:infrastructure/vikunja-dialog-systemd/expected-root-dialog-probe.sha256')
release_manifest=$(git rev-parse 'HEAD:infrastructure/vikunja-dialog-systemd/expected-release.sha256')
```

Alle vier Werte sind 40-stellige lowercase Git-Objekt-IDs. `root_manifest` bindet das Root-Probe-Manifest, `release_manifest` bindet davon getrennt das Dialog-Release-Manifest. Die IDs sind nicht austauschbar. Zusätzlich wird aus genau diesem Commit ein Git-Bundle erzeugt; dessen SHA-256 geht in die Root-Policy ein.

## Root-owned Dateien

Unter `/usr/local/libexec/coop-vikunja-dialog-probe/` werden root:root, nicht symlinkbar und mit den im Gate festgelegten Modi installiert:

- `gate` (`root-dialog-probe-gate`), Installer, Runner, mutierender Quarantäne-Setter, eigenständiger read-only `verify-quarantine`, Installations-, Activation-, Rollback- und Migrationshelfer: `0555`;
- Lifecycle und Negativmatrix: `0555`;
- Unit, Timer, `expected-release.sha256`, `repository.bundle`: `0444`.

Die Sudoers-Datei wird als `/etc/sudoers.d/coop-vikunja-dialog-probe`, root:root `0440`, installiert und mit `visudo -cf` geprüft. Sie autorisiert ausschließlich den realen CI-Account `gha-coop` für exakt `/usr/local/libexec/coop-vikunja-dialog-probe/gate`, ohne Argument-Wildcard oder weitere sudo-Kommandos. Auf dem vorgesehenen Runner muss `getent passwd gha-coop` die nicht-root UID `992` ergeben. Das Repository-Bundle wird ausschließlich aus `<commit>` erzeugt und muss den Commit enthalten:

```bash
git bundle create repository.bundle HEAD
git bundle verify repository.bundle
git bundle list-heads repository.bundle
test "$(git rev-parse HEAD)" = "$commit"
```

## Policy

`/etc/coop-vikunja-dialog-probe/policy.json` ist root:root `0444` und hat exakt:

```json
{
  "schema": 2,
  "caller_uid": 992,
  "commit": "<40hex>",
  "tree": "<40hex>",
  "root_manifest": "<40hex>",
  "release_manifest": "<40hex>",
  "artifacts": {
    "gate": "<sha256>",
    "install-bundle": "<sha256>",
    "run": "<sha256>",
    "quarantine": "<sha256>",
    "verify-quarantine": "<sha256>",
    "verify-installation": "<sha256>",
    "activate": "<sha256>",
    "rollback": "<sha256>",
    "migrate-state": "<sha256>",
    "rollback-state": "<sha256>",
    "test-root-dialog-lifecycle": "<sha256>",
    "test-negative-dialog-matrix": "<sha256>",
    "coop-vikunja-dialog.service": "<sha256>",
    "coop-vikunja-dialog.timer": "<sha256>",
    "expected-release.sha256": "<sha256>",
    "repository.bundle": "<sha256>"
  }
}
```

`caller_uid` ist exakt die über die Account-Datenbank rückgelesene nicht-root UID `992` von `gha-coop`. Sudoers-Accountname, Policy-UID und `SUDO_UID` müssen gemeinsam stimmen. `root_manifest` und `release_manifest` müssen jeweils dem richtigen committed Blob entsprechen; vertauschte, fehlende oder manipulierte IDs werden abgelehnt. Keine zusätzlichen Keys, Wildcards oder Pfade sind erlaubt.

## Evidence

Das Gate liest nur vier kanonische newline-terminierte Felder (`commit`, `tree`, `root_manifest`, `release_manifest`) von stdin, attestiert Caller, Policy, Eigentümer, Modi und SHA-256 jedes Root-Artefakts einschließlich des eigenständigen Quarantäne-Verifiers und führt den attestierten argumentlosen Verifier zuerst gegen den realen Preinstall-Hostzustand aus. Erst danach klont es das root-owned Bundle in ein privates temporäres Verzeichnis und übergibt alle Identitäten mit benannten Optionen an den Lifecycle. Dort werden Root- und Release-Manifest-ID getrennt gegen den jeweils richtigen committed Blob geprüft. Das Gate führt `10/10` Parser-Negativmatrix sowie Swap-/Missing-/Manipulation-Regressionen und den Exact-SHA-Installations-/Migrations-/Rollback-/Dormant-Lifecycle aus. Der positive Lifecycle ruft `verify-quarantine` vor und nach Migration/Rollback auf, normalisiert den Marker beim Migrations-Preflight idempotent auf `0600` und erzeugt niemals einen Armed-Marker. Erwartete Evidence enthält:

```json
{"dormant":true,"install":"PASS","lifecycle":"PASS","migration":"PASS","negative_matrix":"10/10","preinstall_quarantine":"PASS","rollback":"PASS"}
```

Vor der Probe-Installation akzeptiert der argumentlose Quarantäne-Verifier für Timer und Service den vollständig nicht installierten Zustand `not-found/inactive/dead`. Nach einer Produktinstallation akzeptiert er nur den Timer als `loaded/disabled/inactive/dead` und den vertragsgemäß statischen Service als `loaded/static/inactive/dead`, jeweils aus `/etc/systemd/system`, nicht transient. Dadurch muss der Root-Owner keine Produktiv-Unit nur zur Probeprüfung installieren. Command-Fehler, fehlende oder doppelte Properties, unbekannte Ausgaben sowie enabled/active/activating/failed bleiben BLOCK.

Die Rotation autorisiert weder Merge, Produktionsinstallation, Baseline, Arm, Timerstart, Partner-Versand noch Discord-Cutover.