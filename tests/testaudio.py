"""Künstliches, sprachähnliches Testsignal (keine echte Aufnahme): Silben aus moduliertem Rauschen."""
import numpy as np
rng = np.random.default_rng(1)
_rate = 16000
def _silbe(dauer, pegel):
    n = int(_rate * dauer)
    t = np.arange(n) / _rate
    huelle = np.sin(np.pi * t / dauer) ** 0.6
    ton = np.sin(2 * np.pi * 180 * t) + 0.5 * np.sin(2 * np.pi * 360 * t) + 0.3 * rng.normal(0, 1, n)
    return huelle * ton * pegel
def _stille(dauer, db=-62):
    return rng.normal(0, 1, int(_rate * dauer)) * 32768 * 10 ** (db / 20)
teile = [_stille(0.3)]
for d in (0.22, 0.18, 0.25, 0.2, 0.3):
    teile += [_silbe(d, 6000), _stille(0.06)]
teile.append(_stille(0.4))
sprache = np.clip(np.concatenate(teile), -32768, 32767).astype(np.int16)
