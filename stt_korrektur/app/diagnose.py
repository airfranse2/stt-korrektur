"""Offene Dateien und Verbindungen des Add-ons (Suche nach „No file descriptors available“)."""
from __future__ import annotations

import os
import resource
from collections import Counter

ZUSTAENDE = {"01": "verbunden", "02": "SYN_SENT", "03": "SYN_RECV", "04": "FIN_WAIT1", "05": "FIN_WAIT2",
             "06": "TIME_WAIT", "07": "CLOSE", "08": "CLOSE_WAIT", "09": "LAST_ACK", "0A": "wartet (LISTEN)",
             "0B": "CLOSING"}


def limit_anheben() -> tuple[int, int]:
    """Weiches Limit für offene Dateien auf das harte Limit anheben (Alpine-Standard ist oft 1024)."""
    weich, hart = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hart != resource.RLIM_INFINITY and weich < hart:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hart, hart))
            weich = hart
        except (ValueError, OSError):
            pass
    return weich, hart


def _port(hexwert: str) -> int:
    return int(hexwert.split(":")[1], 16)


def _sockets() -> dict[str, tuple[int, int, str]]:
    """Inode → (lokaler Port, Port der Gegenstelle, Zustand)."""
    aus: dict[str, tuple[int, int, str]] = {}
    for datei in ("/proc/self/net/tcp", "/proc/self/net/tcp6"):
        try:
            zeilen = open(datei, encoding="ascii").read().splitlines()[1:]   # noqa: SIM115 – sofort gelesen
        except OSError:
            continue
        for z in zeilen:
            t = z.split()
            if len(t) > 9:
                aus[t[9]] = (_port(t[1]), _port(t[2]), ZUSTAENDE.get(t[3], t[3]))
    return aus


def bericht(wyoming_port: int = 10310, web_port: int = 8099) -> dict:
    try:
        fds = os.listdir("/proc/self/fd")
    except OSError:
        return {"verfuegbar": False}
    socks = _sockets()
    arten: Counter = Counter()
    verbindungen: Counter = Counter()
    dateien: Counter = Counter()
    for fd in fds:
        try:
            ziel = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if ziel.startswith("socket:["):
            arten["Verbindungen"] += 1
            info = socks.get(ziel[8:-1])
            if info:
                lokal, fern, zustand = info
                if lokal == wyoming_port:
                    wer = "Wyoming (Home Assistant → Add-on)"
                elif lokal == web_port:
                    wer = "Oberfläche"
                elif fern == 8123:
                    wer = "Add-on → Home Assistant"
                elif fern == 443:
                    wer = "Add-on → Internet (Google)"
                else:
                    wer = f"Port {lokal}↔{fern}"
                verbindungen[f"{wer} · {zustand}"] += 1
            else:
                verbindungen["sonstige"] += 1
        elif ziel.startswith("/"):
            arten["Dateien"] += 1
            dateien[os.path.dirname(ziel)] += 1
        else:
            arten["Sonstiges"] += 1
    weich, hart = resource.getrlimit(resource.RLIMIT_NOFILE)
    return {"verfuegbar": True, "offen": len(fds), "limit": weich, "limit_hart": hart,
            "arten": dict(arten), "verbindungen": verbindungen.most_common(12),
            "ordner": dateien.most_common(8)}
