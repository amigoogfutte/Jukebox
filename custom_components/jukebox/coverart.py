"""Finder covers og udgivelsesår på nettet for album, der ikke selv har et billede.

Bruger MusicBrainz (musikdatabase) og Cover Art Archive – begge gratis og uden nøgle.
MusicBrainz må højst kaldes én gang i sekundet, så det går lidt langsomt første gang.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

import aiohttp

_LOGGER = logging.getLogger(__name__)
MB = "https://musicbrainz.org/ws/2/release-group/"
CAA = "https://coverartarchive.org/release-group/{}/front-500"
UA = "Jukebox-HomeAssistant/1.0 ( https://github.com/amigoogfutte/Jukebox )"

_sidst = 0.0
_laas = asyncio.Lock()


def _lucene(s: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


def _enkel(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"[^\wæøåäöü]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


async def _vent() -> None:
    global _sidst  # noqa: PLW0603
    async with _laas:
        mangler = 1.15 - (time.monotonic() - _sidst)
        if mangler > 0:
            await asyncio.sleep(mangler)
        _sidst = time.monotonic()


async def find_album(session: aiohttp.ClientSession, kunstner: str | None, album: str) -> dict | None:
    """Returnerer {"mbid", "aar", "titel", "kunstner"} for det bedste match, eller None."""
    album = (album or "").strip()
    if len(album) < 2:
        return None
    q = f'releasegroup:"{_lucene(album)}"'
    if kunstner:
        q += f' AND artist:"{_lucene(kunstner)}"'
    await _vent()
    async with session.get(MB, params={"query": q, "fmt": "json", "limit": "8"}, headers={"User-Agent": UA},
                           timeout=aiohttp.ClientTimeout(total=20)) as r:
        if r.status == 503:
            await asyncio.sleep(3)
            return None
        if r.status != 200:
            return None
        data = await r.json()
    ea, ek = _enkel(album), _enkel(kunstner or "")
    bedst, bedst_p = None, 0
    for rg in data.get("release-groups") or []:
        p = int(rg.get("score") or 0)
        titel = _enkel(rg.get("title"))
        kun = _enkel(" ".join(c.get("name", "") for c in rg.get("artist-credit") or [] if isinstance(c, dict)))
        if titel == ea:
            p += 20
        elif ea and (ea in titel or titel in ea):
            p += 5
        else:
            p -= 30
        if ek:
            p += 15 if (ek == kun or ek in kun or kun in ek) else -40
        if rg.get("primary-type") == "Album":
            p += 3
        if p > bedst_p:
            bedst, bedst_p = rg, p
    if not bedst or bedst_p < 100:
        return None
    aar = None
    m = re.match(r"(\d{4})", bedst.get("first-release-date") or "")
    if m:
        aar = int(m.group(1))
    return {"mbid": bedst["id"], "aar": aar, "titel": bedst.get("title")}


async def hent_cover(session: aiohttp.ClientSession, mbid: str) -> bytes | None:
    async with session.get(CAA.format(mbid), headers={"User-Agent": UA}, timeout=aiohttp.ClientTimeout(total=30)) as r:
        if r.status != 200:
            return None
        data = await r.read()
        return data if len(data) > 500 else None
