"""Weboberfläche (über Ingress in der Seitenleiste von Home Assistant)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import wave
from pathlib import Path

from aiohttp import web

from audio import aufbereiten
from training import QUALITAETEN, metadaten, statistik, zip_erstellen
from korrektur import VEREINHEITLICHBAR
from version import VERSION

_LOG = logging.getLogger("stt_korrektur.web")
STATIC = Path(__file__).with_name("static")
# Ingress-Zugriffe kommen vom Supervisor; andere Quellen werden abgewiesen
ERLAUBT = {"172.30.32.2", "127.0.0.1", "::1"}


@web.middleware
async def nur_ingress(request: web.Request, handler):
    if os.environ.get("WEB_OFFEN") != "1" and request.remote not in ERLAUBT:
        return web.Response(status=403, text="Nur über Home Assistant erreichbar")
    return await handler(request)


@web.middleware
async def fehler_melden(request: web.Request, handler):
    """Unerwartete Fehler mit Grund ins Protokoll und an die Oberfläche (statt „Server got itself in trouble“)."""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as err:   # noqa: BLE001
        _LOG.exception("Fehler bei %s %s", request.method, request.path)
        return web.json_response({"fehler": f"{type(err).__name__}: {err} (Details im Add-on-Protokoll)"}, status=500)


def routen(dienst) -> web.Application:
    app = web.Application(middlewares=[nur_ingress, fehler_melden], client_max_size=2 * 1024 * 1024)
    sp = dienst.speicher

    async def index(_):
        return web.FileResponse(STATIC / "index.html",
                                headers={"Cache-Control": "no-store"})

    async def status(_):
        anbieter = await dienst.anbieter()
        return web.json_response({
            "einstellungen": sp.einstellungen,
            "anbieter": anbieter,
            "aktiver_anbieter": await dienst.gewaehlter_anbieter(),
            "begriffe_anzahl": {k: len(v) for k, v in dienst.begriffe.items()},
            "begriffe_stand": dienst.begriffe_stand,
            "begriffe_fehler": dienst.begriffe_fehler,
            "statistik": dienst.ha.statistik,
            "vereinheitlichbar": VEREINHEITLICHBAR,
            "version": VERSION,
            "gelernt": dienst.abgleich.gelernt,
            "offen": sum(1 for k in sp.korrekturen if k["status"] == "offen"),
            "drive_warnung": dienst.drive_warnung(),
        })

    async def einstellungen(request):
        daten = await request.json()
        neu = sp.einstellungen_setzen(daten)
        dienst.abgleich_neu()
        return web.json_response(neu)

    def mit_gelerntem(eintrag: dict) -> dict:
        e = dict(eintrag)
        e["gelernt"] = (dienst.abgleich.gelernt_fuer(e["stt"], e["aenderung"])
                        if e.get("aenderung") and e.get("status") != "ignoriert" else [])
        return e

    async def korrekturen(_):
        return web.json_response([mit_gelerntem(k) for k in sp.korrekturen])

    async def korrektur_setzen(request):
        try:
            eintrag = sp.korrektur_setzen(await request.json())
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)
        dienst.abgleich_neu()
        dienst.metadata_veraendert = True
        return web.json_response(eintrag)

    async def korrekturen_mehrfach(request):
        d = await request.json()
        try:
            anzahl = sp.korrekturen_mehrfach(d.get("ids", []), d.get("aktion", ""))
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)
        dienst.abgleich_neu()
        dienst.metadata_veraendert = True
        return web.json_response({"anzahl": anzahl})

    async def korrektur_loeschen(request):
        sp.korrektur_loeschen(request.match_info["id"])
        try:
            dienst.abgleich_neu()
        except Exception:   # noqa: BLE001 – gelöscht ist gelöscht; der Abgleich wird beim nächsten Laden neu gebaut
            _LOG.exception("Abgleich nach dem Löschen nicht neu aufgebaut")
        return web.json_response({"ok": True})

    async def verlauf(_):
        from status import anreichern
        from training import korrekturen_als_dict
        regeln = {k: v for k, v in korrekturen_als_dict(sp.korrekturen).items()}
        return web.json_response([anreichern(v, regeln) for v in sp.verlauf])

    async def begriffe(_):
        return web.json_response({
            "gruppen": dienst.begriffe, "herkunft": dienst.ha.herkunft,
            "saetze": [{"stt": k["stt"], "aenderung": k["aenderung"], "status": k["status"]}
                       for k in sp.korrekturen if k.get("aenderung")],
        })

    async def begriffe_aktualisieren(_):
        await dienst.begriffe_aktualisieren()
        return web.json_response({"stand": dienst.begriffe_stand,
                                  "fehler": dienst.begriffe_fehler,
                                  "anzahl": {k: len(v) for k, v in dienst.begriffe.items()}})

    async def testen(request):
        text = (await request.json()).get("text", "")
        e = dienst.abgleich.verarbeiten(text)
        return web.json_response({"status": e.status, "text": e.text,
                                  "details": e.details, "erklaerung": dienst.erklaerung(e),
                                  "klang_vorschlag": e.klang_vorschlag})

    async def audio(request):
        pfad = sp.audio_pfad(request.match_info["name"])
        if not pfad:
            raise web.HTTPNotFound()
        kopf = {"Content-Type": "audio/wav"}
        if request.query.get("download"):
            kopf["Content-Disposition"] = f'attachment; filename="{pfad.name}"'
        return web.FileResponse(pfad, headers=kopf)

    async def vergleich(request):
        """Schickt eine gespeicherte Aufnahme an eine oder alle Spracherkennungen."""
        daten = await request.json()
        pfad = sp.audio_pfad(daten.get("audio", ""))
        if not pfad:
            return web.json_response({"fehler": "Aufnahme nicht gefunden"}, status=404)
        with wave.open(str(pfad), "rb") as w:
            rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
            pcm = w.readframes(w.getnframes())
        hinweis = ""
        if daten.get("neu_aufbereiten"):
            e = sp.einstellungen
            pcm, info = aufbereiten(pcm, rate, width, channels, float(e.get("hoehen_db", 8.0)),
                                    bool(e.get("aktivierungswort_entfernen", True)),
                                    float(e.get("kompressor_db", 0.0)),
                                    bool(e.get("lautstaerke_angleichen", True)))
            hinweis = (f"neu aufbereitet: Stille −{info['gekuerzt_s']:.2f} s, Wake-Word-Rest "
                       f"−{info['aktivierungswort_s']:.2f} s, Höhen +{info['hoehen_db']:.0f} dB, "
                       f"Kompressor bis +{info['kompressor_db']:.0f} dB"
                       + (", Lautstärke angeglichen" if info.get("pegel") else "")
                       + (f", Stille am Ende +{info['stille_ende_s']:.1f} s" if info.get("stille_ende_s") else ""))
        alle = await dienst.anbieter()
        gewuenscht = daten.get("anbieter") or "alle"
        ziele = [a for a in alle if gewuenscht == "alle" or a["entity_id"] == gewuenscht]
        if not ziele:
            return web.json_response({"fehler": "Spracherkennung nicht gefunden"}, status=404)

        async def einer(a):
            start = time.monotonic()
            try:
                text = await asyncio.wait_for(
                    dienst.ha.stt_erkennen(a["entity_id"], pcm, rate, width, channels, "de"), 90)
                erg = dienst.abgleich.verarbeiten(text)
                return {"entity_id": a["entity_id"], "name": a["name"], "text": text,
                        "dauer": round(time.monotonic() - start, 2),
                        "status": erg.status, "ausgabe": erg.text}
            except Exception as err:
                return {"entity_id": a["entity_id"], "name": a["name"], "fehler": str(err)[:200],
                        "dauer": round(time.monotonic() - start, 2)}

        ergebnisse = await asyncio.gather(*(einer(a) for a in ziele))
        return web.json_response({"audio": pfad.name, "laenge": round(len(pcm) / (rate * width * channels), 2),
                                  "hinweis": hinweis, "ergebnisse": ergebnisse})

    async def training(_):
        return web.json_response({
            "statistik": statistik(dienst.index, sp.korrekturen, sp.audio),
            "drive": dienst.drive.status(),
            "drive_hochladen": sp.einstellungen.get("drive_hochladen", True),
            "stand": dienst.trainingsstand(),
        })

    # ---------------- Trainingsaufnahmen (Dauer-Stream)
    async def aufnahme_status(_):
        return web.json_response(dienst.sitzung.status())

    async def aufnahme_start(request):
        d = await request.json()
        wdh = d.get("wiederholungen", "auto")
        if wdh == "auto":   # Wiederholungen gibt das Add-on vor (2–4 je Satz)
            wdh = dienst.wiederholungen([" ".join(z.split()) for z in d.get("saetze", "").splitlines() if z.strip()])
        try:
            dienst.sitzung.starten(d.get("saetze", ""), wdh, d.get("mischen", sp.einstellungen.get("mischen", True)),
                                   d.get("pause_s"), d.get("schwelle_db"), d.get("modus", "stream"),
                                   d.get("filter", ""), d.get("person", ""), d.get("echo", ""))
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)
        return web.json_response(dienst.sitzung.status())

    async def aufnahme_aktion(request):
        d = await request.json()
        try:
            if d.get("aktion") == "einstellen":
                dienst.sitzung.einstellen(d.get("pause_s"), d.get("schwelle_db"), d.get("modus"),
                                          d.get("block_anzahl"), d.get("block_pause_min"),
                                          d.get("person"), d.get("echo"))
            else:
                dienst.sitzung.aktion(d.get("aktion", ""), d.get("datei", ""))
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)
        return web.json_response(dienst.sitzung.status())

    async def diagnose_start(_):
        dienst.sitzung.diagnose_starten(20)
        return web.json_response(dienst.sitzung.status())

    async def diagnose_zip(_):
        dienst.sitzung._diag_pruefen()
        if not dienst.sitzung.diag_zip:
            return web.json_response({"fehler": "Keine Diagnose vorhanden"}, status=404)
        return web.Response(body=dienst.sitzung.diag_zip, content_type="application/zip",
                            headers={"Content-Disposition": 'attachment; filename="trainingsstream_diagnose.zip"'})

    async def aufnahme_vorschlaege(request):
        await dienst.begriffe_aktualisieren()   # immer den aktuellen Stand der Automationen verwenden
        e = dienst.speicher.einstellungen
        try:
            anzahl = int(request.query.get("anzahl", e.get("saetze_pro_geraet", 20)))
        except ValueError:
            anzahl = 20
        anzahl = max(3, min(60, anzahl))
        if anzahl != e.get("saetze_pro_geraet"):
            dienst.speicher.einstellungen_setzen({"saetze_pro_geraet": anzahl})
        if "aus" in request.query:
            aus = [w for w in request.query["aus"].split("|") if w]
            dienst.speicher.einstellungen_setzen({"steuerwoerter_aus": aus})
        saetze, herkunft = await dienst.trainingssaetze(anzahl, e.get("steuerwoerter_aus", []))

        def quelle(satz: str) -> str:
            if satz in herkunft:
                return herkunft[satz]
            schluessel = "".join(c for c in satz.lower() if c.isalnum())
            return next((q for s, q in herkunft.items()
                         if "".join(c for c in s.lower() if c.isalnum()) == schluessel), "")
        return web.json_response({"saetze": [{"satz": s, "quelle": quelle(s)} for s in saetze],
                                  "intents": {**dienst.intents.status(), "fehler": dienst.intents_fehler}})

    async def beschriftung(request):
        d = await request.json()
        try:
            if d.get("aktion"):
                dienst.bearbeiten(d.get("audio", ""), d.get("vid", ""), d["aktion"], d.get("text", ""),
                                  bool(d.get("regel")))
            else:
                dienst.beschriften(d.get("audio", ""), d.get("text", ""), bool(d.get("unbrauchbar")),
                                   bool(d.get("ausgefuehrt")), d.get("vid", ""), bool(d.get("kein_befehl")))
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)
        return web.json_response({"ok": True})

    async def rechtschreibung(request):
        d = await request.json()
        neu, aenderungen = dienst.rechtschreibung().pruefen(d.get("text", ""))
        return web.json_response({"vorschlag": neu, "aenderungen": aenderungen})

    async def rechtschreibung_alle(_):
        return web.json_response(dienst.rechtschreibung_alle())

    async def rechtschreibung_anwenden(request):
        d = await request.json()
        n = sum(dienst.rechtschreibung_anwenden(x.get("alt", ""), x.get("neu", "")) for x in (d.get("liste") or [d]))
        return web.json_response({"anzahl": n})

    async def befehle_loeschen(request):
        d = await request.json()
        return web.json_response({"anzahl": dienst.befehle_loeschen(d.get("ids") or [])})

    async def befehle_bestaetigen(request):
        """Mehrere Befehle auf einmal als ausgeführt bestätigen – Text = so wurde es gesagt."""
        d = await request.json()
        n = 0
        for b in d.get("befehle") or []:
            try:
                dienst.beschriften(b.get("audio", ""), b.get("text", ""), False, True, b.get("vid", ""))
                n += 1
            except ValueError:
                pass
        return web.json_response({"anzahl": n})

    async def wiederholungen(request):
        d = await request.json()
        saetze = [" ".join(z.split()) for z in (d.get("saetze") or "").splitlines() if z.strip()]
        je = dienst.wiederholungen(list(dict.fromkeys(saetze)))
        return web.json_response({"saetze": len(je), "aufnahmen": sum(je.values()),
                                  "verteilung": {str(n): sum(1 for v in je.values() if v == n)
                                                 for n in sorted(set(je.values()))}})

    async def trainingsplan(_):
        plan = await dienst.trainingsplan()
        plan.pop("_saetze_da", None)
        return web.json_response(plan)

    async def runde_vorschlagen(request):
        d = await request.json()
        try:
            return web.json_response(await dienst.naechste_runde(d.get("person", ""), d.get("echo", ""),
                                                                 int(d.get("aufnahmen") or 90)))
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)

    async def trainingspaket(_):
        """Trainingsprogramm für Windows (Ordner app/windows) als ZIP."""
        import io as _io
        import zipfile as _zip
        ordner = Path(__file__).parent / "windows"
        puffer = _io.BytesIO()
        with _zip.ZipFile(puffer, "w", _zip.ZIP_DEFLATED) as z:
            for datei in sorted(ordner.iterdir()):
                if datei.is_file():
                    z.write(datei, "stt_training/" + datei.name)
        return web.Response(body=puffer.getvalue(), content_type="application/zip",
                            headers={"Content-Disposition": 'attachment; filename="stt_training_windows.zip"'})

    async def profil_holen(_):
        return web.json_response(dienst.profil_uebersicht())

    async def profil_speichern(request):
        dienst.speicher.profil_setzen(await request.json())
        return web.json_response(dienst.profil_uebersicht())

    async def steuerwoerter(_):
        from satzbau import STEUERWOERTER, STEUERWORT_BEISPIEL, STEUERWORT_GRUPPE
        aus = set(dienst.speicher.einstellungen.get("steuerwoerter_aus", []))
        return web.json_response([{"wort": w, "an": w not in aus, "gruppe": STEUERWORT_GRUPPE.get(w, ""),
                                   "beispiel": STEUERWORT_BEISPIEL.get(w, "")} for w, _m in STEUERWOERTER])

    async def satelliten(_):
        if not dienst.satelliten:
            try:
                dienst.satelliten = await dienst.ha.satelliten()
            except Exception as err:   # noqa: BLE001
                return web.json_response({"fehler": str(err)}, status=502)
        offen = sum(1 for e in dienst.index.eintraege if e.get("status") == "training" and not e.get("person"))
        return web.json_response({"satelliten": dienst.satelliten, "ohne_zuordnung": offen})

    async def training_zuordnen(request):
        d = await request.json()
        try:
            anzahl = dienst.trainings_zuordnen(d.get("person", ""), d.get("echo", ""))
        except ValueError as err:
            return web.json_response({"fehler": str(err)}, status=400)
        return web.json_response({"anzahl": anzahl})

    async def intents_status(_):
        return web.json_response({**dienst.intents.status(), "fehler": dienst.intents_fehler,
                                  "modus": dienst.speicher.einstellungen["intents_modus"],
                                  "url": dienst.speicher.einstellungen["intents_url"],
                                  "sprache": dienst.speicher.einstellungen["intents_sprache"]})

    async def intents_laden(request):
        d = await request.json()
        neu = {k: d[k] for k in ("intents_modus", "intents_url", "intents_sprache") if k in d}
        if neu.get("intents_modus") not in (None, "version", "github"):
            return web.json_response({"fehler": "Unbekannter Modus"}, status=400)
        dienst.speicher.einstellungen_setzen(neu)
        await dienst.intents_aktualisieren(erzwingen=True)
        return await intents_status(request)

    async def training_zip(request):
        q = {x for x in request.query.get("q", "aufgenommen,bestaetigt,eindeutig").split(",") if x in QUALITAETEN}
        zeilen = metadaten(dienst.index, sp.korrekturen, q, nur_vorhanden=sp.audio, einordnen=dienst.einordner())
        if not zeilen:
            return web.json_response({"fehler": "Keine passenden Aufnahmen lokal vorhanden"}, status=404)
        ziel = Path("/tmp/stt_trainingsdaten.zip")
        anzahl = await asyncio.get_running_loop().run_in_executor(None, zip_erstellen, ziel, zeilen, sp.audio)
        _LOG.info("Trainingsdaten exportiert: %d Aufnahmen", anzahl)
        return web.FileResponse(ziel, headers={
            "Content-Type": "application/zip",
            "Content-Disposition": f'attachment; filename="stt_trainingsdaten_{time.strftime("%Y%m%d")}.zip"'})

    async def drive_einstellungen(request):
        d = await request.json()
        dienst.drive.einstellen(d.get("client_id", ""), d.get("client_secret", ""), d.get("ordner", ""))
        if "drive_hochladen" in d:
            sp.einstellungen_setzen({"drive_hochladen": d["drive_hochladen"]})
        return web.json_response(dienst.drive.status())

    async def drive_verbinden(_):
        try:
            return web.json_response(await dienst.drive.anmeldung_starten())
        except Exception as err:
            return web.json_response({"fehler": str(err)}, status=400)

    async def drive_trennen(_):
        dienst.drive.trennen()
        return web.json_response(dienst.drive.status())

    async def drive_jetzt(_):
        dienst.metadata_veraendert = True
        return web.json_response(await dienst.drive_hochladen())

    async def csv_export(_):
        return web.Response(text=sp.csv(), content_type="text/csv", charset="utf-8",
                            headers={"Content-Disposition":
                                     'attachment; filename="korrekturen.csv"'})

    async def ersetzen(request):
        d = await request.json()
        return web.json_response(dienst.ersetzen(d.get("alt", ""), d.get("neu", ""), bool(d.get("nur_zaehlen"))))

    app.router.add_post("/api/ersetzen", ersetzen)

    async def kein_befehl_uebernehmen(_):
        return web.json_response({"anzahl": dienst.unbrauchbar_zu_kein_befehl()})

    app.router.add_post("/api/kein_befehl/uebernehmen", kein_befehl_uebernehmen)

    async def pruefliste(request):
        return web.json_response(dienst.pruefliste(request.query.get("art", "alle"), int(request.query.get("n", "50"))))

    app.router.add_get("/api/pruefliste", pruefliste)

    async def abgleich(_):
        return web.json_response(dienst.trainingsabgleich())

    async def abgleich_aktion(request):
        d = await request.json()
        if d.get("passt"):
            dienst.abgleich_passt(d["passt"])
            return web.json_response({"ok": True})
        if d.get("passt_zuruecksetzen"):
            dienst.speicher.einstellungen_setzen({"abgleich_ok": []})
            return web.json_response({"ok": True})
        return web.json_response({"anzahl": dienst.aus_training_nehmen(d.get("aus_training") or [])})

    app.router.add_get("/api/abgleich", abgleich)
    app.router.add_post("/api/abgleich", abgleich_aktion)

    async def diagnose(_):
        from diagnose import bericht
        return web.json_response(bericht())

    app.router.add_get("/api/diagnose", diagnose)
    app.router.add_get("/", index)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/einstellungen", einstellungen)
    app.router.add_get("/api/korrekturen", korrekturen)
    app.router.add_post("/api/korrekturen", korrektur_setzen)
    app.router.add_delete("/api/korrekturen/{id}", korrektur_loeschen)
    app.router.add_post("/api/korrekturen/mehrfach", korrekturen_mehrfach)
    app.router.add_get("/api/verlauf", verlauf)
    app.router.add_get("/api/begriffe", begriffe)
    app.router.add_post("/api/begriffe/aktualisieren", begriffe_aktualisieren)
    app.router.add_post("/api/testen", testen)
    app.router.add_get("/api/audio/{name}", audio)
    app.router.add_get("/api/korrekturen.csv", csv_export)
    app.router.add_post("/api/vergleich", vergleich)
    app.router.add_get("/api/training", training)
    app.router.add_get("/api/aufnahme", aufnahme_status)
    app.router.add_post("/api/aufnahme/start", aufnahme_start)
    app.router.add_post("/api/aufnahme/aktion", aufnahme_aktion)
    app.router.add_get("/api/aufnahme/vorschlaege", aufnahme_vorschlaege)

    async def aufnahme_freie_auswahl(request):
        await dienst.begriffe_aktualisieren()
        try:
            anzahl = max(3, min(60, int(request.query.get("anzahl", 20))))
        except ValueError:
            anzahl = 20
        return web.json_response(await dienst.freie_auswahl(anzahl))

    app.router.add_get("/api/aufnahme/freie_auswahl", aufnahme_freie_auswahl)
    app.router.add_get("/api/intents", intents_status)
    app.router.add_get("/api/satelliten", satelliten)
    app.router.add_post("/api/training/zuordnen", training_zuordnen)
    app.router.add_get("/api/steuerwoerter", steuerwoerter)
    app.router.add_get("/api/profil", profil_holen)
    app.router.add_get("/api/trainingspaket.zip", trainingspaket)
    app.router.add_get("/api/trainingsplan", trainingsplan)
    app.router.add_post("/api/aufnahme/naechste_runde", runde_vorschlagen)
    app.router.add_post("/api/beschriftung", beschriftung)
    app.router.add_post("/api/befehle/loeschen", befehle_loeschen)
    app.router.add_post("/api/rechtschreibung", rechtschreibung)
    app.router.add_get("/api/rechtschreibung/alle", rechtschreibung_alle)
    app.router.add_post("/api/rechtschreibung/anwenden", rechtschreibung_anwenden)
    app.router.add_post("/api/befehle/bestaetigen", befehle_bestaetigen)
    app.router.add_post("/api/aufnahme/wiederholungen", wiederholungen)
    app.router.add_post("/api/profil", profil_speichern)
    app.router.add_post("/api/intents", intents_laden)
    app.router.add_post("/api/aufnahme/diagnose", diagnose_start)
    app.router.add_get("/api/aufnahme/diagnose.zip", diagnose_zip)
    app.router.add_get("/api/training.zip", training_zip)
    app.router.add_post("/api/drive/einstellungen", drive_einstellungen)
    app.router.add_post("/api/drive/verbinden", drive_verbinden)
    app.router.add_post("/api/drive/trennen", drive_trennen)
    app.router.add_post("/api/drive/jetzt", drive_jetzt)
    return app


async def web_starten(dienst, port: int) -> None:
    runner = web.AppRunner(routen(dienst), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
