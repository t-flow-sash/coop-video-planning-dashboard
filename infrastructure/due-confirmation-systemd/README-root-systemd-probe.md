# Root-systemd-Probe-Gate (PR62)

## Sicherheitsgrenze

Dieses Gate ist ausschließlich für den exakten Due-Confirmation-Lifecycle-Probe gedacht. Es ist **kein** allgemeiner sudo-, systemctl- oder Root-Script-Runner.

- Der Runner `gha-coop` darf per sudo genau den mit dem expliziten Leerargument-Muster `""` gebundenen, argumentlosen, root-owned Pfad `/usr/local/libexec/coop-due-confirmation-probe/gate` starten.
- stdin enthält exakt drei geordnete, newline-terminierte lowercase-40-hex Felder: `commit`, `tree`, `manifest`.
- Alle drei Werte müssen bytegenau der root-owned Policy entsprechen. Der Runner wählt weder Unit, Kommando, Pfad, Datei, Ziel noch Argument.
- Das Gate öffnet alle installierten Probe-Artefakte mit `O_NOFOLLOW`, attestiert SHA-256, UID/GID und Mode und hält ihre Deskriptoren offen. Lifecycle-Script und dessen drei Repository-Abhängigkeiten werden ausschließlich über diese bereits attestierten `/proc/self/fd/*`-Deskriptoren an ein festes `/usr/bin/bash` übergeben; es gibt kein erneutes Öffnen der installierten Pfade. Es öffnet weder Checkout noch Runner-Workspace.
- Der Lifecycle-Probe verwendet nur intern erzeugte Unit-Namen, feste Properties, Lock, 60-s-Timeout und Cleanup. Seine Evidence enthält keine Secrets.
- Weder Timer noch Produktdienst werden aktiviert, installiert oder armiert.

## Platform-Owner-Bootstrap

Der Bootstrap ist absichtlich **kein ausführbares Repository-Root-Script**. Ein Platform-Owner prüft einen sauberen, exakten Commit und kopiert nur die unten aufgeführten, bereits gehashten Bytes in root-owned Ziele. CI darf diesen Bootstrap nie ausführen.

Vor Installation:

1. Branch muss der PR62-Branch sein; Worktree muss sauber sein.
2. `commit=$(git rev-parse HEAD)`, `tree=$(git rev-parse HEAD^{tree})` und `manifest=$(git rev-parse HEAD:infrastructure/due-confirmation-systemd/expected-root-systemd-probe.sha256)` müssen jeweils lowercase 40-hex sein.
3. `infrastructure/due-confirmation-systemd/update-root-systemd-probe-manifest --check` muss als unprivilegierter Prüfprozess erfolgreich sein.
4. Der Platform-Owner prüft `expected-root-systemd-probe.sha256` und kopiert ausschließlich diese Zuordnung:

| Repository-Quelle | Root-owned Ziel | Mode |
|---|---|---:|
| `root-systemd-probe-gate` | `/usr/local/libexec/coop-due-confirmation-probe/gate` | `0555` |
| `test-live-unit-lifecycle` | `/usr/local/libexec/coop-due-confirmation-probe/test-live-unit-lifecycle` | `0555` |
| `cleanup-runtime-snapshot` | `/usr/local/libexec/coop-due-confirmation-probe/cleanup-runtime-snapshot` | `0555` |
| `apps/api/app/due_confirmation/exit_contract.py` | `/usr/local/libexec/coop-due-confirmation-probe/exit_contract.py` | `0444` |
| `due-confirmation-live.service` | `/usr/local/libexec/coop-due-confirmation-probe/due-confirmation-live.service` | `0444` |
| `test-negative-escape-matrix` | `/usr/local/libexec/coop-due-confirmation-probe/test-negative-escape-matrix` | `0555` |
| `root-systemd-probe.sudoers` | `/etc/sudoers.d/coop-due-confirmation-probe` | `0440` |

Die Zielverzeichnisse sind `root:root` und nicht group/other-writable. Quellen werden niemals aus dem Checkout als Root ausgeführt. Nach dem Kopieren prüft der Platform-Owner jede installierte SHA-256 gegen das committed Manifest und validiert die sudoers-Datei mit `visudo -c`.

Die root-owned `/etc/coop-due-confirmation-probe/policy.json` hat Mode `0444`, Owner `0:0` und exakt dieses Schema (keine weiteren Keys):

```json
{"schema":1,"caller_uid":992,"commit":"<40hex>","tree":"<40hex>","manifest":"<40hex>","artifacts":{"/usr/local/libexec/coop-due-confirmation-probe/gate":"<64hex>","/usr/local/libexec/coop-due-confirmation-probe/test-live-unit-lifecycle":"<64hex>","/usr/local/libexec/coop-due-confirmation-probe/cleanup-runtime-snapshot":"<64hex>","/usr/local/libexec/coop-due-confirmation-probe/exit_contract.py":"<64hex>","/usr/local/libexec/coop-due-confirmation-probe/due-confirmation-live.service":"<64hex>","/usr/local/libexec/coop-due-confirmation-probe/test-negative-escape-matrix":"<64hex>"}}
```

`caller_uid` wird über `getent passwd gha-coop` numerisch ermittelt und muss ungleich 0 sein. Die Artifact-Hashes stammen von den **installierten** root-owned Bytes und müssen zugleich dem committed Manifest entsprechen. Policy wird über eine root-private temporäre Datei atomar publiziert; nicht im Checkout erzeugt oder von CI geschrieben.

## CI-Aufruf und Rotation

Der self-hosted `quality`-Job leitet unmittelbar nach `actions/checkout` `commit`, `tree` und den Blob von `expected-root-systemd-probe.sha256` ausschließlich mit festen `git rev-parse --verify`-Objektausdrücken aus `HEAD` ab, prüft alle IDs auf lowercase 40-hex sowie den Manifest-Objekttyp `blob` und sendet exakt diese feste Reihenfolge an den einzigen argumentlosen Aufruf `sudo -n /usr/local/libexec/coop-due-confirmation-probe/gate`. Durch `set -Eeuo pipefail` bricht jede Ableitungs-, Typ-, sudo- oder Gate-Abweichung den Job ab; nur nach erfolgreichem Gate erscheint `ROOT_SYSTEMD_LIFECYCLE_PASS` im CI-Log.

CI berechnet nur IDs aus seinem Checkout und sendet den kanonischen Request an den festen sudo-Pfad. Ein anderer Commit, Tree oder Manifest-Blob scheitert geschlossen. Nach jeder Änderung an Commit/Tree/Manifest oder Probe-Artefakten muss der Platform-Owner die Installation und Policy auf den neuen exakten SHA rotieren; eine alte Freigabe gilt nicht weiter.

Negative Pflichtproben: Extra-Argument, zusätzliches/fehlendes/umgeordnetes stdin-Feld, uppercase/verkürzte ID, nicht allowlisteter SHA, Symlink, Mode-/Owner-/Hash-Drift, Parallelaufruf sowie PATH-/`PYTHONPATH`-/Loader-/Proxy-Umgebung. Alle müssen vor systemd-Ausführung scheitern.

Nach Installation führt ausschließlich der Platform-Owner das nicht per sudo freigegebene root-owned `test-negative-escape-matrix` ohne Argumente aus. Es prüft den vollständigen installierten sudo→Gate-Pfad, stellt jede einzelne Drift in einem `finally`-Pfad wieder her, attestiert den ruhenden Produktzustand und schreibt atomar root-owned Mode `0400` nach `/var/lib/coop-due-confirmation-probe/evidence-<exact-commit>.json`. CI mutiert keine root-owned Assets.
