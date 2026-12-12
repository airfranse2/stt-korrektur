"""Trainingssätze für Geräte: natürliche Satzmuster, geprüft gegen die Home-Assistant-Intents.

Die offiziellen Intents (github.com/home-assistant/intents) sind dafür gebaut, auch schlampig
gesprochene Sätze zu verstehen – zum Erzeugen von Sätzen taugen sie nicht. Deshalb:
  • die Sätze kommen aus eigenen, natürlichen Mustern (und aus deinen eigenen Formulierungen),
  • die Intents prüfen jeden Satz: was Home Assistant nicht oder falsch versteht, fliegt raus.
"""
from __future__ import annotations

import io
import json
import logging
import random
import re
import time
import zipfile
from pathlib import Path

_LOG = logging.getLogger("stt_korrektur.satzbau")

PYPI = "https://pypi.org/pypi/home-assistant-intents"
CORE_CONSTRAINTS = "https://raw.githubusercontent.com/home-assistant/core/{version}/homeassistant/package_constraints.txt"
STANDARD_URL = "https://github.com/home-assistant/intents"

# ------------------------------------------------------------------ Artikel

# Das Genus richtet sich nach dem Grundwort (Steh|lampe → die, Gang|licht → das)
ARTIKEL_ENDUNGEN = [
    ("beleuchtung", "die"), ("lampe", "die"), ("leuchte", "die"), ("birne", "die"), ("lichterkette", "die"),
    ("kette", "die"), ("steckdose", "die"), ("dose", "die"), ("deko", "die"), ("pumpe", "die"),
    ("maschine", "die"), ("heizung", "die"), ("anlage", "die"), ("box", "die"), ("markise", "die"),
    ("jalousie", "die"), ("tür", "die"), ("led", "die"), ("strip", "der"), ("streifen", "der"),
    ("licht", "das"), ("rollo", "das"), ("radio", "das"), ("gerät", "das"),
    ("rollladen", "der"), ("rolladen", "der"), ("schalter", "der"), ("fernseher", "der"),
    ("ventilator", "der"), ("drucker", "der"), ("strahler", "der"), ("spot", "der"), ("kocher", "der"),
    ("verstärker", "der"), ("lüfter", "der"), ("plug", "der"), ("stecker", "der"),
]
ARTIKEL_WOERTER = {"der", "die", "das", "dem", "den", "des"}


def artikel(name: str) -> str:
    """„die“/„das“/„der“ für einen Gerätenamen – leer, wenn unklar (dann ohne Artikel)."""
    w = name.split()
    if not w:
        return ""
    # nachgestellter Raum („Rollladen Küche“, „Terrassenlicht Wohnzimmer“) → auch das erste Wort prüfen
    for k in (w[-1].lower(), w[0].lower()):
        for endung, art in ARTIKEL_ENDUNGEN:
            if k.endswith(endung):
                return art
    return ""


def formen(name: str) -> dict[str, str]:
    """{n}: Name, {a}: Akkusativ, {nom}: Nominativ, {dat}: „von …“ (Dativ)."""
    art = artikel(name)
    if not art:
        return {"n": name, "a": name, "nom": name, "dat": f"von {name}"}
    akk = "den" if art == "der" else art
    dat = f"von der {name}" if art == "die" else f"vom {name}"
    return {"n": name, "a": f"{akk} {name}", "nom": f"{art} {name}", "dat": dat}


# ------------------------------------------------------------------ Satzmuster

# (Muster, erwarteter Intent). Österreichisch übliche Formen („aufdrehen“, „abdrehen“) sind dabei.
MUSTER: dict[str, list[tuple[str, str]]] = {
    "schalten": [
        ("{n} an", "HassTurnOn"), ("{n} ein", "HassTurnOn"), ("{n} einschalten", "HassTurnOn"),
        ("{n} anschalten", "HassTurnOn"), ("schalte {a} ein", "HassTurnOn"), ("schalte {a} an", "HassTurnOn"),
        ("schalte bitte {a} ein", "HassTurnOn"), ("mach {a} an", "HassTurnOn"),
        ("mach bitte {a} an", "HassTurnOn"), ("mach mal {a} an", "HassTurnOn"),
        ("{a} einschalten", "HassTurnOn"), ("{a} bitte einschalten", "HassTurnOn"),
        ("kannst du {a} einschalten", "HassTurnOn"), ("aktiviere {a}", "HassTurnOn"),
        ("{n} aus", "HassTurnOff"), ("{n} ausschalten", "HassTurnOff"), ("{n} abschalten", "HassTurnOff"),
        ("schalte {a} aus", "HassTurnOff"), ("schalte {a} ab", "HassTurnOff"),
        ("schalte bitte {a} aus", "HassTurnOff"), ("mach {a} aus", "HassTurnOff"),
        ("mach bitte {a} aus", "HassTurnOff"), ("mach mal {a} aus", "HassTurnOff"),
        ("{a} ausschalten", "HassTurnOff"), ("{a} bitte ausschalten", "HassTurnOff"),
        ("kannst du {a} ausschalten", "HassTurnOff"), ("deaktiviere {a}", "HassTurnOff"),
        ("ist {nom} an", "HassGetState"), ("ist {nom} eingeschaltet", "HassGetState"),
        ("ist {nom} aus", "HassGetState"), ("ist {nom} ausgeschaltet", "HassGetState"),
    ],
    "licht": [
        ("dreh {a} auf", "HassTurnOn"), ("{a} aufdrehen", "HassTurnOn"),
        ("dreh {a} ab", "HassTurnOff"), ("{a} abdrehen", "HassTurnOff"),
        ("dimme {a} auf 50 Prozent", "HassLightSet"), ("dimme {a} auf 20 Prozent", "HassLightSet"),
        ("{n} auf 70 Prozent", "HassLightSet"), ("{a} auf 30 Prozent dimmen", "HassLightSet"),
        ("stelle die Helligkeit {dat} auf 40 Prozent", "HassLightSet"),
        ("setze die Helligkeit {dat} auf 100 Prozent", "HassLightSet"),
    ],
    "farbe": [   # nur für Lichter, die Farben können; {farbe} wird mit verschiedenen Farben gefüllt
        ("{n} {farbe}", "HassLightSet#farbe"), ("{n} auf {farbe}", "HassLightSet#farbe"),
        ("stelle {a} auf {farbe}", "HassLightSet#farbe"), ("setze {a} auf {farbe}", "HassLightSet#farbe"),
        ("schalte {a} auf {farbe}", "HassLightSet#farbe"), ("mach {a} {farbe}", "HassLightSet#farbe"),
        ("färbe {a} {farbe}", "HassLightSet#farbe"), ("stelle die Farbe {dat} auf {farbe}", "HassLightSet#farbe"),
        ("ändere die Farbe {dat} auf {farbe}", "HassLightSet#farbe"),
    ],
    "cover": [
        ("öffne {a}", "HassTurnOn"), ("{n} öffnen", "HassTurnOn"), ("{n} hoch", "HassTurnOn"),
        ("fahre {a} hoch", "HassTurnOn"), ("{a} hochfahren", "HassTurnOn"), ("mach {a} auf", "HassTurnOn"),
        ("{a} bitte öffnen", "HassTurnOn"),
        ("schließe {a}", "HassTurnOff"), ("{n} schließen", "HassTurnOff"), ("{n} runter", "HassTurnOff"),
        ("fahre {a} runter", "HassTurnOff"), ("{a} runterfahren", "HassTurnOff"), ("mach {a} zu", "HassTurnOff"),
        ("{a} bitte schließen", "HassTurnOff"),
        ("stelle {a} auf 50 Prozent", "HassSetPosition"), ("{n} auf 30 Prozent", "HassSetPosition"),
        ("fahre {a} auf 70 Prozent", "HassSetPosition"),
        ("ist {nom} offen", "HassGetState"), ("ist {nom} geschlossen", "HassGetState"),
    ],
}
# Steuerwörter, die man abwählen kann – Sätze mit abgewählten Wörtern kommen nicht ins Training
STEUERWOERTER: list[tuple[str, str]] = [
    ("an", r"\ban$"), ("ein", r"\bein$"), ("aus", r"\baus$"), ("ab", r"\bab$"),
    ("einschalten", r"\beinschalten\b"), ("ausschalten", r"\bausschalten\b"),
    ("anschalten", r"\banschalten\b"), ("abschalten", r"\babschalten\b"),
    ("schalte …", r"^schalte?\b"), ("mach …", r"^mach[e]?\b"), ("mach mal …", r"\bmach[e]? mal\b"),
    ("fahre …", r"^fahre?\b"),
    ("bitte", r"\bbitte\b"), ("kannst du …", r"\bkannst du\b"),
    ("aktiviere / deaktiviere", r"\b(de)?aktivier"),
    ("aufdrehen", r"\baufdrehen\b|^dreh[e]? .* auf$"), ("abdrehen", r"\babdrehen\b|^dreh[e]? .* ab$"),
    ("dimmen", r"\bdimm"), ("Helligkeit", r"\bhelligkeit\b"), ("Prozent-Angaben", r"\bprozent\b|%"),
    ("Fragen (ist … an?)", r"^ist\b"),
    ("öffnen", r"\böffne"), ("schließen", r"\bschließe"), ("hoch / hochfahren", r"\bhoch"),
    ("runter / runterfahren", r"\brunter"), ("auf / zu machen", r"^mach[e]? .* (auf|zu)$"),
]


STEUERWORT_GRUPPE = {
    "an": "Schaltwörter", "ein": "Schaltwörter", "aus": "Schaltwörter", "ab": "Schaltwörter",
    "einschalten": "Schaltwörter", "ausschalten": "Schaltwörter", "anschalten": "Schaltwörter",
    "abschalten": "Schaltwörter",
    "schalte …": "Satzanfänge", "mach …": "Satzanfänge", "mach mal …": "Satzanfänge", "fahre …": "Satzanfänge",
    "bitte": "Füllwörter", "kannst du …": "Füllwörter",
    "aktiviere / deaktiviere": "Weitere Verben", "aufdrehen": "Weitere Verben", "abdrehen": "Weitere Verben",
    "dimmen": "Helligkeit und Werte", "Helligkeit": "Helligkeit und Werte", "Prozent-Angaben": "Helligkeit und Werte",
    "Fragen (ist … an?)": "Fragen",
    "öffnen": "Rollläden", "schließen": "Rollläden", "hoch / hochfahren": "Rollläden",
    "runter / runterfahren": "Rollläden", "auf / zu machen": "Rollläden",
}
STEUERWORT_BEISPIEL = {
    "an": "Ganglicht an", "ein": "Ganglicht ein", "aus": "Ganglicht aus", "ab": "schalte das Ganglicht ab",
    "einschalten": "Ganglicht einschalten", "ausschalten": "Ganglicht ausschalten",
    "anschalten": "Ganglicht anschalten", "abschalten": "Ganglicht abschalten",
    "schalte …": "schalte das Ganglicht ein", "mach …": "mach das Ganglicht an",
    "mach mal …": "mach mal das Ganglicht an", "fahre …": "fahre den Rollladen hoch",
    "bitte": "schalte bitte das Ganglicht ein", "kannst du …": "kannst du das Ganglicht einschalten",
    "aktiviere / deaktiviere": "deaktiviere das Ganglicht", "aufdrehen": "dreh das Ganglicht auf",
    "abdrehen": "das Ganglicht abdrehen", "dimmen": "dimme das Ganglicht auf 50 Prozent",
    "Helligkeit": "stelle die Helligkeit vom Ganglicht auf 40 Prozent", "Prozent-Angaben": "Ganglicht auf 70 Prozent",
    "Fragen (ist … an?)": "ist das Ganglicht an", "öffnen": "öffne den Rollladen", "schließen": "Rollladen schließen",
    "hoch / hochfahren": "Rollladen hoch", "runter / runterfahren": "den Rollladen runterfahren",
    "auf / zu machen": "mach den Rollladen zu",
}


def erlaubt(satz: str, aus: set[str] | list[str] | None) -> bool:
    """False, wenn der Satz ein abgewähltes Steuerwort enthält."""
    if not aus:
        return True
    s = satz.lower().strip(" .,!?")
    return not any(re.search(muster, s) for wort, muster in STEUERWOERTER if wort in aus)


# Gewichtung bei der Auswahl: Ein/Aus sind die häufigsten Befehle
ANTEIL = {"HassTurnOn": 0.35, "HassTurnOff": 0.35, "HassGetState": 0.1,
          "HassLightSet": 0.2, "HassSetPosition": 0.2, "HassLightSet#farbe": 0.2}
FARBEN = ["rot", "grün", "blau", "gelb", "orange", "violett", "weiß"]
SCHALT_DOMAINS = {"light", "switch", "fan", "input_boolean"}


def geraet_art(domains: set[str]) -> str:
    if domains <= SCHALT_DOMAINS:
        return "licht" if domains == {"light"} else "schalten"
    if domains <= {"cover"}:
        return "cover"
    return ""


def muster_fuer(art: str) -> list[tuple[str, str]]:
    if art == "licht":
        return MUSTER["schalten"] + MUSTER["licht"]
    return MUSTER.get(art, [])


# ------------------------------------------------------------------ eigene Formulierungen

def muster_aus_saetzen(saetze: list[str], namen: dict[str, str]) -> list[str]:
    """Aus deinen tatsächlich gesprochenen Befehlen („mach mal das Couchlicht an“) werden Muster
    („mach mal {a} an“), die auf andere Geräte desselben Typs übertragen werden.
    namen: Gerätename → Geräteart (schalten/licht/cover)."""
    ergebnis: list[str] = []
    for satz in saetze:
        satz = " ".join(satz.strip(" .,!?").split())
        if not satz:
            continue
        for name in sorted(namen, key=len, reverse=True):
            m = re.search(r"(?:(?<=\s)|^)((?:der|die|das|den|dem)\s+)?" + re.escape(name) + r"(?=\s|$)",
                          satz, flags=re.IGNORECASE)
            if not m:
                continue
            davor = satz[:m.start()].split()
            if davor and davor[-1].lower() in ("von", "vom"):
                platz, start = "{dat}", m.start() - len(davor[-1]) - 1
                start = max(start, 0)
            elif satz.lower().startswith("ist "):
                platz, start = "{nom}", m.start()
            elif m.group(1):
                platz, start = "{a}", m.start()
            else:
                platz, start = "{n}", m.start()
            muster = (satz[:start] + platz + satz[m.end():]).strip()
            muster = muster[0].lower() + muster[1:] if muster and not muster.startswith("{") else muster
            if "{" in muster and len(muster.split()) <= 8 and muster not in ergebnis:
                ergebnis.append(muster + "\t" + namen[name])
            break
    return ergebnis


# ------------------------------------------------------------------ Intents laden

class IntentsQuelle:
    """Lädt die Home-Assistant-Intents (eine Sprache) und hält sie zwischengespeichert."""

    def __init__(self, ordner: Path) -> None:
        self.ordner = ordner
        self.ordner.mkdir(parents=True, exist_ok=True)
        self.meta: dict = {}
        self.daten: dict | None = None
        self._pruefer = None
        try:
            self.meta = json.loads((ordner / "meta.json").read_text(encoding="utf-8"))
            self.daten = json.loads((ordner / f"{self.meta['sprache']}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError):
            self.meta, self.daten = {}, None

    @property
    def geladen(self) -> bool:
        return self.daten is not None

    def status(self) -> dict:
        return {**self.meta, "geladen": self.geladen}

    async def aktualisieren(self, session, modus: str, url: str, sprache: str, ha_version: str) -> dict:
        sprache = (sprache or "de").strip()
        if modus == "github":
            daten, version = await self._von_github(session, url or STANDARD_URL, sprache)
        else:
            daten, version = await self._von_pypi(session, ha_version, sprache)
        muster = sum(len(b.get("sentences", [])) for i in daten.get("intents", {}).values()
                     for b in i.get("data", []))
        if not muster:
            raise RuntimeError(f"Keine Sätze für Sprache „{sprache}“ gefunden")
        (self.ordner / f"{sprache}.json").write_text(json.dumps(daten, ensure_ascii=False), encoding="utf-8")
        self.meta = {"modus": modus, "url": url, "sprache": sprache, "version": version,
                     "geladen_am": time.strftime("%Y-%m-%d %H:%M"), "zeit": time.time(), "muster": muster,
                     "ha_version": ha_version}
        (self.ordner / "meta.json").write_text(json.dumps(self.meta, ensure_ascii=False), encoding="utf-8")
        self.daten = daten
        self._pruefer = None
        _LOG.info("Home-Assistant-Intents geladen: %s, Sprache %s, %d Satzmuster", version, sprache, muster)
        return self.status()

    async def _von_pypi(self, session, ha_version: str, sprache: str) -> tuple[dict, str]:
        """Genau der Intents-Stand, den deine Home-Assistant-Version mitbringt."""
        version = ""
        if ha_version:
            try:
                async with session.get(CORE_CONSTRAINTS.format(version=ha_version)) as r:
                    if r.status == 200:
                        m = re.search(r"home-assistant-intents==([\w.]+)", await r.text())
                        version = m.group(1) if m else ""
            except Exception as err:   # noqa: BLE001
                _LOG.warning("Intents-Version zu Home Assistant %s nicht ermittelbar: %s", ha_version, err)
        async with session.get(f"{PYPI}/{version}/json" if version else f"{PYPI}/json") as r:
            if r.status != 200:
                raise RuntimeError(f"PyPI antwortet {r.status}")
            info = await r.json(content_type=None)
        version = version or info["info"]["version"]
        rad = next((u["url"] for u in info["urls"] if u["url"].endswith(".whl")), "")
        if not rad:
            raise RuntimeError("Kein Paket der Intents gefunden")
        async with session.get(rad) as r:
            inhalt = await r.read()
        with zipfile.ZipFile(io.BytesIO(inhalt)) as z:
            pfad = f"home_assistant_intents/data/{sprache}.json"
            if pfad not in z.namelist():
                raise RuntimeError(f"Sprache „{sprache}“ gibt es in den Intents nicht")
            daten = json.loads(z.read(pfad))
        return daten, f"{version} (passend zu Home Assistant {ha_version or '?'})"

    async def _von_github(self, session, url: str, sprache: str) -> tuple[dict, str]:
        """Neuester Stand direkt aus dem Repository (Zweig main oder der Zweig aus der URL)."""
        m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)(?:/tree/([^?#]+))?", url.strip())
        if not m:
            raise RuntimeError("URL bitte in der Form https://github.com/home-assistant/intents")
        besitzer, repo, zweig = m.group(1), m.group(2).removesuffix(".git"), m.group(3) or "main"
        zip_url = f"https://codeload.github.com/{besitzer}/{repo}/zip/refs/heads/{zweig}"
        async with session.get(zip_url) as r:
            if r.status != 200:
                raise RuntimeError(f"GitHub antwortet {r.status}")
            inhalt = await r.read()
        return intents_aus_zip(inhalt, sprache), f"GitHub {besitzer}/{repo} {zweig} vom {time.strftime('%d.%m.%Y')}"

    def pruefer(self):
        if self.daten is None:
            return None
        if self._pruefer is None:
            self._pruefer = IntentPruefer(self.daten)
        return self._pruefer


def intents_aus_zip(inhalt: bytes, sprache: str) -> dict:
    """Setzt aus den YAML-Quellen des Repositorys eine Sprachdatei zusammen (wie im Paket)."""
    import yaml
    daten: dict = {"language": sprache, "intents": {}, "expansion_rules": {}, "lists": {}, "skip_words": []}
    with zipfile.ZipFile(io.BytesIO(inhalt)) as z:
        for pfad in sorted(z.namelist()):
            if not pfad.endswith(".yaml"):
                continue
            teile = pfad.split("/")[1:]   # erster Teil = intents-main
            if len(teile) < 2:
                continue
            ist_sprache = sprache in teile[:-1]
            if teile[0] in ("rules", "lists") and (len(teile) == 2 or ist_sprache):
                inhalt_yaml = yaml.safe_load(z.read(pfad)) or {}
                daten["expansion_rules"].update(inhalt_yaml.get("expansion_rules", {}) or {})
                daten["lists"].update(inhalt_yaml.get("lists", {}) or {})
            elif teile[0] == "sentences" and len(teile) >= 3 and teile[1] == sprache:
                inhalt_yaml = yaml.safe_load(z.read(pfad)) or {}
                if teile[-1] == "_common.yaml":
                    daten["skip_words"] = inhalt_yaml.get("skip_words", []) or []
                    daten["expansion_rules"].update(inhalt_yaml.get("expansion_rules", {}) or {})
                    daten["lists"].update(inhalt_yaml.get("lists", {}) or {})
                    continue
                if inhalt_yaml.get("intents"):   # Format „intents: Name: data: …“
                    bloecke = [(n, b) for n, i in inhalt_yaml["intents"].items() for b in i.get("data", [])]
                else:                             # Format sentences/de/<Intent>/<datei>.yaml mit „data: …“
                    bloecke = [(teile[2], b) for b in inhalt_yaml.get("data", [])] if len(teile) >= 4 else []
                for name, block in bloecke:
                    block = dict(block)
                    domains = block.pop("name_domains", None)   # Quellformat → Paketformat
                    if domains and domains != "default":
                        block.setdefault("requires_context", {})["domain"] = domains if isinstance(domains, list) else [domains]
                    for k in ("example", "speech_to_phrase", "inferred_domain"):
                        block.pop(k, None)
                    daten["intents"].setdefault(name, {"data": []})["data"].append(block)
    return daten


# ------------------------------------------------------------------ Prüfen

class IntentPruefer:
    """Prüft mit hassil (derselben Bibliothek wie Home Assistant), ob ein Satz verstanden wird."""

    def __init__(self, daten: dict) -> None:
        from hassil import Intents
        self.intents = Intents.from_dict(daten)
        self.cache: dict[tuple, bool] = {}

    def verstanden(self, satz: str, intent: str, name: str, domain: str,
                   alle_namen: dict[str, str], bereiche: list[str]) -> bool:
        from hassil import recognize
        from hassil.errors import MissingListError
        from hassil.intents import TextSlotList
        schluessel = (satz.lower(), intent, domain)
        if schluessel in self.cache:
            return self.cache[schluessel]
        listen = {**self.intents.slot_lists,
                  "name": TextSlotList.from_tuples([(n, n, {"domain": d}) for n, d in alle_namen.items()]),
                  "area": TextSlotList.from_strings(bereiche or ["___"]),
                  "floor": TextSlotList.from_strings(["___"])}
        for _ in range(20):
            try:
                r = recognize(satz, self.intents, slot_lists=listen, intent_context={"domain": domain})
                break
            except MissingListError as err:
                listen[str(err).split("{")[1].rstrip("}")] = TextSlotList.from_strings(["___nie___"])
            except Exception:   # noqa: BLE001 – im Zweifel nicht verwenden
                r = None
                break
        else:
            r = None
        ok = bool(r and r.intent.name == intent and
                  ("name" not in r.entities or str(r.entities["name"].value).lower() == name.lower()))
        self.cache[schluessel] = ok
        return ok


# ------------------------------------------------------------------ Sätze für Geräte

def geraete_saetze(geraete: dict[str, set[str]], anzahl: int, pruefer: IntentPruefer | None,
                   bereiche: list[str], eigene_muster: list[str] | None = None,
                   herkunft: dict[str, str] | None = None, aus: list[str] | None = None,
                   farb_lichter: set[str] | None = None) -> list[str]:
    """Bis zu `anzahl` Sätze pro Gerät, gewichtet nach Ein/Aus/Status/Helligkeit/Farbe, alle verstanden."""
    alle_namen = {n: sorted(e)[0].split(".", 1)[0] for n, e in geraete.items()}
    saetze: list[str] = []
    for name in sorted(geraete, key=str.lower):
        domains = {e.split(".", 1)[0] for e in geraete[name]}
        art = geraet_art(domains)
        if not art:
            continue
        domain = sorted(domains)[0]
        f = formen(name)
        kandidaten: list[tuple[str, str, str]] = [(m.format(**f), intent, "Muster") for m, intent in muster_fuer(art)]
        if art == "licht" and set(geraete[name]) & (farb_lichter or set()):
            frnd = random.Random("farbe|" + name)
            for m, intent in MUSTER["farbe"]:
                for farbe in frnd.sample(FARBEN, 2):
                    kandidaten.append((m.format(**f, farbe=farbe), intent, "Muster"))
        for zeile in eigene_muster or []:
            muster, fuer = zeile.split("\t")
            if fuer == art or (fuer in ("schalten", "licht") and art in ("schalten", "licht")):
                try:
                    kandidaten.append((muster.format(**f), "", "eigene Formulierung aus dem Verlauf"))
                except (KeyError, IndexError):
                    pass
        rnd = random.Random(name)   # gleiche Auswahl bei jedem Zusammenstellen
        rnd.shuffle(kandidaten)
        # eigene Formulierungen zuerst – die sind am nächsten an deiner Sprechweise
        kandidaten.sort(key=lambda k: k[2] == "Muster")
        gewaehlt: list[str] = []
        je_intent: dict[str, int] = {}
        moegliche = {i for _s, i, _q in kandidaten if i}
        summe = sum(ANTEIL.get(i, 0.1) for i in moegliche) or 1
        for satz, intent, quelle in kandidaten:
            if len(gewaehlt) >= anzahl:
                break
            if satz in gewaehlt or not erlaubt(satz, aus):
                continue
            if intent and je_intent.get(intent, 0) >= max(1, round(anzahl * ANTEIL.get(intent, 0.1) / summe)):
                continue
            if pruefer is not None:
                pruefe = [intent] if intent else ["HassTurnOn", "HassTurnOff", "HassGetState",
                                                   "HassLightSet", "HassSetPosition"]
                treffer = next((i for i in pruefe
                                if pruefer.verstanden(satz, i.split("#")[0], name, domain, alle_namen, bereiche)), "")
                if not treffer:
                    continue
                intent = treffer
            je_intent[intent or "?"] = je_intent.get(intent or "?", 0) + 1
            gewaehlt.append(satz)
            if herkunft is not None:
                herkunft.setdefault(satz, ("Deine Formulierung aus dem Verlauf" if quelle != "Muster" else
                                           "Satzmuster") + f" – Gerät „{name}“ ({', '.join(sorted(geraete[name]))})"
                                    + (", von Home Assistant verstanden" if pruefer else ", ungeprüft"))
        saetze += gewaehlt
    return saetze
