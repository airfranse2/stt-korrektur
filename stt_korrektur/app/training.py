"""Aufnahme-Index und Export von Trainingsdaten.

Jede gespeicherte Aufnahme wird in /data/aufnahmen.jsonl verzeichnet – auch dann noch,
wenn die Datei lokal schon gelöscht wurde (z. B. weil sie in Google Drive liegt).

Für das Training zählt, was GESPROCHEN wurde. Quellen dafür, nach Verlässlichkeit:
  bestaetigt  – du hast den Satz in der Fehlerliste/im Verlauf korrigiert
  eindeutig   – die Spracherkennung lieferte unverändert einen bekannten Begriff
  korrigiert  – das Add-on hat den Text automatisch korrigiert (Klang/Korrekturliste)
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import zipfile
from datetime import datetime
from pathlib import Path

from korrektur import satz_normalisieren

_LOG = logging.getLogger("stt_korrektur.training")

QUALITAETEN = ("aufgenommen", "bestaetigt", "eindeutig", "korrigiert", "kein_befehl")


class AufnahmeIndex:
    def __init__(self, datei: Path):
        self.datei = datei
        self.eintraege: list[dict] = []
        if datei.exists():
            for zeile in datei.read_text(encoding="utf-8").splitlines():
                try:
                    self.eintraege.append(json.loads(zeile))
                except json.JSONDecodeError:
                    pass

    def _alles_schreiben(self) -> None:
        tmp = self.datei.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in self.eintraege),
                       encoding="utf-8")
        tmp.replace(self.datei)

    def hinzufuegen(self, eintrag: dict) -> None:
        self.eintraege.append(eintrag)
        with self.datei.open("a", encoding="utf-8") as f:
            f.write(json.dumps(eintrag, ensure_ascii=False) + "\n")

    def entfernen(self, datei: str) -> None:
        self.eintraege = [e for e in self.eintraege if e.get("datei") != datei]
        self._alles_schreiben()

    def aktualisieren_ohne_schreiben(self, datei: str, **felder) -> None:
        for e in self.eintraege:
            if e.get("datei") == datei:
                e.update(felder)

    def aktualisieren(self, datei: str, **felder) -> None:
        for e in self.eintraege:
            if e.get("datei") == datei:
                e.update(felder)
        self._alles_schreiben()


def transkript(eintrag: dict, korrekturen: dict[str, str]) -> tuple[str, str]:
    """Liefert (Text, Qualität) für eine Aufnahme – oder ("", "") wenn nicht verwendbar.

    Ab 2.35 entscheidet bei Alltagsbefehlen das Ergebnis von Home Assistant: angenommen → der Text,
    der an Home Assistant ging (vor der Vereinheitlichung); nicht angenommen → erst nach deiner Bearbeitung."""
    if eintrag.get("unbrauchbar") or eintrag.get("ungueltig"):   # ignoriert / kein gültiger Befehl
        return "", ""
    if eintrag.get("kein_befehl"):            # Geräusch / nur „Alexa“: richtig ist „kein Text“
        return "", "kein_befehl"
    if eintrag.get("beschriftung"):           # von dir korrigiert
        return eintrag["beschriftung"], "bestaetigt"
    if eintrag.get("status") == "training":   # gezielt aufgenommen: Text steht fest
        return eintrag.get("gesprochen", ""), ("aufgenommen" if eintrag.get("gesprochen") else "")
    angenommen = eintrag.get("angenommen")
    if angenommen is None and "angenommen" not in eintrag:
        from status import angenommen_aus
        angenommen = angenommen_aus(eintrag.get("ergebnis"))
    korrektur = korrekturen.get(satz_normalisieren(eintrag.get("stt", "")))
    if angenommen is False:
        # nicht verstanden: zählt erst, wenn du es bearbeitet hast. Vor 2.35 wurde das mit einer
        # nachträglich angelegten Regel erledigt – die gilt weiter (aber nicht, wenn die Regel schon angewandt war)
        if korrektur and eintrag.get("status") != "korrekturliste":
            return korrektur, "bestaetigt"
        return "", ""
    if korrektur:
        return korrektur, "bestaetigt"
    status = eintrag.get("status")
    if angenommen:
        text = eintrag.get("gesprochen") or eintrag.get("stt", "")
        return (text, "eindeutig") if text and status != "leer" else ("", "")
    # Ergebnis unbekannt (ältere Einträge): wie bis 2.34
    if status == "eindeutig" and eintrag.get("stt"):
        return eintrag["stt"], "eindeutig"
    if status in ("korrigiert", "korrekturliste") and eintrag.get("gesprochen"):
        return eintrag["gesprochen"], "korrigiert"
    return "", ""


def verwendbar(eintrag: dict, korrekturen: dict[str, str]) -> bool:
    """Fürs Training/den Test brauchbar: Text steht fest – oder es ist bewusst „kein Befehl“."""
    text, q = transkript(eintrag, korrekturen)
    return bool(text) or q == "kein_befehl"


def korrekturen_als_dict(korrekturen: list[dict]) -> dict[str, str]:
    return {satz_normalisieren(k["stt"]): k["aenderung"].strip()
            for k in korrekturen
            if k.get("aenderung") and k.get("status") != "ignoriert"}


def metadaten(index: AufnahmeIndex, korrekturen: list[dict], qualitaeten: set[str],
              nur_vorhanden: Path | None = None, auch_ohne_text: bool = False,
              einordnen=None) -> list[dict]:
    """Zeilen für metadata.csv (Format für Whisper-Fine-Tuning / Hugging Face 'audiofolder')."""
    kd = korrekturen_als_dict(korrekturen)
    zeilen = []
    for e in index.eintraege:
        if not e.get("datei"):
            continue   # Eintrag ohne Aufnahme
        text, q = transkript(e, kd)
        if not text and q != "kein_befehl" and auch_ohne_text:
            q = "ohne_text"
        elif (not text and q != "kein_befehl") or q not in qualitaeten:
            continue
        if nur_vorhanden is not None and not (nur_vorhanden / e["datei"]).exists():
            continue
        zeilen.append({"file_name": f"audio/{e['datei']}", "transcription": text, "qualitaet": q,
                       "einsatz": e.get("einsatz") or ("training" if e.get("status") == "training" else "test"),
                       "person": e.get("person_name", ""), "echo": e.get("echo_name", ""),
                       "raum": e.get("raum", ""), "modus": e.get("modus", ""),
                       "ergebnis": e.get("ergebnis", ""),
                       "einheit": einordnen(text) if einordnen else "",
                       "modell": e.get("modell", ""),
                       "stt": e.get("stt", ""), "anbieter": e.get("anbieter", ""), "zeit": e.get("zeit", "")})
    return zeilen


def statistik(index: AufnahmeIndex, korrekturen: list[dict], audio_ordner: Path) -> dict:
    kd = korrekturen_als_dict(korrekturen)
    st = {"gesamt": len(index.eintraege), "lokal": 0, "in_drive": 0, "ausstehend": 0,
          "aufgenommen": 0, "bestaetigt": 0, "eindeutig": 0, "korrigiert": 0, "kein_befehl": 0, "ohne_text": 0}
    for e in index.eintraege:
        lokal = (audio_ordner / e["datei"]).exists()
        st["lokal"] += lokal
        _t, q = transkript(e, kd)
        if e.get("drive_id"):
            st["in_drive"] += 1
        elif lokal and (_t or q == "kein_befehl"):   # nur verwendbare Aufnahmen gehen nach Drive
            st["ausstehend"] += 1
        if e.get("ungueltig"):
            st["ungueltig"] = st.get("ungueltig", 0) + 1
        elif e.get("unbrauchbar"):
            st["unbrauchbar"] = st.get("unbrauchbar", 0) + 1
        elif not q:
            st["ohne_text"] += 1
        else:
            st[q] += 1
        if e.get("unbrauchbar") and e.get("status") != "training":
            st["unbrauchbar_alltag"] = st.get("unbrauchbar_alltag", 0) + 1
    return st


def csv_text(zeilen: list[dict]) -> str:
    puffer = io.StringIO()
    w = csv.DictWriter(puffer, fieldnames=["file_name", "transcription", "qualitaet", "einsatz", "person",
                                           "echo", "raum", "modus", "ergebnis", "einheit", "modell",
                                           "stt", "anbieter", "zeit"], extrasaction="ignore")
    w.writeheader()
    w.writerows(zeilen)
    return puffer.getvalue()


def zip_erstellen(ziel: Path, zeilen: list[dict], audio_ordner: Path) -> int:
    """Schreibt audio/*.wav + metadata.csv in eine ZIP-Datei. Liefert die Anzahl Aufnahmen."""
    with zipfile.ZipFile(ziel, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for zeile in zeilen:
            quelle = audio_ordner / zeile["file_name"].split("/", 1)[1]
            z.write(quelle, zeile["file_name"])
        z.writestr("metadata.csv", csv_text(zeilen))
        z.writestr("LIESMICH.txt",
                   "Trainingsdaten aus STT-Korrektur\n"
                   f"Erstellt: {datetime.now():%Y-%m-%d %H:%M}\n\n"
                   "metadata.csv: file_name, transcription (gesprochener Text), qualitaet\n"
                   "  aufgenommen = Trainingsaufnahme (Satz war vorgegeben),\n"
                   "  bestaetigt = von dir korrigiert, eindeutig = Erkennung passte unverändert,\n"
                   "  korrigiert = vom Add-on automatisch korrigiert,\n"
                   "  kein_befehl = Geräusch oder nur „Alexa“ (Text leer = richtig ist „nichts“)\n"
                   "einsatz: training = Trainingsaufnahme (Person bekannt), test = Alltagsbefehl (nur zum Testen)\n"
                   "person, echo, raum: wer an welchem Echo in welchem Raum gesprochen hat; modus: stream/alexa\n"
                   "Format passt zu Hugging Face 'audiofolder' (load_dataset('audiofolder', data_dir=...)).\n")
    return len(zeilen)
