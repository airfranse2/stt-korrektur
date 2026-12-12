# STT-Korrektur

Home-Assistant-Add-on, das sich als Spracherkennung (Wyoming) in den Sprachassistenten einträgt und die eigentliche Spracherkennung (z. B. Whisper) wie ein Mantel umgibt:

- **Regeln** für immer gleich falsch erkannte Sätze („Es dich schlicht ein“ → „Esstischlicht ein“)
- **Vereinheitlichung** in die Standardbefehle von Home Assistant („Esstischlicht ein“ → „Schalte Esstisch Licht ein“)
- **Ausführungs- und Bearbeitungsstatus** für jeden Befehl, mit Prüfliste für nicht verstandene Befehle
- **Trainingsaufnahmen** über den Echo (Dauer-Stream oder Alexa-Modus) mit automatisch zusammengestellten Runden
- **Google Drive** als Ablage für Aufnahmen und Texte
- **Trainingsprogramm für Windows** (NVIDIA): trainiert whisper-small mit den eigenen Aufnahmen und vergleicht vorher/nachher

Die ausführliche Beschreibung steht in [`stt_korrektur/DOCS.md`](stt_korrektur/DOCS.md).

## Installation in Home Assistant

Einstellungen → Add-ons → Add-on-Store → ⋮ → **Repositories** → Adresse dieses Repositories eintragen → „STT-Korrektur“ installieren.

> **Achtung beim Umstieg von der lokalen Installation:** Ein Add-on aus einem Repository ist für Home Assistant ein *anderes* Add-on als das lokal hochgeladene. Einstellungen, Regeln, Verlauf und Trainingsindex liegen im internen Datenordner des Add-ons und werden nicht automatisch übernommen. Aufnahmen (Medien) und Exporte (`/share`) bleiben erhalten. Vor dem Umstieg daher eine Datensicherung einplanen.

## Aufbau

| Ordner | Inhalt |
|---|---|
| `stt_korrektur/` | das Add-on (config.yaml, Dockerfile, Python-Code, Oberfläche) |
| `stt_korrektur/app/windows/` | Trainingsprogramm für Windows (wird vom Add-on unter Training → Trainingsdaten als ZIP angeboten) |
| `tests/` | Ende-zu-Ende-Test mit einem nachgebauten Home Assistant |

## Tests

```bash
pip install wyoming hassil aiohttp numpy pyyaml
export DATA_DIR=/tmp/t/d MEDIA_DIR=/tmp/t/m EXPORT_DIR=/tmp/t/e HA_CONFIG_DIR=/tmp/t/c \
       HA_URL=http://127.0.0.1:8123 HA_TOKEN=testtoken WYOMING_URI=tcp://127.0.0.1:10310
mkdir -p /tmp/t/{d,m,e,c}
python3 tests/fake_ha2.py &                   # nachgebautes Home Assistant
(cd stt_korrektur/app && python3 main.py &)   # das Add-on
cd tests && python3 e2e3.py
```
