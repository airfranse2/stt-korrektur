"""Ablage der Aufnahmen in Google Drive.

Anmeldung per Gerätecode (OAuth "TV und Geräte mit begrenzter Eingabe"):
  1. Du trägst Client-ID und Client-Secret deines eigenen Google-Cloud-Projekts ein.
  2. Das Add-on zeigt einen Code; du bestätigst ihn auf google.com/device.
  3. Das Add-on erhält dauerhaften Zugriff – aber nur auf Dateien, die es selbst
     angelegt hat (Berechtigung "drive.file"), nicht auf den Rest deines Drive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path

import aiohttp

_LOG = logging.getLogger("stt_korrektur.drive")

OAUTH = os.environ.get("GOOGLE_OAUTH_URL", "https://oauth2.googleapis.com")
DRIVE = os.environ.get("GOOGLE_DRIVE_URL", "https://www.googleapis.com")
SCOPE = "https://www.googleapis.com/auth/drive.file"
ORDNER_MIME = "application/vnd.google-apps.folder"


class GoogleDrive:
    def __init__(self, daten: Path):
        self.pfad = daten / "google_drive.json"
        self.konfig: dict = {}
        if self.pfad.exists():
            try:
                self.konfig = json.loads(self.pfad.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.konfig = {}
        self._token = ""
        self._token_bis = 0.0
        self.anmeldung: dict = {}        # laufende Gerätecode-Anmeldung
        self.letzter_fehler = ""
        self._session: aiohttp.ClientSession | None = None

    # ------------------------------------------------------------- Zustand

    def _speichern(self) -> None:
        tmp = self.pfad.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.konfig, indent=2), encoding="utf-8")
        tmp.replace(self.pfad)
        try:
            os.chmod(self.pfad, 0o600)
        except OSError:
            pass

    @property
    def verbunden(self) -> bool:
        return bool(self.konfig.get("refresh_token"))

    def status(self) -> dict:
        return {
            "client_id": self.konfig.get("client_id", ""),
            "hat_secret": bool(self.konfig.get("client_secret")),
            "ordner": self.konfig.get("ordner", "STT-Korrektur"),
            "verbunden": self.verbunden,
            "ordner_id": self.konfig.get("ordner_id", ""),
            "anmeldung": {k: self.anmeldung.get(k) for k in ("user_code", "verification_url", "laeuft")}
                         if self.anmeldung else {},
            "fehler": self.letzter_fehler,
        }

    def einstellen(self, client_id: str, client_secret: str, ordner: str) -> None:
        if client_id != self.konfig.get("client_id") or (client_secret and
                                                        client_secret != self.konfig.get("client_secret")):
            # andere Zugangsdaten → alte Anmeldung verwerfen
            self.konfig.pop("refresh_token", None)
            self.konfig.pop("ordner_id", None)
        self.konfig["client_id"] = client_id.strip()
        if client_secret:
            self.konfig["client_secret"] = client_secret.strip()
        if ordner and ordner != self.konfig.get("ordner"):
            self.konfig["ordner"] = ordner.strip()
            self.konfig.pop("ordner_id", None)
            self.konfig.pop("metadata_id", None)
        self._speichern()

    def trennen(self) -> None:
        for k in ("refresh_token", "ordner_id", "metadata_id"):
            self.konfig.pop(k, None)
        self._token = ""
        self._speichern()

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
        return self._session

    async def schliessen(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ----------------------------------------------------------- Anmeldung

    async def anmeldung_starten(self) -> dict:
        if not self.konfig.get("client_id") or not self.konfig.get("client_secret"):
            raise RuntimeError("Bitte zuerst Client-ID und Client-Secret eintragen")
        s = await self.session()
        async with s.post(f"{OAUTH}/device/code",
                          data={"client_id": self.konfig["client_id"], "scope": SCOPE}) as r:
            d = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"Google lehnt ab: {d.get('error_description') or d.get('error') or r.status}")
        self.anmeldung = {"device_code": d["device_code"], "user_code": d["user_code"],
                          "verification_url": d.get("verification_url") or d.get("verification_uri"),
                          "intervall": int(d.get("interval", 5)), "bis": time.time() + int(d.get("expires_in", 1800)),
                          "laeuft": True}
        asyncio.create_task(self._anmeldung_abwarten())
        return self.status()

    async def _anmeldung_abwarten(self) -> None:
        a = self.anmeldung
        s = await self.session()
        while a.get("laeuft") and time.time() < a["bis"]:
            await asyncio.sleep(a["intervall"])
            async with s.post(f"{OAUTH}/token", data={
                    "client_id": self.konfig["client_id"], "client_secret": self.konfig["client_secret"],
                    "device_code": a["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}) as r:
                d = await r.json(content_type=None)
            fehler = d.get("error")
            if not fehler:
                self.konfig["refresh_token"] = d["refresh_token"]
                self._token, self._token_bis = d["access_token"], time.time() + int(d.get("expires_in", 3600)) - 60
                self._speichern()
                self.letzter_fehler = ""
                _LOG.info("Google Drive verbunden")
                break
            if fehler == "slow_down":
                a["intervall"] += 5
            elif fehler != "authorization_pending":
                self.letzter_fehler = f"Anmeldung fehlgeschlagen: {d.get('error_description') or fehler}"
                _LOG.warning(self.letzter_fehler)
                break
        self.anmeldung = {}

    async def _zugang(self) -> str:
        if self._token and time.time() < self._token_bis:
            return self._token
        if not self.verbunden:
            raise RuntimeError("Google Drive ist nicht verbunden")
        s = await self.session()
        async with s.post(f"{OAUTH}/token", data={
                "client_id": self.konfig["client_id"], "client_secret": self.konfig.get("client_secret", ""),
                "refresh_token": self.konfig["refresh_token"], "grant_type": "refresh_token"}) as r:
            d = await r.json(content_type=None)
        if "access_token" not in d:
            fehler = d.get("error_description") or d.get("error") or "unbekannt"
            if d.get("error") == "invalid_grant":
                self.trennen()
                fehler += " – bitte neu verbinden"
            raise RuntimeError(f"Google-Zugang abgelehnt: {fehler}")
        self._token, self._token_bis = d["access_token"], time.time() + int(d.get("expires_in", 3600)) - 60
        return self._token

    # --------------------------------------------------------------- Dateien

    async def _kopf(self) -> dict:
        return {"Authorization": f"Bearer {await self._zugang()}"}

    async def ordner_id(self) -> str:
        if self.konfig.get("ordner_id"):
            return self.konfig["ordner_id"]
        s = await self.session()
        name = self.konfig.get("ordner", "STT-Korrektur")
        async with s.post(f"{DRIVE}/drive/v3/files", headers=await self._kopf(),
                          json={"name": name, "mimeType": ORDNER_MIME}) as r:
            d = await r.json(content_type=None)
            if r.status >= 300:
                raise RuntimeError(f"Ordner anlegen fehlgeschlagen: {d}")
        self.konfig["ordner_id"] = d["id"]
        self._speichern()
        return d["id"]

    async def _hochladen(self, name: str, inhalt: bytes, mime: str, datei_id: str = "") -> str:
        s = await self.session()
        if datei_id:   # vorhandene Datei überschreiben
            async with s.patch(f"{DRIVE}/upload/drive/v3/files/{datei_id}?uploadType=media",
                               headers={**await self._kopf(), "Content-Type": mime}, data=inhalt) as r:
                d = await r.json(content_type=None)
                if r.status == 404:
                    return await self._hochladen(name, inhalt, mime)
                if r.status >= 300:
                    raise RuntimeError(f"Upload fehlgeschlagen ({r.status}): {str(d)[:200]}")
                return d.get("id", datei_id)
        grenze = uuid.uuid4().hex
        meta = json.dumps({"name": name, "parents": [await self.ordner_id()]}).encode()
        koerper = (f"--{grenze}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode() + meta +
                   f"\r\n--{grenze}\r\nContent-Type: {mime}\r\n\r\n".encode() + inhalt +
                   f"\r\n--{grenze}--\r\n".encode())
        async with s.post(f"{DRIVE}/upload/drive/v3/files?uploadType=multipart",
                          headers={**await self._kopf(),
                                   "Content-Type": f"multipart/related; boundary={grenze}"},
                          data=koerper) as r:
            d = await r.json(content_type=None)
            if r.status == 404 and self.konfig.get("ordner_id"):
                # Ordner wurde in Drive gelöscht → neu anlegen
                self.konfig.pop("ordner_id", None)
                return await self._hochladen(name, inhalt, mime)
            if r.status >= 300:
                raise RuntimeError(f"Upload fehlgeschlagen ({r.status}): {str(d)[:200]}")
        return d["id"]

    async def doppelte_entfernen(self, behalten: set[str]) -> int:
        """Legt Dateien mit gleichem Namen im Ordner in den Papierkorb.
        Behalten wird die Datei, deren ID das Add-on kennt (sonst die älteste)."""
        ordner = self.konfig.get("ordner_id")
        if not ordner:
            return 0
        s = await self.session()
        dateien, seite = [], ""
        while True:
            params = {"q": f"'{ordner}' in parents and trashed=false", "pageSize": "1000",
                      "fields": "nextPageToken,files(id,name,createdTime)", "orderBy": "createdTime"}
            if seite:
                params["pageToken"] = seite
            async with s.get(f"{DRIVE}/drive/v3/files", headers=await self._kopf(), params=params) as r:
                d = await r.json(content_type=None)
                if r.status >= 300:
                    raise RuntimeError(f"Dateiliste fehlgeschlagen ({r.status}): {str(d)[:200]}")
            dateien += d.get("files", [])
            seite = d.get("nextPageToken", "")
            if not seite:
                break
        nach_name: dict[str, list[dict]] = {}
        for datei in dateien:
            nach_name.setdefault(datei["name"], []).append(datei)
        entfernt = 0
        for gruppe in nach_name.values():
            if len(gruppe) < 2:
                continue
            bleibt = next((g for g in gruppe if g["id"] in behalten), gruppe[0])
            for g in gruppe:
                if g is bleibt:
                    continue
                async with s.patch(f"{DRIVE}/drive/v3/files/{g['id']}", headers=await self._kopf(),
                                   json={"trashed": True}) as r:
                    if r.status < 300:
                        entfernt += 1
        return entfernt

    async def papierkorb(self, datei_id: str) -> None:
        s = await self.session()
        async with s.patch(f"{DRIVE}/drive/v3/files/{datei_id}", headers=await self._kopf(),
                           json={"trashed": True}) as r:
            if r.status >= 300 and r.status != 404:
                raise RuntimeError(f"Papierkorb fehlgeschlagen ({r.status})")

    async def aufnahme_hochladen(self, pfad: Path) -> str:
        return await self._hochladen(pfad.name, pfad.read_bytes(), "audio/wav")

    async def metadata_hochladen(self, csv: str) -> None:
        neu = await self._hochladen("metadata.csv", csv.encode("utf-8-sig"), "text/csv",
                                    self.konfig.get("metadata_id", ""))
        if neu != self.konfig.get("metadata_id"):
            self.konfig["metadata_id"] = neu
            self._speichern()
