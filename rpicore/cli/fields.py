"""
What `rpicore config` knows about the settings of the modules: names for people, hints, offered values.

A setting that isn't here is shown under its key, so a new one works right away. Limits are checked by the server.
"""
from __future__ import annotations

from typing import Any, NamedTuple


class Field(NamedTuple):
    label: str
    hint: str = ""
    choices: tuple[tuple[Any, str], ...] = ()     # (value, name); a choice "other" is added when *free*
    free: bool = False
    use: str = ""                                 # not a simple value: the command that changes it


F = Field
_PIN = "číslo BCM, ne číslo nožičky na konektoru"
_DIR = "složka na Pi"

# {module: {section: name}}
SECTIONS: dict[str, dict[str, str]] = {
    "automation": {"gpio": "Piny GPIO"},
    "camera": {"motion": "Detekce pohybu", "clips": "Klipy", "controls": "Obraz", "audio": "Mikrofon", "intercom": "Interkom"},
    "dev": {"http": "Webový server", "http.auth": "Přihlášení", "webhook": "Webhook"},
    "googlecast": {"cast_stream": "Automatické vysílání"},
    "media": {"mpd": "Přehrávač MPD", "spotify": "Spotify Connect", "spotify.soloist": "Spotify Soloist", "usb_dac": "Zvuková karta USB (DAC)",
              "cast_receiver": "Přijímač Google Cast", "bluetooth": "Bluetooth reproduktor",
              "bluetooth.receiver": "Příjem z telefonu přes Bluetooth"},
    "network": {"pihole": "Pi-hole", "vpn": "WireGuard VPN", "hotspot": "Wi-Fi hotspot"},
    "smarthome": {"ha": "Home Assistant", "sensors": "Čidla na Pi", "sensors.dht22": "Čidlo DHT22", "sensors.bmp280": "Čidlo BMP280", "mqtt": "MQTT"},
    "storage": {"smb": "Sdílení souborů (Samba)"},
    "tunnel": {"cloudflare": "Cloudflare", "cloudflare.access": "Cloudflare Access", "ngrok": "ngrok", "bore": "bore", "auth": "Přihlášení"},
    "utility": {"throttle": "Hlídání zátěže", "throttle.costs": "Náročnost modulů", "climate": "Čidlo klimatu"},
}

_ON: dict[str, Field] = {"auto_start": F("Spouštět po startu")}

FIELDS: dict[str, dict[str, Field]] = {
    "automation": {
        "poll_interval": F("Jak často kontrolovat podmínky (s)"),
        "gpio.outputs": F("Výstupní piny", _PIN), "gpio.inputs": F("Vstupní piny", _PIN),
        "rules": F("Pravidla", use="rpicore rule"), "pin_switches": F("Tlačítka", use="rpicore button"),
    },
    "camera": {
        "device": F("Číslo kamery", "0 = /dev/video0"),
        "resolution": F("Rozlišení", "nad 640×480 může malé Pi zamrznout, zkoušej to jen u něj",
                        (([640, 480], "640×480 (doporučeno)"), ([800, 600], "800×600"), ([1280, 720], "1280×720")), free=True),
        "fps": F("Snímků za sekundu v záznamu"), "preview_fps": F("Snímků za sekundu v živém obraze"),
        "preview_scale": F("Velikost živého obrazu", "platí jen se zmenšováním obrazu"),
        "preview_transcode": F("Zmenšovat živý obraz", "ušetří data, zatíží procesor"),
        "prefer_mjpeg": F("Brát z kamery MJPEG", "šetří procesor"),
        "stall_timeout": F("Restartovat snímání bez obrazu po (s)"),
        "stream_enabled": F("Živý obraz"), "stream_port": F("Port živého obrazu"), "stream_host": F("Adresa, na které obraz poslouchá"),
        "stream_token": F("Klíč k živému obrazu"),
        "record": F("Nepřetržité nahrávání"), "segment_minutes": F("Délka jednoho záznamu (min)"),
        "retention_days": F("Mazat záznamy po (dnech)", "0 = nikdy"),
        "record_dir": F("Složka záznamů", _DIR), "snapshot_dir": F("Složka snímků", _DIR),
        "mode": F("Režim", "Doma = kamera vypnutá", (("away", "Pryč"), ("home", "Doma")), use="rpicore camera home|away"),
        "timestamp": F("Datum a čas v záznamech"), "timestamp_live": F("Datum a čas v živém obraze"),
        "motion.enabled": F("Detekce pohybu"), "motion.sensitivity": F("Citlivost", "1–100"),
        "motion.cooldown": F("Prodleva mezi upozorněními (s)"), "motion.record": F("Při pohybu uložit klip"),
        "motion.zones": F("Oblasti detekce", use="panel, Kamera › Oblasti detekce"),
        "clips.pre_seconds": F("Sekund před událostí"), "clips.post_seconds": F("Sekund po události"),
        "clips.max_seconds": F("Nejdelší klip (s)"), "clips.fps": F("Snímků za sekundu v klipu"),
        "controls.focus_auto": F("Automatické ostření"), "controls.focus": F("Ostření"),
        "controls.exposure_auto": F("Automatická expozice"), "controls.exposure": F("Expozice"),
        "controls.brightness": F("Jas"), "controls.contrast": F("Kontrast"),
        "controls.power_line": F("Frekvence sítě", "proti blikání světel", ((50, "50 Hz (Evropa)"), (60, "60 Hz"), (0, "vypnuto"))),
        "audio.enabled": F("Mikrofon kamery"), "audio.gain": F("Citlivost mikrofonu", "0–100"),
        "audio.device": F("Zařízení ALSA", "prázdné = první mikrofon na USB"), "audio.rate": F("Vzorkování (Hz)"), "audio.bitrate": F("Datový tok (kb/s)"),
        "intercom.device": F("Reproduktor pro Mluvit", "prázdné = automaticky, seznam: rpicore camera speakers"),
    },
    "dev": {
        "scripts_dir": F("Složka skriptů", _DIR), "http.enabled": F("Webový server"), "http.host": F("Adresa, na které poslouchá"),
        "http.port": F("Port"), "http.root_dir": F("Kořenová složka", _DIR),
        "http.auth.enabled": F("Chtít jméno a heslo"), "http.auth.username": F("Jméno", use="rpicore dev login"),
        "http.auth.password_hash": F("Heslo", use="rpicore dev login"),
        "webhook.enabled": F("Webhook"), "webhook.path": F("Cesta"), "webhook.secret": F("Tajný klíč"),
        "kv_store": F("Uložené hodnoty", use="rpicore dev kv"), "processes": F("Procesy", use="rpicore dev ps"),
    },
    "fishfeeder": {
        "schedule_enabled": F("Krmit automaticky"),
        "schedule_mode": F("Plán", choices=(("daily", "Každý den stejně"), ("cycle", "Cyklus dnů"))),
        "feed_times": F("Časy krmení", "třeba 07:15, 19:00"),
        "cycle_days": F("Dny cyklu", use="panel, Krmítko › Plán krmení"), "cycle_start": F("První den cyklu", "RRRR-MM-DD"),
        "cycles": F("Počet cyklů"), "pulse_on_ms": F("Pulz relé (ms)"), "gap_ms": F("Mezera mezi pulzy (ms)"), "pause_ms": F("Pauza po cyklu (ms)"),
        "relay_pin": F("Pin relé", _PIN), "relay_active_high": F("Relé spíná logická 1"),
    },
    "googlecast": {
        "auto_discover": F("Hledat zařízení samo"), "discovery_timeout": F("Jak dlouho hledat (s)"),
        "devices": F("Adresy zařízení", "když je hledání nenajde"),
        "cast_stream.enabled": F("Po startu vysílat"), "cast_stream.device_name": F("Název zařízení"), "cast_stream.stream_url": F("Adresa streamu"),
    },
    "media": {
        "volume": F("Hlasitost po startu", "0–100"), "autoplay_library": F("Po frontě pokračovat knihovnou"),
        "radio_stations": F("Rádia", use="rpicore media radio"),
        "mpd.enabled": F("Přehrávač"), "mpd.host": F("Server"), "mpd.port": F("Port"), "mpd.music_dir": F("Složka s hudbou", _DIR),
        "mpd.playlist_dir": F("Složka playlistů", _DIR), "mpd.conf_path": F("Soubor s nastavením MPD"),
        "spotify.enabled": F("Spotify Connect"), "spotify.name": F("Název zařízení"),
        "spotify.bitrate": F("Datový tok", choices=((96, "96 kb/s, úsporná"), (160, "160 kb/s, normální"), (320, "320 kb/s, velmi vysoká"))),
        "spotify.engine": F("Program", choices=(("official", "librespot"), ("mix", "neoficiální librespot (Mix)"), ("soloist", "Spotify Soloist")),
                            use="rpicore media spotify engine"),
        "spotify.mix_mode": F("Přechody (jen Mix)", use="rpicore media spotify engine"),
        "spotify.backend": F("Výstup librespotu"), "spotify.binary": F("Program librespot"), "spotify.mix_binary": F("Program librespot Mix"),
        "spotify.soloist.binary": F("Program"), "spotify.soloist.api_key": F("API klíč", use="panel, Média › Nastavení přehrávání"),
        "spotify.soloist.key_stored": F("API klíč je uložený", use="panel, Média › Nastavení přehrávání"),
        "spotify.soloist.ws_port": F("Port"), "spotify.soloist.cache_mb": F("Mezipaměť (MB)"), "spotify.soloist.volume": F("Hlasitost"),
        "usb_dac.enabled": F("Hrát přes DAC"), "usb_dac.card": F("Název karty", "prázdné = první karta na USB, seznam: rpicore media cards"),
        "usb_dac.device": F("Číslo zařízení na kartě"), "usb_dac.mixer": F("Ovladač hlasitosti"),
        "usb_dac.buffer_time": F("Vyrovnávací paměť (µs)", "0 = výchozí"), "usb_dac.period_time": F("Perioda (µs)", "0 = výchozí"),
        "cast_receiver.enabled": F("Přijímač"), "cast_receiver.name": F("Název"), "cast_receiver.port": F("Port"),
        "bluetooth.enabled": F("Hrát přes Bluetooth"), "bluetooth.mac": F("Adresa reproduktoru", "najde ji rpicore media bt scan"),
        "bluetooth.auto_connect": F("Připojovat samo"), "bluetooth.backend": F("Zvukový systém"),
        "bluetooth.sink_name": F("Název výstupu", "prázdné = automaticky"), "bluetooth.reconnect_interval": F("Zkoušet připojit každých (s)"),
        "bluetooth.receiver.enabled": F("Příjem z telefonu"), "bluetooth.receiver.name": F("Název pro telefony"),
        "bluetooth.receiver.pair_seconds": F("Jak dlouho jde párovat (s)"), "bluetooth.receiver.pause_mpd": F("Při příjmu ztišit přehrávač"),
        "bluetooth.receiver.poll_interval": F("Kontrolovat každých (s)"),
    },
    "network": {
        "pihole.enabled": F("Používat Pi-hole"), "pihole.web_password": F("Heslo Pi-hole", "pro statistiky"),
        "pihole.upstream_dns": F("Nadřazené DNS servery"), "pihole.blocklist_url": F("Adresa seznamu k blokování"), "pihole.interface": F("Rozhraní"),
        "vpn.enabled": F("VPN"), "vpn.interface": F("Rozhraní"), "vpn.port": F("Port"), "vpn.subnet": F("Podsíť"), "vpn.server_ip": F("IP serveru ve VPN"),
        "vpn.endpoint": F("Veřejná adresa", "IP nebo název, na který se klienti připojují"), "vpn.config_dir": F("Složka WireGuardu", _DIR),
        "vpn.peers": F("Klienti", use="rpicore net vpn"),
        "hotspot.enabled": F("Hotspot"), "hotspot.interface": F("Rozhraní"), "hotspot.ssid": F("Název sítě"), "hotspot.password": F("Heslo", "aspoň 8 znaků"),
        "hotspot.channel": F("Kanál"), "hotspot.ip": F("IP Pi v hotspotu"), "hotspot.dhcp_range": F("Rozsah adres"),
        "hotspot.dns": F("DNS pro klienty", "prázdné = Pi-hole, když je"),
    },
    "smarthome": {
        "history_size": F("Kolik hodnot si pamatovat"), "rules": F("Pravidla", use="rpicore home rule"),
        "ha.enabled": F("Home Assistant"), "ha.url": F("Adresa"), "ha.token": F("Token", "Long-lived access token"),
        "ha.poll_interval": F("Číst stavy každých (s)"), "ha.entities": F("Sledované entity", "třeba sensor.teplota, light.obyvak"),
        "sensors.enabled": F("Čidla"), "sensors.poll_interval": F("Měřit každých (s)"),
        "sensors.dht22.enabled": F("Čidlo"), "sensors.dht22.pin": F("Pin", _PIN),
        "sensors.bmp280.enabled": F("Čidlo"), "sensors.bmp280.i2c_address": F("Adresa I2C", choices=(("0x76", "0x76"), ("0x77", "0x77"))),
        "sensors.bmp280.i2c_bus": F("Sběrnice I2C"),
        "mqtt.enabled": F("MQTT"), "mqtt.host": F("Server"), "mqtt.port": F("Port"), "mqtt.prefix": F("Předpona témat"),
        "mqtt.username": F("Uživatel"), "mqtt.password": F("Heslo"),
    },
    "storage": {
        "default_mount_base": F("Kam připojovat disky", _DIR), "mounts": F("Zapamatované disky", use="rpicore storage"),
        "smb.enabled": F("Sdílení souborů"), "smb.workgroup": F("Pracovní skupina"), "smb.server_string": F("Popis serveru"),
        "smb.config_path": F("Soubor s nastavením Samby"), "smb.shares": F("Sdílené složky", use="rpicore storage share"),
    },
    "tailscale": {
        "advertise_exit": F("Nabízet jako výstupní uzel"), "accept_dns": F("Používat DNS z Tailscale"), "ssh": F("SSH přes Tailscale"),
    },
    "tunnel": {
        "backend": F("Služba", choices=(("cloudflare", "Cloudflare"), ("ngrok", "ngrok"), ("bore", "bore"))),
        "cloudflare.tunnel_name": F("Název tunelu"), "cloudflare.tunnel_id": F("ID tunelu"), "cloudflare.domain": F("Doména"),
        "cloudflare.credentials_file": F("Soubor s přihlašovacími údaji"), "cloudflare.config_path": F("Soubor s nastavením"),
        "cloudflare.routes": F("Zveřejněné služby", use="rpicore tunnel route"), "cloudflare.extra_ingress": F("Další pravidla", use="soubor config.yaml"),
        "cloudflare.access.enabled": F("Vyžadovat přihlášení"), "cloudflare.access.team": F("Tým"), "cloudflare.access.policy": F("Způsob přihlášení"),
        "ngrok.authtoken": F("Token"), "ngrok.port": F("Zveřejněný port"), "ngrok.region": F("Oblast"), "ngrok.subdomain": F("Subdoména"),
        "ngrok.config_path": F("Soubor s nastavením"),
        "bore.server": F("Server"), "bore.port": F("Zveřejněný port"), "bore.secret": F("Tajný klíč"),
        "auth.enabled": F("Chtít jméno a heslo", "u služeb bez vlastního přihlášení"), "auth.users": F("Uživatelé", use="rpicore tunnel login"),
    },
    "utility": {
        "monitor_interval": F("Měřit každých (s)"), "history_samples": F("Kolik měření si pamatovat"),
        "alert_cpu": F("Upozornit na procesor nad (%)"), "alert_ram": F("Upozornit na paměť nad (%)"), "alert_temp": F("Upozornit na teplotu nad (°C)"),
        "throttle.enabled": F("Hlídat zátěž"), "throttle.cpu_threshold": F("Procesor nad (%)"), "throttle.ram_threshold": F("Paměť nad (%)"),
        "throttle.temp_threshold": F("Teplota nad (°C)"), "throttle.auto_stop": F("Vypínat náročné moduly", "jinak jen upozorní"),
        "throttle.protected": F("Moduly, které se nevypínají"),
        "climate.enabled": F("Čidlo BME280 / BMP280"), "climate.bus": F("Sběrnice I2C"),
        "climate.address": F("Adresa", choices=(("0x76", "0x76"), ("0x77", "0x77"))), "climate.interval": F("Měřit každých (s)"),
        "climate.altitude_m": F("Nadmořská výška (m)", "pro přepočet tlaku na hladinu moře"),
        "jobs": F("Naplánované úlohy", use="rpicore job"),
    },
    "webui": {
        "wled_url": F("Adresa WLED", "prázdné = bez WLED, použije ji rozcestník i aplikace"),
        "host": F("Adresa, na které panel poslouchá"), "port": F("Port panelu"), "title": F("Název"),
        "password": F("Heslo", use="rpicore password"), "password_hash": F("Heslo RPIcore", use="rpicore password"),
        "gateway_password_hash": F("Heslo pro vstup z internetu", use="rpicore password --gateway"),
        "trusted_domains": F("Vlastní domácí domény"), "gateway": F("Vstup z internetu přes přihlášení", "rozcestník, Pi-hole a WLED"),
        "gateway_port": F("Port vstupu z internetu"),
    },
}

# These take a change over right away; the others offer a restart of the module.
LIVE = {"utility", "camera", "media", "fishfeeder", "webui"}
_RESTART = {"camera": ("device", "resolution", "fps", "stream_", "record", "segment_minutes", "preview_"),
            "media": ("mpd.", "usb_dac.", "bluetooth.", "cast_receiver.", "spotify."),
            "webui": ("host", "port", "gateway")}


def of(module: str, key: str) -> Field:
    if key.startswith("throttle.costs.") and module == "utility":
        return F(key.rpartition(".")[2], "čím víc, tím dřív se modul vypne")
    return FIELDS.get(module, {}).get(key) or _ON.get(key) or F(key.rpartition(".")[2])


def needs_restart(module: str, keys) -> bool:
    keys = [k for k in keys if k != "auto_start"]
    if module not in LIVE:
        return bool(keys)
    return any(k == p or k.startswith(p) and p[-1] in "._" for k in keys for p in _RESTART.get(module, ()))
