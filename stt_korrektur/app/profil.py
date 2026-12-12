"""Haushaltsprofil: was trainiert wird.

Enthält die Befehlsgruppen, die nicht an einem Gerät hängen (Medien, Timer, Wecker, Ankündigung, Uhrzeit),
die Namenslisten (Playlisten, Radiosender, Künstler, Ankündigungstexte) und die Auswahl der Geräte,
Gerätenamen und Automationen.

Die Satzformen der Gruppen stammen aus den Automationen und Custom Sentences des Haushalts
(„Mediaplayer Medien abspielen“, „Mediaplayer Navigation“, „Mediaplayer Lautstärke“,
„Sprache: Wecker stellen“, sprachbefehle.yaml) bzw. aus den eingebauten Home-Assistant-Sätzen
(Timer stellen, Uhrzeit). Platzhalter werden mit echten Namen bzw. gut gestreuten Zahlen gefüllt –
nie alle Kombinationen ausgeschrieben.

Schreibweise in den Beschriftungen: Zahlen als Ziffern („Lautstärke auf 40 Prozent“, „7 Uhr 35“),
Mediennamen genau wie in Music Assistant („Best Songs STS V2“).
"""
from __future__ import annotations

import random

# ---------------------------------------------------------------- Standardprofil

STANDARD_PROFIL: dict = {
    "gruppen": {   # Befehlsgruppe → mittrainieren
        "medien_navigation": True, "medien_lautstaerke": True, "medien_abspielen": True,
        "timer": True, "wecker": True, "ankuendigung": True, "uhrzeit": True,
    },
    "playlisten": [],
    "radiosender": [],
    "kuenstler": [],
    "ankuendigungen": ["Essen ist fertig", "ich bin gleich da", "bitte runterkommen",
                       "das Abendessen ist fertig", "wir fahren gleich los"],
    "namen_aus": [],          # Gerätenamen/Aliase, die nicht trainiert werden (so sagt man es nie)
    "geraete_aus": [],        # Entitäten, die nicht trainiert werden
    "quellen": {},            # Automation / Custom-Sentences-Datei → Sätze ausschreiben (fehlt = Standard)
    "pro_name": 4,            # Sätze je Playlist / Sender / Künstler / Ankündigung
    "satzformen": {},         # eigene Satzformen je Liste (fehlt = Standard), siehe SATZFORMEN
}

# Automationen, deren Sätze die Befehlsgruppen bereits abdecken – standardmäßig nicht ausschreiben
GRUPPEN_AUTOMATIONEN = ("Mediaplayer Medien abspielen", "Mediaplayer Navigation", "Mediaplayer Lautstärke",
                        "Sprache: Wecker stellen")


def profil_pruefen(daten: dict | None, alt: dict | None = None) -> dict:
    """Übernimmt nur bekannte Felder in der erwarteten Form."""
    p = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
         for k, v in STANDARD_PROFIL.items()}
    for quelle in (alt or {}), (daten or {}):
        for k, v in quelle.items():
            if k not in p:
                continue
            if k == "satzformen" and isinstance(v, dict):
                for schl, zeilen in v.items():
                    if schl not in SATZFORMEN:
                        continue
                    zeilen = zeilen.splitlines() if isinstance(zeilen, str) else (zeilen or [])
                    liste = list(dict.fromkeys(" ".join(str(z).split()) for z in zeilen if str(z).strip()))
                    if liste and liste != SATZFORMEN[schl]["standard"]:
                        p["satzformen"][schl] = liste
                    else:
                        p["satzformen"].pop(schl, None)   # leer oder gleich Standard → Standard
            elif k == "quellen" and isinstance(v, dict):
                p["quellen"].update({str(q): bool(an) for q, an in v.items()})
            elif k == "gruppen" and isinstance(v, dict):
                p["gruppen"].update({g: bool(an) for g, an in v.items() if g in STANDARD_PROFIL["gruppen"]})
            elif isinstance(p[k], list) and isinstance(v, (list, str)):
                zeilen = v.splitlines() if isinstance(v, str) else v
                p[k] = list(dict.fromkeys(" ".join(str(z).split()) for z in zeilen if str(z).strip()))
            elif k == "pro_name":
                try:
                    p[k] = max(1, min(20, int(v)))
                except (TypeError, ValueError):
                    pass
    return p


def quelle_schluessel(herkunft: str) -> str:
    """„Automation „X“ (automation.x, aktiv)“ → „Automation „X““; „Eigene Sätze (custom_sentences/f.yaml)“ →
    „Eigene Sätze f.yaml“."""
    if herkunft.startswith("Automation „") or herkunft.startswith("Node-RED „"):
        return herkunft.split("“", 1)[0] + "“"
    if herkunft.startswith("Eigene Sätze (custom_sentences/"):
        return "Eigene Sätze " + herkunft.split("/", 1)[1].rstrip(")")
    return herkunft


def quelle_standard(schluessel: str) -> bool:
    """Standard: Automationen ausschreiben – außer denen, die eine Befehlsgruppe abdeckt.
    Custom Sentences nicht ausschreiben: Timer, Wecker, Ankündigung und Uhrzeit decken die Befehlsgruppen ab."""
    if schluessel.startswith("Eigene Sätze"):
        return False
    return not any(f"„{a}“" in schluessel for a in GRUPPEN_AUTOMATIONEN)


def quelle_aktiv(profil: dict, herkunft: str) -> bool:
    k = quelle_schluessel(herkunft)
    return bool(profil.get("quellen", {}).get(k, quelle_standard(k)))


# ---------------------------------------------------------------- Wiederholungen

def _wort(w: str) -> str:
    return "".join(c for c in w.lower() if c.isalnum())


def wiederholungen_fuer(satz: str, schwierig: set[str]) -> int:
    """Wie oft ein Satz je Person und Echo aufgenommen wird – Vielfalt schlägt Wiederholung:
    2 als Standard; kurze Befehle (2 Wörter) 3, Ein-Wort-Befehle 4;
    +1, wenn ein Wort im Alltag schon falsch erkannt wurde (Korrekturliste). Höchstens 4."""
    woerter = [_wort(w) for w in satz.split() if _wort(w)]
    n = 4 if len(woerter) <= 1 else 3 if len(woerter) == 2 else 2
    if any(len(w) >= 4 and w in schwierig for w in woerter):
        n += 1
    return min(4, n)


def schwierige_woerter(korrekturen: list[dict]) -> set[str]:
    """Wörter, die im Alltag falsch erkannt wurden: was in der Korrekturliste als „gemeint“ steht
    bzw. vom Klangvergleich vorgeschlagen wurde."""
    woerter: set[str] = set()
    for k in korrekturen:
        if k.get("status") == "ignoriert":
            continue
        for text in (k.get("aenderung"), k.get("vorschlag")):
            woerter |= {_wort(w) for w in (text or "").split() if len(_wort(w)) >= 4}
    return woerter


# ---------------------------------------------------------------- Befehlsgruppen

GRUPPEN_INFO = {
    "medien_navigation": ("Medien: Navigation", "weiter, zurück, Pause, Stopp, nächstes Lied, Zufallswiedergabe …",
                          "Automation „Mediaplayer Navigation“"),
    "medien_lautstaerke": ("Medien: Lautstärke", "lauter, leiser, Lautstärke auf 4, Lautstärke auf 40 Prozent",
                           "Automation „Mediaplayer Lautstärke“"),
    "medien_abspielen": ("Medien: Abspielen", "Playlisten, Radiosender und Künstler aus den Listen unten",
                         "Automation „Mediaplayer Medien abspielen“"),
    "timer": ("Timer", "Timer stellen, beenden, Status – Dauer gut gestreut",
              "Home Assistant (eingebaut) + sprachbefehle.yaml"),
    "wecker": ("Wecker", "Wecker stellen (Uhrzeit wie „7 Uhr 35“), abfragen, stoppen, schlummern, überspringen",
               "Automation „Sprache: Wecker stellen“ + sprachbefehle.yaml"),
    "ankuendigung": ("Ankündigung", "„Ankündigung …“ mit den Texten unten", "sprachbefehle.yaml"),
    "uhrzeit": ("Uhrzeit", "wie spät ist es, Uhrzeit", "Home Assistant (eingebaut) + sprachbefehle.yaml"),
}

NAVIGATION = [
    "weiter", "zurück", "Pause", "Stopp", "nächstes Lied", "nächster Song", "nächster Titel",
    "vorheriges Lied", "letztes Lied", "Lied überspringen", "überspringe das Lied",
    "noch mal von vorne", "von vorne", "das Lied neu starten", "starte das Lied neu", "wiederholen",
    "zum Anfang", "pausieren", "pausiere die Musik", "die Musik anhalten", "halte die Musik an",
    "fortsetzen", "spiel weiter", "die Musik fortsetzen", "weiterspielen", "Wiedergabe starten",
    "Musik aus", "Wiedergabe beenden", "beende die Wiedergabe", "stoppe die Musik",
    "Zufallswiedergabe an", "Zufallswiedergabe aus", "schalte die Zufallswiedergabe ein",
    "mische die Playlist", "zufällige Reihenfolge", "der Reihe nach", "normale Reihenfolge",
]

LAUTSTAERKE_FEST = [
    "lauter", "leiser", "mach lauter", "mach leiser", "mach die Musik lauter", "mach die Musik leiser",
    "die Musik lauter", "die Musik leiser", "erhöhe die Lautstärke", "reduziere die Lautstärke",
]

TIMER_STELLEN = ["stell einen Timer auf {dauer}", "stelle einen Timer auf {dauer}", "setze einen Timer auf {dauer}",
                 "starte einen Timer für {dauer}", "Timer auf {dauer}", "Timer für {dauer}", "{dauer} Timer",
                 "stell einen Timer für {dauer}"]
TIMER_DAUER = (["1 Minute"] + [f"{m} Minuten" for m in (2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 20, 25, 30, 40, 45, 50)]
               + ["1 Stunde", "2 Stunden", "1 Stunde 20 Minuten", "1 Stunde 30 Minuten", "2 Stunden 15 Minuten"]
               + ["30 Sekunden", "45 Sekunden", "90 Sekunden"])
TIMER_SONST = [
    "beende den Timer", "lösche den Timer", "stoppe den Timer", "deaktiviere den Timer", "den Timer löschen",
    "lösche alle Timer", "stoppe alle Timer", "alle Timer beenden",
    "welche Timer laufen", "wie läuft der Timer", "was macht der Timer", "ist noch ein Timer an",
    "wie lange läuft der Timer noch",
]

WECKER_STELLEN = [
    "stell einen Wecker für morgen um {uhrzeit}", "stelle den Wecker auf {uhrzeit}", "stell mir einen Wecker um {uhrzeit}",
    "weck mich morgen um {uhrzeit}", "weck mich um {uhrzeit}", "Wecker um {uhrzeit}", "Wecker für morgen früh um {uhrzeit}",
    "stell einen Wecker werktags um {uhrzeit}", "stell den Wecker täglich auf {uhrzeit}",
    "weck mich am Wochenende um {uhrzeit}", "stell einen Wecker jeden {tag} um {uhrzeit}", "weck mich jeden {tag} um {uhrzeit}",
]
WOCHENTAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
WECKER_SONST = [
    "wann klingelt der Wecker", "ist ein Wecker gestellt", "habe ich einen Wecker gestellt",
    "welcher Wecker ist gestellt", "welche Wecker gibt es",
    "Wecker aus", "Wecker stopp", "stoppe den Wecker", "schalt den Wecker aus",
    "schlummern", "Snooze", "noch ein paar Minuten",
    "überspringe den nächsten Wecker", "lösche den Wecker", "deaktiviere den nächsten Wecker",
]

UHRZEIT = ["wie spät ist es", "Uhrzeit", "wie viel Uhr ist es"]

PLAYLIST_FORMEN = ["spiel die Playlist {name}", "spiel Playlist {name}", "spiele die Playlist {name}",
                   "spiel die Playlist {name} zufällig", "starte die Playlist {name}", "spiel die Playlist {name} gemischt"]
RADIO_FORMEN = ["spiel {name}", "spiele {name}", "starte {name}", "spiel {name} ab",
                "spiel Radio {name}", "spiel den Radiosender {name}"]
KUENSTLER_FORMEN = ["spiel Musik von {name}", "spiele Musik von {name}", "spiel Lieder von {name}",
                    "spiel Songs von {name}", "spiel Musik von {name} zufällig"]
LAUTSTAERKE_ZAHL = ["Lautstärke auf {zahl}", "Lautstärke {zahl}"]
LAUTSTAERKE_PROZENT = ["Lautstärke auf {prozent} Prozent"]
ANKUENDIGUNG_FORMEN = ["Ankündigung {text}"]

# Jede Liste ist in der Oberfläche bearbeitbar (Haushaltsprofil → Befehlsgruppen → „Sätze anpassen“).
# Platzhalter werden mit echten Namen bzw. gut gestreuten Werten gefüllt.
SATZFORMEN: dict[str, dict] = {
    "navigation": {"gruppe": "medien_navigation", "titel": "Sätze", "platzhalter": [], "standard": NAVIGATION},
    "lautstaerke": {"gruppe": "medien_lautstaerke", "titel": "ohne Zahl", "platzhalter": [], "standard": LAUTSTAERKE_FEST},
    "lautstaerke_zahl": {"gruppe": "medien_lautstaerke", "titel": "mit Stufe 1–10", "platzhalter": ["{zahl}"],
                         "standard": LAUTSTAERKE_ZAHL},
    "lautstaerke_prozent": {"gruppe": "medien_lautstaerke", "titel": "mit Prozent", "platzhalter": ["{prozent}"],
                            "standard": LAUTSTAERKE_PROZENT},
    "playlist": {"gruppe": "medien_abspielen", "titel": "Playlisten", "platzhalter": ["{name}"], "standard": PLAYLIST_FORMEN},
    "radio": {"gruppe": "medien_abspielen", "titel": "Radiosender", "platzhalter": ["{name}"], "standard": RADIO_FORMEN},
    "kuenstler": {"gruppe": "medien_abspielen", "titel": "Künstler", "platzhalter": ["{name}"], "standard": KUENSTLER_FORMEN},
    "timer_stellen": {"gruppe": "timer", "titel": "Timer stellen", "platzhalter": ["{dauer}"], "standard": TIMER_STELLEN},
    "timer_sonst": {"gruppe": "timer", "titel": "Timer abfragen/beenden", "platzhalter": [], "standard": TIMER_SONST},
    "wecker_stellen": {"gruppe": "wecker", "titel": "Wecker stellen", "platzhalter": ["{uhrzeit}", "{tag}"],
                       "standard": WECKER_STELLEN},
    "wecker_sonst": {"gruppe": "wecker", "titel": "Wecker abfragen/stoppen", "platzhalter": [], "standard": WECKER_SONST},
    "ankuendigung": {"gruppe": "ankuendigung", "titel": "Sätze", "platzhalter": ["{text}"], "standard": ANKUENDIGUNG_FORMEN},
    "uhrzeit": {"gruppe": "uhrzeit", "titel": "Sätze", "platzhalter": [], "standard": UHRZEIT},
}


def formen(profil: dict, schluessel: str) -> list[str]:
    """Satzformen einer Liste: eigene aus dem Profil, sonst Standard."""
    return list((profil.get("satzformen") or {}).get(schluessel) or SATZFORMEN[schluessel]["standard"])


def _fuellen(form: str, **werte) -> str:
    for k, v in werte.items():
        form = form.replace("{" + k + "}", str(v))
    return " ".join(form.split())


def _uhrzeit(rnd: random.Random, frueh: bool = False) -> str:
    """Weckzeit: überwiegend früh am Morgen, ab und zu später (Mittagsschlaf, Schichtdienst)."""
    stunden = [4, 5, 5, 6, 6, 6, 6, 7, 7, 7, 7, 8, 8, 9, 9, 10, 11]
    if not frueh:
        stunden += [13, 14, 15, 22]
    stunde = rnd.choice(stunden)
    minute = rnd.choice([0, 0, 0, 5, 10, 15, 15, 20, 25, 30, 30, 35, 40, 45, 45, 50, 55, 7, 12, 23, 38, 52])
    return f"{stunde} Uhr" if minute == 0 else f"{stunde} Uhr {minute}"


def _ziehen(liste: list[str], anzahl: int, rnd: random.Random) -> list[str]:
    liste = list(dict.fromkeys(liste))
    rnd.shuffle(liste)
    return liste[:anzahl]


def gruppe_saetze(gruppe: str, profil: dict, anzahl: int, seed: str = "") -> list[tuple[str, str]]:
    """Liefert (Satz, Herkunft) für eine Befehlsgruppe – höchstens `anzahl` Sätze
    (bei „Abspielen“ und „Ankündigung“: `pro_name` je Name)."""
    rnd = random.Random(f"{gruppe}|{seed}")
    titel, _beschr, quelle = GRUPPEN_INFO[gruppe]
    herkunft = f"Befehlsgruppe „{titel}“ – {quelle}"
    pro_name = int(profil.get("pro_name", 4))
    s: list[str] = []
    if gruppe == "medien_navigation":
        s = _ziehen(formen(profil, "navigation"), anzahl, rnd)
    elif gruppe == "medien_lautstaerke":
        zahlen = [_fuellen(f, zahl=n) for f in formen(profil, "lautstaerke_zahl") for n in range(1, 11)]
        prozent = [_fuellen(f, prozent=p) for f in formen(profil, "lautstaerke_prozent") for p in range(10, 101, 5)]
        fest = _ziehen(formen(profil, "lautstaerke"), max(1, anzahl // 3), rnd)
        rest = anzahl - len(fest)
        s = fest + _ziehen(zahlen, rest // 2, rnd) + _ziehen(prozent, rest - rest // 2, rnd)
    elif gruppe == "medien_abspielen":
        for schl, liste in (("playlist", "playlisten"), ("radio", "radiosender"), ("kuenstler", "kuenstler")):
            for name in profil.get(liste, []):
                s += _ziehen([_fuellen(f, name=name) for f in formen(profil, schl)], pro_name, rnd)
    elif gruppe == "timer":
        n_stellen = max(1, round(anzahl * 0.65))
        dauern = _ziehen(TIMER_DAUER, n_stellen, rnd)
        stellen = formen(profil, "timer_stellen")
        s = [_fuellen(rnd.choice(stellen), dauer=d) for d in dauern]
        s += _ziehen(formen(profil, "timer_sonst"), anzahl - len(s), rnd)
    elif gruppe == "wecker":
        n_stellen = max(1, round(anzahl * 0.6))
        stellen = formen(profil, "wecker_stellen")
        vorlagen = stellen * (n_stellen // len(stellen) + 1)
        rnd.shuffle(vorlagen)
        for v in vorlagen[:n_stellen]:
            s.append(_fuellen(v, uhrzeit=_uhrzeit(rnd, "früh" in v), tag=rnd.choice(WOCHENTAGE)))
        s += _ziehen(formen(profil, "wecker_sonst"), anzahl - len(s), rnd)
    elif gruppe == "ankuendigung":
        fs = formen(profil, "ankuendigung")
        s = [_fuellen(rnd.choice(fs), text=t) for t in profil.get("ankuendigungen", [])]
    elif gruppe == "uhrzeit":
        s = formen(profil, "uhrzeit")
    return [(satz, herkunft) for satz in dict.fromkeys(s)]


def alle_gruppen_saetze(profil: dict, anzahl: int, seed: str = "") -> list[tuple[str, str]]:
    ergebnis: list[tuple[str, str]] = []
    for gruppe, an in profil.get("gruppen", {}).items():
        if an and gruppe in GRUPPEN_INFO:
            ergebnis += gruppe_saetze(gruppe, profil, anzahl, seed)
    return ergebnis
