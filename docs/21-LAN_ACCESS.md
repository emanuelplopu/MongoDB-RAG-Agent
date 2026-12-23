# 21 - Network Access (https://quellex.local)

Last reviewed: 2026-10-14

How other computers in the office reach a RecallHub / Quellex installation, and
why the install behaves the same whether it is opened in the desktop app or in
a browser on another machine.

## What you get

| Tenant    | Address other computers open      | Also works on Windows clients |
|-----------|-----------------------------------|-------------------------------|
| Quellex   | `https://quellex.local`           | `https://quellex`             |
| RecallHub | `https://recallhub.local:11443`   | `https://recallhub:11443`     |

- **TLS everywhere on the network.** Only the Caddy gateway container
  (`gateway-quellex` / `gateway` in `docker-compose.yml`) is published for other
  machines. The frontend nginx, the API, MongoDB and the embedder bind to
  `127.0.0.1` (`BIND_ADDRESS` in `.env`), so nothing crosses the LAN in clear.
- **Login required.** The Quellex backend runs with `REQUIRE_AUTH=true`
  (`backend/core/auth_middleware.py`): every API request needs a valid session
  token or API key, except `/health`, `/api/v1/system/health`,
  `/api/v1/tenant/config`, `/api/v1/auth/login` and `/api/v1/auth/register`
  (which itself obeys `REGISTRATION_MODE`). The frontend mirrors the rule
  (`features.requireAuth`, also switched on by the backend's tenant config): the
  root URL opens the login page, a signed-in user lands on the dashboard, every
  other route redirects guests to the login page, and the "continue as guest"
  options are gone.
- **Same start screen in the desktop app and in the browser.** Both open the
  frontend's root URL, and `frontend/src/components/StartPage.tsx` decides from
  the tenant config what the root shows (`startPage: 'login' | 'landing'`).
- **A name instead of an IP address.** The desktop tray app answers mDNS
  (`quellex.local`) and LLMNR (`quellex`) queries with this machine's LAN
  address (`installer/tray-app/LanNameAdvertiser.cs`). No DNS server, no
  hosts-file edits on the clients.

## Pieces

```
other PC  --https://quellex.local-->  Windows host
   |                                    |-- RecallHubTray.exe  : mDNS/LLMNR answer "quellex.local -> 192.168.x.y"
   |                                    |-- Windows Firewall   : TCP 443/80, UDP 5353/5355 (Configure-LanAccess.ps1)
   +--TCP 443------------------------>  Docker Desktop
                                        |-- rag-gateway-quellex (caddy:2.10-alpine, tls internal, HTTP->HTTPS)
                                        |-- rag-frontend-quellex (nginx, 127.0.0.1:11081)  -> /api proxied to
                                        |-- rag-backend-quellex  (FastAPI, REQUIRE_AUTH=true, 127.0.0.1:11001)
                                        +-- rag-mongodb          (127.0.0.1:11017)
```

| Piece | Where | Notes |
|-------|-------|-------|
| Gateway | `docker-compose.yml` services `gateway-quellex` / `gateway`, `gateway/Caddyfile.template` | Rendered at container start from `GATEWAY_HOSTS` / `GATEWAY_UPSTREAM`; local CA in the `gateway_quellex_data` volume |
| Port binding | `docker-compose.yml`, `BIND_ADDRESS` (default `127.0.0.1`) | `BIND_ADDRESS=0.0.0.0` restores raw-port access for dev boxes reached over Tailscale |
| Login enforcement | `backend/core/auth_middleware.py`, `REQUIRE_AUTH` (`QUELLEX_REQUIRE_AUTH` / `RECALLHUB_REQUIRE_AUTH` in `.env`) | Advertised as `require_auth` by `GET /api/v1/tenant/config` |
| Frontend guard | `frontend/src/components/RequireAuth.tsx`, `StartPage.tsx`, `pages/LoginPage.tsx`, `tenants/configs/*.ts` | `requireAuth` and `startPage` per tenant |
| Name announcer | `installer/tray-app/LanNameAdvertiser.cs`, `network` section of `%LocalAppData%\RecallHub\config.json` | Written by `installer/scripts/Write-TrayConfig.ps1` |
| Firewall | `installer/scripts/Configure-LanAccess.ps1` | Run once as Administrator (INSTALL.ps1 does it when elevated) |
| Uplinks | `installer/scripts/Configure-Uplinks.ps1` | Server with two adapters: interface metrics, static routes for routed customer subnets, firewall scope (see "Two uplinks and routed customer networks") |
| Default route | `installer/scripts/Switch-DefaultUplink.ps1` | Which uplink carries Internet traffic: the customer LAN normally, the separate Internet uplink only while a big download runs (see "Which uplink carries the default route") |
| Certificate | `installer/scripts/Export-LanCertificate.ps1` (tray menu *Network → Create trust package...*) | Builds the trust package (certificate, fingerprint-pinned Windows installer, Apple profile, README) for a share |

## Setting it up

1. Start the stack: `docker compose --profile quellex up -d` (the gateway is part
   of the profile). Check `docker compose --profile quellex ps`: `rag-gateway-quellex`
   must be up and publishing `443` and `80`.
2. Make sure the tray app config announces the name (INSTALL.ps1 does this):

   ```powershell
   installer\scripts\Write-TrayConfig.ps1 -InstallPath C:\Quellex -Tenant quellex
   ```

   This writes `network: { hostname: "quellex", advertise: true, httpsPort: 443, httpPort: 80 }`
   and `app.name: "Quellex"`. Restart the tray app afterwards; its menu now has a
   **Network** entry showing `https://quellex.local`, the announced addresses and
   the responder state. `%LocalAppData%\RecallHub\logs\tray-app.log` logs
   `LAN name advertiser: answering quellex.local (mDNS) and quellex (LLMNR) with ...`.
3. Open the firewall once, as Administrator:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Quellex\installer\scripts\Configure-LanAccess.ps1
   ```

   It allows TCP 443/80 (gateway) and UDP 5353/5355 to `RecallHubTray.exe`
   (announcer) from the local subnet on every firewall profile. `-AllowTailscale`
   adds `100.64.0.0/10`, `-AnyRemote` removes the subnet restriction, `-Remove`
   deletes the rules.
4. Create the **trust package** and put it on a read-only network share. In the
   tray menu choose *Network → Create trust package for other computers...* and
   pick the share, or run:

   ```powershell
   powershell -ExecutionPolicy Bypass -File C:\Quellex\installer\scripts\Export-LanCertificate.ps1 -PackagePath "\\NAS\IT\Quellex-Trust"
   ```

   The package (default location: `Desktop\Quellex-Trust`) contains:

   | File | Purpose |
   |------|---------|
   | `Quellex-LAN-Root-CA.crt` | The gateway's root certificate (DER, public key only) |
   | `Install-Quellex-Trust.cmd` / `.ps1` | Windows one-click installer: verifies the certificate's SHA-1 fingerprint against the value embedded at creation time, refuses a swapped file, imports machine-wide after one UAC prompt (falls back to the current user), and sets the Firefox `ImportEnterpriseRoots` policy |
   | `Uninstall-Quellex-Trust.cmd` | Removes the certificate and the Firefox policy again |
   | `Quellex-LAN-Trust.mobileconfig` | Apple configuration profile: one tap on iPhone/iPad/Mac (iOS additionally needs *Certificate Trust Settings*) |
   | `README.txt` | German and English instructions plus the fingerprint to compare |

   On every Windows PC: double-click `Install-Quellex-Trust.cmd`, confirm the
   administrator prompt, restart the browser. Phones and Macs open the
   `.mobileconfig`. `-TrustOnThisComputer` also imports the certificate on the
   server itself. Without the package the site still works, the browser just
   warns ("not private" / `ERR_CERT_AUTHORITY_INVALID`).

   Why a package and not a public certificate: no public CA issues certificates
   for `.local` names. A publicly trusted certificate would need a real host
   name under `quellex.at` (DNS at Cloudflare) with a Let's Encrypt DNS
   challenge and a Caddy build with the Cloudflare DNS module; that removes all
   client-side steps but requires internet for renewals and a DNS API token on
   the server. It is the recommended upgrade for offices with internet access.
5. On another computer open `https://quellex.local` (Windows: `https://quellex`
   also works via LLMNR). You see the Quellex login page; after signing in you
   are on the dashboard.

## Rule for frontend code under REQUIRE_AUTH

Every request to `/api/...` other than the public allowlist must carry the
session token. The axios client (`frontend/src/api/client.ts`) adds it through
an interceptor, so anything that bypasses axios needs explicit handling:

- raw `fetch` calls: add the `Authorization: Bearer <token>` header (the
  client's auth-header helper);
- `EventSource` (ingestion log/event streams): append `?token=<jwt>`; the
  middleware accepts the query token only for paths ending in `/stream`;
- files opened by the browser itself (`window.open`, `<iframe>`, downloads):
  fetch with the header and hand the browser a blob URL; do not put the token
  in a URL, it would land in the Caddy and nginx access logs;
- status probes must target a public path (`/api/v1/system/health`).

Symptom when this is missed: the page shows "HTTP error 401" although
`GET /api/v1/auth/me` works. The 2026-10-14 sweep covered the chat stream,
document preview/download, the failed-documents, analytics and job-history
pages, the OpenAPI load and the sidebar status probe.

## How name resolution works

- Windows 10/11, macOS, iOS, Android and Linux with Avahi/systemd-resolved
  resolve `*.local` names via multicast DNS. The tray app joins the mDNS group
  (224.0.0.251:5353) next to Windows' own DNS client (shared port) and answers
  `A` queries for `quellex.local` with the IPv4 address of the interface the
  query arrived on. It also answers with an NSEC record saying no AAAA exists,
  so clients do not wait for an IPv6 answer, announces itself on start and on
  network changes, and sends a goodbye (TTL 0) on exit.
- Windows clients additionally resolve single-label names via LLMNR
  (224.0.0.252:5355); the tray app answers `quellex` there. Networks that
  disable LLMNR (common hardening) still have `quellex.local`.
- Queries that do not come from a directly attached subnet are ignored, and the
  same multicast answer is never sent more than once per second.
- The responder lives in the tray app because Docker Desktop containers cannot
  receive LAN multicast. It only runs while the tray app runs, which is the same
  condition as Docker Desktop itself on a Windows workstation.
- Alternatives when mDNS/LLMNR are blocked (VLANs, managed switches, strict
  firewalls): add a DNS record `quellex.local -> <IP>` on the office router or DNS
  server, or an entry in the clients' hosts file. Tailscale peers cannot use
  multicast at all: give them the Tailscale IP or MagicDNS name, add it to
  `QUELLEX_GATEWAY_HOSTS` in `.env` (`https://quellex.local, https://quellex, https://100.x.y.z`)
  and run `Configure-LanAccess.ps1 -AllowTailscale`.

## Two uplinks and routed customer networks

The server at Die Juristin (2026-10-15) is the reference case: the customer's
wired network is `192.168.43.0/24` (DHCP domain `diejuristin`, router
`192.168.43.1`, DNS = Pi-hole v6 at `192.168.43.202`), a second customer subnet
`192.168.44.0/24` sits behind the same router, and a separate TCL router on
`192.168.1.0/24` (a Magenta mobile line, Windows profile `TCL-TNRZ`, adapter
`Ethernet 2`) is the separate debug / download uplink. In Windows Settings the
office LAN shows up as profile `Network 2` on adapter `Ethernet`; tell the two
apart by address (`192.168.43.x` office, `192.168.1.x` TCL), not by name. Three
things break in that layout, none of them inside the containers:

1. **Routing.** Both DHCP adapters get a default route with the same metric, so
   Windows picks one of them for everything that is not on-link, including the
   path to `192.168.44.0/24` (`Find-NetRoute -RemoteIPAddress 192.168.44.10`
   named the TCL uplink). `installer/scripts/Configure-Uplinks.ps1` pins the
   policy: the customer LAN gets metric 50 plus one persistent route per routed
   subnet via the LAN router, the separate Internet uplink gets metric 60 (on
   standby, see "Which uplink carries the default route" below), and the
   `Quellex LAN - Gateway *` firewall rules accept those subnets:

   ```powershell
   powershell -ExecutionPolicy Bypass -File installer\scripts\Configure-Uplinks.ps1 -LanInterface Ethernet -RoutedSubnets 192.168.44.0/24 -InternetInterface "Ethernet 2"
   ```

   `-DryRun` prints the current and the planned state without elevation,
   `-Remove` restores automatic metrics and deletes the routes. Re-run it after
   `Configure-LanAccess.ps1` (which recreates its rules with `LocalSubnet` only)
   and whenever adapters or subnets change. Whichever uplink holds the default
   route, the other one's default route takes over by itself when the first
   goes down (dead-gateway detection); programs that bind themselves to the
   lowest-metric adapter, Tailscale among them, do not follow that failover.
2. **Firewall scope.** `Configure-LanAccess.ps1` allows `LocalSubnet` only, so a
   client on a routed subnet is dropped by Windows Firewall even when the name
   resolves. `Configure-Uplinks.ps1` widens the two gateway rules;
   `Configure-LanAccess.ps1 -AnyRemote` is the blunt alternative.
3. **Name resolution.** mDNS/LLMNR never cross a router, and the announcer
   ignores off-link queries anyway. Worse, an office DNS that treats `.local`
   as its own zone (Pi-hole with `local=/local/`) answers `quellex.local` with an
   empty NOERROR instead of NXDOMAIN; the Windows resolver takes that as the
   final answer and does not fall back to mDNS, on every subnet including the
   server itself (`ping quellex.local` fails while
   `Resolve-DnsName quellex.local -LlmnrNetbiosOnly` still works). Fix it in the
   office DNS, not on the clients:
   - Pi-hole v6: *Settings → Local DNS Records*, add `quellex.local -> <LAN IP>`
     and `quellex.<dhcp-domain> -> <LAN IP>` (here `192.168.43.113`).
   - Apple and Android devices never ask unicast DNS for `.local`, so on a
     routed subnet they need the name inside the office DNS domain. Add it to
     the gateway in `.env`:
     `QUELLEX_GATEWAY_HOSTS=https://quellex.local, https://quellex, https://quellex.diejuristin`,
     then `docker compose up -d --no-deps gateway-quellex`. Caddy issues the
     extra certificate from the same internal CA, so the trust package stays
     valid.
   - Clients on the debug subnet keep using mDNS: the TCL router answers
     NXDOMAIN and Windows falls through to the tray app.

### Which uplink carries the default route

Decided 2026-11-11 for the reference server, after the remote-access drops of
late October were traced to the mobile uplink: **the customer LAN carries the
default route; the separate Internet uplink is a standby that is switched in
by hand for big downloads.**

Why not the other way round, as the first version of this section had it:

- The mobile line is the worse line for everything interactive. A 24-hour
  probe (2026-11-01/02, every 2 s) counted 104 WAN outages on it (2,656 s down,
  longest 90 s) against one 4-second blip on the office line; while it is down
  its router answers every DNS name with its own address. Measured on
  2026-11-11 it also delivers 0.43 MB/s down against 5.6 MB/s on the office
  line. Every outage resets AnyDesk's relay session and, until the metric
  change, took Tailscale down with it (`tailscaled` binds to the lowest-metric
  default adapter and ignores Windows' dead-gateway failover).
- AnyDesk cannot be pinned to an adapter. It has no interface setting (its
  documentation covers ports and proxies only), the service process holds the
  relay connection, and it talks to a rotating pool of servers: the trace on
  the reference server showed 75 distinct relay and boot addresses in 27
  different /24 networks, plus peer addresses during sessions. Static routes
  per destination or socket-injection tools are therefore not an option; the
  default route is the only lever.
- Big downloads (Ollama model pulls, docker pulls, offline packages) are the
  one reason to keep the mobile line: they should not saturate the office's
  shared Internet line. They are only ever started by an operator, so they can
  be moved explicitly, and tools with an interface option need no switch at
  all (`curl --interface 192.168.1.235`). Note that such a pull is about ten
  times slower on the mobile line; the switch spares the office, it does not
  speed anything up.

The switch is `installer/scripts/Switch-DefaultUplink.ps1` (self-elevates, only
touches the two IPv4 interface metrics, transcript in
`%ProgramData%\uplink-switch.log`):

```powershell
powershell -ExecutionPolicy Bypass -File installer\scripts\Switch-DefaultUplink.ps1 -Status
powershell -ExecutionPolicy Bypass -File installer\scripts\Switch-DefaultUplink.ps1 -Via Internet   # before: ollama pull ..., docker pull ...
powershell -ExecutionPolicy Bypass -File installer\scripts\Switch-DefaultUplink.ps1 -Via Lan        # afterwards (the normal state)
```

`-Via Lan` sets the customer LAN to metric 50 and the Internet uplink to 60,
`-Via Internet` sets the Internet uplink to 10. Both scripts also copy the new
interface metric onto the adapter's active default route: the DHCP client gives
that route a route metric equal to the interface metric of the moment the lease
was taken and never updates it (the effective metric is route plus interface),
so changing the interface metric alone leaves the old order in place until the
next lease renewal (`route print -4 0.0.0.0` shows the effective values; on the
reference server the first attempt left TCL at 70 against the office line's
100). The change applies at once
without a reboot; AnyDesk follows on its next relay reconnect (within a minute
or two), Tailscale after `tailscale down` / `tailscale up` or a service restart.
`Configure-Uplinks.ps1` defaults to the same standby metric (60), so re-running
it after `Configure-LanAccess.ps1` does not flip the default route back to the
mobile line. Two caveats:

- Only the mobile line has IPv6, and Windows prefers IPv6 when a destination
  offers it, so IPv6-capable services (most large CDNs, the Claude desktop app)
  keep leaving through the mobile line whatever the IPv4 metrics say. AnyDesk
  uses IPv4 (`Using IPv4:` in `ad_svc.trace`), so the switch is enough for it.
  To move everything, disable IPv6 on the mobile adapter.
- Do not leave the Internet uplink as the default route after a pull; the next
  WAN blip on it takes the remote access down again.

## Configuration reference

`.env` (all optional):

| Variable | Default | Meaning |
|----------|---------|---------|
| `BIND_ADDRESS` | `127.0.0.1` | Host address for the raw ports 11000/11001/11080/11081/11017/11090 |
| `QUELLEX_GATEWAY_HTTPS_PORT` / `QUELLEX_GATEWAY_HTTP_PORT` | `443` / `80` | Host ports of the Quellex gateway. With a non-443 port the URL becomes `https://quellex.local:<port>` and the HTTP redirect does not add the port |
| `QUELLEX_GATEWAY_HOSTS` | `https://quellex.local, https://quellex` | Site addresses Caddy serves (comma separated). Add `https://<IP>` to allow the raw address, or a name inside the office DNS domain (`https://quellex.diejuristin`) for clients on other subnets |
| `RECALLHUB_GATEWAY_*` | `11443` / `11480` / `https://recallhub.local, https://recallhub` | Same for the RecallHub tenant (non-default ports so both tenants can run on one dev box) |
| `QUELLEX_REQUIRE_AUTH` | `true` | Login enforcement for backend-quellex |
| `RECALLHUB_REQUIRE_AUTH` | `false` | RecallHub keeps guest access unless set |

`%LocalAppData%\RecallHub\config.json`, section `network` (written by `Write-TrayConfig.ps1`):

| Key | Meaning |
|-----|---------|
| `hostname` | Single DNS label (`quellex`); `-LanHostname` on `Write-TrayConfig.ps1` / `INSTALL.ps1` |
| `advertise` | `false` disables the responder (`-NoLanAdvertise` / `INSTALL.ps1 -NoLanAccess`) |
| `httpsPort`, `httpPort` | Used for the URL shown in the tray menu; keep in sync with `.env` |

## Verification

```powershell
# Gateway up, only the gateway published for the LAN
docker compose --profile quellex ps
# TLS answer with the quellex.local certificate (from the host itself)
curl.exe -k --resolve quellex.local:443:127.0.0.1 -I https://quellex.local/
# API refuses guests, accepts a session
curl.exe -k --resolve quellex.local:443:127.0.0.1 https://quellex.local/api/v1/ingestion/documents   # 401
# Name answer from the tray app (run on another computer, or here after the firewall rules exist)
Resolve-DnsName quellex.local
ping quellex.local
```

## Troubleshooting

| Symptom | Check |
|---------|-------|
| `ERR_NAME_NOT_RESOLVED` / `ping quellex.local` fails, even on the server itself | The name only exists while `RecallHubTray.exe` runs (the responder lives in the tray app). Check the tray icon, `Get-Process RecallHubTray`, and the Application event log for an "Application Hang" / crash entry; start the app again from the Start Menu or `%LocalAppData%\RecallHub\RecallHubTray.exe` |
| `quellex.local` does not resolve on another computer | Tray app running? `tray-app.log` shows "answering quellex.local"? Firewall rules present (`Get-NetFirewallRule -DisplayName "Quellex LAN*"`)? Same subnet / multicast allowed on the Wi-Fi (guest networks often block it)? |
| `ping quellex.local` fails on the server and on same-subnet Windows clients although the tray app answers (`Resolve-DnsName quellex.local -LlmnrNetbiosOnly` works) | The office DNS answers `*.local` itself: `nslookup quellex.local <dns-server>` prints the name but no address (empty NOERROR). Add `quellex.local -> <LAN IP>` as a local record on that DNS server (Pi-hole: *Settings → Local DNS Records*); see "Two uplinks and routed customer networks" |
| Works on the server's subnet, not from another office subnet / VLAN | Multicast does not cross routers: those clients need the DNS record above (plus `quellex.<dhcp-domain>` for Apple/Android). Then the firewall rules must accept that subnet and, on a server with two uplinks, the reply path must leave through the customer LAN (`Find-NetRoute -RemoteIPAddress <client>` must name the LAN adapter): `Configure-Uplinks.ps1 -RoutedSubnets <subnet>` does both |
| Resolves to a Tailscale / vEthernet address instead of the LAN address | Fixed in the 2026-10-14 build: only physical adapters with a default gateway are announced (`LanInterface.IsLanUplink`); the log line "LAN name advertiser: answering ... preferred: <addresses>" shows what is handed out |
| Resolves, but the browser times out | TCP 443 rule missing, or the gateway is down (`docker logs rag-gateway-quellex`) |
| Certificate warning (`ERR_CERT_AUTHORITY_INVALID`) | Trust package not installed on that client, or the browser was not restarted after installing it. If the gateway volume was recreated there is a new CA: build a new package and re-install (the old installer refuses the new certificate by fingerprint) |
| `ERR_SSL_UNRECOGNIZED_NAME` / handshake fails for an IP or other name | The name is not in `QUELLEX_GATEWAY_HOSTS` |
| Everything answers 401 | Expected for API calls without a session; sign in. Health and tenant config stay public |
| "Cannot login" / every `/api` call answers 502 while the backend is healthy | The frontend nginx had cached the backend container's IP at startup and the backend was recreated. Fixed on 2026-10-14 in `frontend/nginx.conf` (`resolver 127.0.0.11 valid=10s` + `$backend_upstream` variable, so the upstream is re-resolved at request time); with an older frontend image, `docker restart rag-frontend-quellex` clears it |
| Port 443 or 80 already in use on the host | Set `QUELLEX_GATEWAY_HTTPS_PORT` / `QUELLEX_GATEWAY_HTTP_PORT` in `.env` and re-run `Write-TrayConfig.ps1 -HttpsPort <n> -HttpPort <m>` plus `Configure-LanAccess.ps1` |
| Raw port access from another machine stopped working | Intended: `BIND_ADDRESS=127.0.0.1`. Use the gateway, or set `BIND_ADDRESS=0.0.0.0` on a dev box |
