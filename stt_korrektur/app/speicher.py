"""Einstellungen, Korrekturliste, Verlauf und Audio-Ablage."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import time
import uuid
import wave
from datetime import datetime
from pathlib import Path

import yaml

from korrektur import satz_normalisieren

_LOG = logging.getLogger("stt_korrektur.speicher")

STANDARD_EINSTELLUNGEN = {
    "stt_anbieter": "",            # entity_id, leer = automatisch (Whisper bevorzugt)
    "audio_speichern": False,
    "aufbewahrung_tage": 30,
    "schwelle": 0.8,
    "vereinheitlichen": True,
    "vereinheitlichen_typen": ["light", "switch"],
    "audio_aufbereiten": False,
    "hoehen_db": 8.0,
    "aktivierungswort_entfernen": True,
    "kompressor_db": 0.0,
    "lautstaerke_angleichen": True,
    "drive_hochladen": True,
    "intents_modus": "version",     # version = passend zu deinem Home Assistant, github = neuester Stand
    "intents_url": "https://github.com/home-assistant/intents",
    "intents_sprache": "de",
    "saetze_pro_geraet": 20,
    "abgleich_ok": [],              # Trainingstexte ohne Entsprechung in HA, die bewusst so bleiben
    "steuerwoerter_aus": [],        # abgewählte Steuerwörter (Sätze damit kommen nicht ins Training)
    "schaltwort_varianten": False,
    "ergebnis_in_fehlerliste": True,
    "ohne_sprache_verwerfen": True,   # Aufnahmen ohne gesprochene Worte nicht an die Spracherkennung schicken
    "klangvergleich_aktiv": False,
    "stt_modell": "",               # z. B. small-int8 – nur zur Auswertung nach Modell
    "mischen": True,                # Trainingsrunden: Reihenfolge mischen
    "personen": [{"id": "p1", "name": "Hauptperson", "anteil": 100, "kind": False}],
    "upload_warnung_h": 24,         # Warnung, wenn so lange kein Upload nach Google Drive gelang
}
# Grenzen für Zahlenwerte
GRENZEN = {"schwelle": (0.5, 0.98), "hoehen_db": (0.0, 15.0), "kompressor_db": (0.0, 18.0),
           "aufbewahrung_tage": (1, 365), "saetze_pro_geraet": (3, 60), "upload_warnung_h": (1, 720)}

VERLAUF_MAX = 200
KEIN_TEXT = "(kein Text erkannt)"



def _jetzt() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def personen_pruefen(liste) -> list[dict]:
    """Personenliste säubern: Name Pflicht, eindeutige id, Anteil 0–100."""
    ergebnis, ids = [], set()
    for nr, p in enumerate(liste or [], start=1):
        if not isinstance(p, dict):
            continue
        name = " ".join(str(p.get("name", "")).split())[:40]
        if not name:
            continue
        pid = str(p.get("id") or "")
        if not pid or pid in ids:
            pid = f"p{int(time.time() * 1000) % 10**9}{nr}"
        ids.add(pid)
        try:
            anteil = max(0, min(100, int(p.get("anteil", 0))))
        except (TypeError, ValueError):
            anteil = 0
        ergebnis.append({"id": pid, "name": name, "anteil": anteil, "kind": bool(p.get("kind"))})
    return ergebnis


def _schreiben(pfad: Path, daten) -> None:
    tmp = pfad.with_suffix(pfad.suffix + ".tmp")
    tmp.write_text(json.dumps(daten, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(pfad)


def _lesen(pfad: Path, standard):
    try:
        return json.loads(pfad.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return standard
    except Exception as err:
        _LOG.error("Datei %s ist beschädigt (%s) – verwende Standardwerte", pfad, err)
        return standard


class Speicher:
    def __init__(self) -> None:
        self.daten = Path(os.environ.get("DATA_DIR", "/data"))
        self.audio = Path(os.environ.get("MEDIA_DIR", "/media/stt_korrektur"))
        self.export = Path(os.environ.get("EXPORT_DIR", "/share/stt_korrektur"))
        for p in (self.daten, self.audio, self.export):
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError as err:
                _LOG.warning("Ordner %s nicht anlegbar: %s", p, err)

        self.p_einst = self.daten / "einstellungen.json"
        self.p_korr = self.daten / "korrekturen.json"
        self.p_verl = self.daten / "verlauf.json"
        self.p_profil = self.daten / "profil.json"

        self.einstellungen = {**STANDARD_EINSTELLUNGEN, **_lesen(self.p_einst, {})}
        erster_start = not self.p_korr.exists()
        self.korrekturen: list[dict] = _lesen(self.p_korr, [])
        # Reparatur (bis 2.19.x): „Speichern“ in der Fehlerliste las das Auswahlkästchen statt des
        # Textfelds und speicherte „on“ als Änderung → solche Einträge wieder öffnen
        repariert = 0
        for k in self.korrekturen:
            if (k.get("aenderung") or "").strip().lower() == "on":
                k["aenderung"] = ""
                if k.get("status") == "korrigiert":
                    k["status"] = "offen"
                repariert += 1
        if repariert:
            _LOG.warning("%d Fehlerlisten-Einträge mit Änderung „on“ wieder geöffnet (alter Speicherfehler)", repariert)
            _schreiben(self.p_korr, self.korrekturen)
        # ab 2.35: „Zu prüfen“ ergibt sich aus dem Ausführungsstatus der Befehle – offene Einträge
        # der alten Fehlerliste werden nicht mehr gebraucht (Sicherung in korrekturen_offen_bis_2_34.json)
        offen = [k for k in self.korrekturen if k.get("status") == "offen"]
        if offen:
            _schreiben(self.daten / "korrekturen_offen_bis_2_34.json", offen)
            self.korrekturen = [k for k in self.korrekturen if k.get("status") != "offen"]
            _schreiben(self.p_korr, self.korrekturen)
            _LOG.info("%d offene Einträge der alten Fehlerliste entfernt (gesichert)", len(offen))
        self.verlauf: list[dict] = _lesen(self.p_verl, [])
        if any(not v.get("id") for v in self.verlauf):   # ältere Einträge (vor 2.19) bekommen eine Kennung
            for v in self.verlauf:
                v.setdefault("id", uuid.uuid4().hex[:10])
            _schreiben(self.p_verl, self.verlauf)
        if erster_start:
            self._erstimport()

    # ------------------------------------------------------------ Import

    def _erstimport(self) -> None:
        """Übernimmt Fehlerkennungen aus Version 1 (begriffe.yaml), falls vorhanden."""
        paare: list[tuple[str, str]] = []
        alt = Path(os.environ.get("ALT_BEGRIFFE", "/share/whisper_phonetik/begriffe.yaml"))
        if alt.exists():
            try:
                daten = yaml.safe_load(alt.read_text(encoding="utf-8")) or {}
                for ziel, varianten in (daten.get("begriffe") or {}).items():
                    for v in varianten or []:
                        paare.append((str(v), str(ziel)))
                _LOG.info("%d Varianten aus %s übernommen", len(paare), alt)
            except Exception as err:
                _LOG.warning("Alte Begriffsdatei nicht lesbar: %s", err)
        for stt, neu in paare:
            self.korrekturen.append(self._neuer_eintrag(stt, neu, "korrigiert", anzahl=0))
        self.korrekturen_speichern()

    # ------------------------------------------------------ Einstellungen

    def einstellungen_setzen(self, neu: dict) -> dict:
        for k, v in neu.items():
            if k not in STANDARD_EINSTELLUNGEN:
                continue
            standard = STANDARD_EINSTELLUNGEN[k]
            if k == "personen":
                v = personen_pruefen(v)
                if not v:
                    continue
            elif isinstance(standard, list):
                v = [str(x) for x in (v or []) if str(x)]
            elif isinstance(standard, bool):
                v = bool(v)
            elif isinstance(standard, int):
                lo, hi = GRENZEN.get(k, (1, 10**6))
                v = min(hi, max(lo, int(v)))
            elif isinstance(standard, float):
                lo, hi = GRENZEN.get(k, (0.0, 1.0))
                v = min(hi, max(lo, float(v)))
            else:
                v = str(v or "")
            self.einstellungen[k] = v
        _schreiben(self.p_einst, self.einstellungen)
        return self.einstellungen

    # ------------------------------------------------------- Korrekturen

    @staticmethod
    def _neuer_eintrag(stt: str, aenderung: str = "", status: str = "offen",
                       anzahl: int = 1, audio: str = "") -> dict:
        jetzt = _jetzt()
        return {"id": uuid.uuid4().hex[:10], "stt": stt, "aenderung": aenderung,
                "status": status, "anzahl": anzahl, "erstes": jetzt, "letztes": jetzt,
                "audio": audio}

    def _finden(self, stt: str) -> dict | None:
        norm = satz_normalisieren(stt)
        for k in self.korrekturen:
            if satz_normalisieren(k["stt"]) == norm:
                return k
        return None

    def ist_ignoriert(self, stt: str) -> bool:
        k = self._finden(stt or KEIN_TEXT)
        return bool(k and k.get("status") == "ignoriert")

    def fehler_melden(self, stt: str, audio: str = "", audio2: str = "", grund: str = "",
                      zaehlen: bool = True) -> dict:
        """Erfolglosen Befehl in die Korrekturliste eintragen (gleiche Sätze zählen hoch).
        `grund`: was Home Assistant zum Befehl gemeldet hat; `zaehlen=False` ergänzt nur den Grund."""
        stt = stt or KEIN_TEXT
        eintrag = self._finden(stt)
        if eintrag and grund:
            eintrag["grund"] = grund
        if eintrag and not zaehlen:
            self.korrekturen_speichern()
            return eintrag
        if eintrag:
            eintrag["anzahl"] = int(eintrag.get("anzahl", 0)) + 1
            eintrag["letztes"] = _jetzt()
            if audio:
                eintrag["audio"] = audio
                eintrag["audio2"] = audio2
        else:
            eintrag = self._neuer_eintrag(stt, audio=audio)
            eintrag["audio2"] = audio2
            if grund:
                eintrag["grund"] = grund
            self.korrekturen.insert(0, eintrag)
        self.korrekturen_speichern()
        return eintrag

    def korrektur_setzen(self, daten: dict) -> dict:
        stt = (daten.get("stt") or "").strip()
        aenderung = (daten.get("aenderung") or "").strip()
        status = daten.get("status")
        eintrag = None
        if daten.get("id"):
            eintrag = next((k for k in self.korrekturen if k["id"] == daten["id"]), None)
        if eintrag is None and stt:
            eintrag = self._finden(stt)
        if eintrag is None:
            if not stt:
                raise ValueError("Die Spalte STT darf nicht leer sein")
            eintrag = self._neuer_eintrag(stt, anzahl=0, audio=daten.get("audio", ""))
            eintrag["audio2"] = daten.get("audio2", "")
            self.korrekturen.insert(0, eintrag)
        if stt:
            eintrag["stt"] = stt
        eintrag["aenderung"] = aenderung
        if status in ("offen", "korrigiert", "ignoriert"):
            eintrag["status"] = status
        else:
            eintrag["status"] = "korrigiert" if aenderung else (
                "ignoriert" if eintrag.get("status") == "ignoriert" else "offen")
        self.korrekturen_speichern()
        return eintrag

    def korrekturen_mehrfach(self, ids: list[str], aktion: str) -> int:
        """Mehrere Einträge auf einmal löschen, ignorieren oder wieder öffnen."""
        ids = set(ids or [])
        vorher = len(self.korrekturen)
        if aktion == "loeschen":
            self.korrekturen = [k for k in self.korrekturen if k["id"] not in ids]
            anzahl = vorher - len(self.korrekturen)
        else:
            anzahl = 0
            for k in self.korrekturen:
                if k["id"] not in ids:
                    continue
                if aktion == "ignorieren":
                    k["status"] = "ignoriert"
                elif aktion == "offen":
                    k["status"] = "korrigiert" if k.get("aenderung") else "offen"
                else:
                    raise ValueError(f"Unbekannte Aktion: {aktion}")
                anzahl += 1
        self.korrekturen_speichern()
        return anzahl

    def korrektur_loeschen(self, eintrag_id: str) -> None:
        self.korrekturen = [k for k in self.korrekturen if str(k.get("id")) != str(eintrag_id)]
        self.korrekturen_speichern()

    def korrekturen_speichern(self) -> None:
        _schreiben(self.p_korr, self.korrekturen)
        try:
            (self.export / "korrekturen.csv").write_text(self.csv(), encoding="utf-8-sig")
        except OSError as err:
            _LOG.debug("CSV-Export nicht möglich: %s", err)

    def csv(self) -> str:
        puffer = io.StringIO()
        w = csv.writer(puffer, delimiter=";")
        w.writerow(["STT", "Änderung", "Status", "Anzahl", "Zuerst", "Zuletzt", "Audio"])
        for k in self.korrekturen:
            w.writerow([k.get("stt", ""), k.get("aenderung", ""), k.get("status", ""), k.get("anzahl", 0),
                        k.get("erstes", ""), k.get("letztes", ""), k.get("audio", "")])
        return puffer.getvalue()

    # ------------------------------------------------------------ Verlauf

    # -------------------------------------------------------------- Haushaltsprofil

    @property
    def profil(self) -> dict:
        from profil import profil_pruefen
        return profil_pruefen(_lesen(self.p_profil, {}))

    def profil_setzen(self, daten: dict) -> dict:
        from profil import profil_pruefen
        neu = profil_pruefen(daten, _lesen(self.p_profil, {}))
        _schreiben(self.p_profil, neu)
        return neu

    def verlauf_hinzufuegen(self, eintrag: dict) -> str:
        vid = eintrag.get("id") or uuid.uuid4().hex[:10]
        self.verlauf.insert(0, {"zeit": _jetzt(), **eintrag, "id": vid})
        del self.verlauf[VERLAUF_MAX:]
        _schreiben(self.p_verl, self.verlauf)
        return vid

    # -------------------------------------------------------------- Audio

    def audio_speichern(self, pcm: bytes, rate: int, width: int, channels: int,
                        text: str, zusatz: str = "", basis: str = "") -> str:
        kurz = "".join(c for c in (text or "leer")[:30] if c.isalnum() or c in " -_").strip()
        if basis:
            name = basis[:-4] + f"_{zusatz}.wav"
        else:
            name = (f"{datetime.now():%Y%m%d-%H%M%S}_{uuid.uuid4().hex[:4]}_"
                    f"{kurz.replace(' ', '_') or 'leer'}{'_' + zusatz if zusatz else ''}.wav")
        pfad = self.audio / name
        with wave.open(str(pfad), "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(width)
            w.setframerate(rate)
            w.writeframes(pcm)
        return name

    def audio_pfad(self, name: str) -> Path | None:
        if not name or "/" in name or "\\" in name or not name.endswith(".wav"):
            return None
        pfad = self.audio / name
        return pfad if pfad.exists() else None

    def aufraeumen(self, behalten=None) -> int:
        """Löscht Aufnahmen, die älter als die eingestellte Aufbewahrung sind –
        außer `behalten(name)` sagt, dass sie noch gebraucht werden (z. B. noch nicht in Google Drive)."""
        grenze = time.time() - int(self.einstellungen["aufbewahrung_tage"]) * 86400
        geloescht = 0
        for datei in self.audio.glob("*.wav"):
            try:
                if datei.stat().st_mtime >= grenze:
                    continue
                if behalten is not None and behalten(datei.name):
                    continue
                datei.unlink()
                geloescht += 1
            except OSError:
                pass
        if geloescht:
            vorhanden = {p.name for p in self.audio.glob("*.wav")}
            for eintrag in self.korrekturen + self.verlauf:
                for feld in ("audio", "audio2"):
                    if eintrag.get(feld) and eintrag[feld] not in vorhanden:
                        eintrag[feld] = ""
            self.korrekturen_speichern()
            _schreiben(self.p_verl, self.verlauf)
            _LOG.info("%d alte Aufnahmen lokal gelöscht", geloescht)
        return geloescht

    def verlauf_speichern(self) -> None:
        _schreiben(self.p_verl, self.verlauf)

    def verlauf_ergaenzen(self, audio: str = "", vid: str = "", **felder) -> None:
        """Nachträglich Infos (z. B. Echo, Raum, Ergebnis) zu einem Verlaufseintrag hinzufügen."""
        for v in self.verlauf:
            if (vid and v.get("id") == vid) or (audio and not vid and v.get("audio") == audio):
                v.update(felder)
                _schreiben(self.p_verl, self.verlauf)
                return
