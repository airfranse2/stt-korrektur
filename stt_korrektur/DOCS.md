# STT-Korrektur

Sitzt als Spracherkennung zwischen deinem Sprachassistenten und einer
beliebigen Spracherkennung in Home Assistant (Whisper, Google, HA Cloud …).

Ablauf pro Sprachbefehl:
1. Audio geht an die in der Oberfläche gewählte Spracherkennung.
2. Korrekturliste: steht genau dieser Satz in der Liste, wird er ersetzt.
3. Eindeutig: enthält der Text einen bekannten Begriff aus Home Assistant
   (Name, Alias, Bereich, Wort aus einem Sentence-Trigger), bleibt er.
4. Klangvergleich (Kölner Phonetik) gegen diese Begriffe und gegen
   Wortgruppen, die aus deinen Korrekturen gelernt wurden.
5. Kein Abgleich möglich: Eintrag in die Fehlerliste, Audio optional speichern.

Bedienung über „STT-Korrektur“ in der Seitenleiste.

Ablage:
- Aufnahmen: Medien → stt_korrektur (/media/stt_korrektur)
- Korrekturliste als CSV: /share/stt_korrektur/korrekturen.csv

## Trainingsdaten und Google Drive (Reiter „Training“)
- Jede gespeicherte Aufnahme wird mit erkanntem und gesprochenem Text verzeichnet (/data/aufnahmen.jsonl).
- Export als ZIP: audio/*.wav + metadata.csv (file_name, transcription) – Format für Whisper-Fine-Tuning.
- Google Drive: eigenes Google-Cloud-Projekt mit OAuth-Client „Fernseher und Geräte mit begrenzter Eingabe“,
  Berechtigung nur „drive.file“ (das Add-on sieht nur selbst angelegte Dateien).

## Trainingsaufnahmen über den Echo (Reiter „Training“)

Das Add-on meldet sich zusätzlich als Aktivierungswort-Erkennung `stt_korrektur_training`. Diese löst nie aus:
Sie schneidet den Dauer-Stream eines Satelliten an Sprechpausen und beschriftet jedes Stück mit dem Satz,
der gerade in der Oberfläche angezeigt wird. Trainingsaufnahmen (`…_training.wav`) werden nicht automatisch gelöscht.

Einmalig: Wyoming-Integration „STT-Korrektur“ neu laden → Assistent „Training“ anlegen →
dort ⋮ → Streaming-Aktivierungswort → `stt_korrektur_training`.
Pro Runde: Echo auf Aktivierungswort-Engine „Home Assistant“ und Assistent „Training“, danach zurückstellen.

### Trainingssätze zusammenstellen

„Zusammenstellen“ erzeugt Sätze aus aktiven Automationen und – für Geräte ohne eigene Automation – aus
natürlichen Satzmustern (mit passendem Artikel) und deinen eigenen Formulierungen aus dem Verlauf.
Jeder Gerätesatz wird mit den offiziellen Home-Assistant-Intents geprüft (github.com/home-assistant/intents):
standardmäßig genau der Stand, den deine Home-Assistant-Version mitbringt, wahlweise der neueste von GitHub.

## Person, Echo und Raum (ab 2.18.0)

- Personen (nur Haushaltsmitglieder) werden im Reiter Training unter „Personen verwalten“ gepflegt.
- Jede Trainingsrunde braucht „Wer spricht?“ und „Welcher Echo?“. Der Raum kommt aus dem Bereich des Echos in Home Assistant.
- Alltagsbefehle bekommen Echo und Raum automatisch aus dem Assist-Protokoll; sie zählen als Testmenge (einsatz = test).
- metadata.csv enthält zusätzlich: einsatz, person, echo, raum, modus.
- Alle Alltagsbefehle werden gespeichert (die Option „nur bei Misserfolg“ entfällt).
- Lokale Aufbewahrung: gelöscht wird erst, wenn eine Aufnahme in Google Drive liegt; Aufnahmen offener Fehlerlisten-Einträge bleiben.
  Ohne Google Drive werden Trainingsaufnahmen nie gelöscht. Warnung, wenn länger kein Upload gelang.
- Gelernte Schaltwort-Varianten („dann“ → „an“) sind standardmäßig aus.

## Ergebnis jedes Befehls (ab 2.19.0)

Nach jedem Sprachbefehl liest das Add-on aus dem Assist-Protokoll von Home Assistant, was mit dem Befehl passiert ist:

- **✓ ausgeführt** – Gerät geschaltet, Frage beantwortet oder Automation vollständig durchgelaufen
- **✗ nicht verstanden** – kein passender Satz, Gerät/Bereich nicht gefunden oder kein Text erkannt
- **⚠ ohne Wirkung** – Gerät meldet Fehler, oder die Automation wurde von einer Bedingung gestoppt
- **✗ Fehler** – Fehler in der Pipeline oder in der Automation
- **? Wirkung unklar** – Lauf nicht abgeschlossen oder keine Automation eindeutig zuzuordnen

Antwortet Home Assistant mit „Fertig“, stammt das fast immer von einer Automation mit Satz-Auslöser. Dann wird
deren Ablaufprotokoll (Trace) aus demselben Zeitpunkt geprüft. Steht dort „(nur über die Uhrzeit zugeordnet)“,
war der Satz-Auslöser im Protokoll nicht erkennbar.

Der Verlauf zeigt das Ergebnis samt Antwort von Home Assistant, oben mit Filter und Erfolgsquote.
Befehle mit „nicht verstanden“, „ohne Wirkung“ oder „Fehler“ kommen in die Fehlerliste – auch wenn die Korrektur
nichts zu beanstanden hatte (abschaltbar unter Einstellungen). Der Grund steht beim Eintrag.
In der metadata.csv steht das Ergebnis in der Spalte `ergebnis`.

## Klangvergleich: nur beobachten (ab 2.20.0)

Schalter **Einstellungen → Klangvergleich → „Klangvergleich darf ändern“** (Standard: aus).

- **Aus (nur beobachten):** Der Klangvergleich rechnet weiter, ändert aber nichts. Im Verlauf steht
  „🔊 Klangvergleich hätte geändert: …“, oben gibt es einen Filter dafür. In der Fehlerliste erscheint der
  Vorschlag mit „übernehmen“ (trägt ihn ins Feld ein, gespeichert wird mit „Speichern“).
  Aus dem Verlauf lässt er sich mit „in Korrekturliste“ direkt als feste Korrektur übernehmen.
- **An:** wie bisher – ähnlich klingende Wörter werden durch bekannte Namen ersetzt.
- Immer aktiv, unabhängig vom Schalter: Korrekturliste, exakt bekannte Namen und Aliase
  (auch in anderer Schreibweise, z. B. „Couch licht“ → „Couchlicht“) und die Vereinheitlichung.

Zusammen mit dem Ergebnis aus Home Assistant zeigt der Verlauf, ob der Klangvergleich bei „nicht verstanden“
geholfen hätte oder falsche Befehle erzeugt hätte.

Behoben in 2.20.0: „Speichern“ in der Fehlerliste las seit der Mehrfachauswahl das Auswahlkästchen statt
des Textfelds. Dabei gespeicherte Einträge mit der Änderung „on“ werden beim Start automatisch wieder geöffnet.


## Haushaltsprofil (ab 2.22.0)

Reiter **Training → „Haushaltsprofil – was trainiert wird“**. Bestimmt, woraus „Zusammenstellen“ die Sätze bildet:

- **Befehlsgruppen** ohne Gerät, jeweils an-/abwählbar: Medien-Navigation, Lautstärke, Abspielen,
  Timer, Wecker, Ankündigung, Uhrzeit. Die Satzformen stammen aus den Medien-Automationen,
  der Wecker-Automation, sprachbefehle.yaml und den eingebauten Home-Assistant-Sätzen – jeder Satz wird
  von Home Assistant verstanden. Zahlen als Ziffern („Lautstärke auf 40 Prozent“, „7 Uhr 35“).
- **Mediennamen**: Playlisten, Radiosender, Künstler – genau so geschrieben wie in Music Assistant.
  Je Name werden „Sätze je Name“ erzeugt (z. B. „spiel die Playlist Dance“, „spiel Playlist Dance zufällig“).
- **Ankündigungstexte** für „Ankündigung …“.
- **Geräte und Namen**: Geräte, die nie per Sprache geschaltet werden, und Namen/Aliase, die man nie sagt, abwählen.
- **Automationen und eigene Sätze**: welche Satz-Auslöser ausgeschrieben werden. Medien- und Wecker-Automationen
  sowie Custom Sentences sind standardmäßig aus, weil die Befehlsgruppen sie mit echten Namen abdecken.

Der Schalter „Stille am Ende anhängen“ (2.21.0) ist wieder entfernt – er hat bei Whisper nichts bewirkt.

## Neue Oberfläche (ab 2.23.0)

Gestaltung im Stil von Microsoft Fluent 2: Karten mit Titel, Aktionen rechts oben (+, Aktualisieren) und Pfeil
zum Auf-/Zuklappen (wird pro Karte gemerkt). Oben rechts: Design System / Hell / Dunkel.

- **Übersicht** – nächster sinnvoller Schritt, Erfolgsquote, Trainingsstand je Person und Echo, Speicherung.
- **Befehle** – Verlauf und Fehlerliste in einer Liste. Filter: Alle, Zu prüfen (= bisherige Fehlerliste),
  nach Ergebnis, Klangvergleich, Echo. Antippen öffnet die Prüfung:
  „Als Regel speichern“ (gilt künftig für jeden gleichen Satz),
  „Nur diese Aufnahme beschriften“ (nur fürs Training), „Unbrauchbar“ (kommt nicht ins Training),
  bei „Zu prüfen“ zusätzlich Ignorieren und Löschen sowie Mehrfachauswahl.
- **Training** – nur das Aufnehmen: Sätze zusammenstellen, Wer und wo, Dauer-Stream oder Alexa-Modus.
  Wiederholungen gibt das Add-on vor: 2 je Satz, kurze Befehle 3, Ein-Wort-Befehle 4, +1 für Wörter,
  die im Alltag schon falsch erkannt wurden (höchstens 4).
- **Einstellungen** mit Seitennavigation:
  - *Sprache*: Spracherkennung (mit Feld „Modell“ für die Auswertung), Audio-Aufbereitung, Aufnahme,
    Klangvergleich, Vereinheitlichung, Korrekturliste (Regeln/Ignoriert), Ausprobieren
  - *Speicherung*: Google Drive, Aufnahmen lokal/in Drive
  - *Geräte und Namen*: Geräte und Namen, Schaltwörter, Begriffe, Home-Assistant-Sätze, Befehlsgruppen,
    Mediennamen, Ankündigungstexte, Automatisationen, Eigene Sätze
  - *Training*: Training (Mischen, Sätze pro Gerät, Schnitt, Alexa-Verschnaufpause, Diagnose),
    Einrichtung in Home Assistant, Personen

Neu in der metadata.csv bzw. im Index: `modell` je Befehl; Beschriftung und „unbrauchbar“ je Aufnahme.

## Trainingsplan und nächste Runde (ab 2.24.0)

Das Add-on legt selbst fest, wie viele Trainingsaufnahmen gebraucht werden – je **Einheit**:
jedes Gerät (mit den Namen, die du sagst), jede Playlist / jeder Radiosender / Künstler, jede Befehlsgruppe.

- **Ziel je Einheit:** Grundwert (Gerät/Name 12, Navigation 30, Lautstärke/Timer/Wecker 24, Ankündigung/Uhrzeit 8)
  + Nutzung im Alltag (bis +10) + Fehler im Alltag (4 je Fehler, bis +16) + Verwechslungsgefahr mit einem ähnlich
  klingenden Namen (+8). Geräte und Namen 10–50, Befehlsgruppen 8–60.
- **Verteilung:** auf Personen nach Sprechanteil, auf Echos nach der Nutzung dieser Einheit am jeweiligen Echo
  (Raum-Relevanz), gemischt mit der allgemeinen Nutzung des Echos.
- **Bestand:** Trainingsaufnahmen dieser Person an diesem Echo. Alltagsbefehle zählen nicht (Testmenge).
- **Nächste Runde:** ca. 90 Aufnahmen (~10 Minuten) aus den größten Lücken, je Einheit verschiedene Satzformen,
  bevorzugt Sätze, die noch nicht aufgenommen wurden. Wiederholungen 2–4, höchstens so viele, wie noch fehlen.
- **Freie Runde:** alle Sätze aus dem Profil, optional gefiltert – für Sonderfälle.
- **Ampel:** rot unter 30 %, gelb ab 30 %, grün ab 70 %. „Bereit zum Training“, sobald die Kombination mit dem
  größten Ziel (Hauptperson am Haupt-Echo) 70 % erreicht.

In der metadata.csv stehen jetzt auch `einheit` und `modell`.

## Trainieren auf dem PC (ab 2.24.0)

Training → Trainingsdaten → „Trainingsprogramm für Windows“. Das Programm liest den Google-Drive-Ordner
(Google Drive für Desktop), trainiert whisper-small mit LoRA, wandelt ins faster-whisper-Format (int8) um und
vergleicht Original und eigenes Modell auf den bestätigten Alltagsbefehlen. Anleitung: LIESMICH.txt im Paket.

## Rechtschreibprüfung (ab 2.26.0)

Beim Speichern einer Beschriftung, Bestätigung oder Regel prüft das Add-on den Text gegen den eigenen Wortschatz
(Gerätenamen und Aliase genau so, wie sie in Home Assistant stehen, Bereiche, Schaltwörter, Mediennamen, Wörter der Befehlsgruppen,
Grundwörter). Ist ein Wort unbekannt, aber ein bekanntes fast gleich geschrieben („Esstischlich“ → „Esstischlicht“),
oder ergeben zwei Wörter zusammen einen bekannten Namen („Gang Licht“ → „Ganglicht“) und gibt es die getrennte
Schreibweise nicht auch als Alias, erscheint ein Vorschlag. Neue Schreibweisen werden nie erfunden:
„Korrigieren und speichern“ oder „So lassen und speichern“. Ohne Bestätigung wird nichts geändert.

Training → „Rechtschreibprüfung“ → „Alle prüfen“ prüft alle bestehenden Beschriftungen, Regeln und Trainingstexte,
fasst gleiche Texte zusammen und übernimmt Vorschläge einzeln oder alle auf einmal.

## Verbindungen und Systemzustand (ab 2.27.0)

Home Assistant baut die Verbindung zum Aktivierungswort (Dauer-Stream fürs Training) immer wieder neu auf und lässt
die alten offen. Sie bleiben bestehen; nach Stunden waren keine Datei-Nummern mehr frei
(„No file descriptors available“), was auch Home Assistant selbst belasten konnte. Das Add-on schließt
nur noch hängende Spracherkennungs-Verbindungen selbst (nach 10 min) und hebt beim Start das Limit für offene
Dateien an. Aktivierungswort-Verbindungen schließt es NIE: Home Assistant verbindet dann sofort und ohne Pause neu – auch nach
dem Umschalten der Pipeline, weil HA die alten Läufe weiter hält. Das hat Home Assistant zweimal zum Absturz gebracht
(2.27.1, 2.28.2). Die alten Verbindungen verschwinden mit dem nächsten Neustart von Home Assistant. Deshalb die
Trainings-Pipeline am Echo nur während einer Aufnahmerunde einschalten; für längeres Training den Alexa-Modus nutzen. Gleiche Fehler stehen höchstens einmal pro Minute im Protokoll. Einstellungen → Speicherung → „Systemzustand“ zeigt, wie viele gerade offen sind; bei hohen
Werten steht alle 5 Minuten eine Aufschlüsselung im Protokoll.

Einstellungen → Speicherung ist neu geordnet: Aufnahme (bisher unter Sprache) · Aufnahmestatistik · Google Drive ·
Einrichtung in Google Cloud · Systemzustand.

## Eigene Satzformen der Befehlsgruppen (ab 2.28.0)

Einstellungen → Geräte und Namen → Befehlsgruppen → „Sätze anpassen“: Jede Liste (z. B. Radiosender, Navigation,
Timer stellen) lässt sich bearbeiten – ein Satz pro Zeile, so wie ihr es wirklich sagt. Platzhalter wie {name},
{dauer}, {uhrzeit}, {tag}, {zahl}, {prozent}, {text} werden beim Training mit echten Namen bzw. gut gestreuten Werten
gefüllt. „Standard wiederherstellen“ setzt eine Liste zurück. Eigene Sätze zählen im Trainingsplan zur jeweiligen Gruppe.
Neu im Standard: „spiel Radio {name}“ und „spiel den Radiosender {name}“.

## Farben und Suchen/Ersetzen (ab 2.28.1)

Lichter, die in Home Assistant Farben können (supported_color_modes hs/rgb/xy …), bekommen zusätzlich Farbsätze
(„Couchlicht rot“, „stelle das Couchlicht auf blau“, „ändere die Farbe vom Couchlicht auf grün“) – nur Formen, die
Home Assistant tatsächlich versteht. Training → Rechtschreibprüfung → „Suchen und ersetzen“: ersetzt ein Wort oder
eine Wortgruppe in allen Beschriftungen, Trainingstexten und Regeln (mit Vorschau), z. B. nach dem Umbenennen eines Geräts.

## Verwechslungen und schwere Alltagsfälle (ab 2.29.0)

Beschriftest du einen Alltagsbefehl anders, als Whisper ihn gehört hat (z. B. „Fernsehlicht ein“ gesagt,
„Couchlicht ein“ gehört), zählt das im Trainingsplan als Verwechslung – bei beiden Einheiten. Beide bekommen ein
höheres Ziel, „Nächste Runde“ nimmt sie gezielt auf. Das Trainingsprogramm am PC nimmt solche schweren Alltagsfälle
zur Hälfte ins Training (echte Bedingungen), die andere Hälfte bleibt zum Messen in der Testmenge. Zusätzlich lädt
es jetzt allgemeine deutsche Aufnahmen (FLEURS, einmalig ca. 300–400 MB), damit freie Sätze nicht leiden.

## Aufnahmen ohne Sprache (ab 2.30.0)

Ein nachtrainiertes Whisper „erfindet“ bei einer Aufnahme ohne Worte gern einen Befehl (nur „Alexa“ gesagt →
„Esszimmerlicht aus“ wird ausgeführt). Deshalb prüft das Add-on vorher, ob überhaupt gesprochen wurde: laute Abschnitte (≈ 8 dB über dem Grundrauschen,
Lücken bis 0,15 s überbrückt), ohne den Aktivierungswort-Rest am Anfang – ein Abschnitt ≥ 0,32 s oder zusammen ≥ 0,55 s.
Einzelne Klicks, Räuspern oder Signaltöne reichen nicht, und nach „Alexa“ muss der Befehl mindestens ein Viertel so laut
werden wie der Rest des Aktivierungsworts (leise Geräusche im Hintergrund zählen nicht). Sonst geht nichts an die Spracherkennung, im Verlauf steht „kein Text – keine Sprache erkannt“, die Aufnahme
wird zum Nachhören gespeichert. Abschaltbar unter Einstellungen → Sprache → „Aufnahmen ohne Sprache verwerfen“.

## Freie Runde mit Auswahl (ab 2.37.0)

Unter **Training → Neue Runde → Freie Runde …** wählst du gezielt aus, welche Befehle du üben willst:

- **Befehlsgruppen**, z. B. Medien: Navigation, Medien: Lautstärke, Timer, Wecker
- **Medien abspielen**, also Playlists, Radiosender und Künstler
- **Automationen**, einschließlich Node-RED
- **Geräte** nach Art: Lichter, Schalter, Rollläden
- **Einzelne Geräte und einzelne Mediennamen**, jeweils aufklappbar

Bei jeder Auswahl steht, wie viele Sätze dazugehören. Ohne Auswahl kommen alle Sätze in Frage. Zusätzlich lässt sich weiter nach Wörtern filtern. Unter „höchstens … Sätze je Gruppe/Gerät“ legst du fest, wie viele Sätze je Gruppe oder Gerät gezogen werden (3 bis 60). Deine Auswahl bleibt gespeichert. Die Wiederholungen legt das Add-on wie immer selbst fest.

Kurze Sendernamen wie „Ö3“ oder „FM4“ werden jetzt als ganzes Wort erkannt und richtig zugeordnet.

## Node-RED-Sentence-Nodes (ab 2.36.0)

Ab 2.36.1 ordnen der Abgleich mit Home Assistant und der Trainingsplan auch Sätze mit Platzhaltern richtig zu, z. B. „wie warm ist es im Wohnzimmer“ zur Vorlage „wie warm ist es [im] {raum}“. Das gilt für Automationen und für Node-RED-Nodes. Dafür verwendet das Add-on hassil, also dieselbe Bibliothek, mit der Home Assistant diese Sätze erkennt. Vorlagen, die auf Regeln von Home Assistant verweisen (`<name>`, `<area>` …), werden dabei übersprungen.

Ab 2.36.2 gilt das auch für die Automationen hinter den Befehlsgruppen, z. B. „Mediaplayer Navigation“, und zwar auch dann, wenn sie fürs Training abgewählt sind. Die Abwahl bedeutet nur, dass aus ihnen keine Trainingssätze erzeugt werden. Ihre Sätze sind trotzdem gültige Befehle. „noch einmal“, „von vorn“ oder „Aus“ gehören deshalb zur Befehlsgruppe.

Das Add-on liest auch die Sätze aller aktiven Sentence-Nodes aus Node-RED ein. Nicht mitgelesen werden Nodes, die deaktiviert sind oder in einem deaktivierten Flow liegen. Die eingelesenen Sätze erscheinen unter Einstellungen → Geräte und Namen → Automatisationen als „Node-RED „Flow: Node““ und lassen sich dort wie Automationen fürs Training ein- und ausschalten. Ihre Wörter kennt die Korrektur. Geräte, die in diesen Sätzen vorkommen, werden nicht vereinheitlicht.

Das Add-on liest die Flows aus dem Ordner des Node-RED-Add-ons (`/addon_configs/…_nodered/flows.json`) oder aus dem früheren Ordner `node-red` in der Home-Assistant-Konfiguration. Dafür braucht das Add-on ab dieser Version Lesezugriff auf die Add-on-Konfigurationen (`all_addon_configs:ro`). Nach dem Update unter Einstellungen → Geräte und Namen „Aktualisieren“ antippen.

## Ausführungs- und Bearbeitungsstatus (ab 2.35.0)

Jeder Befehl zeigt drei Dinge getrennt.

**Prozessschritte** sind das, was das Add-on getan hat. Schritte, die ausgeschaltet waren oder gar nicht erreicht wurden, fehlen:

- Aufbereitung: Ton aufbereitet
- STT: Text erkannt · kein Text erkannt · STT-Fehler
- Regel: Regel angewandt · keine Regel vorhanden
- Vereinheitlichung: vereinheitlicht · nicht vereinheitlicht (bereits korrekt | kein Gerät erkannt | eigene Automation vorhanden | nicht eindeutig)

**Ausführungsstatus**: setzt das Add-on automatisch, er ändert sich danach nie mehr.

- ✓ ausgeführt / ✓ ausgeführt (mit Regel): Home Assistant hat den Text als Befehl angenommen. Ob das Gerät dann wirklich schaltet, spielt keine Rolle.
- ✗ nicht verstanden / ✗ nicht verstanden (mit Regel): Home Assistant hat den Text bekommen, konnte aber nichts damit anfangen, oder das Ergebnis war nicht auffindbar.
- ∅ kein Text · ✗ STT-Fehler

**Bearbeitungsstatus**: setzt du selbst.

- ● zu prüfen: Anfangsstatus bei ✗ und ∅
- ✎ Text manuell korrigiert: optional „zusätzlich als Regel anlegen“
- ∅ Leer (trotzdem trainieren)
- ✗ kein gültiger Befehl
- ⊘ ignoriert

Bearbeiten lässt sich jeder Befehl, auch ein ausgeführter. Mit „↺ zurücksetzen“ machst du eine Bearbeitung rückgängig. Alle Bearbeitungen werden mit Uhrzeit festgehalten.

**Training**:

- Ausgeführte Befehle gehen automatisch ins Training, und zwar mit dem Text, der an Home Assistant ging. Bei einer Regel ist das der korrigierte Text, und zwar vor der Vereinheitlichung.
- Nicht verstandene Befehle zählen erst, wenn du sie bearbeitet hast.
- Bei „Leer“ geht die Aufnahme mit leerem Text ins Training.
- „kein gültiger Befehl“ und „ignoriert“ gehen nicht ins Training.

**Weitere Änderungen**:

- Der Klangvergleich ist entfernt, ebenso die daraus gelernten Wortgruppen und Schaltwort-Varianten. Die Korrektur arbeitet nur noch mit exakten Namen aus Home Assistant und deinen Regeln. Eine Regel gilt immer für genau einen erkannten Satz.
- „Zu prüfen“ ergibt sich jetzt aus dem Ausführungsstatus. Die offenen Einträge der alten Fehlerliste werden beim Start entfernt und in `korrekturen_offen_bis_2_34.json` gesichert. Die Liste „Ignoriert“ der Korrekturliste wird nicht mehr gebraucht.
- Das Ergebnis eines Befehls wird nur noch in Läufen von Assistenten gesucht, deren Spracherkennung STT-Korrektur ist.
- Ältere Befehle werden aus den gespeicherten Feldern eingeordnet. War ein Befehl nicht verstanden und hast du danach eine Regel angelegt, gilt er als „Text manuell korrigiert + Regel“.

## Infokarten (ab 2.34.0)

Jede Einstellungsseite (Sprache, Speicherung, Geräte und Namen, Training) und die Hauptseite Training beginnen mit einer Infokarte.
Ab 2.34.1 sind die Texte ausführlicher: Sie richten sich an alle, die das Add-on zum ersten Mal öffnen. Sie erklärt, was es dort gibt, woher die Daten kommen und wo sich Änderungen auswirken, mit kleinen Ablaufgrafiken. Jede Infokarte lässt sich zuklappen, der Zustand bleibt gespeichert.

„Begriffe“ und „Home-Assistant-Sätze“ sind jetzt eine Karte. Die Karten unter Geräte und Namen stehen in dieser Reihenfolge: Begriffe und Home-Assistant-Sätze, Geräte und Namen, Schaltwörter, Befehlsgruppen | Automatisationen, Eigene Sätze, Mediennamen, Ankündigungstexte.

Behoben: Die Personen-Karte war seit 2.32.0 leer, und „+ Person“ hat nichts getan.

## Abgleich mit Home Assistant (ab 2.33.0)

**Training → Abgleich mit Home Assistant → Prüfen** vergleicht alle Trainingstexte mit dem, was es in Home Assistant gibt und im Profil ausgewählt ist: Geräte mit Namen und Aliasen, eingeschaltete Automationen, Befehlsgruppen und Medien.

- **Andere Schreibweise:** Der Text klingt gleich, ist aber anders geschrieben, z. B. „Couchlicht“ statt „Couch Licht“. Mit **umschreiben** öffnet sich die Vorschau unter „Suchen und ersetzen“.
- **Ohne Entsprechung:** Kein Gerät, keine Automation und keine Befehlsgruppe passt, z. B. nach dem Entfernen eines Alias. Dafür gibt es drei Möglichkeiten:
  - **aus dem Training nehmen:** Alle Aufnahmen mit diesem Text werden als unbrauchbar markiert. Über die Prüfliste lassen sie sich zurückholen.
  - **umbenennen**
  - **passt so:** Der Text wird künftig ausgeblendet.

„Suchen und ersetzen“ findet jetzt auch Texte, die schon genau so dastehen (alt = neu), und meldet dann „nichts zu ändern“. Es ersetzt auch in Alltagsbefehlen, deren Trainingstext direkt aus der Erkennung kommt.

## Befehl ↔ Assist-Lauf zuordnen (ab 2.32.2)

Hören zwei Echos gleichzeitig „Alexa“, startet Home Assistant zwei Assist-Läufe fast zur selben Zeit. Bisher ordnete das Add-on einen Befehl nur über die Uhrzeit einem Lauf zu und erwischte dabei manchmal den Lauf des anderen Echos. Dann standen dort ein falsches Ergebnis (z. B. „nicht verstanden“) und das falsche Echo. Jetzt vergleicht das Add-on zusätzlich den Text, den es an Home Assistant zurückgegeben hat, mit dem Text im Lauf.

## Satz-Automationen trotz „nicht verstanden“ (ab 2.32.1)

Bei manchen Sätzen mit Platzhaltern (z. B. `{position}%`) meldet Home Assistant im Assist-Lauf „nicht verstanden“, obwohl die Automation mit dem Satz-Auslöser gelaufen ist. Das Add-on prüft deshalb auch in diesem Fall die Automation-Abläufe im selben Zeitfenster. Ist dort genau dann eine Automation mit Satz-Auslöser gelaufen, steht der Befehl als **ausgeführt** im Verlauf, mit dem Namen der Automation. Jeder Automation-Ablauf wird nur einem Befehl zugeordnet.

## Prüfliste (ab 2.32.0)

Unter **Training → Prüfliste** stehen alle Aufnahmen ohne verwendbaren Text, auch die, die nicht mehr im Befehlsverlauf sind:

- **Ungeprüft**: Die Erkennung war unklar (kein Abgleich, nicht verstanden …) und es gibt weder Beschriftung noch Regel. Der richtige Text ist unbekannt, deshalb zählen sie nicht fürs Training.
- **⊘ Unbrauchbar**: von dir aussortiert.

Jede Aufnahme lässt sich anhören, dann gibt es drei Möglichkeiten:
- **Beschriften**, wenn ein Befehl gesagt wurde. „ins Feld übernehmen“ setzt den erkannten Text als Ausgangspunkt ein.
- **🔇 Kein Befehl** bei Geräusch, Fernseher oder nur „Alexa“.
- **⊘ Unbrauchbar**, wenn etwas gesagt wurde, die Aufnahme aber nicht taugt.

Mit der Mehrfachauswahl lassen sich viele auf einmal einordnen. In der Aufnahmestatistik werden „unbrauchbar“ und „ohne verwendbaren Text (ungeprüft)“ getrennt gezählt. Beide haben einen Knopf, der direkt zur Prüfliste springt.

## „Kein Befehl“ (ab 2.31.0)

Ab 2.31.1: Feld leeren und **„Nur diese Aufnahme beschriften“** speichert die Aufnahme ebenfalls als „kein Befehl“. Bei Aufnahmen, die als kein Befehl oder unbrauchbar markiert sind, bleibt das Textfeld leer.

Neue Markierung für Aufnahmen, in denen kein Befehl gesprochen wurde (Geräusch, Fernseher, nur „Alexa“): unter Befehle
im Eintrag oder für mehrere auf einmal. Solche Aufnahmen gehen mit leerem Text ins Training – das Modell lernt, dann
nichts auszugeben, statt einen Befehl zu erfinden. Die Hälfte bleibt zum Messen im Test; der Bericht zeigt unter
„Kein Befehl“, wie oft das Modell trotzdem etwas erkennt. Von der Sprachprüfung verworfene Aufnahmen werden automatisch
als „kein Befehl“ übernommen. Training → Trainingsdaten: „unbrauchbare Alltagsaufnahmen als ‚kein Befehl‘ übernehmen“
für den Altbestand (Trainingsaufnahmen bleiben unbrauchbar).

## Trainingsprogramm: fairerer Vergleich und bisheriges Modell (ab 2.37.1)

- Bericht vergleicht drei Modelle auf denselben Testaufnahmen: small, bisheriges eigenes Modell (neuestes in
  `ergebnisse`, oder `--bisher <Ordner>`) und das neue – mit Empfehlung „installieren“ / „behalten“.
- Als richtig zählt ein Satz auch bei Zahlwort/Ziffer („zwei“ = „2“), alter/neuer Rechtschreibung
  („Rolladen“ = „Rollladen“, „ß“ = „ss“), „vorn/vorne“, „Stop/Stopp“, Satzzeichen und Zusammenschreibung.
- „Noch falsch erkannt“ zeigt zusätzlich, was das bisherige Modell gehört hat, und markiert „Beschriftung prüfen?“,
  wenn das neue Modell einen bekannten Trainingssatz erkennt, der beschriftete Text aber keiner ist (z. B. Tippfehler),
  oder wenn alle Modelle übereinstimmend etwas anderes hören.
- Höchstens 8 Trainingsaufnahmen pro Satz (`--pro-satz`, 0 = alle), reihum über Person × Echo ausgewählt;
  schwere Alltagsfälle und „kein Befehl“ bleiben vollständig.
- Daten-Abschnitt nennt die beigemischten allgemeinen FLEURS-Aufnahmen.
- Neue Programmversion in denselben Ordner entpacken, damit `.venv` und `ergebnisse` erhalten bleiben.

## Whisper-Server auf dem PC (ab 2.37.2)

- Trainingsprogramm enthält `start_whisper_server.bat` / `whisper_server.py`: Wyoming-STT-Server auf der Grafikkarte,
  nutzt die vorhandene Python-Umgebung. Modelle: eigenes (neuestes in `ergebnisse`, Port 10300), large-v3-turbo (10301),
  large-v3 (10302), medium (10303), small (10304) oder `--modell <Ordner>` (10305); `--port`, `--geraet cpu`, `--beam`.
- In Home Assistant als Wyoming-Integration einbinden und in STT-Korrektur unter „Weiterleiten an“ wählen.
- Protokoll je Befehl (Audiolänge, Rechenzeit, Text) im Fenster und in `ergebnisse/server_zeiten.csv`.
