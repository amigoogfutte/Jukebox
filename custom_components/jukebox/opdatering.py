"""Tjekker GitHub for en nyere version af Jukebox og kan installere den via Markedspladsen."""

from __future__ import annotations

import asyncio
import json
import logging
import time

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import VERSION

_LOGGER = logging.getLogger(__name__)
NYHEDER_URL = "https://raw.githubusercontent.com/amigoogfutte/Jukebox/main/nyheder.json"


def _tal(v: str) -> tuple:
    try:
        return tuple(int(x) for x in str(v).strip().lstrip("v").split("."))
    except ValueError:
        return (0,)


class Opdatering:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.seneste: str | None = None
        self.nyheder: list[dict] = []
        self.tjekket = 0
        self.fejl = ""
        self.installerer = False

    async def tjek(self) -> None:
        try:
            s = async_get_clientsession(self.hass)
            async with s.get(NYHEDER_URL, params={"t": str(int(time.time()))}, timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status != 200:
                    self.fejl = f"GitHub svarede {r.status}"
                    return
                data = json.loads(await r.text())
            if isinstance(data, list) and data:
                self.nyheder = [d for d in data if isinstance(d, dict) and d.get("version")]
                self.seneste = max((d["version"] for d in self.nyheder), key=_tal)
                self.fejl = ""
        except Exception as err:  # noqa: BLE001 – ingen net er ikke en fejl i appen
            self.fejl = f"Kunne ikke nå GitHub: {err}"
        finally:
            self.tjekket = int(time.time() * 1000)

    def ny(self) -> bool:
        return bool(self.seneste) and _tal(self.seneste) > _tal(VERSION)

    def til_appen(self) -> dict:
        ud = {"installeret": VERSION, "seneste": self.seneste, "ny": self.ny(), "tjekket": self.tjekket,
              "installerer": self.installerer, "kanInstallere": self._entitet() is not None}
        # Nyhederne for alle versioner nyere end den installerede (og den installerede selv, til "hvad er nyt")
        ud["nyheder"] = [d for d in self.nyheder if _tal(d["version"]) >= _tal(VERSION)][:10]
        if self.fejl:
            ud["fejl"] = self.fejl
        return ud

    def _entitet(self) -> str | None:
        """Markedspladsens opdaterings-entitet for Jukebox (fx update.jukebox)."""
        reg = er.async_get(self.hass)
        for e in reg.entities.values():
            if e.domain != "update" or e.platform not in ("marketplace", "hacs"):
                continue
            st = self.hass.states.get(e.entity_id)
            billede = (st.attributes.get("entity_picture") or "") if st else ""
            if "/jukebox/" in billede or e.entity_id == "update.jukebox":
                return e.entity_id
        return None

    async def installer(self) -> str | None:
        """Hent den nyeste version fra GitHub og genstart Home Assistant. Returnerer en fejltekst eller None."""
        eid = self._entitet()
        if not eid:
            return "Kunne ikke finde Jukebox i Markedspladsen"
        if self.installerer:
            return None
        self.installerer = True
        try:
            try:
                await self.hass.services.async_call("update", "install", {"entity_id": eid, "version": "main"}, blocking=True)
            except Exception:  # noqa: BLE001 – prøv uden bestemt version
                _LOGGER.debug("Jukebox: installation med version=main fejlede, prøver uden", exc_info=True)
                await self.hass.services.async_call("update", "install", {"entity_id": eid}, blocking=True)
        except Exception as err:  # noqa: BLE001
            self.installerer = False
            return f"Installationen fejlede: {err}"

        async def _genstart() -> None:
            await asyncio.sleep(2)
            await self.hass.services.async_call("homeassistant", "restart", {}, blocking=False)

        self.hass.async_create_background_task(_genstart(), "jukebox_genstart")
        return None
