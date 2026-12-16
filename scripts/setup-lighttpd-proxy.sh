#!/usr/bin/env bash
# Nastaví lighttpd proxy pro rpicore na Pi-hole serveru
# Spusť: sudo bash scripts/setup-lighttpd-proxy.sh

if [ "$EUID" -ne 0 ]; then
    exec sudo bash "$0" "$@"
fi

RPICORE_PORT=${1:-8888}
CONF="/etc/lighttpd/conf-available/15-rpicore.conf"
ENABLED="/etc/lighttpd/conf-enabled/15-rpicore.conf"
WEBROOT="/var/www/html"

echo "→ Nastavuji lighttpd proxy pro rpicore (port $RPICORE_PORT)..."

# Proxy config
cat > "$CONF" << EOF
# rpicore reverse proxy
server.modules += ( "mod_proxy" )

\$HTTP["url"] =~ "^/(rpicore|api|login|camera-stream|favicon\.ico)(/.*)?$" {
    proxy.server = ( "" => (( "host" => "127.0.0.1", "port" => ${RPICORE_PORT} )))
    proxy.forwarded = ( "for" => 1, "proto" => 1, "host" => 1 )
}
EOF

ln -sf "$CONF" "$ENABLED"

# Test + reload
if lighttpd -t -f /etc/lighttpd/lighttpd.conf &>/dev/null; then
    systemctl reload lighttpd && echo "✔ lighttpd reloaded" || service lighttpd reload
else
    echo "✘ lighttpd config error:"
    lighttpd -t -f /etc/lighttpd/lighttpd.conf
    exit 1
fi

# Portal page (no inline JS)
if [[ -d "$WEBROOT" ]]; then
    cat > "$WEBROOT/index.html" << 'HTMLEOF'
<!DOCTYPE html><!-- rpicore-portal -->
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>rpicore — home</title>
<style>*{box-sizing:border-box;margin:0;padding:0}:root{--bg:#0b0d11;--card:#161a22;--border:#1e2230;--accent:#7c6dfa;--accent2:#22d3a5;--text:#e2e8f0;--muted:#6b7280}body{background:var(--bg);color:var(--text);font-family:system-ui,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center}.wrap{max-width:480px;width:100%;padding:24px}.logo{text-align:center;margin-bottom:32px}.logo-icon{width:52px;height:52px;background:var(--accent);border-radius:12px;display:inline-flex;align-items:center;justify-content:center;font-size:26px;margin-bottom:10px}.logo h1{font-size:20px;font-weight:700}.logo p{font-size:13px;color:var(--muted);margin-top:4px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.card{background:var(--card);border:2px solid var(--border);border-radius:14px;padding:28px 20px;text-align:center;text-decoration:none;color:inherit;display:block;transition:.2s}.card:hover{border-color:var(--accent);transform:translateY(-2px)}.card.ph:hover{border-color:var(--accent2)}.card-icon{font-size:36px;margin-bottom:12px}.card h2{font-size:16px;font-weight:700;margin-bottom:6px}.card p{font-size:12px;color:var(--muted)}</style></head>
<body><div class="wrap"><div class="logo"><div><div class="logo-icon">&#11041;</div></div><h1>Raspberry Pi</h1><p>Home server portal</p></div>
<div class="grid">
  <a class="card" href="/rpicore"><div class="card-icon">&#9881;</div><h2>rpicore</h2><p>Dashboard, media, kamera, automatizace</p></a>
  <a class="card ph" href="/admin"><div class="card-icon">&#128681;</div><h2>Pi-hole</h2><p>DNS ad-blocker &amp; admin</p></a>
</div></div></body></html>
HTMLEOF
    echo "✔ Portal page → $WEBROOT/index.html"
fi

echo ""
echo "Hotovo! Zkus: http://$(hostname -I | awk '{print $1}')/"
echo "  / → portal (rpicore + Pi-hole)"
echo "  /rpicore → rpicore dashboard"
echo "  /admin   → Pi-hole admin"
