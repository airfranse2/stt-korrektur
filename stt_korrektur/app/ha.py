"""Anbindung an Home Assistant über die Supervisor-API.

- listet die vorhandenen Spracherkennungen (stt.*)
- schickt Audio an die gewählte Spracherkennung (/api/stt/<entity>)
- sammelt bekannte Begriffe: Namen und Aliase freigegebener Entitäten,
  Bereiche, Wörter aus Sentence-Triggern und Custom Sentences
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

import aiohttp
import yaml

_LOG = logging.getLogger("stt_korrektur.ha")

EIGENER_NAME = "STT-Korrektur"


def _basis() -> tuple[str, str]:
    """REST-Basis-URL und Token (im Add-on über den Supervisor)."""
    url = os.environ.get("HA_URL", "http://supervisor/core").rstrip("/")
    token = os.environ.get("HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        # s6-overlay legt die Container-Umgebung hier ab, falls sie nicht vererbt wurde
        for pfad in ("/run/s6/container_environment/SUPERVISOR_TOKEN",
                     "/var/run/s6/container_environment/SUPERVISOR_TOKEN"):
            try:
                token = Path(pfad).read_text(encoding="utf-8").strip()
                if token:
                    break
            except OSError:
                pass
    if not token:
        _LOG.error("Kein Zugangsschlüssel für Home Assistant gefunden "
                   "(SUPERVISOR_TOKEN fehlt) – ist 'homeassistant_api: true' gesetzt?")
    else:
        _LOG.info("Zugangsschlüssel für Home Assistant gefunden")
    return url, token


def ist_eigene_entitaet(entity_id: str, name: str) -> bool:
    text = f"{entity_id} {name}".lower()
    return any(w in text for w in ("stt-korrektur", "stt_korrektur", "sprach-korrektur", "phonetik"))


class HomeAssistant:
    def __init__(self) -> None:
        self.url, self.token = _basis()
        self._session: aiohttp.ClientSession | None = None
        self.statistik: dict = {}
        self.herkunft: dict[str, list[str]] = {}   # Begriff → woher er stammt
        self.begriff_entitaeten: dict[str, set[str]] = {}   # Name/Alias → entity_ids
        self.begriff_aktionen: dict[str, set[str]] = {}     # Begriff → Aktionen seiner Automationen
        self.begriff_parameter: dict[str, set[str]] = {}    # Begriff → Parameterwörter seiner Automationen
        self.eigene_saetze: set[str] = set()                # Begriffe mit eigener Automation/eigenen Sätzen
        self.satz_vorlagen: list[tuple[str, set[str], set[str]]] = []   # (Vorlage, Aktionswörter, Parameter)
        self.farb_lichter: set[str] = set()

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=aiohttp.ClientTimeout(total=60),
            )
        return self._session

    async def schliessen(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ------------------------------------------------------------------ REST

    async def _get(self, pfad: str):
        s = await self.session()
        async with s.get(f"{self.url}/api/{pfad}") as r:
            r.raise_for_status()
            return await r.json()

    async def stt_anbieter(self) -> list[dict]:
        """Alle Spracherkennungen in HA (ohne dieses Add-on selbst)."""
        zustaende = await self._get("states")
        anbieter = []
        for z in zustaende:
            eid = z.get("entity_id", "")
            if not eid.startswith("stt."):
                continue
            name = (z.get("attributes") or {}).get("friendly_name") or eid
            if ist_eigene_entitaet(eid, name):
                continue
            anbieter.append({"entity_id": eid, "name": name})
        return sorted(anbieter, key=lambda a: a["name"].lower())

    async def stt_info(self, entity_id: str) -> dict:
        return await self._get(f"stt/{entity_id}")

    async def stt_erkennen(self, entity_id: str, audio: bytes, rate: int, width: int,
                           channels: int, sprache: str) -> str:
        """Schickt rohes PCM-Audio an eine Spracherkennung in HA, liefert den Text."""
        info = {}
        try:
            info = await self.stt_info(entity_id)
        except Exception as err:
            _LOG.debug("Keine Metadaten für %s: %s", entity_id, err)

        sprachen = info.get("languages") or []
        gewaehlt = sprache
        if sprachen and sprache not in sprachen:
            basis = sprache.split("-")[0].lower()
            passend = [s for s in sprachen if s.lower().split("-")[0] == basis]
            # bevorzugt de-AT, dann de-DE, dann irgendeine deutsche Variante
            for bevorzugt in (f"{basis}-AT", f"{basis}-DE", basis):
                if bevorzugt in passend:
                    gewaehlt = bevorzugt
                    break
            else:
                gewaehlt = passend[0] if passend else sprachen[0]

        kopf = (f"format=wav; codec=pcm; sample_rate={rate}; bit_rate={width * 8}; "
                f"channel={channels}; language={gewaehlt}")
        s = await self.session()
        async with s.post(f"{self.url}/api/stt/{entity_id}", data=audio,
                          headers={"X-Speech-Content": kopf}) as r:
            if r.status != 200:
                raise RuntimeError(f"Spracherkennung {entity_id} antwortet mit {r.status}: "
                                   f"{(await r.text())[:200]}")
            daten = await r.json()
        text = (daten.get("text") or "").strip()
        if daten.get("result") not in (None, "success") and not text:
            raise RuntimeError(f"Spracherkennung {entity_id} meldet „{daten.get('result')}“ "
                               "– Ursache steht im Home-Assistant-Protokoll "
                               "(Einstellungen → System → Protokolle)")
        return text

    # ------------------------------------------------------------ WebSocket

    async def _ws_befehle(self, befehle: list[dict]) -> list:
        """Führt mehrere WebSocket-Befehle aus, Ergebnisse in gleicher Reihenfolge."""
        s = await self.session()
        ws_url = self.url.replace("http", "ws", 1) + "/websocket"
        ergebnisse = []
        async with s.ws_connect(ws_url, heartbeat=30) as ws:
            msg = await ws.receive_json()
            if msg.get("type") != "auth_required":
                raise RuntimeError(f"Unerwartete Antwort: {msg}")
            await ws.send_json({"type": "auth", "access_token": self.token})
            msg = await ws.receive_json()
            if msg.get("type") != "auth_ok":
                raise RuntimeError("Anmeldung an Home Assistant fehlgeschlagen")
            for nr, befehl in enumerate(befehle, start=1):
                await ws.send_json({"id": nr, **befehl})
                while True:
                    antwort = await ws.receive_json()
                    if antwort.get("id") == nr and antwort.get("type") == "result":
                        ergebnisse.append(antwort.get("result") if antwort.get("success") else None)
                        if not antwort.get("success"):
                            _LOG.debug("WS-Befehl %s fehlgeschlagen: %s", befehl["type"],
                                       antwort.get("error"))
                        break
        return ergebnisse

    # -------------------------------------------------------------- Sprachsatelliten

    async def satelliten(self) -> list[dict]:
        """Alle Sprachsatelliten (assist_satellite.*) mit Name und Raum (Bereich in Home Assistant)."""
        ent, geraete, bereiche = await self._ws_befehle([
            {"type": "config/entity_registry/list"},
            {"type": "config/device_registry/list"},
            {"type": "config/area_registry/list"},
        ])
        bereich_name = {b["area_id"]: b.get("name", "") for b in bereiche or []}
        geraet = {g["id"]: g for g in geraete or []}
        namen = {}
        try:
            for z in await self._get("states"):
                if z["entity_id"].startswith("assist_satellite."):
                    namen[z["entity_id"]] = z.get("attributes", {}).get("friendly_name", "")
        except Exception:   # noqa: BLE001
            pass
        liste = []
        for e in ent or []:
            eid = e.get("entity_id", "")
            if not eid.startswith("assist_satellite.") or e.get("disabled_by"):
                continue
            g = geraet.get(e.get("device_id") or "", {})
            area = e.get("area_id") or g.get("area_id") or ""
            name = (g.get("name_by_user") or g.get("name") or e.get("name") or namen.get(eid)
                    or e.get("original_name") or eid)
            liste.append({"entity_id": eid, "name": name, "raum": bereich_name.get(area, ""),
                          "device_id": e.get("device_id") or ""})
        return sorted(liste, key=lambda x: x["name"].lower())

    async def pipeline_laeufe(self, seit_s: float = 120) -> list[dict]:
        """Letzte Assist-Läufe aller Pipelines: Satellit, Startzeit der Spracherkennung (UTC)
        und – sobald vorhanden – das Ergebnis (siehe `_lauf_auswerten`)."""
        from datetime import datetime, timedelta, timezone
        pipelines = (await self._ws_befehle([{"type": "assist_pipeline/pipeline/list"}]))[0] or {}
        ids = [p["id"] for p in pipelines.get("pipelines", [])]
        listen = await self._ws_befehle([{"type": "assist_pipeline/pipeline_debug/list", "pipeline_id": i}
                                         for i in ids])
        grenze = datetime.now(timezone.utc) - timedelta(seconds=seit_s)
        abfragen, schluessel = [], []
        for pid, lst in zip(ids, listen):
            for lauf in (lst or {}).get("pipeline_runs", []):
                try:
                    zeit = datetime.fromisoformat(lauf["timestamp"])
                except (KeyError, ValueError):
                    continue
                if zeit.tzinfo is None:
                    zeit = zeit.replace(tzinfo=timezone.utc)
                if zeit >= grenze:
                    abfragen.append({"type": "assist_pipeline/pipeline_debug/get", "pipeline_id": pid,
                                     "pipeline_run_id": lauf["pipeline_run_id"]})
                    schluessel.append((pid, lauf["pipeline_run_id"]))
        ergebnis = []
        for (pid, rid), daten in zip(schluessel, await self._ws_befehle(abfragen) if abfragen else []):
            lauf = _lauf_auswerten(daten)
            if lauf["stt_start"] is not None:
                ergebnis.append({"lauf": rid, "pipeline": pid, **lauf})
        return ergebnis

    async def automation_ablaeufe(self, von, bis) -> list[dict]:
        """Automation-Traces, die zwischen `von` und `bis` (UTC) gestartet wurden – mit Name."""
        from datetime import datetime, timezone
        traces, zustaende = await self._ws_befehle([{"type": "trace/list", "domain": "automation"}]), None
        traces = traces[0] or []
        treffer = []
        for t in traces:
            try:
                start = datetime.fromisoformat(((t.get("timestamp") or {}).get("start") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if von <= start <= bis:
                treffer.append({**t, "_start": start})
        if treffer:
            zustaende = await self._get("states")
            namen = {(z.get("attributes") or {}).get("id"): ((z.get("attributes") or {}).get("friendly_name")
                                                            or z["entity_id"])
                     for z in zustaende if z["entity_id"].startswith("automation.")}
            for t in treffer:
                t["name"] = namen.get(t.get("item_id"), t.get("item_id", ""))
        return treffer

    # -------------------------------------------------------------- Begriffe

    async def begriffe_sammeln(self, config_pfad: Path | None = None) -> dict[str, list[str]]:
        """Liefert bekannte Begriffe nach Herkunft gruppiert."""
        quellen: dict[str, set[str]] = {
            "Entitäten": set(), "Aliase": set(), "Bereiche": set(),
            "Automationen": set(), "Eigene Sätze": set(), "Aktionswörter": set(),
        }

        zustaende = await self._get("states")
        namen = {z["entity_id"]: (z.get("attributes") or {}).get("friendly_name")
                 for z in zustaende}
        # Lichter, die Farben können (für Farbsätze im Training)
        self.farb_lichter = {z["entity_id"] for z in zustaende if z["entity_id"].startswith("light.")
                             and set((z.get("attributes") or {}).get("supported_color_modes") or [])
                             & {"hs", "rgb", "rgbw", "rgbww", "xy"}}

        exp, reg, bereiche = await self._ws_befehle([
            {"type": "homeassistant/expose_entity/list"},
            {"type": "config/entity_registry/list"},
            {"type": "config/area_registry/list"},
        ])

        freigegeben = _freigegebene(exp)
        # nur aktive Entitäten: deaktivierte oder verwaiste haben keinen Zustand
        # in /api/states bzw. sind im Register als deaktiviert markiert
        deaktiviert = {e["entity_id"] for e in (reg or [])
                       if e.get("entity_id") and e.get("disabled_by")}
        aktiv = (freigegeben & set(namen)) - deaktiviert
        uebersprungen = len(freigegeben - aktiv)
        freigegeben = aktiv
        if uebersprungen:
            _LOG.info("Übersprungen: %d freigegebene, aber deaktivierte/verwaiste Entitäten",
                      uebersprungen)
        je_typ: dict[str, int] = {}
        for eid in freigegeben:
            je_typ[eid.split(".")[0]] = je_typ.get(eid.split(".")[0], 0) + 1
        self.statistik = {"entitaeten_gesamt": len(namen), "freigegeben": len(freigegeben),
                          "freigabeliste_ok": exp is not None, "uebersprungen": uebersprungen,
                          "je_typ": je_typ}
        if exp is None:
            _LOG.error("Freigabeliste für Sprachassistenten nicht lesbar – "
                       "es werden KEINE Entitätsnamen/Aliase verwendet")
        _LOG.info("Für Assist freigegeben: %d von %d Entitäten", len(freigegeben), len(namen))

        herkunft: dict[str, list[str]] = {}
        begriff_entitaeten: dict[str, set[str]] = {}
        begriff_aktionen: dict[str, set[str]] = {}   # Begriff aus Trigger → dort gültige Aktionen
        begriff_parameter: dict[str, set[str]] = {}  # Begriff aus Trigger → Parameterwörter (z. B. Farben)
        eigene_saetze: set[str] = set()   # Begriffe aus aktiven Sentence-Triggern und Custom Sentences
        satz_vorlagen: list[tuple[str, set[str], set[str]]] = []

        def merken(gruppe: str, begriff: str, quelle: str) -> None:
            begriff = (begriff or "").strip()
            if not begriff:
                return
            quellen[gruppe].add(begriff)
            # Herkunft von Aktionswörtern getrennt führen, damit z. B. "auf" als Schaltwort
            # nicht die Stellen anzeigt, an denen es nur als Präposition vorkommt
            schluessel = f"Aktion:{begriff}" if gruppe == "Aktionswörter" else begriff
            liste = herkunft.setdefault(schluessel, [])
            if quelle not in liste and len(liste) < 8:
                liste.append(quelle)

        def name_merken(eid: str, name: str) -> None:
            if name:
                merken("Entitäten", name, f"Name von {eid}")
                begriff_entitaeten.setdefault(name, set()).add(eid)

        im_register: set[str] = set()
        # Aliase stehen im erweiterten Registereintrag
        reg_ids = [e["entity_id"] for e in (reg or []) if e.get("entity_id") in freigegeben]
        for i in range(0, len(reg_ids), 100):
            teil = reg_ids[i:i + 100]
            (eintraege,) = await self._ws_befehle(
                [{"type": "config/entity_registry/get_entries", "entity_ids": teil}])
            for eintrag in (eintraege or {}).values():
                if not eintrag:
                    continue
                eid = eintrag.get("entity_id", "")
                if eid not in freigegeben or eintrag.get("disabled_by"):
                    continue
                im_register.add(eid)
                aliase = list(eintrag.get("aliases") or [])
                for alias in aliase:
                    if alias:
                        merken("Aliase", alias, f"Alias von {eid}")
                        begriff_entitaeten.setdefault(alias, set()).add(eid)
                # Den Namen versteht Assist nur, wenn es keine Aliase gibt oder der Schalter
                # „Standardname … als Alias verwenden“ an ist (im Register als leerer Alias/None)
                if not aliase or any(a is None for a in aliase):
                    name_merken(eid, eintrag.get("name") or namen.get(eid, ""))
        for eid in sorted(freigegeben - im_register):   # Entitäten ohne Registereintrag
            name_merken(eid, namen.get(eid, ""))

        for b in bereiche or []:
            if b.get("name"):
                merken("Bereiche", b["name"], "Bereich")
            for alias in b.get("aliases") or []:
                merken("Bereiche", alias, f"Alias von Bereich „{b.get('name', '')}“")

        # Sentence-Trigger aus Automationen
        for z in zustaende:
            if not z["entity_id"].startswith("automation."):
                continue
            if z.get("state") != "on":
                continue  # ausgeschaltete Automationen reagieren auf keine Sätze
            attr = z.get("attributes") or {}
            auto_id = attr.get("id")
            if not auto_id:
                continue
            try:
                konfig = await self._get(f"config/automation/config/{auto_id}")
            except Exception:
                continue
            auto_name = attr.get("friendly_name") or z["entity_id"]
            for satz in saetze_aus_automation(konfig):
                kurz = satz if len(satz) <= 100 else satz[:97] + "…"
                for wort in woerter_aus_vorlage(satz):
                    merken("Automationen", wort, f"Automation „{auto_name}“: {kurz}")
                    eigene_saetze.add(wort)
                for wort in aktionen_aus_vorlage(satz):
                    merken("Aktionswörter", wort, f"Automation „{auto_name}“: {kurz}")
            # Schaltwörter aus den Templates der Aktionen, z. B. search('\\b(aus|ab|ausschalten)')
            saetze = saetze_aus_automation(konfig)
            if saetze:
                vorlagen_aktionen = aktionen_aus_templates(konfig.get("actions") or konfig.get("action"))
                for wort in vorlagen_aktionen:
                    merken("Aktionswörter", wort, f"Automation „{auto_name}“: Template in den Aktionen")
                # was diese Automation für ihre Gerätenamen als Aktion versteht
                auto_aktionen = set(vorlagen_aktionen)
                for satz in saetze:
                    auto_aktionen |= aktionen_aus_vorlage(satz)
                params = parameter_aus_aktionen(konfig.get("actions") or konfig.get("action"))
                for satz in saetze:
                    satz_vorlagen.append((satz, set(auto_aktionen), set(params),
                                          f"Automation „{auto_name}“ ({z['entity_id']}, aktiv)"))
                for satz in saetze:
                    for wort in woerter_aus_vorlage(satz):
                        if auto_aktionen:
                            begriff_aktionen.setdefault(wort, set()).update(auto_aktionen)
                        if params:
                            begriff_parameter.setdefault(wort, set()).update(params)

        # Custom Sentences (falls der Konfigurationsordner eingebunden ist)
        if config_pfad and (config_pfad / "custom_sentences").is_dir():
            for datei in (config_pfad / "custom_sentences").rglob("*.yaml"):
                try:
                    daten = yaml.safe_load(datei.read_text(encoding="utf-8")) or {}
                except Exception as err:
                    _LOG.warning("Kann %s nicht lesen: %s", datei, err)
                    continue
                for vorlage in _vorlagen_aus_custom_sentences(daten):
                    satz_vorlagen.append((vorlage, aktionen_aus_vorlage(vorlage), set(),
                                          f"Eigene Sätze (custom_sentences/{datei.name})"))
                    kurz = vorlage if len(vorlage) <= 100 else vorlage[:97] + "…"
                    for wort in woerter_aus_vorlage(vorlage):
                        merken("Eigene Sätze", wort, f"Eigene Sätze ({datei.name}): {kurz}")
                        eigene_saetze.add(wort)
                    for wort in aktionen_aus_vorlage(vorlage):
                        merken("Aktionswörter", wort, f"Eigene Sätze ({datei.name}): {kurz}")

        # Sentence-Nodes aus Node-RED (aktive Nodes in aktiven Flows)
        for flow, node, saetze in nodered_saetze(nodered_ordner(config_pfad)):
            herkunft_nr = f"Node-RED „{flow}: {node}“ (Sentence-Node, aktiv)"
            for satz in saetze:
                satz_vorlagen.append((satz, aktionen_aus_vorlage(satz), set(), herkunft_nr))
                kurz = satz if len(satz) <= 100 else satz[:97] + "…"
                for wort in woerter_aus_vorlage(satz):
                    merken("Automationen", wort, f"Node-RED „{flow}: {node}“: {kurz}")
                    eigene_saetze.add(wort)
                for wort in aktionen_aus_vorlage(satz):
                    merken("Aktionswörter", wort, f"Node-RED „{flow}: {node}“: {kurz}")

        # Grundwortschatz an Schaltwörtern, der immer gilt
        for wort in BASIS_AKTIONEN:
            merken("Aktionswörter", wort, "Grundwortschatz des Add-ons")

        self.herkunft = herkunft
        self.begriff_entitaeten = begriff_entitaeten
        self.begriff_aktionen = begriff_aktionen
        self.begriff_parameter = begriff_parameter
        self.eigene_saetze = eigene_saetze
        self.satz_vorlagen = satz_vorlagen
        return {k: sorted(v, key=str.lower) for k, v in quellen.items()}


def _freigegebene(exp) -> set[str]:
    """Entitäten, die für den Sprachassistenten (conversation) freigegeben sind."""
    freigegeben: set[str] = set()
    if not exp:
        return freigegeben
    eintraege = exp.get("exposed_entities", exp) if isinstance(exp, dict) else exp
    if isinstance(eintraege, dict):
        for eid, assistenten in eintraege.items():
            if isinstance(assistenten, dict) and assistenten.get("conversation") is True:
                freigegeben.add(eid)
    elif isinstance(eintraege, list):
        for e in eintraege:
            if isinstance(e, dict) and e.get("conversation") is True and e.get("entity_id"):
                freigegeben.add(e["entity_id"])
    return freigegeben


# ----------------------------------------------------------------------------
# Hilfsfunktionen für Satzvorlagen
# ----------------------------------------------------------------------------

def nodered_ordner(config_pfad: Path | None) -> list[Path]:
    """Wo das Node-RED-Add-on seine Flows ablegt: neu unter /addon_configs/<…>_nodered,
    früher unter <HA-Konfiguration>/node-red."""
    ordner = [Path(p) for p in os.environ.get("NODERED_DIRS", "").split(":") if p]
    if not ordner:
        basis = Path(os.environ.get("ADDON_CONFIGS_DIR", "/addon_configs"))
        if basis.is_dir():
            ordner += sorted(p for p in basis.iterdir() if p.is_dir() and "nodered" in p.name.lower().replace("-", ""))
        if config_pfad:
            ordner.append(config_pfad / "node-red")
    return [o for o in ordner if o.is_dir()]


def nodered_saetze(ordner: list[Path]) -> list[tuple[str, str, list[str]]]:
    """(Flow, Node-Name, Sätze) aller aktiven Sentence-Nodes (node-red-contrib-home-assistant-websocket).
    Inaktiv: Node deaktiviert („d“) oder sein Flow-Tab deaktiviert."""
    import json as _json
    ergebnis: list[tuple[str, str, list[str]]] = []
    gesehen: set[str] = set()
    for o in ordner:
        dateien = [d for d in list(o.glob("flows*.json")) + list(o.glob("projects/*/flows*.json"))
                   if "_cred" not in d.name and not d.name.startswith(".")]
        for datei in dateien:
            try:
                nodes = _json.loads(datei.read_text(encoding="utf-8"))
            except Exception as err:   # noqa: BLE001
                _LOG.warning("Node-RED-Flows %s nicht lesbar: %s", datei, err)
                continue
            if isinstance(nodes, dict):
                nodes = nodes.get("flows") or []
            tabs = {n.get("id"): n for n in nodes if isinstance(n, dict) and n.get("type") in ("tab", "subflow")}
            for n in nodes:
                if not isinstance(n, dict) or n.get("type") != "ha-sentence" or n.get("d"):
                    continue
                tab = tabs.get(n.get("z")) or {}
                if tab.get("disabled"):
                    continue
                saetze = [str(x).strip() for x in (n.get("sentences") or []) if str(x).strip()]
                if not saetze or n.get("id") in gesehen:
                    continue
                gesehen.add(n.get("id"))
                ergebnis.append((tab.get("label") or tab.get("name") or "Flow", n.get("name") or "Sentence", saetze))
    if ergebnis:
        _LOG.info("Node-RED: %d aktive Sentence-Nodes mit %d Sätzen", len(ergebnis), sum(len(x[2]) for x in ergebnis))
    return ergebnis


def saetze_aus_automation(konfig: dict) -> list[str]:
    saetze: list[str] = []
    trigger = konfig.get("triggers") or konfig.get("trigger") or []
    if isinstance(trigger, dict):
        trigger = [trigger]
    for t in trigger:
        if not isinstance(t, dict):
            continue
        art = t.get("trigger") or t.get("platform")
        if art != "conversation":
            continue
        befehl = t.get("command")
        if isinstance(befehl, str):
            saetze.append(befehl)
        elif isinstance(befehl, list):
            saetze.extend(str(b) for b in befehl)
    return saetze


def woerter_aus_vorlage(vorlage: str) -> set[str]:
    """Holt Begriffe aus einer Satzvorlage wie
    "[schalte] [das] (Couchlicht|Couch Licht) {aktion}".

    Alternativen in (...|...) bzw. [...] werden nur als GANZE Wortgruppe
    übernommen ("Couch Licht", nicht "Couch" und "Licht" einzeln) – sonst
    würden Bruchstücke wie "schlicht" aus "Äste schlicht" zu bekannten Begriffen.
    Wörter außerhalb von Klammern werden einzeln übernommen.
    """
    rest = re.sub(r"\{[^}]*\}", " ", vorlage)
    rest = re.sub(r"<[^>]*>", " ", rest)
    begriffe: set[str] = set()
    innerste = re.compile(r"[\(\[]([^\(\)\[\]]*)[\)\]]")
    for _ in range(10):  # verschachtelte Klammern von innen nach außen auflösen
        gruppen = innerste.findall(rest)
        if not gruppen:
            break
        for gruppe in gruppen:
            for alt in gruppe.split("|"):
                alt = " ".join(alt.split()).strip(".,!?;:\"'")
                if alt and len(alt.split()) <= 3:
                    begriffe.add(alt)
        rest = innerste.sub(" ", rest)
    for wort in re.split(r"[\s\(\)\[\]\|]+", rest):
        wort = wort.strip(".,!?;:\"'")
        if wort:
            begriffe.add(wort)
    return begriffe


BASIS_AKTIONEN = ["ein", "an", "einschalten", "anschalten", "aus", "ab", "ausschalten",
                  "auf", "zu", "öffnen", "schließen", "hoch", "runter", "stopp"]


# Nur diese Wörter sind eindeutig Schaltwörter. "an", "auf", "zu", "hoch", "ab" sind auch
# Präpositionen/Adverbien ("[auf|in]", "wie hoch ist") und lösen daher keine Gruppe aus.
EINDEUTIGE_AKTIONEN = {"ein", "einschalten", "anschalten", "aus", "ausschalten",
                       "öffnen", "schließen", "aktivieren", "deaktivieren"}
# Wörter, die nie als Schaltwort gelten
KEINE_AKTIONEN = {"in", "im", "ins", "am", "um", "bei", "beim", "mit", "von", "vom", "zum",
                  "zur", "der", "die", "das", "den", "dem", "es", "ist", "wie", "was",
                  "warm", "kalt", "bitte", "mal"}


def aktionen_aus_vorlage(vorlage: str) -> set[str]:
    """Schaltwörter aus einer Satzvorlage: alle Alternativen einer Klammergruppe,
    in der mindestens ein eindeutiges Schaltwort steht, z. B. (ein|an|einschalten)."""
    rest = re.sub(r"\{[^}]*\}", " ", vorlage)
    gefunden: set[str] = set()
    for gruppe in re.findall(r"[\(\[]([^\(\)\[\]]*)[\)\]]", rest):
        alts = [" ".join(a.split()) for a in gruppe.split("|") if a.strip()]
        if any(a.lower() in EINDEUTIGE_AKTIONEN for a in alts):
            gefunden.update(a for a in alts
                            if len(a.split()) == 1 and a.lower() not in KEINE_AKTIONEN)
    return gefunden


_TEMPLATE_SUCHE = re.compile(
    r"(?:search|match|regex_search|regex_match|regex_findall)\(\s*['\"](.+?)['\"]\s*[,)]", re.S)
_ALTERNATIVEN = re.compile(r"\(([^()]*\|[^()]*)\)")


def _alle_texte(wert):
    if isinstance(wert, str):
        yield wert
    elif isinstance(wert, dict):
        for v in wert.values():
            yield from _alle_texte(v)
    elif isinstance(wert, list):
        for v in wert:
            yield from _alle_texte(v)


def aktionen_aus_templates(aktionen) -> set[str]:
    """Schaltwörter aus Mustern wie search('\\b(ein|an|einschalten)') in den Aktionen.

    Übernommen werden nur Alternativgruppen, die ein eindeutiges Schaltwort enthalten.
    """
    gefunden: set[str] = set()
    for text in _alle_texte(aktionen):
        if "search" not in text and "match" not in text:
            continue
        for muster in _TEMPLATE_SUCHE.findall(text):
            for gruppe in _ALTERNATIVEN.findall(muster):
                alts = [re.sub(r"\\[bBsSwW]|[\^$?*+]", "", a).strip() for a in gruppe.split("|")]
                woerter = [a for a in alts if re.fullmatch(r"[A-Za-zÄÖÜäöüß]+", a)]
                if any(w.lower() in EINDEUTIGE_AKTIONEN for w in woerter):
                    gefunden.update(w for w in woerter if w.lower() not in KEINE_AKTIONEN)
    return gefunden


_WORT = re.compile(r"[A-Za-zÄÖÜäöüß]{3,}")
_ZITAT = re.compile(r"""['"]([A-Za-zÄÖÜäöüß]{3,})['"]""")


def parameter_aus_aktionen(aktionen) -> set[str]:
    """Wörter, die eine Automation neben Schaltwörtern versteht, z. B. Farben.

    - Schlüssel von Tabellen in 'variables' (farben: {rot: …, blau: …})
    - Wörter in Anführungszeichen in Templates ('standard' in text)
    """
    gefunden: set[str] = set()

    def tabellen(wert, tiefe):
        if isinstance(wert, dict):
            for k, v in wert.items():
                if tiefe >= 1 and isinstance(k, str) and _WORT.fullmatch(k):
                    gefunden.add(k)
                tabellen(v, tiefe + 1)
        elif isinstance(wert, list):
            for v in wert:
                tabellen(v, tiefe)

    def durchsuchen(wert):
        if isinstance(wert, dict):
            for k, v in wert.items():
                if k == "variables" and isinstance(v, dict):
                    for inhalt in v.values():
                        tabellen(inhalt, 1)
                durchsuchen(v)
        elif isinstance(wert, list):
            for v in wert:
                durchsuchen(v)
        elif isinstance(wert, str) and "{" in wert:
            gefunden.update(_ZITAT.findall(wert))

    durchsuchen(aktionen)
    return gefunden


def _vorlagen_aus_custom_sentences(daten: dict) -> list[str]:
    vorlagen: list[str] = []
    for intent in (daten.get("intents") or {}).values():
        for block in (intent or {}).get("data") or []:
            vorlagen.extend(str(s) for s in (block or {}).get("sentences") or [])
    for liste in (daten.get("lists") or {}).values():
        for wert in (liste or {}).get("values") or []:
            if isinstance(wert, dict):
                vorlagen.append(str(wert.get("in", "")))
            else:
                vorlagen.append(str(wert))
    for regel in (daten.get("expansion_rules") or {}).values():
        vorlagen.append(str(regel))
    return vorlagen


# ------------------------------------------------------------------ Pipeline-Ergebnis

# Fehlercodes der Gesprächsverarbeitung → Ergebnis
_INTENT_CODES = {
    "no_intent_match": ("nicht_verstanden", "Satz nicht verstanden"),
    "no_valid_targets": ("nicht_verstanden", "Gerät oder Bereich nicht gefunden"),
    "failed_to_handle": ("fehler", "Ausführung fehlgeschlagen"),
    "unknown": ("fehler", "Unbekannter Fehler"),
}


def _lauf_auswerten(daten: dict | None) -> dict:
    """Liest aus einem Assist-Lauf (pipeline_debug/get) Satellit, Zeiten und das Ergebnis.

    ergebnis:
      ausgefuehrt       – Gerät geschaltet oder Frage beantwortet
      automation        – nur Satz-Auslöser einer Automation (z. B. Antwort „Fertig“) → Trace prüfen
      nicht_verstanden  – kein passender Satz / Gerät nicht gefunden
      ohne_wirkung      – alle Ziele fehlgeschlagen
      fehler            – Fehler in der Pipeline
      ""                – Lauf noch nicht fertig
    """
    from datetime import datetime
    erg = {"satellit": "", "stt_start": None, "intent_start": None, "intent_ende": None,
           "fertig": False, "ergebnis": "", "grund": "", "antwort": "", "eingabe": "",
           "geschaltet": [], "fehlgeschlagen": [], "lokal": None, "stt_text": None, "stt_engine": ""}

    def zeit(ev):
        try:
            return datetime.fromisoformat(ev["timestamp"])
        except (KeyError, ValueError, TypeError):
            return None

    for ev in (daten or {}).get("events", []):
        typ, d = ev.get("type"), ev.get("data") or {}
        if typ == "run-start":
            erg["satellit"] = d.get("satellite_id") or d.get("device_id") or ""
        elif typ == "stt-start" and erg["stt_start"] is None:
            erg["stt_start"] = zeit(ev)
            erg["stt_engine"] = d.get("engine") or ""
        elif typ == "stt-end":
            erg["stt_text"] = ((d.get("stt_output") or {}).get("text") or "").strip()
        elif typ == "intent-start":
            erg["intent_start"] = zeit(ev)
            erg["eingabe"] = d.get("intent_input") or ""
        elif typ == "intent-end":
            erg["intent_ende"] = zeit(ev)
            erg["lokal"] = d.get("processed_locally")
            antwort = ((d.get("intent_output") or {}).get("response")) or {}
            erg["antwort"] = (((antwort.get("speech") or {}).get("plain") or {}).get("speech") or "").strip()
            rd = antwort.get("data") or {}
            art = antwort.get("response_type")
            erg["geschaltet"] = [z.get("name") or z.get("id") for z in rd.get("success") or []]
            erg["fehlgeschlagen"] = [z.get("name") or z.get("id") for z in rd.get("failed") or []]
            if art == "error":
                code = rd.get("code") or "unknown"
                erg["ergebnis"], erg["grund"] = _INTENT_CODES.get(code, ("fehler", code))
            elif art == "query_answer":
                erg["ergebnis"], erg["grund"] = "ausgefuehrt", "Frage beantwortet"
            elif erg["fehlgeschlagen"] and not erg["geschaltet"]:
                erg["ergebnis"] = "ohne_wirkung"
                erg["grund"] = "fehlgeschlagen: " + ", ".join(map(str, erg["fehlgeschlagen"]))
            elif erg["geschaltet"]:
                erg["ergebnis"] = "ausgefuehrt"
                erg["grund"] = ", ".join(map(str, erg["geschaltet"]))
                if erg["fehlgeschlagen"]:
                    erg["grund"] += " (fehlgeschlagen: " + ", ".join(map(str, erg["fehlgeschlagen"])) + ")"
            else:
                # keine Ziele: typisch für Satz-Auslöser in Automationen („Fertig“) – Trace prüfen
                erg["ergebnis"] = "automation"
        elif typ == "error":
            if not erg["ergebnis"] or erg["ergebnis"] == "automation":
                code = d.get("code") or ""
                erg["ergebnis"] = "nicht_verstanden" if code.startswith("stt-no-text") else "fehler"
                erg["grund"] = d.get("message") or code
            erg["fertig"] = True
        elif typ == "run-end":
            erg["fertig"] = True
    if erg["intent_ende"] is not None:
        erg["fertig"] = True
    return erg


def automation_bewerten(traces: list[dict], text: str = "") -> dict:
    """Wählt aus den Traces im Zeitfenster die Automation mit Satz-Auslöser und bewertet ihren Ablauf."""
    import re
    if not traces:
        return {"ergebnis": "unklar", "grund": "keine Automation gefunden"}

    def norm(t):
        return re.sub(r"[^a-z0-9äöüß ]", "", (t or "").lower())

    def punkte(t):
        ausl = (t.get("trigger") or "").lower()
        p = 0
        if any(w in ausl for w in ("sentence", "conversation", "satz", "gespräch")):
            p += 2
        if text and len(norm(text)) >= 4 and norm(text) in norm(ausl):
            p += 3
        return p

    t = max(traces, key=lambda t: (punkte(t), -t["_start"].timestamp()))
    if punkte(t) == 0 and len(traces) > 1:
        return {"ergebnis": "unklar", "grund": "mehrere Automationen gleichzeitig, keine eindeutig per Satz ausgelöst"}
    ablauf = t.get("script_execution") or ""
    name = t.get("name") or t.get("item_id") or "Automation"
    erg = _automation_ablauf(t, ablauf, name)
    erg["run_id"] = t.get("run_id", "")
    if punkte(t) == 0:
        erg["grund"] += " (nur über die Uhrzeit zugeordnet)"
    return erg


def _automation_ablauf(t: dict, ablauf: str, name: str) -> dict:
    if ablauf in ("finished", "running", "") and not t.get("error"):
        return {"ergebnis": "ausgefuehrt", "grund": f"Automation „{name}“ ausgeführt", "automation": name}
    if ablauf.startswith("failed_conditions"):
        return {"ergebnis": "ohne_wirkung", "grund": f"Automation „{name}“: Bedingung nicht erfüllt",
                "automation": name}
    if ablauf in ("failed_single", "failed_max_runs"):
        return {"ergebnis": "ohne_wirkung", "grund": f"Automation „{name}“ lief schon (Modus single/max)",
                "automation": name}
    fehler = t.get("error") or ablauf
    return {"ergebnis": "fehler", "grund": f"Automation „{name}“: {fehler}", "automation": name}
