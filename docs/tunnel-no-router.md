# Veřejný přístup BEZ přístupu k routeru

Cloudflare Tunnel funguje tak, že Pi sám vytvoří odchozí spojení ven —
žádné příchozí porty, žádný port forwarding, routeru se vůbec nedotkneme.

```
  [ Tvůj prohlížeč ]
         ↓ HTTPS
  [ Cloudflare edge ]
         ↑ odchozí tunel
  [ Raspberry Pi (cloudflared) ]
```

---

## Varianta A — s vlastní doménou (trvalé URL, doporučeno)

### Prerekvizity
- Free účet na cloudflare.com
- Doména přesunutá na Cloudflare DNS (nebo nová, ~1 USD/rok na CF)

### 1. Instalace cloudflared na Pi

```bash
# ARM64 (Pi Zero 2 W běží ARM64)
wget -O /usr/local/bin/cloudflared \
  https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64
chmod +x /usr/local/bin/cloudflared
cloudflared --version
```

### 2. Přihlášení (jednou)

```bash
rpicore enable tunnel
rpicore tunnel cf-login
# → otevře se odkaz, otevři ho v browseru, klikni Authorize
```

### 3. Vytvoření tunelu

```bash
rpicore shell
» tunnel cf-create mujpi
# vypíše: Tunnel 'mujpi' created — ID: abc-123-...

» tunnel cf-dns home.tvadomena.cz
# vytvoří CNAME záznam v Cloudflare DNS automaticky

» tunnel domain home.tvadomena.cz
» tunnel route add camera /stream 8080
» tunnel route add files  /files  8000
» reload
```

**Hotovo.** `https://home.tvadomena.cz/stream` funguje.

---

## Jméno a heslo

Tunel se zeptá na jméno a heslo u každé služby, která vlastní přihlášení nemá. Panel RPIcore a webový server modulu
`dev` se ptají samy. Dokud jméno a heslo nenastavíš, tunel takovou službu nezveřejní.

```bash
rpicore tunnel login petr                     # zeptá se na heslo
rpicore config tunnel auth.enabled false      # bez přihlášení: uvidí ji každý, kdo zná adresu
```

Se zapnutým Cloudflare Access se ptá Cloudflare a tohle přihlášení se nepoužije.

---

## Varianta B — BEZ účtu, okamžité URL (testování)

Nepotřebuješ nic, jen nainstalovaný cloudflared:

```bash
rpicore shell
» enable tunnel
» tunnel quick 8080
# → https://random-words.trycloudflare.com
```

URL je náhodná a vydrží jen dokud běží proces. Dobré pro rychlé sdílení.

---

## Varianta C — ngrok (bez CF účtu, jednodušší setup)

```bash
# zaregistruj se na ngrok.com, zkopíruj authtoken
rpicore config tunnel backend ngrok
rpicore config tunnel ngrok.authtoken "tvuj_token"
rpicore config tunnel ngrok.port 8000
rpicore enable tunnel
# → https://abc123.ngrok-free.app
```

Free tier: 1 tunel, náhodná subdoména, mění se po restartu.

---

## Cloudflare Access — heslo BEZ základní auth na Pi

Místo hesla přímo na Pi můžeš použít **Cloudflare Access** (zdarma do 50 uživatelů):

- přihlášení přes Google / GitHub / OTP email
- žádná hesla neukládáš na Pi
- vše řeší Cloudflare před tunelem

```bash
rpicore config tunnel cloudflare.access.enabled true
rpicore config tunnel cloudflare.access.team "tvuj-team.cloudflareaccess.com"
rpicore config tunnel cloudflare.access.policy "one-time-pin"
rpicore tunnel reload
```

Pak v Cloudflare dashboardu (Zero Trust → Access → Applications) přidáš aplikaci
a nastavíš kdo má přístup.

---

## Autostart při bootu

```bash
# systemd service pro cloudflared
sudo cloudflared service install
sudo systemctl enable cloudflared
sudo systemctl start cloudflared

# nebo nech rpicore ať to řídí:
rpicore config tunnel auto_start true
```

---

## Srovnání možností

| | CF Tunnel (vlastní doména) | CF Quick | ngrok free |
|---|---|---|---|
| Router forwarding | ❌ nepotřeba | ❌ nepotřeba | ❌ nepotřeba |
| Vlastní doména | ✅ | ❌ náhodná | ❌ náhodná |
| Trvalé URL | ✅ | ❌ | ❌ po restartu se mění |
| Heslo/auth | jméno a heslo, nebo CF Access (zdarma) | jméno a heslo | jméno a heslo |
| Cena | zdarma | zdarma | zdarma (1 tunel) |
| Rychlost na Pi Zero | rychlé | rychlé | ok |
