"""Jukebox: musik fra NAS'en – afspil på telefon, PC, Chromecast og højttalere.

Musikmappen læses via Home Assistants netværkslager (fx /media/film/Musik). Mapperne vises
som de ligger på NAS'en. Covers tages fra mapperne, fra selve musikfilerne eller hentes fra
MusicBrainz/Cover Art Archive. Playlister gemmes pr. bruger og kan deles med de andre.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import timedelta
from pathlib import Path

from aiohttp import web

from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from . import coverart, hoejttaler as cast_mod, konverter, opdatering as opd_mod, scanner
from .const import APP_URL, DOMAIN, PANEL_URL_PATH, SCAN_HVER_TIME, STI_FORSLAG, STORAGE_DIR, UDELUK_STANDARD, VERSION

_LOGGER = logging.getLogger(__name__)
WWW = Path(__file__).parent / "www"
NID_RE = re.compile(r"^[0-9a-f]{16}$")
_COVER_RE = re.compile(r"^[0-9a-f]{20}$")
_PID_RE = re.compile(r"^p[0-9a-f]{11}$")
NET_IGEN_DAGE = 30


def _laes_json(f: Path, standard):
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else standard
    except (OSError, ValueError):
        _LOGGER.warning("Jukebox: kunne ikke læse %s", f)
        return standard


def _skriv_json(f: Path, data) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)


def _lav_cover(data: bytes) -> bytes | None:
    """Gør billedet passende stort (600 px) til appen. Uden Pillow bruges billedet som det er."""
    try:
        from PIL import Image  # noqa: PLC0415

        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            im.thumbnail((600, 600))
            ud = io.BytesIO()
            im.save(ud, "JPEG", quality=84)
            return ud.getvalue()
    except ImportError:
        return data if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" else None
    except Exception:  # noqa: BLE001 – ødelagt billede
        return None


class Jukebox:
    """Holder styr på mapper, numre, tags, covers og playlister."""

    def __init__(self, hass: HomeAssistant, root: str) -> None:
        self.hass = hass
        self.root = Path(root)
        self.covers_dir = self.root / "covers"
        self._laas = threading.Lock()
        self._koerer = asyncio.Lock()
        self.indst: dict = {}
        self.mapper: dict[str, dict] = {}
        self.numre: dict[str, dict] = {}
        self.filer: dict[str, str] = {}
        self.billeder: dict[str, str] = {}
        self.rod: str | None = None
        self.scannet = 0
        self.ver = 0
        self.tagcache: dict[str, list] = {}
        self.covers: dict[str, dict] = {}
        self.playlister: dict[str, dict] = {}
        self.status = {"scanner": False, "tags": False, "tagsFaerdig": 0, "tagsIalt": 0,
                       "covers": False, "coversFaerdig": 0, "coversIalt": 0, "fejl": ""}
        self._cache_bib: tuple[str, bytes] | None = None
        self.konv = konverter.Konvertering()

    # ---------------------------------------------------------------- opstart / indstillinger
    def load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.covers_dir.mkdir(exist_ok=True)
        self.indst = _laes_json(self.root / "indstillinger.json", {})
        if not self.indst.get("hemmelig"):
            self.indst["hemmelig"] = secrets.token_hex(16)
        if not self.indst.get("sti"):
            self.indst["sti"] = next((s for s in STI_FORSLAG if os.path.isdir(s)), STI_FORSLAG[0])
        self.indst.setdefault("udeluk", list(UDELUK_STANDARD))
        self.indst.setdefault("netcovers", True)
        _skriv_json(self.root / "indstillinger.json", self.indst)
        gemt = _laes_json(self.root / "oversigt.json", {})
        if isinstance(gemt, dict) and gemt.get("mapper"):
            self.mapper = gemt["mapper"]
            self.numre = gemt.get("numre") or {}
            self.filer = gemt.get("filer") or {}
            self.billeder = gemt.get("billeder") or {}
            self.rod = gemt.get("rod")
            self.scannet = gemt.get("scannet") or 0
        self.tagcache = _laes_json(self.root / "tags.json", {})
        self.covers = _laes_json(self.root / "covers.json", {})
        self.playlister = _laes_json(self.root / "playlister.json", {})

    def gem_indstillinger(self, nye: dict) -> None:
        with self._laas:
            if "sti" in nye:
                self.indst["sti"] = str(nye["sti"]).strip().rstrip("/") or self.indst["sti"]
            if "udeluk" in nye and isinstance(nye["udeluk"], list):
                self.indst["udeluk"] = [str(u).strip() for u in nye["udeluk"] if str(u).strip()]
            if "netcovers" in nye:
                self.indst["netcovers"] = bool(nye["netcovers"])
            _skriv_json(self.root / "indstillinger.json", self.indst)

    def mapper_i_sti(self) -> dict:
        """Til ⚙️: findes stien, og hvilke mapper ligger der (hjælp til at finde den rigtige)."""
        sti = self.indst.get("sti") or ""
        forslag = []
        for base in ("/media", "/share"):
            try:
                for e in os.scandir(base):
                    if e.is_dir() and not e.name.startswith("."):
                        forslag.append(e.path)
                        try:
                            forslag += [u.path for u in os.scandir(e.path) if u.is_dir() and not u.name.startswith((".", "@", "#"))][:30]
                        except OSError:
                            pass
            except OSError:
                pass
        return {"sti": sti, "findes": os.path.isdir(sti), "forslag": forslag[:80]}

    def _aendret(self) -> None:
        self.ver += 1
        self._cache_bib = None

    def _gem_oversigt(self) -> None:
        _skriv_json(self.root / "oversigt.json", {"mapper": self.mapper, "numre": self.numre, "filer": self.filer,
                                                  "billeder": self.billeder, "rod": self.rod, "scannet": self.scannet})

    # ---------------------------------------------------------------- scanning
    def _rel(self, nid: str) -> str:
        return os.path.relpath(self.filer[nid], self.indst["sti"]).replace(os.sep, "/")

    def _scan(self) -> None:
        res = scanner.scan(self.indst["sti"], self.indst["hemmelig"], self.indst.get("udeluk") or [])
        # Tags der allerede er læst (filen er ikke ændret) bruges med det samme
        for nid, n in res["numre"].items():
            rel = os.path.relpath(res["filer"][nid], self.indst["sti"]).replace(os.sep, "/")
            c = self.tagcache.get(rel)
            if c and c[0] == n["str"] and c[1] == n["tid"]:
                n.update(c[2])
        for m in res["mapper"].values():
            scanner.sorter_numre(m, res["numre"])
        with self._laas:
            self.mapper, self.numre, self.filer, self.billeder, self.rod = (res["mapper"], res["numre"], res["filer"],
                                                                         res["billeder"], res["rod"])
            self.scannet = int(time.time() * 1000)
            self._aendret()
            self._gem_oversigt()
        _LOGGER.info("Jukebox: fandt %s numre i %s mapper", len(self.numre), len(self.mapper))

    def _mangler_tags(self) -> list[str]:
        ud = []
        for nid, n in self.numre.items():
            c = self.tagcache.get(self._rel(nid))
            if not (c and c[0] == n["str"] and c[1] == n["tid"]):
                ud.append(nid)
        return ud

    def _laes_tags(self, nids: list[str]) -> None:
        """Læser tags fra filerne. Listen i appen opdateres hen ad vejen."""
        ialt = len(nids)
        self.status.update(tags=True, tagsFaerdig=0, tagsIalt=ialt)
        sidst_gemt = time.monotonic()
        try:
            for i, nid in enumerate(nids):
                n = self.numre.get(nid)
                sti = self.filer.get(nid)
                if not n or not sti:
                    continue
                t = scanner.laes_tags(sti)
                for k in ("a", "aa", "al", "n", "d", "aar", "g", "s"):
                    n.pop(k, None)
                if "t" not in t:
                    n["t"] = scanner.navn_fra_fil(n["f"])[0]
                n.update(t)
                self.tagcache[self._rel(nid)] = [n["str"], n["tid"], t]
                self.status["tagsFaerdig"] = i + 1
                if time.monotonic() - sidst_gemt > 20 or i + 1 == ialt:
                    with self._laas:
                        for m in self.mapper.values():
                            scanner.sorter_numre(m, self.numre)
                        self._aendret()
                        _skriv_json(self.root / "tags.json", self.tagcache)
                        self._gem_oversigt()
                    sidst_gemt = time.monotonic()
        finally:
            self.status["tags"] = False

    def _cover_fil(self, cid: str) -> Path:
        return self.covers_dir / f"{cid}.jpg"

    def _gem_cover(self, mid: str, data: bytes, kilde: str, noegle: str, ekstra: dict | None = None) -> bool:
        jpg = _lav_cover(data)
        if not jpg:
            return False
        cid = hashlib.sha1(f"{self.indst['hemmelig']}|{mid}|{noegle}".encode()).hexdigest()[:20]
        self._cover_fil(cid).write_bytes(jpg)
        gammel = (self.covers.get(mid) or {}).get("cid")
        if gammel and gammel != cid:
            try:
                self._cover_fil(gammel).unlink()
            except OSError:
                pass
        self.covers[mid] = {"cid": cid, "kilde": kilde, "noegle": noegle, "soegt": int(time.time() * 1000), **(ekstra or {})}
        return True

    def _lokale_covers(self) -> None:
        """Covers fra billeder i mapperne eller fra selve musikfilerne."""
        aendret = False
        for mid, m in list(self.mapper.items()):
            gl = self.covers.get(mid) or {}
            billede = self.billeder.get(mid)
            if billede:
                try:
                    noegle = f"mappe:{billede}:{int(os.path.getmtime(billede))}"
                except OSError:
                    continue
                if gl.get("noegle") == noegle and gl.get("cid") and self._cover_fil(gl["cid"]).exists():
                    continue
                try:
                    with open(billede, "rb") as f:
                        data = f.read(15_000_000)
                except OSError:
                    continue
                if self._gem_cover(mid, data, "mappe", noegle):
                    aendret = True
                    continue
            if not m["numre"]:
                continue
            if gl.get("kilde") == "net" and gl.get("cid") and self._cover_fil(gl["cid"]).exists():
                continue  # fundet på nettet tidligere – beholdes
            noegle = "fil:" + ",".join(f"{n}:{self.numre[n]['tid']}" for n in m["numre"][:3])
            if gl.get("noegle") == noegle and (not gl.get("cid") or self._cover_fil(gl["cid"]).exists()):
                continue
            fundet = False
            for nid in m["numre"][:3]:
                data = scanner.indlejret_billede(self.filer[nid])
                if data and self._gem_cover(mid, data, "fil", noegle):
                    fundet = aendret = True
                    break
            if not fundet:
                self.covers[mid] = {"cid": None, "kilde": "ingen", "noegle": noegle, "net": gl.get("net"), "aar": gl.get("aar")}
        if aendret:
            with self._laas:
                self._aendret()
        _skriv_json(self.root / "covers.json", self.covers)

    def _album_noegle(self, mid: str) -> tuple[str | None, str] | None:
        """Kunstner og album til søgning på nettet – fra tags, ellers fra mappenavnene."""
        m = self.mapper[mid]
        tal: dict[tuple, int] = {}
        for nid in m["numre"]:
            n = self.numre[nid]
            if n.get("al"):
                k = (n.get("aa") or n.get("a"), n["al"])
                tal[k] = tal.get(k, 0) + 1
        if tal:
            (kunstner, album), antal = max(tal.items(), key=lambda x: x[1])
            if antal >= max(1, len(m["numre"]) // 2):
                if kunstner and re.search(r"various|diverse|blandede", kunstner, re.I):
                    kunstner = None
                return kunstner, album
        navn = m["navn"]
        if " - " in navn:
            a, b = navn.split(" - ", 1)
            return a.strip(), re.sub(r"^\(?\d{4}\)?\s*-?\s*", "", b).strip()
        forael = self.mapper.get(m.get("forael") or "")
        if forael and forael.get("forael"):
            return forael["navn"], re.sub(r"^\(?\d{4}\)?\s*-?\s*", "", navn).strip()
        return None

    async def _net_covers(self) -> None:
        if not self.indst.get("netcovers", True):
            return
        nu = int(time.time() * 1000)
        mangler = []
        for mid, m in self.mapper.items():
            c = self.covers.get(mid) or {}
            if not m["numre"] or c.get("cid"):
                continue
            if c.get("net") and nu - (c.get("net") or 0) < NET_IGEN_DAGE * 86_400_000:
                continue
            mangler.append(mid)
        if not mangler:
            return
        session = async_get_clientsession(self.hass)
        self.status.update(covers=True, coversFaerdig=0, coversIalt=len(mangler))
        try:
            for i, mid in enumerate(mangler):
                self.status["coversFaerdig"] = i + 1
                if mid not in self.mapper:
                    continue
                noegle = self._album_noegle(mid)
                c = self.covers.setdefault(mid, {"cid": None, "kilde": "ingen"})
                c["net"] = int(time.time() * 1000)
                if not noegle:
                    continue
                try:
                    fund = await coverart.find_album(session, *noegle)
                    data = await coverart.hent_cover(session, fund["mbid"]) if fund else None
                except Exception as err:  # noqa: BLE001 – nettet må ikke stoppe resten
                    _LOGGER.debug("Jukebox: cover-søgning fejlede for %s: %s", noegle, err)
                    continue
                if fund and fund.get("aar"):
                    c["aar"] = fund["aar"]
                if data:
                    ok = await self.hass.async_add_executor_job(
                        self._gem_cover, mid, data, "net", "net:" + fund["mbid"], {"net": c["net"], "aar": fund.get("aar")})
                    if ok:
                        with self._laas:
                            self._aendret()
                if i % 20 == 19:
                    await self.hass.async_add_executor_job(_skriv_json, self.root / "covers.json", self.covers)
        finally:
            await self.hass.async_add_executor_job(_skriv_json, self.root / "covers.json", self.covers)
            self.status["covers"] = False

    async def opdater(self) -> None:
        """Scan NAS'en, læs tags og find covers. Kører kun én ad gangen."""
        if self._koerer.locked():
            return
        async with self._koerer:
            self.status.update(scanner=True, fejl="")
            try:
                await self.hass.async_add_executor_job(self._scan)
            except FileNotFoundError as err:
                self.status["fejl"] = str(err)
                _LOGGER.warning("Jukebox: %s", err)
                return
            except Exception as err:  # noqa: BLE001 – vis fejlen i appen i stedet for at gå ned
                self.status["fejl"] = f"Scanning fejlede: {err}"
                _LOGGER.exception("Jukebox: scanning fejlede")
                return
            finally:
                self.status["scanner"] = False
            mangler = await self.hass.async_add_executor_job(self._mangler_tags)
            if mangler:
                await self.hass.async_add_executor_job(self._laes_tags, mangler)
            self.status.update(covers=True, coversFaerdig=0, coversIalt=0)
            try:
                await self.hass.async_add_executor_job(self._lokale_covers)
            finally:
                self.status["covers"] = False
            await self._net_covers()
            # Ryd op i tags for filer, der ikke findes mere
            await self.hass.async_add_executor_job(self._ryd_tagcache)

    def _ryd_tagcache(self) -> None:
        aktive = {self._rel(n) for n in self.numre if n in self.filer}
        if len(self.tagcache) > len(aktive):
            self.tagcache = {k: v for k, v in self.tagcache.items() if k in aktive}
            _skriv_json(self.root / "tags.json", self.tagcache)

    # ---------------------------------------------------------------- til appen
    def etag(self) -> str:
        return f"{self.scannet}-{self.ver}"

    def bibliotek(self) -> bytes:
        tag = self.etag()
        if self._cache_bib and self._cache_bib[0] == tag:
            return self._cache_bib[1]
        egen = {mid: (self.covers.get(mid) or {}).get("cid") for mid in self.mapper}
        foerste: dict[str, str | None] = {}

        def find(mid: str, dybde: int = 0) -> str | None:
            if mid in foerste:
                return foerste[mid]
            c = egen.get(mid)
            if not c and dybde < 6:
                for u in self.mapper[mid]["under"]:
                    c = find(u, dybde + 1)
                    if c:
                        break
            foerste[mid] = c
            return c

        mapper = []
        for mid, m in self.mapper.items():
            d = {"id": mid, "navn": m["navn"], "f": m["forael"], "u": m["under"], "n": m["numre"], "t": m["tilfoejet"]}
            if egen.get(mid):
                d["c"] = egen[mid]
            else:
                # Mapper uden eget billede (fx en kunstner med flere album): op til 4 billeder fra undermapperne
                cc = []
                for u in m["under"]:
                    c = find(u)
                    if c and c not in cc:
                        cc.append(c)
                    if len(cc) == 4:
                        break
                if cc:
                    d["cc"] = cc
            aar = (self.covers.get(mid) or {}).get("aar")
            if aar:
                d["aar"] = aar
            mapper.append(d)
        numre = []
        for n in self.numre.values():
            numre.append({k: n[k] for k in ("id", "t", "a", "aa", "al", "n", "d", "aar", "g", "s", "m", "f") if n.get(k) is not None})
        data = json.dumps({"etag": tag, "rod": self.rod, "mapper": mapper, "numre": numre, "scannet": self.scannet},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._cache_bib = (tag, data)
        return data

    # ---------------------------------------------------------------- konverter til MP3
    def konverter_oversigt(self) -> dict:
        return dict(konverter.oversigt(self.filer), status=self.konv.status, kanSkrive=konverter.kan_skrive(self.indst["sti"]))

    def _konverter(self, slet: bool, ids: list[str] | None = None) -> dict[str, str]:
        rod = self.indst["sti"]
        filer = konverter.ikke_mp3(self.filer)
        if ids is not None:
            filer = {n: filer[n] for n in ids if n in filer}
        flyt: dict[str, str] = {}

        def ved_fil(gl_nid: str, ny_sti: str) -> str:
            rel = os.path.relpath(ny_sti, rod).replace(os.sep, "/")
            flyt[gl_nid] = scanner.lav_id(self.indst["hemmelig"], rel)
            return flyt[gl_nid]

        self.konv.koer(filer, rod, slet, ved_fil)
        # Playlister peger på de nye MP3-filer i stedet for de gamle
        if flyt:
            with self._laas:
                for p in self.playlister.values():
                    p["numre"] = [flyt.get(n, n) for n in p.get("numre") or []]
                _skriv_json(self.root / "playlister.json", self.playlister)
        return flyt

    async def konverter(self, slet: bool, ids: list[str] | None = None) -> None:
        if self.konv.status["koerer"]:
            return
        flyt = await self.hass.async_add_executor_job(self._konverter, slet, ids)
        if flyt:
            # Vent på en scanning der allerede kører, og scan så igen, så de nye MP3'er kommer med
            while self._koerer.locked():
                await asyncio.sleep(1)
            await self.opdater()

    # ---------------------------------------------------------------- playlister
    def synlige_playlister(self, uid: str) -> list[dict]:
        ud = [p for p in self.playlister.values() if p.get("ejer") == uid or p.get("delt")]
        return sorted(ud, key=lambda p: (p.get("ejer") != uid, p.get("navn", "").lower()))

    def playliste_handling(self, uid: str, navn_bruger: str, obj: dict) -> dict:
        with self._laas:
            h = obj.get("handling")
            pid = obj.get("id")
            p = self.playlister.get(pid) if isinstance(pid, str) else None
            if h in ("gem", "tilfoej", "slet") and pid and not p:
                raise KeyError("Playlisten findes ikke")
            if p and p.get("ejer") != uid and not (h == "tilfoej" and p.get("delt") and p.get("alleMaa")):
                raise PermissionError("Det er ikke din playliste")
            numre = obj.get("numre")
            if numre is not None:
                if not isinstance(numre, list) or len(numre) > 5000:
                    raise ValueError("Forkert indhold")
                numre = [n for n in numre if isinstance(n, str) and NID_RE.match(n)]
            if h == "slet":
                self.playlister.pop(pid, None)
                ud = {"ok": True}
            elif h == "tilfoej":
                # Sange der allerede er på playlisten, kommer ikke på to gange
                har = set(p.get("numre") or [])
                nye = [n for n in dict.fromkeys(numre or []) if n not in har]
                p["numre"] = (p.get("numre") or []) + nye
                p["t"] = int(time.time() * 1000)
                ud = dict(p, tilfoejet=len(nye))
            elif h == "gem":
                if p is None:
                    pid = "p" + secrets.token_hex(6)[:11]
                    p = {"id": pid, "ejer": uid, "ejerNavn": navn_bruger, "numre": [], "oprettet": int(time.time() * 1000)}
                    self.playlister[pid] = p
                if "navn" in obj:
                    p["navn"] = str(obj.get("navn") or "Ny playliste").strip()[:80] or "Ny playliste"
                if "delt" in obj:
                    p["delt"] = bool(obj["delt"])
                if "alleMaa" in obj:
                    p["alleMaa"] = bool(obj["alleMaa"])
                if numre is not None:
                    p["numre"] = numre
                p.setdefault("navn", "Ny playliste")
                p["ejerNavn"] = navn_bruger
                p["t"] = int(time.time() * 1000)
                ud = p
            else:
                raise ValueError("Ukendt handling")
            _skriv_json(self.root / "playlister.json", self.playlister)
            return ud


# ==================================================================== HTTP


class _View(HomeAssistantView):
    requires_auth = True

    def __init__(self, hass: HomeAssistant, jb: Jukebox) -> None:
        self.hass = hass
        self.jb = jb


async def _json(request: web.Request):
    try:
        obj = await request.json()
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class BibliotekView(_View):
    url = "/api/jukebox/bibliotek"
    name = "api:jukebox:bibliotek"

    async def get(self, request: web.Request) -> web.Response:
        if request.query.get("har") == self.jb.etag():
            return self.json({"uaendret": True})
        data = await self.hass.async_add_executor_job(self.jb.bibliotek)
        r = web.Response(body=data, content_type="application/json")
        r.enable_compression()
        return r


class StatusView(_View):
    url = "/api/jukebox/status"
    name = "api:jukebox:status"

    async def get(self, request: web.Request) -> web.Response:
        admin = bool(request["hass_user"].is_admin)
        mapper = await self.hass.async_add_executor_job(self.jb.mapper_i_sti)
        med_cover = sum(1 for m in self.jb.mapper.values() if m["numre"] and (self.jb.covers.get(m["id"]) or {}).get("cid"))
        album = sum(1 for m in self.jb.mapper.values() if m["numre"])
        ud = {"version": VERSION, "status": self.jb.status, "numre": len(self.jb.numre), "mapper": len(self.jb.mapper),
              "album": album, "medCover": med_cover, "scannet": self.jb.scannet, "sti": mapper["sti"],
              "stiFindes": mapper["findes"], "udeluk": self.jb.indst.get("udeluk") or [],
              "netcovers": self.jb.indst.get("netcovers", True), "admin": admin, "etag": self.jb.etag(),
              "kanKonvertere": bool(request["hass_user"].is_owner)}
        ud["konvertering"] = self.jb.konv.status
        opd = self.hass.data[DOMAIN].get("opd")
        if opd:
            ud["opdatering"] = opd.til_appen()
            if not admin:
                ud["opdatering"]["kanInstallere"] = False
        if admin:
            ud["forslag"] = mapper["forslag"]
        return self.json(ud)


class IndstillingerView(_View):
    url = "/api/jukebox/indstillinger"
    name = "api:jukebox:indstillinger"

    async def post(self, request: web.Request) -> web.Response:
        if not request["hass_user"].is_admin:
            return self.json_message("Kun for administratorer", 403)
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        await self.hass.async_add_executor_job(self.jb.gem_indstillinger, obj)
        self.hass.async_create_background_task(self.jb.opdater(), "jukebox_opdater")
        return self.json({"ok": True})


class ScanView(_View):
    url = "/api/jukebox/scan"
    name = "api:jukebox:scan"

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request) or {}
        if obj.get("coversIgen"):
            if not request["hass_user"].is_admin:
                return self.json_message("Kun for administratorer", 403)
            # Glem forgæves søgninger på nettet, så de prøves igen
            for c in self.jb.covers.values():
                if not c.get("cid"):
                    c.pop("net", None)
        self.hass.async_create_background_task(self.jb.opdater(), "jukebox_opdater")
        return self.json({"ok": True})


class AfspilView(_View):
    """Giver tidsbegrænsede adresser til numrene, så <audio> kan afspille uden login-header."""

    url = "/api/jukebox/afspil"
    name = "api:jukebox:afspil"

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        ids = obj.get("ids") if obj else None
        if not isinstance(ids, list) or len(ids) > 300:
            return self.json_message("Forkert indhold", 400)
        ud = {}
        for nid in ids:
            if isinstance(nid, str) and NID_RE.match(nid) and nid in self.jb.filer:
                ud[nid] = async_sign_path(self.hass, f"/api/jukebox/lyd/{nid}", timedelta(hours=24))
        return self.json({"urls": ud, "gyldig": int((time.time() + 23 * 3600) * 1000)})


class LydView(_View):
    url = "/api/jukebox/lyd/{nid}"
    name = "api:jukebox:lyd"

    async def get(self, request: web.Request, nid: str) -> web.StreamResponse:
        sti = self.jb.filer.get(nid) if NID_RE.match(nid) else None
        if not sti or not await self.hass.async_add_executor_job(os.path.isfile, sti):
            return self.json_message("Filen findes ikke på NAS'en", 404)
        mime = scanner.MIME.get(os.path.splitext(sti)[1].lower(), "application/octet-stream")
        return web.FileResponse(sti, chunk_size=256 * 1024,
                                headers={"Content-Type": mime, "Cache-Control": "private, max-age=86400"})


class CoverView(HomeAssistantView):
    """Covers gemt i /config/jukebox/covers. Navnene kan ikke gættes."""

    url = "/api/jukebox/cover/{cid}"
    name = "api:jukebox:cover"
    requires_auth = False

    def __init__(self, jb: Jukebox) -> None:
        self.jb = jb

    async def get(self, request: web.Request, cid: str) -> web.StreamResponse:
        if not _COVER_RE.match(cid):
            return web.Response(status=404)
        f = self.jb._cover_fil(cid)  # noqa: SLF001
        if not f.exists():
            return web.Response(status=404)
        return web.FileResponse(f, headers={"Content-Type": "image/jpeg", "Cache-Control": "public, max-age=31536000, immutable"})


class PlaylisterView(_View):
    url = "/api/jukebox/playlister"
    name = "api:jukebox:playlister"

    async def get(self, request: web.Request) -> web.Response:
        return self.json({"playlister": self.jb.synlige_playlister(request["hass_user"].id)})

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        u = request["hass_user"]
        try:
            ud = await self.hass.async_add_executor_job(self.jb.playliste_handling, u.id, u.name or "", obj)
        except KeyError as err:
            return self.json_message(str(err.args[0]), 404)
        except PermissionError as err:
            return self.json_message(str(err), 403)
        except ValueError as err:
            return self.json_message(str(err), 400)
        return self.json(ud)


class OpdateringView(_View):
    url = "/api/jukebox/opdatering"
    name = "api:jukebox:opdatering"

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request) or {}
        opd = self.hass.data[DOMAIN]["opd"]
        if obj.get("handling") == "installer":
            if not request["hass_user"].is_admin:
                return self.json_message("Kun administratorer kan installere opdateringer", 403)
            fejl = await opd.installer()
            if fejl:
                return self.json_message(fejl, 500)
            return self.json({"ok": True, "genstarter": True})
        await opd.tjek()
        return self.json(opd.til_appen())


class KonverterView(_View):
    url = "/api/jukebox/konverter"
    name = "api:jukebox:konverter"

    async def get(self, request: web.Request) -> web.Response:
        return self.json(await self.hass.async_add_executor_job(self.jb.konverter_oversigt))

    async def post(self, request: web.Request) -> web.Response:
        # Kun ejeren af Home Assistant må konvertere (og dermed slette filer på NAS'en)
        if not request["hass_user"].is_owner:
            return self.json_message("Kun ejeren af Home Assistant kan konvertere filer", 403)
        obj = await _json(request) or {}
        if obj.get("handling") == "stop":
            self.jb.konv.stop()
            return self.json({"ok": True})
        if obj.get("handling") != "start":
            return self.json_message("Ukendt handling", 400)
        if not konverter.ffmpeg_sti():
            return self.json_message("ffmpeg findes ikke i Home Assistant", 500)
        if self.jb.konv.status["koerer"]:
            return self.json_message("Konverteringen kører allerede", 409)
        ids = obj.get("ids")
        if ids is not None and (not isinstance(ids, list) or not all(isinstance(i, str) and NID_RE.match(i) for i in ids)):
            return self.json_message("Forkert indhold", 400)
        self.hass.async_create_background_task(self.jb.konverter(bool(obj.get("slet", True)), ids), "jukebox_konverter")
        return self.json({"ok": True})


class LinkView(_View):
    """Home Assistants adresse udefra (egen ekstern adresse eller Nabu Casa), til del-linket."""

    url = "/api/jukebox/link"
    name = "api:jukebox:link"

    async def get(self, request: web.Request) -> web.Response:
        from homeassistant.helpers.network import NoURLAvailableError, get_url  # noqa: PLC0415

        try:
            base = get_url(self.hass, allow_internal=False, allow_ip=False)
        except NoURLAvailableError:
            base = None
        return self.json({"url": base})


class MigView(_View):
    url = "/api/jukebox/mig"
    name = "api:jukebox:mig"

    async def get(self, request: web.Request) -> web.Response:
        u = request["hass_user"]
        return self.json({"id": u.id, "navn": u.name, "admin": bool(u.is_admin)})


class AppRedirectView(HomeAssistantView):
    """Kort adresse: /jukebox-start → appen."""

    url = "/jukebox-start"
    name = "jukebox:start"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        raise web.HTTPFound(f"{APP_URL}/index.html")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Sæt integrationen op."""
    data = hass.data.setdefault(DOMAIN, {})
    jb: Jukebox | None = data.get("jb")
    if jb is None:
        jb = Jukebox(hass, hass.config.path(STORAGE_DIR))
        await hass.async_add_executor_job(jb.load)
        data["jb"] = jb
        styring = cast_mod.CastStyring(hass, jb)
        data["cast"] = styring
        data["opd"] = opd_mod.Opdatering(hass)
        # HTTP-ruter kan ikke fjernes igen, så de registreres kun én gang pr. opstart.
        await hass.http.async_register_static_paths([StaticPathConfig(APP_URL, str(WWW), False)])
        for view in (BibliotekView(hass, jb), StatusView(hass, jb), IndstillingerView(hass, jb), ScanView(hass, jb),
                     AfspilView(hass, jb), LydView(hass, jb), CoverView(jb), PlaylisterView(hass, jb), MigView(hass, jb), LinkView(hass, jb), OpdateringView(hass, jb), KonverterView(hass, jb),
                     AppRedirectView(), *cast_mod.views(hass, jb, styring, _View)):
            hass.http.register_view(view)

    frontend.async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title="Jukebox",
        sidebar_icon="mdi:music-box-multiple",
        frontend_url_path=PANEL_URL_PATH,
        config={"url": f"{APP_URL}/index.html"},
        require_admin=False,
        update=True,
    )

    async def _start(_=None) -> None:
        hass.async_create_background_task(jb.opdater(), "jukebox_opdater")
        hass.async_create_background_task(data["opd"].tjek(), "jukebox_tjek_opdatering")

    if hass.state is CoreState.running:
        await _start()
    else:
        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _start))
    entry.async_on_unload(async_track_time_interval(hass, _start, timedelta(hours=SCAN_HVER_TIME)))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Fjern sidepanelet."""
    frontend.async_remove_panel(hass, PANEL_URL_PATH)
    return True
