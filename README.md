# STT-Korrektur

Ein Home-Assistant-Add-on, das die Spracherkennung deines Sprachassistenten zuverlässiger macht – und dir hilft, ein eigenes, auf deinen Haushalt trainiertes Whisper-Modell zu bauen.

Für Home Assistant ist das Add-on eine ganz normale Spracherkennung (Wyoming): Du trägst es in deinem Sprachassistenten an der Station „Spracherkennung“ ein. In Wirklichkeit legt es sich wie ein **Mantel um die eigentliche Spracherkennung** (z. B. das Whisper-Add-on): Es nimmt den Ton von Home Assistant entgegen, schickt ihn an Whisper weiter, prüft den zurückgekommenen Text, korrigiert ihn bei Bedarf und gibt erst dann den fertigen Befehl an Home Assistant zurück. Danach schaut es im Protokoll von Home Assistant nach, ob der Befehl angenommen wurde – und hält alles fest, was du zum Prüfen und Trainieren brauchst.

![Ablauf eines Befehls durch die Assist-Pipeline und das Add-on](docs/ablauf.svg)

*Beispiel: Du sagst „Alexa, Esstischlicht ein“. Whisper hört „Es dich schlicht ein“. Eine Regel macht daraus „Esstischlicht ein“, die Vereinheitlichung den Standardbefehl „Schalte Esstisch Licht ein“. Home Assistant führt ihn aus – Ausführungsstatus „✓ ausgeführt (mit Regel)“. Eine Fassung für schmale Bildschirme gibt es unter [`docs/ablauf_handy.svg`](docs/ablauf_handy.svg).*

---

## Inhalt

- [Was das Add-on macht](#was-das-add-on-macht)
- [Befehle: Prozessschritte und Status](#befehle-prozessschritte-und-status)
- [Training: ein eigenes Whisper-Modell](#training-ein-eigenes-whisper-modell)
- [Einstellungen im Überblick](#einstellungen-im-überblick)
- [Installation](#installation)
- [Einrichtung in Home Assistant](#einrichtung-in-home-assistant)
- [Datenschutz](#datenschutz)
- [Aufbau des Repositorys und Tests](#aufbau-des-repositorys-und-tests)

---

## Was das Add-on macht

Jeder Sprachbefehl durchläuft im Add-on diese Schritte – jeder nur, wenn er eingeschaltet ist:

| Schritt | Was passiert |
|---|---|
| **① Audio-Aufbereitung** | Bevor der Ton zur Spracherkennung geht, kann das Add-on ihn verbessern: hohe Töne anheben (macht Konsonanten deutlicher), leise Silben lauter machen, den Rest von „Alexa“ am Anfang abschneiden und die Lautstärke angleichen. Gespeichert werden beide Fassungen, damit du vergleichen kannst. |
| **② Spracherkennung** | Der Ton geht an die eigentliche Spracherkennung, die du auswählst (z. B. Whisper mit deinem eigenen Modell). Sie liegt außerhalb des Add-ons. |
| **③ Korrekturliste (Regeln)** | Für Sätze, die die Spracherkennung immer gleich falsch versteht, hinterlegst du eine Regel: „Es dich schlicht ein“ → „Esstischlicht ein“. Eine Regel gilt nur für genau diesen erkannten Satz. Ist keine Regel vorhanden, geht der Satz unverändert weiter. |
| **④ Vereinheitlichung** | Wandelt den Befehl in einen Standardbefehl von Home Assistant (Intents) um: „Esstischlicht ein“ → „Schalte Esstisch Licht ein“. Ein Komfort – Home Assistant versteht so mehr Formulierungen, ohne dass du eigene Sätze anlegen musst. Je Gerätetyp ein- oder ausschaltbar; Geräte mit eigener Automation werden nie umgeschrieben. |
| **⑤ Ergebnis prüfen** | Nach der Ausführung liest das Add-on das Ergebnis genau dieses Pipeline-Laufs aus dem Assist-Protokoll und setzt den Ausführungsstatus. |

Dazu kommt übergangsweise die **Sprachprüfung**: Nur „Alexa“ ohne Befehl oder bloße Stille wird gar nicht erst an die Spracherkennung geschickt, damit kein Befehl erfunden und ausgeführt wird. Sobald dein eigenes Modell gelernt hat, bei Geräuschen nichts zu erkennen, kann sie aus.

---

## Befehle: Prozessschritte und Status

Jeder Befehl zeigt drei Dinge getrennt:

### Prozessschritte – was das Add-on gemacht hat

| Schritt | mögliche Ergebnisse (ausgeschaltet oder nicht erreicht: kein Eintrag) |
|---|---|
| Aufbereitung | Ton aufbereitet |
| STT | Text erkannt · kein Text erkannt · STT-Fehler |
| Regel | Regel angewandt · keine Regel vorhanden |
| Vereinheitlichung | vereinheitlicht · nicht vereinheitlicht (bereits korrekt \| kein Gerät erkannt \| eigene Automation vorhanden \| nicht eindeutig) |

### Ausführungsstatus – was am Ende herauskam (automatisch, ändert sich nie)

| Status | Bedeutung |
|---|---|
| ✓ ausgeführt | Whisper hat richtig gehört, Home Assistant hat den Befehl angenommen. Ob das Gerät dann schaltet, spielt keine Rolle. |
| ✓ ausgeführt (mit Regel) | Whisper hat sich verhört, eine Regel hat es gerettet. |
| ✗ nicht verstanden | Home Assistant hat den Text bekommen, konnte aber nichts damit anfangen – oder das Ergebnis war nicht auffindbar. |
| ✗ nicht verstanden (mit Regel) | Eine Regel wurde angewandt, hat aber nicht geholfen oder sogar geschadet. |
| ∅ kein Text | Whisper lieferte keinen Text, Home Assistant bekam nichts. |
| ✗ STT-Fehler | Whisper war nicht erreichbar oder meldete einen Fehler. |

Die Übersicht zeigt daraus zwei Kennzahlen: den Anteil **ausgeführt** und **davon mit Regel**. Sinkt der zweite Wert nach einem Training, hört dein neues Modell besser.

### Bearbeitungsstatus – was du danach damit gemacht hast

| Status | Wann | Training |
|---|---|---|
| ● zu prüfen | Anfangsstatus bei ✗ und ∅ | – |
| ✎ Text manuell korrigiert | sinnvoller Befehl, falsch erkannt – optional „zusätzlich als Regel anlegen“ | dein Text |
| ∅ Leer (trotzdem trainieren) | Geräusch, Fernseher, nur „Alexa“ | leer – das Modell lernt: hier nichts erkennen |
| ✗ kein gültiger Befehl | richtig gehört, aber so gibt es den Befehl in Home Assistant nicht (z. B. „Stehlicht“ statt „Stehlampe“ – dafür in Home Assistant einen Alias anlegen) | nein |
| ⊘ ignoriert | Schrott: abgeschnitten, durcheinander, unverständlich | nein |

Bearbeiten lässt sich jeder Befehl – auch ein ausgeführter, etwa wenn der Fernseher Alexa geweckt und Whisper daraus einen Befehl gemacht hat. Jede Bearbeitung wird mit Uhrzeit festgehalten, „↺ zurücksetzen“ macht sie rückgängig.

---

## Training: ein eigenes Whisper-Modell

Whisper ist auf allgemeines Deutsch trainiert. Eure Gerätenamen, euren Dialekt und den Klang eurer Echos kennt es nicht – deshalb wird aus „Esstischlicht“ schnell „Es dich schlicht“. Beim Training bringst du Whisper genau das bei: Du liest Sätze vor, das Add-on speichert jede Aufnahme zusammen mit dem richtigen Text, und auf deinem PC entsteht daraus ein eigenes Modell. Das Add-on nimmt dir dabei die Planung ab.

### So läuft es

1. **Wer und wo** – Person, Echo und Aufnahmeweg wählen
2. **Runde zusammenstellen** – das Add-on wählt die Sätze, die für euch noch fehlen (etwa 10 Minuten)
3. **Vorlesen** – Satz für Satz
4. **Prüfen** – Prüfliste, Abgleich mit Home Assistant, Rechtschreibung
5. **Trainingsstand erreicht**
6. **Am PC trainieren** – mit dem Programm unter Training → Trainingsdaten
7. **Neues Modell in Whisper eintragen**

### Drei Wege, Aufnahmen zu sammeln

- **Dauer-Stream** (für Trainingsrunden empfohlen): Das Echo schickt die ganze Zeit Ton an das Add-on, ohne dass du „Alexa“ sagen musst. Du liest den angezeigten Satz vor, machst eine kurze Pause, und das Add-on schneidet die Aufnahme dort ab. Es wird nichts geschaltet. Dafür stellst du am Echo vorübergehend einen eigenen Assistenten „Training“ ein.
- **Alexa-Modus**: Du sagst vor jedem Satz „Alexa“, über deinen gewohnten Assistenten. Solange eine Trainingsrunde läuft, speichert das Add-on die Aufnahme mit dem angezeigten Satz und gibt nichts an Home Assistant weiter. Weil Amazons Aktivierungswort-Erkennung nach zu vielen „Alexa“ aussteigt, legt die Runde regelmäßig eine Verschnaufpause ein.
- **Alltag**: Jeder normale Sprachbefehl wird gespeichert. Ausgeführte Befehle gehen automatisch ins Training (mit dem Text, der an Home Assistant ging). Was nicht verstanden wurde, zählt erst, wenn du es bearbeitet hast.

### Wie die Sätze für eine Runde entstehen

- **Satzvorrat**: Aus allem, was unter Einstellungen → Geräte und Namen ausgewählt ist – Geräte mit Namen und Aliasen, Schaltwörter, Befehlsgruppen, Automationen, Node-RED-Sentence-Nodes, eigene Sätze, Mediennamen und Ankündigungen – bildet das Add-on alle möglichen Trainingssätze und prüft jeden mit den offiziellen Satzregeln von Home Assistant. Was Home Assistant gar nicht verstehen würde, kommt nicht ins Training.
- **Trainingsplan**: Für jedes Gerät, jede Automation und jede Befehlsgruppe gibt es ein Ziel, wie viele Aufnahmen es braucht. Mehr bekommt, was ihr oft benutzt, was oft falsch erkannt wurde, was ähnlich klingt wie etwas anderes und was sehr kurz ist. Das Ziel wird auf die Personen (nach ihrem Anteil an der Nutzung) und auf die Echos verteilt – ein Gerät, das meist im Wohnzimmer geschaltet wird, bekommt dort die meisten Aufnahmen.
- **Nächste Runde**: Zuerst die größten Lücken für die gewählte Person am gewählten Echo, bevorzugt noch nie aufgenommene Sätze, 2 bis 4 Wiederholungen je Satz (mehr bei kurzen Sätzen und bei Wörtern aus der Korrekturliste). Am selben Tag ergibt derselbe Stand dieselbe Runde.
- **Einfluss nehmen**: Häkchen und Namen unter Geräte und Namen, eigene Satzformen bei den Befehlsgruppen, Anteil jeder Person – und in jeder Runde Sätze einfach aus der Liste löschen. Mit der **freien Runde** übst du gezielt bestimmte Befehle: Befehlsgruppen (z. B. Mediensteuerung, Timer, Wecker), Playlists und Radiosender, einzelne Automationen, Gerätearten oder einzelne Geräte zum Ankreuzen.

### Daten sauber halten

- **Prüfliste**: alle Aufnahmen, die noch nicht ins Training gehen – auch ältere, die nicht mehr unter Befehle stehen. Anhören und einordnen, auch mehrere auf einmal.
- **Abgleich mit Home Assistant**: vergleicht alle Trainingstexte mit dem, was es in Home Assistant gibt. Zeigt Texte mit anderer Schreibweise („Couchlicht“ statt „Couch Licht“ → umschreiben) und Texte ohne Entsprechung (z. B. nach dem Entfernen eines Alias → aus dem Training nehmen). Sätze mit Platzhaltern aus Automationen und Node-RED („wie warm ist es [im] {raum}“) werden dabei mit derselben Bibliothek erkannt, die auch Home Assistant verwendet.
- **Rechtschreibprüfung und Suchen und ersetzen**: findet Tippfehler gegen deine bekannten Namen und benennt Wörter in allen Texten und Regeln auf einmal um.

### Vom Aufnehmen zum eigenen Modell

Die Aufnahmen mit feststehendem Text landen samt Textliste (`metadata.csv`) automatisch in Google Drive. Das **Trainingsprogramm für Windows** (NVIDIA-Grafikkarte) holt sie über „Google Drive für Desktop“ ab, trainiert whisper-small (LoRA) mit höchstens 8 Aufnahmen pro Satz, damit oft aufgenommene Befehle nicht überwiegen, und mischt 200 allgemeine deutsche Aufnahmen (Google FLEURS) dazu, damit normales Deutsch nicht verlernt wird. Am Ende misst es auf euren echten Alltagsbefehlen das Original small, euer bisheriges eigenes Modell und das neue – getrennt nach Geräten, Echos und Personen, mit Empfehlung, ob sich das Installieren lohnt. Zahlwörter, alte/neue Rechtschreibung und Satzzeichen zählen dabei nicht als Fehler, und verdächtige Beschriftungen werden als „Beschriftung prüfen?“ markiert. Das fertige Modell (CTranslate2) kopierst du in den Ordner des Whisper-Add-ons (`addon_configs/core_whisper`) und trägst es dort als eigenes Modell ein.

Zum Testen von Geschwindigkeit und größeren Modellen enthält das Trainingsprogramm außerdem einen **Whisper-Server für den PC** (`start_whisper_server.bat`): Er bietet dein eigenes Modell oder large-v3-turbo, large-v3, medium bzw. small auf der Grafikkarte über das Wyoming-Protokoll an. In Home Assistant bindest du ihn als Wyoming-Integration ein und wählst ihn in STT-Korrektur unter „Weiterleiten an“. Rechenzeit und Text jedes Befehls stehen im Fenster und in `ergebnisse/server_zeiten.csv`.

---

## Einstellungen im Überblick

### Sprache
Spracherkennung und Modell (nur zur Auswertung), Audio-Aufbereitung, Sprachprüfung, Vereinheitlichung je Gerätetyp, Korrekturliste mit allen Regeln und ein Testfeld zum Ausprobieren, was Regeln und Vereinheitlichung aus einem Satz machen – ohne etwas zu schalten.

### Speicherung
- **Aufnahme**: Alltagsbefehle als Tondatei speichern (Medien → stt_korrektur). Trainingsrunden werden immer gespeichert. Lokal aufbewahren für eine einstellbare Zeit – gelöscht wird erst, wenn die Aufnahme in Google Drive liegt und nichts mehr offen ist.
- **Aufnahmestatistik**: wie viele Aufnahmen es gibt und wie sie ins Training eingehen.
- **Google Drive**: lädt alle Aufnahmen mit feststehendem Text und die Textliste hoch; ungeprüfte, ignorierte und ungültige bleiben lokal. Die einmalige Einrichtung der Zugangsdaten in Google Cloud ist in der Oberfläche Schritt für Schritt beschrieben. Das Client-Secret wird nach dem Speichern nie wieder angezeigt.
- **Systemzustand**: offene Dateien und Verbindungen des Add-ons, zur Fehlersuche.

### Geräte und Namen
Hier legst du fest, **was das Add-on kennt** (für die Korrektur) und **was trainiert wird** (für die Trainingssätze). Fast alles kommt automatisch aus Home Assistant:

| Bereich | Woher | Was du einstellst |
|---|---|---|
| Begriffe und Home-Assistant-Sätze | für Sprachassistenten freigegebene Geräte, Aliase, Räume, Automationen, eigene Sätze; offizielle Satzregeln (home-assistant-intents) | „Aktualisieren“ nach Änderungen in Home Assistant |
| Geräte und Namen | freigegebene Geräte mit allen Namen | Geräte und einzelne Namen abwählen, die ihr nie sagt |
| Schaltwörter | „ein“, „aus“, „schalte …“, „bitte“ … | Wörter abwählen, die niemand verwendet |
| Befehlsgruppen | Musik steuern und abspielen, Timer, Wecker, Ankündigung, Uhrzeit | Gruppen ein/aus, Satzformen so anpassen, wie ihr sprecht |
| Automatisationen | Satz-Auslöser aktiver Automationen und aktiver Node-RED-Sentence-Nodes | je Automation, ob sie ins Training einfließt |
| Eigene Sätze | Custom Sentences aus `custom_sentences` | ein/aus (standardmäßig aus) |
| Mediennamen | Playlists, Radiosender, Künstler – genau wie in Music Assistant | Namen eintragen, Sätze je Name |
| Ankündigungstexte | Beispieltexte für „Ankündigung …“ | Texte eintragen (ohne Zeitangaben) |

### Training
Reihenfolge mischen, Pause und Schwelle für den Dauer-Stream, Verschnaufpause im Alexa-Modus, Diagnose bei Stream-Problemen und die Personen mit ihrem Anteil an der Nutzung.

---

## Installation

**Lokal (empfohlen, solange es keine Datensicherung gibt):** Den Ordner `stt_korrektur` nach `\\<home-assistant>\addons\` kopieren, dann unter Einstellungen → Add-ons → Add-on-Store → ⋮ → „Nach Updates suchen“ und „STT-Korrektur“ installieren bzw. aktualisieren.

**Aus diesem Repository:** Add-on-Store → ⋮ → **Repositories** → `https://github.com/airfranse2/stt-korrektur` eintragen.

> **Achtung beim Umstieg von der lokalen Installation:** Ein Add-on aus einem Repository ist für Home Assistant ein *anderes* Add-on als das lokal hochgeladene. Einstellungen, Regeln, Verlauf und Trainingsindex liegen im internen Datenordner und werden nicht übernommen. Aufnahmen (Medien) und Exporte (`/share`) bleiben erhalten.

Voraussetzungen: Home Assistant OS oder Supervised, eine Spracherkennung als Add-on (z. B. Whisper), Sprachassistenten mit Assist-Pipeline. Getestet mit Echo-Geräten über hassmic.

---

## Einrichtung in Home Assistant

1. **Wyoming-Integration**: Einstellungen → Geräte & Dienste → Integration hinzufügen → **Wyoming Protocol**, Host: Hostname des Add-ons (bei lokaler Installation `local-stt-korrektur`), Port `10310`.
2. **Sprachassistent**: Einstellungen → Sprachassistenten → deinen Assistenten öffnen → Spracherkennung „STT-Korrektur“ wählen.
3. **Spracherkennung im Add-on**: Unter Einstellungen → Sprache wählen, an welche eigentliche Spracherkennung das Add-on weiterleitet (z. B. faster-whisper).
4. **Für Trainingsrunden im Dauer-Stream** (optional): einen zweiten Assistenten „Training“ anlegen und darin das Streaming-Aktivierungswort „stt_korrektur_training“ hinzufügen. Die genaue Anleitung steht im Add-on unter Einstellungen → Training → Einrichtung in Home Assistant.

---

## Datenschutz

- Alle Aufnahmen, Texte und Einstellungen bleiben in deinem Home Assistant – und, wenn du es einrichtest, in **deinem** Google Drive.
- Das Add-on schickt Ton nur an die Spracherkennung, die du auswählst.
- Dieses Repository enthält keine Aufnahmen und keine persönlichen Daten; die Tests verwenden ein künstlich erzeugtes Signal. Die `.gitignore` hält Tondateien und Datendateien grundsätzlich draußen.

---

## Aufbau des Repositorys und Tests

| Ordner | Inhalt |
|---|---|
| `stt_korrektur/` | das Add-on (config.yaml, Dockerfile, Python-Code, Oberfläche) |
| `stt_korrektur/DOCS.md` | ausführliche Beschreibung aller Funktionen und Änderungen je Version |
| `stt_korrektur/app/windows/` | Trainingsprogramm für Windows (wird vom Add-on unter Training → Trainingsdaten als ZIP angeboten) |
| `docs/` | Ablaufgrafiken |
| `tests/` | Ende-zu-Ende-Test mit einem nachgebauten Home Assistant |

Test lokal ausführen:

```bash
pip install wyoming hassil aiohttp numpy pyyaml
export DATA_DIR=/tmp/t/d MEDIA_DIR=/tmp/t/m EXPORT_DIR=/tmp/t/e HA_CONFIG_DIR=/tmp/t/c \
       HA_URL=http://127.0.0.1:8123 HA_TOKEN=testtoken WYOMING_URI=tcp://127.0.0.1:10310
mkdir -p /tmp/t/{d,m,e,c}
python3 tests/fake_ha2.py &                   # nachgebautes Home Assistant
(cd stt_korrektur/app && python3 main.py &)   # das Add-on
cd tests && python3 e2e3.py
```
