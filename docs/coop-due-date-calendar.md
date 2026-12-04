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

Bei `--execute` lädt der Resolver die Nachricht live über Discord REST v10. Alle
Discord-REST-Reads tragen den konstanten, nicht sensitiven Discord-konformen User-Agent
`DiscordBot (https://github.com/t-flow-sash/coop-video-planning-dashboard, 1.0)`; der
User-Agent kann nicht durch Input oder Konfiguration überschrieben werden. Der Transport
erlaubt ausschließlich `GET /channels/{configured_channel_id}/messages/{message_id}` und
`GET /channels/{configured_channel_id}`. Nach dem Message-GET werden Nachrichten-ID,
`channel_id` und `author.id` verifiziert. Weil das Message-Objekt an diesem Endpoint kein
`guild_id` enthalten muss, bindet ein zusätzlicher Channel-GET den zurückgelieferten
Channel exakt an die konfigurierte Channel-ID und dessen `guild_id` an die gepinnte
Guild. Ein vorhandenes abweichendes Message-`guild_id`, eine fehlende oder abweichende
Guild im Channel-Objekt, eine abweichende Channel-ID und damit insbesondere ein DM-
Channel werden fail closed abgelehnt. Nachrichten-ID und Timestamp müssen valide und
`edited_timestamp` leer sein. Natürlicher oder mehrdeutiger Text wird fail closed
abgelehnt. Zulässig ist exakt:

```text
/coop-termin case=<fall-id> start=<ISO-Datum-oder-Datetime> [end=<ISO-Datum-oder-Datetime>]
```

Fall, Start und Ende im Arbeits-Payload müssen exakt dem live gelesenen Command
entsprechen. Ein Replay derselben Nachricht ist nur für dieselbe Bindung idempotent;
widersprüchliche Daten werden abgelehnt. Projekt, View, Task-ID, Titel, Partner und
Quellenlink dürfen nicht vom Arbeits-Payload attestiert werden. Sie kommen aus der
separaten Mode-0600-JSON-Datei `COOP_CASE_TASK_MAP_FILE`. Ein optional im Payload
vorhandenes `summary` muss exakt dem vertrauenswürdigen Titel entsprechen.

Jeder Fall ist vollständig und fest gebunden; `task_id` ist nur bei einer bereits
bekannten Zuordnung optional:

```json
{
  "coop-case-123": {
    "project_id": 7,
    "view_id": 11,
    "task_id": 42,
    "title": "Coop-Abgabe Example Brand",
    "partner": "Example Brand",
    "source_url": "https://coop.example.invalid/cases/123"
  }
}
```

Fehlende, zusätzliche oder typfalsche Mapping-Felder, nicht-positive IDs und ein
nicht-HTTPS-Quellenlink blockieren vor einem Write.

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

## Vikunja-Suche, Create und Lost-ACK

Vor Calendar- oder Due-Date-Writes wird im fest gebundenen Projekt live und jeweils
dedupliziert nach Fall-ID, normalisiertem Titel, Partner und Quellenlink gesucht. Genau
ein vollständig konsistenter Treffer wird wiederverwendet. Mehrere Treffer, partielle
oder widersprüchliche Treffer sowie eine Abweichung von einer optional gepinnten Task-ID
enden in `REVIEW` ohne Write.

Ohne Treffer darf ausschließlich der approval-gepinnte Full-Access-Modus einen Task über
`PUT /api/v1/projects/{project_id}/tasks` anlegen. Der Body enthält exakt `title` und eine
minimale Beschreibung mit Fall-ID, Partner und Quellenlink. Freier Mailtext, Calendar-
Beschreibung und Secrets werden nie in den Create-Body übernommen. Direkt nach Create
werden Task-ID, Projekt, offener Status und leeres Due Date über `GET /tasks/{id}`
rückgelesen; jede Abweichung endet in `REVIEW`, bevor Calendar-/Due-Date-Verarbeitung
beginnt.

`COOP_VIKUNJA_CLAIM_DIR` muss ein persistentes, zwischen parallelen Runnern geteiltes
Verzeichnis mit Mode `0700` sein. Pro Projekt/Fall/Quelle hält der Handler dort eine
Mode-`0600`-Lockdatei und einen atomar ersetzten, dauerhaften Mode-`0600`-Claim. Noch vor
dem Create-Dispatch wird darin `WRITE_UNCERTAIN` mit stabilem Dedupe-Key, Fall, Projekt
und nicht geheimen Dispatch-Metadaten persistiert. Nach Timeout/Lost-ACK oder bei einem
späteren Lauf wird unter demselben Lock **nicht** erneut erstellt, sondern mit begrenztem
Backoff und jeweils vollständig paginierter Suche reconciled. Nur ein eindeutig
konsistenter Treffer und ein `GET /tasks/{id}`, dessen Antwort-ID exakt der angefragten
ID entspricht, dürfen den Claim atomar auf `RESOLVED` mit Task-ID setzen. Bei weiterhin
unklarem Ausgang bleibt der Claim dauerhaft `WRITE_UNCERTAIN` und der Lauf endet in
`REVIEW`; es gibt bewusst kein TTL oder automatisches Expiry-to-Create. Dadurch verwenden
parallele und wiederholte Läufe denselben verifizierten Task oder blockieren, statt einen
zweiten Create zu dispatchen.

Für den anschließenden Due-Date-Write gilt weiterhin:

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
COOP_VIKUNJA_CLAIM_DIR
GOOGLE_CALENDAR_CLIENT_ID
GOOGLE_CALENDAR_CLIENT_SECRET
GOOGLE_CALENDAR_REFRESH_TOKEN
GOOGLE_ACCOUNT_SHA256
GOOGLE_CALENDAR_ID_SHA256
GOOGLE_APPROVED_SCOPES
VIKUNJA_URL
VIKUNJA_URL_SHA256
VIKUNJA_IDENTITY_SHA256
VIKUNJA_TOKEN_MODE
VIKUNJA_TASK_CREATE_APPROVAL_ID
```

Google wird providerseitig zuerst über `oauth2.googleapis.com/tokeninfo` geprüft:
tatsächlich gewährte Scopes müssen innerhalb `GOOGLE_APPROVED_SCOPES` liegen, mindestens
`calendar` oder `calendar.events` enthalten und zusätzlich eine für Gmail
`users.getProfile` geeignete Gmail-Capability gewähren. Ist `tokeninfo.email` vorhanden,
muss sie exakt zum gepinnten `GOOGLE_ACCOUNT_SHA256` passen; bei Abweichung gibt es
keinen Fallback. Fehlt das Feld, liest der Handler mit **demselben Access-Token** exakt
`GET https://gmail.googleapis.com/gmail/v1/users/me/profile` und verifiziert
`emailAddress` gegen denselben Account-Pin. Fehlende, abweichende oder nicht lesbare
Profilidentität blockiert fail closed. Das Prüfergebnis dokumentiert
`identity_source=tokeninfo|gmail_profile`. Zusätzlich wird Calendar `primary` live
gelesen und gegen `GOOGLE_CALENDAR_ID_SHA256` sowie `Europe/Berlin` geprüft. Ein
bestehender Gmail+Calendar-Grant ist zulässig, wenn alle gewährten Scopes explizit in der
Allowlist stehen. Wegen der kombinierten Grant-Capabilities wird keine
Least-Privilege-Eigenschaft behauptet; Scope ist weiterhin keine Aktionsautorisierung.

Alle Handler-Requests, die Credentials oder sensitive Werte tragen (Discord-Bot-Token,
Google OAuth-Refresh, `tokeninfo`, Gmail-Profil, Calendar sowie Vikunja), verwenden dieselbe
zentrale No-Redirect-Transportprimitive. Sie behandelt jeden HTTP-Status von 300 bis 399
fail closed und erzeugt keine Folgeanfrage. Das gilt unabhängig davon, ob `Location` auf
einen anderen Host, einen anderen Pfad desselben Hosts, eine relative URL oder einen
HTTPS→HTTP-Downgrade zeigt; auch 307/308 dürfen Methode, Body oder Authorization nicht
wiederholen. Redirect-Fehler bleiben generisch und enthalten weder `Location` noch deren
Query-Parameter.

`VIKUNJA_URL_SHA256` ist der SHA-256 der normalisierten Basis-URL ohne abschließenden
Slash. `VIKUNJA_IDENTITY_SHA256` ist der SHA-256 der dezimalen, von `GET /api/v1/user`
gelieferten User-ID. URL-Pin und API-Identität werden vor jedem Write geprüft.

Es gibt genau zwei explizite Token-Modi:

1. **Bevorzugt: `VIKUNJA_TOKEN_MODE=separate_narrow`** mit
   `VIKUNJA_TASK_READ_TOKEN` und `VIKUNJA_TASK_UPDATE_TOKEN`. Die Tokens müssen
   verschieden sein. Der Handler prüft beide live über `/user` gegen dieselbe gepinnte
   Identität und prüft im `/routes`-Katalog das Vorhandensein der benötigten Task-Routen.
   Weil Vikunja 2.8 über `/routes` nur den allgemeinen Berechtigungskatalog und nicht die
   tatsächlich gewährten Token-Scopes liefert, lautet die Attestation bewusst
   `operator-provisioned-not-provider-attested` und behauptet keinen providerseitigen
   Minimal-Scope-Nachweis.
2. **Bewusst genehmigt: `VIKUNJA_TOKEN_MODE=approved_full_access`** mit
   `VIKUNJA_FULL_ACCESS_TOKEN` und
   `VIKUNJA_FULL_ACCESS_APPROVAL_ID=1578463495840595970`. Die ID ist im Code
   unveränderlich auf Saschas explizite Discord-Autorisierungsnachricht gepinnt. Fehlender
   Modus, fehlende ID oder jede andere ID blockiert fail closed. In diesem Modus wird
   derselbe Token für Read und Update verwendet; das Ergebnis behauptet ausdrücklich
   `least_privilege=not_claimed`.

Task-Create ist in diesem Modus zusätzlich unveränderlich an
`VIKUNJA_TASK_CREATE_APPROVAL_ID=1578472313781878958` gebunden. Diese ID verweist auf
Saschas ausdrückliche Genehmigung der Task-Erstellung. Sie ist kein zweiter
Bestätigungsschritt: fehlende oder falsche Konfiguration blockiert fail closed. Der
`separate_narrow`-Modus kann bestehende Tasks suchen/wiederverwenden, darf aber ohne
einen künftig implementierten und nachweisbar passenden Create-Token-Modus keinen Task
erstellen.

Die größere Credential-Fähigkeit erweitert **nicht** die Aktionsautorisierung. Der
Vikunja-Transport besitzt eine harte Allowlist: `GET /user`, `GET /routes`,
`GET /tasks/{positive-id}`, die feste, bis zu einer fail-closed Obergrenze
vollständig paginierte Projekt-Suche
`GET /projects/{trusted-project-id}/tasks?s=…&page={positive-page}&per_page=50`,
`PUT /projects/{trusted-project-id}/tasks` mit exakt `title` und `description` sowie
`POST /tasks/{positive-id}` mit exakt `due_date`. Projekt-IDs außerhalb der Mapping-
Allowlist, zusätzliche Felder und alle Delete-/Admin-/Projekt-/User-Writes werden vor
jedem Netzwerkzugriff abgelehnt.

## Modi

```bash
# Rein lokal: keine Netzwerkzugriffe und keine Writes
python scripts/coop_due_date_calendar.py --dry-run --input request.json

# Read-only Google-Grant-, Account- und Primary-Calendar-Prüfung
python scripts/coop_due_date_calendar.py --preflight --env-file /mode-0600/calendar.env

# Produktiver One-shot-Pfad erst nach exakter unabhängiger SHA-Abnahme;
# der gewählte Vikunja-Modus muss vollständig und explizit konfiguriert sein
python scripts/coop_due_date_calendar.py --execute \
  --env-file /mode-0600/coop-due-date.env --input /mode-0600/request.json
```

Statuswerte: `SUCCESS`, `DRY_RUN`, `PREFLIGHT_OK`, `PARTIAL`, `REVIEW`, `FAILED`.
`PARTIAL`/`REVIEW` lösen keinen automatischen Retry aus.
