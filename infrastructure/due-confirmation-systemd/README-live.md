# Produktiver lokaler Due-Confirmation-systemd-Vertrag

Dieser Vertrag ist **nicht** der Fixture-Vertrag. Er verwendet ausschließlich:

- `/etc/coop-due-confirmation-live` für root-owned Konfiguration, Mapping, Aktivierung und Marker;
- `/var/lib/coop-due-confirmation-live/state` für den persistenten, UID/GID-`10001`-beschreibbaren SQLite-State;
- `/run/coop-due-confirmation-live/run.lock` als eigenen flüchtigen Lock.

Installation, Shadow, Arm und Scheduler-Aktivierung sind getrennte Freigabegrenzen. Weder Install noch Shadow aktiviert oder startet den Timer. Der Codevertrag in `LiveWorker` bleibt unverändert: **maximal eine Sendung pro Lauf**.

## Voraussetzungen und Provenienz

Nur einen cleanen, gepushten und durch CI geprüften Commit verwenden. Das Image muss als lokale immutable `IMAGE_ID=sha256:<64-hex>` vorliegen. `SOURCE_REVISION`, OCI-Label `org.opencontainers.image.revision` und `/app/image-source-revision` müssen exakt denselben 40-stelligen Commit-SHA enthalten. Mapping und Provider-Environment werden als dedizierte root-owned Dateien vorbereitet; Secrets oder Adressen gehören nicht in Git oder Rollout-Evidence. `provider.env` darf exakt die erforderlichen Keys `VIKUNJA_URL`, `VIKUNJA_URL_SHA256`, `VIKUNJA_TOKEN`, `VIKUNJA_BOT_USER_ID`, `VIKUNJA_BOT_USERNAME_SHA256`, `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, `GMAIL_ACCOUNT`, `GMAIL_ACCOUNT_SHA256` enthalten. Sämtliche Proxy-Keys und -Aliases sowie unbekannte, doppelte, lowercase oder zusätzliche TLS-/Loader-/Python-/Activation-Keys sind verboten. Der Runner reicht nur diese einzeln validierten Werte weiter und verwendet kein Docker-`--env-file`.

```bash
SOURCE_REVISION='<40-hex exact reviewed SHA>'
IMAGE_ID='sha256:<64-hex local Docker image ID>'
sudo ./infrastructure/due-confirmation-systemd/install-live.sh \
  --image-id "$IMAGE_ID" \
  --source-revision "$SOURCE_REVISION" \
  --mapping /root/protected/due-confirmation-case-mapping.json \
  --provider-env /root/protected/due-confirmation-provider.env
sudo /usr/local/libexec/coop-due-confirmation-live/verify-live
```

Die Installation setzt atomar:

```text
DUE_CONFIRMATION_ARMED=false
KILL_SWITCH=true
APPROVED_SHA=
```

und entfernt `/etc/coop-due-confirmation-live/armed`. `due-confirmation-live.timer` muss danach `disabled` und `inactive` sein. Ein Reinstall überschreibt keine State-Dateien rekursiv, erhält den persistenten State und geht erneut fail-closed auf disarmed/kill=true. Der Installer kopiert die statischen Repository-Quellen zuerst in einen privaten root-owned Snapshot, prüft diesen gegen das im geprüften Commit versionierte `expected-release.sha256`, versiegelt ihn read-only und installiert ausschließlich daraus. Vor der Erfolgsmeldung wird die vollständige Installation zwingend gegen denselben Trust Anchor geprüft; ein Fehler stellt den vorherigen Installationssatz wieder her und endet ungleich null. `update-release-manifest --check` hält den Anchor deterministisch aktuell. `runtime-inputs.sha256` attestiert Mapping, Provider-Datei und `image.env`. Direkt vor jedem Baseline-/Shadow-/Live-Start werden beide Manifeste geprüft und die Runtime-Inputs in einen privaten root-owned `/run`-Snapshot kopiert. Alle Snapshot-Dateien werden mit `0444`, der Snapshot-Ordner mit `0555` versiegelt; `snapshot.sha256` bindet dabei auch Runtime-Manifest, Activation und Marker. Der Runner prüft Hashes, Byteverträge, Inventar, Owner und Modi unmittelbar vor dem Parsen und erneut unmittelbar vor Docker. Nur diese Snapshot-Bytes werden geparst beziehungsweise in den Container gemountet; Activation und Marker werden ausschließlich für Live gesnapshottet. Der Snapshot wird nach dem Lauf entfernt und enthält keine Log-Ausgabe von Secrets. Die Bereinigung wird erst im `EXIT`-Pfad nach dem Containerlauf freigeschaltet: Ein manifest-attestierter Helper akzeptiert ausschließlich den kanonischen, root-owned `snapshot.XXXXXX`-Direktkindpfad unter dem privaten Runtime-Verzeichnis, lehnt Symlinks sowie unerwartete Unterobjekte ab, macht nur diesen Snapshot-Ordner wieder beschreibbar und entfernt ihn. Ein Bereinigungsfehler überschreibt auch einen fachlichen Exit `0` oder `2` mit technischem Exit `1`; die systemd-Sandbox und `ReadWritePaths` werden dafür nicht erweitert.

## Staged Rollout: No-Catch-up, Baseline und zwei Shadows

**No-Catch-up** bedeutet: Alle beim initialen Baseline-Lauf bereits vorhandenen Due Dates, Gmail-Ereignisse, Kommentare und Freigaben werden nur als gesehen persistiert. Sie dürfen nach Arm nicht nachträglich gesendet werden. Auch Unmute muss neu baselinen statt alte Kandidaten nachzuholen.

Baseline und Shadows verwenden exakt dasselbe produktive Mapping, Provider-Environment, Image, State-Verzeichnis und denselben Lock wie Live. Baseline verwendet den dedizierten send-freien CLI-`baseline`-Pfad, Shadows den CLI-`shadow`-Pfad; `delivery.py` und der Gmail-Send werden dabei nicht importiert. Die Baseline persistiert Due/Revision, Source, Mapping, Mute und Aktivitäts-Fingerprint auch ohne Approval, übernimmt dabei aber ausdrücklich keine Kommentar-ID, Autor-ID oder Approval-Fingerprint.

```bash
sudo /usr/local/libexec/coop-due-confirmation-live/run baseline
sudo /usr/local/libexec/coop-due-confirmation-live/run shadow
sudo /usr/local/libexec/coop-due-confirmation-live/run shadow   # zweimal Shadow-Polls
```

Vor Arm müssen die zwei Shadow-Artefakte verglichen werden: kein Mapping-/Watermark-Drift, keine Provider-Writes, `transitions=0`, `outbox=0` und `SEND_READY=0`. Nur ein nichtleerer Bericht, dessen sämtliche Fälle exakt `REVIEW_REQUIRED` sind, darf CLI-Exit `2` liefern; `SuccessExitStatus=2` bildet ausschließlich diesen nachweislich send-freien, fail-closed Befund auf systemd-Erfolg ab. `SEND_UNCERTAIN`, gemischte `REVIEW_REQUIRED`-Berichte, Exit `1` und alle sonstigen Nichtnull-Exits bleiben technische Fehler. `REVIEW_REQUIRED` ist keine Aktivierungsfreigabe. Zusätzlich State mit read-only SQLite-Abfragen prüfen:

```bash
sudo -u '#10001' sqlite3 -readonly /var/lib/coop-due-confirmation-live/state/state.sqlite3 \
  'PRAGMA integrity_check; SELECT count(*) AS transitions FROM transitions; SELECT count(*) AS outbox FROM outbox; SELECT count(*) AS send_ready FROM transitions WHERE state LIKE "SEND_READY%";'
```

Erst wenn zwei Shadows und eine unabhängige Exact-SHA-Prüfung für den send-capable Pfad PASS sind, fortfahren. Ein PASS nur für read-only Shadow autorisiert Arm/Timer nicht.

## Arm und Timer-Aktivierung

Activation-Datei im bereits trusted root-owned Parent atomar schreiben; danach Marker anlegen, validieren und erst zuletzt den Timer aktivieren:

```bash
sudo sh -c 'set -eu
cd /etc/coop-due-confirmation-live
tmp=$(mktemp .activation.env.XXXXXX)
trap "rm -f -- $tmp" EXIT
printf "DUE_CONFIRMATION_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA=%s\n" "'"$SOURCE_REVISION"'" > "$tmp"
chown root:root "$tmp"
chmod 0600 "$tmp"
mv -f -- "$tmp" activation.env
trap - EXIT
install -o root -g root -m 0600 /dev/null armed'
sudo /usr/local/libexec/coop-due-confirmation-live/verify-live --expect-armed
sudo systemctl enable --now due-confirmation-live.timer
sudo /usr/local/libexec/coop-due-confirmation-live/verify-live --expect-enabled
```

Der Live-Befehl läuft nur, wenn der Marker existiert und die Aktivierung exakt `DUE_CONFIRMATION_ARMED=true`, `KILL_SWITCH=false`, `APPROVED_SHA=$SOURCE_REVISION` ist. Service und Runner prüfen diese Bedingungen. Der Timer läuft alle 30 Minuten, `Persistent=false`, `RandomizedDelaySec=0`; verpasste Läufe werden nicht nachgeholt.

Der erste Live-Smoke muss ein erwarteter No-send-Pfad sein. Danach Service-Ergebnis, redigiertes Journal, DB-Integrität, Outbox/SEND_READY und verbleibende Container prüfen. Keinen synthetischen Partner-Send erzeugen.

## Sofortiger Rollback / Kill-Switch

Zuerst Scheduler stoppen, dann Marker entfernen und Activation atomar disarmen. State **nicht** löschen: Er wird für Deduplizierung, Lost-ACK-Reconciliation und sicheren Wiederanlauf benötigt.

```bash
sudo systemctl disable --now due-confirmation-live.timer
sudo rm -f -- /etc/coop-due-confirmation-live/armed
sudo sh -c 'set -eu
cd /etc/coop-due-confirmation-live
tmp=$(mktemp .activation.env.XXXXXX)
trap "rm -f -- $tmp" EXIT
printf "DUE_CONFIRMATION_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA=\n" > "$tmp"
chown root:root "$tmp"
chmod 0600 "$tmp"
mv -f -- "$tmp" activation.env
trap - EXIT'
sudo systemctl stop due-confirmation-live.service
sudo systemctl reset-failed due-confirmation-live.service
sudo /usr/local/libexec/coop-due-confirmation-live/verify-live
```

Vor erneutem Arm: Ursache im Repository beheben, neuen Exact-SHA-PR/CI/Image-Beleg erzeugen, reinstallieren, No-Catch-up-Baseline neu bewerten und wieder zwei Shadows ausführen. Niemals installierte Runner/Units ad hoc patchen und niemals den persistenten State als Rollback-Schritt löschen.
