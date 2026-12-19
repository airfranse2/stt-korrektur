"""STT-Korrektur – Whisper auf deine Stimmen, deine Echos und deine Gerätenamen trainieren.

Ablauf (alles in einem Lauf):
  1. Daten prüfen      metadata.csv + Aufnahmen aus dem Google-Drive-Ordner (oder dem ZIP aus dem Add-on)
  2. Aufteilen         Training = gezielte Trainingsaufnahmen · Test = bestätigte Alltagsbefehle
  3. Vorher messen     Original-Modell(e) auf der Testmenge (faster-whisper, wie im Whisper-Add-on)
  4. Trainieren        LoRA auf whisper-small (behält das allgemeine Deutsch, lernt deine Befehle)
  5. Umwandeln         ins faster-whisper-Format (int8, wie „small-int8“)
  6. Nachher messen    eigenes Modell auf derselben Testmenge, Bericht als bericht.md

Nur prüfen, ohne etwas herunterzuladen oder zu trainieren:
  python stt_training.py --daten "G:\\Meine Ablage\\STT-Korrektur" --nur-pruefen
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

SR = 16000

# ---------------------------------------------------------------------------------------- Texte


ZAHLWOERTER = {w: str(i) for i, w in enumerate(
    "null eins zwei drei vier fünf sechs sieben acht neun zehn elf zwölf dreizehn vierzehn fünfzehn "
    "sechzehn siebzehn achtzehn neunzehn zwanzig".split())}
ZAHLWOERTER.update({"zwo": "2", "dreißig": "30", "vierzig": "40", "fünfzig": "50", "sechzig": "60",
                    "siebzig": "70", "achtzig": "80", "neunzig": "90", "hundert": "100", "einhundert": "100"})
# gleichwertige Schreibweisen – das Ergebnis in Home Assistant ist dasselbe („ein“/„eine“ bleiben Wörter)
SCHREIBWEISEN = {"vorne": "vorn", "gerne": "gern", "okay": "ok", "stop": "stopp"}


def normalisieren(text: str) -> str:
    """Vergleichsform für die Auswertung: klein, ohne Satzzeichen, Prozent einheitlich, Zahlwörter als Ziffern
    („zwei“ = „2“), alte/neue Rechtschreibung gleich („Rolladen“ = „Rollladen“, „ß“ = „ss“)."""
    t = (text or "").lower().replace("%", " prozent ").replace("ß", "ss")
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"(\w)\1\1+", r"\1\1", t)   # dreifache Buchstaben: Rollladen → rolladen (wie alte Schreibweise)
    woerter = [ZAHLWOERTER.get(w.replace("ss", "ß"), ZAHLWOERTER.get(w, w)) for w in t.split()]
    return " ".join(SCHREIBWEISEN.get(w, w) for w in woerter)


def satzform(text: str) -> str:
    """Wie normalisieren, zusätzlich ohne Leerzeichen („Gang Licht“ = „Ganglicht“, das Add-on vereinheitlicht das)."""
    return normalisieren(text).replace(" ", "")


def wortfehler(ref: str, hyp: str) -> tuple[int, int]:
    """(Fehler, Wörter) nach Levenshtein auf Wortebene."""
    r, h = normalisieren(ref).split(), normalisieren(hyp).split()
    d = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        vorher, d[0] = d[0], i
        for j, hw in enumerate(h, 1):
            vorher, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, vorher + (rw != hw))
    return d[len(h)], max(1, len(r))


# ---------------------------------------------------------------------------------------- Daten


def daten_laden(ordner: Path) -> tuple[list[dict], int]:
    meta = ordner / "metadata.csv"
    if not meta.exists():
        kandidaten = list(ordner.rglob("metadata.csv"))
        if not kandidaten:
            sys.exit(f"Keine metadata.csv in {ordner} gefunden.")
        meta = kandidaten[0]
        ordner = meta.parent
    zeilen, fehlen = [], 0
    with meta.open(encoding="utf-8-sig") as f:   # Google Drive: mit BOM
        for z in csv.DictReader(f):
            name = (z.get("file_name") or "").strip()
            if not name or name.endswith(("/", "\\")) or not name.lower().endswith(".wav"):
                fehlen += 1   # Zeile ohne Aufnahme
                continue
            for pfad in (ordner / name, ordner / Path(name).name, ordner / "audio" / Path(name).name):
                if pfad.is_file():
                    z["pfad"] = str(pfad)
                    break
            else:
                fehlen += 1
                continue
            zeilen.append(z)
    return zeilen, fehlen


def aufteilen(zeilen: list[dict], seed: int = 1) -> tuple[list[dict], list[dict], list[dict]]:
    """Training: gezielt aufgenommene Sätze. Test: Alltagsbefehle mit verlässlichem Text
    (von dir bestätigt/beschriftet, oder eindeutig erkannt und ausgeführt).
    Validierung: 5 % der Trainingssätze (ganze Sätze, damit nichts doppelt zählt)."""
    # „Kein Befehl“ (Geräusch / nur „Alexa“, Text leer): Hälfte ins Training – das Modell lernt, dann nichts
    # auszugeben –, Hälfte bleibt im Test, um zu messen, wie oft es trotzdem einen Befehl erfindet
    kein = sorted((z for z in zeilen if z.get("qualitaet") == "kein_befehl"), key=lambda z: z["file_name"])
    for z in kein:
        z["transcription"], z["einheit"] = "", "Kein Befehl"
    kein_training = {z["file_name"] for z in kein[::2]}
    train = [z for z in zeilen if z.get("einsatz") == "training" and z.get("transcription")]
    train += [z for z in kein if z["file_name"] in kein_training]
    test = [z for z in zeilen if z.get("einsatz") == "test" and z.get("transcription") and (
        z.get("qualitaet") == "bestaetigt" or
        (z.get("qualitaet") == "eindeutig" and z.get("ergebnis", "") in ("ausgefuehrt", "")))]
    test += [z for z in kein if z["file_name"] not in kein_training]
    # Schwere Alltagsfälle: Whisper hat etwas anderes gehört als gesagt wurde (z. B. „Fernsehlicht“ → „Couchlicht“).
    # Die Hälfte davon geht ins Training (echte Bedingungen: Abstand, Fernseher …), die andere bleibt im Test.
    schwer = sorted((z for z in test if z.get("transcription") and z.get("stt")
                     and satzform(z["stt"]) != satzform(z["transcription"])),
                    key=lambda z: z["file_name"])
    ins_training = {z["file_name"] for z in schwer[::2]}
    for z in schwer:
        z["schwer"] = "1"
    train = train + [z for z in test if z["file_name"] in ins_training]
    test = [z for z in test if z["file_name"] not in ins_training]
    saetze = sorted({normalisieren(z["transcription"]) for z in train if z.get("transcription")})
    random.Random(seed).shuffle(saetze)
    valid_saetze = set(saetze[:max(1, len(saetze) // 20)]) if len(saetze) >= 40 else set()
    ist_valid = lambda z: (z.get("transcription") and not z.get("schwer")
                           and normalisieren(z["transcription"]) in valid_saetze)
    valid = [z for z in train if ist_valid(z)]
    train = [z for z in train if not ist_valid(z)]
    return train, valid, test


def begrenzen(train: list[dict], maximal: int, seed: int = 1) -> tuple[list[dict], int]:
    """Höchstens „maximal“ Aufnahmen pro Satz, damit häufig aufgenommene Befehle (z. B. Medien-Navigation)
    das Modell nicht in ihre Richtung ziehen. Schwere Alltagsfälle und „kein Befehl“ bleiben immer drin.
    Ausgewählt wird reihum über Person × Echo – seltene Kombinationen zuerst, damit die Vielfalt bleibt."""
    if maximal <= 0:
        return train, 0
    je_satz = defaultdict(list)
    for z in train:
        je_satz[satzform(z.get("transcription", ""))].append(z)
    aus, weg = [], 0
    for satz, liste in je_satz.items():
        if not satz or len(liste) <= maximal:
            aus += liste
            continue
        fest = [z for z in liste if z.get("schwer")]
        je = defaultdict(list)
        for z in sorted((z for z in liste if not z.get("schwer")), key=lambda z: z["file_name"]):
            je[(z.get("person", ""), z.get("echo", ""))].append(z)
        rnd = random.Random(f"{seed}:{satz}")
        reihen = sorted(je.values(), key=lambda l: (len(l), l[0]["file_name"]))
        for l in reihen:
            rnd.shuffle(l)
        gewaehlt = []
        while len(fest) + len(gewaehlt) < maximal and any(reihen):
            for l in reihen:
                if l and len(fest) + len(gewaehlt) < maximal:
                    gewaehlt.append(l.pop())
        aus += fest + gewaehlt
        weg += len(liste) - len(fest) - len(gewaehlt)
    return aus, weg


def bisheriges_modell(ergebnisse: Path, ausser: Path | None = None) -> Path | None:
    """Neuestes fertiges eigenes Modell aus früheren Läufen (ergebnisse/<Datum>/stt-…-eigen-int8)."""
    if not ergebnisse.is_dir():
        return None
    kandidaten = [m for m in ergebnisse.glob("*/stt-*-eigen-int8") if (m / "model.bin").is_file()
                  and (ausser is None or m.parent.resolve() != ausser.resolve())]
    return max(kandidaten, key=lambda m: m.parent.name) if kandidaten else None


def uebersicht(name: str, zeilen: list[dict]) -> str:
    je = lambda feld: ", ".join(f"{k or '–'} {v}" for k, v in sorted(_zaehlen(zeilen, feld).items(), key=lambda x: -x[1])[:8])
    schwer = sum(1 for z in zeilen if z.get("schwer"))
    leer = sum(1 for z in zeilen if not z.get("transcription"))
    return (f"{name}: {len(zeilen)} Aufnahmen, {len({normalisieren(z['transcription']) for z in zeilen})} verschiedene Sätze"
            + (f", davon {schwer} schwere Alltagsfälle (falsch gehört, von dir beschriftet)" if schwer else "")
            + (f", {leer} × „kein Befehl“ (Geräusch, richtig = nichts)" if leer else "") + "\n"
            f"   Personen: {je('person')}\n   Echos: {je('echo')}\n   Einheiten: {je('einheit')}")


def _zaehlen(zeilen, feld):
    d = defaultdict(int)
    for z in zeilen:
        d[z.get(feld, "")] += 1
    return d


def audio_laden(pfad: str):
    import numpy as np
    import soundfile as sf
    x, sr = sf.read(pfad, dtype="float32", always_2d=True)
    x = x.mean(axis=1)
    if sr != SR:   # einfache lineare Umrechnung – die Aufnahmen sind normalerweise schon 16 kHz
        n = int(len(x) * SR / sr)
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype("float32")
    return x


# ---------------------------------------------------------------------------------------- Auswertung


def cuda_dlls() -> None:
    """faster-whisper (CTranslate2) braucht unter Windows die CUDA-Bibliotheken – die bringt torch mit."""
    try:
        import torch
        lib = Path(torch.__file__).parent / "lib"
        if lib.exists() and hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(lib))
            os.environ["PATH"] = str(lib) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass


def auswerten(modell: str, test: list[dict], geraet: str, beam: int = 5) -> dict:
    """Modell (faster-whisper-Name wie „small“ oder Ordner) auf der Testmenge laufen lassen."""
    import numpy as np
    from faster_whisper import WhisperModel
    rechenart = "int8_float16" if geraet == "cuda" else "int8"
    try:
        m = WhisperModel(modell, device=geraet, compute_type=rechenart)
        if geraet == "cuda":   # CUDA-Bibliotheken wirklich ladbar? (unter Windows die häufigste Stolperfalle)
            list(m.transcribe(np.zeros(16000, dtype="float32"), language="de")[0])
    except Exception as err:   # noqa: BLE001
        if geraet != "cuda":
            raise
        print(f"   Hinweis: faster-whisper kann die Grafikkarte nicht nutzen ({str(err)[:120]}) – messe auf der CPU (langsamer).")
        geraet, rechenart = "cpu", "int8"
        m = WhisperModel(modell, device="cpu", compute_type="int8")
    ergebnisse, start = [], time.time()
    for i, z in enumerate(test, 1):
        segmente, _info = m.transcribe(audio_laden(z["pfad"]), language="de", beam_size=beam,
                                       condition_on_previous_text=False, vad_filter=False)
        hyp = " ".join(s.text.strip() for s in segmente).strip()
        f, n = wortfehler(z["transcription"], hyp)
        ergebnisse.append({**{k: z.get(k, "") for k in ("file_name", "transcription", "einheit", "echo", "person")},
                           "erkannt": hyp, "fehler": f, "woerter": n,
                           # „Gang Licht“ = „Ganglicht“: Zusammenschreibung zählt nicht als Fehler (das Add-on vereinheitlicht sie)
                           "richtig": satzform(hyp) == satzform(z["transcription"])})
        if i % 25 == 0:
            print(f"   {i}/{len(test)} …", flush=True)
    dauer = time.time() - start
    del m
    import gc
    gc.collect()   # Grafikspeicher vor dem Training freigeben
    return kennzahlen(modell, ergebnisse, dauer)


def kennzahlen(name: str, ergebnisse: list[dict], dauer: float) -> dict:
    def block(liste):
        f = sum(e["fehler"] for e in liste)
        n = sum(e["woerter"] for e in liste)
        return {"anzahl": len(liste), "wer": round(100 * f / max(1, n), 1),
                "richtig": round(100 * sum(e["richtig"] for e in liste) / max(1, len(liste)), 1)}
    gruppen = {}
    for feld in ("einheit", "echo", "person"):
        je = defaultdict(list)
        for e in ergebnisse:
            je[e.get(feld) or "–"].append(e)
        gruppen[feld] = {k: block(v) for k, v in je.items()}
    return {"modell": name, **block(ergebnisse), "sek_pro_satz": round(dauer / max(1, len(ergebnisse)), 2),
            "gruppen": gruppen, "einzeln": ergebnisse}


# ---------------------------------------------------------------------------------------- Training


def trainieren(args, train: list[dict], valid: list[dict], ausgabe: Path) -> Path:
    import numpy as np
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import (Seq2SeqTrainer, Seq2SeqTrainingArguments, WhisperForConditionalGeneration,
                              WhisperProcessor, WhisperTokenizerFast)

    basis = args.basis
    cuda = torch.cuda.is_available()
    processor = WhisperProcessor.from_pretrained(basis, language="german", task="transcribe")
    model = WhisperForConditionalGeneration.from_pretrained(basis)
    model.generation_config.language = "german"
    model.generation_config.task = "transcribe"
    model.generation_config.forced_decoder_ids = None
    model.config.forced_decoder_ids = None
    # leichte SpecAugment-Maskierung: robuster gegen Raumklang und Störgeräusche
    model.config.apply_spec_augment = True
    model.config.mask_time_prob = 0.05
    model.config.mask_feature_prob = 0.02
    model.config.use_cache = False          # nötig für Gradient Checkpointing (spart viel Grafikspeicher)
    lora = LoraConfig(r=args.lora_r, lora_alpha=2 * args.lora_r, lora_dropout=0.05, bias="none",
                      target_modules=["q_proj", "k_proj", "v_proj", "out_proj", "fc1", "fc2"])
    model = get_peft_model(model, lora)
    model.print_trainable_parameters()

    allgemein = allgemeine_aufnahmen(args.allgemein) if args.allgemein else []
    args.allgemein_genutzt = len(allgemein)
    if allgemein:
        print(f"   + {len(allgemein)} allgemeine deutsche Aufnahmen gegen Vergessen")

    class Daten(torch.utils.data.Dataset):
        def __init__(self, zeilen, extra=(), augment=False):
            self.zeilen, self.extra, self.augment = list(zeilen), list(extra), augment
            self.rnd = random.Random(7)

        def __len__(self):
            return len(self.zeilen) + len(self.extra)

        def __getitem__(self, i):
            if i < len(self.zeilen):
                z = self.zeilen[i]
                x, text = audio_laden(z["pfad"]), z["transcription"]
            else:
                x, text = self.extra[i - len(self.zeilen)]
            if self.augment:
                x = x * (10 ** (self.rnd.uniform(-6, 6) / 20))             # lauter / leiser
                if self.rnd.random() < 0.3:                                 # leises Rauschen (Raum, Lüfter)
                    rms = float(np.sqrt(np.mean(x ** 2)) + 1e-6)
                    snr = self.rnd.uniform(20, 35)
                    x = x + np.random.default_rng(self.rnd.randrange(1 << 30)).normal(
                        0, rms / (10 ** (snr / 20)), len(x)).astype("float32")
                x = np.clip(x, -1, 1)
            merkmale = processor.feature_extractor(x, sampling_rate=SR).input_features[0]
            labels = processor.tokenizer(text).input_ids
            return {"input_features": merkmale, "labels": labels}

    def sammeln(stapel):
        merkmale = processor.feature_extractor.pad([{"input_features": s["input_features"]} for s in stapel],
                                                   return_tensors="pt")
        labels = processor.tokenizer.pad([{"input_ids": s["labels"]} for s in stapel], return_tensors="pt")
        lab = labels["input_ids"].masked_fill(labels.attention_mask.ne(1), -100)
        if (lab[:, 0] == model.config.decoder_start_token_id).all().cpu().item():
            lab = lab[:, 1:]
        return {"input_features": merkmale["input_features"], "labels": lab}

    zwischen = ausgabe / "zwischenstand"
    targs = Seq2SeqTrainingArguments(
        output_dir=str(zwischen), per_device_train_batch_size=args.batch, per_device_eval_batch_size=args.batch,
        gradient_accumulation_steps=max(1, 16 // args.batch), learning_rate=args.lernrate, warmup_ratio=0.1,
        num_train_epochs=args.epochen, fp16=cuda, logging_steps=10, save_strategy="no",
        eval_strategy="epoch" if valid else "no", predict_with_generate=False, remove_unused_columns=False,
        label_names=["labels"], dataloader_num_workers=0, report_to=[], seed=1,
        gradient_checkpointing=cuda, gradient_checkpointing_kwargs={"use_reentrant": False})
    trainer = Seq2SeqTrainer(model=model, args=targs, data_collator=sammeln,
                             train_dataset=Daten(train, allgemein, augment=True),
                             eval_dataset=Daten(valid) if valid else None)
    trainer.train()

    print("   LoRA einrechnen und speichern …")
    model = model.merge_and_unload()
    hf = ausgabe / "hf_modell"
    model.save_pretrained(str(hf))
    processor.save_pretrained(str(hf))
    WhisperTokenizerFast.from_pretrained(basis, language="german", task="transcribe").save_pretrained(str(hf))
    return hf


def allgemeine_aufnahmen(anzahl: int) -> list:
    """Allgemeines Deutsch (Google FLEURS, Teil „dev“, ca. 300–400 MB, einmalig) – damit das Modell beim Lernen
    deiner Befehle nichts verlernt. Lädt die Dateien direkt (ohne Lade-Skript, ohne librosa)."""
    try:
        import csv
        import io
        import tarfile
        import soundfile as sf
        from huggingface_hub import hf_hub_download
        print("   Lade allgemeine deutsche Aufnahmen (FLEURS, einmalig) …")
        tsv = hf_hub_download("google/fleurs", "data/de_de/dev.tsv", repo_type="dataset")
        texte = {}
        with open(tsv, encoding="utf-8") as f:
            for zeile in csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
                if len(zeile) >= 3 and zeile[1].endswith(".wav"):
                    texte[zeile[1]] = zeile[2]   # raw_transcription: mit Groß/klein und Satzzeichen
        archiv = hf_hub_download("google/fleurs", "data/de_de/audio/dev.tar.gz", repo_type="dataset")
        aus, gesehen = [], set()
        with tarfile.open(archiv, "r|gz") as tar:
            for m in tar:
                name = Path(m.name).name
                if not m.isfile() or name not in texte or name in gesehen:
                    continue
                gesehen.add(name)
                x, sr = sf.read(io.BytesIO(tar.extractfile(m).read()), dtype="float32", always_2d=True)
                if sr != SR:
                    continue
                aus.append((x.mean(axis=1), texte[name]))
                if len(aus) >= anzahl:
                    break
        print(f"   {len(aus)} allgemeine Aufnahmen dazugenommen")
        return aus
    except Exception as err:   # noqa: BLE001
        print(f"   Hinweis: allgemeine Aufnahmen nicht verfügbar ({str(err)[:160]}) – trainiere ohne.")
        return []


def umwandeln(hf: Path, ziel: Path) -> None:
    from ctranslate2.converters import TransformersConverter

    class Umwandler(TransformersConverter):
        # neuere CTranslate2-Versionen übergeben „dtype“, transformers 4.46 kennt nur „torch_dtype“
        def load_model(self, model_class, model_name_or_path, **kwargs):
            if "dtype" in kwargs:
                kwargs["torch_dtype"] = kwargs.pop("dtype")
            return model_class.from_pretrained(model_name_or_path, **kwargs)

    Umwandler(str(hf), copy_files=["tokenizer.json", "preprocessor_config.json"]).convert(
        str(ziel), quantization="int8", force=True)


# ---------------------------------------------------------------------------------------- Bericht


def bericht(pfad: Path, args, train, valid, test, messungen: list[dict], modell_ordner: Path | None) -> None:
    daten = [uebersicht("Training", train)]
    if getattr(args, "begrenzt_weg", 0):
        daten.append(f"   begrenzt: höchstens {args.pro_satz} Aufnahmen pro Satz – {args.begrenzt_weg} Aufnahmen häufiger "
                     "Sätze weggelassen (schwere Alltagsfälle bleiben alle)")
    genutzt = getattr(args, "allgemein_genutzt", None)
    if genutzt:
        daten.append(f"   + {genutzt} allgemeine deutsche Aufnahmen (Google FLEURS) gegen Verlernen")
    elif genutzt == 0 and args.allgemein:
        daten.append("   allgemeine deutsche Aufnahmen (FLEURS): nicht verfügbar – ohne trainiert")
    z = [f"# STT-Training {datetime.now():%d.%m.%Y %H:%M}", "",
         f"Basis: {args.basis} · Epochen {args.epochen} · LoRA r={args.lora_r} · Lernrate {args.lernrate}", "",
         "Vergleich: Groß/klein, Satzzeichen, Zusammenschreibung, Zahlwörter („zwei“ = „2“) und alte/neue "
         "Rechtschreibung („Rolladen“ = „Rollladen“) zählen nicht als Fehler.", "",
         "## Daten", "", "```", *daten, uebersicht("Validierung", valid),
         uebersicht("Test (Alltag)", test), "```", "", "## Ergebnis auf der Testmenge", "",
         "| Modell | Sätze richtig | Wortfehler (WER) | Sekunden pro Satz |", "|---|---|---|---|"]
    for m in messungen:
        z.append(f"| {m['modell']} | {m['richtig']} % | {m['wer']} % | {m['sek_pro_satz']} |")
    neu = next((m for m in messungen if m.get("neu")), None)
    if neu and len(messungen) >= 2:
        z.append("")
        for m in messungen:
            if m is neu:
                continue
            diff = round(neu["richtig"] - m["richtig"], 1)
            z.append(f"**Neues Modell gegenüber {m['modell']}: {'+' if diff >= 0 else ''}{diff} Prozentpunkte richtige Sätze.**  ")
        bisher = next((m for m in messungen if m.get("bisher")), None)
        if bisher:
            diff = neu["richtig"] - bisher["richtig"]
            z += ["", "Empfehlung: " + (
                "**neues Modell installieren** – es erkennt mehr Sätze richtig als das bisherige." if diff >= 1 else
                "**bisheriges Modell behalten** – das neue ist schlechter." if diff <= -1 else
                "beide etwa gleich gut – Installieren lohnt kaum; bei den Gruppen unten nachsehen, wo sie sich unterscheiden.")]
        spalten = " | ".join(m["modell"] for m in messungen)
        for feld, titel in (("einheit", "Gerät / Name / Befehlsgruppe"), ("echo", "Echo"), ("person", "Person")):
            z += ["", f"### Nach {titel}", "", f"| {titel} | Anzahl | {spalten} |", "|---|---|" + "---|" * len(messungen)]
            for k, v in sorted(neu["gruppen"][feld].items(), key=lambda x: -x[1]["anzahl"]):
                werte = []
                for m in messungen:
                    g = m["gruppen"][feld].get(k)
                    werte.append(f"{g['richtig']} %" if g else "–")
                z.append(f"| {k} | {v['anzahl']} | " + " | ".join(werte) + " |")
    if neu:
        # Beschriftung verdächtig: das neue Modell erkennt einen Trainingssatz, der beschriftete Text ist aber keiner –
        # oder alle Modelle hören übereinstimmend etwas anderes als beschriftet
        trainingssaetze = {satzform(t["transcription"]) for t in train if t.get("transcription")}
        andere = [{e["file_name"]: satzform(e["erkannt"]) for e in m["einzeln"]} for m in messungen if m is not neu]
        bisher_m = next((m for m in messungen if m.get("bisher")), None)
        bisher_text = {e["file_name"]: e["erkannt"] for e in bisher_m["einzeln"]} if bisher_m else {}
        falsch = [e for e in neu["einzeln"] if not e["richtig"]]
        verdacht = 0
        zeilen = []
        for e in falsch[:50]:
            hinweis = ""
            if e["transcription"] and e["erkannt"]:
                erkannt = satzform(e["erkannt"])
                if (erkannt in trainingssaetze and satzform(e["transcription"]) not in trainingssaetze) or \
                        (andere and all(a.get(e["file_name"]) == erkannt for a in andere)):
                    hinweis, verdacht = "Beschriftung prüfen?", verdacht + 1
            zelle = [e["transcription"] or "(nichts – kein Befehl)", e["erkannt"] or "(nichts)"]
            if bisher_m:
                zelle.append(bisher_text.get(e["file_name"]) or "(nichts)")
            zeilen.append("| " + " | ".join(zelle + [hinweis]) + " |")
        if zeilen:
            z += ["", "### Noch falsch erkannt (neues Modell)", ""]
            if verdacht:
                z += [("1 davon sieht" if verdacht == 1 else f"{verdacht} davon sehen") + " nach einem Tippfehler oder falscher Beschriftung aus („Beschriftung prüfen?“) – "
                      "im Add-on unter „Befehle“ nachsehen und korrigieren, sonst lernt das nächste Modell sie falsch.", ""]
            z += ["| gesagt | erkannt (neu) |" + (" bisheriges Modell |" if bisher_m else "") + " Hinweis |",
                  "|---|---|" + ("---|" if bisher_m else "") + "---|", *zeilen]
            if len(falsch) > 50:
                z.append(f"| … und {len(falsch) - 50} weitere | | " + ("| " if bisher_m else "") + "|")
    if modell_ordner:
        z += ["", "## Modell", "", f"Ordner: `{modell_ordner}` (faster-whisper, int8)",
              "Wie es ins Whisper-Add-on kommt, steht in der LIESMICH.txt."]
    pfad.write_text("\n".join(z), encoding="utf-8")


# ---------------------------------------------------------------------------------------- Start


def main() -> None:
    ap = argparse.ArgumentParser(description="Whisper mit den Aufnahmen aus STT-Korrektur nachtrainieren")
    ap.add_argument("--daten", help="Ordner mit metadata.csv und den Aufnahmen (Google Drive für Desktop oder entpacktes ZIP)")
    ap.add_argument("--ausgabe", default="ergebnisse", help="Ordner für Modell und Bericht")
    ap.add_argument("--basis", default="openai/whisper-small", help="Ausgangsmodell (Hugging Face)")
    ap.add_argument("--vergleich", default="small", help="Original-Modelle zum Vergleich, z. B. small,medium")
    ap.add_argument("--epochen", type=int, default=5)
    ap.add_argument("--batch", type=int, default=4, help="wird bei Speicherfehlern automatisch halbiert")
    ap.add_argument("--lernrate", type=float, default=5e-4)
    ap.add_argument("--lora-r", type=int, default=32)
    ap.add_argument("--allgemein", type=int, default=200, help="allgemeine deutsche Aufnahmen beimischen (0 = aus)")
    ap.add_argument("--pro-satz", type=int, default=8,
                    help="höchstens so viele Trainingsaufnahmen pro Satz (0 = alle) – verhindert, dass häufige Befehle dominieren")
    ap.add_argument("--bisher", default="auto",
                    help="bisheriges eigenes Modell zum Vergleich: Ordner, „auto“ (neuestes in ergebnisse) oder „aus“")
    ap.add_argument("--nur-pruefen", action="store_true", help="nur Daten prüfen und Aufteilung zeigen")
    ap.add_argument("--ohne-vergleich", action="store_true", help="Original-Modelle nicht messen (schneller)")
    ap.add_argument("--fortsetzen", help="Ergebnis-Ordner eines Laufs, dessen Training schon fertig ist "
                                         "(z. B. ergebnisse\\20261211-2149) – nur noch umwandeln und messen")
    args = ap.parse_args()

    if not args.daten:
        args.daten = input("Ordner mit metadata.csv (z. B. G:\\Meine Ablage\\STT-Korrektur): ").strip().strip('"')
    ordner = Path(args.daten)
    print(f"\n1) Daten prüfen: {ordner}")
    zeilen, fehlen = daten_laden(ordner)
    print(f"   {len(zeilen)} Aufnahmen gefunden" + (f", {fehlen} in metadata.csv ohne Datei (noch nicht synchronisiert?)" if fehlen else ""))
    train, valid, test = aufteilen(zeilen)
    train, args.begrenzt_weg = begrenzen(train, args.pro_satz)
    print("\n2) Aufteilung\n" + "\n".join("   " + uebersicht(n, l).replace("\n", "\n   ")
                                         for n, l in (("Training", train), ("Validierung", valid), ("Test", test))))
    if args.begrenzt_weg:
        print(f"   begrenzt: höchstens {args.pro_satz} Aufnahmen pro Satz – {args.begrenzt_weg} Aufnahmen häufiger Sätze "
              "weggelassen (ändern mit --pro-satz, 0 = alle)")
    bisher = None
    if args.bisher.lower() not in ("aus", "0", "nein"):
        if args.bisher.lower() == "auto":
            bisher = bisheriges_modell(Path(args.ausgabe), Path(args.fortsetzen) if args.fortsetzen else None)
        elif (Path(args.bisher) / "model.bin").is_file():
            bisher = Path(args.bisher)
        else:
            print(f"   Hinweis: in {args.bisher} liegt kein Modell (model.bin) – ohne bisheriges Modell")
    if bisher:
        print(f"   Bisheriges eigenes Modell zum Vergleich: {bisher}")
    elif args.bisher.lower() == "auto":
        print("   Kein bisheriges eigenes Modell gefunden (im Ordner ergebnisse) – angeben mit --bisher <Ordner>")
    if len(train) < 100:
        sys.exit("\nZu wenig Trainingsaufnahmen (mindestens 100, besser 500+). Erst weitere Runden aufnehmen.")
    if len(test) < 30:
        print("\n   Hinweis: weniger als 30 Testbefehle – der Vergleich ist wenig aussagekräftig. "
              "Im Add-on unter „Befehle“ mehr Alltagsbefehle bestätigen.")
    if args.nur_pruefen:
        return

    try:
        import torch
        geraet = "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        geraet = "cpu"
    print(f"\n   Rechnet auf: {geraet.upper()}" + ("" if geraet == "cuda" else "  (ohne Grafikkarte dauert das Training sehr lange)"))
    cuda_dlls()
    if args.fortsetzen:
        ausgabe = Path(args.fortsetzen)
        if not (ausgabe / "hf_modell" / "config.json").exists():
            sys.exit(f"In {ausgabe} liegt kein fertig trainiertes Modell (hf_modell).")
        print(f"\n   Setze fort mit dem trainierten Modell aus {ausgabe}")
    else:
        ausgabe = Path(args.ausgabe) / datetime.now().strftime("%Y%m%d-%H%M")
    ausgabe.mkdir(parents=True, exist_ok=True)

    messungen = []
    if test and not args.ohne_vergleich:
        for name in [v.strip() for v in args.vergleich.split(",") if v.strip()]:
            print(f"\n3) Vorher messen: Original {name} auf {len(test)} Testbefehlen")
            messungen.append(auswerten(name, test, geraet))
            print(f"   → {messungen[-1]['richtig']} % Sätze richtig, WER {messungen[-1]['wer']} %")
    if test and bisher:
        print(f"\n3) Vorher messen: bisheriges eigenes Modell ({bisher.parent.name}) auf {len(test)} Testbefehlen")
        m = auswerten(str(bisher), test, geraet)
        m["modell"], m["bisher"] = f"bisher ({bisher.parent.name})", True
        messungen.append(m)
        print(f"   → {m['richtig']} % Sätze richtig, WER {m['wer']} %")

    print(f"\n4) Trainieren: {args.basis}, {args.epochen} Epochen" + (" – übersprungen, schon fertig" if args.fortsetzen else ""))
    import gc
    hf = ausgabe / "hf_modell"
    while not args.fortsetzen:
        gc.collect()
        try:
            import torch
            torch.cuda.empty_cache()
        except Exception:   # noqa: BLE001
            pass
        try:
            hf = trainieren(args, train, valid, ausgabe)
            break
        except Exception as err:   # noqa: BLE001
            if "out of memory" not in str(err).lower() or args.batch <= 1:
                raise
            args.batch //= 2
            print(f"\n   Grafikspeicher reicht nicht – neuer Versuch mit Batch {args.batch} "
                  "(dauert etwas länger, Ergebnis gleich gut). Tipp: Browser/Spiele schließen.")
    ziel = ausgabe / ("stt-" + Path(args.basis).name.replace("whisper-", "") + "-eigen-int8")
    print(f"\n5) Umwandeln für faster-whisper → {ziel}")
    umwandeln(hf, ziel)
    with zipfile.ZipFile(str(ziel) + ".zip", "w", zipfile.ZIP_DEFLATED) as z:
        for datei in ziel.iterdir():
            z.write(datei, f"{ziel.name}/{datei.name}")

    if test:
        print(f"\n6) Nachher messen: eigenes Modell auf {len(test)} Testbefehlen")
        eigen = auswerten(str(ziel), test, geraet)
        eigen["modell"], eigen["neu"] = "neues Modell", True
        messungen.append(eigen)
        print(f"   → {eigen['richtig']} % Sätze richtig, WER {eigen['wer']} %")
        for m in messungen:
            if m.get("bisher"):
                d = round(eigen["richtig"] - m["richtig"], 1)
                print(f"   gegenüber bisherigem Modell: {'+' if d >= 0 else ''}{d} Prozentpunkte")
    bericht(ausgabe / "bericht.md", args, train, valid, test, messungen, ziel)
    (ausgabe / "messungen.json").write_text(json.dumps([{k: v for k, v in m.items() if k != "einzeln"} for m in messungen],
                                                       ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nFertig. Bericht: {ausgabe / 'bericht.md'}\nModell:  {ziel}  (+ .zip)")


if __name__ == "__main__":
    main()
