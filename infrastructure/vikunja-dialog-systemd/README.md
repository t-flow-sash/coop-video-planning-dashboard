# Vikunja-Hermes-Dialog – Exact-SHA-Bundle

`install-bundle <root> <sha>` archiviert ausschließlich `apps/api/app` aus dem angegebenen Git-Commit nach `/opt/coop-vikunja-dialog/releases/<sha>/apps/api`, erzeugt dafür `runtime.sha256` und installiert die im `expected-release.sha256` gebundenen Units und Helfer. Eine vorhandene `/var/lib/coop-vikunja-dialog/bridge.db` wird nicht ersetzt. Installation endet immer dormant: Timer/Service werden nicht gestartet, `restore-quarantine` wird gesetzt und `activation.json` enthält `armed=false`, `kill_switch=true`.

Produktivkonfiguration liegt root-owned `0600` in `/etc/coop-vikunja-dialog/runtime.env`; die attestierte Paket-/Deliverable-Inventarliste liegt ebenso in `bindings.json`, das Gmail-Authorized-User-Credential getrennt in `gmail-authorized-user.json`. systemd reicht alle drei ausschließlich per `LoadCredential` an den Runner weiter; der Gmail-Pfad ist nicht über `runtime.env` überschreibbar. Das Binding enthält keine Secrets. Paket-Master haben keine `video_task_id`; Deliverables benötigen die konkrete Video-ID sowie die attestierte Relationsrichtung.

Root-owned Exact-SHA-Evidence:

- `expected-release.sha256`: alle installierten statischen Bundle-Bytes;
- `expected-root-dialog-probe.sha256`: Root-Gate, Sudoers-Regel, Lifecycle, Negativmatrix, Installer und Release-Manifest;
- `verify-quarantine`: eigenständige read-only Attestation von Marker, Modus, Owner, Disarm und dormant Units;
- `root-dialog-probe-gate`: akzeptiert nur das unabhängig allowlistete Commit-/Tree-/Root-Manifest-/Release-Manifest-Tupel; beide Manifest-IDs werden benannt und getrennt geprüft;
- `test-root-dialog-lifecycle`: Exact-SHA-Installation, Quarantäne, versionierte State-Migration, kompatibler Rollback und abschließender Dormant-State;
- `test-negative-dialog-matrix`: malformed/dirty/abweichende Tupel fail-closed.

Installer, Migration und Restore setzen den Quarantänemarker symlinkfest und idempotent mit `0600` und verifizieren ihn anschließend. `migrate-state` erstellt unter Quarantäne ein SQLite-API-Backup und ein gehashtes Receipt. `rollback-state` akzeptiert ausschließlich dieses Receipt. `activate` prüft Migration, versiegelte Baseline, zwei identische No-Send-Shadows, vollständiges Health-Receipt und externes B-PASS, schreibt die neue Activation-Generation atomar und startet weiterhin keinen Timer. `rollback` pinnt nur ein bereits vorhandenes Release und hinterlässt es disarmed/quarantänisiert.

Die unabhängige Root-Policy-Rotation ist kein Repo-Writer-Schritt. Vollständige Baseline-, Shadow-, Health-, Aktivierungs-, Kill-Switch-, `SEND_UNCERTAIN`- und Rollback-Abläufe stehen in [`../../docs/coop-manager-operator-runbook.md`](../../docs/coop-manager-operator-runbook.md). Discord-Cutover bleibt separat nach B-PASS.