# Host-lokaler Gmail→Vikunja Slice A auf zionhermes

Dieser Pfad installiert den bereits reviewten Slice-A-Worker als gehärteten Docker-Oneshot unter systemd. Er besitzt **kein Gmail-, Calendar- oder Discord-Outbound**. Gmail bleibt Evidence-Quelle in PostgreSQL; einziges externes Schreibziel ist das exakt gepinnte Vikunja.

## Sicherheitszustand nach Installation

Installation und Reinstallation stoppen und deaktivieren den Timer, entfernen `armed`, setzen eine **Restore-Quarantäne** und schreiben eine bytegenaue Kill-Switch-Aktivierung. Sie aktivieren nichts. Secrets liegen ausschließlich in `/etc/coop-gmail-vikunja/runtime.env`, `root:root 0600`, außerhalb des Repositories. Der Installer übernimmt nur eine bereits vorhandene geschützte Datei und gibt deren Inhalt nie aus. Der Dienst läuft als dedizierter Non-Login-Account `coop-gmail-vikunja`; systemd reicht die geschützten Dateien als `0400`-Credential-Kopien weiter (`LoadCredential=`), sodass der Dienst weder `/etc/coop-gmail-vikunja` lesen noch schreiben kann. Die Übergabe an den Container erfolgt über `--env-file` aus dem Credential-Verzeichnis, nie über `--env`-Argumente: `/proc/<pid>/cmdline` ist weltlesbar und enthält daher weder `DATABASE_URL` noch `VIKUNJA_TOKEN`.

Der Worker-Container läuft als UID/GID 10001, read-only, ohne Capabilities, mit `no-new-privileges`, begrenzten PIDs/CPU/RAM und ohne veröffentlichte Ports. Der Host-Wrapper bleibt zusätzlich über `MemoryHigh=768M`, `MemoryMax=1G` und `TasksMax=64` begrenzt. Das dedizierte Bridge-Netz darf in `DOCKER-USER` ausschließlich die beim Installieren angegebenen PostgreSQL- und Vikunja-IP/Ports erreichen; danach folgt DROP. Eine boot-persistente, gehärtete Firewall-Unit stellt diese Regeln vor jedem Worker-Start wieder her. `DATABASE_URL` und `VIKUNJA_URL` müssen explizite IPv4-Literale und Ports enthalten, die exakt diesem Firewall-Tupel entsprechen. DNS, Proxy, Gmail, Calendar und Discord sind nicht freigegeben. Hostname-Ziele, Loopback, Link-Local und IPv6 werden abgewiesen.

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

Vorher müssen Image-ID, OCI-Revision und `/app/image-source-revision` denselben Merge-SHA tragen. Die Runtime-URL muss HTTPS mit explizitem Port sein. HTTP wird vom Worker abgewiesen. Der Installer legt den Systemaccount `coop-gmail-vikunja` an, setzt eine vorhandene Gruppe `docker` voraus und startet den Dienst nicht. Solange `restore-quarantine` liegt, ist `live` blockiert; `health`, `baseline` und `shadow` bleiben als manuelle, sende- und mutationsfreie Läufe möglich.

## Baseline und zwei Shadows

Erst nach Migration, Writer-Rollen-Attestierung, echter produktiver Source-ID und erfolgreichem Read-only-Healthcheck:

```bash
sudo /usr/local/libexec/coop-gmail-vikunja/run health
sudo /usr/local/libexec/coop-gmail-vikunja/run baseline
sudo /usr/local/libexec/coop-gmail-vikunja/run shadow
sudo /usr/local/libexec/coop-gmail-vikunja/run shadow
```

`baseline` ist **no-catch-up** und darf keine Vikunja-Mutation erzeugen. Danach müssen zwei identische Shadows denselben Candidate-Digest/-Count und `shadow_consecutive_matches >= 2` liefern. Zusätzlich read-only belegen: Source/Checkpoint, Actor-/Bot-Pin, mute-Zähler, Operations-/Outbox-Zähler, keine `ATTEMPTING`/`UNCERTAIN`-Operation und keine externe Mutation.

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
