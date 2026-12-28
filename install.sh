#!/usr/bin/env bash
# RPIcore – interaktivní instalátor (Raspberry Pi OS / Debian 12–13, arm64)
# Použití:  bash install.sh        (sudo si vyžádá sám)
#
# Dva profily, jeden kód:
#   lite   – Pi Zero 2 W, Pi 3 a slabší: stabilita, málo RAM/CPU (limity služby, menší kamera)
#   smooth – Pi 4 / Pi 5: plynulost (720p/30 fps náhled, rychlejší UI, vyšší priorita služby)
set -e

# ── Root – automaticky přes sudo ──────────────────────────────────────────────
if [ "$EUID" -ne 0 ]; then
    echo "  → Potřebuji root přístup, spouštím sudo..."
    exec sudo -E bash "$0" "$@"
fi

REAL_USER="${SUDO_USER:-$USER}"
REAL_HOME=$(getent passwd "$REAL_USER" | cut -d: -f6)
VENV_DIR="$REAL_HOME/.rpicore-venv"
RPICORE_DIR="$(cd "$(dirname "$0")" && pwd)"
USER_CFG="$REAL_HOME/.config/rpicore/config.yaml"
SERVICE=/etc/systemd/system/rpicore.service
DROPIN_DIR=/etc/systemd/system/rpicore.service.d
DROPIN="$DROPIN_DIR/10-profile.conf"
GOV_UNIT=/etc/systemd/system/rpicore-cpu-performance.service
JOURNAL_CONF=/etc/systemd/journald.conf.d/rpicore.conf

# ── Výstup ────────────────────────────────────────────────────────────────────
G="\033[0;32m"; Y="\033[0;33m"; C="\033[0;36m"; R="\033[0;31m"; B="\033[1m"; N="\033[0m"
ok()  { echo -e "  ${G}✔${N}  $*"; }
inf() { echo -e "  ${C}→${N}  $*"; }
warn(){ echo -e "  ${Y}!${N}  $*"; }
err() { echo -e "  ${R}✘${N}  $*"; }
hdr() { echo -e "\n${C}══════════════════════════════════════════════${N}"; echo -e "  $*"; echo -e "${C}══════════════════════════════════════════════${N}"; }
run_as_user() { sudo -u "$REAL_USER" bash -c "$1"; }
FAILED=()                                    # co se nepovedlo, vypíše se na konci
fail() { warn "$*"; FAILED+=("$*"); }
fetch() {   # fetch <adresa> <cíl>  – program z internetu; po nepovedeném stažení nezůstane prázdný soubor
    local t; t=$(mktemp)
    if curl -fsSL --retry 2 -o "$t" "$1" && [[ -s "$t" ]] && install -m 755 "$t" "$2"; then rm -f "$t"; return 0; fi
    rm -f "$t"; fail "Stažení selhalo: $1"; return 1
}
ask() {   # ask "otázka" y|n  → návratový kód 0 = ano
    local msg="$1" def="${2:-y}" var hint
    [[ "$def" == "y" ]] && hint="A/n" || hint="a/N"
    read -rp "    $msg [$hint]: " var
    var="${var:-$def}"
    [[ "${var,,}" =~ ^(y|a|ano|yes)$ ]]
}

# ── Detekce hardwaru → doporučený profil ──────────────────────────────────────
MODEL=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo "neznámý model")
MEM_MB=$(( $(awk '/MemTotal/{print $2}' /proc/meminfo) / 1024 ))
CORES=$(nproc)
# ("Raspberry Pi Model …" bez čísla je první generace)
if [[ "$MODEL" =~ Zero|"Pi 3"|"Pi 2"|"Pi Model" ]] || (( MEM_MB < 1500 )); then
    REC_PROFILE=lite
else
    REC_PROFILE=smooth
fi
CUR_PROFILE=$(sed -n 's/^Environment=RPICORE_PROFILE=//p' "$DROPIN" 2>/dev/null || true)

# Python s PyYAML: venv, jinak systémový
PY="$VENV_DIR/bin/python"; [[ -x "$PY" ]] || PY=python3

hdr "⬡  RPIcore instalátor  (uživatel: $REAL_USER)"
echo "  Zařízení:  $MODEL"
echo "  RAM:       ${MEM_MB} MB · jader: $CORES"
echo "  Složka:    $RPICORE_DIR"
[[ -n "$CUR_PROFILE" ]] && echo "  Profil:    $CUR_PROFILE (nainstalovaný)"
echo ""

# ── Režim ─────────────────────────────────────────────────────────────────────
echo "  Co chceš udělat?"
echo "   1) Instalovat / aktualizovat RPIcore"
echo "   2) Ověřit stávající instalaci (nic nemění)"
echo "   3) Jen závislosti (apt + pip)"
echo "   4) Jen změnit profil (lite ↔ smooth)"
echo ""
read -rp "  Volba [1-4, výchozí 1]: " MODE_CHOICE
MODE_CHOICE="${MODE_CHOICE:-1}"
VERIFY_ONLY=false; DEPS_ONLY=false; PROFILE_ONLY=false
case "$MODE_CHOICE" in
    2) VERIFY_ONLY=true ;;
    3) DEPS_ONLY=true ;;
    4) PROFILE_ONLY=true ;;
esac

# ── Profil ────────────────────────────────────────────────────────────────────
choose_profile() {
    local def="${CUR_PROFILE:-$REC_PROFILE}" p ans
    echo ""
    echo -e "  ${B}Profil výkonu${N}  (doporučeno pro toto zařízení: ${B}$REC_PROFILE${N})"
    echo "   1) lite   – Pi Zero 2 W / Pi 3: stabilita a úspora RAM"
    echo "              kamera 640×480, náhled 15 fps, UI 4 s, služba max 180 MB / 2 jádra"
    echo "   2) smooth – Pi 4 / Pi 5: plynulost"
    echo "              kamera 1280×720, náhled 30 fps, UI 1,5 s, vyšší priorita služby"
    [[ "$def" == "lite" ]] && p=1 || p=2
    read -rp "  Volba [1/2, výchozí $p]: " ans
    ans="${ans:-$p}"
    [[ "$ans" == "1" ]] && PROFILE=lite || PROFILE=smooth
    if [[ "$PROFILE" == "smooth" && "$REC_PROFILE" == "lite" ]]; then
        warn "Profil smooth na tomhle zařízení (${MEM_MB} MB RAM) může Pi přetížit."
        warn "Na Pi Zero 2 W kamera v 720p zamrazila celé Pi."
        ask "Opravdu použít smooth?" n || PROFILE=lite
    fi
    ok "Profil: $PROFILE"
}

# Klíče profilu, které uživatelský config přebíjí jinou hodnotou ("klíč  config → profil")
profile_overrides() {
    "$PY" - "$RPICORE_DIR/config/profiles/$PROFILE.yaml" "$USER_CFG" << 'EOF' 2>/dev/null || true
import sys, yaml
prof = yaml.safe_load(open(sys.argv[1])) or {}
user = yaml.safe_load(open(sys.argv[2])) or {}
def walk(p, u, path):
    for k, v in p.items():
        if not isinstance(u, dict) or k not in u:
            continue
        if isinstance(v, dict):
            walk(v, u[k], path + [k])
        elif u[k] != v:
            print(f"{'.'.join(path + [k])}  {u[k]} → {v}")
walk(prof.get("modules", {}), user.get("modules", {}), [])
EOF
}

# Odebere klíče (camera.resolution …) z modules.* v uživatelském configu (se zálohou).
# Služba musí stát, jinak by config při ukládání přepsala.
reset_keys() {
    systemctl stop rpicore 2>/dev/null || true
    cp "$USER_CFG" "$USER_CFG.bak-$(date +%Y%m%d-%H%M%S)"
    if "$PY" - "$USER_CFG" "$@" << 'EOF'
import sys, yaml
path, keys = sys.argv[1], sys.argv[2:]
cfg = yaml.safe_load(open(path)) or {}
for k in keys:
    node, parts = cfg.get("modules", {}), k.split(".")
    for p in parts[:-1]:
        node = node.get(p, {}) if isinstance(node, dict) else {}
    if isinstance(node, dict):
        node.pop(parts[-1], None)
yaml.safe_dump(cfg, open(path, "w"), default_flow_style=False, allow_unicode=True)
EOF
    then ok "Config upraven (záloha vedle souboru)"; else warn "Úprava configu selhala"; fi
}

apply_profile() {
    hdr "[Profil] $PROFILE"
    mkdir -p "$DROPIN_DIR"
    if [[ "$PROFILE" == "lite" ]]; then
        cat > "$DROPIN" << 'EOF'
# RPIcore – profil lite (Pi Zero 2 W / Pi 3). Generuje install.sh.
[Service]
Environment=RPICORE_PROFILE=lite
# Strop pro službu i její potomky (Spotify, ffmpeg): max 2 ze 4 jader, zbytek pro systém.
# (75 % jednoho jádra škrtilo přehrávání Spotify – sekalo.)
MemoryMax=180M
CPUQuota=200%
EOF
    else
        cat > "$DROPIN" << 'EOF'
# RPIcore – profil smooth (Pi 4 / Pi 5). Generuje install.sh.
[Service]
Environment=RPICORE_PROFILE=smooth
# Bez tvrdých stropů, vyšší priorita CPU i disku → plynulý stream, UI a hudba i při zátěži.
MemoryMax=1G
CPUQuota=
Nice=-5
CPUWeight=200
IOWeight=200
EOF
    fi
    ok "Služba: $DROPIN"

    if [[ "$PROFILE" == "lite" ]]; then
        # Méně zápisů na SD kartu a víc volné RAM
        mkdir -p "$(dirname "$JOURNAL_CONF")"
        printf '[Journal]\nSystemMaxUse=50M\nRuntimeMaxUse=20M\n' > "$JOURNAL_CONF"
        systemctl restart systemd-journald 2>/dev/null || true
        ok "journald omezen na 50 MB"
        # Swappiness podle typu swapu. Se zram (komprimovaná RAM, výchozí na
        # Raspberry Pi OS trixie) je odkládání levné: vysoká hodnota drží kód
        # programů v RAM, nízká by ho zahazovala a četla znovu z SD karty
        # (to sekalo Spotify). Bez zram swap míří na SD kartu, takže nízká.
        local swp=10
        grep -q '^/dev/zram' /proc/swaps 2>/dev/null && swp=150
        printf 'vm.swappiness=%s\n' "$swp" > /etc/sysctl.d/99-rpicore.conf
        sysctl -q -p /etc/sysctl.d/99-rpicore.conf && ok "vm.swappiness=$swp"
        # GPU paměť (CMA): výchozích 256 MB je na 512MB desce polovina RAM
        local cfgtxt=/boot/firmware/config.txt
        [[ -f $cfgtxt ]] || cfgtxt=/boot/config.txt
        if [[ -f $cfgtxt ]] && grep -qx 'dtoverlay=vc4-kms-v3d' "$cfgtxt"; then
            echo ""
            inf "config.txt rezervuje pro GPU 256 MB RAM (dtoverlay=vc4-kms-v3d)."
            if ask "Zmenšit na 64 MB (víc RAM pro RPIcore, projeví se po restartu Pi)?" y; then
                cp "$cfgtxt" "$cfgtxt.bak-rpicore-$(date +%Y%m%d)"
                sed -i 's/^dtoverlay=vc4-kms-v3d$/dtoverlay=vc4-kms-v3d,cma-64/' "$cfgtxt"
                ok "CMA 64 MB (záloha $cfgtxt.bak-rpicore-*) – restartuj Pi"
                NEED_REBOOT=true
            fi
        fi
        if [[ -f "$GOV_UNIT" ]]; then
            systemctl disable --now rpicore-cpu-performance 2>/dev/null || true
            rm -f "$GOV_UNIT"
            ok "CPU governor 'performance' vypnut (lite šetří teplotu)"
        fi
        # Kamera v uživatelském configu na 720p? Na slabém Pi to zamrazí celé Pi.
        if [[ -f "$USER_CFG" ]] && grep -Eq 'resolution:.*1280|^ *- 1280$' "$USER_CFG"; then
            warn "Uživatelský config má kameru v 1280×720 – na slabém Pi to zamrazí celé Pi."
            ask "Odebrat rozlišení z configu (použije se 640×480 z profilu)?" y && reset_keys camera.resolution
        fi
    else
        if [[ -f "$JOURNAL_CONF" ]]; then rm -f "$JOURNAL_CONF"; systemctl restart systemd-journald 2>/dev/null || true; fi
        echo ""
        inf "CPU governor 'performance' drží procesor na plném taktu → žádné zasekávání"
        inf "při náběhu zátěže, ale Pi víc hřeje (Pi 5 potřebuje chladič)."
        if ask "Zapnout governor performance?" y; then
            cat > "$GOV_UNIT" << 'EOF'
[Unit]
Description=RPIcore: CPU governor performance (profil smooth)
After=multi-user.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'for g in /sys/devices/system/cpu/cpufreq/policy*/scaling_governor; do echo performance > "$g"; done'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
            systemctl daemon-reload
            systemctl enable --now rpicore-cpu-performance >/dev/null 2>&1 && ok "Governor performance zapnut"
        elif [[ -f "$GOV_UNIT" ]]; then
            systemctl disable --now rpicore-cpu-performance 2>/dev/null || true
            rm -f "$GOV_UNIT"
        fi
    fi

    # Hodnoty z uživatelského configu mají přednost před profilem (starší RPIcore
    # ukládal celý config, takže tam můžou být i výchozí hodnoty). Nabídnout odstranění.
    if [[ -f "$USER_CFG" ]]; then
        local keys
        keys=$(profile_overrides)
        if [[ -n "$keys" ]]; then
            echo ""
            inf "Tyhle hodnoty máš v uživatelském configu a mají přednost před profilem:"
            echo "$keys" | sed 's/^/        /'
            if ask "Použít místo nich hodnoty profilu $PROFILE?" n; then
                # shellcheck disable=SC2046
                reset_keys $(echo "$keys" | awk '{print $1}')
            fi
        fi
    fi
    systemctl daemon-reload
}

NEED_REBOOT=false

# ── Jen změna profilu ─────────────────────────────────────────────────────────
if $PROFILE_ONLY; then
    [[ -f "$SERVICE" ]] || { err "RPIcore není nainstalovaný – zvol 1)"; exit 1; }
    choose_profile
    apply_profile
    systemctl restart rpicore && ok "RPIcore restartován s profilem $PROFILE"
    $NEED_REBOOT && inf "Restartuj Pi kvůli změně GPU paměti:  sudo reboot"
    exit 0
fi

# ── Výběr komponent ───────────────────────────────────────────────────────────
if ! $VERIFY_ONLY; then
    $DEPS_ONLY || choose_profile
    echo ""
    echo "  Které komponenty nainstalovat? (Enter = výchozí)"
    echo ""
    ask "Pi-hole (blokování reklam v DNS)"              n && INST_PIHOLE=true || INST_PIHOLE=false
    ask "cloudflared (Cloudflare tunel)"                n && INST_CF=true     || INST_CF=false
    ask "WireGuard VPN"                                 y && INST_WG=true     || INST_WG=false
    ask "MPD + zvuk (USB DAC / Bluetooth)"              y && INST_AUDIO=true  || INST_AUDIO=false
    ask "Spotify Connect (librespot / raspotify)"       n && INST_SPOT=true   || INST_SPOT=false
    INST_SOLOIST=false
    if $INST_SPOT; then
        ask "  + Spotify Soloist (oficiální klient od Spotify, potřebuje API klíč)" n && INST_SOLOIST=true
    fi
    INST_MIX=false
    if $INST_SPOT && [[ -f "$RPICORE_DIR/extras/librespot-mix" && "$(uname -m)" == "aarch64" ]]; then
        ask "  + neoficiální librespot se Spotify Mix přechody (experimentální)" n && INST_MIX=true
    fi
    ask "Google Home / Cast (pychromecast + go2rtc)"    n && INST_CAST=true   || INST_CAST=false
    ask "Kamera (ffmpeg, v4l-utils)"                    y && INST_CAM=true    || INST_CAM=false
    echo ""
else
    INST_PIHOLE=false; INST_CF=false; INST_WG=true; INST_AUDIO=true; INST_SPOT=false; INST_MIX=false; INST_SOLOIST=false; INST_CAST=false; INST_CAM=true
fi

# ── [1] Systémové balíčky ─────────────────────────────────────────────────────
hdr "[1] Systémové balíčky"
PKGS=(python3-full python3-venv python3-psutil python3-smbus2 python3-gpiozero python3-lgpio python3-yaml
      curl wget git util-linux i2c-tools samba samba-common-bin hostapd dnsmasq)
$INST_AUDIO && PKGS+=(alsa-utils bluez bluez-tools mpd pipewire pipewire-pulse wireplumber libspa-0.2-bluetooth)
$INST_WG    && PKGS+=(wireguard)
$INST_CAM   && PKGS+=(ffmpeg v4l-utils)

if $VERIFY_ONLY; then
    for pkg in "${PKGS[@]}"; do dpkg -s "$pkg" &>/dev/null && ok "$pkg" || warn "$pkg chybí"; done
else
    apt-get update -qq || warn "Seznam balíčků se nepodařilo aktualizovat (je Pi připojené k internetu?)"
    if apt-get install -y -qq "${PKGS[@]}" >/dev/null; then
        ok "Balíčky nainstalovány"
    else
        # jeden balíček, který systém nemá, zastaví instalaci všech – zkusit po jednom
        inf "Zkouším balíčky po jednom…"
        MISSING=()
        for pkg in "${PKGS[@]}"; do apt-get install -y -qq "$pkg" &>/dev/null || MISSING+=("$pkg"); done
        if (( ${#MISSING[@]} )); then fail "Nenainstalované balíčky: ${MISSING[*]}  (podrobnosti: sudo apt install ${MISSING[*]})"
        else ok "Balíčky nainstalovány"; fi
    fi
    # dnsmasq je potřeba jen pro hotspot (RPIcore si ho spustí sám).
    # Zapnutý by při startu obsadil port 53 a Pi-hole by nenastartoval.
    systemctl disable --now dnsmasq &>/dev/null && ok "dnsmasq vypnut (port 53 pro Pi-hole)" || true
fi

# ── [2] Pi-hole ───────────────────────────────────────────────────────────────
if $INST_PIHOLE; then
    hdr "[2] Pi-hole"
    if command -v pihole &>/dev/null; then
        ok "Pi-hole už je nainstalovaný"
    else
        warn "Instalátor Pi-hole je interaktivní – postupuj podle průvodce."
        warn "Dialog 'Static IP' → Continue (Tailscale dává stabilní adresu)"
        echo ""
        curl -sSL https://install.pi-hole.net | bash || true
        command -v pihole &>/dev/null && ok "Pi-hole nainstalován" || fail "Pi-hole se nenainstaloval"
    fi
fi

# ── [3] cloudflared ───────────────────────────────────────────────────────────
if $INST_CF; then
    hdr "[3] cloudflared"
    if command -v cloudflared &>/dev/null; then
        ok "cloudflared už je nainstalovaný"
    else
        [[ "$(uname -m)" == "aarch64" ]] && CF_BIN="cloudflared-linux-arm64" || CF_BIN="cloudflared-linux-arm"
        fetch "https://github.com/cloudflare/cloudflared/releases/latest/download/$CF_BIN" /usr/local/bin/cloudflared \
            && ok "cloudflared nainstalován" || true
    fi
fi

# ── [4] Spotify Connect ───────────────────────────────────────────────────────
if $INST_SPOT; then
    hdr "[4] Spotify Connect"
    if command -v librespot &>/dev/null; then
        ok "librespot už je nainstalovaný ($(librespot --version 2>/dev/null | head -1))"
    else
        curl -sL https://dtcooper.github.io/raspotify/install.sh | bash || true
        command -v librespot &>/dev/null && ok "raspotify (librespot) nainstalován" || fail "raspotify (librespot) se nenainstaloval"
    fi
    # RPIcore spouští librespot sám – služba raspotify by vytvořila druhé zařízení
    systemctl disable --now raspotify &>/dev/null || true
    systemctl mask raspotify &>/dev/null && ok "služba raspotify zamaskována (librespot spouští RPIcore)" || true
    if $INST_SOLOIST; then
        # Stahuje se přímo od Spotify (nesmí se šířit dál). Build platí 90 dní –
        # aktualizace: WebUI › Média › Spotify Connect › Aktualizovat Soloist.
        case "$(uname -m)" in aarch64) SA=arm64 ;; armv7l) SA=arm32 ;; x86_64) SA=x86_64 ;; *) SA="" ;; esac
        if [[ -n "$SA" ]]; then
            T=$(mktemp -d)
            if curl -fsSL -o "$T/soloist.tar.gz" "https://soloist-builds.spotifycdn.com/soloist_release_${SA}.tar.gz" \
               && tar -xzf "$T/soloist.tar.gz" -C "$T" && [[ -x "$T/soloist" ]]; then
                install -D -m 755 "$T/soloist" /usr/local/lib/rpicore/soloist
                ok "Spotify Soloist → /usr/local/lib/rpicore/soloist ($(/usr/local/lib/rpicore/soloist --version 2>/dev/null | head -1))"
                inf "API klíč: developer.spotify.com › Dashboard › Spotify Soloist API Key → vlož ho ve WebUI › Média"
            else
                fail "Stažení Spotify Soloist selhalo"
            fi
            rm -rf "$T"
        else
            warn "Spotify Soloist nemá build pro $(uname -m)"
        fi
    fi
    if $INST_MIX; then
        install -D -m 755 "$RPICORE_DIR/extras/librespot-mix" /usr/local/lib/rpicore/librespot-mix
        ok "librespot-mix → /usr/local/lib/rpicore/ (přepínač ve WebUI › Média › Spotify Connect)"
    fi
fi

# ── [5] Google Home / Cast ────────────────────────────────────────────────────
if $INST_CAST; then
    hdr "[5] Google Home / Cast"
    if [[ -s /usr/local/bin/go2rtc ]]; then          # prázdný soubor = dřívější nepovedené stažení
        ok "go2rtc už je nainstalovaný"
    else
        [[ "$(uname -m)" == "aarch64" ]] && G2R="go2rtc_linux_arm64" || G2R="go2rtc_linux_arm"
        fetch "https://github.com/AlexxIT/go2rtc/releases/latest/download/$G2R" /usr/local/bin/go2rtc \
            && ok "go2rtc nainstalován" || true
    fi
fi

# ── [6] Python venv ───────────────────────────────────────────────────────────
hdr "[6] Python venv"
if $VERIFY_ONLY; then
    [[ -x "$VENV_DIR/bin/python" ]] && ok "venv existuje ($VENV_DIR)" || warn "venv chybí"
else
    run_as_user "python3 -m venv --system-site-packages '$VENV_DIR'"
    "$VENV_DIR/bin/pip" install -q --upgrade pip
    "$VENV_DIR/bin/pip" install -q click pyyaml psutil "passlib[bcrypt]" paho-mqtt
    if $INST_CAST; then
        "$VENV_DIR/bin/pip" install -q pychromecast zeroconf && ok "pychromecast nainstalován" || fail "pychromecast se nenainstaloval"
    fi
    ok "Python venv připraven ($VENV_DIR)"
    PY="$VENV_DIR/bin/python"
fi
show_failed() {
    (( ${#FAILED[@]} )) || return 0
    echo ""
    err "Nepovedlo se (spusť instalátor znovu, až bude internet v pořádku):"
    printf '        • %s\n' "${FAILED[@]}"
}
if $DEPS_ONLY; then
    if (( ${#FAILED[@]} )); then hdr "!  Závislosti nainstalované jen částečně"; show_failed; exit 1; fi
    hdr "✔  Závislosti hotové"; exit 0
fi

# ── [7] RPIcore ───────────────────────────────────────────────────────────────
hdr "[7] RPIcore"
if $VERIFY_ONLY; then
    command -v rpicore   &>/dev/null && ok "příkaz rpicore"   || warn "příkaz rpicore chybí"
    command -v reset_usb &>/dev/null && ok "příkaz reset_usb" || warn "příkaz reset_usb chybí"
    for t in rpifan mytail; do command -v $t &>/dev/null && ok "příkaz $t" || inf "příkaz $t chybí (volitelný)"; done
else
    rm -rf "$RPICORE_DIR/rpicore.egg-info" 2>/dev/null || true
    run_as_user "'$VENV_DIR/bin/pip' install -q -e '$RPICORE_DIR'"
    cat > /usr/local/bin/rpicore << WRAPPER
#!/usr/bin/env bash
exec "$VENV_DIR/bin/python" -m rpicore.main "\$@"
WRAPPER
    chmod +x /usr/local/bin/rpicore
    ok "příkaz rpicore"
    install -m 755 "$RPICORE_DIR/scripts/reset_usb" /usr/local/bin/reset_usb
    ok "příkaz reset_usb (oprava USB DAC)"
    # rpifan (ruční ovládání ventilátoru) a mytail (přepínače Tailscale) – jen když chybí,
    # vlastní upravené verze se nepřepisují
    for t in rpifan mytail; do
        if [[ -e /usr/local/bin/$t ]]; then inf "příkaz $t už existuje – ponechán"
        else install -m 755 "$RPICORE_DIR/scripts/$t" /usr/local/bin/$t && ok "příkaz $t"; fi
    done
fi

# ── [8] systemd služba ────────────────────────────────────────────────────────
if $VERIFY_ONLY; then
    hdr "[8] Služba"
    systemctl is-active  --quiet rpicore && ok "rpicore BĚŽÍ"      || warn "rpicore neběží"
    systemctl is-enabled --quiet rpicore && ok "autostart zapnutý" || warn "autostart vypnutý"
    if [[ -n "$CUR_PROFILE" ]]; then ok "profil $CUR_PROFILE (doporučený: $REC_PROFILE)"
    else warn "profil není nastavený (použije se lite) – spusť install.sh → 4)"; fi
    [[ -f "$GOV_UNIT" ]] && ok "CPU governor performance" || true
    exit 0
fi

hdr "[8] systemd služba"
cat > "$SERVICE" << UNIT
[Unit]
Description=RPIcore home server
After=network-online.target bluetooth.target sound.target
Wants=network-online.target

[Service]
Type=simple
User=root
Environment=HOME=$REAL_HOME
Environment=RPICORE_USER=$REAL_USER
WorkingDirectory=$REAL_HOME
ExecStart=/usr/local/bin/rpicore serve
# SIGTERM only to rpicore itself: it stops its ffmpeg, Spotify and Bluetooth helpers in order
KillMode=mixed
TimeoutStopSec=40
Restart=on-failure
RestartSec=10s
TimeoutStartSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT
ok "Služba: $SERVICE (limity a priorita jsou v profilu)"
apply_profile
systemctl enable rpicore >/dev/null 2>&1
systemctl restart rpicore
sleep 3
if systemctl is-active --quiet rpicore; then
    ok "RPIcore běží (autostart zapnutý)"
else
    warn "Služba se nespustila – zkontroluj: journalctl -u rpicore -n 30"
fi

# ── [9] Bez uspávání ──────────────────────────────────────────────────────────
systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null 2>&1 || true
for f in /boot/firmware/cmdline.txt /boot/cmdline.txt; do
    if [[ -f $f ]]; then grep -q consoleblank "$f" || sed -i '1 s/$/ consoleblank=0/' "$f"; break; fi
done
ok "Uspávání vypnuto"

# ── Shrnutí ───────────────────────────────────────────────────────────────────
MY_IP=$(hostname -I | awk '{print $1}')
PORT=$("$PY" -c "import yaml;c=yaml.safe_load(open('$USER_CFG')) or {};print(((c.get('modules') or {}).get('webui') or {}).get('port',8888))" 2>/dev/null || echo 8888)
hdr "✔  Hotovo – profil $PROFILE"
echo ""
ok "RPIcore  → http://${MY_IP}:${PORT}/rpicore   (výchozí heslo: rpicore – hned ho změň)"
command -v pihole    &>/dev/null && ok "Pi-hole  → https://${MY_IP}/admin/   (rozcestník: http://${MY_IP}/)"
command -v librespot &>/dev/null && ok "Spotify Connect (librespot)"
[[ -s /usr/local/bin/go2rtc ]]   && ok "go2rtc (Google Cast přijímač)"
$NEED_REBOOT && inf "Restartuj Pi kvůli změně GPU paměti:  sudo reboot"
show_failed
echo ""
echo "  Stav:          systemctl status rpicore   ·   rpicore status"
echo "  Logy:          journalctl -u rpicore -f"
echo "  Změna profilu: bash install.sh  → 4)"
echo "  Odinstalace:   bash uninstall.sh"
echo ""
