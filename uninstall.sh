#!/usr/bin/env bash
# RPIcore – interaktivní odinstalace
# Použití:  bash uninstall.sh        (sudo si vyžádá sám)
# Ptá se na všechno, co by mohlo smazat tvoje data. apt balíčky nechává (sdílí je i jiné programy).
set -e

if [ "$EUID" -ne 0 ]; then
    echo "  → Potřebuji root přístup, spouštím sudo..."
    exec sudo -E bash "$0" "$@"
fi

REAL_USER="${SUDO_USER:-$USER}"
REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6)
VENV_DIR="$REAL_HOME/.rpicore-venv"
CONFIG="$REAL_HOME/.config/rpicore"
DATA="$REAL_HOME/.local/share/rpicore"
RPICORE_DIR="$(cd "$(dirname "$0")" && pwd)"

G="\033[0;32m"; Y="\033[0;33m"; C="\033[0;36m"; N="\033[0m"
ok()  { echo -e "  ${G}✔${N}  $*"; }
inf() { echo -e "  ${C}→${N}  $*"; }
warn(){ echo -e "  ${Y}!${N}  $*"; }
hdr() { echo -e "\n${C}══════════════════════════════════════════════${N}"; echo -e "  $*"; echo -e "${C}══════════════════════════════════════════════${N}"; }
ask() {
    local msg="$1" def="${2:-n}" var hint
    [[ "$def" == "y" ]] && hint="A/n" || hint="a/N"
    read -rp "    $msg [$hint]: " var
    var="${var:-$def}"
    [[ "${var,,}" =~ ^(y|a|ano|yes)$ ]]
}
rmf() { [[ -e "$1" || -L "$1" ]] && rm -rf "$1" && ok "smazáno: $1" || true; }

# Složky nahrávek a snímků z configu (výchozí ~/recordings, ~/snapshots)
cfg_path() {
    local key="$1" def="$2" py="$VENV_DIR/bin/python" v
    [[ -x "$py" ]] || py=python3
    v=$("$py" -c "import yaml;c=yaml.safe_load(open('$CONFIG/config.yaml')) or {};print(((c.get('modules') or {}).get('camera') or {}).get('$key') or '')" 2>/dev/null || true)
    v="${v:-$def}"
    echo "${v/#\~/$REAL_HOME}"
}
REC_DIR=$(cfg_path record_dir "$REAL_HOME/recordings")
SNAP_DIR=$(cfg_path snapshot_dir "$REAL_HOME/snapshots")

hdr "⬡  RPIcore – odinstalace  (uživatel: $REAL_USER)"
echo "  Odstraní se služba, příkazy rpicore / reset_usb, Python venv a systémová"
echo "  nastavení profilu. Na config, data, nahrávky a tunely se zeptám zvlášť."
echo ""
ask "Pokračovat?" n || { echo "  Nic se nezměnilo."; exit 0; }

# ── [1] Služba ────────────────────────────────────────────────────────────────
hdr "[1] Služba"
systemctl stop rpicore 2>/dev/null && ok "služba zastavena" || true
systemctl disable rpicore 2>/dev/null && ok "autostart vypnut" || true
rmf /etc/systemd/system/rpicore.service
rmf /etc/systemd/system/rpicore.service.d
if [[ -f /etc/systemd/system/rpicore-cpu-performance.service ]]; then
    systemctl disable --now rpicore-cpu-performance 2>/dev/null || true
    rmf /etc/systemd/system/rpicore-cpu-performance.service
    inf "CPU governor se vrátí na výchozí po restartu Pi"
fi
if systemctl list-units --all --plain --no-legend 'rpicore-idle-restart*' 2>/dev/null | grep -q .; then
    systemctl stop rpicore-idle-restart 2>/dev/null || true
fi
rmf /usr/local/sbin/rpicore-restart-when-idle
if [[ -f /etc/systemd/journald.conf.d/rpicore.conf ]]; then
    rmf /etc/systemd/journald.conf.d/rpicore.conf
    systemctl restart systemd-journald 2>/dev/null || true
fi
systemctl daemon-reload
rmf /run/rpicore
rmf /etc/sysctl.d/99-rpicore.conf

# ── [2] Příkazy a programy ────────────────────────────────────────────────────
hdr "[2] Příkazy a programy"
rmf /usr/local/bin/rpicore
rmf /usr/local/bin/reset_usb
# rpifan / mytail jen když jsou to naše kopie (vlastní upravené verze zůstanou)
for t in rpifan mytail; do
    if [[ -f /usr/local/bin/$t ]] && cmp -s "$RPICORE_DIR/scripts/$t" /usr/local/bin/$t; then rmf /usr/local/bin/$t; fi
done
rmf /usr/local/lib/rpicore            # librespot-mix
rmf "$VENV_DIR"
rmf "$RPICORE_DIR/rpicore.egg-info"

# ── [3] Rozcestník na portu 80 (Pi-hole web) ──────────────────────────────────
if [[ -f /var/www/html/index.html ]] && grep -q "rpicore-portal" /var/www/html/index.html; then
    hdr "[3] Rozcestník"
    if ask "Smazat rozcestník RPIcore z /var/www/html (Pi-hole zůstane)?" y; then
        rmf /var/www/html/index.html
        rmf /var/www/html/rpicore-portal.js
        rmf /var/www/html/rpicore-icons
        rmf /var/www/html/admin/img/rpicore
    fi
fi
for f in /etc/lighttpd/conf-enabled/15-rpicore.conf /etc/lighttpd/conf-available/15-rpicore.conf \
         /etc/lighttpd/conf-enabled/99-rpicore-proxy.conf /etc/lighttpd/conf-available/99-rpicore-proxy.conf; do
    rmf "$f"
done

# ── [4] Spotify ───────────────────────────────────────────────────────────────
if systemctl is-enabled raspotify 2>/dev/null | grep -q masked; then
    hdr "[4] Spotify"
    inf "RPIcore zamaskoval službu raspotify (aby nevznikalo druhé Spotify zařízení)."
    if ask "Odmaskovat raspotify (Spotify Connect pak poběží samostatně)?" n; then
        systemctl unmask raspotify && ok "raspotify odmaskován (zapni: sudo systemctl enable --now raspotify)"
    fi
fi

# ── [5] Tvoje data ────────────────────────────────────────────────────────────
hdr "[5] Data"
if [[ -d "$CONFIG" ]]; then
    warn "Config obsahuje hesla, krmení, WiFi, VPN klienty, nastavení modulů."
    ask "Smazat config ($CONFIG)?" n && rmf "$CONFIG" || ok "config ponechán"
fi
if [[ -d "$DATA" ]]; then
    ask "Smazat logy a historii ($DATA)?" n && rmf "$DATA" || ok "data ponechána"
fi
for d in "$REC_DIR" "$SNAP_DIR"; do
    if [[ -d "$d" ]]; then
        size=$(du -sh "$d" 2>/dev/null | cut -f1)
        ask "Smazat záznamy kamery $d ($size)?" n && rmf "$d" || ok "ponecháno: $d"
    fi
done
if [[ -d "$REAL_HOME/.cloudflared" ]]; then
    ask "Smazat přihlášení Cloudflare tunelu ($REAL_HOME/.cloudflared)?" n && rmf "$REAL_HOME/.cloudflared" || true
fi

# ── Shrnutí ───────────────────────────────────────────────────────────────────
hdr "✔  RPIcore odinstalován"
echo ""
echo "  Ponecháno:"
echo "   • zdrojové soubory v $RPICORE_DIR (smaž složku ručně, pokud ji nechceš)"
echo "   • apt balíčky. Odebrání (jen pokud je nic jiného nepoužívá):"
echo "       sudo apt remove mpd samba hostapd dnsmasq wireguard bluez-tools"
grep -qs 'cma-64' /boot/firmware/config.txt /boot/config.txt && \
echo "   • GPU paměť 64 MB v config.txt (záloha config.txt.bak-rpicore-*), Pi-hole, Tailscale"
echo "   • /etc/modprobe.d/rpicore-usb-audio.conf (pořadí zvukových karet), pokud existuje"
echo ""
