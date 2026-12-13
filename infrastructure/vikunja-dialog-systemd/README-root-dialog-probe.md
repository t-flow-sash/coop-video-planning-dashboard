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

Alle vier Werte sind 40-stellige lowercase Git-Objekt-IDs. `root_manifest` bindet das Root-Probe-Manifest, `release_manifest` bindet davon getrennt das Dialog-Release-Manifest. Die IDs sind nicht austauschbar. Der privilegierte Lifecycle verwendet keinen Checkout und kein Git-Bundle. Stattdessen erzeugt der Root-Owner aus genau diesem sauberen Commit das vollständige private Source-Bundle:

```bash
infrastructure/vikunja-dialog-systemd/update-release-manifest
infrastructure/vikunja-dialog-systemd/update-root-dialog-probe-manifest
infrastructure/vikunja-dialog-systemd/build-root-dialog-probe-bundle /root/private-dialog-bundle
/root/private-dialog-bundle/verify-private-bundle /root/private-dialog-bundle
```

`private-bundle.json` muss dabei bytegleich mit dem committed Manifest sein. Jeder Eintrag enthält kanonischen Bundle-Namen, Repository-Quellpfad, `uid=0`, `gid=0`, Modus und SHA-256. Die Builder-Ausgabe enthält weder `.git` noch `repository.bundle`. Nach dem Aufbau sind das Bundle-Verzeichnis und sämtliche Unterverzeichnisse `0555`; die Verifikation weist schreibbare Bundle-Verzeichnisse fail-closed zurück.

Jede Python-Ausführung in Gate, Bundle-Verifikation, Negativmatrix, Installer und Lifecycle verwendet `-B` sowie `PYTHONDONTWRITEBYTECODE=1`. `PYTHONPYCACHEPREFIX`, `PYTHONPATH`, `PYTHONHOME`, `PYTHONUSERBASE` und User-Site-Einflüsse werden vor der Ausführung entfernt beziehungsweise durch das feste minimale Gate-Environment ersetzt. Die autoritative Reihenfolge lautet `verify` → `matrix` → `verify` → `lifecycle` → `verify`. Matrix und Lifecycle prüfen zusätzlich nach ihren Import-, Installations-, Migrations- und Rollback-Schritten das exakte Bundle-Inventar. Jede Änderung an Bytes oder Modi sowie jedes `__pycache__`, `.pyc`, temporäre, Cache-, Coverage- oder Logartefakt blockiert; nachträgliches Löschen solcher Evidence ist nicht zulässig.

## Root-owned Dateien

Unter `/usr/local/libexec/coop-vikunja-dialog-probe/` werden root:root, nicht symlinkbar und mit den im Gate festgelegten Modi installiert:

- `gate` (`root-dialog-probe-gate`), Installer, descriptor-sicherer `release-tree`-Staging-/Publish-Helfer, Runner, mutierender Quarantäne-Setter, eigenständiger read-only `verify-quarantine`, Installations-, Activation-, Rollback- und Migrationshelfer: `0555`;
- Lifecycle und Negativmatrix: `0555`;
- Unit, Timer, `expected-release.sha256`, `private-bundle.json`, `README.md`, `BEDIENUNG.md`, `ROOT-README.md` und alle Runtime-Sources unter `runtime/apps/api/app/`: `0444`.
- `verify-private-bundle`: `0555`; es prüft die komplette private Baumstruktur vor jedem Installations-Write.

Die Sudoers-Datei wird als `/etc/sudoers.d/coop-vikunja-dialog-probe`, root:root `0440`, installiert und mit `visudo -cf` geprüft. Sie autorisiert ausschließlich den realen CI-Account `gha-coop` für exakt `/usr/local/libexec/coop-vikunja-dialog-probe/gate`, ohne Argument-Wildcard oder weitere sudo-Kommandos. Auf dem vorgesehenen Runner muss `getent passwd gha-coop` die nicht-root UID `992` ergeben. Alle Dateien des erzeugten privaten Bundles werden unter `/usr/local/libexec/coop-vikunja-dialog-probe/` mit demselben relativen Namen, root:root und exakt dem in `private-bundle.json` angegebenen Modus installiert. Verzeichnisse dürfen keine Symlinks und keine Gruppen-/World-Schreibrechte besitzen. Anschließend müssen `verify-private-bundle /usr/local/libexec/coop-vikunja-dialog-probe` sowie `sha256sum -c expected-root-dialog-probe.sha256` aus `/` erfolgreich sein. Erst danach wird die Policy geschrieben.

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
    "release-tree": "<sha256>",
    "run": "<sha256>",
    "quarantine": "<sha256>",
    "verify-quarantine": "<sha256>",
    "verify-installation": "<sha256>",
    "activate": "<sha256>",
    "register-activation-generation": "<sha256>",
    "activation-smoke": "<sha256>",
    "arm": "<sha256>",
    "enable-timer": "<sha256>",
    "rollback": "<sha256>",
    "migrate-state": "<sha256>",
    "rollback-state": "<sha256>",
    "test-root-dialog-lifecycle": "<sha256>",
    "test-negative-dialog-matrix": "<sha256>",
    "coop-vikunja-dialog.service": "<sha256>",
    "coop-vikunja-dialog.timer": "<sha256>",
    "expected-release.sha256": "<sha256>",
    "README.md": "<sha256>",
    "BEDIENUNG.md": "<sha256>",
    "ROOT-README.md": "<sha256>",
    "verify-private-bundle": "<sha256>",
    "private-bundle.json": "<sha256>",
    "runtime/apps/api/app/...": "<sha256 je kanonischem Runtime-Pfad>"
  }
}
```

`caller_uid` ist exakt die über die Account-Datenbank rückgelesene nicht-root UID `992` von `gha-coop`. Sudoers-Accountname, Policy-UID und `SUDO_UID` müssen gemeinsam stimmen. `artifacts` enthält exakt `private-bundle.json` plus jeden darin deklarierten kanonischen Schlüssel – weder weniger noch mehr – mit dem SHA-256 der installierten Datei. `root_manifest` und `release_manifest` müssen jeweils dem richtigen committed Blob entsprechen; vertauschte, fehlende oder manipulierte IDs werden abgelehnt. Keine zusätzlichen Keys, Wildcards oder Pfade sind erlaubt.

## Evidence

Das Gate liest nur vier kanonische newline-terminierte Felder (`commit`, `tree`, `root_manifest`, `release_manifest`) von stdin, attestiert Caller, Policy und die exakte dynamische Artefaktmenge aus `private-bundle.json`, einschließlich Eigentümer, Elternverzeichnissen, Modi und SHA-256. Es kopiert ausschließlich diese bereits attestierten Bytes in ein root-privates temporäres Bundle, validiert dort nochmals exaktes Inventar/Symlinkfreiheit/Hashes und führt den argumentlosen Quarantäne-Verifier gegen den realen Preinstall-Hostzustand aus. Es gibt keinen Repository-Checkout. Commit, Tree und beide Manifest-IDs werden als separate, policygebundene erwartete Werte an den hermetischen Lifecycle übergeben; zusätzlich wird die Release-Manifest-Blob-ID aus den attestierten Bytes berechnet. Das Gate führt `24/24` Parser-Negativmatrix sowie Swap-/Missing-/Manipulation-Regressionen und den Exact-SHA-Installations-/Migrations-/Rollback-/Dormant-Lifecycle einschließlich installierter Dokumentation aus. Fehlende, zusätzliche, symlinkende oder manipulierte Doku-/Runtime-Artefakte blockieren vor der Installation. Der positive Lifecycle ruft `verify-quarantine` vor und nach Migration/Rollback auf, normalisiert den Marker beim Migrations-Preflight idempotent auf `0600` und führt danach die exakten Stage-Helper in einem providerlosen Sandbox-Root aus. Er injiziert und wiederholt die vier Publikationsfenster Register-DB→Activation, Smoke-Ausführung→Receipt, Arm-Receipt→Marker/Quarantäne und Timer-Receipt→Enable einschließlich kompensiertem Enable-Fehler. Für den abschließenden dokumentierten Aufruf `rollback /` startet der kontrollierte systemd-Adapter mit aktivem/aktiviertem Timer und armed Generation; der exakte Rollback stoppt/deaktiviert zuerst, setzt die echte Quarantäne, führt den unveränderten zweifachen `verify-quarantine`-Systemd-Read aus, veröffentlicht den Rollback-Tombstone und entfernt erst danach Stage-Belege und SHA/Tree. Registration und Smoke behalten die Quarantäne, Arm entfernt sie ohne Timerstart, Timer-Enable bleibt no-catch-up, und Rollback stellt den dormanten Quarantäne-Zustand ohne Arm-Marker oder Identitätsdateien wieder her. Erwartete Evidence enthält:

```json
{"activation_smoke_zero_write":"PASS","arm_without_timer":"PASS","dormant":true,"enable_timer_no_catch_up":"PASS","install":"PASS","lifecycle":"PASS","migration":"PASS","negative_matrix":"24/24","preinstall_quarantine":"PASS","register_activation_generation":"PASS","rollback":"PASS"}
```

Der Timer-Crash-Replay hält das unveränderliche Receipt, blockiert Runtime jedoch zusätzlich mit `timer-enable.pending`, bis `enabled/active` und der weiterhin `inactive` bleibende Service robust rückgelesen wurden. Sämtliche Fehler und vorbestehenden inkonsistenten Zustände laufen durch denselben Disable-/Stop-/Quarantäne-Kompensationspfad. Ist dessen Dormant-State nicht verifizierbar, bleibt die Installation hart quarantänisiert und ohne Arm-Marker.

Vor der Probe-Installation akzeptiert der argumentlose Quarantäne-Verifier für Timer und Service den vollständig nicht installierten Zustand `not-found/inactive/dead`. Nach einer Produktinstallation akzeptiert er nur den Timer als `loaded/disabled/inactive/dead` und den vertragsgemäß statischen Service als `loaded/static/inactive/dead`, jeweils aus `/etc/systemd/system`, nicht transient. Dadurch muss der Root-Owner keine Produktiv-Unit nur zur Probeprüfung installieren. Command-Fehler, fehlende oder doppelte Properties, unbekannte Ausgaben sowie enabled/active/activating/failed bleiben BLOCK.

Die Rotation autorisiert weder Merge, Produktionsinstallation, Baseline, Arm, Timerstart, Partner-Versand noch Discord-Cutover.