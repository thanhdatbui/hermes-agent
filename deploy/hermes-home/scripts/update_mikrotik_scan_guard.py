"""
Auto-update MobiProxy Scan Guard IPs when MikroTik WAN IP changes.

Logic:
1. Get current MikroTik WAN IP (pppoe-out1)
2. Get current PC Kibe public IP
3. Compare with last-known IPs in state file
4. If changed → POST scan_guard.save to MobiProxy → silent update
5. Silent if nothing changed

Run via cron every 5 minutes with no_agent=True.
"""

import base64
import http.cookiejar
import json
import os
import re
import socket
import sys
import ipaddress
import paramiko
import urllib.parse
import urllib.request

# --- Config ---
MIKROTIK_IP = "192.168.110.2"
MIKROTIK_PORT = 9090
MIKROTIK_AUTH = base64.b64encode(b"admin:N0spam@@").decode("ascii")

BOX_URL = "http://test.taadaa.click"
BOX_PASS = "N0spam@23102025"

STATE_FILE = os.path.join(
    os.environ.get("TEMP", "/tmp"),
    "mobiproxy_scan_guard_ips.json",
)

PC_KIBE_URL = "https://api.ipify.org"
R3G_SSH_SECRET_FILE = "D:/OneDrive/TaadaaData/secrets/ai-tools/r3g_ssh.local"
R3G_TAILSCALE_IP = "100.115.94.49"
R3G_API_URL = "http://tb.taadaa.click:19080/cgi-bin/scan_guard"
R3G_API_TOKEN = os.environ.get("R3G_API_TOKEN", "taadaa_r3g_sec_9f8b72e14a60c83d")

R3G_CGI_PAYLOAD = r"""#!/bin/sh
# Taadaa R3G Scan Guard CGI Web API
EXPECTED_TOKEN="taadaa_r3g_sec_9f8b72e14a60c83d"

QUERY_TOKEN_VALID=0
case "&${QUERY_STRING}&" in
    *"&token=${EXPECTED_TOKEN}&"*) QUERY_TOKEN_VALID=1 ;;
esac

if [ "$HTTP_X_TAADAA_TOKEN" != "$EXPECTED_TOKEN" ] && \
   [ "$HTTP_AUTHORIZATION" != "Bearer $EXPECTED_TOKEN" ] && \
   [ "$QUERY_TOKEN_VALID" != "1" ]; then
    printf "Status: 401 Unauthorized\r\n"
    printf "Content-Type: application/json\r\n\r\n"
    printf '{"status":"error","message":"unauthorized"}\n'
    exit 0
fi

# Concurrency lock
exec 200>/var/run/scan_guard.lock
flock -x 200

# Limit Content-Length to avoid DoS memory buffer
BODY=""
if [ -n "$CONTENT_LENGTH" ]; then
    if [ "$CONTENT_LENGTH" -gt 65536 ] 2>/dev/null; then
        printf "Status: 413 Payload Too Large\r\n"
        printf "Content-Type: application/json\r\n\r\n"
        printf '{"status":"error","message":"payload too large"}\n'
        exit 0
    fi
    if [ "$CONTENT_LENGTH" -gt 0 ] 2>/dev/null; then
        BODY=$(dd bs=1 count="$CONTENT_LENGTH" 2>/dev/null)
    fi
else
    BODY=$(dd bs=1 count=65536 2>/dev/null)
fi

# Handle JSON API actions before processing whitelist updates.
ACTION=$(printf '%s' "$BODY" | sed -n 's/.*"action"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)

if [ "$ACTION" = "status" ]; then
    PPPOE_INTERFACES=$(ip -o link show up 2>/dev/null | awk -F': ' '
        $2 ~ /^pppoe/ {
            sub(/@.*/, "", $2)
            printf "%s\"%s\"", sep, $2
            sep="," 
        }')
    TINYPROXY_PORTS=$(netstat -lnpt 2>/dev/null | awk '
        $NF ~ /tinyproxy/ {
            n=split($4, addr, ":")
            port=addr[n]
            if (port ~ /^[0-9]+$/ && !seen[port]++) {
                printf "%s\"%s\"", sep, port
                sep="," 
            }
        }')
    printf "Status: 200 OK\r\n"
    printf "Content-Type: application/json\r\n\r\n"
    printf '{"status":"ok","active_pppoe_interfaces":[%s],"running_tinyproxy_ports":[%s]}\n' "$PPPOE_INTERFACES" "$TINYPROXY_PORTS"
    exit 0
fi

if [ "$ACTION" = "restart_tinyproxy" ]; then
    # generate_all_proxies.sh (tools/r3g) writes Listen 0.0.0.0 + Allow from allow.list
    # and restarts only changed/dead instances. Never send HUP to all tinyproxy (it kills instances).
    if grep -q 'allow.list' /root/generate_all_proxies.sh 2>/dev/null && /bin/sh /root/generate_all_proxies.sh >/dev/null 2>&1; then
        printf "Status: 200 OK\r\n"
        printf "Content-Type: application/json\r\n\r\n"
        printf '{"status":"ok","action":"restart_tinyproxy"}\n'
    else
        printf "Status: 500 Internal Server Error\r\n"
        printf "Content-Type: application/json\r\n\r\n"
        printf '{"status":"error","message":"tinyproxy restart failed"}\n'
    fi
    exit 0
fi

ipset create r3g_scan_guard hash:ip -exist
ipset create r3g_scan_guard_tmp hash:ip -exist
ipset flush r3g_scan_guard_tmp

COUNT=0
for ip in $(printf "%s" "$BODY" | grep -oE '([0-9]{1,3}\.){3}[0-9]{1,3}'); do
    case "$ip" in
        *[!0-9.]*|*.*.*.*.*) continue ;;
    esac
    o1=$(echo "$ip" | cut -d. -f1)
    o2=$(echo "$ip" | cut -d. -f2)
    o3=$(echo "$ip" | cut -d. -f3)
    o4=$(echo "$ip" | cut -d. -f4)
    if [ "$o1" -ge 0 ] 2>/dev/null && [ "$o1" -le 255 ] 2>/dev/null && \
       [ "$o2" -ge 0 ] 2>/dev/null && [ "$o2" -le 255 ] 2>/dev/null && \
       [ "$o3" -ge 0 ] 2>/dev/null && [ "$o3" -le 255 ] 2>/dev/null && \
       [ "$o4" -ge 0 ] 2>/dev/null && [ "$o4" -le 255 ] 2>/dev/null; then
        ipset add r3g_scan_guard_tmp "$ip" -exist
        COUNT=$((COUNT + 1))
    fi
done

ipset swap r3g_scan_guard_tmp r3g_scan_guard
ipset destroy r3g_scan_guard_tmp

iptables -C INPUT -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null || \
iptables -I INPUT 1 -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null

# Allow scan-guard IPs to access Tinyproxy ports through WAN.
iptables -C zone_wan_input -p tcp -m multiport --dports 5141:5158 -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null || \
iptables -I zone_wan_input 1 -p tcp -m multiport --dports 5141:5158 -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null

# Persistence across reboot
if ! grep -qs "ipset create r3g_scan_guard" /etc/firewall.user; then
    echo "ipset create r3g_scan_guard hash:ip -exist" >> /etc/firewall.user
fi
if ! grep -qs "match-set r3g_scan_guard" /etc/firewall.user; then
    echo "iptables -C INPUT -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -m set --match-set r3g_scan_guard src -j ACCEPT" >> /etc/firewall.user
fi
if ! grep -qs "zone_wan_input.*r3g_scan_guard" /etc/firewall.user; then
    echo "iptables -C zone_wan_input -p tcp -m multiport --dports 5141:5158 -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null || iptables -I zone_wan_input 1 -p tcp -m multiport --dports 5141:5158 -m set --match-set r3g_scan_guard src -j ACCEPT" >> /etc/firewall.user
fi

printf "Status: 200 OK\r\n"
printf "Content-Type: application/json\r\n\r\n"
printf '{"status":"ok","updated":%d}\n' "$COUNT"
"""


def deploy_r3g_cgi_script(ssh_client):
    """Deploy scan_guard CGI script to R3G router."""
    try:
        _, stdout, stderr = ssh_client.exec_command("mkdir -p /www/cgi-bin", timeout=15)
        exit_code = stdout.channel.recv_exit_status()
        if exit_code != 0:
            err = stderr.read().decode(errors="replace")
            print(f"[WARN] Deploy R3G scan_guard CGI failed: {err}", file=sys.stderr)
            return False

        try:
            # Step 1: Initialize SFTP
            sftp = ssh_client.open_sftp()
            # Step 2: Write payload
            with sftp.open("/www/cgi-bin/scan_guard", "w") as f:
                f.write(R3G_CGI_PAYLOAD)
            # Step 3: Set permissions
            sftp.chmod("/www/cgi-bin/scan_guard", 0o755)
            sftp.close()
        except Exception as sftp_err:
            # Fallback: dropbear has no SFTP subsystem - stream payload via SSH stdin
            print(f"[WARN] SFTP unavailable ({sftp_err}), falling back to stdin stream", file=sys.stderr)
            _, stdin_stdout, stdin_stderr = ssh_client.exec_command(
                "cat > /www/cgi-bin/scan_guard && chmod 755 /www/cgi-bin/scan_guard",
                timeout=15,
            )
            stdin_stdout.channel.send(R3G_CGI_PAYLOAD.encode("utf-8"))
            stdin_stdout.channel.shutdown_write()
            exit_code = stdin_stdout.channel.recv_exit_status()
            if exit_code != 0:
                err = stdin_stderr.read().decode(errors="replace")
                print(f"[WARN] Deploy R3G scan_guard CGI via stdin failed: {err}", file=sys.stderr)
                return False

        print("[OK] Deployed R3G scan_guard CGI script successfully")
        return True
    except Exception as e:
        print(f"[WARN] Deploy R3G scan_guard CGI failed: {e}", file=sys.stderr)
        return False


def update_r3g_scan_guard(ips_text, token=R3G_API_TOKEN):
    """POST scan_guard update to R3G Web API, with WAN/Tailscale fallback."""
    urls = [f"http://{R3G_TAILSCALE_IP}:19080/cgi-bin/scan_guard", R3G_API_URL]
    last_error = None
    for url in urls:
        try:
            # Step 1: Prepare payload
            payload = json.dumps({"allowed_ips": ips_text}).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "X-Taadaa-Token": token,
                "Authorization": f"Bearer {token}",
            }
            # Step 2: Send request
            request_url = f"{url}?{urllib.parse.urlencode({'token': token})}"
            req = urllib.request.Request(request_url, data=payload, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                print(f"[OK] R3G Scan Guard updated via {url}: {data}")
                return data
        except Exception as e:
            last_error = e
            print(f"[WARN] R3G scan_guard update via {url} failed: {e}", file=sys.stderr)
    print(f"[WARN] R3G scan_guard update failed: {last_error}", file=sys.stderr)
    return None


def check_r3g_connection(host=None, port=22, timeout=2):
    """Check TCP connectivity to R3G router."""
    targets = [(host, timeout)] if host else ((R3G_TAILSCALE_IP, timeout), ("tb.taadaa.click", 5))
    for target_host, connect_timeout in targets:
        try:
            with socket.create_connection((target_host, port), timeout=connect_timeout):
                print(f"[OK] R3G connected via {target_host}:{port}")
                return True
        except Exception as e:
            print(f"[WARN] R3G connection check to {target_host}:{port} failed: {e}", file=sys.stderr)
    return False


def _r3g_ssh_password():
    """Mat khau root R3G: env R3G_SSH_PASSWORD hoac file secrets ngoai repo (doi 2026-11-19)."""
    pw = os.environ.get("R3G_SSH_PASSWORD")
    if pw:
        return pw
    try:
        with open(R3G_SSH_SECRET_FILE, encoding="utf-8") as f:
            for line in f:
                if line.startswith("R3G_SSH_PASSWORD="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return "password"


def sync_r3g_whitelist(mikrotik_ip, extra_ips=None):
    """Synchronize MikroTik WAN IP (+ PC Kibe public IP) into R3G Tinyproxy whitelist.

    extra_ips=None -> auto-detect PC Kibe public IP (FPT) via ipify so PC Kibe
    keeps direct access to 5141-5158.
    """
    try:
        ip = str(ipaddress.ip_address(mikrotik_ip))
        if extra_ips is None:
            pc_ip = get_pc_kibe_ip()
            extra_ips = [pc_ip] if pc_ip else []
        extras = []
        for x in extra_ips:
            try:
                v = str(ipaddress.ip_address(str(x).strip()))
            except ValueError:
                continue
            if v != ip and v not in extras:
                extras.append(v)
        allow_items = " ".join([ip, "100.64.0.0/10", "192.168.0.0/16"] + extras)
        # Allow list lives in /etc/tinyproxy/allow.list; generate_all_proxies.sh (tools/r3g)
        # rewrites confs from it and restarts only changed instances. Never `killall -HUP
        # tinyproxy` (kills instances) and never block on `uhttpd restart` (hung 16x on 2026-11-18).
        remote_script = (
            "mkdir -p /etc/tinyproxy; "
            "printf '%s\\n' " + allow_items + " > /etc/tinyproxy/allow.list.new; "
            "if cmp -s /etc/tinyproxy/allow.list.new /etc/tinyproxy/allow.list; then "
            "rm -f /etc/tinyproxy/allow.list.new; else "
            "mv /etc/tinyproxy/allow.list.new /etc/tinyproxy/allow.list; "
            "grep -q 'allow.list' /root/generate_all_proxies.sh 2>/dev/null && "
            "/bin/sh /root/generate_all_proxies.sh >/dev/null 2>&1; fi; "
            "fwchg=0; "
            "uci show uhttpd.main.listen_http | grep -q '0.0.0.0:19080' || { "
            "uci add_list uhttpd.main.listen_http='0.0.0.0:19080'; "
            "uci commit uhttpd; ( /etc/init.d/uhttpd restart >/dev/null 2>&1 & ); }; "
            "uci -q get firewall.allow_scanguard_wan >/dev/null || { fwchg=1; "
            "uci add firewall rule >/dev/null; "
            "uci rename firewall.@rule[-1]='allow_scanguard_wan'; "
            "uci set firewall.allow_scanguard_wan.name='Allow-ScanGuard-WAN'; "
            "uci set firewall.allow_scanguard_wan.src='wan'; "
            "uci set firewall.allow_scanguard_wan.dest_port='19080'; "
            "uci set firewall.allow_scanguard_wan.proto='tcp'; "
            "uci set firewall.allow_scanguard_wan.target='ACCEPT'; "
            "uci commit firewall; }; "
            "uci -q get firewall.allow_r3g_proxy_wan >/dev/null || { fwchg=1; "
            "uci add firewall rule >/dev/null; "
            "uci rename firewall.@rule[-1]='allow_r3g_proxy_wan'; "
            "uci set firewall.allow_r3g_proxy_wan.name='Allow-R3G-Proxy-WAN'; "
            "uci set firewall.allow_r3g_proxy_wan.src='wan'; "
            "uci set firewall.allow_r3g_proxy_wan.dest_port='5141-5158'; "
            "uci set firewall.allow_r3g_proxy_wan.proto='tcp'; "
            "uci set firewall.allow_r3g_proxy_wan.target='ACCEPT'; "
            "uci commit firewall; }; "
            "[ \"$fwchg\" = 1 ] && /etc/init.d/firewall restart; "
            "ipset create r3g_scan_guard hash:ip -exist; "
            "iptables -C zone_wan_input -p tcp -m multiport --dports 5141:5158 -m set --match-set r3g_scan_guard src -j ACCEPT 2>/dev/null || "
            "iptables -I zone_wan_input 1 -p tcp -m multiport --dports 5141:5158 -m set --match-set r3g_scan_guard src -j ACCEPT; "
            "true"
        )
        last_error = None
        for host, connect_timeout in ((R3G_TAILSCALE_IP, 2), ("tb.taadaa.click", 5)):
            try:
                with paramiko.SSHClient() as client:
                    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                    client.connect(
                        hostname=host,
                        username="root",
                        password=_r3g_ssh_password(),
                        timeout=connect_timeout,
                    )
                    deploy_r3g_cgi_script(client)
                    _, stdout, stderr = client.exec_command(remote_script, timeout=30)
                    exit_code = stdout.channel.recv_exit_status()
                    if exit_code != 0:
                        raise RuntimeError(stderr.read().decode(errors="replace"))
                print(f"[OK] R3G whitelist synchronized via {host}: {ip}")
                return True
            except Exception as e:
                last_error = e
                print(f"[WARN] R3G whitelist sync via {host} failed: {e}", file=sys.stderr)
        raise last_error
    except Exception as e:
        print(f"[WARN] R3G whitelist synchronization failed: {e}", file=sys.stderr)
        return False


def get_mikrotik_wan_ip():
    """Query MikroTik REST API for pppoe-out1 address."""
    try:
        url = f"http://{MIKROTIK_IP}:{MIKROTIK_PORT}/rest/ip/address?interface=pppoe-out1"
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {MIKROTIK_AUTH}"})
        data = json.loads(urllib.request.urlopen(req, timeout=5).read())
        if data:
            return data[0]["address"].split("/")[0]
    except Exception as e:
        print(f"[WARN] MikroTik query failed: {e}", file=sys.stderr)
    return None


def get_pc_kibe_ip():
    """Get PC Kibe public IP via ipify."""
    try:
        return urllib.request.urlopen(PC_KIBE_URL, timeout=5).read().decode().strip()
    except Exception as e:
        print(f"[WARN] ipify query failed: {e}", file=sys.stderr)
    return None


CF_LOCAL_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "cloudflare.local.json")
# Hermes cron runs a copy from %LOCALAPPDATA%\hermes\scripts -> also look in the repo.
CF_LOCAL_CONFIG_FALLBACK = r"D:\Taadaa\AI-Tools\config\cloudflare.local.json"
PC_KIBE_FQDN = "kibe-fpt.taadaa.click"


def _load_cf_config():
    cfg = {}
    for path in (os.environ.get("CF_LOCAL_CONFIG"), CF_LOCAL_CONFIG, CF_LOCAL_CONFIG_FALLBACK):
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            break
    for key, env in (("auth_email", "CF_AUTH_EMAIL"), ("auth_key", "CF_AUTH_KEY"), ("api_token", "CF_API_TOKEN"), ("zone_id", "CF_ZONE_ID"), ("record_name", "CF_PC_RECORD")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    cfg.setdefault("record_name", PC_KIBE_FQDN)
    return cfg


def sync_pc_kibe_ddns(pc_ip):
    """Keep kibe-fpt.taadaa.click = PC Kibe public (FPT, dynamic) IP.

    Routers that cannot be reached remotely (Khoa) whitelist this FQDN in a
    RouterOS address-list, so a PC IP change needs no login on those routers.
    Returns True when the record is correct (updated or already matching).
    """
    try:
        ip = str(ipaddress.ip_address(pc_ip))
    except (ValueError, TypeError):
        return False
    cfg = _load_cf_config()
    name = cfg["record_name"]
    if not cfg.get("zone_id") or not (cfg.get("api_token") or (cfg.get("auth_email") and cfg.get("auth_key"))):
        print("[WARN] Cloudflare creds missing (config/cloudflare.local.json or CF_* env) -> skip PC DDNS", file=sys.stderr)
        return False
    if cfg.get("api_token"):
        headers = {"Authorization": f"Bearer {cfg['api_token']}"}
    else:
        headers = {"X-Auth-Email": cfg["auth_email"], "X-Auth-Key": cfg["auth_key"]}
    headers["Content-Type"] = "application/json"
    base = f"https://api.cloudflare.com/client/v4/zones/{cfg['zone_id']}/dns_records"

    def call(url, method="GET", body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        found = call(f"{base}?type=A&name={urllib.parse.quote(name)}").get("result") or []
        body = {"type": "A", "name": name, "content": ip, "ttl": 60, "proxied": False}
        if found and found[0].get("content") == ip:
            return True
        if found:
            res = call(f"{base}/{found[0]['id']}", "PUT", body)
        else:
            res = call(base, "POST", body)
        if not res.get("success"):
            print(f"[WARN] Cloudflare update {name} failed: {res.get('errors')}", file=sys.stderr)
            return False
        print(f"[OK] {name} -> {ip}")
        return True
    except Exception as e:
        print(f"[WARN] PC DDNS update failed: {e}", file=sys.stderr)
        return False


def load_state():
    """Load last-known IPs from state file."""
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    """Save current IPs to state file."""
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def get_box_scan_guard():
    """Login to MobiProxy and get current scan_guard IPs."""
    try:
        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

        # Login
        with opener.open(f"{BOX_URL}/login.php", timeout=10) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            csrf = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
            if not csrf:
                return None
            csrf = csrf.group(1)

        login_data = urllib.parse.urlencode({"_csrf": csrf, "password": BOX_PASS}).encode("utf-8")
        with opener.open(f"{BOX_URL}/login.php", data=login_data, timeout=10) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
            csrf2_match = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
            if not csrf2_match:
                return None
            csrf2 = csrf2_match.group(1)

        # Get scan_guard
        req = urllib.request.Request(f"{BOX_URL}/api.php?action=proxy.scan_guard.get")
        with opener.open(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            return data, csrf2, opener
    except Exception as e:
        print(f"[WARN] get_box_scan_guard failed: {e}", file=sys.stderr)
        return None


def update_box_scan_guard(ips_text, csrf2, opener, enabled=True):
    """POST scan_guard.save to MobiProxy."""
    payload = json.dumps({"_csrf": csrf2, "enabled": enabled, "allowed_ips": ips_text}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf2,
        "X-Requested-With": "XMLHttpRequest",
    }
    req = urllib.request.Request(f"{BOX_URL}/api.php?action=proxy.scan_guard.save", data=payload, headers=headers)
    with opener.open(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def sync_mikrotik_mobiproxy_dnat(box_domain="khoa.taadaa.click"):
    """Resolve box domain and update MikroTik DNAT_KIBE_M rules if IP changed."""
    try:
        box_ip = socket.gethostbyname(box_domain)
    except Exception as e:
        print(f"[WARN] DNS resolution failed for {box_domain}: {e}", file=sys.stderr)
        return False

    try:
        url = f"http://{MIKROTIK_IP}:{MIKROTIK_PORT}/rest/ip/firewall/nat"
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {MIKROTIK_AUTH}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            rules = json.loads(resp.read().decode())

        dnat_rules = [r for r in rules if "TO_KHOA" in r.get("comment", "")]
        if not dnat_rules:
            return False

        rules_to_update = [r for r in dnat_rules if r.get("to-addresses") != box_ip]
        if not rules_to_update:
            state = load_state()
            if state.get("box_dnat_ip") != box_ip:
                state["box_dnat_ip"] = box_ip
                save_state(state)
            return True

        updated_count = 0
        for r in rules_to_update:
            rule_id = r.get(".id") or r.get("id")
            patch_url = f"{url}/{rule_id}"
            payload = json.dumps({"to-addresses": box_ip}).encode("utf-8")
            preq = urllib.request.Request(
                patch_url,
                data=payload,
                headers={"Authorization": f"Basic {MIKROTIK_AUTH}", "Content-Type": "application/json"},
                method="PATCH",
            )
            with urllib.request.urlopen(preq, timeout=5) as presp:
                if getattr(presp, "status", 200) < 300:
                    updated_count += 1

        state = load_state()
        state["box_dnat_ip"] = box_ip
        save_state(state)
        print(f"[OK] Updated {updated_count} DNAT_KIBE_M rules to-addresses to {box_ip}")
        return True
    except Exception as e:
        print(f"[WARN] MikroTik DNAT sync failed: {e}", file=sys.stderr)
        return False


def sync_mikrotik_r3g_dnat(r3g_domain="tb.taadaa.click"):
    """Resolve R3G domain and update MikroTik DNAT_ADMIN_M rules if IP changed."""
    try:
        r3g_ip = socket.gethostbyname(r3g_domain)
    except Exception as e:
        print(f"[WARN] DNS resolution failed for {r3g_domain}: {e}", file=sys.stderr)
        return False

    try:
        url = f"http://{MIKROTIK_IP}:{MIKROTIK_PORT}/rest/ip/firewall/nat"
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {MIKROTIK_AUTH}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            rules = json.loads(resp.read().decode())

        dnat_rules = [r for r in rules if "DNAT_ADMIN_M" in r.get("comment", "")]
        if not dnat_rules:
            return False

        rules_to_update = [r for r in dnat_rules if r.get("to-addresses") != r3g_ip]
        hairpin_rules = [r for r in rules if "HAIRPIN_MASQ_FOR_R3G_PROXY" in r.get("comment", "") and r.get("dst-address") != r3g_ip]
        if not rules_to_update and not hairpin_rules:
            state = load_state()
            if state.get("r3g_dnat_ip") != r3g_ip:
                state["r3g_dnat_ip"] = r3g_ip
                save_state(state)
            return False

        updated_count = 0
        for r in rules_to_update:
            rule_id = r.get(".id") or r.get("id")
            patch_url = f"{url}/{rule_id}"
            payload = json.dumps({"to-addresses": r3g_ip}).encode("utf-8")
            preq = urllib.request.Request(
                patch_url,
                data=payload,
                headers={"Authorization": f"Basic {MIKROTIK_AUTH}", "Content-Type": "application/json"},
                method="PATCH",
            )
            with urllib.request.urlopen(preq, timeout=5) as presp:
                if getattr(presp, "status", 200) < 300:
                    updated_count += 1
        for r in hairpin_rules:
            rule_id = r.get(".id") or r.get("id")
            patch_url = f"{url}/{rule_id}"
            payload = json.dumps({"dst-address": r3g_ip}).encode("utf-8")
            preq = urllib.request.Request(
                patch_url,
                data=payload,
                headers={"Authorization": f"Basic {MIKROTIK_AUTH}", "Content-Type": "application/json"},
                method="PATCH",
            )
            with urllib.request.urlopen(preq, timeout=5) as presp:
                if getattr(presp, "status", 200) < 300:
                    updated_count += 1

        state = load_state()
        state["r3g_dnat_ip"] = r3g_ip
        save_state(state)
        print(f"[OK] Updated {updated_count} DNAT_ADMIN_M rules to-addresses to {r3g_ip}")
        return True
    except Exception as e:

        print(f"[WARN] MikroTik R3G DNAT sync failed: {e}", file=sys.stderr)
        return False


def main():
    sync_mikrotik_mobiproxy_dnat()
    sync_mikrotik_r3g_dnat()
    mikrotik_ip = get_mikrotik_wan_ip()
    pc_ip = get_pc_kibe_ip()
    if pc_ip:
        sync_pc_kibe_ddns(pc_ip)

    if not mikrotik_ip and not pc_ip:
        print("[SILENT] Both IPs unreachable, skipping.")
        return

    state = load_state()
    new_state = {
        "mikrotik_ip": mikrotik_ip or state.get("mikrotik_ip"),
        "pc_ip": pc_ip or state.get("pc_ip"),
    }

    # Compare with last known
    r3g_changed = sync_mikrotik_r3g_dnat()
    ip_changed = (new_state["mikrotik_ip"] != state.get("mikrotik_ip") or new_state["pc_ip"] != state.get("pc_ip"))

    ips_text = ""
    if new_state["mikrotik_ip"]:
        ips_text += new_state["mikrotik_ip"] + "\n"
    if new_state["pc_ip"]:
        ips_text += new_state["pc_ip"] + "\n"

    # R3G is tracked separately from the MobiProxy box: when the box is down the
    # function returns before saving state, which used to re-SSH R3G every minute
    # (2026-11-18). Sync R3G only when its inputs changed or the last sync failed.
    r3g_key = [new_state["mikrotik_ip"], new_state["pc_ip"]]
    # mikrotik_ip la None khi pppoe-out1 dang quay so/API loi -> KHONG sync (tranh ghi IP cu tu state vao R3G)
    if mikrotik_ip and (r3g_changed or state.get("r3g_synced_for") != r3g_key):
        ok = bool(new_state["mikrotik_ip"]) and sync_r3g_whitelist(new_state["mikrotik_ip"])
        update_r3g_scan_guard(ips_text)
        if ok:
            state["r3g_synced_for"] = r3g_key
            save_state(state)

    if not ip_changed and state.get("updated"):
        # No change for the box
        return

    result = get_box_scan_guard()
    if not result:
        print("[WARN] Failed to login to MobiProxy box.", file=sys.stderr)
        return

    scan_data, csrf2, opener = result
    resp = update_box_scan_guard(ips_text, csrf2, opener)

    state.update(new_state)
    state["updated"] = True
    save_state(state)

    print(f"[OK] Scan Guard updated: MikroTik={new_state['mikrotik_ip']}, PC={new_state['pc_ip']}")


if __name__ == "__main__":
    main()
