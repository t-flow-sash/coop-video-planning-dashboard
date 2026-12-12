# Coop Manager – Operator-Runbook (systemd/Container)

Dieses Runbook liefert Artefakte und Prüfschritte. Es aktiviert keinen produktiven Versand. Merge, Installation, Baseline, Shadow, Arm und Discord-Cutover sind getrennte Freigabestufen.

## Sicherheitsgrenze

- Vikunja: Control Plane; Gmail: Evidence/Transport; Discord: Archiv/Ausnahmealarm.
- Human- und Bot-Identität müssen verschieden sein. Der Runtime-Token gehört ausschließlich einem nicht-administrativen, projektbeschränkten Bot.
- Kein produktiver Versand vor unabhängigem PASS für den exakten sauberen SHA, grünem CI, zwei stabilen No-Send-Shadows und expliziter Aktivierungsfreigabe.
- Keine Secrets in Shell-History, Logs, Evidence oder Git. Runtime-Secretdateien: root-owned, Modus `0600`.
- Bestehende 103 Tasks und 61 Roh-Eingänge werden beim Cutover als gesehen versiegelt. Baseline erzeugt keine Runs, Drafts, Approvals, Outbox-Zeilen oder Sends.

## Release-Artefakte

- App: `apps/api/app/vikunja_agent_bridge/`
- Tests: `apps/api/tests/test_dialog_*.py`
- Host-Bundle: `infrastructure/vikunja-dialog-systemd/`
- Nutzerhandbuch: `docs/coop-manager-bedienung.md`
- Discord-Cutover: `docs/discord-coop-cutover-runbook.md` (separate Transaktion, nicht durch Installation ausführen)

## Vor Merge/Installation

```bash
git status --short
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
uv run --project apps/api ruff format --check app tests alembic
uv run --project apps/api ruff check app tests alembic
uv run --project apps/api mypy app
uv run --project apps/api pytest
uv run --project apps/api alembic check
```

Zusätzlich CI-Gates aus `.github/workflows/ci.yml`, Container-Build, Non-root/read-only-Smoke und OCI-Revision prüfen. Ein Dirty-Tree-Build ist keine Release-Attestation.

## Runtime-Konfiguration

`/etc/coop-vikunja-dialog/runtime.env` wird nicht eingecheckt. Erforderliche Schlüsselklassen:

- State/Revision: `DIALOG_STATE_DB`, `DIALOG_SOURCE_SHA`;
- Identity: `DIALOG_HUMAN_USER_ID`, `DIALOG_BOT_USER_ID`, `DIALOG_REQUIRE_IDENTITY=1`;
- Vikunja: URL, Bot-Token, Coop-Projekt/View, HA-Video-Projekt/View/Bucket;
- Hermes: Runs-URL und API-Key;
- Gmail: Pfad zur Authorized-User-Credential-Datei und SHA-256-Fingerprint des erwarteten Accounts.

Werte nie ausgeben. Nur Existenz, Eigentümer/Modus und nicht umkehrbare Fingerprints attestieren.

## Installation bleibt dormant

Der Installer benötigt den freigegebenen Commit und erzeugt weder Arm-Marker noch Timer-Aktivierung:

```bash
sudo infrastructure/vikunja-dialog-systemd/install /root/coop-video-planning-dashboard <EXACT_SHA>
sudo test ! -e /etc/coop-vikunja-dialog/armed
systemctl is-enabled coop-vikunja-dialog.timer  # erwartet: disabled
systemctl is-active coop-vikunja-dialog.timer   # erwartet: inactive
```

Danach installierte Dateien, Source-Pin und Manifest gegen den exakten SHA rücklesen. Die vorhandene SQLite-State-Datei wird nicht ersetzt.

## Migration und Health

Vor jeder State-Änderung konsistente Sicherung anlegen (SQLite-Backup-API oder Dienst gestoppt; nie eine laufend beschriebene Datei blind kopieren). Dann:

Vor `baseline` müssen zwei root-owned Credential-Dateien mit Modus `0600` vorhanden sein:

- `runtime.env` mit den dokumentierten Provider-/Identity-Werten einschließlich `GOOGLE_CALENDAR_ID`;
- `bindings.json` als JSON-Liste mit exakt `coop_task_id`, `deliverable_key`, `video_task_id`, `package_master_id` und `delivery_kind`. Keine Tokens oder Mailadressen gehören in diese Datei.

Beispiel ohne reale IDs:

```json
[{"coop_task_id":123,"deliverable_key":"paket-a:youtube","video_task_id":456,"package_master_id":120,"delivery_kind":"dedicated"}]
```

Der Import ist immutable: dieselbe Coop-ID darf später nicht still auf ein anderes Deliverable, Video oder Paket zeigen. Änderungen benötigen einen expliziten Datenmigrations- und Review-Schritt.

```bash
sudo systemctl stop coop-vikunja-dialog.timer coop-vikunja-dialog.service
sudo /usr/local/libexec/coop-vikunja-dialog/run health
```

Erwartet: JSON `outcome=ok`, aktuelle Schema-Version, exakter `source_sha`, gepinnte Human-/Bot-IDs. Identity-/Projekt-/Label-/Relationsfehler sind Blocker.

## No-Catch-up-Baseline

Baseline genau einmal gegen den versiegelten Cutoff ausführen:

```bash
sudo test ! -e /etc/coop-vikunja-dialog/armed
sudo /usr/local/libexec/coop-vikunja-dialog/run baseline
```

Anschließend SQLite read-only prüfen:

- 103 kanonische Tasks bzw. der live verifizierte Nenner vollständig berücksichtigt;
- 61 Roh-Eingänge bzw. der live verifizierte Nenner klassifiziert;
- aktuelle Kommentare/Event-Keys/Due Dates als gesehen;
- `dialog_run=0`, keine sendefähige Approval-/Outbox-Zeile, kein `SEND_READY`;
- keine Provider-Writes und kein Discord-Write.

Abweichende echte Nenner im Evidence-Record erklären; Zahlen nie passend machen oder doppelt importieren.

## Zwei identische Live-Shadows

```bash
sudo /usr/local/libexec/coop-vikunja-dialog/run shadow > /root/shadow-1.json
sudo /usr/local/libexec/coop-vikunja-dialog/run shadow > /root/shadow-2.json
```

Evidence außerhalb des Repos, ohne PII/Secrets speichern. Beide Läufe müssen dasselbe Image, Mapping, Watermark, State und Lock verwenden und ergeben:

- Provider-Writes `0`;
- Übergänge `0`;
- Outbox `0`;
- `SEND_READY=0`;
- identische relevante Hashes/Counts.

Zusätzlich alle nicht kurzgeschlossenen Read-only-Abhängigkeiten prüfen: Gmail-Thread/MIME/Teilnehmer, letzter Inbound, Task/Aktivität/Topologie, Bot-Profil und Projekt-Allowlist.

Jeder Shadow-Record muss mindestens `comments`, `inbounds`, `bindings`, `package_bindings`, `muted`, `send_ready`, `approvals`, `outbox`, `send_uncertain`, `submitted=0` und `writes=0` enthalten. Der Worker liest dabei jedes Binding gegen die Live-Tasks/Relationen und ermittelt aktuelle Draft-/Approval-/Outbox-Zustände. Mutierende Transportmethoden werden im Shadow durch messende Read-only-Guards blockiert; zusätzlich werden vollständige kanonische Tabelleninhalte innerhalb der Runtime und der komplette logische SQLite-Zustand bereits vor dem Runtime-Aufbau sowie nach dem Lauf verglichen. Eine Schema-Reparatur, ein Update bei unveränderter Zeilenzahl, ein Submit-/Write-Versuch, ein fehlendes Binding, eine abweichende Relation oder ein nicht eindeutig lesbarer Kommentar ist ein Blocker. Deshalb müssen Migration, Binding-Import und Baseline vor dem ersten Shadow abgeschlossen sein.

Vor jedem Poll attestiert die Runtime außerdem Hermes-Run-Submission, Status, Unknown-Reconciliation sowie durable Idempotency mit mindestens 86.400 Sekunden Retention. Fehlt diese Zusage, erfolgt kein Submit.

## Aktivierung nach Reviewer-PASS

Erst nach unabhängigem PASS für denselben SHA/Tree/Image-Digest:

1. State erneut sichern und Gmail/Vikunja neu lesen.
2. Outbox `0`, `SEND_READY=0`, keine geerbte Approval belegen.
3. Root-owned Arm-Marker atomar erzeugen.
4. Timer aktivieren und genau einen ersten no-send Lauf beobachten.
5. Unit-/Timer-Zustand, JSON-Journal, SQLite-Integrität und Provider-Write-Zähler rücklesen.

Keine synthetische Partner-Mail senden. Ein echter Versandsmoke braucht eine neue, eindeutige Sascha-Freigabe an einen realen aktuellen Fall und sofortigen Gmail-SENT-Read-back; andernfalls bei Draft/No-send bleiben.

## Kill-Switch

Bei Verdacht sofort, in dieser Reihenfolge:

```bash
sudo systemctl disable --now coop-vikunja-dialog.timer
sudo systemctl stop coop-vikunja-dialog.service
sudo rm -f /etc/coop-vikunja-dialog/armed
sudo test ! -e /etc/coop-vikunja-dialog/armed
systemctl is-active coop-vikunja-dialog.timer coop-vikunja-dialog.service
```

Dann:

1. State und Journal redigiert sichern;
2. betroffene Task-/Master-Zweige in Vikunja mit `mute` sperren;
3. Gmail `SENT` anhand Thread, Empfänger, Payload und Aktionsschlüssel reconciled prüfen;
4. `SEND_UNCERTAIN` niemals blind erneut senden;
5. Event-Key-Dubletten und letzten Inbound prüfen;
6. erst nach Root Cause, Fix, Exact-SHA-Review, frischer Baseline und zwei neuen Shadows wieder armen.

Das Entfernen des Markers löscht keine Reconciliation-State-Daten.

## Rollback

Rollback pinnt die zuletzt attestierte Release, nicht einen beliebigen Checkout:

1. Timer/Service stoppen und Arm-Marker entfernen.
2. Aktuellen State unverändert sichern – Outbox-/Uncertain-Daten nie verwerfen.
3. Vorherigen freigegebenen Release-Pin wiederherstellen.
4. Datenbankschema nur dann zurückrollen, wenn eine dokumentierte kompatible Downgrade-Migration existiert; standardmäßig Code vorwärts reparieren.
5. `health`, Identity, Schema und read-only Reconciliation ausführen.
6. neue No-Catch-up-Baseline und zwei Shadows; kein Catch-up.

## `SEND_UNCERTAIN`-Recovery

- Worker aus/disarmed lassen.
- Gmail `SENT` vollständig und paginiert nach deterministischer RFC-Message-ID/Aktionsschlüssel prüfen.
- Genau ein vollständig passender Treffer: Read-back belegen, Event-Key einmal append-only schreiben, Zustand auf „Gesendet / wartet auf Partner“ bringen.
- Kein Treffer: kein spontaner Retry; Ursachen- und Approval-Prüfung.
- Mehrere oder widersprüchliche Treffer: `REVIEW`, manueller Abgleich.

Das Ledger bindet den Claim unveränderlich an Task, Actor, Approval-Kommentar, Draft, Payload-Hash, Gmail-Thread, Empfänger, letzten Inbound, Betreff und Reply-Header. `SEND_UNCERTAIN` wird atomar vor dem Gmail-Aufruf gespeichert. Solange keine eindeutige `SENT`-Evidence vorliegt, kann derselbe oder ein neuer Poll keinen zweiten Provider-Aufruf ausführen.

Google-Calendar-Lost-ACK wird analog als `WRITE_UNCERTAIN` gehalten. Nur ein exakt passender Event-Read-back darf auf `VERIFIED` wechseln; anderenfalls bleibt der Task sichtbar in `REVIEW`.

## Discord-Cutover

Erst nach separat freigegebener sendefähiger Aktivierung und erfolgreichem No-send-Smoke. Normalen Scheduler pausieren, nicht löschen; Rolling Summary inhaltserhaltend einfrieren; Threads idempotent archivieren/sperren; Monitoring und Ausnahmealarme unverändert lassen. Keine Catch-up-Nachricht. Rollback nur für Änderungen der aktuellen Cutover-Transaktion.

## Evidence-Record

Ohne Secrets/PII festhalten:

- Repo, Branch, PR, Commit- und Tree-SHA;
- Image-ID/Digest, OCI-Revision und eingebettete Revision;
- Test-/Lint-/Type-/Migration-/Build-Ergebnisse;
- Baseline-Watermark und Hashes, CREATE/UPDATE/REVIEW/Dedupe-Zahlen;
- zwei Shadow-Counts;
- Reviewer-Verdikt gebunden an SHA;
- Unit/Timer/Marker-State;
- Rollback-Pin und State-Backup-Evidence;
- Aktivierung, Discord-Cutover und Live-Smoke jeweils getrennt.
