"""Rechtschreibprüfung für Beschriftungen, Regeln und Trainingstexte.

Geprüft wird nur gegen den eigenen Wortschatz: Gerätenamen, Aliase, Bereiche, Schaltwörter, Mediennamen,
Wörter der Befehlsgruppen und einige Grundwörter. Vorschläge gibt es nur, wenn ein Wort unbekannt ist UND ein
bekanntes fast gleich geschrieben wird (Tippfehler) – oder wenn zwei Wörter zusammen einen bekannten Namen
ergeben („Gang Licht“ → „Ganglicht“) und es die getrennte Schreibweise nicht auch als Namen gibt. Es werden keine
neuen Schreibweisen erfunden. Unbekannte Wörter ohne ähnlichen Treffer bleiben unangetastet.
Übernommen wird nichts automatisch.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

GRUNDWOERTER = """schalte schalt mach mache machen bitte mal das die der den dem des ein eine einen im in am an aus auf zu
und mit für um Uhr Minute Minuten Stunde Stunden Sekunde Sekunden Prozent ab hoch runter heller dunkler wie
ist es spät viel noch ja nein alle alles Licht Lampe Lichter Wohnzimmer Küche Bad Schlafzimmer morgen heute früh
spiel spiele starte stopp stoppe weiter zurück Pause lauter leiser Lautstärke Lied Song Titel Playlist Radio Musik
Timer Wecker Ankündigung Uhrzeit von vom bis nach vor neu
öffne öffnen schließe schließen schliess schliesse schließ öffnet schließt fahre fahr fahren stelle stell stellen setze
setz setzen dreh drehe drehen zeige zeig sag sage sagt wecke weck stoppen starten spielen schalten mache mach
einschalten ausschalten anschalten abschalten aufmachen zumachen hochfahren runterfahren""".split()


def _kern(token: str) -> tuple[str, str, str]:
    """Token in (Satzzeichen vorne, Wort, Satzzeichen hinten) zerlegen."""
    m = re.match(r"^(\W*)(.*?)(\W*)$", token)
    return (m.group(1), m.group(2), m.group(3)) if m else ("", token, "")


def _abstand(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 2:
        return 3
    d = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        vorher, d[0] = d[0], i
        for j, cb in enumerate(b, 1):
            vorher, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, vorher + (ca != cb))
    return d[len(b)]


class Rechtschreibung:
    def __init__(self, begriffe: list[str], saetze: list[str] | None = None):
        """`begriffe`: Namen (Geräte, Aliase, Medien) genau so, wie sie bekannt sind.
        `saetze`: Befehlssätze und Schaltwörter."""
        self.woerter: dict[str, str] = {}      # klein → bevorzugte Schreibweise
        self.trennen: dict[str, str] = {}
        self.paare: set[tuple[str, str]] = set()   # Wortpaare, die genau so in einem Namen oder Satz vorkommen      # „nächsteslied“ → „nächstes Lied“ (aus den Befehlssätzen)
        for w in GRUNDWOERTER:
            self.woerter.setdefault(w.lower(), w)
        saetze = list(saetze or [])
        for b in list(begriffe) + saetze:
            teile = [_kern(w)[1].lower() for w in str(b).split()]
            for x, y in zip(teile, teile[1:]):   # bekannte getrennte Schreibweisen („Terrassenlicht Küche“)
                self.paare.add((x, y))
            for w in str(b).split():
                _v, kern, _h = _kern(w)
                if kern and not kern.isdigit():
                    # Großschreibung bevorzugen (Namen), sonst die erste gesehene Form
                    alt = self.woerter.get(kern.lower())
                    if alt is None or (kern[0].isupper() and not alt[0].isupper()):
                        self.woerter[kern.lower()] = kern
        for satz in saetze:
            teile = [_kern(w)[1] for w in str(satz).split()]
            for x, y in zip(teile, teile[1:]):
                if x.isalpha() and y.isalpha() and len(x + y) >= 6 and (x + y).lower() not in self.woerter:
                    self.trennen.setdefault((x + y).lower(), f"{x} {y}")
        self._lange = [w for w in self.woerter.values() if len(w) >= 4]

    def _aehnlich(self, wort: str) -> str | None:
        k = wort.lower()
        bester, wert = None, 0.0
        for v in self._lange:
            if abs(len(v) - len(wort)) > 2:
                continue
            r = SequenceMatcher(None, k, v.lower()).ratio()
            if r > wert:
                bester, wert = v, r
        if bester and wert >= 0.85 and _abstand(k, bester.lower()) <= 2:
            return bester
        return None

    def pruefen(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        """Liefert (Vorschlag für den ganzen Text, [(alt, neu), …]). Leere Liste = nichts gefunden."""
        tokens = (text or "").split()
        aus: list[str] = []
        aenderungen: list[tuple[str, str]] = []
        i = 0
        while i < len(tokens):
            vorne, kern, hinten = _kern(tokens[i])
            # zwei Wörter, die zusammen ein bekannter Name sind („Gang Licht“ → „Ganglicht“)
            if i + 1 < len(tokens) and kern and len(kern) >= 3:
                v2, kern2, h2 = _kern(tokens[i + 1])
                zusammen = (kern + kern2).lower()
                if (not hinten and not v2 and kern2 and zusammen in self.woerter and len(zusammen) >= 6
                        and (kern.lower(), kern2.lower()) not in self.paare):
                    neu = self.woerter[zusammen]
                    aenderungen.append((f"{kern} {kern2}", neu))
                    aus.append(vorne + neu + h2)
                    i += 2
                    continue
            if kern and kern.lower() in self.trennen and kern.lower() not in self.woerter:
                neu = self.trennen[kern.lower()]   # versehentlich zusammengeschrieben („nächsteslied“)
                if i == 0 and kern[0].isupper():
                    neu = neu[0].upper() + neu[1:]
                aenderungen.append((kern, neu))
                aus.append(vorne + neu + hinten)
                i += 1
                continue
            if kern and not any(c.isdigit() for c in kern) and len(kern) >= 4 and kern.lower() not in self.woerter:
                vorschlag = self._aehnlich(kern)
                if vorschlag and i == 0 and kern[0].isupper() and vorschlag[0].islower():
                    vorschlag = vorschlag[0].upper() + vorschlag[1:]   # Satzanfang groß lassen
                if vorschlag:
                    aenderungen.append((kern, vorschlag))
                    aus.append(vorne + vorschlag + hinten)
                    i += 1
                    continue
            aus.append(tokens[i])
            i += 1
        return " ".join(aus), aenderungen
