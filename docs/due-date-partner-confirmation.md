# Due-Date → Partner-Terminbestätigung

## Sicherheitsvertrag

Dieser Worker ist **separat** vom bestehenden Discord→Calendar→Vikunja-One-shot. Er pollt ausschließlich explizit allowlistete Vikunja-Fälle. Ein Due Date ist ein Trigger, nie Versandbeweis. Gmail wird als vollständiger Thread einschließlich `SENT` gelesen; die Entscheidung ist deterministisch und nicht LLM-basiert.

Der eingecheckte Scheduler ist suspendiert, nutzt `shadow`, hat `DUE_CONFIRMATION_ARMED=false` und `DUE_CONFIRMATION_KILL_SWITCH=true`. Dieses PR aktiviert weder CronJob noch Gmail-Send. Live benötigt zusätzlich `DUE_CONFIRMATION_APPROVED_SHA` exakt gleich der beim Image-Build in `/app/image-source-revision` eingebetteten 40-stelligen Git-Revision, einen getrennten Writer-OAuth-Secret und die ausdrückliche Umstellung des Commands auf `live` nach unabhängiger Exact-SHA-Freigabe. Eine frei gesetzte Runtime-Variable ist kein Build-SHA-Beleg.

## Mapping / Bootstrap

`infrastructure/due-confirmation/case-mapping.json` ist das einzige Routing. Kein Fuzzy-Matching. Jeder Eintrag enthält exakt:

- stabile `case_id`, `mapping_version`, `topology` (`single` oder `package_deliverable`), Koop-/Deliverable-Task-ID, optionale Master-Task-ID und HA-Video-Task-ID;
- `kind` (`dedicated` oder `integration`) und die autoritative HA-`source_task_id`;
- exakte Gmail-Thread-, Konto- und Empfängeridentität;
- `language`, `template_version`, bereits verwendete `signature`;
- `due_date_semantics=partner_publication_date`;
- `provenance=sascha-approved:<Beleg>`, positive numerische
  `authorized_vikunja_user_id` sowie explizite Projekt-/Kanban-View-IDs für
  Koop-/Deliverable- und optionalen Master-Task;
- `evidence_attestation_version=gmail-thread-evidence-v1` und eine explizite
  `evidence_kind`-Entscheidung (`none`, `proposal` oder `confirmed`);
- `evidence_message_id`, `evidence_latest_inbound_message_id` und dessen
  `evidence_latest_inbound_timestamp`;
- `evidence_thread_digest` als SHA-256 des kanonischen vollständigen
  Thread-Snapshots. Der Snapshot bindet unter anderem Gmail-Thread-/Message-IDs,
  Body, alle vom Adapter gelesenen Header/Teilnehmer, Labels, Sprache,
  Attachment-Zustand und zusätzlich den Digest des vollständigen Gmail-Message-Objekts;
- `evidence_date=null` nur bei `none`, sonst das manuell attestierte exakte ISO-Datum.

Bootstrap eines Falls:

1. Bei Einzel-Koops Koop-Task und kanonische HA-Video-Task, bei Paketen zusätzlich den Master live lesen. Für Pakete muss der Master Parent des Deliverables und das HA-Video ein zweiter Parent genau dieses Deliverables sein. Der Master ist nie HA-Video oder direkte HA-Quelle.
   Die menschliche Approval-ID bleibt explizit `authorized_vikunja_user_id=1`.
   Sie ist strikt von der dedizierten Bot-ID `2` getrennt. Es gibt keinen Default,
   keinen Username-Fallback und keine erfundene ID; das produktive Mapping bleibt
   bis zu diesem manuellen Bootstrap leer.
2. Vollständigen Gmail-Thread lesen, Partner/Empfänger/Sprache/Signatur prüfen. Den
   kanonischen Digest mit derselben `thread_evidence_digest()`-Implementierung wie
   der Worker erzeugen; nie einen Mailbody oder Digest aus einer gekürzten Ansicht
   übernehmen.

   Read-only Bootstrap-Hilfe (gibt weder Body noch Empfänger aus):

   ```bash
   cd apps/api
   GMAIL_THREAD_ID='<exakte-thread-id>' uv run python - <<'PY'
   import json, os
   from app.due_confirmation.adapters import LiveReadSource
   from app.due_confirmation.core import thread_evidence_digest

   messages = LiveReadSource().thread(os.environ["GMAIL_THREAD_ID"])
   inbound = [message for message in messages if "SENT" not in message.labels]
   latest = max(inbound, key=lambda message: (message.internal_date, message.message_id))
   print(json.dumps({
       "evidence_latest_inbound_message_id": latest.message_id,
       "evidence_latest_inbound_timestamp": latest.internal_date,
       "evidence_thread_digest": thread_evidence_digest(messages),
   }, sort_keys=True))
   PY
   ```

   Der Operator liest/klassifiziert die tatsächliche Evidence weiterhin bewusst;
   dieses Hilfsstück trifft keine Terminentscheidung und schreibt nichts.
3. Die neueste Inbound-Message-ID samt Gmail-`internalDate` binden und die
   Ternärentscheidung bewusst attestieren: `none` heißt positiv geprüft „bis zu
   diesem Inbound keine Partner-Terminzusage/-vorgabe“, `proposal` bindet exakt
   Partner-Message-ID plus vorgeschlagenes ISO-Datum, `confirmed` bindet exakt
   die Evidence-Message plus bereits kommuniziertes ISO-Datum.
4. Mapping-Version erhöhen und Mapping/Fingerprint in einem separaten
   Vier-Augen-Review ergänzen. Das produktive Mapping bleibt bis zu einem realen,
   einzeln geprüften Bootstrap leer. Bestehende Tasks nicht massenmutieren.
5. Bei einem bereits baselinierten Fall ist eine neue Attestation eine bewusste
   Ledger-Rebaseline/Migration bei suspendiertem Worker; der Worker attestiert
   niemals automatisch neu. Vorher unattempted Outbox/Pending prüfen und das
   SQLite-Ledger sichern. Einen `SEND_UNCERTAIN`-Eintrag niemals löschen oder
   rebaselinen, sondern ausschließlich gegen Gmail `SENT` reconciliieren.
6. Erst `baseline`, danach `shadow` ausführen. Der dedizierte Baseline-Lauf schreibt ausschließlich die aktuellen vertrauenswürdigen Due-/Revision-, Source-, Mapping-, Mute- und Aktivitäts-Watermarks. Er übernimmt auch bei bereits vorhandenen Kommentaren keine Approval-Kommentar-ID, Autor-ID oder Approval-Fingerprint und erzeugt weder Transition noch Outbox. Ein später hinzugefügtes Approval bei unverändertem Due/Revision bleibt `NOOP`; erst eine echte spätere Due-Mutation mit neuem exakt passendem Human-ID-1-Approval ist kandidierbar.
7. Mapping-/Relationsdrift, Master↔HA-Direktrelation, unbekannter Actor oder nicht menschliche Änderung führen zu `REVIEW_REQUIRED`. Beispiel-IDs aus manuellen Fällen werden nie produktiv hardcodiert oder allowlistet.

## Vererbbares `mute`-Gate

Der Worker löst die globale Vikunja-Labeldefinition bei jedem Poll live auf. Genau eine case-insensitiv exakte Definition `mute` muss existieren; die numerische Label-ID ist keine Konfiguration. Fehlende, doppelte, mehrdeutige oder nicht lesbare Definitionen beziehungsweise Task-Labelzustände gehen fail-closed auf `REVIEW_REQUIRED`.

- `mute` auf einer Einzel-Koop oder einem Deliverable blockiert diesen Fall.
- `mute` auf einem Package-Master blockiert alle zugeordneten Deliverables; ein gemutetes Geschwister blockiert andere Deliverables nicht.
- Das Gate wird vor Candidate, Outbox-Materialisierung und unmittelbar vor Dispatch erneut gelesen. Approval, Arm-Flag, Status oder Kommentar umgehen es nicht.
- Während `mute` werden aktuelle Due-Date/Revisionen nur als Baseline fortgeschrieben und unattempted Candidates/Intents auditierbar invalidiert. Es gibt keinen Draft, Reply oder Nachfassversand.
- Der erste Poll nach Unmute ist eine reine Re-Baseline. Alte Approvals, Pending-Kandidaten, Outbox-Einträge und Action-Keys werden nicht wiederbelebt; Änderungen aus dem Mute-Zeitraum werden nie nachgeholt.
- Ein bereits als `SEND_UNCERTAIN` markierter möglicher Versand wird trotz Mute ausschließlich gegen Gmail `SENT` reconciled. Es erfolgt niemals ein neuer Sendversuch.

Der Worker konsumiert nur den live verifizierten Labelzustand. Allgemeine natürliche Kommentarautomation zum Setzen oder Entfernen des Labels ist hier ausdrücklich nicht implementiert.

## Actor- und Aktivitäts-Gates

Eine Terminfreigabe ist nur autorisiert, wenn genau ein exakter Approval-Kommentar auf
dem kanonischen Koop-/Deliverable-Task liegt und dessen unveränderliche numerische
Vikunja-Autor-ID exakt `authorized_vikunja_user_id` entspricht. Username und Anzeigename
sind nur Auditdaten. Kommentar-ID, Autor-ID und Approval-Fingerprint werden mit dem
Übergang persistiert, in den Mapping-Fingerprint gebunden und unmittelbar vor Dispatch
erneut gelesen. Fehlende, nichtnumerische, mehrdeutige oder abweichende Actor-Provenienz
invalidiert Approval, Pending und unattempted Outbox fail-closed.

Der mit `VIKUNJA_TOKEN` authentifizierte Worker ist separat als Bot gepinnt:
`VIKUNJA_BOT_USER_ID` muss die positive Ganzzahl `2` sein und
`VIKUNJA_BOT_USERNAME_SHA256` muss den SHA-256 des exakten, unveränderten Usernames
enthalten. Vor jedem Poll und unmittelbar vor dem finalen vollständigen
Control-Plane-Read prüft der Worker mit demselben Token über `GET /api/v2/user` erneut
die Bot-Identität. Danach ist `source.case()` der letzte externe Netzwerkread vor
`begin_dispatch`; zwischen diesem vollständigen Case-Recheck und dem CAS sind keine
weiteren Netzwerkreads zulässig. Nur exakt ID `2`, passender Username-Fingerprint und
`is_admin=false` sind zulässig. Fehlende, boolesche, nichtpositive oder abweichende IDs,
Profil-/Username-/Admin-Drift und jede Kollision mit `authorized_vikunja_user_id=1`
stoppen fail-closed. Ein Kommentar des Bot-Users `2` ist unabhängig von Marker, Text
oder Mapping niemals ein Approval.

Koop-/Deliverable-Task und bei Package-Fällen zusätzlich der Master müssen live aktiv
sein. `done=true`, archivierter Task oder Projekt sowie der kanonische Bucket
`Abgeschlossen / abgesagt / archiviert` sind terminal. Fehlende, doppelte, unbekannte
oder widersprüchliche Projekt-, View-, Bucket- oder Taskdaten führen zu
`REVIEW_REQUIRED`. Der Aktivitäts-Snapshot ist Teil von Pending und unmittelbarem
Pre-Dispatch-Recheck. Ein HA-Video-`done` allein beendet die Koop nicht. `mute` bleibt
ein separates, unabhängig auditierbares Gate. Bereits versuchte/lost-ACK Sends werden
ausschließlich reconciliiert und niemals erneut gesendet.

## Zustände

Fachzustände: `INELIGIBLE`, `DATE_OBSERVED`, `MUTED_BASELINE`, `UNMUTED_REBASELINE`, `REVIEW_REQUIRED`, `UNINFORMED_INTERNAL_DATE`, `ALREADY_CONFIRMED`, `SEND_READY_INITIAL`, `SEND_READY_ACCEPTANCE`, `SEND_READY_CHANGE`, `SEND_INTENT_RECORDED`, `INVALIDATED_MUTED`, `INVALIDATED_EVIDENCE`, `SENT_VERIFIED`, `SEND_UNCERTAIN`, `NOOP`.

Die Implementierung nutzt die für den konkreten Lauf zutreffende Teilmenge. Ohne
exakt passende positive Evidence-Attestation entsteht **niemals** `SEND_READY` –
auch nicht bei einem scheinbar terminfreien Thread. `none` erlaubt nur die
Initialmitteilung des bewusst gesetzten Sascha-Termins; `proposal` nur die
Übernahme des exakt gebundenen ISO-Datums; `confirmed` unterdrückt dasselbe Datum
als `ALREADY_CONFIRMED` und erlaubt eine Änderung nur über die bestehenden
sicheren Change-Gates. Jede neue Inbound-Nachricht und jede Body-, Header-,
Teilnehmer-, Attachment- oder Snapshot-Digest-Drift invalidiert Attestation,
Pending-Kandidat und nie versuchten Outbox-Intent und führt zu Review. Es gibt
keine automatische Re-Attestation und keine LLM-only-Entscheidung.

Die deterministischen Datums-/Zeit-/Risiko-Parser sind nur zusätzliche
Widerspruchsdetektoren. Insbesondere beweist die Abwesenheit eines Regex-Treffers
niemals `none` und kann keine Sendebereitschaft erzeugen. Unbekannte natürliche
Terminformulierungen bleiben deshalb unabhängig von der Regex-Abdeckung sicher.
Attachments, Bedingungen, widersprüchliche Daten, materielle
Scope-/Preis-/Rechtewörter, fremde Teilnehmer, unbekannte Sprache oder fehlender
Inbound-Reply-Target gehen ebenfalls auf Review.

## Persistenz und Idempotenz

Die owner-only SQLite-Datei (`0600`) läuft mit WAL, `synchronous=FULL`, `busy_timeout` und `BEGIN IMMEDIATE`.

`PRAGMA user_version=6` sowie die exakten Tabellen-, Spalten- und Unique-Key-Invarianten
werden beim Öffnen attestiert. Das leere v5-Ledger kann kontrolliert um den
Aktivitäts-Watermark erweitert werden; ein befülltes v5-Ledger verlangt eine
explizite suspendierte Rebaseline/Migration. Ein sonst altes oder teilweise
manipuliertes Ledger startet nicht.

- Transition-Key: SHA-256 über Mapping-Version, Case, Source-Task, alt, neu, Vikunja-Revision und Rebaseline-Epoch.
- Jede Transition speichert zusätzlich Attestation-Version, Enum, Evidence-Message,
  ISO-Datum, neuesten Inbound samt Timestamp und Thread-Digest als auditierbare
  SQLite-Felder sowie Approval-Kommentar-ID, Autor-ID, Approval- und
  Aktivitäts-Fingerprint; der Mapping-Fingerprint bindet dieselben Werte.
- Action-Key: SHA-256 über Konto, Thread, Case, Datum, Actionkind, Template-Version und Rebaseline-Epoch.
- Outbox bindet Thread, Empfänger, Reply-to, den geprüften Reply-Betreff, Sprache, Body-Digest, Template, Datum und deterministische RFC-Message-ID.
- Unique Constraints verhindern zweiten Intent/Commitment; parallele Worker gewinnen nur einen Dispatch-Claim.
- Vor Provider-I/O wird `SEND_UNCERTAIN` committed. Nach Crash/Lost ACK erfolgt **kein Blind-Retry**. Zuerst wird anhand RFC-Message-ID, `SENT`, Thread, Empfänger und Body-Digest reconciled.
- Erfolg ist ausschließlich `SENT_VERIFIED`. Erst dann wird dedupliziert ein append-only-Kommentar an der Koop-Ledger-Aufgabe geschrieben; kein Mailvolltext. Der lokale Kommentarstatus bleibt bis zum erfolgreichen, per Event-Key deduplizierten Append offen, damit ein Crash zwischen Gmail-Verifikation und Vikunja-Kommentar sicher nachgeholt wird.
- Rückkehr zu einem früher verwendeten Datum ist Review.

## Shadow und lokaler Dry-run

Live-read-only:

`VIKUNJA_URL` muss zusammen mit `VIKUNJA_URL_SHA256` (SHA-256 der normalisierten Basis-URL ohne abschließenden Slash) gesetzt sein. Zusätzlich sind `VIKUNJA_BOT_USER_ID=2` und `VIKUNJA_BOT_USERNAME_SHA256` zwingend. Der Username-Fingerprint kann lokal ohne Ausgabe des Tokens mit `printf %s '<exakter-bot-username>' | sha256sum` erzeugt werden. Zulässig sind HTTPS-Basis-URLs oder ein explizit gepinnter HTTP-Loopback-Endpunkt; nicht-loopback HTTP, URL-Credentials, Pfade, Query und Fragmente werden vor jedem Netzwerkzugriff abgelehnt. Der Loopback-Fall ist ausschließlich für einen lokalen, separat kontrollierten Tunnel/Proxy vorgesehen.

```bash
cd apps/api
uv run python -m app.due_confirmation.cli baseline \
  --mapping ../../infrastructure/due-confirmation/case-mapping.json \
  --state /var/lib/coop-due-confirmation/state.sqlite3
uv run python -m app.due_confirmation.cli shadow \
  --mapping ../../infrastructure/due-confirmation/case-mapping.json \
  --state /var/lib/coop-due-confirmation/state.sqlite3
```

Für eine netzlose Probe kann `--fixture <json>` ausschließlich mit `shadow` verwendet werden. Die Ausgabe enthält nur gekürzte Hashes, Zustand, Actionkind und Gate-Grund; keine Bodies, Mailadressen, Task-/Thread-IDs oder Secrets. `ShadowWorker` besitzt technisch keine Sendmethode und erzeugt keine Outbox-Intents. Der Shadow-CLI-Pfad instanziiert ausschließlich `LiveReadSource`; diese Klasse besitzt auch keine Vikunja-Schreibmethode. Die separate `LiveCommentSource` wird nur vom weiterhin nicht deployten `live`-Pfad geladen. Das eingecheckte Shadow-Secret-Beispiel verlangt deshalb einen reinen Read-only-Vikunja-Token.

## Scheduler und Rollout

Artefakte liegen unter `infrastructure/due-confirmation/`. Sie sind absichtlich noch nicht in den Production-Flux-Root aufgenommen. Vor Aktivierung:

1. unabhängiges Release-Review auf exakt dem Image-/Git-SHA;
2. Kustomize-Image auf genau diesen SHA plus Registry-Digest pinnen;
3. RWO-PVC und dedizierten SOPS-Secret bereitstellen; Writer-OAuth nicht mit dem bestehenden GET-only Collector-Secret vermischen;
4. Egress für Gmail-Proxy und die exakte Vikunja-Route ergänzen und testen;
5. Manifest anwenden, aber CronJob suspendiert lassen;
6. manuellen Shadow-Baseline-Job und mindestens einen weiteren Shadow-Poll prüfen;
7. Alerts für Exitcode `2`, `SEND_UNCERTAIN` und `REVIEW_REQUIRED` aktivieren;
8. erst nach Freigabe auf `live` umstellen, das Image mit `--build-arg SOURCE_REVISION=<freigegebener SHA>` bauen, eingebettete Datei und OCI-Revision rücklesen, `DUE_CONFIRMATION_APPROVED_SHA` exakt setzen, Kill-Switch bewusst auf `false`, danach CronJob entsuspendieren.

`concurrencyPolicy=Forbid`, `backoffLimit=0` und maximal ein Send pro Worker-Lauf begrenzen den Blast Radius. Das Intervall ist zweimal stündlich. Hermes-Cron wird nicht verwendet.

## Deaktivierung und Recovery

Sofort-Stopp: CronJob suspendieren und `DUE_CONFIRMATION_KILL_SWITCH=true`; Writer-Credential nötigenfalls providerseitig widerrufen. PVC nicht löschen.

Bei `SEND_UNCERTAIN`:

1. Scheduler suspendieren, keinen Job neu starten und keine Mail manuell duplizieren.
2. Gmail-Thread vollständig inklusive `SENT` lesen.
3. Deterministische RFC-Message-ID/Event-Key, Thread, Empfänger und Body-Digest vergleichen.
4. Exakter Match: Reconciliation-Lauf auf demselben State starten; danach Kommentar-Read-back prüfen.
5. Kein oder widersprüchlicher Match: Zustand unverändert lassen und manuell reviewen. Ein neuer Intent ist verboten.

SQLite-Recovery: Job suspendieren, PVC-Snapshot sichern, `PRAGMA integrity_check` auf einer Kopie ausführen und erst dann wieder mounten. Eine DB-Rücksicherung darf niemals ohne anschließenden vollständigen Gmail-SENT-Abgleich aktiviert werden.

## Observability / Datenschutz

JSON-Logs sind auf Case-/Event-Hash, Zustand, Actionkind und sanitisierten Grund begrenzt. Keine Mailkörper, Adressen, Betreffzeilen, Tokens, Signaturen oder rohe externe Payloads loggen. `SEND_UNCERTAIN`, Mapping-/Relation-Drift und wiederholtes Review sind alarmwürdig.
