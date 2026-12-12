"""Prozessschritte, Ausführungsstatus und Bearbeitungsstatus eines Befehls (ab 2.35).

- Prozessschritte: was das Add-on gemacht hat (Aufbereitung, STT, Regel, Vereinheitlichung)
- Ausführungsstatus: was am Ende herauskam – automatisch, ändert sich nie
- Bearbeitungsstatus: was du danach damit gemacht hast

Alles wird aus den gespeicherten Feldern eines Verlaufseintrags berechnet, damit auch ältere
Einträge (vor 2.35) ohne Umbau richtig angezeigt werden.
"""
from __future__ import annotations

import time
from datetime import datetime

from speicher import KEIN_TEXT

# Ausführungsstatus
AUSF = {
    "ausgefuehrt": "✓ ausgeführt",
    "ausgefuehrt_regel": "✓ ausgeführt (mit Regel)",
    "nicht_verstanden": "✗ nicht verstanden",
    "nicht_verstanden_regel": "✗ nicht verstanden (mit Regel)",
    "kein_text": "∅ kein Text",
    "stt_fehler": "✗ STT-Fehler",
    "ausstehend": "… Ergebnis ausstehend",
}
ZU_PRUEFEN = {"nicht_verstanden", "nicht_verstanden_regel", "kein_text", "stt_fehler"}

# Bearbeitungsstatus
BEARB = {
    "zu_pruefen": "● zu prüfen",
    "korrigiert": "✎ Text manuell korrigiert",
    "leer": "∅ Leer (trotzdem trainieren)",
    "ungueltig": "✗ kein gültiger Befehl",
    "ignoriert": "⊘ ignoriert",
}

# HA-Ergebnis (bis 2.34 gespeichert) → von Home Assistant angenommen?
_ANGENOMMEN = {"ausgefuehrt": True, "ohne_wirkung": True, "nicht_verstanden": False, "fehler": False}


def angenommen_aus(ha_ergebnis: str | None, ha_grund: str = "") -> bool | None:
    """Ältere Einträge: aus dem gespeicherten HA-Ergebnis ableiten. „unklar“ hieß fast immer:
    Satz-Automation ausgelöst (Antwort ohne Gerät) – also angenommen; außer der Lauf war unvollständig."""
    if ha_ergebnis in _ANGENOMMEN:
        return _ANGENOMMEN[ha_ergebnis]
    if ha_ergebnis == "unklar":
        return None if "nicht abgeschlossen" in (ha_grund or "") or "nicht lesbar" in (ha_grund or "") else True
    return None


def _alter_s(v: dict) -> float:
    try:
        return time.time() - datetime.strptime(v.get("zeit", ""), "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return 1e9


def regel_angewandt(v: dict) -> bool:
    return v.get("status") == "korrekturliste" or bool(v.get("regel"))


def ausfuehrung(v: dict) -> dict:
    """{"key", "label", "grund", "zu_pruefen"}"""
    regel = regel_angewandt(v)
    original = v.get("original") or ""
    if v.get("status") == "fehler":
        key, grund = "stt_fehler", v.get("details", "")
    elif v.get("status") == "leer" or not original or original == KEIN_TEXT:
        key, grund = "kein_text", ("keine Sprache erkannt – nicht an die Spracherkennung geschickt"
                                   if str(v.get("details", "")).startswith("keine Sprache") else "")
    else:
        ang = v.get("ha_angenommen")
        if ang is None and "ha_angenommen" not in v:
            ang = angenommen_aus(v.get("ha_ergebnis"), v.get("ha_grund", ""))
        if ang is None and not v.get("ha_ergebnis") and _alter_s(v) < 90:
            key, grund = "ausstehend", ""
        elif ang:
            key, grund = ("ausgefuehrt_regel" if regel else "ausgefuehrt"), v.get("ha_grund", "")
        else:
            key = "nicht_verstanden_regel" if regel else "nicht_verstanden"
            grund = v.get("ha_grund") or "Ergebnis nicht auffindbar"
    return {"key": key, "label": AUSF[key], "grund": grund, "zu_pruefen": key in ZU_PRUEFEN}


def bearbeitung(v: dict, regeln: dict[str, str] | None = None) -> dict:
    """{"key", "label", "text", "regel", "auto"} – key "" = nichts zu tun.
    `regeln`: normalisierter STT-Satz → Regeltext (für ältere Einträge, die per Regel erledigt wurden)."""
    from korrektur import satz_normalisieren
    a = ausfuehrung(v)
    if v.get("unbrauchbar"):
        return {"key": "ignoriert", "label": BEARB["ignoriert"], "text": "", "regel": False, "auto": False}
    if v.get("ungueltig"):
        return {"key": "ungueltig", "label": BEARB["ungueltig"], "text": "", "regel": False, "auto": False}
    if v.get("kein_befehl"):
        auto = str(v.get("details", "")).startswith("keine Sprache")
        return {"key": "leer", "label": BEARB["leer"], "text": "", "regel": False, "auto": auto}
    regel_jetzt = (regeln or {}).get(satz_normalisieren(v.get("original") or "")) if not regel_angewandt(v) else None
    if v.get("beschriftung"):
        return {"key": "korrigiert", "label": BEARB["korrigiert"], "text": v["beschriftung"],
                "regel": bool(v.get("bearb_regel")) or bool(regel_jetzt and regel_jetzt == v["beschriftung"]),
                "auto": False}
    if regel_jetzt and a["zu_pruefen"]:
        # vor 2.35: nach „nicht verstanden“ nur eine Regel angelegt → gilt als korrigiert + Regel
        return {"key": "korrigiert", "label": BEARB["korrigiert"], "text": regel_jetzt, "regel": True, "auto": False}
    if a["zu_pruefen"]:
        return {"key": "zu_pruefen", "label": BEARB["zu_pruefen"], "text": "", "regel": False, "auto": True}
    return {"key": "", "label": "", "text": "", "regel": False, "auto": False}


def schritte(v: dict) -> list[list[str]]:
    """[[Schritt, Ergebnis, Detail]] – ausgeschaltete oder nicht erreichte Schritte fehlen."""
    out: list[list[str]] = []
    if v.get("aufbereitet"):
        out.append(["Aufbereitung", "Ton aufbereitet", v["aufbereitet"].replace("aufbereitet: ", "")])
    a = ausfuehrung(v)["key"]
    if a == "stt_fehler":
        out.append(["STT", "STT-Fehler", v.get("details", "")])
        return out
    if a == "kein_text":
        if not str(v.get("details", "")).startswith("keine Sprache"):
            out.append(["STT", "kein Text erkannt", ""])
        return out
    out.append(["STT", "Text erkannt", v.get("original", "")])
    if regel_angewandt(v):
        nach = v.get("gesprochen") or v.get("text", "")
        out.append(["Regel", "Regel angewandt", nach])
    else:
        out.append(["Regel", "keine Regel vorhanden", ""])
    ver = v.get("vereinheitlichung")
    if ver is None:   # vor 2.35: aus den alten Feldern ableiten
        if v.get("gesprochen") and v.get("text") and v["gesprochen"] != v["text"]:
            ver = "vereinheitlicht"
        else:
            ver = ""
    if ver == "vereinheitlicht":
        out.append(["Vereinheitlichung", "vereinheitlicht", v.get("text", "")])
    elif ver:
        out.append(["Vereinheitlichung", f"nicht vereinheitlicht ({ver})", ""])
    return out


def vereinheitlichung_aus(ergebnis) -> str:
    """Ergebnis der Vereinheitlichung für einen neuen Befehl (Korrektur-Ergebnis)."""
    if ergebnis.vorher:
        return "vereinheitlicht"
    grund = ergebnis.nicht_vereinheitlicht or ""
    if "ausgeschaltet" in grund or "nicht für die Vereinheitlichung aktiviert" in grund:
        return ""                                  # für diesen Gerätetyp aus → kein Eintrag
    if "eigene Automation" in grund:
        return "eigene Automation vorhanden"
    if not ergebnis.geraete and not grund:
        return "kein Gerät erkannt"
    if grund:
        return "nicht eindeutig"
    return "bereits korrekt"


def anreichern(v: dict, regeln: dict[str, str]) -> dict:
    """Verlaufseintrag für die Oberfläche: mit berechneten Status und Schritten."""
    return {**v, "_ausf": ausfuehrung(v), "_bearb": bearbeitung(v, regeln), "_schritte": schritte(v)}
