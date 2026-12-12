"""2.35: Ausführungs- und Bearbeitungsstatus von Ende zu Ende (Wyoming → Add-on → nachgebautes HA)."""
import asyncio, json, os, sys
import aiohttp
from wyoming.client import AsyncTcpClient
from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioStart, AudioChunk, AudioStop
HA = "http://127.0.0.1:8123"; WEB = "http://127.0.0.1:8099"; WY = "tcp://127.0.0.1:10310"
fehler = []
def pruefe(bed, text):
    print(("OK  " if bed else "XX  ") + text)
    if not bed: fehler.append(text)

async def sprechen(stt, ergebnis=None):
    async with aiohttp.ClientSession() as s:
        await s.post(HA + "/test/steuerung", json={"antworten": [stt], **({"ergebnisse": [ergebnis]} if ergebnis else {})})
    c = AsyncTcpClient.from_uri(WY); await c.connect()
    await c.write_event(Transcribe(language="de").event())
    await c.write_event(AudioStart(rate=16000, width=2, channels=1).event())
    from testaudio import sprache
    await c.write_event(AudioChunk(rate=16000, width=2, channels=1, audio=sprache.tobytes()).event())
    await c.write_event(AudioStop().event())
    while True:
        e = await c.read_event()
        if Transcript.is_type(e.type):
            await c.disconnect(); return Transcript.from_event(e).text

async def verlauf(s):
    return await (await s.get(WEB + "/api/verlauf")).json()

async def main():
    async with aiohttp.ClientSession() as s:
        await s.post(WEB + "/api/begriffe/aktualisieren")
        k = await (await s.get(WEB + "/api/korrekturen")).json()
        pruefe(not [x for x in k if x["status"] == "offen"], "alte offene Fehlerlisten-Einträge entfernt")
        pruefe(os.path.exists(os.path.join(os.environ["DATA_DIR"], "korrekturen_offen_bis_2_34.json")), "… und gesichert")
        await s.post(WEB + "/api/einstellungen", json={"audio_speichern": True})

    t1 = await sprechen("Pestisch schlicht ein.", {"art": "error", "code": "no_intent_match", "stt_text": "Pestisch schlicht ein."})
    pruefe(t1 == "Pestisch schlicht ein.", f"kein Klangvergleich mehr – unverändert weiter: {t1!r}")
    t2 = await sprechen("Schalte das Esszimmerlicht ein", {"art": "geraet", "success": ["Esstisch Licht"], "stt_text": "schalte Esszimmerlicht an"})
    pruefe(t2 == "schalte Esszimmerlicht an", f"vereinheitlicht: {t2!r}")
    t3 = await sprechen("", {"art": "offen"})
    await asyncio.sleep(9)
    async with aiohttp.ClientSession() as s:
        v = await verlauf(s)
        e3, e2, e1 = v[0], v[1], v[2]
        pruefe(e1["_ausf"]["key"] == "nicht_verstanden" and e1["_bearb"]["key"] == "zu_pruefen", f"nicht verstanden → zu prüfen: {e1['_ausf']} {e1['_bearb']}")
        pruefe(e2["_ausf"]["key"] == "ausgefuehrt" and e2["_bearb"]["key"] == "", f"ausgeführt, nichts zu tun: {e2['_ausf']['key']}")
        pruefe(["Vereinheitlichung", "vereinheitlicht", "schalte Esszimmerlicht an"] in e2["_schritte"], f"Schritt Vereinheitlichung: {e2['_schritte']}")
        pruefe(["Regel", "keine Regel vorhanden", ""] in e2["_schritte"], "Schritt Regel: keine")
        pruefe(e3["_ausf"]["key"] == "kein_text" and e3["_bearb"]["key"] == "zu_pruefen", f"kein Text → zu prüfen: {e3['_ausf']['key']}")
        pruefe(any(x[1] == "nicht vereinheitlicht (kein Gerät erkannt)" for x in e1["_schritte"]), f"Grund kein Gerät: {e1['_schritte']}")
        # Bearbeiten: korrigieren + Regel
        r = await s.post(WEB + "/api/beschriftung", json={"vid": e1["id"], "aktion": "korrigiert", "text": "Esstischlicht ein", "regel": True})
        pruefe(r.status == 200, "Text korrigiert + Regel")
        r = await s.post(WEB + "/api/beschriftung", json={"vid": e3["id"], "aktion": "leer"})
        v = await verlauf(s); e1n = next(x for x in v if x["id"] == e1["id"]); e3n = next(x for x in v if x["id"] == e3["id"])
        pruefe(e1n["_bearb"]["key"] == "korrigiert" and e1n["_bearb"]["regel"] and e1n["_ausf"]["key"] == "nicht_verstanden",
               f"Ausführung bleibt, Bearbeitung korrigiert+Regel: {e1n['_bearb']}")
        pruefe(len(e1n.get("bearb_verlauf", [])) == 1, "Bearbeitungsverlauf")
        pruefe(e3n["_bearb"]["key"] == "leer", "Leer (trotzdem trainieren)")
        k = await (await s.get(WEB + "/api/korrekturen")).json()
        pruefe(any(x["stt"] == "Pestisch schlicht ein." and x["aenderung"] == "Esstischlicht ein" for x in k), "Regel angelegt")

    t4 = await sprechen("Pestisch schlicht ein.", {"art": "geraet", "success": ["Esstisch Licht"], "stt_text": "schalte Esstisch Licht an"})
    pruefe(t4 == "schalte Esstisch Licht an", f"Regel greift + vereinheitlicht: {t4!r}")
    t5 = await sprechen("Pestisch schlicht ein.", {"art": "error", "code": "no_intent_match", "stt_text": "schalte Esstisch Licht an"})
    t6 = await sprechen("Blubber blabber aus", {"art": "geraet", "success": ["X"], "stt_text": "Blubber blabber aus"})
    await asyncio.sleep(9)
    async with aiohttp.ClientSession() as s:
        v = await verlauf(s)
        e6, e5, e4 = v[0], v[1], v[2]
        pruefe(e4["_ausf"]["key"] == "ausgefuehrt_regel", f"ausgeführt (mit Regel): {e4['_ausf']['key']}")
        pruefe(["Regel", "Regel angewandt", "Esstischlicht ein"] in e4["_schritte"], f"Schritt Regel angewandt: {e4['_schritte']}")
        pruefe(e5["_ausf"]["key"] == "nicht_verstanden_regel" and e5["_bearb"]["key"] == "zu_pruefen", f"nicht verstanden (mit Regel): {e5['_ausf']['key']} {e5['_bearb']['key']}")
        pruefe(e6["_ausf"]["key"] == "ausgefuehrt", "ausgeführt ohne Namen (HA hat angenommen)")
        # ausgeführten Befehl nachträglich als „kein gültiger Befehl“ / ignorieren / zurücksetzen
        await s.post(WEB + "/api/beschriftung", json={"vid": e6["id"], "aktion": "ungueltig"})
        await s.post(WEB + "/api/beschriftung", json={"vid": e2["id"], "aktion": "ignoriert"})
        await s.post(WEB + "/api/beschriftung", json={"vid": e2["id"], "aktion": "zuruecksetzen"})
        v = await verlauf(s)
        pruefe(next(x for x in v if x["id"] == e6["id"])["_bearb"]["key"] == "ungueltig", "kein gültiger Befehl")
        pruefe(next(x for x in v if x["id"] == e2["id"])["_bearb"]["key"] == "", "zurückgesetzt")
        r = await s.post(WEB + "/api/beschriftung", json={"vid": e2["id"], "aktion": "korrigiert", "text": ""})
        pruefe(r.status == 400, "korrigieren ohne Text abgelehnt")
    # Training: welche Texte gehen hinein?
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stt_korrektur", "app"))
    from training import transkript, korrekturen_als_dict
    idx = [json.loads(l) for l in open(os.path.join(os.environ["DATA_DIR"], "aufnahmen.jsonl"))]
    kd = korrekturen_als_dict(json.load(open(os.path.join(os.environ["DATA_DIR"], "korrekturen.json"))))
    tr = {(e["stt"], e.get("angenommen"), e.get("status")): transkript(e, kd) for e in idx}
    print("    Training:", tr)
    werte = list(tr.values())
    pruefe(("Esstischlicht ein", "bestaetigt") in werte, "korrigiert → Training mit deinem Text")
    pruefe(("schalte Esszimmerlicht an", "eindeutig") not in werte and any(t == "Schalte das Esszimmerlicht ein" or t == "schalte Esszimmerlicht an" for t, q in werte), "ausgeführt → Training")
    pruefe(("", "kein_befehl") in werte, "Leer → Training leer")
    nv_regel = [x for x in idx if x.get("status") == "korrekturliste" and x.get("angenommen") is False]
    pruefe(nv_regel and transkript(nv_regel[0], kd) == ("", ""), "nicht verstanden (mit Regel), unbearbeitet → nicht im Training")
    ung = [x for x in idx if x.get("ungueltig")]
    pruefe(ung and transkript(ung[0], kd) == ("", ""), "kein gültiger Befehl → nicht im Training")
    print("\nFEHLER:", len(fehler)); sys.exit(1 if fehler else 0)
asyncio.run(main())
