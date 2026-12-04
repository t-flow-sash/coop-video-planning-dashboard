# Coop-Termin-Handler (Review-Kandidat)

Der One-shot-Handler `scripts/coop_due_date_calendar.py` setzt einen von Sascha selbst
konkret genannten Coop-Termin in Vikunja und Google Calendar um. Er ist absichtlich
**nicht** an einen Cronjob, Gmail-Import oder semantischen Worker angebunden.

## Autorisierungsgrenze

Ein Execute-Input muss alle folgenden Felder enthalten:

- stabile, eindeutige `case_id`;
- positive `vikunja_task_id`;
- `authorization.actor` exakt `sascha` (Groß-/Kleinschreibung wird normalisiert);
- nichtleere `authorization.evidence_id` und Saschas konkrete `statement`;
- `start` als ISO-Datum oder ISO-Datum/Uhrzeit;
- `summary`; optional `description`, `attendees` und explizites `end`.

Partner-Mail, vorhandenes Vikunja-Due-Date oder Agenten-Inferenz sind kein zulässiger
Input. `--execute` ist ein expliziter separater Schalter; ohne ihn gibt es keinen Write.

Beispiel nur für einen lokalen Dry-run mit Testdaten:

```json
{
  "case_id": "example-case",
  "vikunja_task_id": 42,
  "authorization": {
    "actor": "sascha",
    "evidence_id": "example-user-message",
    "statement": "Beispieltermin für den Dry-run"
  },
  "summary": "Beispiel-Coop",
  "description": "Nur Testdaten",
  "start": "2030-01-15",
  "attendees": []
}
```

```bash
python scripts/coop_due_date_calendar.py --dry-run --input /path/to/request.json
```

Der Dry-run führt keine Netzwerk- oder Schreiboperation aus und zeigt ausschließlich
redigierte Payloads. Insbesondere werden Fall-ID, Task-ID, Autorisierungstext,
Evidence-ID, Zusammenfassung, Beschreibung und Teilnehmer nicht ausgegeben.

## Zeitsemantik

- Zeitzone ist fest `Europe/Berlin`.
- Nur Datum: echtes Google-Ganztagsevent mit `start.date` und exklusivem `end.date`;
  Vikunja erhält 23:59:59 Uhr des lokalen Fälligkeitstags als UTC-Zeitpunkt.
- Datum/Uhrzeit ohne Ende: 30-Minuten-Marker.
- Explizites Ende: wird unverändert in Berlin normalisiert und muss nach dem Start liegen.
- Nicht existierende lokale DST-Zeiten werden abgelehnt. Mehrdeutige lokale DST-Zeiten
  benötigen einen expliziten UTC-Offset.

## Idempotenz und Read-back

Der private Calendar-Dedupe-Key ist SHA-256 über die kanonische Kombination aus
`case_id` und `vikunja_task_id`. Die privaten `extendedProperties` enthalten zusätzlich
die beiden Bindungswerte und die Contract-Version. Vor einem Insert sucht der Handler
mit `privateExtendedProperty`; genau ein Treffer wird aktualisiert, mehrere Treffer
werden als `REVIEW` abgebrochen. Ein bereits identischer Termin bleibt unverändert.

Nach jedem Calendar-Pfad erfolgt ein unabhängiges `events.get`. Geprüft werden:

- expliziter Zielkalender `primary` samt gepinntem Account-Fingerprint;
- Event-ID, Start, Ende, Ganztag-/Zeitform, `Europe/Berlin`;
- Teilnehmer, HTTPS-Link und private Dedupe-/Fallbindung.

Vikunja wird vor und nach einem eventuellen `POST /api/v1/tasks/{id}` unabhängig mit
einem separaten Read-Token gelesen. Ein bereits identisches Due-Date löst keinen Write
aus. Der Update-Token benötigt nur `tasks:update` und darf unabhängig rotierbar sein.

Calendar wird zuerst vollständig verifiziert. Schlägt danach Vikunja fehl, lautet der
Status `PARTIAL`; ein erneuter expliziter Lauf findet das Event über den stabilen Key,
führt keinen doppelten Insert aus und konvergiert auf das Due-Date. Unsichere oder
abweichende Write-Antworten werden niemals blind wiederholt.

## Credential-Contract

Secrets kommen ausschließlich aus der Prozessumgebung oder einer expliziten
`--env-file`, die exakt Mode `0600` haben muss. Der Handler loggt keine Tokens,
Authorization-Header, Client-Secrets oder Klartext-Account-ID.

Erforderliche Variablen:

```text
GOOGLE_CALENDAR_CLIENT_ID
GOOGLE_CALENDAR_CLIENT_SECRET
GOOGLE_CALENDAR_REFRESH_TOKEN
GOOGLE_CALENDAR_ACCOUNT_SHA256
VIKUNJA_URL
VIKUNJA_TASK_READ_TOKEN
VIKUNJA_TASK_UPDATE_TOKEN
```

`GOOGLE_CALENDAR_ACCOUNT_SHA256` ist der SHA-256-Fingerprint der vom
Calendar-API-Endpunkt für `primary` gelieferten, getrimmten und kleingeschriebenen
Calendar-ID. Der Live-Read-back muss außerdem `Europe/Berlin` liefern. Die OAuth-Freigabe
muss den Calendar-Write-Scope besitzen; ein Scope ist keine Aktionsautorisierung.

Read-only Calendar-Preflight (kein Task-/Event-Write):

```bash
python scripts/coop_due_date_calendar.py --preflight --env-file /mode-0600/calendar.env
```

Produktiver One-shot-Aufruf erst mit einer realen, aktuell von Sascha genannten
Terminangabe:

```bash
python scripts/coop_due_date_calendar.py \
  --execute \
  --env-file /mode-0600/coop-due-date.env \
  --input /mode-0600/authorized-request.json
```

## Statuswerte

- `SUCCESS`: Calendar und Vikunja unabhängig rückgelesen und verifiziert.
- `DRY_RUN`: keine Writes/Netzwerkzugriffe, redigierte Payload-Vorschau.
- `PREFLIGHT_OK`: read-only Primary-Calendar-Bindung verifiziert.
- `PARTIAL`: genau ausgewiesener Teilzustand; kein Blind-Retry.
- `REVIEW`: Dedupe-/Read-back-Abweichung; keine nachgelagerten Writes.
- `FAILED`: kein bestätigter sicherer Gesamtzustand.

Bis zum separaten read-only Security-/Release-Review des exakten Kandidaten-SHA ist
dieser Handler nicht zur produktiven Nutzung freigegeben.
