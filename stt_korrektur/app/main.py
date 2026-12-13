"""STT-Korrektur: Wyoming-Spracherkennung mit Abgleich gegen Home Assistant.

Ablauf pro Sprachbefehl:
  Audio von HA → gewählte Spracherkennung in HA → Text
  → 1. Korrekturliste (ganzer Satz)
  → 2. bekannter Begriff vorhanden (eindeutig)
  → 3. Klangvergleich (Kölner Phonetik)
  → 4. kein Abgleich: Eintrag in die Fehlerliste, optional Audio speichern
  → korrigierter Text zurück an HA
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import signal
import time
from functools import partial
from pathlib import Path

from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info, WakeModel, WakeProgram
from wyoming.wake import Detect, NotDetected
from wyoming.server import AsyncEventHandler, AsyncServer

from ha import BASIS_AKTIONEN, EIGENER_NAME, HomeAssistant
from audio import aufbereiten
from gdrive import GoogleDrive
from training import AufnahmeIndex, QUALITAETEN, csv_text, korrekturen_als_dict, metadaten, transkript, verwendbar
from trainingsaufnahme import Aufnahmesitzung, satz_vereinheitlichen, schreibweisen_karte, vorschlaege
from satzbau import IntentsQuelle, geraet_art, muster_aus_saetzen
from korrektur import ALLE_DOMAIN_AKTIONEN, Abgleich, _normalisieren
from speicher import KEIN_TEXT, Speicher

_LOG = logging.getLogger("stt_korrektur")

from version import VERSION
from status import vereinheitlichung_aus
SPRACHEN = ["de", "de-DE", "de-AT", "de-CH"]
AKTUALISIEREN_MINUTEN = 10


class Dienst:
    def __init__(self) -> None:
        self.ha = HomeAssistant()
        self.verbindungen: dict[int, "WyomingHandler"] = {}   # offene Wyoming-Verbindungen
        self.traces_vergeben: collections.deque = collections.deque(maxlen=200)
        self.wake_audio: collections.deque = collections.deque(maxlen=20000)   # (Zeit, Sekunden Audio) Dauer-Stream
        self.speicher = Speicher()
        self.begriffe: dict[str, list[str]] = {}
        self.begriffe_stand = ""
        self.begriffe_fehler = ""
        self.anbieter_cache: list[dict] = []
        self.config_pfad = Path(os.environ.get("HA_CONFIG_DIR", "/homeassistant"))
        self.abgleich = Abgleich([], self.speicher.korrekturen,
                                 self.speicher.einstellungen["schwelle"], list(BASIS_AKTIONEN))
        self.index = AufnahmeIndex(self.speicher.daten / "aufnahmen.jsonl")
        self.drive = GoogleDrive(self.speicher.daten)
        self.metadata_veraendert = True
        self.upload_anstossen = asyncio.Event()
        self.upload_sperre = asyncio.Lock()   # nie zwei Uploads gleichzeitig (sonst doppelte Dateien)
        self.doppelte_geprueft = False
        self.sitzung = Aufnahmesitzung(self.speicher.daten / "training_sitzung.json",
                                       self.trainingsaufnahme_speichern, self.aufnahme_loeschen)
        self.intents = IntentsQuelle(self.speicher.daten / "intents")
        self.satelliten: list[dict] = []
        self._zugeordnete_laeufe: set[str] = set()
        self.drive_letzter_erfolg = time.time()
        self.intents_fehler = ""
        self.intents_sperre = asyncio.Lock()

    # ------------------------------------------------------------ Home-Assistant-Intents (Satzprüfung)

    async def intents_aktualisieren(self, erzwingen: bool = False) -> dict:
        """Lädt die Intents neu, wenn nötig: noch nie geladen, älter als 7 Tage,
        andere Einstellungen oder (Modus „version“) ein Home-Assistant-Update."""
        import aiohttp
        e = self.speicher.einstellungen
        async with self.intents_sperre:
            ha_version = ""
            try:
                ha_version = (await self.ha._get("config")).get("version", "")
            except Exception as err:   # noqa: BLE001
                _LOG.debug("Home-Assistant-Version nicht abrufbar: %s", err)
            m = self.intents.meta
            noetig = (erzwingen or not self.intents.geladen
                      or time.time() - m.get("zeit", 0) > 7 * 86400
                      or m.get("modus") != e["intents_modus"] or m.get("sprache") != e["intents_sprache"]
                      or (e["intents_modus"] == "github" and m.get("url") != e["intents_url"])
                      or (e["intents_modus"] == "version" and ha_version and m.get("ha_version") != ha_version))
            if not noetig:
                return self.intents.status()
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
                    await self.intents.aktualisieren(s, e["intents_modus"], e["intents_url"],
                                                     e["intents_sprache"], ha_version)
                self.intents_fehler = ""
            except Exception as err:   # noqa: BLE001 – mit dem alten Stand weiterarbeiten
                self.intents_fehler = str(err)[:300]
                _LOG.warning("Home-Assistant-Intents nicht geladen: %s", err)
            return self.intents.status()

    async def trainingssaetze(self, anzahl: int, aus: list[str] | None = None) -> tuple[list[str], dict[str, str]]:
        """Alle Trainingssätze (Automationen + Geräte), Prüfung läuft im Hintergrund-Thread."""
        if not self.intents.geladen:
            await self.intents_aktualisieren()
        ha = self.ha
        # deine eigenen Formulierungen: erfolgreiche Befehle aus Verlauf und Aufnahmen
        namen_art = {n: geraet_art({x.split(".", 1)[0] for x in eids})
                     for n, eids in (ha.begriff_entitaeten or {}).items()}
        namen_art = {n: a for n, a in namen_art.items() if a}
        gesprochen = [v.get("text", "") for v in self.speicher.verlauf
                      if v.get("status") in ("eindeutig", "korrigiert") and v.get("text")]
        kd = korrekturen_als_dict(self.speicher.korrekturen)
        gesprochen += [t for e in self.index.eintraege if e.get("status") != "training"
                       for t, _q in [transkript(e, kd)] if t]
        eigene_muster = muster_aus_saetzen(list(dict.fromkeys(gesprochen)), namen_art)
        bereiche = sorted(b for b in (ha.herkunft or {}) if any("Bereich" in q for q in ha.herkunft[b]))
        herkunft: dict[str, str] = {}
        # Haushaltsprofil: nur ausgewählte Geräte, Namen und Automationen; dazu die Befehlsgruppen
        from profil import alle_gruppen_saetze, quelle_aktiv
        from satzbau import erlaubt
        profil = self.speicher.profil
        geraete_aus = set(profil["geraete_aus"])
        namen_aus = {n.lower() for n in profil["namen_aus"]}
        begriffe = {n: set(e) - geraete_aus for n, e in (ha.begriff_entitaeten or {}).items()
                    if n.lower() not in namen_aus}
        begriffe = {n: e for n, e in begriffe.items() if e}
        vorlagen = [v for v in ha.satz_vorlagen if quelle_aktiv(profil, v[3] if len(v) > 3 else "")]

        def rechnen():
            saetze = vorschlaege(begriffe, vorlagen, ha.eigene_saetze, herkunft,
                                 anzahl, self.intents.pruefer(), bereiche, eigene_muster, aus,
                                 getattr(ha, "farb_lichter", set()))
            for satz, quelle in alle_gruppen_saetze(profil, anzahl):
                if satz not in saetze and erlaubt(satz, aus):
                    saetze.append(satz)
                    herkunft.setdefault(satz, quelle)
            return saetze
        saetze = await asyncio.get_running_loop().run_in_executor(None, rechnen)
        return saetze, herkunft

    def beschriften(self, audio: str, text: str = "", unbrauchbar: bool = False,
                    ausgefuehrt: bool = False, vid: str = "", kein_befehl: bool = False) -> None:
        """Alte Schnittstelle (bis 2.34) → Bearbeitung."""
        aktion = "ignoriert" if unbrauchbar else "leer" if kein_befehl else "korrigiert"
        if aktion == "korrigiert" and not " ".join((text or "").split()):
            aktion = "leer"
        self.bearbeiten(audio, vid, aktion, text)

    def bearbeiten(self, audio: str, vid: str, aktion: str, text: str = "", regel: bool = False) -> dict:
        """Bearbeitungsstatus setzen: korrigiert (+ optional Regel) · leer · ungueltig · ignoriert · zuruecksetzen.
        Gilt für den Verlaufseintrag und – falls vorhanden – die Aufnahme im Trainingsindex."""
        text = " ".join((text or "").split())
        if aktion not in ("korrigiert", "leer", "ungueltig", "ignoriert", "zuruecksetzen"):
            raise ValueError("Unbekannte Bearbeitung")
        if aktion == "korrigiert" and not text:
            raise ValueError("Bitte den richtigen Text eintragen")
        v_eintrag = next((v for v in self.speicher.verlauf
                          if (vid and v.get("id") == vid) or (audio and not vid and v.get("audio") == audio)), None)
        if v_eintrag and not audio:
            audio = v_eintrag.get("audio", "")
        hat_audio = bool(audio) and any(e.get("datei") == audio for e in self.index.eintraege)
        if not hat_audio and audio and self.speicher.audio_pfad(audio):
            # Aufnahme liegt noch da, fehlt aber im Trainingsindex (z. B. ältere Einträge) → wieder aufnehmen
            v = v_eintrag or {}
            self.index.hinzufuegen({
                "datei": audio, "audio2": v.get("audio2", ""), "zeit": v.get("zeit", time.strftime("%Y-%m-%d %H:%M:%S")),
                "stt": v.get("original", ""), "gesprochen": v.get("gesprochen") or v.get("text", ""),
                "status": v.get("status", ""), "anbieter": v.get("anbieter", ""), "rate": 16000,
                "quelle": "alltag", "einsatz": "test", "modell": v.get("modell", "")})
            hat_audio = True
        if not hat_audio and v_eintrag is None:
            raise ValueError("Befehl nicht gefunden")
        felder = {"beschriftung": text if aktion == "korrigiert" else "", "unbrauchbar": aktion == "ignoriert",
                  "kein_befehl": aktion == "leer", "ungueltig": aktion == "ungueltig"}
        verlauf_felder = {**felder, "bearb_regel": bool(regel and aktion == "korrigiert")}
        if regel and aktion == "korrigiert":
            stt = (v_eintrag or {}).get("original") or next(
                (e.get("stt", "") for e in self.index.eintraege if e.get("datei") == audio), "")
            if stt and stt != KEIN_TEXT:
                self.speicher.korrektur_setzen({"stt": stt, "aenderung": text, "status": "korrigiert"})
                self.abgleich_neu()
        if v_eintrag is not None:
            hist = list(v_eintrag.get("bearb_verlauf") or [])
            hist.append({"zeit": time.strftime("%Y-%m-%d %H:%M:%S"), "aktion": aktion, "text": text,
                         "regel": verlauf_felder["bearb_regel"]})
            verlauf_felder["bearb_verlauf"] = hist[-10:]
        if hat_audio:
            self.index.aktualisieren(audio, **felder)
        if v_eintrag is not None:
            v_eintrag.update(verlauf_felder)
            self.speicher.verlauf_speichern()
        self.metadata_veraendert = True
        self.upload_anstossen.set()
        return {"ok": True}

    def pruefliste(self, art: str = "alle", n: int = 50) -> dict:
        """Aufnahmen ohne verwendbaren Text zum Anhören und Einordnen: als unbrauchbar markierte und
        ungeprüfte (Erkennung unklar, keine Beschriftung, keine Regel) – neueste zuerst, auch ältere als der Verlauf."""
        kd = korrekturen_als_dict(self.speicher.korrekturen)
        vl = {v.get("audio"): v for v in self.speicher.verlauf if v.get("audio")}
        anzahl, liste = {"unbrauchbar": 0, "ohne_text": 0}, []
        for e in reversed(self.index.eintraege):
            if not e.get("datei"):
                continue
            text, q = transkript(e, kd)
            if text or q or e.get("ungueltig"):
                continue
            gruppe = "unbrauchbar" if e.get("unbrauchbar") else "ohne_text"
            anzahl[gruppe] += 1
            if art not in ("alle", gruppe) or len(liste) >= n:
                continue
            v = vl.get(e["datei"], {})
            liste.append({
                "audio": e["datei"], "zeit": e.get("zeit", ""), "gruppe": gruppe,
                "training": e.get("status") == "training", "stt": e.get("stt", ""),
                "vorschlag": "" if e.get("unbrauchbar") else (e.get("gesprochen") or e.get("stt", "")),
                "status": e.get("status", ""), "ha_grund": v.get("ha_grund", ""), "echo": e.get("echo_name", ""),
                "lokal": self.speicher.audio_pfad(e["datei"]) is not None})
        return {"anzahl": anzahl, "eintraege": liste}

    def unbrauchbar_zu_kein_befehl(self) -> int:
        """Alle als unbrauchbar markierten Alltagsaufnahmen (meist Geräusch / nur „Alexa“) als „kein Befehl“
        übernehmen – Trainingsaufnahmen bleiben unbrauchbar (dort war ein Satz vorgegeben)."""
        n = 0
        for e in self.index.eintraege:
            if e.get("unbrauchbar") and e.get("status") != "training":
                e["unbrauchbar"], e["kein_befehl"], e["beschriftung"] = False, True, ""
                self.speicher.verlauf_ergaenzen(e["datei"], unbrauchbar=False, kein_befehl=True, beschriftung="")
                n += 1
        if n:
            self.index._alles_schreiben()
            self.metadata_veraendert = True
            self.upload_anstossen.set()
        return n

    def befehle_loeschen(self, ids: list[str]) -> int:
        """Befehle ganz entfernen: Verlaufseintrag, Aufnahme(n) lokal, Eintrag im Index, Kopie in Drive (Papierkorb),
        offener Prüf-Eintrag mit genau dieser Aufnahme."""
        ids = set(ids or [])
        weg = [v for v in self.speicher.verlauf if v.get("id") in ids]
        for v in weg:
            for feld in ("audio", "audio2"):
                name = v.get(feld)
                if not name:
                    continue
                for e in [e for e in self.index.eintraege if e.get("datei") == name]:
                    if e.get("drive_id"):
                        asyncio.get_running_loop().create_task(self._drive_papierkorb(e["drive_id"]))
                    self.index.entfernen(name)
                pfad = self.speicher.audio_pfad(name)
                if pfad:
                    try:
                        pfad.unlink()
                    except OSError:
                        pass
            if v.get("audio"):
                self.speicher.korrekturen = [k for k in self.speicher.korrekturen
                                             if not (k.get("status") == "offen" and k.get("audio") == v["audio"])]
        if weg:
            self.speicher.verlauf = [v for v in self.speicher.verlauf if v.get("id") not in ids]
            self.speicher.verlauf_speichern()
            self.speicher.korrekturen_speichern()
            self.metadata_veraendert = True
        return len(weg)

    def rechtschreibung(self):
        """Prüfer mit dem eigenen Wortschatz (ohne deine Beschriftungen – sonst würde ein Tippfehler zum Begriff)."""
        from profil import alle_gruppen_saetze
        from rechtschreibung import Rechtschreibung
        from satzbau import STEUERWOERTER
        woerter = [b for liste in (self.begriffe or {}).values() for b in liste]
        p = self.speicher.profil
        woerter += p.get("playlisten", []) + p.get("radiosender", []) + p.get("kuenstler", [])
        saetze = [s for s, _h in alle_gruppen_saetze(p, 60)] + [w for w, _m in STEUERWOERTER]
        return Rechtschreibung(woerter, saetze)

    def rechtschreibung_alle(self) -> list[dict]:
        """Alle Beschriftungen, Regeln und Trainingstexte prüfen – gleiche Texte zusammengefasst."""
        pruefer = self.rechtschreibung()
        texte: dict[str, dict] = {}

        def zaehlen(text: str, quelle: str):
            if text:
                texte.setdefault(text, {}).setdefault(quelle, 0)
                texte[text][quelle] += 1
        for e in self.index.eintraege:
            if e.get("unbrauchbar"):
                continue
            if e.get("status") == "training":
                zaehlen(e.get("beschriftung") or e.get("gesprochen", ""), "Trainingsaufnahmen")
            elif e.get("beschriftung"):
                zaehlen(e["beschriftung"], "Beschriftungen")
        for k in self.speicher.korrekturen:
            if k.get("status") == "korrigiert" and k.get("aenderung"):
                zaehlen(k["aenderung"], "Regeln")
        funde = []
        for text, quellen in texte.items():
            neu, aenderungen = pruefer.pruefen(text)
            if aenderungen:
                funde.append({"text": text, "vorschlag": neu, "aenderungen": aenderungen, "quellen": quellen,
                              "anzahl": sum(quellen.values())})
        return sorted(funde, key=lambda f: -f["anzahl"])

    def rechtschreibung_anwenden(self, alt: str, neu: str) -> int:
        """Text überall ersetzen, wo er genau so steht: Beschriftungen, Trainingstexte, Regeln."""
        neu = " ".join((neu or "").split())
        if not alt or not neu or alt == neu:
            return 0
        n = 0
        for e in self.index.eintraege:
            if e.get("beschriftung") == alt:
                e["beschriftung"] = neu
                n += 1
            elif e.get("status") == "training" and not e.get("beschriftung") and e.get("gesprochen") == alt:
                e["gesprochen"] = neu
                n += 1
        if n:
            self.index._alles_schreiben()
        for v in self.speicher.verlauf:
            if v.get("beschriftung") == alt:
                v["beschriftung"] = neu
        self.speicher.verlauf_speichern()
        geaendert = False
        for k in self.speicher.korrekturen:
            if k.get("aenderung") == alt and k.get("status") == "korrigiert":
                k["aenderung"] = neu
                n += 1
                geaendert = True
        if geaendert:
            self.speicher.korrekturen_speichern()
            self.abgleich_neu()
        self.metadata_veraendert = True
        return n

    def ersetzen(self, alt: str, neu: str, nur_zaehlen: bool = False) -> dict:
        """Wort/Wortgruppe in allen Texten ersetzen (ganze Wörter, Groß/klein egal): Beschriftungen,
        Trainingstexte, Regeln. Mit nur_zaehlen=True nur zählen und Beispiele liefern."""
        import re
        alt = " ".join((alt or "").split())
        neu = " ".join((neu or "").split())
        if not alt:
            return {"anzahl": 0, "geaendert": 0, "beispiele": []}
        muster = re.compile(r"(?<!\w)" + re.escape(alt) + r"(?!\w)", re.IGNORECASE)
        anzahl, geaendert, beispiele = 0, 0, []

        def tausch(obj: dict, feld: str) -> bool:
            nonlocal anzahl, geaendert
            text = obj.get(feld) or ""
            if not muster.search(text):
                return False
            anzahl += 1   # Treffer – auch wenn der Text schon so dasteht
            neu_text = " ".join(muster.sub(lambda _m: neu, text).split())
            if neu_text == text:
                return False
            geaendert += 1
            if len(beispiele) < 5 and (text, neu_text) not in beispiele:
                beispiele.append((text, neu_text))
            if not nur_zaehlen:
                obj[feld] = neu_text
            return True
        idx = False
        kd = korrekturen_als_dict(self.speicher.korrekturen)
        for e in self.index.eintraege:
            if e.get("beschriftung"):
                idx |= tausch(e, "beschriftung")
            elif e.get("status") == "training":
                idx |= tausch(e, "gesprochen")
            else:
                # Alltag ohne Beschriftung: Trainingstext kommt aus der Erkennung (eindeutig / automatisch korrigiert)
                text, q = transkript(e, kd)
                if q in ("eindeutig", "korrigiert") and text and muster.search(text):
                    tmp = {"t": text}
                    if tausch(tmp, "t") and not nur_zaehlen:
                        e["beschriftung"] = tmp["t"]
                        idx = True
        verl = False
        for v in self.speicher.verlauf:
            if v.get("beschriftung"):
                verl |= tausch(v, "beschriftung")
        korr = False
        for k in self.speicher.korrekturen:
            if k.get("status") == "korrigiert" and k.get("aenderung"):
                korr |= tausch(k, "aenderung")
        if not nur_zaehlen:
            if idx:
                self.index._alles_schreiben()
                self.metadata_veraendert = True
                self.upload_anstossen.set()
            if verl:
                self.speicher.verlauf_speichern()
            if korr:
                self.speicher.korrekturen_speichern()
                self.abgleich_neu()
        return {"anzahl": anzahl, "geaendert": geaendert, "beispiele": beispiele}

    def _trainingstexte(self):
        """(Eintrag, Text) für alle Aufnahmen, die mit Text ins Training gehen (ohne „kein Befehl“)."""
        kd = korrekturen_als_dict(self.speicher.korrekturen)
        for e in self.index.eintraege:
            if not e.get("datei"):
                continue
            text, q = transkript(e, kd)
            if text:
                yield e, " ".join(text.split())

    def trainingsabgleich(self) -> dict:
        """Trainingsdaten gegen das, was es in Home Assistant (aktiv, im Profil ausgewählt) gibt:
        – ohne Entsprechung: kein Gerät/Name, keine Automation, keine Befehlsgruppe passt
        – andere Schreibweise: passt nur ohne Leerzeichen (Couchlicht ↔ Couch Licht)."""
        import re
        from zielmenge import Einordner, _n, einheiten_bilden
        einheiten = einheiten_bilden(self.profil_uebersicht())
        einordnen = Einordner(einheiten)
        namen_von = {e["key"]: e["namen"] for e in einheiten}
        ok = {_n(t) for t in self.speicher.einstellungen.get("abgleich_ok", [])}
        ohne: dict[str, dict] = {}
        schreib: dict[tuple, dict] = {}
        for e, text in self._trainingstexte():
            art = "training" if e.get("status") == "training" else "alltag"
            key = einordnen(text)
            if not key:
                if _n(text) in ok:
                    continue
                g = ohne.setdefault(_n(text), {"text": text, "anzahl": 0, "training": 0, "alltag": 0, "audio": ""})
                g["anzahl"] += 1
                g[art] += 1
                if not g["audio"] and self.speicher.audio_pfad(e["datei"]):
                    g["audio"] = e["datei"]
                continue
            # Name im Satz genau so geschrieben wie in Home Assistant?
            # Namen aus Home Assistant können geschützte Leerzeichen oder doppelte Leerzeichen enthalten –
            # die sieht man nicht und sie zählen nicht als andere Schreibweise
            namen = [" ".join(n.split()) for n in namen_von.get(key, [])]
            if not namen or any(re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", text, re.I) for n in namen):
                continue
            for n in sorted(namen, key=lambda x: -len(_n(x))):
                kern = _n(n)
                if len(kern) < 3:
                    continue
                m = re.search(r"(?<!\w)" + r"[\s-]*".join(re.escape(c) for c in kern) + r"(?!\w)", text, re.I)
                if m and " ".join(m.group(0).split()).lower() != n.lower():
                    g = schreib.setdefault((m.group(0).lower(), n), {"alt": m.group(0), "neu": n, "anzahl": 0,
                                                                     "beispiel": text})
                    g["anzahl"] += 1
                    break
        return {"ohne_entsprechung": sorted(ohne.values(), key=lambda g: (-g["anzahl"], g["text"].lower())),
                "schreibweise": sorted(schreib.values(), key=lambda g: -g["anzahl"]),
                "ausgeblendet": len(ok)}

    def aus_training_nehmen(self, texte: list[str]) -> int:
        """Alle Aufnahmen mit genau diesen Texten als unbrauchbar markieren (zurückholbar über die Prüfliste)."""
        from zielmenge import _n
        ziel = {_n(t) for t in texte or [] if t}
        dateien = [e["datei"] for e, text in self._trainingstexte() if _n(text) in ziel]
        for d in dateien:
            self.index.aktualisieren_ohne_schreiben(d, unbrauchbar=True)
            self.speicher.verlauf_ergaenzen(d, unbrauchbar=True)
        if dateien:
            self.index._alles_schreiben()
            self.metadata_veraendert = True
            self.upload_anstossen.set()
        return len(dateien)

    def abgleich_passt(self, text: str) -> None:
        liste = list(self.speicher.einstellungen.get("abgleich_ok", []))
        if text and text not in liste:
            self.speicher.einstellungen_setzen({"abgleich_ok": liste + [text]})

    def wiederholungen(self, saetze: list[str]) -> dict[str, int]:
        from profil import schwierige_woerter, wiederholungen_fuer
        schwierig = schwierige_woerter(self.speicher.korrekturen)
        return {s: wiederholungen_fuer(s, schwierig) for s in saetze}

    def trainingsstand(self) -> list[dict]:
        """Trainingsaufnahmen je Person und Echo (für Übersicht und Training)."""
        zaehler: dict[tuple, int] = {}
        for e in self.index.eintraege:
            if e.get("status") == "training" and not e.get("unbrauchbar"):
                k = (e.get("person_name") or "ohne Person", e.get("echo_name") or "ohne Echo")
                zaehler[k] = zaehler.get(k, 0) + 1
        return [{"person": p, "echo": ec, "anzahl": n} for (p, ec), n in sorted(zaehler.items(), key=lambda x: -x[1])]

    async def trainingsplan(self) -> dict:
        """Zielmenge, Bestand und Fortschritt je Person und Echo (Phase 3 + Raum-Relevanz)."""
        from zielmenge import einheiten_bilden, plan_berechnen
        if not self.satelliten:
            await self._satelliten_neu()
        einheiten = einheiten_bilden(self.profil_uebersicht())
        return plan_berechnen(einheiten, self.index.eintraege, self.speicher.korrekturen,
                              self.speicher.einstellungen.get("personen", []), self.satelliten)

    async def naechste_runde(self, person: str, echo: str, aufnahmen: int = 90) -> dict:
        from zielmenge import naechste_runde
        if not person or not echo:
            raise ValueError("Bitte auswählen, wer spricht und an welchem Echo")
        plan = await self.trainingsplan()
        saetze, herkunft = await self.trainingssaetze(30, self.speicher.einstellungen.get("steuerwoerter_aus", []))
        pool = [(s, herkunft.get(s, "")) for s in saetze]
        auswahl = naechste_runde(plan, pool, person, echo, self.speicher.korrekturen, aufnahmen)
        return {"saetze": auswahl, "aufnahmen": sum(x["wdh"] for x in auswahl)}

    async def freie_auswahl(self, anzahl: int = 20) -> dict:
        """Satzvorrat für die freie Runde, jeder Satz einer Auswahl zugeordnet
        (Befehlsgruppe, Medien-Art, Automation, Geräteart, einzelnes Gerät)."""
        from zielmenge import Einordner, einheiten_bilden
        saetze, herkunft = await self.trainingssaetze(anzahl, self.speicher.einstellungen.get("steuerwoerter_aus", []))
        einheiten = einheiten_bilden(self.profil_uebersicht())
        nach_key = {e["key"]: e for e in einheiten}
        einordnen = Einordner(einheiten)
        TYP = {"licht": "Lichter", "schalten": "Schalter & Steckdosen", "cover": "Rollläden & Abdeckungen", "": "sonstige Geräte"}
        MEDIEN = {"playlist": "Playlists", "radio": "Radiosender", "kuenstler": "Künstler"}
        auswahl: dict[str, dict] = {}
        liste = []

        def merken(aid, bereich, titel):
            a = auswahl.setdefault(aid, {"id": aid, "bereich": bereich, "titel": titel, "anzahl": 0})
            a["anzahl"] += 1
            return aid
        for satz in saetze:
            e = nach_key.get(einordnen(satz))
            ids = []
            if not e:
                ids.append(merken("sonst", "Sonstiges", "nicht zugeordnet"))
            elif e["art"] == "gruppe":
                ids.append(merken(e["key"], "Befehlsgruppen", e["titel"]))
            elif e["art"] == "medien":
                ids.append(merken("medien:" + e.get("typ", ""), "Medien abspielen", MEDIEN.get(e.get("typ", ""), e.get("typ", ""))))
                ids.append(merken(e["key"], "Medien – einzeln", e["titel"]))
            elif e["art"] == "automation":
                ids.append(merken(e["key"], "Automationen", e["titel"]))
            else:
                ids.append(merken("typ:" + e.get("typ", ""), "Geräte", TYP.get(e.get("typ", ""), e.get("typ", ""))))
                ids.append(merken(e["key"], "Geräte – einzeln", e["titel"]))
            liste.append({"satz": satz, "quelle": herkunft.get(satz, ""), "auswahl": ids})
        reihen = ["Befehlsgruppen", "Medien abspielen", "Automationen", "Geräte", "Sonstiges", "Medien – einzeln", "Geräte – einzeln"]
        return {"auswahl": sorted(auswahl.values(), key=lambda a: (reihen.index(a["bereich"]), a["titel"].lower())),
                "saetze": liste}

    def einordner(self):
        """Funktion Satz → Einheit (für metadata.csv)."""
        from zielmenge import Einordner, einheiten_bilden
        try:
            einheiten = einheiten_bilden(self.profil_uebersicht())
        except Exception:   # noqa: BLE001
            return lambda _s: ""
        titel = {e["key"]: e["titel"] for e in einheiten}
        e = Einordner(einheiten)
        return lambda s: titel.get(e(s), "")

    def profil_uebersicht(self) -> dict:
        """Haushaltsprofil + was zur Auswahl steht (Geräte mit Namen, Automationen, Befehlsgruppen)."""
        from profil import GRUPPEN_INFO, SATZFORMEN, formen, gruppe_saetze, quelle_schluessel, quelle_standard
        from satzbau import geraet_art
        profil = self.speicher.profil
        ha = self.ha
        geraete: dict[str, dict] = {}
        for name, eids in (ha.begriff_entitaeten or {}).items():
            for eid in eids:
                g = geraete.setdefault(eid, {"entity_id": eid, "namen": [],
                                             "art": geraet_art({eid.split(".", 1)[0]}) or ""})
                if name not in g["namen"]:
                    g["namen"].append(name)
        quellen: dict[str, int] = {}
        for v in ha.satz_vorlagen:
            k = quelle_schluessel(v[3] if len(v) > 3 else "")
            quellen[k] = quellen.get(k, 0) + 1
        anzahl = int(self.speicher.einstellungen.get("saetze_pro_geraet", 20))
        # eingeschaltete Automationen / eigene Sätze: ihre Namen (z. B. „Fernsehlicht“) als eigene Einheit
        from ha import aktionen_aus_vorlage, woerter_aus_vorlage
        from rechtschreibung import GRUNDWOERTER
        grund = {w.lower() for w in GRUNDWOERTER}
        from zielmenge import _n as vergleich
        geraete_namen = {vergleich(n) for g in geraete.values() for n in g["namen"]}
        automationen: dict[str, list[str]] = {}
        satz_listen: dict[str, list[str]] = {}   # Satzvorlagen je Automation (zum Einordnen von Sätzen mit Platzhaltern)
        # Satzvorlagen der Automationen hinter den Befehlsgruppen (z. B. „Mediaplayer Navigation“) – auch wenn die
        # Automation selbst nicht ausgeschrieben wird, gehören „noch einmal“ oder „von vorn“ zur Befehlsgruppe
        import re as _re
        gruppen_saetze: dict[str, list[str]] = {}
        for gid, info in GRUPPEN_INFO.items():
            namen_g = {f"Automation „{n}“" for n in _re.findall(r"Automation „([^“]+)“", info[2])}
            for v in ha.satz_vorlagen:
                if quelle_schluessel(v[3] if len(v) > 3 else "") in namen_g:
                    gruppen_saetze.setdefault(gid, []).append(v[0])
        for v in ha.satz_vorlagen:
            herkunft = v[3] if len(v) > 3 else ""
            k = quelle_schluessel(herkunft)
            if not (k.startswith("Automation „") or k.startswith("Node-RED „") or k.startswith("Eigene Sätze")):
                continue
            if not profil["quellen"].get(k, quelle_standard(k)):
                continue
            aktionen = {a.lower() for a in aktionen_aus_vorlage(v[0])}
            satz_listen.setdefault(k, []).append(v[0])
            namen = automationen.setdefault(k, [])
            for w in sorted(woerter_aus_vorlage(v[0]), key=len, reverse=True):
                if (len(w) >= 4 and w[:1].isupper() and w.lower() not in grund and w.lower() not in aktionen
                        and vergleich(w) not in geraete_namen and w not in namen):
                    namen.append(w)
        return {
            "profil": profil,
            "gruppen_saetze": gruppen_saetze,
            "automationen": [{"quelle": k, "namen": n, "saetze": satz_listen.get(k, [])}
                             for k, n in sorted(automationen.items()) if n or satz_listen.get(k)],
            "satzformen": [{"schluessel": k, "gruppe": i["gruppe"], "titel": i["titel"], "platzhalter": i["platzhalter"],
                            "standard": i["standard"], "formen": formen(profil, k), "eigen": k in profil.get("satzformen", {})}
                           for k, i in SATZFORMEN.items()],
            "gruppen": [{"id": g, "titel": t, "beschreibung": b, "quelle": q,
                         "beispiele": [x for x, _h in gruppe_saetze(g, profil, anzahl)][:6],
                         "anzahl": len(gruppe_saetze(g, profil, anzahl))}
                        for g, (t, b, q) in GRUPPEN_INFO.items()],
            "geraete": sorted((g for g in geraete.values() if g["art"]), key=lambda g: (g["art"], g["entity_id"])),
            "quellen": [{"name": k, "vorlagen": n, "an": profil["quellen"].get(k, quelle_standard(k)),
                         "standard": quelle_standard(k)} for k, n in sorted(quellen.items())],
        }

    # ------------------------------------------------------------ Trainingsaufnahmen

    def person(self, pid: str) -> dict:
        return next((p for p in self.speicher.einstellungen.get("personen", []) if p["id"] == pid), {})

    def satellit(self, eid: str) -> dict:
        return next((s for s in self.satelliten if s["entity_id"] == eid), {})

    def trainingsaufnahme_speichern(self, pcm: bytes, rate: int, satz: str) -> str:
        datei = self.speicher.audio_speichern(pcm, rate, 2, 1, satz, zusatz="training")
        e = self.sitzung.einstellungen
        sat = self.satellit(e.get("echo", ""))
        self.index.hinzufuegen({
            "datei": datei, "audio2": "", "zeit": time.strftime("%Y-%m-%d %H:%M:%S"),
            "stt": "", "gesprochen": satz, "status": "training", "anbieter": "", "rate": rate,
            "quelle": "training", "einsatz": "training", "modus": e.get("modus", "stream"),
            "person": e.get("person", ""), "person_name": self.person(e.get("person", "")).get("name", ""),
            "echo": e.get("echo", ""), "echo_name": sat.get("name", ""), "raum": sat.get("raum", "")})
        self.metadata_veraendert = True
        self.upload_anstossen.set()
        _LOG.info("Trainingsaufnahme: „%s“ (%s)", satz, datei)
        return datei

    def trainings_zuordnen(self, pid: str, eid: str) -> int:
        """Bisherige Trainingsaufnahmen ohne Person/Echo einer Person und einem Echo zuordnen."""
        p, sat = self.person(pid), self.satellit(eid)
        if not p or not sat:
            raise ValueError("Person und Echo auswählen")
        anzahl = 0
        for e in self.index.eintraege:
            if e.get("status") == "training" and not e.get("person"):
                e.update({"person": pid, "person_name": p["name"], "echo": eid, "echo_name": sat["name"],
                          "raum": sat.get("raum", ""), "quelle": "training", "einsatz": "training",
                          "modus": e.get("modus") or "stream"})
                anzahl += 1
        if anzahl:
            self.index._alles_schreiben()
            self.metadata_veraendert = True
            self.upload_anstossen.set()
        return anzahl

    async def echo_nachtragen(self, audio: str, beginn, vid: str = "", roh: str = "",
                              text: str = "", erfolglos: bool = False, ignoriert: bool = False,
                              audio2: str = "") -> None:
        """Alltagsbefehl: über das Assist-Protokoll herausfinden, welcher Echo ihn gehört hat
        und ob Home Assistant ihn wirklich ausgeführt hat."""
        from datetime import timedelta
        if not audio and not vid:
            return
        lauf_id, lauf = None, None
        for versuch, warten in enumerate((2, 2, 3, 3, 5, 5, 5, 10)):   # bis ca. 35 s auf das Ende des Laufs warten
            await asyncio.sleep(warten)
            try:
                laeufe = await self.ha.pipeline_laeufe(seit_s=180)
            except Exception as err:   # noqa: BLE001
                _LOG.debug("Assist-Protokoll nicht lesbar: %s", err)
                return
            if lauf_id is None:
                passend = [l for l in laeufe if l["lauf"] not in self._zugeordnete_laeufe
                           and beginn - timedelta(seconds=10) <= l["stt_start"] <= beginn + timedelta(seconds=5)
                           and ist_eigene_stt(l.get("stt_engine", ""))]   # nur Assistenten mit diesem Add-on als STT
                # Hören zwei Echos gleichzeitig mit, laufen zwei Assist-Läufe fast zeitgleich – zuordnen über den Text,
                # den das Add-on an genau diesen Lauf zurückgegeben hat (nicht nur über die Uhrzeit)
                ziel = None if erfolglos else _satz(text)
                gleich = [l for l in passend if l.get("stt_text") is not None and _satz(l["stt_text"]) == ziel]
                offen = [l for l in passend if l.get("stt_text") is None]
                if not gleich and offen and versuch < 5:
                    continue   # Spracherkennung der Läufe noch nicht fertig – abwarten
                if ziel is not None:
                    passend = gleich or [l for l in passend if l.get("stt_text") is None]
                if not passend:
                    continue
                lauf = min(passend, key=lambda l: abs((l["stt_start"] - beginn).total_seconds()))
                lauf_id = lauf["lauf"]
                self._zugeordnete_laeufe.add(lauf_id)
                self._echo_eintragen(audio, vid, lauf)
            else:
                lauf = next((l for l in laeufe if l["lauf"] == lauf_id), lauf)
            if lauf.get("fertig"):
                break
        if lauf is None:
            _LOG.debug("Kein Assist-Lauf zu %s gefunden", audio or vid)
            return
        await self._ergebnis_eintragen(audio, audio2, vid, lauf, roh, text, erfolglos, ignoriert)

    def _echo_eintragen(self, audio: str, vid: str, lauf: dict) -> None:
        if not any(s["entity_id"] == lauf["satellit"] for s in self.satelliten):
            asyncio.get_running_loop().create_task(self._satelliten_neu())
        sat = self.satellit(lauf["satellit"])
        felder = {"echo": lauf["satellit"], "echo_name": sat.get("name", lauf["satellit"]),
                  "raum": sat.get("raum", "")}
        if audio:
            self.index.aktualisieren(audio, **felder)
            self.metadata_veraendert = True
        self.speicher.verlauf_ergaenzen(audio, vid=vid, echo_name=felder["echo_name"], raum=felder["raum"])

    async def _satelliten_neu(self) -> None:
        try:
            self.satelliten = await self.ha.satelliten()
        except Exception:   # noqa: BLE001
            pass

    async def _ergebnis_eintragen(self, audio, audio2, vid, lauf, roh, text, erfolglos, ignoriert) -> None:
        """Ergebnis des Laufs (ausgeführt / nicht verstanden / ohne Wirkung / Fehler) speichern."""
        from datetime import timedelta
        from ha import automation_bewerten
        ergebnis, grund, automation = lauf.get("ergebnis") or "unklar", lauf.get("grund", ""), ""
        bew: dict = {}
        if not lauf.get("fertig"):
            ergebnis, grund = "unklar", "Lauf nicht abgeschlossen"
        elif ergebnis == "automation" or (ergebnis == "nicht_verstanden" and lauf.get("intent_start")):
            vorher = (ergebnis, grund)
            von = (lauf.get("intent_start") or lauf["stt_start"]) - timedelta(seconds=1)
            bis = (lauf.get("intent_ende") or von + timedelta(seconds=10)) + timedelta(seconds=2)
            try:
                traces = [t for t in await self.ha.automation_ablaeufe(von, bis)
                          if t.get("run_id") not in self.traces_vergeben]   # jeder Ablauf gehört zu einem Befehl
                bew = automation_bewerten(traces, lauf.get("eingabe") or text)
            except Exception as err:   # noqa: BLE001
                _LOG.debug("Automation-Traces nicht lesbar: %s", err)
                bew = {"ergebnis": "unklar", "grund": "Automation-Ablauf nicht lesbar"}
            ergebnis, grund, automation = bew["ergebnis"], bew["grund"], bew.get("automation", "")
            if vorher[0] == "nicht_verstanden":
                # HA meldet „nicht verstanden“, aber eine Automation mit Satz-Auslöser ist genau dann gelaufen
                # (z. B. Sätze mit Platzhaltern wie {position}) → deren Ergebnis zählt, sonst bleibt es dabei
                if not automation or ergebnis == "unklar" or "nur über die Uhrzeit" in grund:
                    ergebnis, grund, automation = vorher[0], vorher[1], ""
            # Eingebaute Befehle ohne Gerät (Timer, Uhrzeit …) melden „ausgeführt“ ohne Ziele und ohne Automation.
            # Hat Home Assistant mit einer eigenen Antwort bestätigt (nicht nur „Fertig“), gilt das als ausgeführt.
            antwort = (lauf.get("antwort") or "").strip()
            if ergebnis == "unklar" and not traces_gefunden(bew) and antwort \
                    and antwort.lower().strip(" .!") not in ("fertig", "done", "erledigt", "ok", "okay"):
                ergebnis, grund = "ausgefuehrt", "von Home Assistant bestätigt"
        # angenommen = Home Assistant hat den Text als Befehl angenommen (Gerät, Frage, Satz-Automation);
        # ob das Gerät dann wirklich schaltet („ohne Wirkung“), ist für die Spracherkennung egal
        if not lauf.get("fertig"):
            angenommen = None
        else:
            angenommen = ergebnis not in ("nicht_verstanden", "fehler")
            if ergebnis == "unklar" and grund in ("Lauf nicht abgeschlossen", "Automation-Ablauf nicht lesbar"):
                angenommen = lauf.get("ergebnis") in ("automation", "ausgefuehrt", "ohne_wirkung")
        felder = {"ha_ergebnis": ergebnis, "ha_grund": grund, "ha_antwort": lauf.get("antwort", ""),
                  "ha_angenommen": angenommen}
        if automation and bew.get("run_id"):
            self.traces_vergeben.append(bew["run_id"])
        if automation:
            felder["ha_automation"] = automation
        self.speicher.verlauf_ergaenzen(audio, vid=vid, **felder)
        if audio:
            self.index.aktualisieren(audio, ergebnis=ergebnis, angenommen=angenommen)
            self.metadata_veraendert = True
        _LOG.info("Ergebnis „%s“: %s%s", text or roh, ergebnis, f" ({grund})" if grund else "")

    def lokal_behalten(self, name: str) -> bool:
        """Aufräum-Regel: Aufnahme lokal behalten, solange sie gebraucht wird."""
        from status import bearbeitung
        offen = set()
        for v in self.speicher.verlauf:
            if v.get("audio") and bearbeitung(v)["key"] == "zu_pruefen":
                offen |= {v.get("audio"), v.get("audio2")}
        if name in offen:
            return True   # noch zu prüfen
        eintrag = next((e for e in self.index.eintraege
                        if e.get("datei") == name or e.get("audio2") == name), None)
        if not eintrag:
            return False
        if eintrag.get("drive_id"):
            return False  # liegt sicher in Google Drive
        if not verwendbar(eintrag, korrekturen_als_dict(self.speicher.korrekturen)):
            return False  # ohne Text fürs Training/den Test wertlos
        if self.drive.verbunden and self.speicher.einstellungen.get("drive_hochladen", True):
            return True   # wartet noch auf den Upload
        return eintrag.get("status") == "training"   # ohne Drive: Trainingsaufnahmen nie löschen

    def drive_warnung(self) -> str:
        e = self.speicher.einstellungen
        if not (self.drive.verbunden and e.get("drive_hochladen", True)):
            return ""
        stunden = (time.time() - self.drive_letzter_erfolg) / 3600
        if stunden < float(e.get("upload_warnung_h", 24)):
            return ""
        kd = korrekturen_als_dict(self.speicher.korrekturen)
        offen = sum(1 for x in self.index.eintraege if not x.get("drive_id") and verwendbar(x, kd))
        if not offen:
            return ""
        return (f"Seit {stunden:.0f} Stunden kein Upload nach Google Drive – {offen} Aufnahmen warten. "
                + (f"Fehler: {self.drive.letzter_fehler} " if self.drive.letzter_fehler else "")
                + "Die Aufnahmen bleiben lokal, bis der Upload klappt.")

    def trainingstexte_vereinheitlichen(self) -> None:
        """Beschriftungen der Trainingsaufnahmen auf eine Schreibweise bringen
        („Küchen Insel Licht ein“ → „Kücheninsellicht ein“), ebenso die offenen Sätze der Runde."""
        namen = list(self.ha.begriff_entitaeten or {}) + list(self.ha.herkunft or {})
        karte = schreibweisen_karte(namen)
        if not karte:
            return
        geaendert = 0
        for e in self.index.eintraege:
            if e.get("status") == "training" and e.get("gesprochen"):
                neu = satz_vereinheitlichen(e["gesprochen"], karte)
                if neu != e["gesprochen"]:
                    e["gesprochen"] = neu
                    geaendert += 1
        if geaendert:
            self.index._alles_schreiben()
            self.metadata_veraendert = True
            self.upload_anstossen.set()
        offen = self.sitzung.schreibweisen_anwenden(karte)
        if geaendert or offen:
            _LOG.info("Schreibweisen vereinheitlicht: %d Trainingsaufnahmen, %d offene Sätze", geaendert, offen)

    def aufnahme_loeschen(self, datei: str) -> None:
        eintrag = next((e for e in self.index.eintraege if e.get("datei") == datei), None)
        pfad = self.speicher.audio_pfad(datei)
        if pfad:
            pfad.unlink(missing_ok=True)
        if eintrag:
            self.index.entfernen(datei)
            if eintrag.get("drive_id") and self.drive.verbunden:
                asyncio.get_running_loop().create_task(self._drive_papierkorb(eintrag["drive_id"]))
            self.metadata_veraendert = True
            self.upload_anstossen.set()

    async def _drive_papierkorb(self, drive_id: str) -> None:
        try:
            await self.drive.papierkorb(drive_id)
        except Exception as err:   # noqa: BLE001
            _LOG.warning("Google Drive: Datei nicht entfernt: %s", err)

    # ------------------------------------------------------------ Abgleich

    def erklaerung(self, ergebnis) -> list[dict]:
        """Beschreibt für jeden Treffer, wie die Bewertung zustande kam und woher der Begriff stammt."""
        herkunft: dict[str, list[str]] = {}
        for begriff, quellen in (self.ha.herkunft or {}).items():
            ziel = herkunft.setdefault(_normalisieren(begriff), [])
            ziel.extend(q for q in quellen if q not in ziel)
        gelernt_alt = {_normalisieren(a): z for z, alts in self.abgleich.gelernt.items() for a in alts}

        punkte = []
        for von, nach, wert in ergebnis.details:
            if ergebnis.status in ("aktion_ungueltig", "aktion_fehlt") and not nach:
                punkte.append({"von": von, "nach": "", "wert": 0.0, "art": ergebnis.hinweis,
                               "quellen": [f"erkanntes Gerät: {g}" for g in ergebnis.geraete or []]})
                continue
            if ergebnis.status == "korrekturliste":
                art, quellen = "ganzer Satz steht in der Korrekturliste", []
            elif ergebnis.status == "eindeutig":
                art = "bekannter Begriff"
                quellen = herkunft.get(_normalisieren(von), [])
            elif _normalisieren(von) in self.abgleich.aktion_varianten:
                quelle = self.abgleich.aktion_varianten[_normalisieren(von)][1]
                art = f"Schaltwort-Variante, gelernt aus Eintrag „{quelle}“"
                quellen = ["Fehlerliste"]
            elif (_normalisieren(nach) in self.abgleich._aktion_norm or
                  _normalisieren(nach) in ALLE_DOMAIN_AKTIONEN) and len(_normalisieren(von)) <= 6:
                art = ("Schaltwort am Satzende (klingt gleich)" if wert >= 0.999 else
                       "Schaltwort am Satzende (klingt ähnlich, passend zum Gerätetyp)")
                quellen = (self.ha.herkunft or {}).get(f"Aktion:{nach}", [])
            else:
                if _normalisieren(von) in gelernt_alt:
                    art = "aus der Korrekturliste gelernt"
                elif wert >= 0.999:
                    art = "exakte Variante aus der Korrekturliste"
                else:
                    art = f"Klangvergleich (Ähnlichkeit {wert:.2f})"
                quellen = herkunft.get(_normalisieren(nach), []) or ["Korrekturliste"]
            punkte.append({"von": von, "nach": nach, "wert": wert, "art": art, "quellen": quellen})
        if ergebnis.vorher:
            punkte.append({"von": ergebnis.vorher, "nach": ergebnis.text, "wert": 1.0,
                           "art": "für Home Assistant vereinheitlicht (Standardform)",
                           "quellen": [f"Gerät: {g}" for g in ergebnis.geraete or []]})
        elif ergebnis.nicht_vereinheitlicht:
            punkte.append({"von": "", "nach": "", "wert": 0.0,
                           "art": f"nicht vereinheitlicht: {ergebnis.nicht_vereinheitlicht}",
                           "quellen": []})
        return punkte

    def abgleich_neu(self) -> None:
        alle = [b for gruppe, liste in self.begriffe.items() if gruppe != "Aktionswörter"
                for b in liste]
        aktionen = self.begriffe.get("Aktionswörter") or list(BASIS_AKTIONEN)
        self.abgleich = Abgleich(alle, self.speicher.korrekturen,
                                 float(self.speicher.einstellungen["schwelle"]), aktionen,
                                 self.ha.begriff_entitaeten, self.ha.begriff_aktionen,
                                 self.ha.begriff_parameter,
                                 bool(self.speicher.einstellungen.get("vereinheitlichen")),
                                 self.speicher.einstellungen.get("vereinheitlichen_typen") or [],
                                 self.ha.eigene_saetze,
                                 False, False)   # ab 2.35: kein Klangvergleich, nur exakte Namen + Regeln

    async def begriffe_aktualisieren(self) -> None:
        try:
            self.begriffe = await self.ha.begriffe_sammeln(self.config_pfad)
            self.begriffe_stand = time.strftime("%d.%m.%Y %H:%M")
            self.begriffe_fehler = ""
            anzahl = sum(len(v) for v in self.begriffe.values())
            _LOG.info("Begriffe aus Home Assistant geladen: %d", anzahl)
            self.trainingstexte_vereinheitlichen()
            try:
                self.satelliten = await self.ha.satelliten()
            except Exception as fehler:   # noqa: BLE001
                _LOG.warning("Sprachsatelliten nicht abrufbar: %s", fehler)
        except Exception as err:
            self.begriffe_fehler = str(err)
            _LOG.warning("Begriffe konnten nicht geladen werden: %s", err)
        self.abgleich_neu()

    async def anbieter(self) -> list[dict]:
        try:
            self.anbieter_cache = await self.ha.stt_anbieter()
        except Exception as err:
            _LOG.warning("Spracherkennungen nicht abrufbar: %s", err)
        return self.anbieter_cache

    async def gewaehlter_anbieter(self) -> str:
        gewaehlt = self.speicher.einstellungen.get("stt_anbieter")
        if gewaehlt:
            return gewaehlt
        liste = self.anbieter_cache or await self.anbieter()
        for a in liste:
            if "whisper" in f"{a['entity_id']} {a['name']}".lower():
                return a["entity_id"]
        return liste[0]["entity_id"] if liste else ""

    # ------------------------------------------------------- Verarbeitung

    async def verarbeiten(self, pcm: bytes, rate: int, width: int, channels: int,
                          sprache: str) -> str:
        e = self.speicher.einstellungen
        # Trainingsrunde im Alexa-Modus: Befehl wird nur aufgenommen und beschriftet, nicht ausgeführt
        if self.sitzung.alexa_modus and width == 2 and channels == 1:
            satz = self.sitzung.alexa_aufnahme(pcm, rate)
            if satz:
                _LOG.info("Trainingsaufnahme (Alexa-Modus): „%s“ – wird nicht ausgeführt", satz)
                return ""
        anbieter = await self.gewaehlter_anbieter()
        start = time.monotonic()
        from datetime import datetime, timedelta, timezone
        # ungefähr der Zeitpunkt, an dem Home Assistant mit der Spracherkennung begann
        beginn = datetime.now(timezone.utc) - timedelta(seconds=len(pcm) / max(1, width * channels * rate))
        if not anbieter:
            _LOG.error("Keine Spracherkennung ausgewählt oder gefunden")
            self.speicher.verlauf_hinzufuegen({"original": "", "text": "", "status": "fehler",
                                              "details": "Keine Spracherkennung verfügbar",
                                              "anbieter": "", "audio": "", "dauer": 0})
            return ""
        # Ohne gesprochene Worte gar nicht erst erkennen lassen (nur „Alexa“, Geräusch im Hintergrund):
        # ein nachtrainiertes Whisper erfindet sonst einen Befehl und Home Assistant führt ihn aus
        if e.get("ohne_sprache_verwerfen", True):
            try:
                from audio import sprache_vorhanden
                hat_sprache, sp_info = sprache_vorhanden(pcm, rate, width, channels)
            except Exception as err:   # noqa: BLE001
                hat_sprache, sp_info = True, {}
                _LOG.debug("Sprachprüfung nicht möglich: %s", err)
            if not hat_sprache:
                _LOG.info("Keine Sprache in der Aufnahme (%s) – nicht an die Spracherkennung geschickt", sp_info)
                audio = ""
                if e["audio_speichern"]:
                    try:
                        audio = self.speicher.audio_speichern(pcm, rate, width, channels, "ohne_sprache")
                        # fürs Training: richtig ist hier „kein Text“ (lässt sich in der Oberfläche ändern)
                        self.index.hinzufuegen({
                            "datei": audio, "audio2": "", "zeit": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "stt": "", "gesprochen": "", "status": "leer", "kein_befehl": True,
                            "anbieter": anbieter, "rate": rate, "quelle": "alltag", "einsatz": "test",
                            "modell": e.get("stt_modell", "")})
                        self.metadata_veraendert = True
                        self.upload_anstossen.set()
                    except OSError as fehler:
                        _LOG.warning("Audio nicht gespeichert: %s", fehler)
                self.speicher.verlauf_hinzufuegen({
                    "original": "", "text": "", "status": "leer", "anbieter": anbieter, "audio": audio,
                    "details": f"keine Sprache erkannt (längster Laut {sp_info.get('laengster_s', 0)} s, zusammen {sp_info.get('sprache_s', 0)} s) – "
                               "nicht an die Spracherkennung geschickt", "dauer": 0,
                    "ha_ergebnis": "", "modell": e.get("stt_modell", ""), "kein_befehl": bool(audio)})
                return ""
        # Audio aufbereiten (optional): Stille/Wake-Word-Rest kürzen, Höhen anheben, Pegel angleichen
        pcm_stt, aufb_info = pcm, None
        if e.get("audio_aufbereiten"):
            try:
                pcm_stt, aufb_info = aufbereiten(pcm, rate, width, channels,
                                                 float(e.get("hoehen_db", 8.0)),
                                                 bool(e.get("aktivierungswort_entfernen", True)),
                                                 float(e.get("kompressor_db", 0.0)),
                                                 bool(e.get("lautstaerke_angleichen", True)))
            except Exception as err:
                _LOG.warning("Audio-Aufbereitung fehlgeschlagen, verwende Original: %s", err)
                pcm_stt, aufb_info = pcm, None
        try:
            roh = await self.ha.stt_erkennen(anbieter, pcm_stt, rate, width, channels, sprache)
        except Exception as err:
            _LOG.error("Spracherkennung %s fehlgeschlagen: %s", anbieter, err)
            # Aufnahme trotzdem behalten – so lässt sie sich anhören und mit 🔍 Testen
            # an eine andere Spracherkennung schicken
            audio, audio2 = "", ""
            if e["audio_speichern"]:
                try:
                    audio = self.speicher.audio_speichern(pcm, rate, width, channels, "fehler")
                    if aufb_info is not None and pcm_stt is not pcm:
                        audio2 = self.speicher.audio_speichern(pcm_stt, rate, width, channels, "fehler",
                                                               zusatz="aufbereitet", basis=audio)
                except OSError as fehler:
                    _LOG.warning("Audio nicht gespeichert: %s", fehler)
            if audio:
                self.index.hinzufuegen({
                    "datei": audio, "audio2": audio2, "zeit": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "stt": "", "gesprochen": "", "status": "fehler",
                    "anbieter": anbieter, "rate": rate, "quelle": "alltag", "einsatz": "test",
                    "modell": e.get("stt_modell", "")})
                asyncio.get_running_loop().create_task(self.echo_nachtragen(audio, beginn, erfolglos=True))
                self.metadata_veraendert = True
                self.upload_anstossen.set()
            self.speicher.verlauf_hinzufuegen({"original": "", "text": "", "status": "fehler",
                                              "details": str(err)[:200], "anbieter": anbieter,
                                              "audio": audio, "audio2": audio2,
                                              "dauer": round(time.monotonic() - start, 2)})
            return ""
        dauer = round(time.monotonic() - start, 2)

        ergebnis = self.abgleich.verarbeiten(roh)
        erfolglos = ergebnis.status == "leer"   # nichts an Home Assistant übergeben
        ignoriert = False

        audio, audio2 = "", ""
        if e["audio_speichern"]:   # alle Alltagsbefehle – sie sind die Testmenge
            try:
                audio = self.speicher.audio_speichern(pcm, rate, width, channels, roh)
                if aufb_info is not None and pcm_stt is not pcm:
                    audio2 = self.speicher.audio_speichern(pcm_stt, rate, width, channels, roh,
                                                           zusatz="aufbereitet", basis=audio)
            except OSError as err:
                _LOG.warning("Audio nicht gespeichert: %s", err)

        if audio:
            self.index.hinzufuegen({
                "datei": audio, "audio2": audio2, "zeit": time.strftime("%Y-%m-%d %H:%M:%S"),
                "stt": roh, "gesprochen": ergebnis.vorher or ergebnis.text, "status": ergebnis.status,
                "anbieter": anbieter, "rate": rate, "quelle": "alltag", "einsatz": "test",
                "modell": e.get("stt_modell", "")})
            self.metadata_veraendert = True
            self.upload_anstossen.set()

        erkl = self.erklaerung(ergebnis)
        details = ", ".join(f"„{o}“ → „{z}“ ({w:.2f})" for o, z, w in ergebnis.details)
        vid = self.speicher.verlauf_hinzufuegen({
            "original": roh or KEIN_TEXT, "text": ergebnis.text,
            "gesprochen": ergebnis.vorher or ergebnis.text,   # vor der Vereinheitlichung = so wurde es gesagt
            "status": ergebnis.status, "regel": ergebnis.status == "korrekturliste",
            "vereinheitlichung": vereinheitlichung_aus(ergebnis) if ergebnis.status != "leer" else "",
            "details": details, "erklaerung": erkl,
            "anbieter": anbieter, "modell": e.get("stt_modell", ""),
            "audio": audio, "audio2": audio2, "dauer": dauer,
            "aufbereitet": (f"aufbereitet: Stille −{aufb_info['gekuerzt_s']:.2f} s, "
                            f"Wake-Word-Rest −{aufb_info['aktivierungswort_s']:.2f} s, "
                            f"Höhen +{aufb_info['hoehen_db']:.0f} dB"
                            + (f", Kompressor bis +{aufb_info['kompressor_db']:.0f} dB"
                               if aufb_info.get('kompressor_db') else "")
                            + (", Lautstärke angeglichen" if aufb_info.get("pegel") else "")
                            + (f", Stille am Ende +{aufb_info['stille_ende_s']:.1f} s"
                               if aufb_info.get("stille_ende_s") else "")) if aufb_info else "",
        })
        # Echo/Raum und Ergebnis in Home Assistant nachtragen, sobald der Assist-Lauf fertig ist
        asyncio.get_running_loop().create_task(self.echo_nachtragen(
            audio, beginn, vid=vid, roh=roh, text=ergebnis.text, erfolglos=erfolglos,
            ignoriert=ignoriert, audio2=audio2))
        _LOG.info("[%s%s] %.2fs  „%s“%s", ergebnis.status, ", vereinheitlicht" if ergebnis.vorher else "",
                  dauer, roh, f"  →  „{ergebnis.text}“" if ergebnis.text != roh else "")
        return ergebnis.text

    # ------------------------------------------------------ Hintergrund

    async def drive_hochladen(self) -> dict:
        """Lädt ausstehende Aufnahmen und die aktuelle metadata.csv nach Google Drive."""
        ergebnis = {"hochgeladen": 0, "fehler": ""}
        if not self.drive.verbunden or not self.speicher.einstellungen.get("drive_hochladen", True):
            return ergebnis
        async with self.upload_sperre:
            return await self._drive_hochladen(ergebnis)

    async def _drive_hochladen(self, ergebnis: dict) -> dict:
        try:
            if not self.doppelte_geprueft:
                behalten = {e["drive_id"] for e in self.index.eintraege if e.get("drive_id")}
                behalten.add(self.drive.konfig.get("metadata_id", ""))
                entfernt = await self.drive.doppelte_entfernen(behalten)
                self.doppelte_geprueft = True
                if entfernt:
                    _LOG.info("Google Drive: %d doppelte Dateien in den Papierkorb gelegt", entfernt)
            # Nach Drive kommen nur Aufnahmen, deren gesprochener Text feststeht (fürs Training brauchbar).
            # Bekommt eine Aufnahme später einen Text (z. B. Korrektur in der Fehlerliste), wird sie nachgeladen;
            # verliert sie ihn, kommt sie aus Drive wieder heraus.
            kd = korrekturen_als_dict(self.speicher.korrekturen)
            entfernt = 0
            for e in list(self.index.eintraege):
                text = verwendbar(e, kd)
                if e.get("drive_id") and not text:
                    await self.drive.papierkorb(e["drive_id"])
                    self.index.aktualisieren(e["datei"], drive_id="")
                    entfernt += 1
                    ergebnis["entfernt"] = entfernt
                    self.metadata_veraendert = True
                    continue
                if e.get("drive_id") or not text:
                    continue
                pfad = self.speicher.audio / e["datei"]
                if not pfad.exists():
                    continue
                drive_id = await self.drive.aufnahme_hochladen(pfad)
                self.index.aktualisieren(e["datei"], drive_id=drive_id)
                ergebnis["hochgeladen"] += 1
                self.metadata_veraendert = True
            if self.metadata_veraendert:
                zeilen = metadaten(self.index, self.speicher.korrekturen, set(QUALITAETEN),
                                   einordnen=self.einordner())
                for z in zeilen:   # in Drive liegen die Dateien direkt im Ordner
                    z["file_name"] = z["file_name"].split("/", 1)[1]
                await self.drive.metadata_hochladen(csv_text(zeilen))
                self.metadata_veraendert = False
            self.drive.letzter_fehler = ""
            self.drive_letzter_erfolg = time.time()
        except Exception as err:
            self.drive.letzter_fehler = str(err)[:300]
            ergebnis["fehler"] = self.drive.letzter_fehler
            _LOG.warning("Google Drive: %s", err)
        if ergebnis["hochgeladen"]:
            _LOG.info("Google Drive: %d Aufnahmen hochgeladen", ergebnis["hochgeladen"])
        if ergebnis.get("entfernt"):
            _LOG.info("Google Drive: %d Aufnahmen ohne Text in den Papierkorb gelegt", ergebnis["entfernt"])
        return ergebnis

    async def drive_schleife(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self.upload_anstossen.wait(), timeout=300)
            except asyncio.TimeoutError:
                pass
            self.upload_anstossen.clear()
            await asyncio.sleep(5)   # mehrere Befehle kurz hintereinander zusammenfassen
            await self.drive_hochladen()

    async def verbindungen_aufraeumen(self) -> None:
        """Home Assistant baut die Aktivierungswort-Verbindung (Dauer-Stream) immer wieder neu auf und lässt die alten
        offen. Jede belegt eine Datei-Nummer – im Add-on und in Home Assistant. Nach Stunden sind keine mehr frei
        („No file descriptors available“), Home Assistant kann daran hängen bleiben. Deshalb: Verbindungen ohne
        Daten schließen (Aktivierungswort nach 90 s, sonstige nach 10 min)."""
        while True:
            await asyncio.sleep(float(os.environ.get("WAKE_PRUEF_S", "30")))
            jetzt = time.monotonic()
            # Aktivierungswort-Verbindungen NIE selbst schließen: Home Assistant baut sie dann sofort neu auf
            # (tausende pro Minute) – das hat Home Assistant zum Absturz gebracht (2.27.1).
            alt = [h for h in list(self.verbindungen.values()) if not h.wake and jetzt - h.zuletzt > 600]
            # Dauer-Stream ganz vorbei (Pipeline zurückgestellt): kommt auf KEINER Aktivierungswort-Verbindung seit
            # 2 Minuten etwas an, räumt Home Assistant sie trotzdem nicht ab → dann alle schließen. Solange auch nur
            # eine Verbindung Daten bekommt, wird keine angefasst (sonst verbindet HA sofort neu, siehe 2.27.1).
            # Aktivierungswort-Verbindungen werden NIE geschlossen – auch nicht nach dem Umschalten: Home Assistant
            # hält die alten Läufe weiter und verbindet bei jedem Schließen sofort und ohne Pause neu. Das hat am
            # 11.12. zweimal den Speicher von Home Assistant gesprengt (2.27.1 und 2.28.2). Sie verschwinden mit
            # dem nächsten Neustart von Home Assistant; dem Add-on schaden sie nicht (Limit 524288).
            for h in alt:
                try:
                    await h.stop()
                except Exception:   # noqa: BLE001
                    pass
                self.verbindungen.pop(id(h), None)
            if alt:
                _LOG.info("%d ruhende Verbindung(en) geschlossen, %d offen", len(alt), len(self.verbindungen))

    async def fd_wache(self) -> None:
        """Alle 5 Minuten: offene Dateien/Verbindungen zählen, bei hoher Zahl Aufschlüsselung ins Protokoll."""
        from diagnose import bericht
        while True:
            await asyncio.sleep(300)
            try:
                b = bericht()
                if b.get("verfuegbar") and b["offen"] > max(200, b["limit"] // 4):
                    _LOG.warning("Viele offene Dateien/Verbindungen: %d von %d – %s – %s", b["offen"], b["limit"],
                                 b["verbindungen"], b["ordner"])
            except Exception as err:   # noqa: BLE001
                _LOG.debug("Diagnose nicht möglich: %s", err)

    async def hintergrund(self) -> None:
        letzte_bereinigung = 0.0
        while True:
            await self.begriffe_aktualisieren()
            await self.anbieter()
            await self.intents_aktualisieren()
            if time.time() - letzte_bereinigung > 3600:
                self.speicher.aufraeumen(self.lokal_behalten)
                letzte_bereinigung = time.time()
            await asyncio.sleep(AKTUALISIEREN_MINUTEN * 60 if self.begriffe else 30)


# ----------------------------------------------------------------------------
# Wyoming
# ----------------------------------------------------------------------------

def wyoming_info() -> Info:
    att = Attribution(name="STT-Korrektur", url="https://www.home-assistant.io")
    return Info(asr=[AsrProgram(
        name=EIGENER_NAME,
        description="Spracherkennung aus Home Assistant mit Abgleich gegen deine Geräte",
        attribution=att, installed=True, version=VERSION,
        models=[AsrModel(name="abgleich", description="Korrekturliste + Kölner Phonetik",
                         attribution=att, installed=True, languages=SPRACHEN,
                         version="2.0.0")],
    )], wake=[WakeProgram(
        name="stt_korrektur_training",
        description="Nimmt Trainingsaufnahmen aus dem Dauer-Stream auf – löst nie aus",
        attribution=att, installed=True, version=VERSION,
        models=[WakeModel(name="training", description="STT-Korrektur Training", phrase="Trainingsaufnahme",
                          attribution=att, installed=True, languages=["de"], version="1.0.0")],
    )])


class WyomingHandler(AsyncEventHandler):
    def __init__(self, dienst: Dienst, info: Info, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.dienst = dienst
        self.info = info
        self.sprache = "de"
        self.rate, self.width, self.channels = 16000, 2, 1
        self.puffer = bytearray()
        self.wake = False   # Verbindung kommt von der Aktivierungswort-Erkennung (Dauer-Stream)
        self.zuletzt = self.beginn = time.monotonic()
        dienst.verbindungen[id(self)] = self

    async def disconnect(self) -> None:
        self.dienst.verbindungen.pop(id(self), None)
        if self.wake:
            self.dienst.sitzung.stream_endet(id(self), "getrennt")

    async def handle_event(self, event: Event) -> bool:
        self.zuletzt = time.monotonic()
        if Describe.is_type(event.type):
            await self.write_event(self.info.event())
            return True
        if Detect.is_type(event.type):
            self.wake = True
            return True
        if self.wake and not AudioChunk.is_type(event.type) and not AudioStart.is_type(event.type) \
                and not AudioStop.is_type(event.type):
            self.dienst.sitzung._diag_ereignis(id(self), "ereignis:" + event.type)
        if Transcribe.is_type(event.type):
            t = Transcribe.from_event(event)
            self.sprache = t.language or "de"
            return True
        if AudioStart.is_type(event.type):
            s = AudioStart.from_event(event)
            self.rate, self.width, self.channels = s.rate, s.width, s.channels
            self.puffer = bytearray()
            if self.wake:
                if s.width != 2 or s.channels != 1:
                    _LOG.warning("Trainingsstream: nur 16-bit-Mono wird unterstützt (%d bit, %d Kanäle)",
                                 s.width * 8, s.channels)
                else:
                    self.dienst.sitzung.stream_beginnt(id(self), s.rate)
            return True
        if AudioChunk.is_type(event.type):
            c = AudioChunk.from_event(event)
            if self.wake:
                self.dienst.wake_audio.append((time.monotonic(), len(c.audio) / max(1, c.rate * c.width * c.channels)))
                self.dienst.sitzung.audio(id(self), c.audio, c.timestamp)
            else:
                self.puffer.extend(c.audio)
            return True
        if AudioStop.is_type(event.type) and self.wake:
            self.dienst.sitzung.stream_endet(id(self), "AudioStop")
            await self.write_event(NotDetected().event())
            return False
        if AudioStop.is_type(event.type):
            text = await self.dienst.verarbeiten(bytes(self.puffer), self.rate, self.width,
                                                 self.channels, self.sprache)
            await self.write_event(Transcript(text=text).event())
            self.puffer = bytearray()
            return False
        return True


# ----------------------------------------------------------------------------
# Start
# ----------------------------------------------------------------------------

def ist_eigene_stt(engine: str) -> bool:
    """Lauf eines Assistenten, dessen Spracherkennung dieses Add-on ist (unbekannt = ja)."""
    from ha import ist_eigene_entitaet
    return not engine or ist_eigene_entitaet(engine, "")


def _satz(t: str | None) -> str:
    """Text für den Vergleich Add-on ↔ Assist-Lauf: nur Buchstaben/Ziffern, klein."""
    import re
    return " ".join(re.sub(r"[^\wäöüß ]", " ", (t or "").lower()).split())


def traces_gefunden(bewertung: dict) -> bool:
    return "keine Automation gefunden" not in (bewertung.get("grund") or "") and \
        "nicht lesbar" not in (bewertung.get("grund") or "")


async def main() -> None:
    optionen = {}
    p = Path("/data/options.json")
    if p.exists():
        optionen = json.loads(p.read_text(encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if optionen.get("debug") else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    # gleiche Fehler aus der Ereignisschleife (z. B. „socket.accept() out of system resource“ tausendfach pro
    # Sekunde) höchstens einmal pro Minute protokollieren – sonst läuft das Protokoll von Docker über
    gedrosselt: dict[str, list] = {}

    def fehler_drosseln(loop, kontext):
        schluessel = str(kontext.get("message", ""))[:80]
        jetzt = time.monotonic()
        eintrag = gedrosselt.setdefault(schluessel, [0.0, 0])
        if jetzt - eintrag[0] >= 60:
            if eintrag[1]:
                _LOG.error("… %d weitere gleiche Fehler unterdrückt", eintrag[1])
            eintrag[0], eintrag[1] = jetzt, 0
            loop.default_exception_handler(kontext)
        else:
            eintrag[1] += 1
    asyncio.get_running_loop().set_exception_handler(fehler_drosseln)
    from diagnose import limit_anheben
    weich, hart = limit_anheben()
    _LOG.info("Limit offene Dateien: %s (hart %s)", weich, hart)

    from web import web_starten

    dienst = Dienst()
    info = wyoming_info()
    wyoming_uri = os.environ.get("WYOMING_URI", "tcp://0.0.0.0:10310")
    web_port = int(os.environ.get("WEB_PORT", "8099"))

    await web_starten(dienst, web_port)
    asyncio.create_task(dienst.hintergrund())
    asyncio.create_task(dienst.fd_wache())
    asyncio.create_task(dienst.verbindungen_aufraeumen())
    asyncio.create_task(dienst.drive_schleife())

    server = AsyncServer.from_uri(wyoming_uri)
    _LOG.info("STT-Korrektur %s bereit – Wyoming auf %s, Oberfläche auf Port %d",
              VERSION, wyoming_uri, web_port)

    # beim Stoppen des Add-ons sauber beenden
    stopp = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stopp.set)
        except NotImplementedError:
            pass
    server_task = asyncio.create_task(server.run(partial(WyomingHandler, dienst, info)))
    stopp_task = asyncio.create_task(stopp.wait())
    # Neuere Wyoming-Versionen fangen SIGTERM selbst ab und beenden server.run() –
    # daher auf beides warten
    await asyncio.wait({server_task, stopp_task}, return_when=asyncio.FIRST_COMPLETED)
    _LOG.info("Wird beendet")
    for t in (server_task, stopp_task):
        t.cancel()
    await dienst.ha.schliessen()
    await dienst.drive.schliessen()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
