"""🔊 Afspil på Chromecast og højttalere via Home Assistant.

Telefonen/PC'en er kun fjernbetjening. Højttaleren henter selv musikken fra Home Assistant.
Køen ligger her på serveren, så musikken fortsætter med næste nummer, selvom telefonen er slukket.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from aiohttp import web

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from . import scanner

_LOGGER = logging.getLogger(__name__)
PLATFORME = ("cast", "sonos", "dlna_dmr")
# Formater som Chromecast ikke kan afspille
KAN_IKKE_CASTES = {".wma", ".aif", ".aiff", ".mp2", ".alac"}


class IkkeUnderstoettet(Exception):
    """Filformatet kan ikke afspilles på højttaleren."""
KUN_LYD = ("mini", "google home", "nest audio", "group", "gruppe", "speaker", "højttaler", "audio", "sonos", "nest hub")


def enheder(hass: HomeAssistant) -> list[dict]:
    """Chromecasts, Google-højttalere, grupper og andre afspillere, som Home Assistant kender."""
    reg = er.async_get(hass)
    dreg = dr.async_get(hass)
    ud: dict[str, dict] = {}
    for e in reg.entities.values():
        if e.domain != "media_player" or e.platform not in PLATFORME or e.disabled:
            continue
        st = hass.states.get(e.entity_id)
        if st is None or st.state in ("unavailable", "unknown"):
            continue
        navn = st.attributes.get("friendly_name") or e.entity_id
        enhed = dreg.async_get(e.device_id) if e.device_id else None
        model = ((enhed.model if enhed else "") or "").lower()
        lyd = any(k in model for k in KUN_LYD) or e.platform != "cast" or not enhed
        cur = ud.get(navn.lower())
        if cur is None or (cur["state"] == "off" and st.state != "off"):
            ud[navn.lower()] = {"id": e.entity_id, "navn": navn, "state": st.state, "type": "hoejttaler" if lyd else "tv",
                                "vol": st.attributes.get("volume_level")}
    return sorted(ud.values(), key=lambda x: (x["type"] != "hoejttaler", x["navn"].lower()))


class CastStyring:
    """Holder køen for hver højttaler og starter næste nummer, når et nummer er færdigt."""

    def __init__(self, hass: HomeAssistant, jb) -> None:
        self.hass = hass
        self.jb = jb
        self.sessioner: dict[str, dict] = {}  # entity_id → {uid, koe, i, gentag, start, unsub}

    def _base(self) -> str | None:
        try:
            return get_url(self.hass, allow_external=False, allow_cloud=False, allow_ip=True, prefer_external=False)
        except NoURLAvailableError:
            return None

    def _cover(self, nid: str) -> str | None:
        n = self.jb.numre.get(nid) or {}
        mid = n.get("m")
        dybde = 0
        while mid and dybde < 6:
            c = (self.jb.covers.get(mid) or {}).get("cid")
            if c:
                return c
            mid = (self.jb.mapper.get(mid) or {}).get("forael")
            dybde += 1
        return None

    async def _spil(self, eid: str, start: float = 0) -> None:
        s = self.sessioner[eid]
        nid = s["koe"][s["i"]]
        n = self.jb.numre.get(nid) or {}
        sti = self.jb.filer.get(nid, "")
        ext = ("." + sti.rsplit(".", 1)[-1].lower()) if "." in sti else ""
        mime = scanner.MIME.get(ext, "audio/mpeg")
        if ext in KAN_IKKE_CASTES:
            raise IkkeUnderstoettet(f"Højttaleren kan ikke afspille {ext.lstrip('.').upper()}-filer. Lav dem om til MP3 under ⚙️ → Konverter til MP3.")
        album = n.get("al") or (self.jb.mapper.get(n.get("m")) or {}).get("navn") or ""
        meta = {"metadataType": 3, "title": n.get("t") or "", "artist": n.get("a") or "", "albumName": album}
        extra: dict = {"stream_type": "BUFFERED", "metadata": meta}
        base = self._base()
        cid = self._cover(nid)
        if base and cid:
            extra["thumb"] = f"{base}/api/jukebox/cover/{cid}"
            meta["images"] = [{"url": extra["thumb"]}]
        if start and start > 2:
            extra["current_time"] = float(start)
        s["start"] = time.time()
        s["nid"] = nid
        data = {"entity_id": eid, "media_content_id": f"/api/jukebox/lyd/{nid}", "media_content_type": mime}
        reg = er.async_get(self.hass)

        async def paa(maal: str) -> None:
            d = dict(data, entity_id=maal)
            ent = reg.async_get(maal)
            if ent is not None and ent.platform == "cast":
                d["extra"] = extra
            await self.hass.services.async_call("media_player", "play_media", d, blocking=True)

        # Alle valgte højttalere startes på samme tid. Fejler en af de andre, spiller resten videre.
        res = await asyncio.gather(paa(eid), *(paa(m) for m in s.get("med") or []), return_exceptions=True)
        if isinstance(res[0], Exception):
            raise res[0]
        for m, r in zip(s.get("med") or [], res[1:]):
            if isinstance(r, Exception):
                _LOGGER.warning("Jukebox: %s svarede ikke: %s", m, r)

    async def afspil(self, eid: str, koe: list[str], i: int, start: float, gentag: str, uid: str,
                     med: list[str] | None = None) -> str | None:
        kendte = {x["id"] for x in enheder(self.hass)}
        if eid not in kendte:
            return "Højttaleren er ikke tændt eller findes ikke"
        med = [m for m in dict.fromkeys(med or []) if m in kendte and m != eid][:10]
        koe = [n for n in koe if n in self.jb.filer][:3000]
        if not koe:
            return "Der er ikke noget at spille"
        i = max(0, min(int(i or 0), len(koe) - 1))
        # En højttaler kan kun være med ét sted ad gangen
        for andet, gs in list(self.sessioner.items()):
            if andet == eid or andet in med or eid in (gs.get("med") or []) or set(med) & set(gs.get("med") or []):
                self._slut(andet)
        s = {"uid": uid, "koe": koe, "i": i, "gentag": gentag if gentag in ("ingen", "alle", "en") else "ingen",
             "start": time.time(), "med": med}
        self.sessioner[eid] = s
        s["unsub"] = async_track_state_change_event(self.hass, [eid], self._aendring)
        await self._spil(eid, start)
        return None

    def _pos(self, st) -> float | None:
        if st is None:
            return None
        a = st.attributes
        pos = a.get("media_position")
        upd = a.get("media_position_updated_at")
        if pos is not None and st.state == "playing" and upd:
            if isinstance(upd, str):
                upd = dt_util.parse_datetime(upd)
            if isinstance(upd, datetime):
                pos += max(0.0, (dt_util.utcnow() - upd).total_seconds())
        return pos

    @callback
    def _aendring(self, event: Event) -> None:
        eid = event.data["entity_id"]
        s = self.sessioner.get(eid)
        gl, ny = event.data.get("old_state"), event.data.get("new_state")
        if not s or gl is None or ny is None:
            return
        nid = s.get("nid") or ""
        vores_gl = nid in (gl.attributes.get("media_content_id") or "")
        ny_indhold = ny.attributes.get("media_content_id") or ""
        if ny.state == "playing" and ny_indhold and "/api/jukebox/lyd/" not in ny_indhold:
            self._slut(eid)  # nogen har startet noget andet på højttaleren
            return
        if ny.state in ("idle", "off") and gl.state in ("playing", "paused", "buffering") and vores_gl:
            if time.time() - s["start"] < 4:
                return
            pos, dur = self._pos(gl), gl.attributes.get("media_duration")
            if ny.state == "off" or not (dur and pos is not None and pos >= dur - 10):
                if ny.state == "off":
                    self._slut(eid)
                return  # stoppet undervejs (fx fra Google Home-appen) – vi venter
            self.hass.async_create_background_task(self._naeste(eid, naturlig=True), "jukebox_naeste")

    def _slut(self, eid: str) -> None:
        s = self.sessioner.pop(eid, None)
        if s and s.get("unsub"):
            s["unsub"]()

    async def _naeste(self, eid: str, naturlig: bool = False, retning: int = 1) -> None:
        s = self.sessioner.get(eid)
        if not s:
            return
        if naturlig and s["gentag"] == "en":
            pass
        else:
            ni = s["i"] + retning
            if ni >= len(s["koe"]):
                if s["gentag"] != "alle":
                    if naturlig:
                        s["faerdig"] = True
                        return
                    ni = len(s["koe"]) - 1
                else:
                    ni = 0
            if ni < 0:
                ni = len(s["koe"]) - 1 if s["gentag"] == "alle" else 0
            s["i"] = ni
        s.pop("faerdig", None)
        try:
            await self._spil(eid)
            s["sprunget"] = 0
        except IkkeUnderstoettet:
            # Spring over filer højttaleren ikke kan afspille (fx WMA)
            if s.get("sprunget", 0) < len(s["koe"]):
                s["sprunget"] = s.get("sprunget", 0) + 1
                await self._naeste(eid, retning=retning)
            return
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Jukebox: kunne ikke starte næste nummer på %s", eid, exc_info=True)

    async def styr(self, eid: str, handling: str, vaerdi=None) -> None:
        s = self.sessioner.get(eid)
        if s is None and eid not in {x["id"] for x in enheder(self.hass)}:
            raise KeyError(eid)
        kald = None
        # Pause, afspil, stop og spol gælder alle højttalerne i sessionen. Lydstyrke kun den ene.
        alle = [eid, *((s or {}).get("med") or [])]
        data: dict = {"entity_id": alle if handling in ("pause", "play", "stop", "seek") else eid}
        if handling == "pause":
            kald = "media_pause"
        elif handling == "play":
            if s and s.get("faerdig"):
                s["i"] = 0 if s["i"] >= len(s["koe"]) - 1 else s["i"]
                s.pop("faerdig", None)
                await self._spil(eid)
                return
            kald = "media_play"
        elif handling == "stop":
            self._slut(eid)
            kald = "media_stop"
        elif handling == "seek":
            kald, data["seek_position"] = "media_seek", max(0.0, float(vaerdi or 0))
        elif handling == "vol":
            kald, data["volume_level"] = "volume_set", max(0.0, min(1.0, float(vaerdi or 0)))
        elif handling in ("naeste", "forrige") and s:
            if handling == "forrige":
                pos = self._pos(self.hass.states.get(eid))
                if pos is not None and pos > 5:
                    await self._spil(eid)
                    return
            await self._naeste(eid, retning=1 if handling == "naeste" else -1)
            return
        elif handling == "spring" and s:
            s["i"] = max(0, min(int(vaerdi or 0), len(s["koe"]) - 1))
            s.pop("faerdig", None)
            await self._spil(eid)
            return
        elif handling == "gentag" and s:
            s["gentag"] = vaerdi if vaerdi in ("ingen", "alle", "en") else "ingen"
            return
        elif handling == "koe" and s and isinstance(vaerdi, list):
            # Køen er ændret i appen (tilføjet, fjernet, flyttet). Det nummer der spiller, beholdes.
            ny = [n for n in vaerdi if n in self.jb.filer][:3000]
            if s.get("nid") in ny:
                s["koe"], s["i"] = ny, ny.index(s["nid"])
            elif ny:
                s["koe"], s["i"] = ny, min(s["i"], len(ny) - 1)
            return
        if kald:
            await self.hass.services.async_call("media_player", kald, data, blocking=True)

    def status(self, eid: str) -> dict:
        s = self.sessioner.get(eid)
        st = self.hass.states.get(eid)
        if st is None:
            return {"aktiv": False}
        a = st.attributes
        ud = {"aktiv": bool(s), "state": st.state, "vol": a.get("volume_level"), "navn": a.get("friendly_name") or eid}
        if s and s.get("med"):
            ud["med"] = []
            for m in s["med"]:
                ms = self.hass.states.get(m)
                ud["med"].append({"id": m, "navn": (ms.attributes.get("friendly_name") if ms else None) or m,
                                  "vol": ms.attributes.get("volume_level") if ms else None, "state": ms.state if ms else "unavailable"})
        if s:
            vores = (s.get("nid") or "-") in (a.get("media_content_id") or "")
            ud.update(koe=s["koe"], i=s["i"], nid=s.get("nid"), gentag=s["gentag"], faerdig=bool(s.get("faerdig")),
                      pos=self._pos(st) if vores else 0, dur=a.get("media_duration") if vores else None,
                      starter=not vores and time.time() - s["start"] < 15)
        return ud

    async def stop_alle(self) -> int:
        """Stop alle højttalere som Jukebox spiller på (alle køer, alle grupper)."""
        maal: list[str] = []
        for eid, s in list(self.sessioner.items()):
            maal += [eid, *(s.get("med") or [])]
            self._slut(eid)
        maal = list(dict.fromkeys(maal))
        if maal:
            await self.hass.services.async_call("media_player", "media_stop", {"entity_id": maal}, blocking=True)
        return len(maal)

    def aktive(self, uid: str) -> list[dict]:
        return [dict(self.status(eid), id=eid) for eid, s in self.sessioner.items() if s["uid"] == uid]


def views(hass: HomeAssistant, jb, styring: CastStyring, base_view):
    class ListeView(base_view):
        url = "/api/jukebox/hoejttalere"
        name = "api:jukebox:hoejttalere"

        async def get(self, request: web.Request) -> web.Response:
            return self.json({"enheder": enheder(hass), "aktive": styring.aktive(request["hass_user"].id)})

    class AfspilView(base_view):
        url = "/api/jukebox/cast/afspil"
        name = "api:jukebox:cast:afspil"

        async def post(self, request: web.Request) -> web.Response:
            try:
                obj = await request.json()
            except ValueError:
                return self.json_message("Ugyldig JSON", 400)
            if not isinstance(obj, dict) or not isinstance(obj.get("enhed"), str) or not isinstance(obj.get("koe"), list):
                return self.json_message("Forkert indhold", 400)
            try:
                med = obj.get("med") if isinstance(obj.get("med"), list) else []
                fejl = await styring.afspil(obj["enhed"], obj["koe"], obj.get("i") or 0, float(obj.get("start") or 0),
                                            obj.get("gentag") or "ingen", request["hass_user"].id,
                                            [m for m in med if isinstance(m, str) and m.startswith("media_player.")])
            except IkkeUnderstoettet as err:
                return self.json_message(str(err), 400)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Jukebox: kunne ikke afspille på højttaler: %s", err)
                return self.json_message(f"Højttaleren svarede ikke: {err}", 502)
            if fejl:
                return self.json_message(fejl, 400)
            return self.json(styring.status(obj["enhed"]))

    class StyrView(base_view):
        url = "/api/jukebox/cast/styr"
        name = "api:jukebox:cast:styr"

        async def post(self, request: web.Request) -> web.Response:
            try:
                obj = await request.json()
            except ValueError:
                return self.json_message("Ugyldig JSON", 400)
            ok = ("pause", "play", "stop", "seek", "vol", "naeste", "forrige", "spring", "gentag", "koe")
            if not isinstance(obj, dict) or obj.get("handling") not in ok or not isinstance(obj.get("enhed"), str):
                return self.json_message("Forkert indhold", 400)
            try:
                await styring.styr(obj["enhed"], obj["handling"], obj.get("vaerdi"))
            except KeyError:
                return self.json_message("Ukendt højttaler", 404)
            except IkkeUnderstoettet as err:
                return self.json_message(str(err), 400)
            except Exception as err:  # noqa: BLE001
                return self.json_message(f"Højttaleren svarede ikke: {err}", 502)
            return self.json(styring.status(obj["enhed"]))

    class StatusView(base_view):
        url = "/api/jukebox/cast/status"
        name = "api:jukebox:cast:status"

        async def get(self, request: web.Request) -> web.Response:
            eid = request.query.get("enhed") or ""
            if not eid.startswith("media_player."):
                return self.json_message("Ukendt højttaler", 400)
            return self.json(styring.status(eid))

    class StopAlleView(base_view):
        url = "/api/jukebox/cast/stopalle"
        name = "api:jukebox:cast:stopalle"

        async def post(self, request: web.Request) -> web.Response:
            try:
                antal = await styring.stop_alle()
            except Exception as err:  # noqa: BLE001
                return self.json_message(f"Højttalerne svarede ikke: {err}", 502)
            return self.json({"ok": True, "stoppet": antal})

    return [ListeView(hass, jb), AfspilView(hass, jb), StyrView(hass, jb), StatusView(hass, jb), StopAlleView(hass, jb)]
