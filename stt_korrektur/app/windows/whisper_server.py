"""Whisper-Server für Home Assistant auf dem Windows-PC (Wyoming-Protokoll, wie das Whisper-Add-on).

Zum Testen von Geschwindigkeit und Qualität auf der Grafikkarte: in Home Assistant als Wyoming-Integration
(IP des PCs, Port) hinzufügen und in STT-Korrektur als Spracherkennung auswählen.

  python whisper_server.py                       Auswahlmenü
  python whisper_server.py --modell eigen        neuestes eigenes Modell aus „ergebnisse“ (Port 10300)
  python whisper_server.py --modell large-v3-turbo
  python whisper_server.py --modell D:\\Pfad\\zum\\Modellordner --port 10305

Mehrere Modelle gleichzeitig: Server mehrfach starten – jedes Modell hat seinen eigenen Port.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import socket
import sys
import time
from datetime import datetime
from functools import partial
from pathlib import Path

from stt_training import bisheriges_modell, cuda_dlls

ORDNER = Path(__file__).resolve().parent
# Name → (Hugging-Face-Modell oder „eigen“, Port, Beschreibung)
MODELLE = {
    "eigen": ("eigen", 10300, "dein eigenes Modell (neuestes aus „ergebnisse“)"),
    "large-v3-turbo": ("mobiuslabsgmbh/faster-whisper-large-v3-turbo", 10301,
                       "large-v3-turbo – fast so gut wie large, deutlich schneller (~1,6 GB Download)"),
    "large-v3": ("Systran/faster-whisper-large-v3", 10302, "large-v3 – das größte, am langsamsten (~3 GB Download)"),
    "medium": ("Systran/faster-whisper-medium", 10303, "medium (~1,5 GB Download)"),
    "small": ("Systran/faster-whisper-small", 10304, "small – das Original, wie vor dem Training"),
}


def auswaehlen() -> str:
    print("\nWelches Modell soll der Server anbieten?\n")
    namen = list(MODELLE)
    for i, n in enumerate(namen, 1):
        print(f"  {i}) {n:<15} Port {MODELLE[n][1]}   {MODELLE[n][2]}")
    while True:
        w = input("\nNummer (Enter = 1): ").strip() or "1"
        if w.isdigit() and 1 <= int(w) <= len(namen):
            return namen[int(w) - 1]


def ip_adressen() -> list[str]:
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.0.1", 9))   # schickt nichts, ermittelt nur die Netzwerkkarte zum Heimnetz
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips.update(a for a in socket.gethostbyname_ex(socket.gethostname())[2] if not a.startswith("127."))
    except OSError:
        pass
    return sorted(ips)


class Erkenner:
    def __init__(self, modell: str, geraet: str, beam: int, sprache: str, anzeigename: str):
        import numpy as np
        from faster_whisper import WhisperModel
        self.np, self.beam, self.sprache, self.name = np, beam, sprache, anzeigename
        eigen = Path(modell).is_dir()
        versuche = [(geraet, "int8_float16" if eigen else "float16")] if geraet == "cuda" else []
        versuche.append(("cpu", "int8"))
        letzter = None
        for g, art in versuche:
            try:
                print(f"   Lade {anzeigename} auf {g.upper()} ({art}) – beim ersten Mal wird ggf. heruntergeladen …", flush=True)
                self.m = WhisperModel(modell, device=g, compute_type=art)
                list(self.m.transcribe(np.zeros(16000, dtype="float32"), language=sprache)[0])   # Aufwärmen
                self.geraet = g
                return
            except Exception as err:   # noqa: BLE001
                letzter = err
                if g == "cuda":
                    print(f"   Hinweis: Grafikkarte nicht nutzbar ({str(err)[:150]}) – nehme die CPU.")
        raise SystemExit(f"Modell lässt sich nicht laden: {letzter}")

    def erkennen(self, pcm: bytes) -> str:
        x = self.np.frombuffer(pcm, dtype=self.np.int16).astype("float32") / 32768.0
        segmente, _ = self.m.transcribe(x, language=self.sprache, beam_size=self.beam,
                                        condition_on_previous_text=False, vad_filter=False)
        return " ".join(s.text.strip() for s in segmente).strip()


def main() -> None:
    ap = argparse.ArgumentParser(description="Whisper-Server (Wyoming) für Home Assistant")
    ap.add_argument("--modell", help="eigen, large-v3-turbo, large-v3, medium, small oder Ordner eines Modells")
    ap.add_argument("--port", type=int, help="Standard je nach Modell (eigen 10300, large-v3-turbo 10301 …)")
    ap.add_argument("--geraet", default="cuda", choices=["cuda", "cpu"])
    ap.add_argument("--beam", type=int, default=5, help="wie im Whisper-Add-on (5)")
    ap.add_argument("--sprache", default="de")
    args = ap.parse_args()

    from wyoming.asr import Transcribe, Transcript
    from wyoming.audio import AudioChunk, AudioChunkConverter, AudioStart, AudioStop
    from wyoming.event import Event
    from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
    from wyoming.server import AsyncEventHandler, AsyncServer

    wahl = args.modell or auswaehlen()
    if wahl in MODELLE:
        quelle, port, _ = MODELLE[wahl]
    else:
        quelle, port = wahl, 10305
    if quelle == "eigen":
        gefunden = bisheriges_modell(ORDNER / "ergebnisse")
        if not gefunden:
            sys.exit("Kein eigenes Modell im Ordner „ergebnisse“ gefunden – Ordner mit --modell angeben.")
        quelle, anzeige = str(gefunden), f"eigenes Modell ({gefunden.parent.name})"
    elif Path(quelle).is_dir():
        anzeige = f"Modell {Path(quelle).name}"
    else:
        anzeige = wahl
    port = args.port or port

    cuda_dlls()
    erk = Erkenner(quelle, args.geraet, args.beam, args.sprache, anzeige)
    sperre = asyncio.Lock()
    protokoll = ORDNER / "ergebnisse" / "server_zeiten.csv"
    protokoll.parent.mkdir(exist_ok=True)
    neu = not protokoll.exists()
    with protokoll.open("a", newline="", encoding="utf-8-sig") as f:
        if neu:
            csv.writer(f, delimiter=";").writerow(["zeit", "modell", "geraet", "audio_s", "rechen_s", "text"])

    info = Info(asr=[AsrProgram(
        name="stt-korrektur-pc", description=f"Whisper auf dem PC – {anzeige}",
        attribution=Attribution(name="STT-Korrektur", url="https://github.com/SYSTRAN/faster-whisper"),
        installed=True, version="1.0",
        models=[AsrModel(name=anzeige, description=anzeige, installed=True, version="1.0",
                         attribution=Attribution(name="OpenAI / SYSTRAN", url="https://github.com/SYSTRAN/faster-whisper"),
                         languages=[args.sprache])])])

    class Verbindung(AsyncEventHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.umwandler = AudioChunkConverter(rate=16000, width=2, channels=1)
            self.puffer = bytearray()

        async def handle_event(self, event: Event) -> bool:
            if Describe.is_type(event.type):
                await self.write_event(info.event())
                return True
            if Transcribe.is_type(event.type) or AudioStart.is_type(event.type):
                if AudioStart.is_type(event.type):
                    self.puffer = bytearray()
                return True
            if AudioChunk.is_type(event.type):
                self.puffer += self.umwandler.convert(AudioChunk.from_event(event)).audio
                return True
            if AudioStop.is_type(event.type):
                pcm, self.puffer = bytes(self.puffer), bytearray()
                sek = len(pcm) / 32000
                start = time.perf_counter()
                async with sperre:   # eine Grafikkarte: Anfragen nacheinander
                    text = await asyncio.get_running_loop().run_in_executor(None, erk.erkennen, pcm)
                dauer = time.perf_counter() - start
                await self.write_event(Transcript(text=text).event())
                print(f"{datetime.now():%H:%M:%S}  {sek:4.1f} s Audio → {dauer:4.2f} s gerechnet  „{text}“", flush=True)
                try:
                    with protokoll.open("a", newline="", encoding="utf-8-sig") as f:
                        csv.writer(f, delimiter=";").writerow([f"{datetime.now():%Y-%m-%d %H:%M:%S}", anzeige, erk.geraet,
                                                                f"{sek:.1f}".replace(".", ","),
                                                                f"{dauer:.2f}".replace(".", ","), text])
                except OSError:
                    pass   # z. B. CSV gerade in Excel geöffnet
                return False
            return True

    print(f"\n   Bereit: {anzeige} auf {erk.geraet.upper()}, Port {port}")
    ips = ip_adressen()
    print("   In Home Assistant: Einstellungen → Geräte & Dienste → Integration hinzufügen → Wyoming Protocol")
    print(f"     Host: {' oder '.join(ips) if ips else '<IP dieses PCs>'}   Port: {port}")
    print("   Danach in STT-Korrektur unter Einstellungen → Sprache diese Spracherkennung auswählen.")
    print("   Fragt Windows nach der Firewall: „Zugriff zulassen“ für private Netzwerke.")
    print(f"   Zeiten werden protokolliert in {protokoll}\n   Beenden: Fenster schließen oder Strg+C\n", flush=True)
    server = AsyncServer.from_uri(f"tcp://0.0.0.0:{port}")
    try:
        asyncio.run(server.run(partial(Verbindung)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
