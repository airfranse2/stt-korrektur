"""Trainingsaufnahmen über den Dauer-Stream eines Satelliten.

Das Add-on meldet sich bei Home Assistant zusätzlich als Aktivierungswort-Erkennung
(„STT-Korrektur Training“). Ist ein Echo auf „Aktivierungswort in Home Assistant“ und einen
Assistenten mit diesem Streaming-Aktivierungswort gestellt, schickt er sein Mikrofon
dauerhaft hierher. Das Add-on löst nie aus – es schneidet den Stream an Sprechpausen und
beschriftet jedes Stück mit dem Satz, der gerade in der Oberfläche angezeigt wird.
"""
from __future__ import annotations

import collections
import json
import logging
import math
import random
import re
import io
import time
import wave
import zipfile
from pathlib import Path
from typing import Callable

import numpy as np

_LOG = logging.getLogger("stt_korrektur.aufnahme")

FRAME_S = 0.02            # Analyse in 20-ms-Schritten
VORLAUF_S = 0.30          # so viel vor dem Sprechbeginn mitnehmen
NACHLAUF_S = 0.30         # so viel Stille am Ende behalten
MIN_SPRACHE_S = 0.35      # kürzer = Geräusch (Klick, Husten)
MAX_LAENGE_S = 8.0        # länger = verworfen (Gespräch, Fernseher …)
START_FRAMES = 3          # 60 ms über der Schwelle = Sprechbeginn
STREAM_TIMEOUT_S = 3.0    # so lange ohne Audio = Stream weg
EINLERNEN_FRAMES = 50     # 1 s Audio, bevor Sprache erkannt wird
NEUSTART_S = 2.0          # Lücke im Stream → Schnitt neu beginnen
ABFALL_DB = 18.0          # so weit unter dem Sprechpegel gilt als Pause
ABSTAND_SPRACHE_DB = 6.0  # Spitze muss so weit über der Startschwelle liegen, sonst Hintergrund
STANDARD = {"person": "", "echo": "", "block_anzahl": 20, "block_pause_min": 5.0, "modus": "stream", "pause_s": 0.8, "schwelle_db": 12.0, "wiederholungen": 10, "mischen": True}


def filter_begriffe(text: str) -> list[str]:
    return [t.strip().lower() for t in (text or "").replace(";", ",").split(",") if t.strip()]


def passt(satz: str, begriffe: list[str]) -> bool:
    """Kein Filter = alles; sonst muss einer der Begriffe im Satz vorkommen (Groß/klein egal)."""
    return not begriffe or any(b in satz.lower() for b in begriffe)


def _dbfs(frame: np.ndarray) -> float:
    if not len(frame):
        return -100.0
    rms = math.sqrt(float(np.mean(frame.astype(np.float64) ** 2)))
    return 20 * math.log10(rms / 32768) if rms > 0 else -100.0


class Segmentierer:
    """Zerlegt einen 16-bit-Mono-Stream an Sprechpausen in einzelne Äußerungen."""

    def __init__(self, rate: int, melden: Callable[[bytes, float, str], None],
                 pause_s: float, schwelle_db: float) -> None:
        self.rate = rate
        self.melden = melden            # (pcm, sprechdauer, grund) – grund "" = gültig
        self.pause_s = pause_s
        self.schwelle_db = schwelle_db
        self.frame_n = int(rate * FRAME_S)
        self.rest = b""
        self.vorlauf: collections.deque[bytes] = collections.deque(maxlen=int(VORLAUF_S / FRAME_S))
        self.ruhe_db: collections.deque[float] = collections.deque(maxlen=int(5 / FRAME_S))
        self.rauschen = -70.0
        self.pegel = -100.0
        self.spricht = False
        self.ueber = 0
        self.still = 0
        self.frames: list[bytes] = []
        self.sprech_frames = 0
        self.spitze = -100.0
        self.glatt: collections.deque[bytes] = collections.deque(maxlen=5)
        self.zuletzt = time.monotonic()

    def zustand(self) -> str:
        return "spricht" if self.spricht else "still"

    def audio(self, pcm: bytes) -> None:
        self.zuletzt = time.monotonic()
        daten = self.rest + pcm
        groesse = self.frame_n * 2
        n = len(daten) // groesse
        for i in range(n):
            self._frame(daten[i * groesse:(i + 1) * groesse])
        self.rest = daten[n * groesse:]

    def _frame(self, roh: bytes) -> None:
        db = _dbfs(np.frombuffer(roh, dtype=np.int16))
        # Grundrauschen: leisestes Fünftel der letzten 5 s – läuft immer mit, damit sich der Wert
        # an wechselnde Umgebung anpasst. Digitale Stille (Stream-Anfang) zählt nicht.
        if db > -90:
            self.ruhe_db.append(db)
        if len(self.ruhe_db) >= 25:
            self.rauschen = float(np.percentile(self.ruhe_db, 20))
        # Entscheidungen auf geglättetem Pegel (100 ms) – Hintergrundgeräusche flackern sonst durch
        self.glatt.append(roh)
        pegel = _dbfs(np.frombuffer(b"".join(self.glatt), dtype=np.int16))
        self.pegel = pegel
        if len(self.ruhe_db) < EINLERNEN_FRAMES:   # erst Grundrauschen kennenlernen
            return
        start = max(self.rauschen + self.schwelle_db, -65.0)

        if not self.spricht:
            self.vorlauf.append(roh)
            self.ueber = self.ueber + 1 if pegel > start else 0
            if self.ueber >= START_FRAMES:
                self.spricht = True
                self.frames = list(self.vorlauf)
                self.vorlauf.clear()
                self.sprech_frames = self.ueber
                self.still = 0
                self.spitze = pegel
            return

        self.frames.append(roh)
        self.spitze = max(self.spitze, pegel)
        # Ende: deutlich unter dem eigenen Sprechpegel ODER nahe am Grundrauschen –
        # so wird die Pause auch bei laufendem Fernseher/Hintergrund erkannt
        ende = max(self.rauschen + self.schwelle_db * 0.6, self.spitze - ABFALL_DB, -68.0)
        if pegel > ende:
            self.sprech_frames += 1 + self.still   # kurze Pausen im Satz zählen mit
            self.still = 0
        else:
            self.still += 1
        if self.still * FRAME_S >= self.pause_s:
            behalten = len(self.frames) - self.still + int(NACHLAUF_S / FRAME_S)
            grund = "" if self.spitze >= start + ABSTAND_SPRACHE_DB else "zu leise (Hintergrund?)"
            self._abschliessen(self.frames[:max(1, behalten)], grund)
        elif len(self.frames) * FRAME_S > MAX_LAENGE_S:
            self._abschliessen(self.frames, "zu lang (über 8 s)")

    def _abschliessen(self, frames: list[bytes], grund: str = "") -> None:
        sprache = self.sprech_frames * FRAME_S
        self.spricht, self.ueber, self.still, self.frames, self.sprech_frames = False, 0, 0, [], 0
        if not grund and sprache < MIN_SPRACHE_S:
            grund = "zu kurz (Geräusch)"
        try:
            self.melden(b"".join(frames), sprache, grund)
        except Exception:   # noqa: BLE001 – ein Fehler beim Speichern darf den Stream nicht beenden
            _LOG.exception("Trainingsaufnahme konnte nicht verarbeitet werden")


class Aufnahmesitzung:
    """Warteschlange der zu sprechenden Sätze + Zuordnung der geschnittenen Aufnahmen."""

    def __init__(self, datei: Path, speichern: Callable[[bytes, int, str], str],
                 loeschen: Callable[[str], None]) -> None:
        self.datei = datei
        self._speichern = speichern     # (pcm, rate, satz) → Dateiname
        self._loeschen = loeschen       # (Dateiname)
        self.einstellungen = dict(STANDARD)
        self.saetze_text = ""
        self.aktiv = False
        self.pausiert = False
        self.warteschlange: list[str] = []
        self.gesamt = 0
        self.letzte: list[dict] = []    # neueste zuerst
        self.meldung = ""
        self.seg: Segmentierer | None = None
        self.quelle: int | None = None          # Verbindung, deren Audio verwendet wird
        self.verbindungen: dict[int, float] = {}  # Kennung → letztes Audio
        self.zaehler = {"neu": 0, "chunks": 0, "bytes": 0, "seit": time.monotonic()}
        self.block_zaehler = 0                  # Alexa-Modus: Aufnahmen seit der letzten Zwangspause
        self.zwangspause_bis = 0.0              # time.time(), bis wann der Echo verschnaufen soll
        self.diag: dict | None = None           # laufende Diagnose-Aufnahme
        self.diag_zip: bytes = b""
        self._laden()

    # ------------------------------------------------------------ Speichern
    def _laden(self) -> None:
        try:
            d = json.loads(self.datei.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.einstellungen.update(d.get("einstellungen", {}))
        self.saetze_text = d.get("saetze_text", "")
        self.aktiv = bool(d.get("aktiv"))
        self.pausiert = True if self.aktiv else False   # nach Neustart erst bewusst fortsetzen
        self.warteschlange = d.get("warteschlange", [])
        self.gesamt = int(d.get("gesamt", 0))
        self.letzte = d.get("letzte", [])

    def _sichern(self) -> None:
        tmp = self.datei.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "einstellungen": self.einstellungen, "saetze_text": self.saetze_text, "aktiv": self.aktiv,
            "warteschlange": self.warteschlange, "gesamt": self.gesamt, "letzte": self.letzte[:30],
        }, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.datei)

    # ------------------------------------------------------------ Steuerung
    def starten(self, saetze_text: str, wiederholungen: int, mischen: bool,
                pause_s: float | None = None, schwelle_db: float | None = None,
                modus: str = "stream", filter_text: str = "", person: str = "", echo: str = "") -> None:
        saetze = []
        for zeile in saetze_text.splitlines():
            z = " ".join(zeile.split())
            if z and z not in saetze:
                saetze.append(z)
        if not saetze:
            raise ValueError("Bitte mindestens einen Satz eintragen")
        begriffe = filter_begriffe(filter_text)
        self.einstellungen["filter"] = filter_text.strip()
        saetze = [z for z in saetze if passt(z, begriffe)]
        if not saetze:
            raise ValueError(f"Kein Satz enthält „{filter_text.strip()}“")
        # Wiederholungen: feste Zahl oder je Satz (automatisch, siehe profil.wiederholungen_fuer)
        if isinstance(wiederholungen, dict):
            je_satz = {z: max(1, min(10, int(wiederholungen.get(z, 2)))) for z in saetze}
        else:
            n = max(1, min(500, int(wiederholungen)))
            je_satz = {z: n for z in saetze}
        self.saetze_text = "\n".join(saetze)
        self.einstellungen["wiederholungen"] = max(je_satz.values())
        self.einstellungen["mischen"] = bool(mischen)
        self.einstellungen["modus"] = "alexa" if modus == "alexa" else "stream"
        if not person or not echo:
            raise ValueError("Bitte auswählen, wer spricht und an welchem Echo")
        self.einstellungen["person"], self.einstellungen["echo"] = person, echo
        self.einstellen(pause_s, schwelle_db)
        if mischen:
            # Runden: jeder Satz einmal pro Runde, Reihenfolge je Runde zufällig,
            # nie zweimal derselbe Satz direkt hintereinander
            liste: list[str] = []
            for r in range(max(je_satz.values())):
                runde = [z for z in saetze if je_satz[z] > r]
                random.shuffle(runde)
                if liste and len(runde) > 1 and runde[0] == liste[-1]:
                    runde[0], runde[-1] = runde[-1], runde[0]
                liste += runde
        else:
            liste = [s for s in saetze for _ in range(je_satz[s])]
        self.warteschlange = liste
        self.gesamt = len(liste)
        self.letzte = []
        self.aktiv, self.pausiert = True, False
        self.meldung = ""
        self._sichern()

    def einstellen(self, pause_s: float | None, schwelle_db: float | None, modus: str | None = None,
                   block_anzahl: int | None = None, block_pause_min: float | None = None,
                   person: str | None = None, echo: str | None = None) -> None:
        if person:
            self.einstellungen["person"] = person
        if echo:
            self.einstellungen["echo"] = echo
        if block_anzahl is not None:
            self.einstellungen["block_anzahl"] = max(1, min(200, int(block_anzahl)))
        if block_pause_min is not None:
            self.einstellungen["block_pause_min"] = max(0.0, min(60.0, float(block_pause_min)))
        if modus in ("alexa", "stream"):
            self.einstellungen["modus"] = modus
        if pause_s is not None:
            self.einstellungen["pause_s"] = min(3.0, max(0.3, float(pause_s)))
        if schwelle_db is not None:
            self.einstellungen["schwelle_db"] = min(30.0, max(4.0, float(schwelle_db)))
        if self.seg:
            self.seg.pause_s = self.einstellungen["pause_s"]
            self.seg.schwelle_db = self.einstellungen["schwelle_db"]
        self._sichern()

    def aktion(self, was: str, datei: str = "") -> None:
        if was == "pause":
            self.pausiert = True
        elif was == "weiter":
            self.pausiert = False
        elif was == "zwangspause_ende":
            self.zwangspause_bis = 0.0
            self.block_zaehler = 0
        elif was == "ueberspringen" and self.warteschlange:
            self.warteschlange.append(self.warteschlange.pop(0))
        elif was == "filtern":
            begriffe = filter_begriffe(datei)
            neu = [z for z in self.warteschlange if passt(z, begriffe)]
            if not neu:
                raise ValueError(f"Kein offener Satz enthält „{datei.strip()}“")
            self.gesamt -= len(self.warteschlange) - len(neu)
            self.warteschlange = neu
            self.einstellungen["filter"] = datei.strip()
            self.meldung = f"Filter „{datei.strip()}“: noch {len(neu)} Sätze"
        elif was == "beenden":
            self.aktiv, self.pausiert, self.warteschlange = False, False, []
            self.meldung = ""
        elif was == "verwerfen":
            eintrag = next((e for e in self.letzte if e["datei"] == datei), None) if datei else \
                (self.letzte[0] if self.letzte else None)
            if eintrag:
                self.letzte.remove(eintrag)
                self._loeschen(eintrag["datei"])
                if self.aktiv:   # Satz kommt als nächster wieder dran
                    self.warteschlange.insert(0, eintrag["satz"])
                self.meldung = f"„{eintrag['satz']}“ verworfen – bitte noch einmal sagen"
        else:
            raise ValueError(f"Unbekannte Aktion: {was}")
        self._sichern()

    # ------------------------------------------------------------ Audio
    def stream_beginnt(self, kennung: int, rate: int) -> None:
        # Home Assistant baut die Verbindung immer wieder neu auf und lässt dabei alte Läufe offen.
        # Alle offenen Läufe holen sich ihre Audio-Blöcke aus derselben Warteschlange – der Stream
        # ist also über mehrere Verbindungen verteilt (jeder Block kommt nur einmal an).
        # Deshalb: alle Verbindungen in Ankunftsreihenfolge zu einem Stream zusammensetzen.
        if (self.seg is None or self.seg.rate != rate
                or time.monotonic() - self.seg.zuletzt > NEUSTART_S):
            self.seg = Segmentierer(
                rate, lambda pcm, dauer, grund: self._aeusserung(pcm, rate, dauer, grund),
                self.einstellungen["pause_s"], self.einstellungen["schwelle_db"])
        self.quelle = kennung
        self.verbindungen[kennung] = time.monotonic()
        self.zaehler["neu"] += 1
        self._diag_ereignis(kennung, "start", rate=rate)
        if len(self.verbindungen) == 1 and self.zaehler["neu"] == 1:
            _LOG.info("Audio-Stream für Trainingsaufnahmen verbunden")

    def stream_endet(self, kennung: int, wie: str = "") -> None:
        self._diag_ereignis(kennung, "ende", wie=wie)
        self.verbindungen.pop(kennung, None)
        if kennung == self.quelle:
            self.quelle = None

    def audio(self, kennung: int, pcm: bytes, zeitstempel: int | None = None) -> None:
        jetzt = time.monotonic()
        if self.diag is not None:
            self._diag_audio(kennung, pcm, zeitstempel)
        self.verbindungen[kennung] = jetzt
        z = self.zaehler
        z["chunks"] += 1
        z["bytes"] += len(pcm)
        if jetzt - z["seit"] >= 30:
            _LOG.info("Trainingsstream (30 s): %d neue Verbindungen, %d Audio-Blöcke, %.1f s Audio, "
                      "%d Verbindungen offen", z["neu"], z["chunks"], z["bytes"] / 2 / (self.seg.rate if self.seg else 16000),
                      len(self.verbindungen))
            self.zaehler = {"neu": 0, "chunks": 0, "bytes": 0, "seit": jetzt}
        if self.seg:
            self.seg.audio(pcm)

    # ------------------------------------------------------------ Diagnose
    def diagnose_starten(self, sekunden: float = 20.0) -> None:
        self.diag = {"start": time.monotonic(), "bis": time.monotonic() + sekunden,
                     "verbindungen": {}, "audio_alle": bytearray(), "audio_quelle": bytearray(),
                     "rate": self.seg.rate if self.seg else 16000, "ereignisse": []}
        self.diag_zip = b""
        _LOG.info("Diagnose-Aufnahme gestartet (%.0f s)", sekunden)

    def _diag_v(self, kennung: int) -> dict:
        return self.diag["verbindungen"].setdefault(kennung, {"nr": len(self.diag["verbindungen"]) + 1})

    def _diag_ereignis(self, kennung: int, art: str, **mehr) -> None:
        d = self.diag
        if d is None:
            return
        t = round(time.monotonic() - d["start"], 3)
        v = self._diag_v(kennung)
        v.setdefault(art, t)
        if mehr.get("wie"):
            v["wie"] = mehr["wie"]
        d["ereignisse"].append({"t": t, "verbindung": v["nr"], "art": art, **{k: x for k, x in mehr.items() if x}})
        self._diag_pruefen()

    def _diag_audio(self, kennung: int, pcm: bytes, zeitstempel: int | None) -> None:
        d = self.diag
        t = round(time.monotonic() - d["start"], 3)
        v = self._diag_v(kennung)
        v["bloecke"] = v.get("bloecke", 0) + 1
        v["bytes"] = v.get("bytes", 0) + len(pcm)
        v.setdefault("erstes_audio", t)
        v["letztes_audio"] = t
        if zeitstempel is not None:
            v.setdefault("zeitstempel_erster", zeitstempel)
            v["zeitstempel_letzter"] = zeitstempel
        if len(d["ereignisse"]) < 3000:
            d["ereignisse"].append({"t": t, "verbindung": v["nr"], "art": "audio", "bytes": len(pcm),
                                    "zeitstempel": zeitstempel,
                                    "pegel_db": round(_dbfs(np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype=np.int16)), 1)})
        d["audio_alle"] += pcm
        d["audio_quelle"] += pcm
        self._diag_pruefen()

    def _diag_pruefen(self) -> None:
        d = self.diag
        if d is None or time.monotonic() < d["bis"]:
            return
        self.diag = None

        def wav(daten: bytes) -> bytes:
            b = io.BytesIO()
            with wave.open(b, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(d["rate"])
                w.writeframes(bytes(daten))
            return b.getvalue()
        puffer = io.BytesIO()
        with zipfile.ZipFile(puffer, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("verbindungen.json", json.dumps(list(d["verbindungen"].values()), indent=1))
            z.writestr("ereignisse.json", json.dumps(d["ereignisse"], indent=0))
            z.writestr("audio_alle_verbindungen.wav", wav(d["audio_alle"]))
            z.writestr("audio_verwendet.wav", wav(d["audio_quelle"]))
            z.writestr("zustand.json", json.dumps({k: v for k, v in self.status().items() if k != "letzte"},
                                                  indent=1, ensure_ascii=False))
        self.diag_zip = puffer.getvalue()
        _LOG.info("Diagnose-Aufnahme fertig: %d Verbindungen, %.1f s Audio", len(d["verbindungen"]),
                  len(d["audio_alle"]) / 2 / d["rate"])

    def aktive_streams(self) -> list[int]:
        jetzt = time.monotonic()
        for k, t in list(self.verbindungen.items()):
            if jetzt - t > 30:
                del self.verbindungen[k]
        return [k for k, t in self.verbindungen.items() if jetzt - t < STREAM_TIMEOUT_S]

    @property
    def alexa_modus(self) -> bool:
        """Läuft gerade eine Runde, deren Aufnahmen über den normalen Sprachbefehl kommen?"""
        return self.aktiv and not self.pausiert and bool(self.warteschlange) \
            and self.einstellungen.get("modus") == "alexa" and time.time() >= self.zwangspause_bis

    def alexa_aufnahme(self, pcm: bytes, rate: int) -> str:
        """Ganzer Sprachbefehl (nach „Alexa“) = eine Trainingsaufnahme. Liefert den Satz."""
        if not self.alexa_modus:
            return ""
        if len(pcm) / 2 / rate < 0.4:
            self.meldung = "Nicht verwendet: zu kurz"
            return ""
        satz = self.warteschlange[0]
        self._ablegen(pcm, rate)
        return satz

    def _aeusserung(self, pcm: bytes, rate: int, dauer: float, grund: str) -> None:
        if not self.aktiv or self.pausiert or not self.warteschlange \
                or self.einstellungen.get("modus") == "alexa":
            return
        if grund:
            self.meldung = f"Nicht verwendet: {grund}"
            return
        self._ablegen(pcm, rate)

    def schreibweisen_anwenden(self, karte: dict[str, str]) -> int:
        """Offene Sätze und Anzeige der letzten Aufnahmen auf eine Schreibweise bringen."""
        geaendert = 0
        for liste in (self.warteschlange,):
            for i, satz in enumerate(liste):
                neu = satz_vereinheitlichen(satz, karte)
                if neu != satz:
                    liste[i] = neu
                    geaendert += 1
        for e in self.letzte:
            e["satz"] = satz_vereinheitlichen(e["satz"], karte)
        neu_text = "\n".join(dict.fromkeys(satz_vereinheitlichen(z, karte) for z in self.saetze_text.splitlines()))
        if geaendert or neu_text != self.saetze_text:
            self.saetze_text = neu_text
            self._sichern()
        return geaendert

    def _ablegen(self, pcm: bytes, rate: int) -> None:
        satz = self.warteschlange.pop(0)
        if self.einstellungen.get("modus") == "alexa":
            # Amazons Aktivierungswort-Erkennung (Pryon) steigt bei zu vielen „Alexa“ in kurzer Zeit aus
            self.block_zaehler += 1
            if self.block_zaehler >= int(self.einstellungen.get("block_anzahl", 20)):
                self.block_zaehler = 0
                self.zwangspause_bis = time.time() + float(self.einstellungen.get("block_pause_min", 5)) * 60
                _LOG.info("Alexa-Modus: Zwangspause %.0f min nach %d Aufnahmen",
                          float(self.einstellungen.get("block_pause_min", 5)), int(self.einstellungen.get("block_anzahl", 20)))
        datei = self._speichern(pcm, rate, satz)
        self.letzte.insert(0, {"datei": datei, "satz": satz, "dauer": round(len(pcm) / 2 / rate, 2),
                               "zeit": time.strftime("%H:%M:%S")})
        del self.letzte[30:]
        self.meldung = ""
        if not self.warteschlange:
            self.aktiv = False
            self.meldung = f"Fertig – {self.gesamt} Aufnahmen"
            _LOG.info("Trainingsrunde fertig: %d Aufnahmen", self.gesamt)
        self._sichern()

    # ------------------------------------------------------------ Anzeige
    def status(self) -> dict:
        self._diag_pruefen()
        aktiv = self.aktive_streams()
        s = self.seg if aktiv else None
        return {
            "aktiv": self.aktiv, "pausiert": self.pausiert,
            "zwangspause_s": max(0, round(self.zwangspause_bis - time.time())),
            "block_zaehler": self.block_zaehler,
            "aktuell": self.warteschlange[0] if self.warteschlange else "",
            "naechster": self.warteschlange[1] if len(self.warteschlange) > 1 else "",
            "rest": len(self.warteschlange), "gesamt": self.gesamt,
            "fertig": self.gesamt - len(self.warteschlange) if self.gesamt else 0,
            "letzte": self.letzte[:10], "meldung": self.meldung,
            "streams": 1 if aktiv else 0, "verbindungen": len(aktiv),
            "pegel_db": round(s.pegel, 1) if s else None,
            "rauschen_db": round(s.rauschen, 1) if s else None,
            "schwelle_abs": round(max(s.rauschen + s.schwelle_db, -65.0), 1) if s else None,
            "zustand": s.zustand() if s else "kein_stream",
            "einstellungen": self.einstellungen, "saetze_text": self.saetze_text,
            "diagnose": ("laeuft" if self.diag is not None else "fertig" if self.diag_zip else ""),
            "diagnose_rest": round(self.diag["bis"] - time.monotonic()) if self.diag is not None else 0,
        }


ECHTE_AKTIONEN = {"ein", "an", "einschalten", "anschalten", "aus", "ab", "ausschalten", "abschalten",
                  "hoch", "runter", "rauf", "herunter", "öffnen", "schließen", "auf", "zu", "stopp", "stop",
                  "heller", "dunkler", "dimmen"}
from satzbau import artikel, erlaubt, geraete_saetze  # noqa: E402


STANDARD_AKTIONEN = ["ein", "aus", "einschalten", "ausschalten"]


def slot_werte(name: str, aktionen: list[str], parameter: list[str]) -> list[str]:
    """Was für {name} eingesetzt wird – bei unbekannten Platzhaltern nichts (dann kein Satz)."""
    n = name.lower()
    if n.endswith("#zahl") or any(x in n for x in ("prozent", "helligkeit", "wert", "zahl", "stufe", "position")):
        return ["50", "30", "100"]
    if any(x in n for x in ("aktion", "action", "befehl", "zustand", "schalt", "state")):
        return aktionen or STANDARD_AKTIONEN
    if parameter:
        return parameter[:8]
    return []   # z. B. {raum}, {zeit} – lieber keinen Satz als einen falschen


# ---------------------------------------------------------------- natürliche Sätze aus Vorlagen

GENUS_ZUSATZ = [("timer", "der"), ("wecker", "der"), ("alarm", "der"), ("erinnerung", "die"),
                ("liste", "die"), ("musik", "die"), ("temperatur", "die"), ("uhr", "die")]
BEGLEITER = {   # Begleiter → mögliche Geschlechter (m/f/n) im Singular
    "der": {"m", "f"}, "den": {"m"}, "dem": {"m", "n"}, "die": {"f"}, "das": {"n"},
    "ein": {"m", "n"}, "einen": {"m"}, "einem": {"m", "n"}, "eine": {"f"}, "einer": {"f"},
    "mein": {"m", "n"}, "meinen": {"m"}, "meinem": {"m", "n"}, "meine": {"f"}, "meiner": {"f"},
    "kein": {"m", "n"}, "keinen": {"m"}, "keine": {"f"},
}
MEHRZAHL_BEGLEITER = {"die", "meine", "keine"}
PLURAL_VERBEN = {"sind", "laufen", "gehen", "haben", "stehen", "leuchten"}
SINGULAR_VERBEN = {"ist", "läuft", "geht", "hat", "steht", "leuchtet"}


def _genus(wort: str) -> str:
    w = wort.lower()
    for endung, art in GENUS_ZUSATZ:
        if w.endswith(endung):
            return {"der": "m", "die": "f", "das": "n"}[art]
    art = artikel(wort)
    return {"der": "m", "die": "f", "das": "n"}.get(art, "")


def natuerlich(satz: str) -> bool:
    """Grobe Grammatikprüfung für ausgeschriebene Vorlagen:
    kein Wort doppelt („Bitte stell bitte …“), Begleiter passt zum Hauptwort („die Timer“ nur in der
    Mehrzahl), Einzahl/Mehrzahl von Verb und Begleiter passen zusammen („wie laufen der Timer“)."""
    woerter = satz.split()
    klein = [w.lower() for w in woerter]
    lange = [w for w in klein if len(w) >= 3 and not w.isdigit()]
    if len(lange) != len(set(lange)):
        return False
    mehrzahl = any(w in PLURAL_VERBEN for w in klein)
    einzahl = any(w in SINGULAR_VERBEN for w in klein)
    for i, w in enumerate(klein):
        if w not in BEGLEITER:
            continue
        nomen = next((x for x in woerter[i + 1:i + 3] if x[:1].isupper()), "")
        g = _genus(nomen) if nomen else ""
        if mehrzahl and w not in MEHRZAHL_BEGLEITER and w not in ("den", "dem"):
            return False   # „wie laufen der Timer“
        if not g:
            continue
        if g not in BEGLEITER[w]:
            if w in MEHRZAHL_BEGLEITER and mehrzahl and not einzahl:
                continue   # „wie laufen die Timer“ – Mehrzahl, passt
            return False   # „die Timer läuft“, „meine Timer“, „den ein Rollladen“
    return True


def _aehnlich(a: str, b: str) -> bool:
    """Schreibvarianten wie Rollladen/Rolladen (höchstens ein Buchstabe Unterschied, lange Wörter)."""
    a, b = a.strip().lower(), b.strip().lower()
    if a == b or min(len(a), len(b)) < 6 or abs(len(a) - len(b)) > 1:
        return a == b
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    kurz, lang = (a, b) if len(a) < len(b) else (b, a)
    return any(lang[:i] + lang[i + 1:] == kurz for i in range(len(lang)))


def vorlage_ausfalten(vorlage: str, platzhalter: list[str], grenze: int = 40,
                      parameter: list[str] | None = None) -> list[str]:
    """Macht aus einer Satzvorlage natürliche konkrete Sätze.
    Statt alle Kombinationen zu bilden (→ „Bitte stell bitte den …“), wird von einer Grundform aus
    jeweils nur EINE Stelle verändert: eine andere Alternative, ein optionales Wort dazu, ein anderer
    Wert. Schreibvarianten (Rollladen/Rolladen) zählen als eine. Danach Grammatikprüfung."""
    if "<" in vorlage:
        return []
    # Platzhalter vor „%“/„Prozent“ sind Zahlen
    vorlage = re.sub(r"\{([^}:]+)(:[^}]*)?\}(?=\s*[\[(]*\s*(%|prozent))", r"{\1#zahl}", vorlage, flags=re.IGNORECASE)

    def teile(text: str, pos: int, ende: str) -> tuple[list[list], int]:
        alternativen, aktuell, puffer = [], [], ""
        while pos < len(text):
            c = text[pos]
            if c in "([":
                if puffer:
                    aktuell.append(puffer)
                    puffer = ""
                innen, pos = teile(text, pos + 1, ")" if c == "(" else "]")
                aktuell.append(("opt" if c == "[" else "alt", innen))
                continue
            if c == "{":
                schluss = text.find("}", pos)
                if puffer:
                    aktuell.append(puffer)
                    puffer = ""
                aktuell.append(("slot", text[pos + 1:schluss]))
                pos = schluss + 1
                continue
            if c == ende:
                break
            if c == "|":
                aktuell.append(puffer)
                puffer = ""
                alternativen.append(aktuell)
                aktuell = []
            else:
                puffer += c
            pos += 1
        aktuell.append(puffer)
        alternativen.append(aktuell)
        return alternativen, pos + 1

    def ausfalten(alternativen: list[list]) -> list[tuple[str, int]]:
        """Liste (Text, Abweichungen von der Grundform)."""
        ergebnis: list[tuple[str, int]] = []
        gesehen: list[str] = []
        for nr, alt in enumerate(alternativen):
            # reine Schreibvarianten einer früheren Alternative überspringen
            if all(isinstance(t, str) for t in alt) and any(_aehnlich("".join(alt), g) for g in gesehen):
                continue
            if all(isinstance(t, str) for t in alt):
                gesehen.append("".join(alt))
            saetze = [("", 1 if nr else 0)]
            for teil in alt:
                if isinstance(teil, str):
                    varianten = [(teil, 0)]
                elif teil[0] == "slot":
                    werte = slot_werte(teil[1], platzhalter, parameter or [])
                    if not werte:
                        return []
                    varianten = [(f" {p} ", 1 if i else 0) for i, p in enumerate(werte)]
                elif teil[0] == "opt":
                    varianten = [("", 0)] + [(t, a + 1) for t, a in ausfalten(teil[1])]
                else:
                    varianten = ausfalten(teil[1])
                if not varianten:
                    return []
                saetze = [(a + b, x + y) for a, x in saetze for b, y in varianten if x + y <= 2][:2000]
            ergebnis += saetze
        return ergebnis

    try:
        baum, _ = teile(vorlage, 0, "")
    except (ValueError, IndexError):
        return []
    kandidaten = sorted(ausfalten(baum), key=lambda k: k[1])
    saetze: list[str] = []
    for satz, abw in kandidaten:   # Grundform und Einzeländerungen zuerst, dann Zweierkombinationen
        satz = " ".join(satz.split()).strip(" .,!?")
        satz = re.sub(r"(\d)\s*%", r"\1 Prozent", satz)   # gesprochen wird „Prozent“
        w = satz.lower().split()
        if len(w) > 1 and (w[0].endswith("schalte") or w[0] == "mach") and w[-1].endswith("schalten"):
            continue   # „schalte/mach … einschalten“ sagt niemand
        if satz and satz not in saetze and natuerlich(satz):
            saetze.append(satz)
    return saetze[:grenze]


def vorschlaege(begriff_entitaeten: dict[str, set[str]],
                vorlagen: list[tuple] | None = None,
                eigene: set[str] | None = None, herkunft: dict[str, str] | None = None,
                anzahl: int = 20, pruefer=None, bereiche: list[str] | None = None,
                eigene_muster: list[str] | None = None, aus: list[str] | None = None,
                farb_lichter: set[str] | None = None) -> list[str]:
    """Trainingssätze:
    – Sätze aus den Sentence-Triggern aktiver Automationen und aus Custom Sentences (ausgeschrieben)
    – Geräte ohne eigene Automation: natürliche Satzmuster + deine eigenen Formulierungen,
      jeweils bis zu `anzahl` pro Gerät, geprüft gegen die Home-Assistant-Intents."""
    saetze: list[str] = []
    for eintrag in vorlagen or []:
        vorlage, aktionen = eintrag[0], eintrag[1]
        parameter = sorted(eintrag[2], key=str.lower) if len(eintrag) > 2 else []
        quelle = eintrag[3] if len(eintrag) > 3 else "Automation"
        # nur echte Schaltwörter einsetzen – keine Krücken wie „dann“ für „an“
        echte = sorted((a for a in aktionen if a.lower() in ECHTE_AKTIONEN), key=str.lower)
        for satz in vorlage_ausfalten(vorlage, echte, parameter=parameter):
            if satz not in saetze and erlaubt(satz, aus):
                saetze.append(satz)
                if herkunft is not None:
                    herkunft.setdefault(satz, quelle)
    eigene_klein = {e.lower() for e in eigene or set()}
    alles = " | ".join(saetze).lower()
    geraete = {name: eids for name, eids in begriff_entitaeten.items()
               if not (name.lower() in eigene_klein and name.lower() in alles)}   # sonst: Sätze aus der Automation
    saetze += [s for s in geraete_saetze(geraete, anzahl, pruefer, bereiche or [], eigene_muster, herkunft, aus,
                                             farb_lichter)
               if s not in saetze]
    return schreibweisen_vereinheitlichen(saetze)


def _trenner(satz: str) -> int:
    return sum(1 for c in satz if c in " -")


def schreibweisen_vereinheitlichen(saetze: list[str]) -> list[str]:
    """„Küchen Insel Licht ein“ und „Kücheninsellicht ein“ klingen gleich – fürs Training zählt nur
    eine Schreibweise, sonst lernt das Modell für denselben Klang zwei verschiedene Texte.
    Behalten wird die zusammengeschriebene Form (wenigste Leerzeichen/Bindestriche)."""
    beste: dict[str, str] = {}
    reihenfolge: list[str] = []
    for satz in saetze:
        schluessel = "".join(c for c in satz.lower() if c.isalnum())
        if schluessel not in beste:
            beste[schluessel] = satz
            reihenfolge.append(schluessel)
        elif _trenner(satz) < _trenner(beste[schluessel]):
            beste[schluessel] = satz
    return [beste[k] for k in reihenfolge]


def schreibweisen_karte(namen) -> dict[str, str]:
    """Begriffe, die sich nur durch Leerzeichen/Bindestriche/Groß-klein unterscheiden →
    zusammengeschriebene Form. Liefert {variante (klein): bevorzugte Schreibweise}."""
    gruppen: dict[str, list[str]] = {}
    for n in namen:
        n = " ".join(str(n).split())
        if n:
            gruppen.setdefault("".join(c for c in n.lower() if c.isalnum()), []).append(n)
    karte: dict[str, str] = {}
    for varianten in gruppen.values():
        if len({v.lower() for v in varianten}) < 2:
            continue
        beste = min(varianten, key=lambda v: (_trenner(v), varianten.index(v)))
        for v in varianten:
            if v != beste:
                karte[v.lower()] = beste
    return karte


def satz_vereinheitlichen(satz: str, karte: dict[str, str]) -> str:
    """Ersetzt Schreibvarianten im Satz durch die bevorzugte Form (längste Varianten zuerst)."""
    import re
    for variante in sorted(karte, key=len, reverse=True):
        satz = re.sub(r"(?<![\wäöüß])" + re.escape(variante).replace(r"\ ", r"\s+") + r"(?![\wäöüß])",
                      karte[variante], satz, flags=re.IGNORECASE)
    return satz
