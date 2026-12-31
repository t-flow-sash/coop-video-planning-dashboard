# Coop Manager – Operator-Runbook (systemd/Container)

> **Historischer Aktivierungspfad, für Influencer-Management nicht ausführen.** Der [Gmail-first-Ersatzvertrag](influencer-gmail-first-cutover.md) hält Vikunja-Worker quarantänisiert und lässt bestehende Evidence unberührt.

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

`/etc/coop-vikunja-dialog/runtime.env` wird nicht eingecheckt, ist root-owned `0600` und wird ausschließlich per systemd `LoadCredential` an den Runner gereicht. Erforderliche Schlüsselklassen:

- State/Revision: `DIALOG_STATE_DB`, `DIALOG_SOURCE_SHA`;
- Identity: `DIALOG_HUMAN_USER_ID`, `DIALOG_BOT_USER_ID`, `DIALOG_REQUIRE_IDENTITY=1`;
- Vikunja: URL, Bot-Token, Coop-Projekt/View, HA-Video-Projekt/View/Bucket;
- Hermes: Runs-URL und API-Key;
- Gmail: separate root-owned Datei `gmail-authorized-user.json` als systemd Credential, SHA-256-Fingerprint des erwarteten Accounts und stabiler `GMAIL_SOURCE_ID` für `[IN]`/`[OUT]`-Provenienz. Der Safety-Gate liest genau einen ancestor- und entry-gebundenen kanonischen Snapshot; OAuth Refresh verwendet nur diese bereits attestierten Bytes und öffnet den Pfad nicht erneut. Ein frei wählbarer Credential-Pfad in `runtime.env` wird abgewiesen;
- Safety: `DIALOG_ACTIVATION_PATH`, `DIALOG_QUARANTINE_PATH`; der Installer entfernt jede alte Activation und hinterlässt ausschließlich die Quarantäne. Eine Activation entsteht erst nach vollständiger Ceremony-Prüfung.

Werte nie ausgeben. Nur Existenz, Eigentümer/Modus und nicht umkehrbare Fingerprints attestieren.

Der versionierte kanonische Activation-Fingerprint bindet **alle** fachlich wirksamen Routen und Autorisierungen: `VIKUNJA_URL`, `HERMES_RUNS_URL`, Coop-/Video-Projekt-, View- und Bucket-IDs, `mute`-Label, gepinnte Human-/Bot-IDs, `GMAIL_SOURCE_ID`, Account-Fingerprint, Kalender-ID sowie Hashes von Vikunja-Token und Hermes-Key. Das Gmail-Authorized-User-Dokument wird descriptor-sicher gelesen und als kanonischer Hash des vollständigen semantischen JSON gebunden; Pfad, Secretwerte oder rückrechenbare Inhalte erscheinen nicht in Evidence. Drift eines einzelnen Feldes sperrt Registrierung und jeden späteren Runtime-Gate-Aufruf.

Die sechs Ceremony-Receipts und `activation.json` bleiben root-owned `0600`. systemd lädt sie bei jedem Timerlauf neu als private read-only Credentials; die Runtime prüft unmittelbar vor jedem aktivierungssensitiven Schritt per `O_NOFOLLOW`/`fstat` exaktes Inventar, Eigentümer, Modus, Linkzahl, Größe und Inhaltsdigest gegen die Activation-Generation. Löschen, Austauschen, Symlink, Hardlink, Modus- oder Inhaltsdrift blockieren. Die Credential-Kopien sind `0400`; dieser Modus ist in der Unit ausdrücklich gebunden.

OAuth-Refresh-POSTs sind ausschließlich `authentication_exchange`: sie können Token erneuern, aber weder Partnernachrichten noch Kalender-/Vikunja-Fachmutationen erzeugen. Das Per-Provider-Mutationsbudget gilt exakt für externe fachliche Mutationen (`messages/send`, Vikunja-/Kalender-Schreiboperationen), nicht für beliebige HTTP-Schreibmethoden. Die Gmail-Transport-Allowlist klassifiziert Token-Refresh, Provider-Reads und `messages/send`; unbekannte Methoden/Ziele blockieren. Kill-Switch und Runtime-Activation werden vor dem fachlichen Send geprüft; Lost-ACK-Reconciliation nutzt danach nur vollständige Gmail-`SENT`-Pagination.

## Installation bleibt dormant

Der Installer benötigt den freigegebenen Commit und erzeugt weder Arm-Marker noch Timer-Aktivierung:

Der read-only Preinstall-Check akzeptiert nur ein kohärentes Paar: entweder Timer und Service beide `not-found/inactive/dead`, oder Timer `loaded/disabled/inactive/dead` plus Service `loaded/static/inactive/dead`, jeweils nicht transient und exakt aus `/etc/systemd/system`. Jede gemischte Installation, Aktivierung, falsche Fragmentquelle oder instabile zweite Messung blockiert. Nur der Produktinstaller darf vom vollständig abwesenden in den vollständig installierten dormant Zustand wechseln. Derselbe Check läuft in Postinstall, Migration, Rollback und Activation-Preflight fail-closed erneut; sein Ergebnis ist Bestandteil der persistenten Root-Evidence.

```bash
sudo infrastructure/vikunja-dialog-systemd/install-bundle / <EXACT_SHA> <EXACT_TREE>
sudo /usr/local/libexec/coop-vikunja-dialog/verify-quarantine
systemctl is-enabled coop-vikunja-dialog.timer  # erwartet: disabled
systemctl is-active coop-vikunja-dialog.timer   # erwartet: inactive
```

Danach installierte Dateien, Source-Pin, Runtime-Hash und `expected-release.sha256` rücklesen. Die Manifeste attestieren auch `/usr/local/share/doc/coop-vikunja-dialog/README.md` und `BEDIENUNG.md`. Die vorhandene SQLite-State-Datei wird nicht ersetzt. Installation endet immer dormant und quarantänisiert; es gibt weder Activation noch Arm-Marker. Der Installer sichert vor dem ersten Write den vollständigen kontrollierten Zielbaum und stellt bei jedem Fault-Point bestehende Bytes wieder her sowie neu erzeugte Pfade zurück.

## Migration und Health

Vor jeder State-Änderung konsistente Sicherung anlegen (SQLite-Backup-API oder Dienst gestoppt; nie eine laufend beschriebene Datei blind kopieren). Dann:

Vor `baseline` müssen drei root-owned Credential-Dateien mit Modus `0600` vorhanden sein:

- `runtime.env` mit den dokumentierten Provider-/Identity-Werten einschließlich `GOOGLE_CALENDAR_ID`;
- `bindings.json` als JSON-Liste mit exakt `coop_task_id`, `deliverable_key`, `video_task_id`, `package_master_id` und `delivery_kind`. Keine Tokens oder Mailadressen gehören in diese Datei.
- `gmail-authorized-user.json` mit dem Provider-Credential; systemd stellt die kurzlebige Kopie bereit und der Runner setzt den Pfad selbst.

Beispiel ohne reale IDs:

```json
[{"coop_task_id":123,"deliverable_key":"paket-a:youtube","video_task_id":456,"package_master_id":120,"delivery_kind":"dedicated"}]
```

Der Import ist immutable: dieselbe Coop-ID darf später nicht still auf ein anderes Deliverable, Video oder Paket zeigen. Änderungen benötigen einen expliziten Datenmigrations- und Review-Schritt. Zur Laufzeit autorisiert angelegte zusätzliche Bindings sind append-only und bleiben über Neustarts erhalten; der statische Credential-Inhalt muss weiterhin exakt zu allen darin gepinnten Zeilen passen. Solche Laufzeit-Bindings gehören bewusst nicht zum unveränderlichen Activation-Control-Digest, werden aber bei jedem Health-Lauf vollständig auf Attestation, eindeutige Master-Topologie, Projekte und Live-Relationen geprüft. So kann eine freigegebene Bedienaktion die Topologie erweitern, ohne den nächsten Lauf allein durch ihre eigene Persistenz zu sperren.

Nach sicherer Bereitstellung der drei Dateien:

```bash
sudo /usr/local/libexec/coop-vikunja-dialog/verify-installation
```

```bash
sudo systemctl stop coop-vikunja-dialog.timer coop-vikunja-dialog.service
sudo /usr/local/libexec/coop-vikunja-dialog/quarantine set
sudo /usr/local/libexec/coop-vikunja-dialog/migrate-state
```

`migrate-state` benutzt die SQLite-Backup-API, migriert auf Schema 9 (einschließlich durablem `video_create_action`-Ledger), erzeugt eine einmalige Ceremony-ID, bindet sie in `migration-receipt.json` und lässt den Writer quarantänisiert. Ein State mit neuerer Schemaversion wird fail-closed abgelehnt. `rollback-state` akzeptiert ausschließlich das im Receipt gebundene Backup und dessen SHA-256, verlangt gestoppten Service/Timer, nimmt einen exklusiven SQLite-Lock, checkpointet WAL, lehnt Sidecar-Symlinks ab, entfernt WAL/SHM sicher und prüft Integrität sowie Schemaversion vor und nach dem atomaren Austausch.

## No-Catch-up-Baseline

Baseline genau einmal gegen den versiegelten Cutoff ausführen:

```bash
sudo test ! -e /etc/coop-vikunja-dialog/armed
sudo /usr/local/libexec/coop-vikunja-dialog/run baseline \
  | sudo tee /etc/coop-vikunja-dialog/baseline-receipt.json >/dev/null
sudo chmod 0600 /etc/coop-vikunja-dialog/baseline-receipt.json
```

Anschließend SQLite read-only prüfen:

- 103 kanonische Tasks bzw. der live verifizierte Nenner vollständig berücksichtigt;
- 61 Roh-Eingänge bzw. der live verifizierte Nenner klassifiziert;
- aktuelle Kommentare/Event-Keys/Due Dates als gesehen;
- `dialog_run=0`, keine sendefähige Approval-/Outbox-Zeile, kein `SEND_READY`;
- keine Provider-Writes und kein Discord-Write.

Das Receipt bindet Generation, den persistent vor allen Baseline-Writes gespeicherten Kommentar-Cutoff, getrennte Kommentar-/Task-/Roh-Eingang-Nenner, die Kommentar-, Roh-Eingang- und Task-Watermarks samt versiegelter Task-ID-Liste, Inventory-/Binding-Digests, Exact-SHA und die vier Nullinvarianten. Eine versiegelte Baseline kann nicht erneut ausgeführt werden. Ein Crash nach `PREPARING` nimmt beim Reentry ausschließlich denselben Cutoff und dieselbe Task-ID-Liste; danach hinzugekommene Tasks oder Kommentare werden nicht rückwirkend versiegelt, fehlende versiegelte Tasks oder andere Drift blockieren fail-closed.

Abweichende echte Nenner im Evidence-Record erklären; Zahlen nie passend machen oder doppelt importieren.

## Zwei identische Live-Shadows

```bash
sudo /usr/local/libexec/coop-vikunja-dialog/run shadow \
  | sudo tee /etc/coop-vikunja-dialog/shadow-a.json >/dev/null
sudo /usr/local/libexec/coop-vikunja-dialog/run shadow \
  | sudo tee /etc/coop-vikunja-dialog/shadow-b.json >/dev/null
sudo chmod 0600 /etc/coop-vikunja-dialog/shadow-{a,b}.json
```

Evidence außerhalb des Repos, ohne PII/Secrets speichern. Beide Läufe müssen dasselbe Image, Mapping, Watermark, State und Lock verwenden und ergeben:

- Provider-Writes `0`;
- Übergänge `0`;
- Outbox `0`;
- `SEND_READY=0`;
- identische relevante Hashes/Counts.

Zusätzlich alle nicht kurzgeschlossenen Read-only-Abhängigkeiten prüfen: Gmail-Thread/MIME/Teilnehmer, letzter Inbound, Task/Aktivität/Topologie, Bot-Profil und Projekt-Allowlist.

Jeder Shadow-Record besitzt exakt Schema 1; fehlende oder zusätzliche Felder, falsche Typen, boolesche Pseudo-Zähler, ungültige Digests und nichtkanonische JSON-Bytes blockieren. Exakt null sein müssen `comments`, `inbounds`, `bindings`, `package_bindings`, `mute`, `transitions`, `send_ready`, `approvals`, `send_uncertain`, `submitted`, `writes` und `outbox`. Inventarstände werden nicht als scheinbare Mutationszähler ausgegeben, sondern durch `mapping_digest`, `watermark_digest` und `state_digest` gebunden. Beide Receipts müssen dieselbe Ceremony, Exact-SHA, Baseline-Instanz/-Generation und denselben Credential-Fingerprint tragen und byte-, Objekt- und SHA-256-identisch sein. Der Worker liest dabei jedes Binding gegen die Live-Tasks/Relationen. Mutierende Transportmethoden werden im Shadow durch messende Read-only-Guards blockiert; zusätzlich werden vollständige kanonische Tabelleninhalte innerhalb der Runtime und der komplette logische SQLite-Zustand bereits vor dem Runtime-Aufbau sowie nach dem Lauf verglichen. Eine Schema-Reparatur, ein Update bei unveränderter Zeilenzahl, ein Submit-/Write-Versuch, ein fehlendes Binding, eine abweichende Relation oder ein nicht eindeutig lesbarer Kommentar ist ein Blocker. Deshalb müssen Migration, Binding-Import und Baseline vor dem ersten Shadow abgeschlossen sein.

Bei der Anlage eines dedizierten HA-Videos schreibt der Worker vor jeglichem Provider-I/O einen stabilen Action-Claim und wechselt dauerhaft auf `WRITE_UNCERTAIN`. Der Create trägt eine unveränderliche Action-Key-Zeile. Danach – auch bei Timeout, Lost ACK oder Prozessabbruch – wird niemals erneut erstellt und niemals über Titelähnlichkeit adoptiert. Die Reconciliation liest alle Seiten des Zielprojekts und Detaildaten: Nur genau ein Kandidat mit Action-Key, Projekt, exaktem Titel, Due Date und Bot-Identität und ohne widersprüchlichen Marker-Treffer wird übernommen. Null Treffer bleiben uncertain; mehrere oder widersprüchliche Treffer führen zu `REVIEW`.

Vor jedem Poll attestiert die Runtime außerdem Hermes-Run-Submission, Status, Unknown-Reconciliation sowie durable Idempotency mit mindestens 86.400 Sekunden Retention. Fehlt diese Zusage, erfolgt kein Submit.

Nach Baseline und Shadows den vollständigen, noch nicht sendefähigen Live-Preflight ausführen und als root-owned Receipt speichern:

```bash
sudo /usr/local/libexec/coop-vikunja-dialog/run preflight \
  | sudo tee /etc/coop-vikunja-dialog/health-receipt.json >/dev/null
sudo chmod 0600 /etc/coop-vikunja-dialog/health-receipt.json
```

`preflight` prüft ohne sendefähige Activation State-/Schemaversion, exakt eine versiegelte Baseline, `RECORDED`-/Uncertain-/REVIEW-Ledger, offene Admissions, undeliverte Hermes-Runs, Human-/Bot-Pins, Coop- und Video-Projekt, `mute`-Label, jedes persistierte Binding, die vollständig paginierte Topologie in allen Relationsrichtungen, Gmail-Profil, Kalender-ID sowie Hermes-Durable-Idempotency. Nach registrierter Activation führt `health` dieselben Prüfungen plus exakte SHA-, Ceremony-, State-, Binding-, Credential- und Budget-Bindung aus.

## Gestufte Aktivierung nach Reviewer-PASS

Installation, Migration, State-Restore, Generation-Registrierung, Smoke, Arm,
Timer-Freigabe, Quarantäne und Rollback laufen unter demselben nichtblockierenden globalen
Lifecycle-Lock. `dialog lifecycle busy` bedeutet: ohne Mutation abbrechen und
erst nach Abschluss des laufenden Schritts erneut aufrufen. Verschachtelte
Kompensation übernimmt den validierten Lock und wartet nicht auf sich selbst.
Smoke-Pending/-Result, `armed`, Quarantäne und Timer-Pending werden
descriptor-relativ mit exaktem Typ, root-Owner, `0600`, `nlink=1`, Identität und
Payload geprüft. Symlinks (auch dangling), Hardlinks, FIFO, Verzeichnisse und
jede Metadaten-/Payloaddrift bleiben erhalten und blockieren. Ein ungültiger
Smoke-Receipt verhindert zwingend eine zweite Ausführung. Direkte
root-Manipulationen im State-Verzeichnis liegen außerhalb der Vertrauensgrenze;
die Helfer validieren die beobachteten Einträge dennoch bei jedem Zugriff neu.
Evidence-Mutationen akzeptieren ausschließlich den geerbten Lock-Deskriptor,
wenn er inode-identisch zum `lifecycle.lock` desselben Install-Roots ist.
Entfernungen verwenden eindeutige lock-eigene Tombstones und revalidieren beide
Namen vor dem Entfernen des verdrängten Eintrags und erneut vor dem Entfernen
des Tombstones; eine Ersetzung bleibt erhalten und die Operation blockiert.
Arm- und Timer-Replays lesen Receipt, Activation, Smoke und Approval nur über
die kanonische descriptor-sichere Evidence-Prüfung.

Erst nach unabhängigem PASS für denselben SHA/Tree/Image-Digest:

1. State erneut sichern und Gmail/Vikunja neu lesen.
2. Outbox `0`, `SEND_READY=0`, keine geerbte Approval belegen.
3. Externes `review-b-pass.json` mit `source_sha`, `verdict=B-PASS` und derselben Ceremony-ID root-owned `0600` ablegen. Migration, Baseline, beide Shadows und Preflight müssen ebenfalls exakt diese ID tragen.
4. Für jede Stufe eine eigene kanonische, root-owned `0600` Approval-Datei anlegen. Schema: `schema=1`, exakter `stage`-Name, `platform=discord`, unveränderte Discord-`message_id`, exakter Freigabetext und dessen SHA-256. Die Nachricht darf nicht zwischen Stufen wiederverwendet werden.
5. **Generation registrieren:** `sudo register-activation-generation / <EXACT_SHA> <EXACT_TREE> <NEUE_GENERATION> <REGISTER_APPROVAL_JSON>`. Die Generation bindet Commit, Git-Tree, Ceremony, unveränderliches Receipt-Bundle, State/Bindings/Credentials und die exakte Benutzerfreigabe. Beide frischen Shadows müssen zusätzlich exakt die fünf gemessenen Nullfelder `provider_mutations`, `calendar_writes`, `vikunja_writes`, `hermes_writes` und `gmail_business_writes` enthalten; fehlende oder zusätzliche Felder blockieren. Danach bleiben Quarantäne und Kill-Switch aktiv, `armed` fehlt und der Timer bleibt disabled/inactive. Exakte Wiederholung ist idempotent; jede abweichende Wiederholung blockiert. Rollback: `sudo rollback /`; danach ist eine exakte Neuinstallation mit SHA und Tree erforderlich.
6. **Einmaliger No-send-Smoke:** `sudo activation-smoke /`. Er führt genau einen überwachten periodischen Shadow-Pfad aus und schreibt ein unveränderliches Execution-Receipt. `outbox`, `SEND_READY`, `SEND_UNCERTAIN`, Provider-Mutationen sowie Vikunja-, Calendar-, Hermes- und Gmail-Business-Writes müssen alle `0` sein. Quarantäne, Disarm und disabled Timer bleiben unverändert. Rollback wie in Stufe 5; ein zweiter abweichender Smoke ist verboten.
   Register, Smoke, Arm, Timer-Freigabe, Rollback, Quarantäne und Installation verwenden dieselbe nichtblockierende Lifecycle-Sperre. Parallelaufrufe verlieren mit Exit 75 ohne Artefakte zu löschen. Jeder vorhandene, auch hängende oder falsch typisierte Evidence-Eintrag muss den exakten root:root/`0600`/Ein-Link-/Payload-Vertrag erfüllen; andernfalls stoppt die Stufe. Manuelle gleichzeitige root-Manipulation im selben State-Verzeichnis ist außerhalb des Betriebsmodells, wird aber unmittelbar vor Veröffentlichung und descriptor-relativer Entfernung erneut geprüft.
7. **Armen:** Mit einer neuen Discord-Freigabe `sudo arm / <ARM_APPROVAL_JSON>`. Nur ein exakt gebundener erfolgreicher Smoke ist zulässig. Die Stufe schreibt Receipt und Arm-Marker, entfernt danach die Quarantäne, startet/aktiviert aber weder Timer noch Service. Rollback: `sudo rollback /`; danach exakte Neuinstallation mit SHA und Tree und `verify-quarantine`.
8. **Timer freigeben:** Mit einer dritten frischen Freigabe `sudo enable-timer / <TIMER_APPROVAL_JSON>`. Die Stufe verlangt Arm- und Smoke-Receipt, `disabled/inactive`, schreibt Receipt plus Pending-Sperre, aktiviert ausschließlich `coop-vikunja-dialog.timer` und entfernt die Sperre erst nach exaktem Rücklesen von `enabled/active` bei weiter `inactive` bleibendem Service. Jeder Verzeichniseintrag an `timer-enable.pending` blockiert die Runtime, auch ein hängender Symlink. Replay und Entfernung verlangen deskriptorgebunden exakt root:root, regulär, `0600`, ein Link und Payload `pending\n`; jede Abweichung bleibt erhalten und löst fail-closed Kompensation aus. Jeder Command-/Readback-Fehler, jede Abweichung und jeder vorbestehende inkonsistente Zustand führt durch denselben Kompensationspfad: Timer deaktivieren/stoppen, Service stoppen, Quarantäne setzen (Arm-Marker entfernen) und `disabled/inactive/inactive` robust verifizieren. Scheitert diese Verifikation, bleibt die Installation hart gesperrt und quarantänisiert; das Receipt bleibt zur Prüfung erhalten. Vor einem Replay ist erneut zu armen. `Persistent=false` verhindert Catch-up. Rollback: `sudo rollback /`; danach ist die exakte Neuinstallation mit SHA und Tree und `verify-quarantine` erforderlich.
9. Unit-/Timer-Zustand, JSON-Journal, SQLite-Integrität und alle Write-Zähler rücklesen.

`activate` ist absichtlich fail-closed stillgelegt. Keine der drei Lifecycle-Freigaben ist eine Partner-Mail-, Kalender- oder sonstige Business-Write-Freigabe. Für jeden einzelnen Versand gilt weiterhin der bestehende aktuelle, nachrichtenbezogene Approval-Vertrag; eine pauschale Aktivierungsfreigabe darf ihn nie ersetzen.

Keine synthetische Partner-Mail senden. Ein echter Versandsmoke braucht eine neue, eindeutige Sascha-Freigabe an einen realen aktuellen Fall und sofortigen Gmail-SENT-Read-back; andernfalls bei Draft/No-send bleiben.

## Kill-Switch

Bei Verdacht sofort, in dieser Reihenfolge:

```bash
sudo systemctl disable --now coop-vikunja-dialog.timer
sudo systemctl stop coop-vikunja-dialog.service
sudo /usr/local/libexec/coop-vikunja-dialog/quarantine set
sudo /usr/local/libexec/coop-vikunja-dialog/verify-quarantine
systemctl is-active coop-vikunja-dialog.timer coop-vikunja-dialog.service
```

Dann:

1. State und Journal redigiert sichern;
2. betroffene Task-/Master-Zweige in Vikunja mit `mute` sperren;
3. Gmail `SENT` anhand Thread, Empfänger, Payload und Aktionsschlüssel reconciled prüfen;
4. `SEND_UNCERTAIN` niemals blind erneut senden;
5. Event-Key-Dubletten und letzten Inbound prüfen;
6. erst nach Root Cause, Fix, Exact-SHA-Review, frischer Baseline und zwei neuen Shadows wieder armen.

Quarantäne, Activation und Kill-Switch werden unmittelbar vor **jedem einzelnen** Hermes-, Vikunja-, Calendar- und Gmail-Provider-Write geprüft. Auch „Task anlegen“ und „danach Bucket setzen“ verbrauchen zwei separat persistierte Mutationsplätze. Die Activation-Generation begrenzt externe Writes und Partner-Sends dauerhaft pro Generation; PID, Prozessneustart oder direkter CLI-Aufruf setzen das Budget nicht zurück. State-, Binding-, Credential-, Receipt- oder SHA-Drift invalidiert das Gate. Das Setzen der Quarantäne löscht keine Reconciliation-State-Daten.

## Rollback

Rollback akzeptiert bewusst keine vom Aufrufer behauptete SHA-/Tree-Identität. Er setzt den Worker dormant und erzwingt anschließend den attestierten Neuinstallationspfad:

1. Timer deaktivieren/stoppen und Service stoppen; Befehlsfehler sind fatal, die Quarantäne wird trotzdem gesetzt und bleibt erhalten.
2. Quarantäne setzen, Arm-Marker entfernen und mit zwei stabilen realen systemd-Reads den dormanten Zustand verifizieren. Vor erfolgreicher Verifikation bleibt jede Activation-/Receipt-/SHA-/Tree-Datei unverändert.
3. Aktuellen State unverändert sichern – Outbox-/Uncertain-Daten nie verwerfen.
4. Mit `rollback /` atomar einen fail-closed Rollback-Tombstone veröffentlichen und erst danach Activation, Pending-Smoke-Ergebnis, Smoke-, Arm- und Timer-Receipts, Arm-Marker sowie beide lokalen SHA-/Tree-Attestierungen entfernen; die Quarantäne und der Tombstone bleiben aktiv. Derselbe Ablauf ist nach jeder Aktivierungsstufe zulässig. Anschließend ausschließlich mit `install-bundle / <PREVIOUS_EXACT_SHA> <PREVIOUS_EXACT_TREE>` aus dem attestierten Release neu installieren; erst dieser Pfad entfernt den Tombstone und publiziert wieder das verifizierte Paar.
5. Datenbank nur mit `rollback-state /` aus dem gehashten Migrations-Receipt zurückrollen. Ohne kompatibles Receipt Code vorwärts reparieren.
6. `health`, Identity, Schema und read-only Reconciliation ausführen.
7. neue No-Catch-up-Baseline und zwei Shadows; kein Catch-up.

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
