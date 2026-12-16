#!/usr/bin/env bash
# Standalone skript pro opravu portalu na existující instalaci
# Spusť: sudo bash fix_portal.sh

if [ "$EUID" -ne 0 ]; then exec sudo bash "$0" "$@"; fi

RPICORE_PORT=8888
WEBROOT="/var/www/html"
G="\033[0;32m"; C="\033[0;36m"; Y="\033[0;33m"; N="\033[0m"
ok()  { echo -e "  ${G}✔${N}  $*"; }
inf() { echo -e "  ${C}→${N}  $*"; }
warn(){ echo -e "  ${Y}!${N}  $*"; }

echo ""
inf "Opravuji portal + lighttpd proxy..."

if [[ ! -d "$WEBROOT" ]]; then
    warn "$WEBROOT neexistuje — nainstaluj Pi-hole nejdřív"
    exit 1
fi

# index.html bez inline JS
cat > "$WEBROOT/index.html" << 'HTMLEOF'
<!DOCTYPE html>
<!-- rpicore-portal -->
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>rpicore — home</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#0b0d11;--card:#161a22;--border:#1e2230;--accent:#7c6dfa;--accent2:#22d3a5;--text:#e2e8f0;--muted:#6b7280}
body{background:var(--bg);color:var(--text);font-family:system-ui,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center}
.wrap{max-width:480px;width:100%;padding:24px}
.logo{text-align:center;margin-bottom:32px}
.logo-icon{width:52px;height:52px;background:var(--accent);border-radius:12px;display:inline-flex;align-items:center;justify-content:center;font-size:26px;margin-bottom:10px}
.logo h1{font-size:20px;font-weight:700}.logo p{font-size:13px;color:var(--muted);margin-top:4px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.card{background:var(--card);border:2px solid var(--border);border-radius:14px;padding:28px 20px;text-align:center;text-decoration:none;color:inherit;display:block;transition:.2s}
.card:hover{border-color:var(--accent);transform:translateY(-2px)}.card.ph:hover{border-color:var(--accent2)}
.card-icon{font-size:36px;margin-bottom:12px}.card h2{font-size:16px;font-weight:700;margin-bottom:6px}.card p{font-size:12px;color:var(--muted)}
</style>
</head>
<body>
<div class="wrap">
  <div class="logo"><div><div class="logo-icon">&#11041;</div></div>
    <h1 id="hn">Raspberry Pi</h1><p>Home server portal</p></div>
  <div class="grid">
    <a class="card" id="rc-link" href="#">
      <div class="card-icon">&#9881;</div><h2>rpicore</h2>
      <p>Dashboard, media, kamera, automatizace</p>
    </a>
    <a class="card ph" href="/admin">
      <div class="card-icon">&#128681;</div><h2>Pi-hole</h2>
      <p>DNS ad-blocker &amp; admin</p>
    </a>
  </div>
</div>
<script src="/rpicore-portal.js"></script>
</body></html>
HTMLEOF

# Separátní JS soubor (CSP-safe)
cat > "$WEBROOT/rpicore-portal.js" << JSEOF
(function() {
  var h = location.hostname;
  var el = document.getElementById('hn');
  if (el) el.textContent = h;
  var lnk = document.getElementById('rc-link');
  if (lnk) lnk.href = 'http://' + h + ':${RPICORE_PORT}/rpicore';
})();
JSEOF
ok "Portal page + JS zapsán do $WEBROOT"

# lighttpd proxy config
LIGHTY_AVAIL="/etc/lighttpd/conf-available/99-rpicore-proxy.conf"
LIGHTY_LINK="/etc/lighttpd/conf-enabled/99-rpicore-proxy.conf"
mkdir -p /etc/lighttpd/conf-available /etc/lighttpd/conf-enabled
cat > "$LIGHTY_AVAIL" << 'LIGHTYEOF'
# rpicore proxy — auto-generated
server.modules += ( "mod_proxy" )
$HTTP["url"] =~ "^/rpicore" {
    proxy.server = ( "" => (( "host" => "127.0.0.1", "port" => 8888 )))
}
LIGHTYEOF

[[ ! -L "$LIGHTY_LINK" ]] && ln -sf "$LIGHTY_AVAIL" "$LIGHTY_LINK"
service lighttpd reload 2>/dev/null && ok "lighttpd proxy aktivní: /rpicore → :8888" \
    || warn "lighttpd reload selhal — zkus: sudo service lighttpd reload"

echo ""
ok "Hotovo! Otevři http://$(hostname -I | awk '{print $1}')/"
echo ""
