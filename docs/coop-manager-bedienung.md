# Coop Manager – Bedienung in Vikunja

> **Historische Bedienung – nicht mehr der Influencer-Zielprozess.** Neuer Gmail-first-Vertrag: [Influencer-Management ohne Vikunja-Abhängigkeit](influencer-gmail-first-cutover.md). Bestehende Aufgaben und Belege bleiben erhalten; diese Anleitung ist keine Erlaubnis zur Reaktivierung.

> **Oberflächenvertrag:** Vikunja ist die einzige Arbeits-, Entscheidungs- und Freigabeoberfläche. Gmail belegt Empfang und Versand. Discord ist nach dem separat freigegebenen Cutover nur Archiv und Kanal für Ausnahmealarme. Ein Vikunja-Status allein beweist niemals einen Versand.

## Die sieben Arbeitsstände

1. **Eingang / Bewertung** – neue echte Anfrage; noch keine Versandwirkung.
2. **Entscheidung / Antwort erforderlich** – Bewertung liegt vor, Saschas Entscheidung oder eine wesentliche Angabe fehlt.
3. **Entwurf / Freigabe erforderlich** – genau ein aktueller Entwurf ist sichtbar.
4. **Freigegeben / Versand ausstehend** – der unveränderte aktuelle Entwurf wurde von Sascha freigegeben; noch kein Versandbeleg.
5. **Gesendet / wartet auf Partner** – erst Gmail `SENT`-Read-back plus `[OUT]`-Kommentar belegen den Versand.
6. **Geplant / in Umsetzung** – Vereinbarung steht, Produktion läuft.
7. **Abgeschlossen / abgesagt / archiviert** – terminal, immer mit Grund. Dieser Stand behauptet keine versendete Absage.

`REVIEW`, `BLOCKIERT`, `SEND_UNCERTAIN`, `SYNC_FEHLER` und `IDENTITÄT_UNKLAR` sind Warnungen, keine Arbeitsstände. Bei ihnen erfolgt kein externer Schritt.

## 1. Neue Anfrage und Bewertung

Eine echte neue Anfrage erhält genau einen deduplizierten Task. Newsletter und automatische Affiliate-Mails werden nicht als Kooperation angelegt; unklare Fälle landen in `REVIEW`.

Prüfe im Task:

- Gmail-Thread und letzte `[IN]`-Evidence;
- Marke/Agentur und konkrete Kampagne – nicht nur Absendername oder Domain;
- Format, Produktfit und technische Claims;
- Vergütung/Barter, Aufwand, Installation, Rechte, Exklusivität und Terminrisiko;
- Empfehlung, offene Punkte und nächste Aktion.

**Beispiel:**

> „Bewerte die Anfrage. Noch keine Antwort senden. Prüfe Budget, Nutzungsrechte und ob eine Integration in ein bestehendes HA-Video passt.“

Eine Empfehlung ist keine Entscheidung. Fehlende materielle Bedingungen dürfen nicht erfunden werden.

## 2. Entscheidung

Normale Kommentare in Deutsch oder Englisch sind zulässig. Keine IDs, Hashes oder Befehlssprache sind nötig.

- „Bitte freundlich ablehnen, wir haben aktuell keine Kapazität.“ – nur eine eng bestimmte Absage; bei unklarem Empfänger/Thread `REVIEW`.
- „Die Koop ablehnen und nur archivieren.“ – interner Abschluss, keine Mail.
- „Bitte nur nach dem Budget fragen.“ – erzeugt/ändert einen Entwurf, sendet nicht.
- „Integration mit Video \"Heizungs-Video\" verknüpfen.“ – verknüpft nur das eindeutig gefundene bestehende HA-Video; keine Mail.
- „Bitte eigenes Video anlegen.“ – erzeugt ein dedupliziertes dediziertes HA-Video samt rückgelesener Parent-/Child-Relation; keine Mail.
- „Status nach Umsetzung verschieben.“ – verschiebt nach `Geplant / in Umsetzung` und liest den Bucket zurück; keine Mail.

Ein bloßes „passt“ ist **nie** sendefähig. Die Versandfreigabe muss die unmittelbar davor sichtbare Bot-Frage zu genau diesem Entwurf beantworten und ausdrücklich „schick … raus“, „jetzt senden“, „send it“ oder „go ahead“ enthalten. Nach einer Planungsfrage, bei Terminbezug, Negation oder Änderungswunsch entsteht kein Versand.

## 3. Entwurf und Korrektur

Ein Task hat genau einen aktuellen sendefähigen Entwurf. Jede Änderung an Text, Betreff, Empfänger, Thread, Sprache, Anhängen oder Reply-Ziel erzeugt intern eine neue unveränderliche Revision und entwertet frühere Freigaben.

**Beispiele:**

- „Bitte einen kurzen Entwurf auf Englisch erstellen. Nur nach dem Budget fragen.“
- „Bitte kürzer. Den Satz zu Nutzungsrechten entfernen.“
- „Nicht senden; ich korrigiere den Termin noch.“

Eine Korrektur sendet niemals den alten oder den automatisch überarbeiteten Text. Der neue Text muss erneut sichtbar vorliegen. Neue Gmail-Inbounds entwerten eine offene Freigabe.

Der Worker führt die dokumentierten Korrekturen wirklich aus: „kürzer/shorter“ kürzt den aktuellen Text; „Den Satz zu Nutzungsrechten entfernen“ entfernt genau den passenden Satz. Ist das Thema nicht eindeutig oder nicht vorhanden, erscheint `REVIEW` statt einer unveränderten Erfolgsrevision.

## 4. Freigabe und Versand

Sicheres Beispiel bei genau einem aktuellen Entwurf:

> „Passt, schick das bitte so im bestehenden Thread raus.“

Vor Versand werden Actor, aktueller Entwurf, Payload-Digest, Gmail-Thread, Empfänger, Sprache, letzter Inbound, Taskzustand und `mute` erneut gebunden. Bot-, importierte Gmail- oder Partnerkommentare autorisieren nie.

Unmittelbar vor dem Provider-Aufruf liest der Worker diese Quellen erneut: den unveränderten Freigabekommentar, Bot-/Human-Pins, aktuellen Task und Bucket, terminalen Zustand, attestierte Paket-/Deliverable-Bindung, Paket-Master-`mute`, aktuellen Draft samt Binding, letzten Gmail-Inbound sowie Reply-Thread und Empfänger. Eine Abweichung erzeugt `REVIEW`; dazwischen liegt nur noch der atomare Versand-Claim.

Nach erfolgreichem Versand erscheinen:

- Gmail-`SENT`-Read-back für Thread, Empfänger und Payload;
- genau ein append-only `[OUT]`-Kommentar mit `Event-Key`;
- Arbeitsstand `Gesendet / wartet auf Partner`.

Fehlt dieser Beleg, gilt die Mail nicht als gesendet. Bei Lost ACK wird über den deterministischen Aktionsschlüssel reconciled; es gibt keinen blinden Retry. `SEND_UNCERTAIN` bedeutet: nicht erneut freigeben, sondern Gmail `SENT` prüfen lassen.

## 5. Warten und Follow-up

In `Gesendet / wartet auf Partner` schuldet der Partner die nächste Aktion. Ein Follow-up braucht aktuelle Gmail-Evidence und eine neue Freigabe. Ein Bucketwechsel allein sendet nichts. Trifft eine Antwort ein, wird sie einmal als `[IN]` mit Gmail-Message-ID angehängt und der Task neu bewertet.

## 6. Paket und Deliverables

Ein Paket hat:

- genau einen **Master** für Vertrag, Gesamtvergütung/-zahlung, Threadanker, Gesamtfortschritt und Deliverable-Liste;
- genau ein **Deliverable-Child** je noch relevantem vereinbartem Ergebnis.

Globale Paketkommunikation gehört auf den Master, deliverable-spezifische Kommunikation auf das Child. Historische IN/OUT-Chroniken werden nie kopiert. Der Master ist kein Video und hat keine direkte HA-Video-Relation.

Die Zuordnung erfolgt nicht über Titel oder Namensähnlichkeit. Der Operator importiert vor der Baseline ein attestiertes Binding aus Coop-Task-ID, unveränderlichem Deliverable-Key, exakter HA-Video-ID, optionaler Paket-Master-ID und Typ (`integration`, `dedicated`, `package_master`). Fehlt die Bindung oder stimmt die Live-Relation nicht mehr, erscheint sichtbar `REVIEW`.

**Beispiel:** Paket „3 Videos“

- Master: Vertrag und Zahlung;
- Child 1: „Long Form Wärmepumpe“;
- Child 2: „Integration Heizungssteuerung“;
- Child 3: „Short Energiemonitor“.

Nur das jeweilige Child wird dem passenden HA-Video untergeordnet.

Der Paket-Master hat ausdrücklich **keine** `video_task_id`. Jedes Deliverable hat eine konkrete Video-ID. Worker und `health` lesen alle Seiten beider Projekte und alle Relationsarten/-richtungen: Der Master darf zu **keiner** Aufgabe des HA-Video-Projekts direkt verbunden sein; jedes Deliverable muss dagegen seine unveränderlich attestierte Video-Relation in beiden Richtungen besitzen. Unvollständige Seiten, wechselnde Counts, wiederholte IDs oder Relationsdrift blockieren fail-closed.

## 7. HA-Video-Bezug

- **Dediziertes Kooperationsvideo:** eine deduplizierte grüne Aufgabe in `Home Assistant Themenradar`; gleiches bestätigtes Due Date; HA-Video ist Parent, Coop-/Deliverable-Task ist Child.
- **Integration:** vorhandenes konkretes HA-Video wiederverwenden. Kein spekulatives Video anlegen. Ohne eindeutiges Parent-Video bleibt die Partnerkommunikation blockiert.
- **Paket:** nie Master → HA-Video; nur Deliverable → passendes HA-Video.

Nach Relationsänderungen müssen beide Richtungen sichtbar sein: HA-Task zeigt `subtask`, Coop-Task `parenttask`.

Für ein dediziertes Video wird vor der Anlage eine dauerhafte Aktionsmarke gespeichert. Ist die Provider-Antwort verloren oder der Worker abgestürzt, wird die Anlage **nicht** wiederholt und kein ähnlich benannter Task übernommen. Der Worker durchsucht vollständig nach exakt dieser Marke und prüft Projekt, Titel, Termin und Bot-Identität. Kein Treffer bedeutet weiter warten; mehrere oder widersprüchliche Treffer bedeuten `REVIEW`. Bis zur eindeutigen Auflösung keine zweite „Video anlegen“-Anweisung schreiben.

## 8. Due Date und Kalender

Das Due Date bedeutet den bestätigten Partner-Publikationstermin, nicht den Sendezeitpunkt des Workers. Ein bestehendes Datum beim Cutover ist baseline-only.

Nur Saschas konkrete Terminangabe/-bestätigung darf:

1. das Due Date auf dem autoritativen HA-Video und dem zugehörigen Coop-Task abgleichen;
2. genau einen deduplizierten Google-Kalendertermin erzeugen/aktualisieren;
3. genau einen aktuellen Partner-Sprachentwurf mit Kontext und Datum erzeugen.

Ohne belegte Uhrzeit wird ein Ganztagstermin verwendet; keine Uhrzeit erfinden. Der Datumsentwurf bleibt freigabepflichtig. Unveränderte Saves, Spiegelungen und wiederholte Polls sind No-ops. Ein neues Datum in der Vergangenheit ist `REVIEW`.

Der Kalendereintrag verwendet eine stabile Event-ID aus Coop-Task und Deliverable-Key. Vor dem Google-Write wird ein persistenter Attempt-Claim geschrieben; anschließend werden Titel, Ganztags-Start/-Ende und private Bindungsfelder aus Google zurückgelesen. Ein verlorenes ACK wird nur reconciled, niemals blind wiederholt. Vikunja-Due-Dates werden ebenfalls rückgelesen. Erst danach wird der sichtbare, erneut freigabepflichtige Terminbestätigungsentwurf angelegt.

Die **gesamte** Aktion (alle Vikunja-Due-Dates, Kalender und Entwurf) wird vor dem ersten Provider-Write mit Quellereignis, Binding-Hash und allen Legs dauerhaft geclaimt. Ein konkurrierendes neues Datum bleibt blockiert, solange die frühere Aktion nicht vollständig `VERIFIED` ist.

## 9. `mute`, Unmute und No-Catch-up

Das Label heißt exakt `mute` (Groß-/Kleinschreibung wird dedupliziert).

- auf Einzel-Koop: blockiert alle Partner-Outbounds;
- auf Paket-Master: blockiert Master und alle Deliverables;
- nur auf Deliverable: blockiert nur diesen Zweig.

Gmail-Inbounds dürfen weiterhin read-only synchronisiert werden; interne Planung und Kalenderarbeit bleiben möglich. `mute` blockiert neue Drafts, Follow-ups, Due-Date-Mitteilungen und Freigaben. Eine Freigabe umgeht `mute` nie.

Der Worker persistiert pro Task eine Mute-Generation. Beim Erkennen von Mute und erneut beim Unmute werden alle bis dahin sichtbaren Kommentare als gesehen versiegelt, offene Dialog-Runs als nicht auslieferbar markiert und aktuelle Drafts ungültig. Es gibt keinen Catch-up aus der stummen Zeit. Danach ist für einen Versand eine neue aktuelle Vorlage plus neue Sascha-Freigabe nötig. Voraussetzung ist der vorgesehene periodische Workerbetrieb: ein Mute, das vollständig zwischen zwei Polls gesetzt und wieder entfernt wird, ist keine belastbare Kontrollhandlung.

## 10. Fehler und `REVIEW`

Nichts senden und `REVIEW` setzen bei:

- unklarer Actor-Provenienz;
- `[IN]`/`[OUT]` von einem Human, falschen Bot oder ohne den attestierten Gmail-Source-Event-Key;
- mehreren Entwürfen, Threads oder Empfängern;
- neuem Inbound oder Korrektur nach Freigabe;
- fehlenden Preisen, Rechten, Deliverables oder anderen materiellen Bedingungen;
- unklarer Paket-/HA-Relation oder Label-/Pagination-Lesefehler;
- keinem, mehreren oder widersprüchlichen Action-Key-Treffer nach einer unklaren HA-Video-Anlage;
- Gmail-/Vikunja-Drift, mehreren SENT-Treffern oder unbekanntem Sendestatus.

Die natürliche Rückfrage nennt keine internen IDs, zum Beispiel: „Meinst du den aktuellen Entwurf an Anna im bestehenden Gmail-Thread?“

Ein sichtbarer `REVIEW`-Kommentar gilt nur dann als materialisiert, wenn genau ein Kommentar mit dem kanonisch erwarteten deutschen Text, der exakten Event-Key-Zeile, dem gepinnten Bot-Actor und dem nativen (nicht aus Gmail importierten) Source-Zustand rückgelesen wird. Ein fremder Kommentar mit erratenem Event-Key, abweichender Text oder ein doppelter Treffer autorisiert und dedupliziert nichts; der Fall bleibt blockiert.

## 11. Abschluss und Archiv

Zum Abschluss immer einen Grund dokumentieren, etwa `ABGESCHLOSSEN_ERFÜLLT`, `ABGESAGT_EXTERN_VERIFIZIERT`, `ARCHIVIERT_OHNE_ANTWORT`, `DUPLIKAT_ZUSAMMENGEFÜHRT` oder `KEINE_ECHTE_KOOP`. Eine Absage ist nur dann extern erfolgt, wenn Gmail `SENT` dies belegt.

## 12. Tägliche Bedienung

Die technische Freigabe von Generation, No-send-Smoke, Arm oder Timer ist **keine** Freigabe für eine Partner-Mail oder Kalenderänderung. Jede Partnernachricht benötigt weiterhin eine neue, konkrete Freigabe am aktuellen Entwurf; Korrektur oder neuer Inbound macht sie ungültig. Eine Lifecycle-Freigabe darf nie als pauschale Versandfreigabe interpretiert werden.

1. `REVIEW`, `SEND_UNCERTAIN`, `SYNC_FEHLER` und blockierte Tasks zuerst prüfen.
2. Neue Eingänge bewerten und deduplizieren.
3. Entscheidungen und offene Materialfragen bearbeiten.
4. Aktuelle Entwürfe prüfen; Korrekturen vor Freigaben erledigen.
5. Wartende Threads anhand Gmail-IN/SENT abgleichen.
6. Due Dates, HA-Relationen und Kalenderprojektion prüfen.
7. Erfüllte/abgesagte Fälle mit Grund abschließen.

## 13. Notfall

Bei verdächtigem Versand, Identitätsdrift oder Doppelverarbeitung: **keinen weiteren Kommentar mit Freigabewirkung schreiben**, `mute` am betroffenen Master/Task setzen und den Operator-Kill-Switch/Quarantäne ausführen lassen. Die Aktivierung ist vierstufig (Generation, Zero-Write-Smoke, Arm, Timer) und jede Stufe kann dormant zurückgerollt werden; Arm startet nie den Timer und der Timer holt keine verpassten Läufe nach. Alle Stufen einschließlich Installation, Quarantäne und Rollback teilen einen globalen Lifecycle-Lock. `dialog lifecycle busy` beendet einen konkurrierenden Aufruf ohne Änderungen. Marker und Pending-Dateien werden nur bei exaktem Typ, root-Owner, Modus `0600`, Linkzahl und Inhalt akzeptiert; beschädigte, verlinkte oder unerwartete Einträge werden nicht gelöscht. Eine vorhandene oder manipulierte Timer-Pending-Sperre blockiert immer und darf nicht manuell gelöscht werden; der Operator muss Typ, Owner, Modus, Linkzahl und Inhalt über den attestierten Lifecycle klären. Die Runtime reserviert vor jedem einzelnen Provider-HTTP-Write dauerhaft einen Budgetplatz der Activation-Generation; Task-Anlage und anschließender Bucket-Write zählen getrennt. PID-Wechsel, Neustart und direkter CLI-Aufruf setzen diese Zähler nicht zurück. State-, Binding-, Credential-, Receipt- oder SHA-Drift blockiert. Wiederanlauf erst nach Gmail-SENT-/Lost-ACK-Reconciliation, State-Sicherung, unabhängiger Prüfung und neuer Ceremony/Generation. Siehe [`coop-manager-operator-runbook.md`](coop-manager-operator-runbook.md).
