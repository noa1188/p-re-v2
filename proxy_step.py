"""Start sing-box as a local mixed proxy (127.0.0.1:1080) chained to UK_PROXY.

Drop-in replacement for pella-auto-renew's proxy_step.py. Differences from the
original one-liner version:

* UK_PROXY scheme is honoured: socks5:// / socks5h:// -> socks outbound,
  http:// / https:// -> http outbound, vmess:// share link -> vmess
  outbound (tcp/ws/grpc/http/httpupgrade, with or without TLS). The
  original ignored the scheme and always spoke SOCKS5, so an HTTP proxy
  upstream just reset the connection.
* Also accepts the common provider format host:port:user:pass (assumed SOCKS5).
* Empty username/password are omitted instead of sent as empty strings.
* sing-box config is checked, startup is waited on, and on failure the
  sing-box log (sb.log) is printed with credentials/host redacted, instead
  of dying with a bare ConnectionResetError and losing the real reason.
* Exit-IP check tries more than one endpoint, so one site resetting the
  connection does not fail the whole workflow.
"""

import base64
import glob
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.parse
import urllib.request

SING_BOX_URL = (
    "https://github.com/SagerNet/sing-box/releases/download/"
    "v1.14.12/sing-box-1.14.12-linux-amd64.tar.gz"
)
SING_BOX_SHA256 = (
    "46c37c49897680f296d2af2b142ddc02fce6f9db139ffbf51b61389f6c22be2a"
)
LOCAL_PORT = 1080
TEST_URLS = [
    "https://ipinfo.io/ip",
    "https://api.ipify.org",
    "http://ipinfo.io/ip",
]


def parse_proxy(raw):
    """Return (scheme, host, port, username, password) or raise ValueError."""
    raw = (raw or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("UK_PROXY is empty / not set")

    if "://" in raw:
        u = urllib.parse.urlparse(raw)
        scheme = u.scheme.lower()
        if scheme in ("socks", "socks5", "socks5h"):
            scheme = "socks5"
        elif scheme not in ("http", "https"):
            raise ValueError(
                f"unsupported UK_PROXY scheme {scheme!r}; "
                "expected socks5://, http:// or https://"
            )
        host, port = u.hostname, u.port
        username = urllib.parse.unquote(u.username or "")
        password = urllib.parse.unquote(u.password or "")
    else:
        # Provider format host:port[:user:pass]; protocol unknown, assume SOCKS5.
        parts = raw.split(":")
        if len(parts) not in (2, 4):
            raise ValueError(
                "UK_PROXY has no scheme and is not host:port or "
                "host:port:user:pass"
            )
        scheme = "socks5"
        host = parts[0]
        try:
            port = int(parts[1])
        except ValueError:
            raise ValueError("UK_PROXY port is not a number") from None
        username = parts[2] if len(parts) == 4 else ""
        password = parts[3] if len(parts) == 4 else ""
        print("note: UK_PROXY has no scheme, assuming SOCKS5")

    if not host:
        raise ValueError("UK_PROXY has no host")
    if not port:
        raise ValueError("UK_PROXY has no port")
    return scheme, host, port, username, password



def challenges_ipv4():
    """brunhild.challenges.cloudflare.com 只有 AAAA 没有 A，IPv4 出口
    连不上，Turnstile widget 不渲染。查 challenges 的 IPv4 钉过去
    （同 anycast，靠 SNI 路由，借鉴 yfzoyz/pella-test）。"""
    try:
        req = urllib.request.Request(
            "https://cloudflare-dns.com/dns-query"
            "?name=challenges.cloudflare.com&type=A",
            headers={"accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.load(resp)
        ips = [a["data"] for a in data.get("Answer", [])
               if a.get("type") == 1]
        if ips:
            return ips[0]
    except Exception:
        pass
    return "104.18.94.41"


def add_challenges_pin(cfg):
    """在 sing-box 层钉 IP：浏览器走 HTTP 代理时主机名在 CONNECT 里
    交给 sing-box 解析，浏览器自己的 host-rules 管不到这一层。"""
    ip = challenges_ipv4()
    print(f"brunhild/challenges 钉 IPv4: {ip}")
    # 只钉 brunhild（无 A 记录）；challenges 本身有 A，钉它可能
    # 把请求送到不对的 anycast 节点，反而触发 401
    domains = ["brunhild.challenges.cloudflare.com"]
    cfg["dns"] = {
        "servers": [
            {"type": "hosts", "tag": "pin",
             "predefined": {d: ip for d in domains}},
            {"type": "local", "tag": "local"},
        ],
        "rules": [{"domain": domains, "server": "pin"}],
        "final": "local",
        "strategy": "prefer_ipv4",
    }
    cfg["route"] = {
        "rules": [{"action": "resolve", "server": "pin",
                   "domain": domains}],
        "final": "out",
        "default_domain_resolver": "local",
    }
    return cfg

def build_config(scheme, host, port, username, password):
    if scheme == "socks5":
        outbound = {
            "type": "socks",
            "tag": "out",
            "server": host,
            "server_port": port,
            "version": "5",
        }
    else:
        outbound = {
            "type": "http",
            "tag": "out",
            "server": host,
            "server_port": port,
        }
        if scheme == "https":
            outbound["tls"] = {"enabled": True, "server_name": host}
    if username:
        outbound["username"] = username
    if password:
        outbound["password"] = password
    cfg = {
        "log": {"level": "info"},
        "inbounds": [
            {
                "type": "mixed",
                "tag": "in",
                "listen": "127.0.0.1",
                "listen_port": LOCAL_PORT,
            }
        ],
        "outbounds": [outbound],
        "route": {"final": "out"},
    }
    return add_challenges_pin(cfg)


def parse_vmess(raw):
    """Parse a vmess:// share link into a sing-box vmess outbound.

    Returns (outbound, secrets_to_redact, info_string).
    """
    payload = raw.strip()[len("vmess://"):].split("#", 1)[0].strip()
    payload += "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload)
        node = json.loads(decoded.decode("utf-8"))
    except Exception:
        raise ValueError(
            "vmess:// link is not valid base64 JSON; copy the whole link "
            "again, it may have been truncated"
        ) from None

    server = str(node.get("add") or "")
    uuid = str(node.get("id") or "")
    try:
        port = int(node.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not server or not uuid or not port:
        raise ValueError("vmess link is missing add/port/id fields")

    try:
        alter_id = int(node.get("aid") or 0)
    except (TypeError, ValueError):
        alter_id = 0
    outbound = {
        "type": "vmess",
        "tag": "out",
        "server": server,
        "server_port": port,
        "uuid": uuid,
        "security": str(node.get("scy") or "auto"),
        "alter_id": alter_id,
    }

    net = str(node.get("net") or "tcp").lower()
    host = str(node.get("host") or "")
    path = str(node.get("path") or "")
    if net in ("tcp", ""):
        pass
    elif net == "ws":
        ws_path, _, query = path.partition("?")
        transport = {"type": "ws", "path": ws_path or "/"}
        if host:
            transport["headers"] = {"Host": host}
        ed = urllib.parse.parse_qs(query).get("ed", [""])[0]
        if ed.isdigit():
            transport["max_early_data"] = int(ed)
            transport["early_data_header_name"] = "Sec-WebSocket-Protocol"
        outbound["transport"] = transport
    elif net == "grpc":
        outbound["transport"] = {
            "type": "grpc",
            "service_name": path.lstrip("/"),
        }
    elif net in ("http", "h2"):
        transport = {"type": "http", "path": path or "/"}
        if host:
            transport["host"] = [h.strip() for h in host.split(",") if h.strip()]
        outbound["transport"] = transport
    elif net == "httpupgrade":
        transport = {"type": "httpupgrade", "path": path or "/"}
        if host:
            transport["host"] = host
        outbound["transport"] = transport
    elif net in ("xhttp", "splithttp"):
        raise ValueError(
            "this vmess node uses XHTTP transport, which sing-box 1.11.15 "
            "does not support; use a ws/grpc/tcp vmess node instead"
        )
    else:
        raise ValueError(f"unsupported vmess transport net={net!r}")

    tls_on = str(node.get("tls") or "").lower() in ("tls", "true", "1")
    sni = str(node.get("sni") or "")
    if tls_on or sni:
        tls = {"enabled": True, "server_name": sni or host or server}
        if str(node.get("allowInsecure") or "").lower() in ("true", "1"):
            tls["insecure"] = True
        alpn = str(node.get("alpn") or "")
        if alpn:
            tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
        fp = str(node.get("fp") or "")
        if fp:
            tls["utls"] = {"enabled": True, "fingerprint": fp}
        outbound["tls"] = tls

    secrets = [server, uuid, host, sni]
    info = (
        f"UK_PROXY scheme=vmess net={net} "
        f"tls={'yes' if 'tls' in outbound else 'no'} alter_id={alter_id}"
    )
    return outbound, secrets, info


def redact(text, secrets):
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def dump_log(secrets):
    try:
        with open("sb.log", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-40:]
    except OSError:
        print("--- sb.log not found ---")
        return ""
    text = "\n".join(lines)
    print("--- sb.log (last 40 lines, credentials/host redacted) ---")
    print(redact(text, secrets))
    print("--- end sb.log ---")
    return text


def wait_for_port(proc, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def main():
    raw = (os.environ.get("VMESS_PROXY") or os.environ.get("UK_PROXY")
           or os.environ.get("PROXY_UPSTREAM") or "").strip().strip('"').strip("'")
    try:
        if raw.lower().startswith("vmess://"):
            outbound, secrets, info = parse_vmess(raw)
            cfg = {
                "log": {"level": "info"},
                "inbounds": [
                    {
                        "type": "mixed",
                        "tag": "in",
                        "listen": "127.0.0.1",
                        "listen_port": LOCAL_PORT,
                    }
                ],
                "outbounds": [outbound],
                "route": {"final": "out"},
            }
            cfg = add_challenges_pin(cfg)
            print(info)
        else:
            scheme, host, port, username, password = parse_proxy(raw)
            secrets = [host, username, password]
            # Never print host/credentials. Lengths let the owner spot a
            # truncated or mis-encoded secret against the provider panel.
            print(
                f"UK_PROXY scheme={scheme} auth={'yes' if username else 'no'} "
                f"username_len={len(username)} password_len={len(password)}"
            )
            cfg = build_config(scheme, host, port, username, password)
    except ValueError as e:
        print(f"ERROR: {e}")
        print(
            "Set the UK_PROXY secret to socks5://user:pass@host:port "
            "(URL-encode special chars in user/pass), "
            "http://user:pass@host:port, or a vmess:// share link."
        )
        return 1
    with open("sb.json", "w", encoding="utf-8") as f:
        json.dump(cfg, f)

    print("downloading sing-box ...")
    data = urllib.request.urlopen(SING_BOX_URL, timeout=60).read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != SING_BOX_SHA256:
        print(f"ERROR: sing-box download sha256 mismatch: {digest}")
        return 1
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        tf.extractall(".", filter="data")
    shutil.copy(glob.glob("sing-box-*/sing-box")[0], "sing-box-bin")
    os.chmod("sing-box-bin", 0o755)

    check = subprocess.run(
        ["./sing-box-bin", "check", "-c", "sb.json"],
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        print("ERROR: sing-box rejected the generated config:")
        print(redact(check.stdout + check.stderr, secrets))
        return 1

    log = open("sb.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        ["./sing-box-bin", "run", "--disable-color", "-c", "sb.json"],
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    if not wait_for_port(proc):
        print("ERROR: sing-box did not start listening on 127.0.0.1:1080")
        dump_log(secrets)
        return 1
    print("sing-box listening on 127.0.0.1:1080, testing upstream ...")

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(
            {
                "http": f"http://127.0.0.1:{LOCAL_PORT}",
                "https": f"http://127.0.0.1:{LOCAL_PORT}",
            }
        )
    )
    errors = []
    for url in TEST_URLS:
        for attempt in range(2):
            try:
                ip = opener.open(url, timeout=15).read().decode().strip()
                print(f"proxy OK, exit IP: {ip} (via {url})")
                return 0
            except Exception as e:  # noqa: BLE001 - report and try next endpoint
                errors.append(f"{url} try{attempt + 1}: {e}")
                time.sleep(2)

    print("ERROR: local sing-box is up, but every request through the "
          "upstream proxy failed:")
    for e in errors:
        print(" ", e)
    log_text = dump_log(secrets)
    if "incorrect user name or password" in log_text:
        print(
            "DIAGNOSIS: upstream SOCKS5 server was reached and rejected "
            "the username/password. Check: secret copied exactly (compare "
            "username_len/password_len above with the provider panel); "
            "special chars in user/pass URL-encoded (@ %40, # %23, "
            "/ %2F, ? %3F, % %25); proxy not expired / traffic not "
            "exhausted; provider auth mode is username-password, not "
            "IP-whitelist-only (Actions IPs change every run)."
        )
    else:
        print(
            "Likely causes, in order: upstream proxy expired / wrong "
            "username-password; UK_PROXY protocol does not match the proxy "
            "(socks5 vs http); provider blocks GitHub Actions IPs or needs "
            "your IP whitelisted; upstream host/port wrong. Test the same "
            "proxy from your own machine first to split local vs Actions."
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
