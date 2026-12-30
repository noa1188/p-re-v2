#!/usr/bin/env python3
"""VPNGate 家宽出口：拉公开节点列表，逐个 OpenVPN 连接，
验证出口非机房后保持连接，浏览器直连走 VPN。"""
import base64, csv, io, json, subprocess, sys, time, urllib.request
from pathlib import Path

WORK = Path("/tmp/vpngate"); WORK.mkdir(parents=True, exist_ok=True)
MAX_TRIES = 8

def run(cmd, timeout=30):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)

def fetch_nodes():
    req = urllib.request.Request("https://www.vpngate.net/api/iphone/",
                                 headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=30).read().decode(errors="replace")
    rows = [l for l in text.splitlines() if l and not l.startswith("*")]
    rows[0] = rows[0].lstrip("#")
    nodes = []
    for r in csv.DictReader(io.StringIO("\n".join(rows))):
        try:
            cfg = base64.b64decode(r["OpenVPN_ConfigData_Base64"]).decode(errors="replace")
        except Exception:
            continue
        if "proto tcp" not in cfg:
            continue
        nodes.append({"name": r["HostName"], "country": r["CountryShort"],
                      "score": int(r["Score"] or 0), "cfg": cfg})
    nodes.sort(key=lambda n: (0 if n["country"] in ("JP", "KR") else 1, -n["score"]))
    return nodes

def try_node(node):
    run("sudo pkill -x openvpn || true", timeout=15); time.sleep(2)
    auth = WORK / "auth.txt"; auth.write_text("vpn\nvpn\n")
    cfg_text = node["cfg"]
    cfg_text += f"\nauth-user-pass {auth}\nredirect-gateway def1\nconnect-timeout 15\nconnect-retry 1\n"
    cfg = WORK / "client.ovpn"; cfg.write_text(cfg_text)
    log = WORK / "openvpn.log"; log.write_text("")
    r = run(f"sudo openvpn --config {cfg} --daemon --log {log}", timeout=20)
    if r.returncode != 0:
        print(f"[WARN] {node['name']} openvpn 启动失败"); return False
    deadline = time.time() + 45
    while time.time() < deadline:
        content = log.read_text(errors="replace")
        if "Initialization Sequence Completed" in content:
            break
        if "AUTH_FAILED" in content:
            print(f"[WARN] {node['name']} 认证失败"); return False
        time.sleep(2)
    else:
        print(f"[WARN] {node['name']} 连接超时"); return False
    # 先换公共 DNS 再验出口：redirect-gateway def1 把 DNS 查询也送进隧道，
    # runner 原带的 Azure DNS 只回答 Azure 内网来源，经 VPN 出口查必超时，
    # 不先换的话好节点也会因 ip-api.com 解析失败被误判不合格
    run("sudo rm -f /etc/resolv.conf && printf 'nameserver 1.1.1.1\\nnameserver 8.8.8.8\\n' | sudo tee /etc/resolv.conf >/dev/null", timeout=15)
    r = run("curl -s --max-time 15 'http://ip-api.com/json/?fields=status,countryCode,hosting'", timeout=20)
    try:
        info = json.loads(r.stdout)
    except Exception:
        info = {}
    if info.get("status") != "success" or info.get("hosting"):
        print(f"[WARN] {node['name']} 出口不合格 country={info.get('countryCode')} hosting={info.get('hosting')}")
        return False
    # brunhild 钉 hosts（公共 DNS 上面已换好）
    r = run("curl -s --max-time 15 -H 'accept: application/dns-json' 'https://cloudflare-dns.com/dns-query?name=challenges.cloudflare.com&type=A'", timeout=20)
    try:
        ip = [a["data"] for a in json.loads(r.stdout).get("Answer", []) if a.get("type") == 1][0]
    except Exception:
        ip = "104.18.94.41"
    run(f"echo '{ip} brunhild.challenges.cloudflare.com' | sudo tee -a /etc/hosts >/dev/null", timeout=10)
    print(f"[INFO] VPNGate 家宽出口已连接: {node['name']} ({info.get('countryCode')}), brunhild 钉 {ip}")
    return True

def main():
    nodes = fetch_nodes()
    print(f"[INFO] VPNGate TCP 节点 {len(nodes)} 个")
    for i, node in enumerate(nodes[:MAX_TRIES], 1):
        print(f"[INFO] 尝试节点 {i}: {node['name']} ({node['country']})")
        try:
            if try_node(node):
                return 0
        except Exception as e:
            print(f"[WARN] {node['name']} 异常: {e}")
    run("sudo pkill -x openvpn || true", timeout=15)
    print("[ERROR] VPNGate 节点全部失败")
    return 1

if __name__ == "__main__":
    sys.exit(main())
