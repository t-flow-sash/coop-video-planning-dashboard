# Lokaler Due-Confirmation Fixture-Shadow

Dieser Pfad installiert **ausschließlich** einen netzlosen, sendelosen Fixture-Shadow. Es wird kein `live`-Unit installiert, kein OAuth-/Vikunja-Credential kopiert und kein echtes Case-Mapping übernommen. Das produktive Mapping bleibt separat leer, root-owned und `0600`.

## Provenienz und Installation

1. Einen cleanen, unabhängig freigegebenen Commit wählen.
2. `./build-image.sh --source-revision <SHA> --output /tmp/due-image.env` ausführen.
3. `IMAGE_ID` aus der lokalen mode-0600-Attestation übernehmen und `./install.sh --image-id "$IMAGE_ID" --source-revision <SHA>` ausführen.
4. `./verify.sh` ausführen. Der Timer bleibt disabled und der Condition-Marker fehlt.
5. Den installierten Runner zweimal manuell starten: `/usr/local/libexec/coop-due-confirmation/run-fixture-shadow`. Nur erfolgreiche Läufe erhöhen den root-owned `fixture-success-count`.
6. `./verify.sh --record`, danach optional `./enable-fixture-timer.sh` und `./verify.sh --expect-enabled`.

Das Image wird aus `git archive <SHA>` gebaut. OCI-Revision, `/app/image-source-revision`, erwarteter SHA und lokale content-addressed Image-ID müssen übereinstimmen. Runtime verwendet ausschließlich die `sha256:<64-hex>`-Image-ID, keinen mutable Tag.

## Grenzen und Risiko

Der Container läuft als UID/GID 10001, read-only, ohne Capabilities, ohne Netzwerk und nur mit `/state` schreibbar. systemd ist zusätzlich gehärtet. Der Host-Docker-Daemon ist jedoch rootful: Der root-owned Wrapper benötigt Zugriff auf `/run/docker.sock`; dieser Zugriff ist praktisch Root-Äquivalent. Deshalb sind Wrapper und Units root-owned, unveränderlich durch den Container, und es gibt keine Repo-Schreibmounts. Ein rootless Docker/Podman-Socket war für diesen Host nicht vorausgesetzt; eine spätere Migration darauf reduziert dieses Restrisiko.

Die root-owned `0600`-Fixture-Dateien werden pro Lauf in ein flüchtiges `/run`-Staging kopiert, damit der unprivilegierte Container sie lesen kann. Es werden keine Environment-/Secret-Dateien in den Container gereicht. Logs enthalten nur die redigierte CLI-Zusammenfassung; Fixture und Mapping enthalten keine Partnerdaten.

## Kill-Switch, Rollback, Live-Blocker

`/etc/coop-due-confirmation/fixture-shadow.enabled` ist der positive Condition-Marker. Löschen und `systemctl disable --now due-confirmation-fixture-shadow.timer` stoppen weitere Läufe. `uninstall.sh` entfernt Units und Config, erhält State standardmäßig; `--purge-state` löscht ihn ausdrücklich.

Live-read-only und Live-send sind nicht installiert. Live-read-only bleibt blockiert, bis ein dediziertes oder vollständig attestiertes Token exakt `gmail.readonly`, Provider-Identitätsdigest und passende Vikunja-Read-Grenze belegt. Writer-/Send-Tokens werden nicht wiederverwendet. Live-send erfordert einen getrennten, ausdrücklich genehmigten Releasepfad und ist nicht Teil dieses Deployments.

Die bestehende Runtime `/root/.hermes/runtime/coop-due-date-calendar/` wird weder gelesen noch verändert.
