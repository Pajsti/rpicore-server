"""
What rules can be made of: the conditions and actions the rule editors offer, with names for people.

A part in braces is an example the user replaces with their own value. The last item of some lines is the text
for a finished rule ("when" + the text), %s in it stands for that value. A new function that is worth offering needs a line here
(and its texts in webui/i18n/en.json); anything else can still be typed by hand.
"""
from __future__ import annotations

MODULES = {
    "camera": "Kamera", "dev": "Vývoj", "fishfeeder": "Krmítko", "googlecast": "Google Cast", "media": "Média",
    "network": "Síť", "smarthome": "Chytrá domácnost", "storage": "Úložiště", "tailscale": "Tailscale",
    "tunnel": "Tunel", "utility": "Monitoring",
}

CONDITIONS = {
    "Čas": [
        ("time:{7:00}", "V určitý čas", "je %s"),
        ("between:{22:00-6:00}", "V určité době, třeba v noci (od–do)", "je mezi %s"),
        ("day:mon-fri", "Je všední den"),
        ("day:sat,sun", "Je víkend"),
        ("day:mon", "Je pondělí"), ("day:tue", "Je úterý"), ("day:wed", "Je středa"), ("day:thu", "Je čtvrtek"),
        ("day:fri", "Je pátek"), ("day:sat", "Je sobota"), ("day:sun", "Je neděle"),
        ("day:{mon,wed,fri}", "Je jeden z vybraných dní", "je %s"),
        ("interval:{300}", "Pořád dokola, vždy po tolika sekundách", "uplyne %s s"),
    ],
    "Kamera": [
        ("event:camera.motion", "Kamera zachytí pohyb"),
        ("event:camera.clip_saved", "Kamera uloží klip"),
        ("camera:away", "Kamera je v režimu Pryč", "je kamera v režimu Pryč"),
        ("camera:home", "Kamera je v režimu Doma", "je kamera v režimu Doma"),
    ],
    "Krmítko": [
        ("event:fishfeeder.started", "Začne krmení"),
        ("event:fishfeeder.fed", "Krmení skončí", "skončí krmení"),
        ("event:fishfeeder.missed", "Krmení se vynechá", "se vynechá krmení"),
    ],
    "Hudba": [
        ("event:media.track_changed", "Začne hrát jiná skladba"),
        ("event:media.radio", "Pustí se rádio", "se pustí rádio"),
    ],
    "Piny a tlačítka": [
        ("gpio:{22}:HIGH", "Na pinu je napětí (HIGH)", "na pinu %s je HIGH"),
        ("gpio:{22}:LOW", "Na pinu není napětí (LOW)", "na pinu %s je LOW"),
        ("event:automation.switch_fired", "Někdo stiskne fyzické tlačítko"),
    ],
    "Úložiště": [
        ("event:storage.mounted", "Připojí se disk", "se připojí disk"),
        ("event:storage.unmounted", "Odpojí se disk", "se odpojí disk"),
    ],
    "Systém": [
        ("event:system.alert.temp", "Procesor je moc horký", "je procesor moc horký"),
        ("event:system.alert.cpu", "Procesor je přetížený", "je procesor přetížený"),
        ("event:system.alert.ram", "Dochází paměť RAM"),
        ("event:dev.webhook", "Přijde webhook"),
        ("event:{moje}", "Přijde vlastní událost", "přijde událost %s"),
    ],
}

ACTIONS = {
    "Kamera": [
        ("camera:away", "Přepnout kameru na Pryč"),
        ("camera:home", "Přepnout kameru na Doma"),
        ("camera:toggle", "Přepnout kameru mezi Doma a Pryč"),
        ("camera:clip", "Uložit klip"),
        ("camera:clip:{60}", "Uložit klip dlouhý tolik sekund", "uložit klip dlouhý %s s"),
        ("module:camera:take_snapshot", "Vyfotit snímek"),
        ("module:camera:start_recording", "Začít nahrávat"),
        ("module:camera:stop_recording", "Ukončit nahrávání"),
        ("module:camera:speaker_test", "Zazvonit na reproduktoru u kamery"),
        ("module:camera:cleanup_old_files", "Smazat staré záznamy kamery"),
    ],
    "Krmítko": [
        ("module:fishfeeder:feed_now", "Nakrmit"),
        ("module:fishfeeder:stop_feeding", "Zastavit krmení"),
    ],
    "Hudba": [
        ("module:media:play", "Pustit hudbu"),
        ("module:media:pause", "Pozastavit hudbu, nebo pokračovat"),
        ("module:media:stop_playback", "Zastavit hudbu"),
        ("module:media:next_track", "Další skladba"),
        ("module:media:prev_track", "Předchozí skladba"),
        ("module:media:set_volume:{30}", "Nastavit hlasitost", "nastavit hlasitost na %s %"),
        ("module:media:play_radio:{Rádio}", "Pustit rádio", "pustit rádio %s"),
        ("module:media:load_playlist:{Playlist}", "Pustit playlist", "pustit playlist %s"),
        ("module:media:queue_clear", "Vyprázdnit frontu"),
        ("module:media:update_library", "Aktualizovat knihovnu hudby"),
        ("module:media:bt_connect", "Připojit Bluetooth reproduktor"),
        ("module:media:bt_disconnect", "Odpojit Bluetooth reproduktor"),
    ],
    "Piny": [
        ("gpio:set:{18}:HIGH", "Zapnout pin (HIGH)", "zapnout pin %s"),
        ("gpio:set:{18}:LOW", "Vypnout pin (LOW)", "vypnout pin %s"),
    ],
    "Síť": [
        ("module:network:pihole_enable", "Zapnout blokování reklam"),
        ("module:network:pihole_disable", "Vypnout blokování reklam"),
        ("module:network:pihole_disable:{300}", "Vypnout blokování reklam na tolik sekund", "vypnout blokování reklam na %s s"),
        ("module:network:pihole_gravity_update", "Aktualizovat seznamy Pi-hole"),
        ("module:tailscale:connect", "Připojit Tailscale"),
        ("module:tailscale:disconnect", "Odpojit Tailscale"),
    ],
    "Chytrá domácnost": [
        ("module:smarthome:ha_turn_on:{light.obyvak}", "Zapnout zařízení v Home Assistantu", "zapnout %s"),
        ("module:smarthome:ha_turn_off:{light.obyvak}", "Vypnout zařízení v Home Assistantu", "vypnout %s"),
        ("module:smarthome:ha_toggle:{light.obyvak}", "Přepnout zařízení v Home Assistantu", "přepnout %s"),
    ],
    "Moduly": [],                       # filled in below
    "Systém": [
        ("shell:{uptime}", "Spustit příkaz systému", "spustit příkaz %s"),
        ("shell:systemctl reboot", "Restartovat Raspberry Pi"),
        ("shell:systemctl poweroff", "Vypnout Raspberry Pi"),
        ("event:emit:{moje}", "Poslat vlastní událost", "poslat událost %s"),
    ],
}
# from outside: the ones that run it all (panel and rules) can't be started again by a rule
ACTIONS["Moduly"] = [(f"module:{name}:{what}", f"{text} modul {title}") for what, text in
                     (("start", "Spustit"), ("stop", "Zastavit"), ("restart", "Restartovat")) for name, title in MODULES.items()]


def _module_of(command: str) -> str:
    """Whose command or event it is, "" = it's always there."""
    kind, _, rest = command.partition(":")
    if kind == "camera":
        return "camera"
    if kind == "module":
        name, _, method = rest.partition(":")
        return "" if method in ("start", "stop", "restart") else name
    if kind == "event":
        name = rest.partition(".")[0]
        return name if name in MODULES else "utility" if name == "system" else ""
    return ""


def offer(loaded=None, stations=()) -> dict:
    """What the editor should show: only modules that are *loaded* can do something or send events."""
    def lines(groups):
        out = []
        for group, items in groups.items():
            for command, name, *say in items:
                owner = _module_of(command)
                if owner and loaded is not None and owner not in loaded:
                    continue
                out.append({"group": group, "cmd": command, "name": name, **({"say": say[0]} if say else {})})
                if command.startswith("module:media:play_radio:"):
                    out += [{"group": group, "cmd": f"module:media:play_radio:{s}", "name": "Pustit rádio %s", "value": s}
                            for s in stations]
        return out
    return {"conditions": lines(CONDITIONS), "actions": lines(ACTIONS)}
