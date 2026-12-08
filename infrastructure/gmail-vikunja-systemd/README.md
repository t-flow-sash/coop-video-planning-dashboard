# Host-lokaler Gmail→Vikunja Slice A auf zionhermes

Dieser Pfad installiert den bereits reviewten Slice-A-Worker als gehärteten Docker-Oneshot unter systemd. Er besitzt **kein Gmail-, Calendar- oder Discord-Outbound**. Gmail bleibt Evidence-Quelle in PostgreSQL; einziges externes Schreibziel ist das exakt gepinnte Vikunja.

## Sicherheitszustand nach Installation

Installation und Reinstallation stoppen und deaktivieren den Timer, entfernen `armed`, setzen eine **Restore-Quarantäne** und schreiben eine bytegenaue Kill-Switch-Aktivierung. Sie aktivieren nichts. Secrets liegen ausschließlich in `/etc/coop-gmail-vikunja/runtime.env`, `root:root 0600`, außerhalb des Repositories. Der Installer übernimmt nur eine bereits vorhandene geschützte Datei und gibt deren Inhalt nie aus. Der Dienst läuft als dedizierter Non-Login-Account `coop-gmail-vikunja`; systemd reicht die geschützten Dateien als `0400`-Credential-Kopien weiter (`LoadCredential=`), sodass der Dienst weder `/etc/coop-gmail-vikunja` lesen noch schreiben kann. Die Übergabe an den Container erfolgt über `--env-file` aus dem Credential-Verzeichnis, nie über `--env`-Argumente: `/proc/<pid>/cmdline` ist weltlesbar und enthält daher weder `DATABASE_URL` noch `VIKUNJA_TOKEN`.

Der Worker-Container läuft als UID/GID 10001, read-only, ohne Capabilities, mit `no-new-privileges`, begrenzten PIDs/CPU/RAM und ohne veröffentlichte Ports. Der Host-Wrapper bleibt zusätzlich über `MemoryHigh=768M`, `MemoryMax=1G` und `TasksMax=64` begrenzt. Das dedizierte Bridge-Netz darf in `DOCKER-USER` ausschließlich die beim Installieren angegebenen PostgreSQL- und Vikunja-IP/Ports erreichen; danach folgt DROP. Eine boot-persistente, gehärtete Firewall-Unit stellt diese Regeln vor jedem Worker-Start wieder her. `DATABASE_URL` und `VIKUNJA_URL` müssen explizite IPv4-Literale und Ports enthalten, die exakt diesem Firewall-Tupel entsprechen. IPv4-only, Nicht-Link-Local und Ports 1-65535 werden zentral in `validate-network-bindings` erzwungen; `install`, `verify` und `run` rufen denselben Validator auf. Loopback bleibt verboten, außer dem Host-Ausnahmepfad: HTTP nur zu `127.0.0.1` mit explizitem Port, und nur wenn `VIKUNJA_PROXY_UNIT=vikunja-loopback-proxy.service` und `DB_IP=172.18.0.2` exakt gepinnt sind. `0.0.0.0`, `::1`, Link-Local, andere Loopbacks und Hostnamen bleiben verboten. DNS, Proxy, Gmail, Calendar und Discord sind nicht freigegeben.

**`--env-file`-Sichtbarkeit:** Der Container erhält `runtime.env` als Datei, nie als `--env`-Argument. Damit stehen keine Secretwerte in `/proc/<pid>/cmdline`. Der Dateiinhalt ist jedoch für root, den Docker-Daemon und alle Mitglieder der Gruppe `docker` über die Container-Konfiguration sichtbar; genau deshalb ist diese Gruppe root-äquivalent (siehe Restrisiko).

**Restrisiko:** Der Docker-Socket ist root-äquivalent; die Mitgliedschaft in der Gruppe `docker` ist damit keine echte Privilegienreduktion gegenüber einem Root-Wrapper. Sie verhindert dennoch direkte Schreibzugriffe auf root-eigene Dateien und Unit-Dateien durch den Wrapper-Prozess. Vollständige Abhilfe wäre rootless Docker oder ein Socket-Proxy und ist bewusst nicht Teil dieses Slices.

## Installieren

Vom cleanen, gemergten Exact-SHA-Export:

```bash
sudo infrastructure/gmail-vikunja-systemd/install \
  --image-id sha256:<64-hex> \
  --source-revision <40-hex> \
  --runtime-env /root-owned/path/runtime.env \
  --db-ip <exact-ip> --db-port 5432 \
  --vikunja-ip <exact-ip> --vikunja-port <https-port>
```

Vorher müssen Image-ID, OCI-Revision und `/app/image-source-revision` denselben Merge-SHA tragen. Die Runtime-URL muss HTTPS mit explizitem Port sein, außer dem gepinnten Host-Loopback `http://127.0.0.1:<port>` hinter `vikunja-loopback-proxy.service`. Anderes HTTP wird vom Worker abgewiesen. Der Installer legt den Systemaccount `coop-gmail-vikunja` an, setzt eine vorhandene Gruppe `docker` voraus und startet den Dienst nicht. Solange `restore-quarantine` liegt, ist `live` blockiert; `health`, `baseline` und `shadow` bleiben als manuelle, sende- und mutationsfreie Läufe möglich.

**Release-Attestierung:** Zwei Stufen, weil der Updater sich nicht im selben Schreibvorgang selbst hashen kann. Die `files`-Liste im Skript `update-release-manifest` schließt `update-release-manifest` selbst aus; dessen Digest steht ausschließlich in `expected-release-updater.sha256`, das Mitglied keines der beiden Sets ist. `expected-release.sha256` hasht daher jede ausgelieferte Datei außer `update-release-manifest` — insbesondere `install` und `verify-units`, nicht den Updater. `install` kopiert das gesamte `libexec_files`-Set (inkl. `install`, `verify-units`, `update-release-manifest`) und prüft die installierten Bytes gegen beide Manifeste. `verify` wiederholt diese Prüfung gegen die installierten Pfade.

**Bundle-Vertrauensanker:** Liegt das Bundle in einem Git-Arbeitsbaum, bricht `install` ab, wenn `--source-revision` nicht exakt `git rev-parse HEAD` entspricht oder `git diff --exit-code` Änderungen meldet. Reine Export-Tarballs ohne `.git` werden nur mit explizitem `COOP_GMAIL_VIKUNJA_EXPORT=1` akzeptiert und dann allein über `expected-release.sha256` geprüft. Nach dem Kopieren prüft `install` die gestagten **und** die installierten Bytes (`sha256sum` gegen das Manifest), bevor Zustandsdateien geschrieben werden: Stage → Verify → Activate; Zustandsdateien selbst werden über `tmp` + `fsync` + `mv` atomar ersetzt. `rollback` attestiert das Zielbundle vor der Ausführung und verlangt Image-Pin und Revision explizit; es führt `install` nie ungeprüft aus. Ein `--root <dir>`-Sandbox-Modus (nur für Staging/CI) erlaubt denselben Ablauf ohne Host-Rechte.

**Exit-Codes des Wrappers (`run`):** `0` = Lauf erfolgreich, `2` = Worker-/Vorbedingungsfehler, `3` = ein anderer Lauf hält bereits den Lock (übersprungener Tick, von systemd via `SuccessExitStatus=3` als Erfolg gewertet). Nur Exit 3 steht in `SuccessExitStatus`. `TimeoutStartSec=10min` liegt unter der 15-Minuten-Timerperiode; der Timer feuert zusätzlich einmal `OnBootSec=2min` nach dem Booten.

**Exit-Codes von `run health` (Worker-Prozess, nicht der Lock):** `0` = gesund, `2` = Rollen-Mismatch oder Schema-Drift, `4` = mindestens eine `ATTEMPTING`/`UNCERTAIN`-Operation, `1` = sonstiger Fehler (nur Kategorie). Exit 4 ist bewusst nicht 3 und nicht in `SuccessExitStatus`: ein Live-Tick mit hängender Operation darf nicht als `Result=success` erscheinen.

## Baseline und zwei Shadows

Erst nach Migration, Writer-Rollen-Attestierung, echter produktiver Source-ID und erfolgreichem Read-only-Healthcheck:

```bash
sudo /usr/local/libexec/coop-gmail-vikunja/run health
sudo /usr/local/libexec/coop-gmail-vikunja/run baseline
sudo /usr/local/libexec/coop-gmail-vikunja/run shadow
sudo /usr/local/libexec/coop-gmail-vikunja/run shadow
```

`baseline` ist **no-catch-up** und darf keine Vikunja-Mutation erzeugen. Danach müssen zwei identische Shadows denselben Candidate-Digest/-Count und `shadow_consecutive_matches >= 2` liefern. Zusätzlich read-only belegen: Source/Checkpoint, Actor-/Bot-Pin, mute-Zähler, Operations-/Outbox-Zähler, keine `ATTEMPTING`/`UNCERTAIN`-Operation und keine externe Mutation.

`run health` ist das Preflight-Gate: es attestiert `SELECT current_user` gegen die gepinnte Rolle `gmail_vikunja_writer` und vergleicht den Alembic-Head der Datenbank mit dem Repository-Head. Die Exit-Codes stehen oben; Fehler werden nur als feste Kategorie (`configuration_invalid`, `vikunja_unreachable`, `database_error`, `runtime_io_error`, `unexpected_error`) geloggt, nie mit Exception-Text.

**Firewall-Unit:** `coop-gmail-vikunja-firewall.service` braucht `CAP_NET_ADMIN` und darf deshalb — nur diese Unit — `RestrictAddressFamilies=AF_UNIX AF_NETLINK AF_INET AF_INET6` und `RestrictNamespaces=no` setzen. iptables/netfilter scheitert sonst zur Laufzeit an fehlendem AF_INET/AF_INET6 bzw. an `RestrictNamespaces=yes`; `systemd-analyze verify` erkennt das nicht. Die Worker-Unit bleibt bei `AF_UNIX AF_NETLINK` und `RestrictNamespaces=yes`.

## Arming und Live

Nur nach separatem Exact-SHA-Review, grünem PR-/Main-CI, installiertem Merge-SHA-Image, Baseline und zwei identischen Shadows:

```bash
sudo rm /etc/coop-gmail-vikunja/restore-quarantine
sudo sh -c 'printf "%s\n" armed > /etc/coop-gmail-vikunja/armed'
sudo sh -c 'printf "GMAIL_VIKUNJA_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA=<merge-sha>\n" > /etc/coop-gmail-vikunja/activation'
sudo chmod 0600 /etc/coop-gmail-vikunja/{armed,activation}
sudo /usr/local/libexec/coop-gmail-vikunja/validate-activation /etc/coop-gmail-vikunja/activation /etc/coop-gmail-vikunja/armed /etc/coop-gmail-vikunja/restore-quarantine <merge-sha>
sudo systemctl enable --now coop-gmail-vikunja.timer
```

Der erste Live-Smoke wartet auf die nächste echte, eindeutige neue Gmail-Evidence. Keine künstliche Partneraktion erzeugen. Ohne neue Evidence bleibt der Dienst gesund und shadow-ready.

## Restore-Quarantäne und Rollback

Vor jedem PostgreSQL-Restore: Timer `disable --now`, Service stoppen, `armed` entfernen, `activation` auf `ARMED=false/KILL_SWITCH=true` setzen und `restore-quarantine` atomar anlegen. Diese Quarantäne wird nach Restore **nie automatisch** aufgehoben. Wiederanlauf benötigt eine explizit reviewte Rebaseline-Entscheidung und erneut zwei identische Shadows.

**Rollback:** Timer deaktivieren, Quarantäne setzen, Marker entfernen, Service stoppen, vorheriges manifestiertes Image/Bundle installieren und vollständig attestieren. Checkpoints, Operationsledger und Vikunja-Objekte niemals löschen. Keine automatische Reaktivierung.

`uninstall` entfernt Units, Bundle und eigene Firewall-/Netzartefakte, bewahrt aber PostgreSQL-Ledger und Remoteobjekte. Journald enthält nur strukturierte Zähler/Outcome, niemals Secretwerte, URLs, Mailtexte oder Partneradressen.
