# rpicore — kompletní setup & usage guide

## 1. Instalace

```bash
# rozbal zip
sudo apt install -y unzip
unzip rpicore_full.zip
cd rpicore

# nainstaluj vše (apt + venv + rpicore command)
bash install.sh
```

Po instalaci máš příkaz `rpicore` dostupný odkudkoli.

---

## 2. První spuštění

```bash
rpicore serve
```

Tím se spustí rpicore jako blokující proces — naloaduje všechny moduly s `auto_start: true`
(výchozí: `utility` + `webui`) a drží je naživu.

Výstup:
```
  ⬡  rpicore running
  Web dashboard : http://<pi-ip>:8888
  Loaded modules: ['utility', 'webui']
  Press Ctrl+C to stop.
```

Otevři v browseru `http://<IP tvého Pi>:8888` — měl bys vidět dashboard.

### Zjisti IP Pi:
```bash
hostname -I
# nebo
ip a | grep "inet " | grep -v 127
```

---

## 3. Web dashboard

Dashboard se automaticky refreshuje každé 3 sekundy.

| Sekce | Co dělá |
|---|---|
| CPU / Temp / RAM / Disk | live stats s barevnými bary |
| Resource Alert | varování když je Pi přetížené |
| Modules | seznam modulů s tlačítky start/stop/auto |

**Tlačítka:**
- `start` — spustí modul (pokud je loaded)
- `stop` — zastaví modul
- `enable auto` — modul se spustí automaticky při příštím `rpicore serve`
- `disable auto` — zruší autostart

---

## 4. CLI příkazy

### Základní
```bash
rpicore serve              # spustit daemon + web dashboard (hlavní příkaz)
rpicore serve --no-web     # bez web dashboardu
rpicore monitor            # live terminal stats (Ctrl+C pro exit)
rpicore status             # snapshot stavu všech modulů
rpicore status utility     # detail jednoho modulu
rpicore list               # všechny dostupné moduly
rpicore logs               # posledních 50 řádků logu
rpicore logs -f            # tail -f live log
```

### Moduly
```bash
rpicore enable  <modul>    # načti + spusť + nastav auto_start=true
rpicore disable <modul>    # zastav + auto_start=false
rpicore start   <modul>    # spusť (musí být loaded)
rpicore stop    <modul>    # zastav
rpicore restart <modul>    # stop → start
rpicore install <modul>    # pouze načti do manageru (nestaruje)
rpicore remove  <modul>    # vyloď z manageru
```

### Konfigurace
```bash
rpicore config <modul>              # zobraz veškerý config modulu
rpicore config <modul> <key>        # zobraz jednu hodnotu
rpicore config <modul> <key> <val>  # nastav hodnotu (uloží se do ~/.config/rpicore/config.yaml)
```

### Interaktivní shell (pokud nechceš psát rpicore před každým příkazem)
```bash
rpicore shell
# → rpicore »  enable camera
# → rpicore »  config camera stream_port 8080
# → rpicore »  status
# → rpicore »  exit
```

---

## 5. Dostupné moduly a co dělají

| Modul | Co dělá | auto_start |
|---|---|---|
| `utility` | CPU/RAM/temp monitoring + cron + throttle advisor | ✅ ano |
| `webui` | Web dashboard na portu 8888 | ✅ ano |
| `network` | DNS adblock + WireGuard VPN + WiFi hotspot | ❌ manuálně |
| `camera` | MJPEG stream + motion detection + recording | ❌ manuálně |
| `media` | MPD přehrávač + rádio + Spotify + BT reprák | ❌ manuálně |
| `storage` | Samba NAS + mount externích disků | ❌ manuálně |
| `automation` | GPIO ovládání + IF/THEN pravidla | ❌ manuálně |
| `smarthome` | Home Assistant API + senzory + MQTT | ❌ manuálně |
| `dev` | HTTP file server + script runner + webhook | ❌ manuálně |
| `tunnel` | Cloudflare Tunnel / ngrok (veřejný přístup) | ❌ manuálně |

---

## 6. Příklady použití

### Zapnutí kamery + streamu
```bash
rpicore enable camera
# stream: http://<pi-ip>:8080/stream
```

### Zapnutí NAS (Samba)
```bash
rpicore enable storage
rpicore shell
» config storage smb.enabled true
» storage share add "media" "/mnt/rpicore/media"
» storage user add pi tajneheslo
» restart storage
```

### Přehrávač s Bluetooth reprákem
```bash
rpicore enable media
rpicore shell
» media bt scan                          # najdi MAC adresu repráku
» media bt pair AA:BB:CC:DD:EE:FF
» config media bluetooth.enabled true
» config media bluetooth.mac AA:BB:CC:DD:EE:FF
» restart media
» media radio play "Radio Paradise"
» media volume 70
```

### USB DAC
```bash
rpicore shell
» media cards                            # zjisti název karty (aplay -l)
» config media usb_dac.enabled true
» config media usb_dac.card "DAC"        # nebo "UA25", "USB" atd.
» restart media
```

### Cloudflare Tunnel (veřejný přístup bez routeru)
```bash
rpicore enable tunnel
rpicore shell
» tunnel cf-login                        # jednou, otevře odkaz do browseru
» tunnel cf-create mujpi
» tunnel cf-dns home.tvoje.ddns.net      # nebo vlastní doména
» tunnel route add camera /stream 8080
» tunnel route add files /files 8000
» restart tunnel
```

### Live monitoring v terminálu
```bash
rpicore monitor
# zobrazí live stats, překresluje se na místě
# Ctrl+C pro exit
```

### Smart throttle — auto-zastavení přetížených modulů
```bash
# jen varování (výchozí)
rpicore config utility throttle.auto_stop false

# skutečné auto-zastavení
rpicore config utility throttle.auto_stop true

# změna prahu teploty
rpicore config utility throttle.temp_threshold 75
```

---

## 7. Autostart jako systemd service

```bash
# nainstalovat a zapnout (udělá i install.sh automaticky)
sudo systemctl enable --now rpicore

# zkontrolovat stav
sudo systemctl status rpicore

# live logy
sudo journalctl -u rpicore -f

# restart
sudo systemctl restart rpicore
```

Service běží jako `rpicore serve` — při bootu Pi se automaticky spustí
všechny moduly s `auto_start: true`.

---

## 8. Konfigurace (kde se co ukládá)

| Soubor | Co obsahuje |
|---|---|
| `config/default.yaml` | výchozí hodnoty (neměň přímo) |
| `~/.config/rpicore/config.yaml` | tvoje overrides (vytvoří se automaticky při `rpicore config ...`) |
| `~/.local/share/rpicore/logs/rpicore.log` | rotující log (5 MB × 3) |

Ruční editace konfigurace:
```bash
nano ~/.config/rpicore/config.yaml
# pak restart
sudo systemctl restart rpicore
# nebo manuálně:
rpicore serve
```

---

## 9. Debugging

```bash
# verbose mode — ukazuje DEBUG logy
rpicore --verbose serve

# zkontroluj co běží na portě
sudo ss -tlnp | grep 8888

# zkontroluj jestli webui odpovídá
curl http://localhost:8888/api/status

# zkontroluj logy konkrétního modulu
rpicore logs -f | grep webui
```

### Časté problémy

**Dashboard se nezobrazí:**
```bash
# zkontroluj jestli serve běží a webui je loaded
rpicore status webui

# zkontroluj port
sudo ss -tlnp | grep 8888

# zkus přímo z Pi
curl http://localhost:8888

# firewall?
sudo ufw allow 8888/tcp   # pokud máš ufw
```

**Modul se nespustí:**
```bash
rpicore --verbose start <modul>
# nebo
rpicore logs -f
```

**Po restartu Pi moduly neběží:**
```bash
# buď přidej do systemd
sudo systemctl enable rpicore

# nebo zkontroluj auto_start
rpicore config <modul> auto_start   # musí být true
```
