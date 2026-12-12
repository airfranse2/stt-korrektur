"""Aufbereitung der Aufnahme vor der Spracherkennung.

Gedacht für dumpfe Mikrofonsignale (z. B. Echo-Geräte mit starker interner Filterung):
1. Stille am Anfang kürzen (digitale Nullen)
2. Rest des Aktivierungsworts entfernen (kurzer Laut, Pause, dann der Befehl)
3. Höhen anheben (Konsonanten wie s, sch, t, ch liegen bei 2–8 kHz)
4. Kompressor: leise Silben anheben (optional)
5. Pegel angleichen
"""

from __future__ import annotations

import numpy as np

FENSTER_S = 0.02


def _pegel(x: np.ndarray, rate: int) -> np.ndarray:
    n = max(1, int(rate * FENSTER_S))
    anzahl = len(x) // n
    if anzahl == 0:
        return np.array([np.sqrt(np.mean(x ** 2))]) if len(x) else np.zeros(1)
    return np.sqrt(np.mean(x[: anzahl * n].reshape(anzahl, n) ** 2, axis=1))


def _stille_kuerzen(x: np.ndarray, rate: int) -> tuple[np.ndarray, float]:
    """Entfernt digitale Stille am Anfang, lässt 0,1 s Vorlauf."""
    nicht_null = np.flatnonzero(np.abs(x) > 1.0)
    if len(nicht_null) == 0:
        return x, 0.0
    start = max(0, nicht_null[0] - int(0.1 * rate))
    return x[start:], start / rate


def _aktivierungswort_rest(x: np.ndarray, rate: int) -> tuple[np.ndarray, float]:
    """Entfernt einen kurzen Laut am Anfang, wenn danach eine deutliche Pause
    und erst dann der eigentliche Befehl kommt (typisch: "…xa" von "Alexa")."""
    p = _pegel(x, rate)
    if len(p) < 10:
        return x, 0.0
    grund = np.percentile(p, 20)
    spitze = np.percentile(p, 95)
    if spitze <= grund * 3:
        return x, 0.0
    schwelle = grund + (spitze - grund) * 0.25
    laut = p > schwelle
    # Abschnitte mit Sprache finden
    abschnitte, an = [], None
    for i, v in enumerate(laut):
        if v and an is None:
            an = i
        elif not v and an is not None:
            abschnitte.append((an, i))
            an = None
    if an is not None:
        abschnitte.append((an, len(laut)))
    if len(abschnitte) < 2:
        return x, 0.0
    (a1, e1), (a2, _e2) = abschnitte[0], abschnitte[1]
    dauer1 = (e1 - a1) * FENSTER_S
    pause = (a2 - e1) * FENSTER_S
    rest_dauer = (len(laut) - a2) * FENSTER_S
    # Der Rest des Aktivierungsworts beginnt genau dort, wo die Stille endet, und setzt
    # schlagartig ein (das Wort ist mittendrin abgeschnitten). Ein gesprochenes Wort
    # ("Steh-…") beginnt dagegen weich. Nur wenn beides zutrifft, wird geschnitten.
    erstes_signal = int(np.argmax(p > grund * 1.5))          # erstes Fenster über dem Grundrauschen
    direkt_am_anfang = (a1 - erstes_signal) * FENSTER_S <= 0.04 and a1 * FENSTER_S <= 0.15
    spitze1 = float(np.max(p[a1:e1])) if e1 > a1 else 0.0
    schlagartig = p[a1] >= 0.5 * spitze1
    if (dauer1 <= 0.3 and pause >= 0.3 and rest_dauer >= 0.3
            and direkt_am_anfang and schlagartig):
        # Leise Wortanfänge („Wohn-“ vor dem lauten „-zimmer“) liegen oft unter der Schwelle:
        # vom zweiten Abschnitt zurückgehen, solange noch etwas über dem Grundrauschen liegt.
        beginn = a2
        while beginn > e1 and p[beginn - 1] > grund * 2:
            beginn -= 1
        if (beginn - e1) * FENSTER_S < 0.2:
            return x, 0.0          # keine klare Pause vor dem Befehl → lieber nichts abschneiden
        schnitt = max(e1, beginn - int(0.15 / FENSTER_S))
        n = int(rate * FENSTER_S)
        return x[schnitt * n:], schnitt * FENSTER_S
    return x, 0.0


def _hoehen_anheben(x: np.ndarray, rate: int, db: float) -> np.ndarray:
    """Hebt Frequenzen ab etwa 1,5 kHz an, ab 4 kHz um den vollen Wert."""
    if db <= 0 or len(x) < 64:
        return x
    spektrum = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / rate)
    anstieg = np.clip((f - 1500) / (4000 - 1500), 0, 1)
    verstaerkung = 10 ** (db * anstieg / 20)
    return np.fft.irfft(spektrum * verstaerkung, n=len(x))


def _kompressor(x: np.ndarray, rate: int, max_db: float) -> np.ndarray:
    """Hebt leise Silben an (z. B. das schwache "Steh-" in "Stehlampe"), ohne Pausen und
    Rauschen mitzuverstärken. Arbeitet in 20-ms-Fenstern mit weich geglätteter Verstärkung."""
    if max_db <= 0 or len(x) < rate // 10:
        return x
    n = int(rate * FENSTER_S)
    p = _pegel(x, rate)
    grund = np.percentile(p, 20)
    sprache = p > max(grund * 3, 1.0)
    if sprache.sum() < 3:
        return x
    ziel = np.percentile(p[sprache], 75)            # Pegel der lauteren Silben
    maximal = 10 ** (max_db / 20)
    g = np.ones_like(p)
    g[sprache] = np.clip(ziel / np.maximum(p[sprache], 1e-9), 1.0, maximal)
    # Übergänge glätten (ca. 60 ms), damit nichts "pumpt"
    kern = np.ones(3) / 3
    g = np.convolve(np.pad(g, 1, mode="edge"), kern, mode="valid")
    mitten = np.arange(len(g)) * n + n / 2
    verlauf = np.interp(np.arange(len(x)), mitten, g)
    return x * verlauf


def _pegel_angleichen(x: np.ndarray, ziel_dbfs: float = -3.0, max_db: float = 20.0) -> np.ndarray:
    spitze = np.max(np.abs(x)) if len(x) else 0
    if spitze <= 0:
        return x
    ziel = 32767 * 10 ** (ziel_dbfs / 20)
    faktor = min(ziel / spitze, 10 ** (max_db / 20))
    return x * faktor


def sprache_vorhanden(pcm: bytes, rate: int, width: int, channels: int,
                      faktor: float = 2.5) -> tuple[bool, dict]:
    """Ist in der Aufnahme überhaupt gesprochen worden? Nur „Alexa“ ohne Befehl oder ein Geräusch im
    Hintergrund ergeben sonst bei einem nachtrainierten Whisper erfundene Befehle („Esszimmerlicht aus“).

    Laut = deutlich (Faktor 2,5 ≈ 8 dB) über dem Grundrauschen. Laute Stellen mit Lücken bis 0,15 s gelten als
    ein Abschnitt (Silben eines Wortes). Ein kurzer Abschnitt ganz am Anfang mit Pause danach ist der Rest des
    Aktivierungsworts („…xa“) und zählt nicht. Sprache, wenn danach ein Abschnitt ≥ 0,32 s lang ist
    oder alle zusammen ≥ 0,55 s – einzelne Klicks, Räuspern oder Signaltöne (je ~0,1–0,3 s) reichen nicht.
    Gibt es den Aktivierungswort-Rest, muss der Befehl mindestens ein Viertel (−12 dB) so laut werden."""
    if width != 2 or channels != 1 or not pcm:
        return True, {}
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    x, _ = _stille_kuerzen(x, rate)
    if not len(x):
        return False, {"sprache_s": 0.0}
    x = x - np.mean(x)
    p = _pegel(x, rate)
    grund = max(float(np.percentile(p, 10)), 30.0)

    def abschnitte_bei(schwelle: float) -> tuple[list[list[int]], float]:
        laut = p > schwelle
        abschnitte, an = [], None
        for i, v in enumerate(laut):
            if v and an is None:
                an = i
            elif not v and an is not None:
                abschnitte.append([an, i])
                an = None
        if an is not None:
            abschnitte.append([an, len(laut)])
        luecke = int(0.15 / FENSTER_S)
        zusammen: list[list[int]] = []
        for a, e in abschnitte:
            if zusammen and a - zusammen[-1][1] <= luecke:
                zusammen[-1][1] = e
            else:
                zusammen.append([a, e])
        # Rest des Aktivierungsworts am Anfang nicht mitzählen
        rest_spitze = 0.0
        erster = (zusammen[0][1] - zusammen[0][0]) * FENSTER_S if zusammen else 0.0
        if (zusammen and zusammen[0][0] * FENSTER_S <= 0.5
                and ((len(zusammen) == 1 and erster <= 0.3)            # nur „…xa“
                     or (len(zusammen) > 1 and erster <= 0.4
                         and (zusammen[1][0] - zusammen[0][1]) * FENSTER_S >= 0.25))):
            rest_spitze = float(np.max(p[zusammen[0][0]:zusammen[0][1]]))
            zusammen = zusammen[1:]
        return zusammen, rest_spitze

    zusammen, rest_spitze = abschnitte_bei(max(grund * faktor, 200.0))
    if rest_spitze:
        # Der Befehl kommt von derselben Person direkt nach „Alexa“ – er ist ähnlich laut wie der Rest
        # des Aktivierungsworts. Abschnitte, die nicht einmal ein Viertel (−12 dB) so laut werden
        # (Signalton, Fernseher, entfernte Stimmen), zählen nicht.
        zusammen = [z for z in zusammen if float(np.max(p[z[0]:z[1]])) >= rest_spitze * 0.25]
    laengen = [(e - a) * FENSTER_S for a, e in zusammen]
    laengster, gesamt = max(laengen, default=0.0), sum(laengen)
    info = {"sprache_s": round(gesamt, 2), "laengster_s": round(laengster, 2), "grund": round(grund)}
    return laengster >= 0.32 or gesamt >= 0.55, info


def aufbereiten(pcm: bytes, rate: int, width: int, channels: int, hoehen_db: float = 8.0,
                rest_entfernen: bool = True, kompressor_db: float = 0.0,
                pegel: bool = True, stille_ende_s: float = 0.0) -> tuple[bytes, dict]:
    """Bereitet 16-bit-Mono-PCM auf. Andere Formate bleiben unverändert."""
    info = {"gekuerzt_s": 0.0, "aktivierungswort_s": 0.0, "hoehen_db": hoehen_db,
            "kompressor_db": kompressor_db, "pegel": pegel, "stille_ende_s": 0.0}
    if width != 2 or channels != 1 or not pcm:
        info["uebersprungen"] = "nur 16-bit-Mono wird aufbereitet"
        return pcm, info
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    x, info["gekuerzt_s"] = _stille_kuerzen(x, rate)
    x = x - np.mean(x)
    if rest_entfernen:
        x, info["aktivierungswort_s"] = _aktivierungswort_rest(x, rate)
    x = _hoehen_anheben(x, rate, hoehen_db)
    x = _kompressor(x, rate, kompressor_db)
    if pegel:
        x = _pegel_angleichen(x)
    if stille_ende_s > 0:
        # Whisper verschluckt gern kurze Wörter ganz am Ende („aus“), wenn die Aufnahme direkt danach
        # endet – etwas Ruhe am Ende hilft dagegen
        x = np.concatenate([x, np.zeros(int(rate * stille_ende_s))])
        info["stille_ende_s"] = stille_ende_s
    x = np.clip(np.round(x), -32768, 32767).astype(np.int16)
    return x.tobytes(), info
