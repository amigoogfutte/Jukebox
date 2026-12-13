"""Gennemgår musikmappen på NAS'en og læser tags (kunstner, album, titel …) fra musikfilerne.

Ingen Home Assistant-afhængigheder her, så den kan testes for sig.

Mapperne vises præcis som de ligger på NAS'en. Hver mappe kan have undermapper og numre.
"""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata

LYD_EXT = {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".oga", ".opus", ".wav", ".wma", ".aif", ".aiff", ".alac", ".mp2"}
BILLED_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
SPRING_OVER = re.compile(r"^(\.|@|#recycle$|\$RECYCLE\.BIN$|System Volume Information$)", re.I)
# Billedfiler der næsten altid er albummets forside – i den rækkefølge de foretrækkes
COVER_NAVNE = ("cover", "folder", "front", "albumart", "album", "forside", "artwork", "thumb")

MIME = {".mp3": "audio/mpeg", ".mp2": "audio/mpeg", ".m4a": "audio/mp4", ".m4b": "audio/mp4", ".alac": "audio/mp4",
        ".aac": "audio/aac", ".flac": "audio/flac", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
        ".wav": "audio/wav", ".wma": "audio/x-ms-wma", ".aif": "audio/aiff", ".aiff": "audio/aiff"}


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def lav_id(hemmelig: str, rel: str, prefix: str = "") -> str:
    return prefix + hashlib.sha1((hemmelig + "|" + rel).encode("utf-8")).hexdigest()[: 16 - len(prefix)]


def naturlig(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]


def navn_fra_fil(filnavn: str) -> tuple[str, int | None]:
    """'03 - Kim Larsen - Om lidt.mp3' → ('Kim Larsen - Om lidt', 3)."""
    n = os.path.splitext(nfc(filnavn))[0].replace("_", " ")
    nr = None
    m = re.match(r"^\s*(?:\d{1,2}[-.](?=\d))?(\d{1,3})(?:\s*[-.)]\s*|\s+)(?=\D)", n)
    if m:
        nr = int(m.group(1))
        n = n[m.end():]
    n = re.sub(r"\s+", " ", n).strip(" -–.")
    return (n or os.path.splitext(filnavn)[0]), nr


def _tal(v) -> int | None:
    """'3/12' → 3."""
    if v is None:
        return None
    m = re.match(r"\s*(\d+)", str(v))
    return int(m.group(1)) if m else None


def _foerste(tags, *noegler) -> str | None:
    for k in noegler:
        try:
            v = tags.get(k)
        except (KeyError, ValueError):
            v = None
        if v:
            v = v[0] if isinstance(v, list) else v
            v = str(v).strip().strip("\x00")
            if v:
                return v
    return None


def laes_tags(sti: str) -> dict:
    """Kunstner, album, titel, nummer, år, genre og længde fra en musikfil. Tom dict hvis det ikke kan læses."""
    try:
        import mutagen  # noqa: PLC0415 – kun nødvendig her
    except ImportError:
        return {}
    try:
        f = mutagen.File(sti, easy=True)
    except Exception:  # noqa: BLE001 – ødelagte filer må ikke stoppe scanningen
        return {}
    if f is None:
        return {}
    ud: dict = {}
    try:
        laengde = getattr(f.info, "length", None)
        if laengde:
            ud["s"] = round(float(laengde))
    except Exception:  # noqa: BLE001
        pass
    tags = f.tags
    if tags is None:
        return ud
    # WMA (ASF) har andre navne end "easy"-tags
    t = _foerste(tags, "title", "Title")
    a = _foerste(tags, "artist", "Author", "WM/AlbumArtist")
    aa = _foerste(tags, "albumartist", "WM/AlbumArtist")
    al = _foerste(tags, "album", "WM/AlbumTitle")
    nr = _tal(_foerste(tags, "tracknumber", "WM/TrackNumber"))
    disk = _tal(_foerste(tags, "discnumber", "WM/PartOfSet"))
    aar = _tal(_foerste(tags, "date", "originaldate", "WM/Year"))
    g = _foerste(tags, "genre", "WM/Genre")
    if t:
        ud["t"] = t[:200]
    if a:
        ud["a"] = a[:200]
    if aa and aa != a:
        ud["aa"] = aa[:200]
    if al:
        ud["al"] = al[:200]
    if nr:
        ud["n"] = nr
    if disk and disk > 0:
        ud["d"] = disk
    if aar and 1000 < aar < 2200:
        ud["aar"] = aar
    if g and not re.fullmatch(r"\(?\d+\)?", g):
        ud["g"] = g[:60]
    return ud


def indlejret_billede(sti: str) -> bytes | None:
    """Coverbilledet der ligger inde i selve musikfilen (ID3 APIC, MP4 covr, FLAC/OGG picture)."""
    try:
        import mutagen  # noqa: PLC0415
        f = mutagen.File(sti)
    except Exception:  # noqa: BLE001
        return None
    if f is None:
        return None
    try:
        pics = getattr(f, "pictures", None)
        if pics:
            forside = [p for p in pics if getattr(p, "type", 0) == 3]
            return (forside or pics)[0].data
        tags = f.tags
        if tags is None:
            return None
        if hasattr(tags, "getall"):  # ID3
            apic = tags.getall("APIC")
            if apic:
                forside = [p for p in apic if getattr(p, "type", 0) == 3]
                return (forside or apic)[0].data
        covr = tags.get("covr") if hasattr(tags, "get") else None
        if covr:
            return bytes(covr[0])
        # OGG Vorbis/Opus: base64-kodet FLAC-billede
        b64 = tags.get("metadata_block_picture") if hasattr(tags, "get") else None
        if b64:
            import base64  # noqa: PLC0415
            from mutagen.flac import Picture  # noqa: PLC0415
            return Picture(base64.b64decode(b64[0])).data
        wm = tags.get("WM/Picture") if hasattr(tags, "get") else None
        if wm:
            raw = wm[0].value
            # WM/Picture: type(1) + længde(4) + mime (utf-16, nul-afsluttet) + beskrivelse (utf-16) + data
            i = 5
            for _ in range(2):
                while i + 1 < len(raw) and raw[i:i + 2] != b"\x00\x00":
                    i += 2
                i += 2
            return raw[i:] or None
    except Exception:  # noqa: BLE001
        return None
    return None


def _cover_i_mappe(billeder: list[str]) -> str | None:
    """Vælg det billede i mappen, der mest ligner en forside."""
    if not billeder:
        return None

    def point(sti):
        n = os.path.splitext(os.path.basename(sti))[0].lower()
        for i, k in enumerate(COVER_NAVNE):
            if n == k or n.startswith(k):
                return i
        if "back" in n or "bag" in n or "cd" == n or "inlay" in n or "inside" in n:
            return 100
        return 50
    return min(billeder, key=lambda s: (point(s), naturlig(os.path.basename(s))))


def scan(rod: str, hemmelig: str, udeluk: list[str] | None = None) -> dict:
    """Gennemgår mappen og returnerer mapper og numre (endnu uden tags).

    {"mapper": {mid: {...}}, "numre": {nid: {...}}, "filer": {nid: abs-sti}, "billeder": {mid: abs-sti}, "rod": mid}
    """
    if not os.path.isdir(rod):
        raise FileNotFoundError(f"Kan ikke finde musikmappen {rod}")
    ud_set = {u.strip().lower() for u in (udeluk or []) if u.strip()}
    mapper: dict[str, dict] = {}
    numre: dict[str, dict] = {}
    filer: dict[str, str] = {}
    billeder: dict[str, str] = {}

    def gaa(sti: str, forael: str | None) -> str | None:
        rel = os.path.relpath(sti, rod).replace(os.sep, "/")
        mid = lav_id(hemmelig, "mappe|" + rel, "m")
        try:
            poster = list(os.scandir(sti))
        except OSError:
            return None
        under_mapper, mine_numre, mine_billeder = [], [], []
        nyeste = 0
        for e in poster:
            navn = nfc(e.name)
            if SPRING_OVER.match(navn) or navn.lower() in ud_set:
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    under_mapper.append(e.path)
                elif e.is_file():
                    ext = os.path.splitext(navn)[1].lower()
                    if ext in LYD_EXT:
                        st = e.stat()
                        frel = os.path.relpath(e.path, rod).replace(os.sep, "/")
                        nid = lav_id(hemmelig, frel)
                        titel, nr = navn_fra_fil(navn)
                        n = {"id": nid, "f": navn, "t": titel, "m": mid, "str": st.st_size, "tid": int(st.st_mtime * 1000)}
                        if nr:
                            n["fn"] = nr
                        numre[nid] = n
                        filer[nid] = e.path
                        mine_numre.append(nid)
                        nyeste = max(nyeste, n["tid"])
                    elif ext in BILLED_EXT:
                        mine_billeder.append(e.path)
            except OSError:
                continue
        boern = []
        for u in sorted(under_mapper, key=lambda p: naturlig(os.path.basename(p))):
            c = gaa(u, mid)
            if c:
                boern.append(c)
                nyeste = max(nyeste, mapper[c]["tilfoejet"])
        if not mine_numre and not boern and forael is not None:
            return None  # tomme mapper (eller kun billeder) vises ikke
        mine_numre.sort(key=lambda i: (numre[i].get("fn") or 10_000, naturlig(numre[i]["f"])))
        mapper[mid] = {"id": mid, "navn": nfc(os.path.basename(sti)) if forael else "Musik", "rel": "" if rel == "." else rel,
                       "forael": forael, "under": boern, "numre": mine_numre, "tilfoejet": nyeste}
        c = _cover_i_mappe(mine_billeder)
        if c:
            billeder[mid] = c
        return mid

    rod_id = gaa(rod, None)
    return {"mapper": mapper, "numre": numre, "filer": filer, "billeder": billeder, "rod": rod_id}


def sorter_numre(mappe: dict, numre: dict) -> None:
    """Når tags er læst: sorter efter disk og nummer på albummet, ellers efter filnavn."""
    def k(i):
        n = numre[i]
        return (n.get("d") or 1, n.get("n") or n.get("fn") or 10_000, naturlig(n["f"]))
    mappe["numre"].sort(key=k)
