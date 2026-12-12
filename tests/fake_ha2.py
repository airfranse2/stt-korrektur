"""Nachgebautes Home Assistant für Tests: REST, WebSocket und STT."""
import json, sys
from aiohttp import web

STT_ANTWORTEN = []          # Texte, die die STT nacheinander liefert
STT_AUFRUFE = []            # mitprotokollierte Aufrufe
LAEUFE = []                 # nachgebaute Assist-Läufe (pipeline_debug)
SATELLIT = ["assist_satellite.echo_show_8"]
ERGEBNISSE = []             # Ergebnis-Vorgaben für die nächsten Läufe
TRACES = []                 # nachgebaute Automation-Traces

ZUSTAENDE = [
    {"entity_id": "automation.sprache_fernsehlicht", "state": "on", "attributes": {"friendly_name": "Sprache: Fernsehlicht", "id": "a9"}},
    {"entity_id": "stt.faster_whisper", "attributes": {"friendly_name": "faster-whisper"}},
    {"entity_id": "assist_satellite.echo_show_8", "state": "idle", "attributes": {"friendly_name": "Echo Show 8 Assist"}},
    {"entity_id": "assist_satellite.echo_show_5", "state": "idle", "attributes": {"friendly_name": "Echo Show 5 Assist"}},
    {"entity_id": "stt.gestoppt", "attributes": {"friendly_name": "Gestoppte STT"}},
    {"entity_id": "stt.google_ai_stt", "attributes": {"friendly_name": "Google AI STT"}},
    {"entity_id": "stt.stt_korrektur", "attributes": {"friendly_name": "STT-Korrektur"}},
    {"entity_id": "light.esstisch_licht", "attributes": {"friendly_name": "Esstisch Licht"}},
    {"entity_id": "light.couch_licht", "attributes": {"friendly_name": "Couch Licht", "supported_color_modes": ["hs"]}},
    {"entity_id": "light.gang_licht", "attributes": {"friendly_name": "Gang Licht"}},
    {"entity_id": "light.bettlicht", "attributes": {"friendly_name": "Bettlicht"}},
    {"entity_id": "cover.rollladen_kueche", "attributes": {"friendly_name": "Rollladen Küche"}},
    {"entity_id": "light.geheim", "attributes": {"friendly_name": "Nicht freigegeben Lampe"}},
    {"entity_id": "automation.couch", "state": "on", "attributes": {"friendly_name": "Sprache: Couchlicht", "id": "a1"}},
    {"entity_id": "automation.temp", "state": "on", "attributes": {"friendly_name": "Temperatur", "id": "a2"}},
    {"entity_id": "automation.esstisch", "state": "off", "attributes": {"friendly_name": "Sprache: Esstischlicht", "id": "a3"}},
]
AUTOMATIONEN = {
    "a3": {"triggers": [{"trigger": "conversation", "command": [
        "(Esstischlicht|Äste schlicht|Es ist schlicht) {aktion}"]}]},
    "a1": {"triggers": [{"trigger": "conversation", "command": [
        "[schalte|mach] [bitte] [das] (Couchlicht|Couch Licht|Kautschlicht) {aktion}",
        "Couchtisch {aktion}"]}],
        "actions": [{"variables": {"befehl": "{% if text is search('\\\\b(aus|ab|ausschalten)') %}aus{% elif text is search('\\\\b(ein|an|einschalten|anschalten|denn|dann|dein)') %}ein{% endif %}"}}],
        "description": "Template-Test"},
    "a2": {"trigger": [{"platform": "conversation", "command":
        "[wie [hoch|warm] ist] [die|es] Temperatur {ort}"}]},
}

async def states(r):
    assert r.headers.get("Authorization") == "Bearer testtoken"
    return web.json_response(ZUSTAENDE)

async def stt_info(r):
    return web.json_response({"languages": ["de-DE", "en-US"], "formats": ["wav"],
                              "codecs": ["pcm"], "sample_rates": [16000],
                              "bit_rates": [16], "channels": [1]})

async def stt_post(r):
    body = await r.read()
    import datetime as dt, uuid as u
    if r.match_info["eid"] == "stt.stt_korrektur" or True:
        start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=len(body) / 32000)
        jetzt = dt.datetime.now(dt.timezone.utc)
        erg = ERGEBNISSE.pop(0) if ERGEBNISSE else {"art": "geraet", "success": ["Licht"]}
        LAEUFE.append({"id": u.uuid4().hex, "satellit": SATELLIT[0], "start": start, "intent": jetzt, "erg": erg})
        if erg["art"] == "automation" or erg.get("trace"):
            TRACES.append({"domain": "automation", "item_id": "a9", "run_id": u.uuid4().hex,
                           "state": "stopped", "script_execution": erg.get("ablauf", "finished"),
                           "trigger": erg.get("trigger", "sentence 'fernsehlicht an'"),
                           "timestamp": {"start": (jetzt + dt.timedelta(seconds=0.2)).isoformat(),
                                         "finish": (jetzt + dt.timedelta(seconds=0.4)).isoformat()}})
    STT_AUFRUFE.append({"entity": r.match_info["eid"], "kopf": r.headers.get("X-Speech-Content"),
                        "bytes": len(body)})
    if r.match_info["eid"] == "stt.gestoppt":
        return web.json_response({"text": "", "result": "error"})
    standard = {"stt.faster_whisper": "Lampe aus", "stt.google_ai_stt": "Bettlicht aus"}
    text = STT_ANTWORTEN.pop(0) if STT_ANTWORTEN else standard.get(r.match_info["eid"], "")
    return web.json_response({"text": text, "result": "success"})

async def auto_cfg(r):
    k = AUTOMATIONEN.get(r.match_info["id"])
    if not k:
        raise web.HTTPNotFound()
    return web.json_response(k)

async def steuerung(r):
    daten = await r.json()
    if "antworten" in daten:
        STT_ANTWORTEN.extend(daten["antworten"])
    if "satellit" in daten:
        SATELLIT[0] = daten["satellit"]
    if "ergebnisse" in daten:
        ERGEBNISSE.extend(daten["ergebnisse"])
    return web.json_response({"aufrufe": STT_AUFRUFE, "rest": STT_ANTWORTEN})

async def ws(r):
    w = web.WebSocketResponse(); await w.prepare(r)
    await w.send_json({"type": "auth_required"})
    m = await w.receive_json()
    await w.send_json({"type": "auth_ok" if m.get("access_token") == "testtoken" else "auth_invalid"})
    async for msg in w:
        d = json.loads(msg.data); t = d["type"]; res = None
        if t == "homeassistant/expose_entity/list":
            res = {"exposed_entities": {e: {"conversation": True} for e in
                   ["light.esstisch_licht", "light.couch_licht", "light.gang_licht", "light.bettlicht",
                    "switch.3d_drucker", "switch.verwaist", "cover.rollladen_kueche"]}
                   | {"light.geheim": {"conversation": False}}}
        elif t == "config/device_registry/list":
            res = [{"id": "dev8", "name": "Echo Show 8 hassmic", "name_by_user": None, "area_id": "wohnzimmer"},
                   {"id": "dev5", "name": "Echo Show 5 hassmic", "name_by_user": None, "area_id": "bad"}]
        elif t == "assist_pipeline/pipeline/list":
            res = {"pipelines": [{"id": "p1", "name": "Home Assistant"}], "preferred_pipeline": "p1"}
        elif t == "assist_pipeline/pipeline_debug/list":
            res = {"pipeline_runs": [{"pipeline_run_id": l["id"], "timestamp": l["start"].isoformat()} for l in LAEUFE]}
        elif t == "assist_pipeline/pipeline_debug/get":
            l = next(x for x in LAEUFE if x["id"] == d["pipeline_run_id"])
            ev = [{"type": "run-start", "data": {"satellite_id": l["satellit"]}, "timestamp": l["start"].isoformat()},
                  {"type": "stt-start", "data": {"engine": "stt.stt_korrektur"}, "timestamp": l["start"].isoformat()}]
            e, ts = l["erg"], l["intent"].isoformat()
            if e["art"] != "offen" and "stt_text" in e:
                ev.append({"type": "stt-end", "data": {"stt_output": {"text": e["stt_text"]}}, "timestamp": ts})
            if e["art"] != "offen":
                ev.append({"type": "intent-start", "data": {"intent_input": e.get("text", "")}, "timestamp": ts})
                if e["art"] == "error":
                    resp = {"response_type": "error", "data": {"code": e["code"]},
                            "speech": {"plain": {"speech": "Entschuldige, das habe ich nicht verstanden"}}}
                elif e["art"] == "automation":
                    resp = {"response_type": "action_done", "data": {"targets": [], "success": [], "failed": []},
                            "speech": {"plain": {"speech": "Fertig"}}}
                else:
                    resp = {"response_type": "action_done", "data": {"targets": [],
                            "success": [{"name": n, "type": "entity", "id": n} for n in e.get("success", [])],
                            "failed": [{"name": n, "type": "entity", "id": n} for n in e.get("failed", [])]},
                            "speech": {"plain": {"speech": "Eingeschaltet"}}}
                ev.append({"type": "intent-end", "data": {"processed_locally": True,
                           "intent_output": {"response": resp}}, "timestamp": ts})
                ev.append({"type": "run-end", "data": None, "timestamp": ts})
            res = {"events": ev}
        elif t == "trace/list":
            res = TRACES
        elif t == "config/entity_registry/list":
            res = [{"entity_id": z["entity_id"], "disabled_by": None,
                    "device_id": {"assist_satellite.echo_show_8": "dev8", "assist_satellite.echo_show_5": "dev5"}.get(z["entity_id"])}
                   for z in ZUSTAENDE] + [
                   {"entity_id": "switch.3d_drucker", "disabled_by": "user"}]
        elif t == "config/entity_registry/get_entries":
            al = {"light.esstisch_licht": [None, "Esszimmerlicht"], "light.gang_licht": [None, "Vorzimmerlicht"]}
            res = {e: {"entity_id": e, "aliases": al.get(e, []), "name": None, "disabled_by": None} for e in d["entity_ids"]}
            if "switch.3d_drucker" in d["entity_ids"]:
                res["switch.3d_drucker"] = {"entity_id": "switch.3d_drucker", "aliases": ["Drucker alt"],
                                            "name": "3D Drucker", "disabled_by": "user"}
        elif t == "config/area_registry/list":
            res = [{"area_id": "wohnzimmer", "name": "Wohnzimmer", "aliases": ["Stube"]},
                   {"area_id": "kueche", "name": "Küche", "aliases": []},
                   {"area_id": "schlafzimmer", "name": "Schlafzimmer", "aliases": []},
                   {"area_id": "bad", "name": "Bad", "aliases": []}]
        await w.send_json({"id": d["id"], "type": "result", "success": res is not None, "result": res})
    return w

app = web.Application()
async def ha_config(_):
    return web.json_response({"version": "2026.12.1", "language": "de"})
app.router.add_get("/api/config", ha_config)
app.router.add_get("/api/states", states)
app.router.add_get("/api/stt/{eid}", stt_info)
app.router.add_post("/api/stt/{eid}", stt_post)
app.router.add_get("/api/config/automation/config/{id}", auto_cfg)
app.router.add_post("/test/steuerung", steuerung)
app.router.add_get("/websocket", ws)
web.run_app(app, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8123, print=None)
