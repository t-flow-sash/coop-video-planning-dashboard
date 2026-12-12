# Vikunja-Hermes-Dialog, Slice B

`install <root> <sha>` installiert den App-Code aus dem angegebenen Git-Commit unter `/opt/coop-vikunja-dialog/releases/<sha>/apps/api`, pinnt `/etc/coop-vikunja-dialog/source-sha`, installiert Unit, Timer und Runner und legt `restore-quarantine` an. Eine vorhandene `/var/lib/coop-vikunja-dialog/bridge.db` wird nicht ersetzt. Der Installer erzeugt keinen `armed`-Marker und startet oder aktiviert keine Unit.

Produktivkonfiguration liegt root-owned mit Modus `0600` in `/etc/coop-vikunja-dialog/runtime.env`; die attestierte Paket-/Deliverable-Inventarliste liegt ebenso in `/etc/coop-vikunja-dialog/bindings.json`. Beide werden durch systemd als `LoadCredential` bereitgestellt. `runtime.env` benötigt neben den bisherigen Identity-/Providerwerten `GOOGLE_CALENDAR_ID`; `bindings.json` enthält keine Secrets. Der Timer führt explizit `poll-once` aus. Aktivierung ist ein separater, nach Review und zwei Shadows ausgeführter Operatorschritt; `restore-quarantine` wird vom Installer nie entfernt.

Vollständige Baseline-, Shadow-, Aktivierungs-, Kill-Switch-, `SEND_UNCERTAIN`- und Rollback-Schritte stehen in [`../../docs/coop-manager-operator-runbook.md`](../../docs/coop-manager-operator-runbook.md). Der Installer allein autorisiert weder Merge noch Versand oder Discord-Cutover.
