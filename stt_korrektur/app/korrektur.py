"""Phonetische Korrektur von Transkripten anhand einer Begriffsliste.

Verwendet die Kölner Phonetik (für deutsche Aussprache entwickelt) und
vergleicht Wortgruppen aus dem erkannten Text mit bekannten Begriffen
(Gerätenamen, Bereiche ...). Sehr ähnlich klingende Wortgruppen werden
durch den bekannten Begriff ersetzt, alles andere bleibt unverändert.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

# Wörter, die nie allein ersetzt werden (Verben, Artikel, Füllwörter ...)
GESCHUETZT = {
    "ein", "aus", "an", "ab", "einschalten", "ausschalten", "anschalten",
    "bitte", "schalte", "schalten", "mach", "mache", "stell", "stelle",
    "dimme", "die", "der", "das", "den", "dem", "auf", "im", "in", "ist",
    "es", "wie", "was", "hoch", "warm", "kalt", "prozent", "und", "mit",
    "zu", "beim", "bei", "licht", "lichter", "lampe", "nicht", "gar",
    "noch", "schon", "mal", "doch", "nur", "ja", "nein", "nichts",
    "machen", "stellen", "setze", "setzen", "dimmen", "welche", "welcher",
    "wieviel", "viel", "grad", "bitte", "danke", "jetzt", "heute", "morgen",
    "alle", "alles", "einen", "eine", "einem", "einer", "kein", "keine",
    "oder", "aber", "dann", "wenn", "hier", "dort", "da", "sind", "wird",
    "werden", "habe", "hat", "haben", "kann", "soll", "sollen", "bin",
    "du", "ich", "wir", "mir", "mich", "uns", "von", "vom", "zum", "zur",
    "für", "fur", "über", "uber", "unter", "nach", "vor", "aus", "um",
    "spiel", "spiele", "starte", "stoppe", "sage", "sag", "zeig", "zeige",
}

# Echte Schaltwörter – werden nie als Fehlerkennung gelernt oder ersetzt
GRUND_AKTIONEN = {"ein", "an", "einschalten", "anschalten", "aus", "ab", "ausschalten",
                  "auf", "zu", "offnen", "schliesen", "hoch", "runter", "stopp",
                  "aktivieren", "deaktivieren"}

# Gültige Aktionen je Gerätetyp (Domain). Schreibweise normalisiert (ö→o, ß→s).
_EIN_AUS = {"ein", "an", "einschalten", "anschalten", "aus", "ab", "ausschalten",
            "aktivieren", "deaktivieren"}
DOMAIN_AKTIONEN = {
    "light": _EIN_AUS, "switch": _EIN_AUS, "fan": _EIN_AUS, "input_boolean": _EIN_AUS,
    "siren": _EIN_AUS, "humidifier": _EIN_AUS, "automation": _EIN_AUS,
    "cover": {"offnen", "schliesen", "auf", "zu", "hoch", "runter", "stopp", "anhalten",
              "hochfahren", "runterfahren"},
    "valve": {"offnen", "schliesen", "auf", "zu"},
    "lock": {"offnen", "schliesen", "auf", "zu", "abschliesen", "aufschliesen",
             "verriegeln", "entriegeln", "sperren"},
    "scene": {"ein", "an", "einschalten", "anschalten", "aktivieren", "starten"},
    "script": {"ein", "an", "einschalten", "anschalten", "aktivieren", "starten", "ausfuhren"},
}
# So werden normalisierte Aktionen beim Ersetzen geschrieben
AKTION_SCHREIBWEISE = {"offnen": "öffnen", "schliesen": "schließen", "abschliesen": "abschließen",
                       "aufschliesen": "aufschließen", "ausfuhren": "ausführen"}
ALLE_DOMAIN_AKTIONEN = set().union(*DOMAIN_AKTIONEN.values())
# ---------------------------------------------------------------------------
# Vereinheitlichung: Standardsätze, wie sie die eingebauten Befehle von
# Home Assistant (home-assistant/intents, Deutsch, speech_to_phrase-Formen) verstehen
# ---------------------------------------------------------------------------
VEREINHEITLICHBAR = ["light", "switch", "fan", "input_boolean", "media_player",
                     "cover", "lock", "valve", "scene", "script"]
_AN = {"ein", "an", "einschalten", "anschalten", "aktivieren", "starten", "ausfuhren"}
_AUS = {"aus", "ab", "ausschalten", "deaktivieren"}
_OEFFNEN = {"offnen", "auf", "hoch", "rauf", "herauf", "aufmachen", "hochfahren"}
_SCHLIESSEN = {"schliesen", "zu", "runter", "herunter", "zumachen", "runterfahren"}
_ABSPERREN = {"zu", "abschliesen", "schliesen", "verriegeln", "sperren", "absperren"}
_AUFSPERREN = {"auf", "offnen", "aufschliesen", "entriegeln", "entsperren"}
# Farben, die Home Assistant von sich aus kennt (lists/de/lights.yaml)
HA_FARBEN = {"weis": "weiß", "weiss": "weiß", "schwarz": "schwarz", "rot": "rot", "orange": "orange",
             "gelb": "gelb", "grun": "grün", "blau": "blau", "violett": "violett", "braun": "braun"}

# Sätze, die so beginnen, sind Fragen und brauchen keine Aktion
FRAGEWOERTER = {"wie", "ist", "sind", "was", "welche", "welcher", "welches", "wieviel",
                "wieviele", "hat", "haben", "lauft", "brennt", "warum", "wann", "wo"}

MIN_LAENGE = 4      # kürzere Wortgruppen werden nie ersetzt
MIN_PHONETIK = 7    # Begriffe, die nur über den Klang (nicht exakt) gefunden werden,
                    # müssen mindestens so lang sein – kurze Wörter wie "weiter"
                    # würden sonst z.B. "Wetter" verfälschen
MAX_WOERTER = 3     # maximal so viele Wörter werden zu einem Begriff zusammengefasst


def _woertlich(text: str) -> str:
    """Vergleichsform, die Umlaute und ß behält: klein, ohne Leer- und Satzzeichen."""
    return re.sub(r"[^a-zäöüß]", "", str(text).lower())


def _hat_ziffer(text: str) -> bool:
    return any(c.isdigit() for c in str(text))


def _normalisieren(text: str) -> str:
    text = text.lower()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "s")):
        text = text.replace(a, b)
    return re.sub(r"[^a-z]", "", text)


def koelner_phonetik(wort: str) -> str:
    """Kölner Phonetik eines Wortes (ohne Leerzeichen)."""
    w = _normalisieren(wort)
    if not w:
        return ""
    codes: list[str] = []
    for i, c in enumerate(w):
        vor = w[i - 1] if i > 0 else ""
        nach = w[i + 1] if i + 1 < len(w) else ""
        if c in "aeijouy":
            code = "0"
        elif c == "h":
            code = ""
        elif c == "b":
            code = "1"
        elif c == "p":
            code = "3" if nach == "h" else "1"
        elif c in "dt":
            code = "8" if nach in ("c", "s", "z") else "2"
        elif c in "fvw":
            code = "3"
        elif c in "gkq":
            code = "4"
        elif c == "c":
            if i == 0:
                code = "4" if nach in tuple("ahkloqrux") else "8"
            elif vor in ("s", "z"):
                code = "8"
            else:
                code = "4" if nach in tuple("ahkoqux") else "8"
        elif c == "x":
            code = "8" if vor in ("c", "k", "q") else "48"
        elif c == "l":
            code = "5"
        elif c in "mn":
            code = "6"
        elif c == "r":
            code = "7"
        elif c in "sz":
            code = "8"
        else:
            code = ""
        codes.append(code)

    roh = "".join(codes)
    # doppelte aufeinanderfolgende Ziffern zusammenfassen
    zusammen = ""
    for z in roh:
        if not zusammen or zusammen[-1] != z:
            zusammen += z
    # Nullen entfernen, außer am Anfang
    if not zusammen:
        return ""
    return zusammen[0] + zusammen[1:].replace("0", "")


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a or not b:
        return max(len(a), len(b))
    vorher = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        aktuell = [i]
        for j, cb in enumerate(b, 1):
            aktuell.append(min(
                vorher[j] + 1,
                aktuell[j - 1] + 1,
                vorher[j - 1] + (ca != cb),
            ))
        vorher = aktuell
    return vorher[-1]


def _aehnlichkeit(a: str, b: str) -> float:
    """Kombinierte Ähnlichkeit aus Klang (70 %) und Schreibweise (30 %)."""
    pa, pb = koelner_phonetik(a), koelner_phonetik(b)
    if not pa or not pb:
        return 0.0
    klang = 1 - _levenshtein(pa, pb) / max(len(pa), len(pb))
    schrift = SequenceMatcher(None, _normalisieren(a), _normalisieren(b)).ratio()
    return 0.7 * klang + 0.3 * schrift


@dataclass
class Begriff:
    ziel: str           # so wird der Begriff ausgegeben
    varianten: list     # Schreibweisen, die verglichen werden (inkl. Ziel)


@dataclass
class Ersetzung:
    start: int
    ende: int
    ziel: str
    wert: float
    original: str


class Korrektor:
    def __init__(self, begriffe: dict, schwelle: float = 0.8,
                 nie_ersetzen: list | None = None, nur_varianten: set | None = None):
        """`nur_varianten`: Ziele, die nur über ihre Varianten gefunden werden, nicht über sich selbst –
        gelernte Wortgruppen wie „Couchlicht ein“ (aus „Couch bitte.“ → „Couchlicht ein“). Sonst würde
        „Couchlicht ein“ als Ganzes „gefunden“ und den bekannten Namen „Couchlicht“ überdecken."""
        self.schwelle = schwelle
        self._nie = {_normalisieren(x) for x in (nie_ersetzen or [])}
        self._geschuetzt = {_normalisieren(g) for g in GESCHUETZT}
        nur_varianten = nur_varianten or set()
        self.begriffe: list[Begriff] = []
        for ziel, klingt_wie in (begriffe or {}).items():
            varianten = ([] if ziel in nur_varianten else [str(ziel)]) + [str(v) for v in (klingt_wie or [])]
            if not varianten:
                continue
            self.begriffe.append(Begriff(str(ziel), varianten))
        # exakte Treffer (normalisiert) für schnelle Prüfung. Ziffern zählen beim Normalisieren nicht –
        # „Schlafzimmer Rollladen“, „… 1“ und „… 2“ fallen zusammen. Geprüft werden nur Wortgruppen ohne
        # Ziffern, also darf auch nie ein Ziel mit Ziffer herauskommen (sonst „Rollladen 1“ → „Rollladen 2 1“).
        self._exakt = {}
        self._woertlich = {}   # wie geschrieben (nur Groß/klein und Leerzeichen egal, Umlaute zählen)
        for b in self.begriffe:
            if _hat_ziffer(b.ziel):
                continue
            for v in b.varianten:
                self._exakt[_normalisieren(v)] = b.ziel   # wie bisher: spätere Variante gewinnt
                self._woertlich[_woertlich(v)] = b.ziel

    def korrigieren(self, text: str, unscharf: bool = True) -> tuple[str, list[Ersetzung]]:
        """Liefert den korrigierten Text und alle Treffer (auch unveränderte).
        `unscharf=False`: nur exakte Treffer (bekannte Namen und bestätigte Schreibweisen), kein Klangvergleich."""
        woerter = text.split()
        if not woerter or not self.begriffe:
            return text, []

        kandidaten: list[Ersetzung] = []
        for laenge in range(1, MAX_WOERTER + 1):
            for start in range(0, len(woerter) - laenge + 1):
                gruppe = woerter[start:start + laenge]
                roh = " ".join(gruppe)
                norm = _normalisieren(roh)
                if any(ch.isdigit() for ch in roh) or len(norm) < MIN_LAENGE:
                    continue
                if norm in self._nie:
                    continue
                # Wortgruppen nur aus Füllwörtern ("gar nicht", "das ist") nie ersetzen
                if all(_normalisieren(w) in self._geschuetzt for w in gruppe):
                    continue
                # Steht die Gruppe genau so (mit Umlauten) als Name/Alias da, gilt dieser – sonst würde
                # „Rollladen“ wegen ä→a zu „Rollläden“ (beide kennt die Automation als eigene Schreibweise)
                if _woertlich(roh) in self._woertlich:
                    kandidaten.append(Ersetzung(start, start + laenge,
                                                self._woertlich[_woertlich(roh)], 1.0, roh))
                    continue
                if norm in self._exakt:
                    kandidaten.append(Ersetzung(start, start + laenge,
                                                self._exakt[norm], 1.0, roh))
                    continue
                if not unscharf:
                    continue
                bester, bester_wert = None, 0.0
                for b in self.begriffe:
                    if _hat_ziffer(b.ziel):
                        continue
                    for v in b.varianten:
                        if len(_normalisieren(v)) < MIN_PHONETIK:
                            continue
                        w = _aehnlichkeit(roh, v)
                        if w > bester_wert:
                            bester, bester_wert = b.ziel, w
                if bester and bester_wert >= self.schwelle:
                    kandidaten.append(Ersetzung(start, start + laenge,
                                                bester, bester_wert, roh))

        # beste, sich nicht überlappende Ersetzungen auswählen
        kandidaten.sort(key=lambda e: (-e.wert, -(e.ende - e.start)))
        belegt: set[int] = set()
        gewaehlt: list[Ersetzung] = []
        for e in kandidaten:
            bereich = set(range(e.start, e.ende))
            if bereich & belegt:
                continue
            belegt |= bereich
            gewaehlt.append(e)

        gewaehlt.sort(key=lambda e: e.start)
        ergebnis: list[str] = []
        i = 0
        for e in gewaehlt:
            ergebnis.extend(woerter[i:e.start])
            # Satzzeichen am Ende der Gruppe erhalten
            endzeichen = re.search(r"[.,!?]+$", woerter[e.ende - 1])
            ergebnis.append(e.ziel + (endzeichen.group(0) if endzeichen else ""))
            i = e.ende
        ergebnis.extend(woerter[i:])

        return " ".join(ergebnis), gewaehlt


# ---------------------------------------------------------------------------
# Gesamtablauf: Korrekturliste → eindeutig → Klangvergleich → kein Abgleich
# ---------------------------------------------------------------------------

def satz_normalisieren(text: str) -> str:
    """Für exakte Satzvergleiche: Kleinbuchstaben, ohne Satzzeichen."""
    woerter = [_normalisieren(w) for w in (text or "").split()]
    return " ".join(w for w in woerter if w)


def ist_brauchbarer_begriff(begriff: str) -> bool:
    norm = _normalisieren(begriff)
    if len(norm) < MIN_LAENGE:
        return False
    woerter = [_normalisieren(w) for w in begriff.split()]
    geschuetzt = {_normalisieren(g) for g in GESCHUETZT}
    return not all(w in geschuetzt for w in woerter if w)


def lerne_wortgruppen(stt: str, aenderung: str) -> list[tuple[str, str]]:
    """Leitet aus einer Satzkorrektur ab, welche Wortgruppe wofür steht.

    "Dann liegt aus" → "Ganglicht aus" ergibt ("Dann liegt", "Ganglicht").
    """
    a, b = (stt or "").split(), (aenderung or "").split()
    if not a or not b:
        return []
    sm = SequenceMatcher(None, [_normalisieren(w) for w in a],
                         [_normalisieren(w) for w in b], autojunk=False)
    paare = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "replace" and 1 <= i2 - i1 <= MAX_WOERTER and 1 <= j2 - j1 <= MAX_WOERTER:
            paare.append((" ".join(a[i1:i2]), " ".join(b[j1:j2])))
    return paare


def zerlegen(stt: str, aenderung: str, ist_aktion) -> tuple[tuple | None, tuple[str, str]]:
    """Teilt eine Satzkorrektur in Schaltwort am Satzende und Rest.

    "Kautsch Licht dann" → "Couchlicht ein" ergibt
    Schaltwort ("dann", "ein") und Rest ("Kautsch Licht", "Couchlicht").
    Ein abschließendes "bitte" wird ignoriert.
    """
    def woerter(t):
        return [w for w in re.sub(r"[.,!?;:]+", " ", t or "").split() if w]
    a, b = woerter(stt), woerter(aenderung)
    for liste in (a, b):
        if len(liste) > 1 and _normalisieren(liste[-1]) == "bitte":
            liste.pop()
    if (len(a) >= 2 and len(b) >= 2 and ist_aktion(b[-1])
            and _normalisieren(a[-1]) != _normalisieren(b[-1])
            # ein Wort, das in der Änderung selbst vorkommt, ist keine Fehlerkennung
            # ("Mach mal Musik" → "Musik Wohnzimmer an")
            and _normalisieren(a[-1]) not in {_normalisieren(w) for w in b}
            and abs(len(a) - len(b)) <= 2):
        return (a[-1], b[-1]), (" ".join(a[:-1]), " ".join(b[:-1]))
    return None, (stt, aenderung)


@dataclass
class Ergebnis:
    status: str            # korrekturliste | eindeutig | korrigiert | aktion_ungueltig | aktion_fehlt | kein_abgleich | leer
    original: str
    text: str
    details: list          # Liste von (original, ziel, wert)
    hinweis: str = ""      # z. B. warum eine Aktion nicht passt
    geraete: list = None   # erkannte Entitäten
    vorher: str = ""       # Text vor der Vereinheitlichung (leer = nicht vereinheitlicht)
    nicht_vereinheitlicht: str = ""   # Grund, falls ein Gerät erkannt, aber nicht umgeschrieben wurde
    klang_vorschlag: dict = None      # nur beobachten: was der Klangvergleich geändert hätte


class Abgleich:
    """Kombiniert Korrekturliste, Begriffe aus Home Assistant und Klangvergleich."""

    def __init__(self, ha_begriffe: list[str], korrekturen: list[dict],
                 schwelle: float = 0.8, aktionen: list[str] | None = None,
                 entitaeten: dict[str, set] | None = None,
                 begriff_aktionen: dict[str, set] | None = None,
                 begriff_parameter: dict[str, set] | None = None,
                 vereinheitlichen: bool = False, domains: list | None = None,
                 eigene_saetze: set | None = None, schaltwort_varianten: bool = False,
                 klangvergleich_aktiv: bool = True):
        self.vereinheitlichen = vereinheitlichen
        self.klangvergleich_aktiv = klangvergleich_aktiv
        self.domains = set(domains or [])
        # Begriffe, für die eine eigene Automation bzw. eigene Sätze existieren
        self._eigene = {_normalisieren(b) for b in (eigene_saetze or set())}
        self._begriff_parameter: dict[str, set] = {}
        for begriff, worte in (begriff_parameter or {}).items():
            self._begriff_parameter.setdefault(_normalisieren(begriff), set()).update(
                _normalisieren(w) for w in worte)
        # Begriff → Aktionen, die eine Automation mit diesem Begriff selbst versteht
        self._begriff_aktionen: dict[str, set] = {}
        for begriff, akt in (begriff_aktionen or {}).items():
            self._begriff_aktionen.setdefault(_normalisieren(begriff), set()).update(
                _normalisieren(a) for a in akt)
        # Begriff → Entitäten (für die Prüfung, ob die Aktion zum Gerät passt)
        self._entitaeten: dict[str, set] = {}
        self._ha_schreibweise: dict[str, str] = {}   # so heißt der Name/Alias in Home Assistant
        for begriff, eids in (entitaeten or {}).items():
            self._entitaeten.setdefault(_normalisieren(begriff), set()).update(eids)
            self._ha_schreibweise.setdefault(_normalisieren(begriff), " ".join(begriff.split()))
        # Schaltwörter wie "ein", "aus" (aus Triggern + Grundwortschatz + Gerätetypen)
        alle = {a.strip() for a in aktionen or [] if a.strip()}
        alle |= {AKTION_SCHREIBWEISE.get(a, a) for a in ALLE_DOMAIN_AKTIONEN}
        self.aktionen = sorted(alle, key=str.lower)
        self._aktion_norm = {_normalisieren(a) for a in self.aktionen}
        # bekannte Begriffe aus Home Assistant
        self.ha_begriffe = sorted({b.strip() for b in ha_begriffe or [] if ist_brauchbarer_begriff(b)},
                                  key=str.lower)
        self._bekannt = {_normalisieren(b) for b in self.ha_begriffe}

        # Schaltwort-Varianten: Fehlerkennung → Schaltwort, gelernt aus Satzkorrekturen
        # ("Couchlicht dann" → "Couchlicht ein" ergibt "dann" → "ein" für alle Geräte)
        varianten: dict[str, dict[str, str]] = {}   # norm(Fehlerkennung) → {Schaltwort: Quelle}
        self._zerlegt: dict[tuple, tuple] = {}
        for k in korrekturen or []:
            stt, neu = (k.get("stt") or "").strip(), (k.get("aenderung") or "").strip()
            if not stt or not neu or k.get("status") == "ignoriert":
                continue
            schalt, rest = zerlegen(stt, neu, self._ist_aktion)
            self._zerlegt[(stt, neu)] = (schalt, rest)
            if schalt:
                na = _normalisieren(schalt[0])
                if na and na not in GRUND_AKTIONEN and na not in self._bekannt:
                    varianten.setdefault(na, {}).setdefault(schalt[1], stt)
        # nur eindeutige Varianten verwenden (nicht mal "ein", mal "aus")
        self.aktion_varianten = {a: next(iter(z.items())) for a, z in varianten.items() if len(z) == 1}
        if not schaltwort_varianten:   # Krücken wie „dann“ → „an“ sind standardmäßig aus
            self.aktion_varianten = {}
        self.aktion_konflikte = {a: sorted(z) for a, z in varianten.items() if len(z) > 1}

        # exakte Satzkorrekturen und daraus gelernte Wortgruppen
        self.saetze: dict[str, str] = {}
        gelernt: dict[str, list[str]] = {}
        for k in korrekturen or []:
            stt, neu = (k.get("stt") or "").strip(), (k.get("aenderung") or "").strip()
            if not stt or not neu or k.get("status") == "ignoriert":
                continue
            self.saetze[satz_normalisieren(stt)] = neu
            _schalt, (rest_a, rest_b) = self._zerlegt.get((stt, neu), (None, (stt, neu)))
            if _normalisieren(rest_a) == _normalisieren(rest_b):
                continue  # Rest unterscheidet sich nur in Leerzeichen/Satzzeichen
            for alt, ziel in lerne_wortgruppen(rest_a, rest_b):
                # was in Home Assistant ein echter Name/Alias ist, wird nie umgeschrieben
                if _normalisieren(alt) in self._bekannt:
                    continue
                if ist_brauchbarer_begriff(alt) and ist_brauchbarer_begriff(ziel):
                    gelernt.setdefault(ziel, []).append(alt)

        if not klangvergleich_aktiv:
            gelernt = {}   # ab 2.35: keine aus Regeln abgeleiteten Wortgruppen – Regeln gelten nur für den ganzen Satz
        begriffe: dict[str, list[str]] = {b: [] for b in self.ha_begriffe}
        for ziel, alts in gelernt.items():
            begriffe.setdefault(ziel, []).extend(alts)
        self.gelernt = gelernt
        nur_varianten = {z for z in gelernt if _normalisieren(z) not in self._bekannt}
        self.korrektor = Korrektor(begriffe, schwelle, nur_varianten=nur_varianten)

    def _ist_aktion(self, wort: str) -> bool:
        n = _normalisieren(wort)
        return n in self._aktion_norm or n in GRUND_AKTIONEN

    def gelernt_fuer(self, stt: str, aenderung: str) -> list[dict]:
        """Was aus einem einzelnen Eintrag der Korrekturliste gelernt wird."""
        ergebnis = []
        schalt, (rest_a, rest_b) = zerlegen(stt, aenderung, self._ist_aktion)
        if schalt:
            na = _normalisieren(schalt[0])
            if na in self.aktion_konflikte:
                ergebnis.append({"alt": schalt[0], "ziel": schalt[1], "aktiv": False, "art": "schaltwort",
                                 "grund": f"„{schalt[0]}“ wurde widersprüchlich korrigiert "
                                          f"({' / '.join(self.aktion_konflikte[na])}) – gilt nur für diesen Satz"})
            elif na in self.aktion_varianten:
                ergebnis.append({"alt": schalt[0], "ziel": self.aktion_varianten[na][0], "aktiv": True,
                                 "art": "schaltwort", "grund": ""})
        if _normalisieren(rest_a) != _normalisieren(rest_b):
            for alt, ziel in lerne_wortgruppen(rest_a, rest_b):
                if _normalisieren(alt) in self._bekannt:
                    ergebnis.append({"alt": alt, "ziel": ziel, "aktiv": False,
                                     "grund": f"„{alt}“ ist selbst ein bekannter Begriff"})
                elif ist_brauchbarer_begriff(alt) and ist_brauchbarer_begriff(ziel):
                    ergebnis.append({"alt": alt, "ziel": ziel, "aktiv": True, "grund": ""})
        return ergebnis

    def _aktion_korrigieren(self, text: str, erlaubt: set | None = None,
                            geraet_woerter: set | None = None) -> tuple[str, tuple | None]:
        """Ersetzt ein falsch erkanntes Schaltwort am Satzende ("Arbeitslicht hin" → "... ein").

        Greift nur, wenn das letzte Wort (ggf. vor "bitte") kein bekanntes Wort ist,
        höchstens 6 Buchstaben hat und genau wie ein Schaltwort klingt.
        """
        if not self.aktionen:
            return text, None
        woerter = text.split()
        pos = len(woerter) - 1
        if pos >= 1 and _normalisieren(woerter[pos]) == "bitte":
            pos -= 1
        if pos < 1:
            return text, None
        roh = woerter[pos]
        endzeichen = re.search(r"[.,!?]+$", roh)
        wort = roh[:endzeichen.start()] if endzeichen else roh
        norm = _normalisieren(wort)
        if not norm or norm in self._bekannt or norm in (geraet_woerter or set()):
            return text, None
        # steht schon ein gültiges Schaltwort im Satz, nichts ändern
        # ("Ganglicht ein und dann" bleibt, wie es ist)
        if any(_normalisieren(w) in self._aktion_norm or _normalisieren(w) in GRUND_AKTIONEN
               for w in woerter[:pos]):
            return text, None
        # gelernte Schaltwort-Variante aus der Korrekturliste – hat Vorrang, auch wenn das
        # Wort in einer einzelnen Automation als Schaltwort steht (z. B. "dann")
        if norm in self.aktion_varianten:
            ziel, _quelle = self.aktion_varianten[norm]
            if erlaubt is None or _normalisieren(ziel) in erlaubt:
                woerter[pos] = ziel + (endzeichen.group(0) if endzeichen else "")
                return " ".join(woerter), (wort, ziel, 1.0)
        if norm in self._aktion_norm or len(norm) > 6 or any(c.isdigit() for c in wort):
            return text, None
        code = koelner_phonetik(wort)
        kandidaten = [a for a in self.aktionen
                      if koelner_phonetik(a) == code and abs(len(_normalisieren(a)) - len(norm)) <= 2
                      and (erlaubt is None or _normalisieren(a) in erlaubt)]
        wert = 1.0
        if not kandidaten and erlaubt is not None and len(code) >= 2 and len(norm) <= 5:
            # Gerät erkannt → nur dessen gültige Aktionen kommen in Frage, daher reicht
            # "klingt ähnlich" (ein Laut Unterschied), z. B. "end" → "ein"
            kandidaten = [a for a in self.aktionen
                          if _normalisieren(a) in erlaubt
                          and _levenshtein(koelner_phonetik(a), code) == 1
                          and abs(len(_normalisieren(a)) - len(norm)) <= 2]
            wert = 0.9
        if not kandidaten:
            return text, None
        # bei gleichem Klang die gebräuchlichsten Schaltwörter bevorzugen ("ein" vor "an")
        vorrang = {"ein": 3, "aus": 3, "an": 2, "ab": 1}
        bestes = max(kandidaten, key=lambda a: (vorrang.get(_normalisieren(a), 0),
                                                SequenceMatcher(None, norm, _normalisieren(a)).ratio()))
        woerter[pos] = bestes + (endzeichen.group(0) if endzeichen else "")
        return " ".join(woerter), (wort, bestes, wert)

    def _vereinheitlichen(self, text: str, treffer: list) -> tuple[str | None, str, list]:
        """Schreibt einen Befehl in die Standardform um.

        Liefert (neuer Text oder None, Grund falls nicht umgeschrieben, Entitäten).
        """
        geraet_treffer = [e for e in treffer if _normalisieren(e.ziel) in self._entitaeten]
        if not geraet_treffer:
            return None, "", []
        namen = {_normalisieren(e.ziel) for e in geraet_treffer}
        if len(namen) > 1:
            return None, "mehrere Geräte im Satz", []
        e = geraet_treffer[0]
        eids = sorted(self._entitaeten[_normalisieren(e.ziel)])
        if not self.vereinheitlichen:
            return None, "Vereinheitlichung ist ausgeschaltet", eids
        if len(eids) > 1:
            return None, f"„{e.ziel}“ gehört zu mehreren Entitäten", eids
        eid = eids[0]
        domain = eid.split(".")[0]
        roh_woerter = re.sub(r"[.,!?;:]+", " ", text).split()
        if text.rstrip().endswith("?") or (roh_woerter and _normalisieren(roh_woerter[0]) in FRAGEWOERTER):
            return None, "Frage", eids
        if _normalisieren(e.ziel) in self._eigene:
            return None, f"eigene Automation/eigene Sätze für „{e.ziel}“", eids
        if domain not in self.domains:
            return None, f"Gerätetyp {domain} ist nicht für die Vereinheitlichung aktiviert", eids

        geraet_woerter = {_normalisieren(w) for w in (e.ziel + " " + e.original).split()}
        rest = [w for w in roh_woerter if _normalisieren(w) not in geraet_woerter]
        norm_rest = [_normalisieren(w) for w in rest]
        # Steht noch etwas anderes im Satz (weiteres Gerät, "und …"), nicht umschreiben –
        # sonst ginge dieser Teil verloren
        bekannt_fuer_satz = (ALLE_DOMAIN_AKTIONEN | GRUND_AKTIONEN | self._aktion_norm | set(HA_FARBEN)
                             | {_normalisieren(g) for g in GESCHUETZT if g != "und"}
                             | {"prozent", "helligkeit", "position", "farbe", "szene", "skript", "starten",
                                "starte", "offne", "schliese", "dimme", "aktiviere", "fuhre"})
        uebrig = [w for w, n in zip(rest, norm_rest)
                  if n and not re.search(r"\d", w) and n not in bekannt_fuer_satz]
        if uebrig:
            return None, f"Satz enthält weitere Teile ({' '.join(uebrig)})", eids
        zahl = next((int(re.sub(r"\D", "", w)) for w in rest if re.search(r"\d", w)), None)
        farben = [HA_FARBEN[w] for w in norm_rest if w in HA_FARBEN]

        def klassen(*gruppen):
            return [i for i, g in enumerate(gruppen) if any(w in g for w in norm_rest)]

        # genau die Schreibweise aus Home Assistant verwenden ("Esstisch Licht", nicht "Esstischlicht")
        name = self._ha_schreibweise.get(_normalisieren(e.ziel), e.ziel)
        neu = None
        if domain in ("light", "switch", "fan", "input_boolean", "media_player"):
            k = klassen(_AN, _AUS)
            if domain == "light" and zahl is not None and not farben and not k:
                # "dimme …" – "X auf 30 Prozent" würde auch auf Rollladen-Positionen passen
                neu = f"dimme {name} auf {max(0, min(zahl, 100))} Prozent"
            elif domain == "light" and len(farben) == 1 and zahl is None and not k:
                neu = f"{name} auf {farben[0]}"
            elif k == [0] and zahl is None and not farben:
                neu = f"schalte {name} an"
            elif k == [1] and zahl is None and not farben:
                neu = f"schalte {name} aus"
        elif domain == "cover":
            k = klassen(_OEFFNEN, _SCHLIESSEN)
            if zahl is not None and len(k) <= 1:
                neu = f"{name} auf {max(0, min(zahl, 100))} Prozent"
            elif k == [0]:
                neu = f"öffne {name}"
            elif k == [1]:
                neu = f"schließe {name}"
        elif domain == "lock":
            # "zu" sperrt ab, "auf" sperrt auf; "schließe … auf" heißt aufsperren
            hat_auf = any(w in _AUFSPERREN for w in norm_rest)
            hat_zu = any(w in _ABSPERREN for w in norm_rest)
            if hat_auf and not (hat_zu and "auf" not in norm_rest):
                neu = f"entsperre {name}"
            elif hat_zu:
                neu = f"schließe {name} ab"
        elif domain == "valve":
            k = klassen(_OEFFNEN, _SCHLIESSEN)
            if k == [0]:
                neu = f"öffne {name}"
            elif k == [1]:
                neu = f"schließe {name}"
        elif domain == "scene":
            if klassen(_AN) == [0]:
                neu = f"aktiviere {name}"
        elif domain == "script":
            if klassen(_AN) == [0]:
                neu = f"führe {name} aus"
        if not neu:
            return None, "Aktion nicht eindeutig für eine Standardform", eids
        return neu, "", eids

    def _mit_vereinheitlichung(self, ergebnis: "Ergebnis", treffer: list) -> "Ergebnis":
        neu, grund, eids = self._vereinheitlichen(ergebnis.text, treffer)
        if neu and satz_normalisieren(neu) != satz_normalisieren(ergebnis.text):
            ergebnis.vorher = ergebnis.text
            ergebnis.text = neu
        elif grund:
            ergebnis.nicht_vereinheitlicht = grund
        if eids and not ergebnis.geraete:
            ergebnis.geraete = eids
        return ergebnis

    def verarbeiten(self, text: str) -> Ergebnis:
        """Korrigiert einen Satz. Ist der Klangvergleich nur auf „beobachten“ gestellt, wird er
        trotzdem gerechnet und als `klang_vorschlag` mitgeliefert, ändert aber nichts."""
        if self.klangvergleich_aktiv:
            return self._verarbeiten(text, True)
        return self._verarbeiten(text, False)   # ab 2.35: nur exakte Namen und Regeln, kein Klangvergleich
        ergebnis = self._verarbeiten(text, False)
        mit = self._verarbeiten(text, True)
        unscharf = [d for d in mit.details if isinstance(d, (list, tuple)) and len(d) == 3
                    and d[1] and 0 < d[2] < 1]
        if unscharf and (satz_normalisieren(mit.text) != satz_normalisieren(ergebnis.text)
                         or mit.status != ergebnis.status):
            ergebnis.klang_vorschlag = {
                "text": mit.text, "gesprochen": mit.vorher or mit.text, "status": mit.status,
                "details": [(o, z, w) for o, z, w in unscharf], "hinweis": mit.hinweis}
        return ergebnis

    def _verarbeiten(self, text: str, unscharf: bool) -> Ergebnis:
        original = (text or "").strip()
        if not original:
            return Ergebnis("leer", original, original, [])

        # Schritt 1: Korrekturliste (ganzer Satz)
        neu = self.saetze.get(satz_normalisieren(original))
        if neu:
            _t, treffer_neu = self.korrektor.korrigieren(neu, unscharf)
            return self._mit_vereinheitlichung(
                Ergebnis("korrekturliste", original, neu, [(original, neu, 1.0)]), treffer_neu)

        # Schritt 2 + 3: bekannte Begriffe und Klangvergleich
        korrigiert, treffer = self.korrektor.korrigieren(original, unscharf)
        geaendert = [e for e in treffer
                     if _normalisieren(e.original) != _normalisieren(e.ziel)]
        bekannte = [e for e in treffer if _normalisieren(e.original) in self._bekannt]

        # Welche Entitäten wurden erkannt, und welche Aktionen passen zu ihnen?
        geraete = sorted({eid for e in treffer for eid in self._entitaeten.get(_normalisieren(e.ziel), ())})
        domains = {g.split(".")[0] for g in geraete}
        erlaubt = None
        if domains and all(d in DOMAIN_AKTIONEN for d in domains):
            erlaubt = set().union(*(DOMAIN_AKTIONEN[d] for d in domains))
            # was eine Automation mit diesem Gerätenamen selbst versteht, ist auch gültig
            # (z. B. "Fernsehlicht aus", obwohl das Fernsehlicht eine Szene ist)
            for e in treffer:
                erlaubt |= self._begriff_aktionen.get(_normalisieren(e.ziel), set())

        # Schaltwort am Satzende prüfen, aber nur wenn ein Gerät/Begriff erkannt wurde
        aktion = None
        geraet_woerter = {_normalisieren(w) for e in treffer for w in (e.ziel + " " + e.original).split()}
        if (geaendert or bekannte) and self.klangvergleich_aktiv:
            korrigiert, aktion = self._aktion_korrigieren(korrigiert, erlaubt, geraet_woerter)

        # Passt das Schaltwort am Satzende zum Gerätetyp?
        if erlaubt is not None:
            woerter = [w for w in re.sub(r"[.,!?;:]+", " ", korrigiert).split()]
            if len(woerter) > 1 and _normalisieren(woerter[-1]) == "bitte":
                woerter.pop()
            letztes = _normalisieren(woerter[-1]) if woerter else ""
            ist_aktion = letztes in ALLE_DOMAIN_AKTIONEN or letztes in GRUND_AKTIONEN or letztes in self._aktion_norm
            if ist_aktion and letztes not in erlaubt:
                gueltig = ", ".join(sorted(AKTION_SCHREIBWEISE.get(a, a) for a in erlaubt))
                typen = ", ".join(sorted(domains))
                details = [(e.original, e.ziel, round(e.wert, 2)) for e in geaendert]
                if aktion:
                    details.append(aktion)
                details.append((woerter[-1], "", 0.0))
                return Ergebnis("aktion_ungueltig", original, korrigiert, details,
                                hinweis=f"„{woerter[-1]}“ passt nicht zu {typen} (gültig: {gueltig})",
                                geraete=geraete)

        # Gerät erkannt → es muss auch eine gültige Aktion (oder Zahl/Parameter) im Satz stehen
        if erlaubt is not None:
            parameter = set()
            for e in treffer:
                parameter |= self._begriff_parameter.get(_normalisieren(e.ziel), set())
            roh_woerter = re.sub(r"[.,!?;:]+", " ", korrigiert).split()
            hat_zahl = any(any(c.isdigit() for c in w) for w in roh_woerter)
            rest = [_normalisieren(w) for w in roh_woerter]
            rest = [w for w in rest if w and w not in geraet_woerter]
            ist_frage = korrigiert.rstrip().endswith("?") or (
                roh_woerter and _normalisieren(roh_woerter[0]) in FRAGEWOERTER)
            if "light" in domains:
                parameter = parameter | set(HA_FARBEN)   # Farben, die HA selbst kennt
            hat_aktion = hat_zahl or any(w in erlaubt or w in parameter for w in rest)
            if not hat_aktion and not ist_frage:
                gueltig = ", ".join(sorted(AKTION_SCHREIBWEISE.get(a, a) for a in erlaubt))
                details = [(e.original, e.ziel, round(e.wert, 2)) for e in geaendert]
                unbekannt = [w for w in re.sub(r"[.,!?;:]+", " ", korrigiert).split()
                             if _normalisieren(w) in rest and _normalisieren(w) != "bitte"]
                details.append((" ".join(unbekannt) or "(nichts)", "", 0.0))
                return Ergebnis("aktion_fehlt", original, korrigiert, details,
                                hinweis=f"keine gültige Aktion für {', '.join(sorted(domains))} gefunden "
                                        f"(gültig: {gueltig})", geraete=geraete)

        if geaendert or aktion:
            details = [(e.original, e.ziel, round(e.wert, 2)) for e in geaendert]
            if aktion:
                details.append(aktion)
            return self._mit_vereinheitlichung(
                Ergebnis("korrigiert", original, korrigiert, details, geraete=geraete), treffer)
        if bekannte:
            # Schreibweise vereinheitlichen ("Steh Lampe" → "Stehlampe"), gilt aber als eindeutig
            return self._mit_vereinheitlichung(
                Ergebnis("eindeutig", original, korrigiert,
                         [(e.original, e.ziel, 1.0) for e in bekannte], geraete=geraete), treffer)

        # Schritt 4: kein Abgleich möglich
        return Ergebnis("kein_abgleich", original, original, [])
