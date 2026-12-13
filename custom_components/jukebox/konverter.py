"""Konverterer musikfiler, der ikke er MP3 (FLAC, M4A, WMA, WAV …), til MP3 og sletter originalen.

Originalen slettes kun, når den nye MP3 findes, kan læses og er lige så lang som originalen.
Bruger ffmpeg, som følger med Home Assistant. Kører i baggrunden, én fil ad gangen.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time

from . import scanner

_LOGGER = logging.getLogger(__name__)


def ffmpeg_sti() -> str | None:
    return shutil.which("ffmpeg") or next((p for p in ("/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg") if os.path.isfile(p)), None)


def ikke_mp3(filer: dict[str, str]) -> dict[str, str]:
    return {nid: sti for nid, sti in filer.items() if os.path.splitext(sti)[1].lower() != ".mp3"}


def oversigt(filer: dict[str, str]) -> dict:
    """Hvor mange filer er ikke MP3, fordelt på format."""
    pr: dict[str, int] = {}
    stoerrelse = 0
    for sti in ikke_mp3(filer).values():
        ext = os.path.splitext(sti)[1].lower().lstrip(".").upper()
        pr[ext] = pr.get(ext, 0) + 1
        try:
            stoerrelse += os.path.getsize(sti)
        except OSError:
            pass
    return {"antal": sum(pr.values()), "format": pr, "str": stoerrelse, "ffmpeg": bool(ffmpeg_sti())}


def kan_skrive(mappe: str) -> bool:
    """Prøv at lave (og slette) en lille fil i musikmappen."""
    test = os.path.join(mappe, ".jukebox-skrivetest")
    try:
        with open(test, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(test)
        return True
    except OSError:
        return False


def _laengde(sti: str) -> float | None:
    t = scanner.laes_tags(sti)
    return float(t["s"]) if t.get("s") else None


def _ny_sti(sti: str) -> str:
    base = os.path.splitext(sti)[0]
    ny = base + ".mp3"
    n = 2
    while os.path.exists(ny):
        ny = f"{base} ({n}).mp3"
        n += 1
    return ny


def konverter_fil(ffmpeg: str, sti: str, slet: bool) -> str:
    """Konverter én fil. Returnerer stien til den nye MP3. Rejser RuntimeError med en dansk forklaring."""
    if not os.path.isfile(sti):
        raise RuntimeError("Filen findes ikke længere")
    ny = _ny_sti(sti)
    tmp = ny[:-4] + ".jukebox-tmp.mp3"
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", sti,
           "-map", "0:a:0", "-map", "0:v:0?", "-map_metadata", "0",
           "-c:a", "libmp3lame", "-q:a", "0",              # VBR V0 – højeste VBR-kvalitet
           "-c:v", "mjpeg", "-disposition:v", "attached_pic",  # coverbilledet følger med
           "-id3v2_version", "3", "-write_id3v1", "1", tmp]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900, check=False)
    except subprocess.TimeoutExpired as err:
        _fjern(tmp)
        raise RuntimeError("ffmpeg brugte for lang tid") from err
    if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1000:
        # Nogle billeder kan ikke laves om – prøv igen uden cover
        cmd2 = [c for c in cmd]
        i = cmd2.index("-map", cmd2.index("0:a:0"))
        del cmd2[i:i + 2]
        for k in ("-c:v", "-disposition:v"):
            j = cmd2.index(k)
            del cmd2[j:j + 2]
        if "Permission denied" in (r.stderr or ""):
            _fjern(tmp)
            raise PermissionError(sti)
        r = subprocess.run(cmd2, capture_output=True, text=True, timeout=900, check=False)
        if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1000:
            _fjern(tmp)
            besked = (r.stderr or "").strip().splitlines()[-1:] or ["ukendt fejl"]
            if "DRM" in (r.stderr or "") or "protected" in (r.stderr or "").lower():
                besked = ["filen er kopibeskyttet (DRM)"]
            elif "Invalid data" in (r.stderr or ""):
                besked = ["filen er ødelagt eller ikke en lydfil"]
            raise RuntimeError("Kunne ikke konvertere: " + besked[0][:200])
    gl, nl = _laengde(sti), _laengde(tmp)
    if gl and (not nl or abs(gl - nl) > max(3.0, gl * 0.02)):
        _fjern(tmp)
        raise RuntimeError(f"Den nye fil har forkert længde ({nl or 0:.0f} s i stedet for {gl:.0f} s) – originalen er bevaret")
    os.replace(tmp, ny)
    try:
        st = os.stat(sti)
        os.utime(ny, (st.st_atime, st.st_mtime))  # behold datoen, så "Nyligt tilføjet" ikke forstyrres
    except OSError:
        pass
    if slet:
        os.remove(sti)
    return ny


def _fjern(sti: str) -> None:
    try:
        os.remove(sti)
    except OSError:
        pass


class Konvertering:
    """Holder styr på et konverteringsjob, der kører i baggrunden."""

    def __init__(self) -> None:
        self.status = {"koerer": False, "faerdig": 0, "ialt": 0, "ok": 0, "fejl": [], "aktuel": "", "start": 0, "slut": 0,
                       "skriveFejl": False, "flyt": {}, "job": 0}
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def koer(self, filer: dict[str, str], rod: str, slet: bool, ved_fil) -> None:
        """filer: {nid: sti}. ved_fil(gammel_nid, ny_sti) kaldes efter hver vellykket fil."""
        ffmpeg = ffmpeg_sti()
        self._stop = False
        self.status.update(koerer=True, faerdig=0, ialt=len(filer), ok=0, fejl=[], aktuel="", start=int(time.time() * 1000), slut=0,
                           skriveFejl=False, flyt={}, job=self.status.get("job", 0) + 1)
        nej = 0
        _LOGGER.warning("Jukebox: konverterer %s filer til MP3 (slet originaler: %s)", len(filer), slet)
        try:
            if not ffmpeg:
                self.status["fejl"].append({"fil": "", "fejl": "ffmpeg findes ikke i Home Assistant"})
                return
            for i, (nid, sti) in enumerate(filer.items()):
                if self._stop:
                    break
                rel = os.path.relpath(sti, rod)
                self.status["aktuel"] = rel
                try:
                    ny = konverter_fil(ffmpeg, sti, slet)
                    self.status["ok"] += 1
                    ny_nid = ved_fil(nid, ny)
                    if ny_nid:
                        self.status["flyt"][nid] = ny_nid
                except PermissionError:
                    nej += 1
                    self.status["fejl"].append({"fil": rel, "fejl": "Ingen adgang til at skrive på NAS'en"})
                    if nej >= 3 and not self.status["ok"]:
                        # Home Assistant må ikke skrive på NAS'en – ingen grund til at prøve resten
                        self.status["skriveFejl"] = True
                        _LOGGER.warning("Jukebox: Home Assistant har ikke lov til at skrive i musikmappen på NAS'en – konvertering stoppet")
                        break
                except Exception as err:  # noqa: BLE001 – én dårlig fil må ikke stoppe resten
                    _LOGGER.warning("Jukebox: kunne ikke konvertere %s: %s", rel, err)
                    self.status["fejl"].append({"fil": rel, "fejl": str(err)[:240]})
                self.status["faerdig"] = i + 1
                if len(self.status["fejl"]) > 500:
                    self.status["fejl"] = self.status["fejl"][-500:]
        finally:
            self.status.update(koerer=False, aktuel="", slut=int(time.time() * 1000))
            _LOGGER.warning("Jukebox: konvertering færdig – %s konverteret, %s fejlede", self.status["ok"], len(self.status["fejl"]))
