# Coop-Termin-Handler (Security-/Release-Review-Kandidat)

`scripts/coop_due_date_calendar.py` ist ein expliziter One-shot-Handler. Er ist an keinen
Cronjob, Importer oder semantischen Worker angebunden. Ein produktiver Lauf ist bis zur
separaten read-only Abnahme des exakten Kandidaten-SHA gesperrt.

## Vertrauenswürdige Autorisierung

Ein Execute-Input enthält nur eine Discord-Referenz, niemals selbst attestierte
`actor`-, `statement`- oder Task-ID-Felder:

```json
{
  "case_id": "coop-case-123",
  "authorization": {
    "guild_id": "123456789012345678",
    "channel_id": "234567890123456789",
    "message_id": "345678901234567890"
  },
  "summary": "Coop-Abgabe Example Brand",
  "description": "Interne Notiz",
  "start": "2030-01-15",
  "attendees": []
}
```

Bei `--execute` lädt der Resolver die Nachricht live über Discord REST v10. Er akzeptiert
sie ausschließlich, wenn Guild und Channel den fest konfigurierten IDs entsprechen,
`author.id` der fest gepinnten Sascha-User-ID entspricht, Nachrichten-ID und Timestamp
valide sind und `edited_timestamp` leer ist. Natürlicher oder mehrdeutiger Text wird
fail closed abgelehnt. Zulässig ist exakt:

```text
/coop-termin case=<fall-id> start=<ISO-Datum-oder-Datetime> [end=<ISO-Datum-oder-Datetime>]
```

Fall, Start und Ende im Arbeits-Payload müssen exakt dem live gelesenen Command
entsprechen. Ein Replay derselben Nachricht ist nur für dieselbe Bindung idempotent;
widersprüchliche Daten werden abgelehnt. Die Vikunja-Task-ID darf nicht im Payload
stehen. Sie kommt aus einer separaten Mode-0600-JSON-Datei `COOP_CASE_TASK_MAP_FILE`,
die Fall-ID auf Task-ID abbildet.

## Zeitsemantik

- feste Zeitzone `Europe/Berlin`;
- Datum: echtes Ganztagsevent, exklusives `end.date`, Vikunja 23:59:59 lokal als UTC;
- DateTime ohne Ende: 30-Minuten-Marker;
- explizites Ende muss nach Start liegen;
- nicht existierende Berlin-DST-Zeiten werden abgelehnt, mehrdeutige lokale Zeitpunkte
  benötigen einen Offset.

## Race-sicherer Calendar-Upsert

Der Handler leitet aus der kanonischen Fall-/Task-Bindung sowohl einen privaten
SHA-256-Dedupe-Key als auch eine deterministische Google-Event-ID im zulässigen
Base32hex-Alphabet (`a-v`, `0-9`) ab. Er arbeitet mit `events.get` und anschließendem
Insert unter genau dieser ID. HTTP 409 bei parallelem Insert wird mit `events.get`
aufgelöst. Auch ein Insert-/Update-Lost-ACK wird einmalig per `events.get` reconciled;
es gibt keinen Blind-Retry. Dadurch können parallele Läufe nur ein Event erzeugen.

Nach jedem Pfad ist ein unabhängiges `events.get` zwingend. Verifiziert werden ID,
Summary, Start/Ende, Teilnehmer, HTTPS-Link und private Properties einschließlich
Fall-, Task- und Autorisierungsbindung. Abweichungen enden in `REVIEW`.

## Vikunja-Lost-ACK

Vor dem Dispatch wird der Status `UPDATE_ATTEMPTED` gesetzt. Bei Timeout oder anderem
unklarem Write-Fehler folgt zwingend ein Read-back:

- Zielwert vorhanden: `UPDATE_RECONCILED`, anschließend nochmals normaler Read-back;
- Zielwert nicht vorhanden oder Read-back unklar: `PARTIAL` mit `WRITE_UNCERTAIN`;
- nach möglichem Dispatch wird niemals `NOT_ATTEMPTED` gemeldet.

Ein bereits identischer Due-Wert bleibt ohne Write `UNCHANGED`.

## Credential- und Scope-Gate

Secrets kommen nur aus der Umgebung oder einer Mode-0600-`--env-file`; Tokenwerte oder
Hashes von Tokenwerten werden nicht geloggt. Erforderlich sind:

```text
DISCORD_BOT_TOKEN
DISCORD_GUILD_ID
DISCORD_AUTHORIZATION_CHANNEL_ID
DISCORD_SASCHA_USER_ID
COOP_CASE_TASK_MAP_FILE
GOOGLE_CALENDAR_CLIENT_ID
GOOGLE_CALENDAR_CLIENT_SECRET
GOOGLE_CALENDAR_REFRESH_TOKEN
GOOGLE_ACCOUNT_SHA256
GOOGLE_CALENDAR_ID_SHA256
GOOGLE_APPROVED_SCOPES
VIKUNJA_URL
VIKUNJA_TASK_READ_TOKEN
VIKUNJA_TASK_UPDATE_TOKEN
```

Google wird providerseitig über `oauth2.googleapis.com/tokeninfo` geprüft: tatsächlich
gewährte Scopes müssen innerhalb `GOOGLE_APPROVED_SCOPES` liegen und mindestens
`calendar` oder `calendar.events` enthalten. Die gelieferte Account-E-Mail muss zum
gepinnten `GOOGLE_ACCOUNT_SHA256` passen. Zusätzlich wird `primary` live gelesen und
gegen `GOOGLE_CALENDAR_ID_SHA256` sowie `Europe/Berlin` geprüft. Ein bestehender
Gmail+Calendar-Grant ist zulässig, wenn alle gewährten Scopes explizit in der Allowlist
stehen. Scope ist weiterhin keine Aktionsautorisierung.

Vikunja Read- und Update-Token müssen verschieden sein. Der Handler liest `/api/v1/routes`
mit beiden Tokens und verlangt die dort veröffentlichten `tasks.read_all`- und
`tasks.update`-Routen. **Wichtig:** Vikunja 2.8 veröffentlicht über `/routes` nur den
allgemeinen Berechtigungskatalog, nicht die tatsächlich dem aufrufenden API-Token
erteilten Scopes. Deshalb behauptet der Handler keine nicht belegbare Least-Privilege-
Attestation: `--execute` blockiert fail closed mit
`vikunja_granted_scopes_not_provider_verifiable`, bevor irgendein Write erfolgt. Erst
eine authentische providerseitige Token-Metadatenquelle, die Read-Token = nur nötige
Reads und Update-Token = exakt `tasks.update` beweist, darf dieses Gate ersetzen.

## Modi

```bash
# Rein lokal: keine Netzwerkzugriffe und keine Writes
python scripts/coop_due_date_calendar.py --dry-run --input request.json

# Read-only Google-Grant-, Account- und Primary-Calendar-Prüfung
python scripts/coop_due_date_calendar.py --preflight --env-file /mode-0600/calendar.env

# Bleibt wegen des dokumentierten Vikunja-2.8-Nachweislimits fail closed
python scripts/coop_due_date_calendar.py --execute \
  --env-file /mode-0600/coop-due-date.env --input /mode-0600/request.json
```

Statuswerte: `SUCCESS`, `DRY_RUN`, `PREFLIGHT_OK`, `PARTIAL`, `REVIEW`, `FAILED`.
`PARTIAL`/`REVIEW` lösen keinen automatischen Retry aus.
