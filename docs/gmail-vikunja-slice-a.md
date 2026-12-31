# Gmail → Vikunja Slice A

> **Ablösekandidat: nicht aktivieren.** [Gmail-first-Influencer-Betrieb](influencer-gmail-first-cutover.md) ersetzt diesen automatischen Vikunja-Sink; Ledger und historische Aufgaben bleiben bestehen.

## Scope und Sicherheitsgrenze

Slice A übernimmt ausschließlich bereits persistierte Gmail-Evidence und die deterministischen semantischen Entscheidungen `CREATED`, `UPDATED`, `UNCHANGED` und `REVIEW` in Vikunja. Der Worker besitzt keinen Gmail-, Calendar-, Discord-, Hermes-, Draft- oder Send-Client. `SENT`- und `DRAFT`-Nachrichten werden verworfen; nur echte `IN`-Events dürfen in `gmail_vikunja_event` persistiert werden.

Vikunja ist Ziel und Read-back-Oberfläche, Gmail bleibt Kommunikations-SoT. Die technische Quelle ist der bestehende Gmail-Collector plus semantischer Worker. Genau eine vorab attestierte `GMAIL_VIKUNJA_SOURCE_ID` wird verarbeitet; eine dynamische Auswahl der zuletzt aktiven Quelle ist verboten. Eine Route wird nur aus `semantic_track_route` übernommen; Name, Betreff, Senderdomain oder Ähnlichkeit erzeugen keine Identität.

## Staging

1. `baseline`: legt bei der ersten Ausführung für die gepinnte Source-ID den höchsten vorhandenen Revision-Watermark ab. Auch wenn die erste angeforderte Betriebsart irrtümlich `shadow` oder `live` lautet, wird ausschließlich diese Baseline angelegt. Bestehende Gmail-Ereignisse erzeugen weder Tasks noch Kommentare.
2. `shadow`: verarbeitet nur Revisionen nach der Baseline, erzeugt deterministische Kandidaten-Digests, aber keine externen Writes.
3. Zwei aufeinanderfolgende identische Shadows müssen dieselben Kandidaten-Digests und Zähler ergeben.
4. `live`: ist nur mit `GMAIL_VIKUNJA_ARMED=true`, exakter Bot-/URL-Pin-Prüfung, sieben kanonischen Buckets und einer expliziten produktiven Aktivierung zulässig.

Nach Anlage des Checkpoints ist eine erneute `baseline`-Ausführung verboten; `baseline → live` und jede Regression aus `live` werden abgewiesen. Das vollständige Kandidatenfenster ist auf 25 Revisionen begrenzt. Ein größerer Rückstand oder mehrere gleichzeitig offene Revisionen desselben Tracks stoppt den Lauf, statt nur einen ungeshadowten Teilbestand später live zu schreiben.

Die erste produktive Ausführung darf nur nach erfolgreichem Exact-SHA-Review, grünem PR-/Main-CI, digest-gepinnter Image-Promotion, vorhandenem `vikunja-coop-bot`-Secret und einer engen NetworkPolicy-Route zu Vikunja aktiviert werden. Unmittelbar vor jedem Dispatch attestiert der Worker Bot-Identität, Projekt, View und die vollständige kanonische Bucket-Struktur erneut; erst danach darf die lokale Operation atomar auf `ATTEMPTING` wechseln.

## CREATE / UPDATE / REVIEW

- `CREATE`: die Kombination aus gepinnter Source-ID und stabilem `track_key` erzeugt genau eine `gmail_vikunja_case_binding` und genau einen Vikunja-Task. Source-ID, `case_id`, `record_key` und Gmail-Thread-ID stehen in stabiler technischer Provenienz; Operationsschlüssel sind ebenfalls source-gebunden.
- `UPDATE`: aktualisiert ausschließlich die gebundene Task-ID. Vor dem Write muss der aktuelle Task-Snapshot dem letzten Read-back-Hash entsprechen; lokale Divergenz wird nicht überschrieben.
- `REVIEW`: Feldkonflikte bewahren lokale Werte. Mehrdeutige Route, unbekannte Topologie, fehlende Evidence oder unsicherer API-Write stoppen fail-closed.
- Ein Gmail-Event wird projektweit durch `gmail:<source-id>:<message-id>` dedupliziert. Kommentare werden vollständig paginiert gelesen. Nach unklarer Write-Antwort erfolgt zuerst Reconciliation, niemals ein blinder Retry.
- `ATTEMPTING`/`UNCERTAIN` darf nie erneut mutieren: der vollständige kanonische Write-Payload, sein Digest und die Remote-ID sind dauerhaft im Operationsledger gebunden. Ein Folgelauf liest ausschließlich den exakten Remote-Marker/Payload zurück. Nur ein eindeutiger identischer Treffer mit vollständig identischer Beschreibung schließt die Operation; Abwesenheit oder Abweichung bleibt fail-closed.

## Pakete und Deliverables

Eine Einzel-Kooperation hat genau einen Task. Ein Paket benötigt einen stabilen Master und exakt ein Child pro noch relevantem vereinbartem Deliverable. Erfüllte historische Deliverables werden nicht neu erzeugt. Die Vikunja-Relation wird als `subtask` vom Master zum Deliverable geschrieben und anschließend in beiden Richtungen rückgelesen. Ohne stabile Deliverable-Keys oder bekannte Topologie lautet das Ergebnis `REVIEW`. Ein Paket-Master erhält keine direkte HA-Video-Relation; der Slice erzeugt keine spekulativen HA-Karten.

`mute` blockiert Inbound-Erfassung nicht. Da Slice A keinerlei Draft-/Outbound-Funktion besitzt, kann `mute` hier keinen Versandpfad freigeben. Die dormante gemeinsame Slice-B-Foundation bleibt unverdrahtet.

## Persistenz und Restore

- `gmail_vikunja_sync_checkpoint`: no-catch-up Baseline und Betriebsmodus.
- `gmail_vikunja_case_binding`: stabile Source/Track/Task-Provenienz und Feldbaselines.
- `gmail_vikunja_event`: ausschließlich IN, Message-ID/Event-Key und Kommentar-Read-back.
- `gmail_vikunja_operation`: stabile Operationsschlüssel, Payload-Digests und Unknown-Recovery.

Der dedizierte `gmail_vikunja_writer` erhält erst über den separat suspendierten CronJob `gmail-vikunja-database-activate` LOGIN und ausschließlich explizite SELECT-Rechte auf Evidence sowie INSERT und spaltenbegrenzte UPDATE-Rechte auf die neuen Ledger; `gmail_vikunja_event` ist append-only und besitzt kein UPDATE-Recht. Effektive Rechte über `PUBLIC` werden ebenfalls attestiert. Kein DELETE, TRUNCATE, DDL, Routine-EXECUTE, Gmail-Transport oder Secret-Zugriff. Der semantische Writer erhält keine Rechte auf diese Ledger. Restore suspendiert und quarantänisiert `coop-gmail-vikunja`, `gmail-vikunja-writer` und den Aktivierungs-CronJob; es gibt keine automatische Wiederaktivierung.

## Aktueller Delivery-Blocker

Das GitOps-Artefakt und der Datenbank-Aktivierungsjob sind absichtlich `suspend: true`, der Worker ist `shadow` und unarmed. Es existiert im Repository weder ein verschlüsseltes `gmail-vikunja-db`-/`vikunja-coop-bot`-Secret noch eine verifizierte Vikunja-Egressroute aus `coop-prod`; die NetworkPolicy erlaubt deshalb nur DNS und PostgreSQL. Ohne diese Platform-Owner-Artefakte sind Datenbank-Aktivierung, reale Shadows, produktive Aktivierung und Live-Read-back **BLOCK**. Es darf keine unkontrollierte lokale Produktion als Ersatz gebaut werden.
