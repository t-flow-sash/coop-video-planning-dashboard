# Vikunja ↔ Coop-Agent: Dialogkanal

> **Historischer Kanal: nicht für Influencer-Management aktivieren.** Siehe [Gmail-first-Cutover](influencer-gmail-first-cutover.md); Evidence und Rollback unverändert erhalten.

## Sicherheits- und Fachvertrag

Vikunja ist der natürliche, taskgebundene Gesprächskanal zum Coop-Agenten. Ein Kommentar des verifizierten menschlichen Actors (ID 1) ist eine echte neue Message in genau einer fortlaufenden, zufällig gebundenen Hermes-API-Session. Der Vikunja-Servicebot (ID 2) darf Antworten in denselben Task schreiben, ist aber niemals Freigabe-Actor. Gmail bleibt Kommunikations-SoT.

Der Produkt-Bridge gehören durable Inbox, Task→Session-Bindings, Run-Ledger, Delivery-Outbox und Poll-Reconciliation. Ein Vikunja-Webhook ist nur ein authentifizierter Hint; ein Poller reconciliiert immutable Kommentar-IDs. Webhook-Signaturen sind HMAC-SHA256 über den unveränderten Raw Body. Hermes wird ausschließlich profilgebunden über `/p/<profile>/v1/runs` angesprochen. Vor jeder Aktivierung müssen live advertierte Capabilities für Run-Submission, Status, durable Admission/Idempotenz und Unknown-Recovery vollständig vorliegen; andernfalls bleibt der Kanal fail-closed dormant.

Nur ein terminaler `completed`-Finaltext darf ausgeliefert werden. Interimtexte, Reasoning, Toolausgaben, fehlgeschlagene, abgebrochene, unterbrochene oder unbekannte Runs werden nie in Vikunja veröffentlicht. Profil, Session, Run/Admission, Task, Quellkommentar und Binding-Generation müssen am Final-Delivery-Gate exakt übereinstimmen.

## Unveränderliche Gates

- `(instance, comment_id)` und jeder Delivery-Marker sind persistent eindeutig.
- Turns laufen FIFO je Task; Leases sind restart-sicher und dürfen ablaufen/reclaimed werden.
- Bot-ID 2, eigene Delivery-Marker und importierte Events werden nie als Human-Turn oder Approval verarbeitet.
- Lost ACK: vor jedem Retry vollständig paginiert nach dem stabilen Marker lesen. Ein Treffer = geliefert, kein Treffer = kontrollierter Retry, mehrere Treffer = `REVIEW`.
- `mute` gilt vererbt als harter Kill-Switch. Unmute invalidiert alte Kandidaten/Approvals, setzt eine neue Baseline und erzeugt keinen Catch-up.
- Approvals sind immutable und an Actor, Kommentar, aktuellen Payload-Digest, Task-/Gmail-Evidence sowie Binding-Generation gebunden. Drift invalidiert sie (TOCTOU fail-closed).
- Der Bot darf niemals Approval erzeugen oder erben.
- Externe Gmail-Aktionen, Partnerkommunikation und Discord-Cutover bleiben deaktiviert. Interne Action-Proposals sind keine Ausführung.

## Rollout-Gates

1. `baseline`: vorhandene Kommentare ausschließlich als gesehen markieren; keine Runs/Writes.
2. `shadow`: neue Human-Turns klassifizieren; keine Hermes-Runs/Writes.
3. `reply-only`: erst nach Plattform-Capability-, Security- und Exact-SHA-Gate; nur finale Botantworten.
4. `internal-actions`: separat freigegebene, typisierte interne Vorschläge/Freigaben; kein Gmail-Outbound.
5. `external-outbound`: eigene spätere Freigabe mit vollständigen Gmail-Evidence-/Approval-/TOCTOU-Gates.
6. `discord-cutover`: nochmals separate Freigabe und erst nach belegtem Kanalbetrieb; niemals allein wegen eines Due-Timers.

Aktuell sind Contract, Schema und der dormant gehärtete Dialog-Worker im Repository vorhanden. `reply-only` und `internal-actions` sind Softwarepfade, keine Live-Aktivierung. Deployment bleibt suspendiert; dieses Dokument autorisiert weder Secrets noch Hermes-/Gateway-Konfiguration noch Host-Installation.
