# Jukebox

Musik fra NAS'en – afspil på telefon, PC, Chromecast og højttalere. Bygget som Biograf.

- **Mapperne som på NAS'en**: kunstner- og albummapper vises med covers. Mapper uden eget billede viser covers fra undermapperne.
- **Covers og info**: fra billeder i mapperne (cover.jpg, folder.jpg …), fra selve musikfilerne, ellers hentes de fra MusicBrainz/Cover Art Archive (gratis, ingen nøgle). Kunstner, album, nummer og år læses fra filernes tags.
- **Søgning med forslag**: mens du skriver, foreslås album/CD'er, kunstnere og sange. Enter viser alle resultater.
- **Afspilning på telefon/PC** – spiller videre med skærmen slukket, og kan styres fra låseskærmen og Bluetooth. Kø, bland og gentag.
- **🔊 Afspil på Chromecast og højttalere** (også grupper) via Home Assistant. Køen ligger på serveren, så musikken fortsætter, selvom telefonen er slukket.
- **Playlister** pr. bruger – kan deles med resten af huset.
- Rækker med *Senest afspillet* og *Nyligt tilføjet*.

NAS'en gennemgås ved opstart og hver 6. time. Første gang tager det lidt tid at læse tags og finde covers – appen kan bruges imens.

## Installation

1. Musikken skal kunne ses af Home Assistant. Har du allerede tilføjet `r12` til Biograf som netværkslageret `film`, ligger musikken i `/media/film/Musik` – så er der ikke mere at gøre.
   Ellers: **Indstillinger → System → Lager → Tilføj netværkslager** – Navn: `musik` · Anvendelse: **Medier** · Server: NAS'ens IP · Protokol: **Samba/Windows (CIFS)** · Fjerndeling: `r12`.
2. Markedsplads → ⋮ → **Brugerdefinerede repositories** → tilføj `https://github.com/amigoogfutte/Jukebox` som type **Integration**.
3. Installer **Jukebox** og genstart Home Assistant.
4. Indstillinger → Enheder og tjenester → **Tilføj integration** → *Jukebox*.
5. Åbn Jukebox → ⚙️ og tjek at musikmappen er rigtig.

Appen findes i sidemenuen under **Jukebox** og på `https://<din-home-assistant>/jukebox-start`.
På iPhone: åbn adressen i Safari → Del → **Føj til hjemmeskærm**.

Data ligger i `/config/jukebox/` (covers, tags og playlister).
