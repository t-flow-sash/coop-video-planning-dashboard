# Discord-Cutover für Kooperationen

## Zweck und Sicherheitsgrenze

Dieses Runbook friert die bisherige Discord-Projektion kontrolliert als historisches, read-only Archiv ein. Danach gilt:

- **Vikunja** ist die alleinige Fall-, Arbeits-, Entscheidungs- und Freigabeoberfläche.
- **Gmail** ist Kommunikations-SoT und Transportnachweis.
- Discord enthält keine laufende Fallpflege, keine Entwürfe und keine Freigaben mehr.
- Discord darf später ausschließlich separat freigegebene, deduplizierte Ausnahmealarme wie `REVIEW`, `SEND_UNCERTAIN` oder Source-Health-Fehler mit Link auf den kanonischen Vikunja-Task erhalten. Aktuell ist kein solcher Discord-Alertpfad belegt; deshalb wird beim Cutover **keiner erzeugt oder aktiviert**.

Der Cutover ist nur gemeinsam mit der **separat freigegebenen periodischen Aktivierung** des produktiven Due-Confirmation-Pfads zulässig. Ein Merge dieses Runbooks, ein erfolgreicher Dry-run oder ein Shadow-PASS autorisiert weder Discord-Writes noch Arm, Timer oder Live-Ausführung. Installation, No-Catch-up-Baseline, Shadows, Arm und Timer-Aktivierung folgen ausschließlich [`infrastructure/due-confirmation-systemd/README-live.md`](../infrastructure/due-confirmation-systemd/README-live.md); die Befehle werden hier bewusst nicht dupliziert.

## Unveränderliche Grenzen

Während Vorbereitung und Ausführung:

- keine Discord-Inhalte oder Threads löschen;
- keine Mails senden und keine Gmail-, Vikunja- oder Kalenderdaten ändern;
- keine neuen Discord-Threads, Nachrichten, Webhooks oder Alertpfade anlegen;
- den Fixture-Shadow-Timer und alle Monitoring-/Sicherheitsalerts weder stoppen noch ändern;
- Staging bleibt `manual-only`; Kubernetes bleibt rein deklarativ und wird nicht angewendet;
- den historischen Cron-Vorläufer `f2013ded4226` weder rekonstruieren noch neu anlegen;
- keine Credentials, Tokens, Mailadressen, Nachrichtentexte oder sonstige PII in Evidence aufnehmen;
- keine installierten Units oder Runner ad hoc patchen und keinen persistenten Due-Confirmation-State löschen.

## Gebundene Ausgangsbasis

Release-Basis:

| Beleg                | Erwartung                                                                 |
| -------------------- | ------------------------------------------------------------------------- |
| `origin/main` Commit | `acb58ab281ff2f5518e607c7c375c218bef8f886`                                |
| Tree                 | `eeba09a5894b9d76095c094f0995317ba85692fc`                                |
| Main-CI              | Run `47736265877`, Attempt `2`, `SUCCESS`                                 |
| geprüftes Image      | `sha256:3f6020d4311fa0273885b06f5247a32fa552c4733a597c27a820808c0805ae25` |

Der Cutover-Owner muss vor der späteren Ausführung den dann freigegebenen Exact-SHA-/Tree-/CI-/Image-Beleg erneut aus der Release-Evidence übernehmen. Die obigen Werte dokumentieren nur die Basis dieses Runbooks; sie sind keine dauerhafte Aktivierungsfreigabe.

Live-Inventar zum Zeitpunkt der Runbook-Erstellung:

| Objekt                         | Erwarteter Zustand                                                                       |
| ------------------------------ | ---------------------------------------------------------------------------------------- |
| Guild                          | `1531749051689861131`                                                                    |
| Coop-Elternkanal               | `1577921309978005585`                                                                    |
| gepinnter Rolling Status       | Message `1577949314674855948`                                                            |
| normaler täglicher Hermes-Cron | Job `8cf648b4755f`, `0 7 * * *`, `Europe/Berlin`, Zielkanal `1577921309978005585`, aktiv |
| historischer Vorläufer         | `f2013ded4226`, nicht in `jobs.json`; Herkunft ungeklärt                                 |
| Due-Confirmation live          | Timer `disabled/inactive`, Service `inactive`, Arm-Marker fehlt, Kill-Switch aktiv       |
| Fixture Shadow                 | Timer `enabled/active`; bleibt unberührt                                                 |
| Staging                        | `manual-only`                                                                            |
| Ausnahmealarm nach Discord     | nicht belegt; Journal ist der einzige belegte Alertpfad                                  |

Historische Thread-Menge (genau 17, beim Befund jeweils `archived=false`, `locked=false`):

```text
1577949027700441169
1577949034256146534
1577949042774769695
1577949048567238778
1577949065218621473
1577949071585452052
1578300262886416498
1578300272063811665
1578300278719909928
1578682465386500197
1578682476405071873
1578689471623463034
1578689479231668265
1578689486005600287
1578689492074762351
1578689497225371720
1578701910448545863
```

## Rollen und Vier-Augen-Grenze

- **Cutover-Owner:** genau ein Writer für Cron-Pause, Rolling-Status-Freeze und Thread-Freeze.
- **Platform-/Activation-Owner:** führt die separat freigegebene periodische Aktivierung nach `README-live.md` aus.
- **Unabhängiger Reviewer:** prüft Exact-SHA, Gates, Evidence und Rollback-Bereitschaft; er führt keine Writes aus.
- **Freigebende Person:** bestätigt das gemeinsame Change Window und beide Freigaben explizit.

Ein Owner darf keine fehlende Freigabe durch einen erfolgreichen Read-only-Check ersetzen. Discord- und Activation-Owner arbeiten seriell anhand derselben Transaktions-ID.

## Exakte minimale Writes

Der Discord-Teil darf ausschließlich folgende Zustandsänderungen erzeugen:

1. **Ein Cron-State-Write:** Job `8cf648b4755f` pausieren; Schedule, Prompt, Modell, Ziel und sonstige Felder unverändert lassen. Nicht löschen und nicht durch einen neuen Job ersetzen.
2. **Ein Message-Edit:** Message `1577949314674855948` in Kanal `1577921309978005585` durch einen kurzen historischen Freeze-Hinweis ersetzen. Der Text nennt Vikunja als alleinige Arbeits-/Freigabeoberfläche, Gmail als Kommunikations-SoT, Discord als read-only Historie und die Transaktions-ID. Er enthält keine Falldaten, PII oder Approval-Aufforderung.
3. **Höchstens ein State-Update je Thread:** Für jeden der 17 IDs `archived=true` und `locked=true` setzen. Bereits vollständig gefrorene Threads sind No-op; es werden keine Nachrichten editiert oder gelöscht.

Die gemeinsam freigegebene periodische Aktivierung ist ein **separater** Write-Satz des Platform-/Activation-Owners: nur die in `README-live.md` definierten Activation-/Arm-/Timer-Änderungen für `due-confirmation-live`. Sie gehört in dieselbe Transaktions-Evidence, ist aber nicht über Discord- oder Cron-Werkzeuge auszuführen. Fixture Shadow, Monitoring, Staging und Kubernetes erhalten exakt null Writes.

Weitere Writes sind verboten. Insbesondere gibt es beim Cutover keinen Catch-up-Post, keinen Abschluss-Post pro Thread und keinen neu gebauten Ausnahmealarm.

## Gates vor jedem Write

Alle Gates müssen in derselben Change-Session read-only erhoben werden. Bei Abweichung: **STOP**, nichts „reparieren“ und die Freigabe neu einholen.

### 1. Release- und Aktivierungsgates

- sauberer, gepushter Exact-SHA; CI für exakt diesen SHA erfolgreich;
- unabhängiges PASS für den send-capable Pfad, nicht nur für Shadow;
- Image-ID, OCI-Revision, eingebettete Revision und freigegebener SHA stimmen überein;
- Installation verifiziert, Kill-Switch aktiv, Arm fehlt, live Timer `disabled/inactive`, live Service `inactive`;
- No-Catch-up-Baseline und zwei identische sendefreie Shadows gemäß `README-live.md` bestanden;
- `transitions=0`, `outbox=0`, `SEND_READY=0`, keine Provider-Writes und kein Mapping-/Watermark-Drift;
- gemeinsames Change Window, Discord-Cutover und periodische Aktivierung separat und explizit freigegeben;
- Rollback-Owner ist erreichbar und die Vorzustands-Evidence ist vollständig.

### 2. Canonical-Control-Plane-Gates

- jede operative Gmail-Kooperation ist Gmail-first als genau ein deduplizierter Vikunja-Fall beziehungsweise als freigegebene Paketstruktur abgedeckt;
- jede INCLUDE-/REVIEW-Zeile ist genau einem Task zugeordnet und jeder Coop-Task genau einer Manifestzeile;
- sieben Buckets, Default-/Done-Semantik, strukturierte Erstbewertung und projektweit eindeutige Event-Keys sind geprüft;
- bestätigte Due Dates, HA-Relationen, Grün-Markierung und Kommunikationsevidence sind bidirektional rückgelesen;
- offene Freigaben liegen ausschließlich in Vikunja; Gmail-IN-/SENT-Stand wurde zuletzt abgeglichen;
- es gibt keine notwendige laufende Discord-Entscheidung, die noch nicht nach Vikunja überführt wurde.

### 3. Discord- und Cron-Preflight

- Cron-Live-Read zeigt genau Job `8cf648b4755f` mit Schedule `0 7 * * *`, Zeitzone `Europe/Berlin`, Ziel `1577921309978005585` und normaler täglicher Übersicht;
- `f2013ded4226` fehlt weiterhin; weder ID noch Funktion existiert als zweiter aktiver Job;
- kein Lauf von `8cf648b4755f` ist in-flight und die letzte Fire-/Delivery-Receipt ist terminal geklärt. Bei unklarem Delivery-Status weder stoppen noch erneut ausführen, sondern abbrechen;
- Elternkanal-Historie wurde bis zum sichtbaren Anfang paginiert, aktive und archivierte Threads wurden zusätzlich abgefragt, und jeder bekannte Thread wurde direkt gelesen;
- die deduplizierte gefundene Thread-Menge ist exakt die oben gelistete 17er-Menge. Zusätzliche oder fehlende IDs erzwingen Re-Inventar und neue Freigabe;
- Rolling Status wurde als Message im Elternkanal gelesen, ist weiterhin gepinnt und sein vollständiger Vorzustand plus SHA-256-Digest ist lokal gesichert;
- alle 17 Threads sind erreichbar; Titel, Parent und aktueller `archived`-/`locked`-Zustand wurden erfasst;
- Bot-/Operator-Rechte reichen zum Pausieren, Editieren, Archivieren und Locken sowie zum späteren Rollback;
- kein belegter Ausnahmealarm wird als angeblich aktiv ausgewiesen.

### 4. Nichtbeeinträchtigungs-Gates

Vorher read-only erfassen und nachher vergleichen:

- Fixture-Shadow-Timer bleibt `enabled/active` und seine letzte bekannte Health-/Monitoring-Evidence driftet nicht;
- bestehende Monitoring-/Sicherheitsalerts und Journalpfade bleiben unverändert;
- Staging bleibt `manual-only`;
- es gibt keinen Kubernetes-Live-Kontext und keinen Apply-/Reconcile-Schritt.

## Dry-run und read-only Preflight

Der Dry-run erzeugt eine lokale, secretfreie Transaktions-Evidence und **keine** Plattformänderung:

1. Transaktions-ID und UTC-/Europe-Berlin-Zeitfenster festlegen.
2. Exact-SHA, Tree, CI, Image und unabhängiges Review attestieren.
3. Gmail/Vikunja-Akzeptanzmanifest und No-Catch-up-/Shadow-Belege prüfen.
4. Cron-Inventar und terminale Delivery-Receipt lesen.
5. Discord-Elternhistorie, Active-/Archive-Listen, Rolling Message und alle 17 Threads lesen.
6. IDs als Sets deduplizieren, sortieren und mit der erwarteten 17er-Menge vergleichen.
7. Für jeden geplanten Write `before`, `desired`, `would_write` und Vorzustandsdigest berechnen.
8. Rollback-Plan aus exakt diesem Vorzustand erzeugen und durch den unabhängigen Reviewer prüfen lassen.
9. Bestätigen, dass alle erwarteten Write-Zähler `0` sind.

Ein leerer API-Response, Pagination ohne belegtes Ende, Rate Limit, Rechtefehler, unklare Receipt oder Digest-Drift ist kein No-op-Nachweis, sondern ein Blocker.

## Transaktionsreihenfolge

Nach erfolgreichem Dry-run und unmittelbar erneuter Prüfung aller Digests:

1. **Transaktion öffnen:** Evidence mit Status `prepared` persistieren; kein Plattform-Write.
2. **Normalpflege pausieren:** ausschließlich Cron `8cf648b4755f` pausieren. Sofort rücklesen: Job existiert genau einmal, ist pausiert, und Schedule/Ziel/Payload-Digest sind unverändert.
3. **Rolling Status einfrieren:** Message `1577949314674855948` nur bei unverändertem Vorzustandsdigest editieren. Message direkt rücklesen, neuen Digest erfassen und Pin-Status prüfen.
4. **Threads deterministisch einfrieren:** die sortierte 17er-Liste seriell abarbeiten. Vor jedem Write direkt lesen; nur bei bekanntem Vorzustand fehlende Zielbits in einem Update auf `archived=true`, `locked=true` setzen. Direkt danach erneut lesen und Receipt erfassen.
5. **Discord-Barriere:** erneut Parent-/Active-/Archive-Inventar bilden, deduplizieren und beweisen, dass exakt alle 17 Threads einmal im Manifest stehen und alle `archived=true`, `locked=true` sind. Keine Nachricht wurde gelöscht.
6. **Periodische Aktivierung:** erst jetzt übernimmt der Platform-/Activation-Owner und arbeitet ausschließlich den separat freigegebenen Abschnitt in `README-live.md` ab. Arm-/Timer-Evidence und erster erwarteter No-send-Smoke werden in derselben Transaktion referenziert.
7. **Nichtbeeinträchtigung:** Fixture Shadow, Monitoring-/Sicherheitsalerts, Journal, Staging und Kubernetes-Zustand read-only gegen den Vorzustand vergleichen.
8. **Commit-Barriere:** nur wenn Discord-Barriere, periodische Aktivierung, No-send-Smoke und Nichtbeeinträchtigung vollständig PASS sind, Transaktion als `committed` markieren. Sonst sofort Rollback.

Diese Reihenfolge minimiert Parallelpflege: Nach der Cron-Pause entstehen keine regulären neuen Discord-Projektionen; Discord wird vor Aktivierung zur Historie. Schlägt die gekoppelte Aktivierung fehl, wird der Discord-Zustand vollständig zurückgesetzt.

## Unterbrechungssicherheit und Retry-Regeln

- Evidence nach jedem bestätigten Write atomar fortschreiben: `planned -> attempted -> verified`.
- Nach Timeout, Verbindungsabbruch oder 5xx nie blind wiederholen. Zuerst dasselbe Objekt direkt lesen.
- Ist der gewünschte Zustand mit passender Transaktions-Evidence sichtbar, als `verified_after_uncertain_ack` erfassen und nicht erneut schreiben.
- Ist sicher der unveränderte Vorzustand sichtbar, darf derselbe idempotente Write höchstens einmal kontrolliert wiederholt werden.
- Ist der Zustand gemischt, unbekannt oder fremd verändert, keine Wiederholung: Transaktion stoppen und Rollback-/Review-Entscheidung verlangen.
- Thread-Updates sind seriell. Ein Fehler stoppt vor der nächsten ID; bereits verifizierte IDs bleiben im Journal und werden beim Rollback rückwärts abgearbeitet.
- Cron niemals neu erstellen. Einen pausierten Job nur dann als eigenen Erfolg akzeptieren, wenn die aktuelle Transaktion den Pause-Receipt enthält; andernfalls Ursache klären.
- Rolling Status nie „best effort“ überschreiben. Digest-Mismatch blockiert.
- Keine Discord-Delivery, Due-Confirmation-Sendung oder Cron-Ausführung als Test auslösen.

## Rollback

Rollback beginnt bei jedem Gate-Fehler nach dem ersten Write oder wenn periodische Aktivierung/No-send-Smoke/Nichtbeeinträchtigung nicht vollständig verifiziert werden kann.

1. Periodischen Live-Pfad zuerst nach dem Abschnitt **Sofortiger Rollback / Kill-Switch** in `README-live.md` durch den Activation-Owner deaktivieren. Persistent State bleibt erhalten.
2. Nur Threads mit verifiziertem Write dieser Transaktion in umgekehrter Reihenfolge auf ihren erfassten Vorzustand zurücksetzen; für die bekannte Basis bedeutet das `locked=false`, `archived=false`. Vor jedem Restore Fremddrift ausschließen und danach direkt rücklesen.
3. Rolling Message nur bei Digest des eigenen Freeze-Texts bytegenau auf den gesicherten Vorzustand zurücksetzen; Pin-Status rücklesen.
4. Cron `8cf648b4755f` nur dann wieder aufnehmen, wenn diese Transaktion ihn nachweislich pausiert hat, seine unveränderlichen Felder weiterhin dem Vorzustand entsprechen und kein unklarer Lauf existiert. Danach Jobzustand und nächste planmäßige Fire-Zeit rücklesen; keinen manuellen Catch-up-Run starten.
5. Thread-Menge erneut dedupliziert inventarisieren und Fixture Shadow, Monitoring, Journal, Staging und Kubernetes-Zustand vergleichen.
6. Evidence als `rolled_back` oder bei unbekanntem Ergebnis als `rollback_incomplete` schließen. Bei `rollback_incomplete` bleibt Live fail-closed; keine Aktivierung und keine improvisierten Ersatzwrites.

Ein späterer neuer Cutover startet mit neuer Transaktions-ID, neuem Live-Inventar, neuer No-Catch-up-/Shadow-Bewertung und neuen Freigaben. Alte Receipts autorisieren keine Wiederholung.

## Deduplizierter Read-back und Abnahme

Die Abnahme ist nur PASS, wenn:

- Cron `8cf648b4755f` genau einmal existiert, pausiert ist und außer dem Pause-State unverändert blieb;
- `f2013ded4226` weiterhin fehlt und kein Ersatzjob entstanden ist;
- Rolling Message genau einmal existiert, gepinnt ist und exakt den freigegebenen Freeze-Text enthält;
- `expected_thread_ids`, `observed_thread_ids` und `verified_thread_ids` als Sets identisch sind, jeweils Kardinalität 17 haben und keine Duplikate enthalten;
- jeder Thread direkt `archived=true` und `locked=true` zurückliefert;
- keine Discord-Nachricht und kein Thread gelöscht wurde;
- Discord normale Fallpflege nicht mehr erhält und kein unbelegter Ausnahmealert als aktiv behauptet wird;
- Vikunja/Gmail-Akzeptanzmanifest weiterhin vollständig ist;
- periodische Aktivierung und erwarteter No-send-Smoke separat PASS sind;
- Fixture Shadow `enabled/active`, Monitoring-/Sicherheitsalerts und Journal unverändert sind;
- Staging `manual-only` und Kubernetes ohne Live-Apply geblieben sind;
- Write-Zähler exakt den erlaubten Grenzen entsprechen: Cron `1`, Rolling Message `1`, Threads `0..17`, sonstiges Discord `0`, Gmail `0`, Vikunja `0`, Kalender `0`, Fixture/Monitoring/Staging/Kubernetes `0`.

## Secretfreies Evidence-Format

Evidence wird außerhalb öffentlicher Logs gespeichert; Repository und PR enthalten nur redigierte Zusammenfassungen. Mindestformat:

```json
{
  "schema": 1,
  "transaction_id": "<opaque-id>",
  "status": "prepared|committed|rolled_back|rollback_incomplete",
  "window": { "started_at": "<iso8601>", "finished_at": "<iso8601>" },
  "release": {
    "commit": "<40hex>",
    "tree": "<40hex>",
    "ci_run": "<id>",
    "ci_attempt": 0,
    "image_id": "sha256:<64hex>",
    "review_verdict": "PASS"
  },
  "approvals": {
    "discord_cutover": "<redacted-receipt-digest>",
    "periodic_activation": "<redacted-receipt-digest>"
  },
  "cron": {
    "job_id": "8cf648b4755f",
    "before_digest": "sha256:<64hex>",
    "after_digest": "sha256:<64hex>",
    "receipt": "<non-secret-id>"
  },
  "discord": {
    "guild_id": "1531749051689861131",
    "parent_channel_id": "1577921309978005585",
    "rolling_message_id": "1577949314674855948",
    "rolling_before_digest": "sha256:<64hex>",
    "rolling_after_digest": "sha256:<64hex>",
    "expected_thread_ids": ["<ids>"],
    "observed_thread_ids": ["<ids>"],
    "verified_thread_ids": ["<ids>"],
    "thread_receipts": { "<thread-id>": "<non-secret-id>" }
  },
  "activation": {
    "runbook": "infrastructure/due-confirmation-systemd/README-live.md",
    "receipt_digests": ["sha256:<64hex>"],
    "no_send_smoke": "PASS"
  },
  "write_counts": {
    "cron": 1,
    "discord_message_edits": 1,
    "discord_thread_updates": 17,
    "discord_other": 0,
    "gmail": 0,
    "vikunja": 0,
    "calendar": 0,
    "fixture_monitoring_staging_kubernetes": 0
  },
  "non_interference": {
    "fixture_shadow": "PASS",
    "monitoring_and_journal": "PASS",
    "staging_and_kubernetes": "PASS"
  },
  "notes": ["<sanitized, no PII>"]
}
```

Digests belegen Bytes oder kanonisch sortierte Metadaten, nicht den Inhalt im Bericht. Discord-Nachrichtentexte, Falltitel, Mailadressen, Tokens, Provider-Payloads und personenbezogene Daten gehören nicht in die Evidence.

## Warum kein Cutover-Skript mitgeliefert wird

Ein neues Skript wäre hier nicht sicherer: Cron, Discord und root-owned systemd-Aktivierung liegen in unterschiedlichen Berechtigungs- und Fehlerdomänen; Discord-Thread-Freeze braucht per Objekt Vorzustandsdigest, direkten Read-back und Fremddrift-Entscheidung; Activation darf ausschließlich über den bereits attestierten Repositorypfad laufen. Ein gemeinsames Skript würde Credentials bündeln, partielle Fehler verdecken oder die geprüfte Activation-Dokumentation duplizieren. Deshalb ist dieses Runbook bewusst die einzige neue Artefaktdatei; spätere Ausführung bleibt seriell, attestiert und unter genau einem Discord-Writer plus getrenntem Activation-Owner.

## Quellenverträge

- [`infrastructure/due-confirmation-systemd/README-live.md`](../infrastructure/due-confirmation-systemd/README-live.md): Installation, Baseline, Shadows, Arm, Timer und Rollback.
- [`docs/due-date-partner-confirmation.md`](due-date-partner-confirmation.md): Due-Confirmation-Fachvertrag, Deduplizierung, Lost-ACK und Observability.
- Hermes-Cron-Dokumentation: <https://hermes-agent.nousresearch.com/docs/user-guide/features/cron> — Pause/Resume getrennt von laufenden Runs; unklare Delivery bleibt fail-closed.
- Fachvertrag `creator-partnership-inbox-operations`: Vikunja als alleinige Control Plane, Gmail als Kommunikations-SoT, Discord nur historische Projektion beziehungsweise separat konfigurierte Ausnahmealarme.
