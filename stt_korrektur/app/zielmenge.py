"""Zielmenge: wie viele Trainingsaufnahmen braucht welches Gerät, welcher Name, welche Befehlsgruppe –
verteilt auf Personen und Echos – und welche Sätze gehören in die nächste Runde.

Einheiten
  geraet:<entity_id>          ein Gerät mit den Namen, die man tatsächlich sagt
  medien:<art>:<name>         eine Playlist, ein Radiosender, ein Künstler
  gruppe:<id>                 Befehlsgruppe ohne Gerät (Navigation, Lautstärke, Timer, Wecker, Ankündigung, Uhrzeit)

Ziel je Einheit (Summe über alle Personen und Echos)
  Grundwert + Nutzung im Alltag + Fehler im Alltag + Verwechslungsgefahr, begrenzt (Geräte/Namen 10–50).

Verteilung
  Person: nach Sprechanteil. Echo: nach der Nutzung dieser Einheit am jeweiligen Echo, gemischt mit der
  allgemeinen Nutzung des Echos (Raum-Relevanz – was man im Wohnzimmer schaltet, wird vor allem dort aufgenommen).

Bestand
  Trainingsaufnahmen (nicht unbrauchbar) dieser Person an diesem Echo, deren Satz zur Einheit passt.
  Alltagsbefehle zählen nicht – sie sind die Testmenge.
"""
from __future__ import annotations

import math
import random
import re
from datetime import date

from korrektur import _aehnlichkeit
from profil import GRUPPEN_INFO, wiederholungen_fuer, schwierige_woerter

GRUPPE_GRUND = {"medien_navigation": 30, "medien_lautstaerke": 24, "timer": 24, "wecker": 24,
                "ankuendigung": 8, "uhrzeit": 8}
GRUPPE_GRENZEN = (8, 60)
NAME_GRUND = 12
NAME_GRENZEN = (10, 50)
AMPEL = ((70, "gruen"), (30, "gelb"), (0, "rot"))
BEREIT_PROZENT = 70          # ab hier lohnt sich das erste Training (Hauptperson am Haupt-Echo)

# Erkennen, zu welcher Befehlsgruppe ein Satz gehört (in dieser Reihenfolge prüfen)
GRUPPE_MUSTER = [
    ("ankuendigung", r"^ankündigung\b"),
    ("uhrzeit", r"\buhrzeit\b|\bwie spät\b|\bwie viel uhr\b"),
    ("wecker", r"\bwecker\b|\bweck mich\b|\bschlummern\b|\bsnooze\b|\bpaar minuten\b"),
    ("timer", r"\btimer\b"),
    ("medien_lautstaerke", r"\blauter\b|\bleiser\b|\blautstärke\b"),
    ("medien_navigation", r"\bweiter\b|\bzurück\b|\bpause\b|\bpausier|\bstopp?\b|\bnächste[rsn]? (lied|song|titel)|"
                          r"^nächste[rsn]?$|\bvorherige|\bletzte[rsn]? (lied|song|titel)|überspring|von vorne|neu starten|"
                          r"\bwiederholen\b|zum anfang|fortsetzen|fortfahren|weiterspielen|\bwiedergabe\b|\bmusik aus\b|"
                          r"\banhalten\b|\bhalte .* an\b|zufall|\bmische\b|reihenfolge|reihe nach"),
]


def _n(text: str) -> str:
    """Vergleichsform: klein, ohne Leer- und Satzzeichen (Kücheninsel Licht = Kücheninsellicht)."""
    return re.sub(r"[^a-z0-9äöüß]", "", (text or "").lower())


def einheiten_bilden(profil_uebersicht: dict) -> list[dict]:
    """Alle Einheiten aus dem Haushaltsprofil (nur ausgewählte Geräte, Namen und Gruppen)."""
    p = profil_uebersicht["profil"]
    geraete_aus = set(p.get("geraete_aus", []))
    namen_aus = {n.lower() for n in p.get("namen_aus", [])}
    einheiten: list[dict] = []
    for g in profil_uebersicht.get("geraete", []):
        if g["entity_id"] in geraete_aus:
            continue
        namen = [n for n in g["namen"] if n.lower() not in namen_aus]
        if not namen:
            continue
        einheiten.append({"key": "geraet:" + g["entity_id"], "art": "geraet", "titel": namen[0],
                          "typ": g.get("art", ""), "namen": namen})
    for a in profil_uebersicht.get("automationen", []):
        titel = a["quelle"].replace("Automation „", "").replace("Node-RED „", "Node-RED: ").rstrip("“")
        einheiten.append({"key": "quelle:" + a["quelle"], "art": "automation", "titel": titel,
                          "typ": "automation" if a["quelle"].startswith(("Automation", "Node-RED")) else "eigene", "namen": a["namen"],
                          "saetze": a.get("saetze", [])})
    gruppen = p.get("gruppen", {})
    if gruppen.get("medien_abspielen", True):
        for art, liste in (("playlist", p.get("playlisten", [])), ("radio", p.get("radiosender", [])),
                           ("kuenstler", p.get("kuenstler", []))):
            for name in liste:
                einheiten.append({"key": f"medien:{art}:{name}", "art": "medien", "titel": name,
                                  "typ": art, "namen": [name]})
    from profil import SATZFORMEN, formen
    for gid, an in gruppen.items():
        if an and gid in GRUPPE_GRUND:
            vorlagen = [f for schl, info in SATZFORMEN.items() if info["gruppe"] == gid for f in formen(p, schl)]
            einheiten.append({"key": "gruppe:" + gid, "art": "gruppe", "titel": GRUPPEN_INFO[gid][0],
                              "typ": gid, "namen": [], "vorlagen": vorlagen,
                              "saetze": (profil_uebersicht.get("gruppen_saetze") or {}).get(gid, [])})
    return einheiten


class Einordner:
    """Ordnet einen Satz einer Einheit zu: Mediennamen vor Gerätenamen vor Befehlsgruppen.
    Längere Namen zuerst (Best Songs STS V2 vor Best Songs STS vor Best Songs)."""

    def __init__(self, einheiten: list[dict]):
        namen, kurz = [], []
        for e in einheiten:
            for n in e["namen"]:
                if len(_n(n)) >= 3:
                    namen.append((0 if e["art"] == "medien" else 1, -len(_n(n)), _n(n), e["key"]))
                elif _n(n) and e["art"] == "medien":   # kurze Sendernamen („Ö3“, „FM4“) nur als ganzes Wort
                    kurz.append((re.compile(r"(?<!\w)" + re.escape(" ".join(n.lower().split())) + r"(?!\w)"), e["key"]))
        self.namen = sorted(namen)
        self.kurz = kurz
        aktiv = {e["key"] for e in einheiten}
        self.gruppen = [(g, re.compile(m)) for g, m in GRUPPE_MUSTER if "gruppe:" + g in aktiv]
        # eigene Satzformen der Gruppen (Platzhalter = beliebiger Text) – genauer als die Stichwort-Muster
        self.vorlagen = []
        for e in einheiten:
            for v in e.get("vorlagen", []):
                teile = re.split(r"\{[a-z]+\}", " ".join(v.lower().split()))
                muster = ".+".join(re.escape(t) for t in teile)
                self.vorlagen.append((re.compile("^" + muster + "$"), e["key"]))

        # Satzvorlagen der Automationen / Node-RED-Nodes („wie warm ist es [im] {raum}“) mit hassil –
        # derselben Bibliothek, mit der Home Assistant diese Sätze erkennt
        self._satz_intents, self._satz_slots, self._satz_cache = None, {}, {}
        try:
            from hassil import Intents
            from hassil.intents import WildcardSlotList
            daten, slots = {"language": "de", "intents": {}}, {}
            for e in einheiten:
                gueltig = []
                for v in e.get("saetze") or []:
                    if "<" in v:   # Verweise auf Regeln von Home Assistant (<name>, <area> …) kennt das Add-on nicht
                        continue
                    try:
                        from hassil.parse_expression import parse_sentence
                        parse_sentence(v)
                    except Exception:   # noqa: BLE001 – Vorlage, die hassil nicht versteht, auslassen
                        continue
                    gueltig.append(v)
                    for name in re.findall(r"\{(\w+)", v):
                        slots[name] = WildcardSlotList(name)
                if gueltig:
                    daten["intents"][e["key"]] = {"data": [{"sentences": gueltig}]}
            if daten["intents"]:
                self._satz_intents, self._satz_slots = Intents.from_dict(daten), slots
        except Exception:   # noqa: BLE001
            self._satz_intents = None

    def _vorlage(self, satz: str) -> str:
        if self._satz_intents is None or not satz:
            return ""
        k = " ".join(satz.lower().split())
        if k not in self._satz_cache:
            try:
                from hassil import recognize
                r = recognize(satz, self._satz_intents, slot_lists=self._satz_slots)
                self._satz_cache[k] = r.intent.name if r else ""
            except Exception:   # noqa: BLE001
                self._satz_cache[k] = ""
        return self._satz_cache[k]

    def __call__(self, satz: str) -> str:
        n = _n(satz)
        for _rang, _laenge, name, key in self.namen:
            if name in n:
                return key
        for muster, key in self.kurz:
            if muster.search((satz or "").lower()):
                return key
        key = self._vorlage(satz)   # Sätze mit Platzhaltern aus Automationen / Node-RED
        if key:
            return key
        klein = " ".join((satz or "").lower().split())
        for muster, key in self.vorlagen:
            if muster.match(klein.rstrip(".!?")):
                return key
        for g, muster in self.gruppen:
            if muster.search(klein):
                return "gruppe:" + g
        return ""


def _alltag_text(e: dict) -> str:
    return e.get("beschriftung") or e.get("gesprochen") or e.get("stt") or ""


def _verwechselt(e: dict) -> bool:
    """Von dir beschriftet und anders, als Whisper es gehört hat (Groß/klein, Leer- und Satzzeichen egal)."""
    if not e.get("beschriftung") or not e.get("stt"):
        return False
    return _n(e["beschriftung"]) != _n(e["stt"])


def _fehler(e: dict) -> bool:
    return (e.get("ergebnis") in ("nicht_verstanden", "ohne_wirkung", "fehler")
            or e.get("status") in ("kein_abgleich", "aktion_ungueltig", "aktion_fehlt", "fehler"))


def plan_berechnen(einheiten: list[dict], index: list[dict], korrekturen: list[dict],
                   personen: list[dict], satelliten: list[dict]) -> dict:
    """Ziel und Bestand je Einheit, Person und Echo."""
    einordnen = Einordner(einheiten)
    keys = [e["key"] for e in einheiten]
    echos = [s["entity_id"] for s in satelliten] or ["?"]
    echo_name = {s["entity_id"]: s.get("name", s["entity_id"]) for s in satelliten}
    raum = {s["entity_id"]: s.get("raum", "") for s in satelliten}

    # --- Alltag: Nutzung und Fehler je Einheit, Nutzung je Echo
    nutzung = {k: 0 for k in keys}
    fehler = {k: 0 for k in keys}
    je_echo = {k: {e: 0 for e in echos} for k in keys}
    echo_gesamt = {e: 0 for e in echos}
    for e in index:
        if e.get("status") == "training" or e.get("unbrauchbar") or e.get("kein_befehl"):
            continue
        k = einordnen(_alltag_text(e))
        ec = e.get("echo", "")
        if ec in echo_gesamt:
            echo_gesamt[ec] += 1
        if not k:
            continue
        nutzung[k] += 1
        verwechselt = _verwechselt(e)
        if _fehler(e) or verwechselt:
            fehler[k] += 1
        if verwechselt:   # z. B. „Fernsehlicht“ gesagt, „Couchlicht“ gehört: beide Einheiten brauchen mehr
            k_falsch = einordnen(e.get("stt", ""))
            if k_falsch and k_falsch != k:
                fehler[k_falsch] += 1
        if ec in je_echo[k]:
            je_echo[k][ec] += 1
    for kr in korrekturen:   # bestätigte Fehlerkennungen: jedes Mal, als der Satz falsch ankam
        if kr.get("status") == "korrigiert" and kr.get("aenderung"):
            k = einordnen(kr["aenderung"])
            if k:
                fehler[k] += min(5, int(kr.get("anzahl") or 1))

    # --- Verwechslungsgefahr: ähnlich klingende Namen anderer Einheiten
    verwechselbar: dict[str, str] = {}
    mit_namen = [(e["key"], n) for e in einheiten for n in e["namen"]]
    for i, (k1, n1) in enumerate(mit_namen):
        for k2, n2 in mit_namen[i + 1:]:
            if k1 != k2 and _aehnlichkeit(n1, n2) >= 0.78:
                verwechselbar.setdefault(k1, n2)
                verwechselbar.setdefault(k2, n1)

    # --- Ziel je Einheit
    ziele: dict[str, int] = {}
    gruende: dict[str, list[str]] = {}
    for e in einheiten:
        k = e["key"]
        if e["art"] == "gruppe":
            z, (lo, hi) = GRUPPE_GRUND.get(e["typ"], 12), GRUPPE_GRENZEN
            g = [f"Grundwert {z}" + (" (kurze Befehle)" if e["typ"] == "medien_navigation" else "")]
        else:
            z, (lo, hi) = NAME_GRUND, NAME_GRENZEN
            g = [f"Grundwert {z}"]
        if nutzung[k]:
            plus = min(10, (nutzung[k] + 1) // 2)
            z += plus
            g.append(f"{nutzung[k]}× im Alltag (+{plus})")
        if fehler[k]:
            plus = min(16, 4 * fehler[k])
            z += plus
            g.append(f"{fehler[k]}× falsch erkannt oder nicht ausgeführt (+{plus})")
        if k in verwechselbar:
            z += 8
            g.append(f"klingt ähnlich wie „{verwechselbar[k]}“ (+8)")
        ziele[k] = max(lo, min(hi, z))
        gruende[k] = g

    # --- Anteile: Person nach Sprechanteil, Echo je Einheit (Raum-Relevanz)
    personen = [p for p in personen if p.get("id")]
    summe_p = sum(max(0, int(p.get("anteil", 0))) for p in personen)
    p_anteil = {p["id"]: (max(0, int(p.get("anteil", 0))) / summe_p if summe_p else 1 / max(1, len(personen)))
                for p in personen}
    total = sum(echo_gesamt.values())
    e_allg = {e: (echo_gesamt[e] + 3) / (total + 3 * len(echos)) for e in echos}

    def e_anteil(k: str) -> dict[str, float]:
        n = sum(je_echo[k].values())
        return {e: (je_echo[k][e] + 3 * e_allg[e]) / (n + 3) for e in echos}

    # --- Bestand: Trainingsaufnahmen je Person, Echo, Einheit (+ welche Sätze schon da sind)
    bestand: dict[tuple, int] = {}
    saetze_da: dict[tuple, dict[str, int]] = {}
    gueltig_pe = {(p["id"], ec) for p in personen if p.get("id") for ec in echos}
    auf = {"training": 0, "unbrauchbar": 0, "ohne_zuordnung": 0, "nicht_einordenbar": 0, "ueber_ziel": 0, "zaehlt": 0}
    nicht_einordenbar_beispiele: dict[str, int] = {}
    for e in index:
        if e.get("status") != "training":
            continue
        auf["training"] += 1
        if e.get("unbrauchbar"):
            auf["unbrauchbar"] += 1
            continue
        satz = e.get("beschriftung") or e.get("gesprochen", "")
        k = einordnen(satz)
        if (e.get("person", ""), e.get("echo", "")) not in gueltig_pe:
            auf["ohne_zuordnung"] += 1
        elif not k:
            auf["nicht_einordenbar"] += 1
            nicht_einordenbar_beispiele[satz] = nicht_einordenbar_beispiele.get(satz, 0) + 1
        pe = (e.get("person", ""), e.get("echo", ""))
        d = saetze_da.setdefault(pe, {})
        d[_n(satz)] = d.get(_n(satz), 0) + 1
        if k:
            bestand[(pe[0], pe[1], k)] = bestand.get((pe[0], pe[1], k), 0) + 1

    einheiten_aus = []
    kombis = {(p["id"], ec): {"ziel": 0, "hat": 0} for p in personen for ec in echos}
    for e in einheiten:
        k = e["key"]
        ea = e_anteil(k)
        je = {}
        for p in personen:
            for ec in echos:
                anteil = p_anteil[p["id"]] * ea[ec]
                z = ziele[k] * anteil
                z = math.ceil(z) if anteil >= 0.08 else round(z)
                hat = bestand.get((p["id"], ec, k), 0)
                je[f"{p['id']}|{ec}"] = {"ziel": z, "hat": hat}
                kombis[(p["id"], ec)]["ziel"] += z
                kombis[(p["id"], ec)]["hat"] += min(hat, z)
        haupt_echo = max(echos, key=lambda x: ea[x])
        einheiten_aus.append({**e, "ziel": ziele[k], "gruende": gruende[k], "je": je,
                              "nutzung": nutzung[k], "fehler": fehler[k],
                              "haupt_echo": echo_name.get(haupt_echo, haupt_echo) if sum(je_echo[k].values()) else ""})

    def ampel(prozent: int) -> str:
        return next(f for grenze, f in AMPEL if prozent >= grenze)

    namen_p = {p["id"]: p.get("name", p["id"]) for p in personen}
    kombi_liste = []
    for (pid, ec), w in kombis.items():
        if w["ziel"] <= 0:
            continue
        prozent = round(100 * w["hat"] / w["ziel"]) if w["ziel"] else 0
        kombi_liste.append({"person": pid, "person_name": namen_p[pid], "echo": ec,
                            "echo_name": echo_name.get(ec, ec), "raum": raum.get(ec, ""),
                            "ziel": w["ziel"], "hat": w["hat"], "prozent": prozent, "ampel": ampel(prozent)})
    kombi_liste.sort(key=lambda x: (-x["ziel"], -x["hat"]))   # bei Gleichstand: wo schon aufgenommen wird
    gz = sum(k["ziel"] for k in kombi_liste)
    gh = sum(k["hat"] for k in kombi_liste)
    haupt = kombi_liste[0] if kombi_liste else None
    return {
        "einheiten": einheiten_aus,
        "kombis": kombi_liste,
        "gesamt": {"ziel": gz, "hat": gh, "prozent": round(100 * gh / gz) if gz else 0,
                   "bereit": bool(haupt and haupt["prozent"] >= BEREIT_PROZENT),
                   "bereit_ab": BEREIT_PROZENT,
                   "haupt": f"{haupt['person_name']} · {haupt['echo_name']}" if haupt else ""},
        "aufschluesselung": {**auf, "zaehlt": gh, "ueber_ziel": max(0, auf["training"] - auf["unbrauchbar"]
                                                                   - auf["ohne_zuordnung"] - auf["nicht_einordenbar"] - gh),
                             "nicht_einordenbar_beispiele": sorted(nicht_einordenbar_beispiele.items(),
                                                                   key=lambda x: -x[1])[:8]},
        "_saetze_da": saetze_da,
    }


def naechste_runde(plan: dict, pool: list[tuple[str, str]], person: str, echo: str,
                   korrekturen: list[dict], aufnahmen: int = 90) -> list[dict]:
    """Sätze für die nächste Runde dieser Person an diesem Echo: zuerst die größten Lücken,
    je Einheit verschiedene Satzformen, bevorzugt noch nicht aufgenommene Sätze. ~`aufnahmen` Aufnahmen."""
    einordnen = Einordner(plan["einheiten"])
    schwierig = schwierige_woerter(korrekturen)
    da = plan["_saetze_da"].get((person, echo), {})
    je_einheit: dict[str, list[tuple[str, str]]] = {}
    for satz, quelle in pool:
        k = einordnen(satz)
        if k:
            je_einheit.setdefault(k, []).append((satz, quelle))
    rnd = random.Random(f"{person}|{echo}|{date.today().isoformat()}")
    for liste in je_einheit.values():
        rnd.shuffle(liste)
        liste.sort(key=lambda s: da.get(_n(s[0]), 0))     # noch nicht (oft) aufgenommene zuerst

    luecken = []
    for e in plan["einheiten"]:
        w = e["je"].get(f"{person}|{echo}", {"ziel": 0, "hat": 0})
        luecke = w["ziel"] - w["hat"]
        if luecke > 0 and je_einheit.get(e["key"]):
            luecken.append([luecke, e])
    luecken.sort(key=lambda x: -x[0])

    gewaehlt: list[dict] = []
    schon: set[str] = set()
    summe = 0
    gezogen: dict[str, int] = {}
    while luecken and summe < aufnahmen:
        weiter = []
        for eintrag in luecken:
            luecke, e = eintrag
            liste = je_einheit[e["key"]]
            i = gezogen.get(e["key"], 0)
            if i >= len(liste) or luecke <= 0:
                continue
            satz, quelle = liste[i]
            gezogen[e["key"]] = i + 1
            if _n(satz) in schon:
                weiter.append(eintrag)
                continue
            schon.add(_n(satz))
            wdh = min(wiederholungen_fuer(satz, schwierig), max(1, luecke))
            gewaehlt.append({"satz": satz, "quelle": quelle, "einheit": e["titel"], "key": e["key"], "wdh": wdh})
            summe += wdh
            eintrag[0] = luecke - wdh
            weiter.append(eintrag)
            if summe >= aufnahmen:
                break
        luecken = sorted((x for x in weiter if x[0] > 0), key=lambda x: -x[0])
    return gewaehlt
