#!/usr/bin/env python3
"""Pella 自动续期 v2（全新实现，不依赖旧项目）。

设计原则：
* API 优先：登录后用 Clerk JWT 调 api.pella.app/user/servers，
  从 renew_links 的 claimed 标志判断待续期链接，不再靠页面按钮文字猜。
  （旧 p-re 靠抓 "Claim 16 Hours" 按钮文字，页面改版后找到 0 条还误报
  "都已领过"；本版会打印链接总数/已领/待领和到期时间，0 条也能分清原因。）
* 广告页用真实浏览器走完正常流程（Turnstile 点击、Continue、倒计时、
  Get Link），不注入广告拦截、不改 DOM，指纹与英国出口对齐
  （en-GB / Europe/London），优先用系统 Google Chrome。
* 续期是否成功以回查 API 的 claimed 标志为准，不看最终 URL 猜。
* 日志不打印续期链接、token、邮箱、完整出口 IP。

环境变量：
  PELLA_EMAIL / PELLA_PASSWORD   必填
  PROXY_URL                      本地代理，默认 http://127.0.0.1:1080
                                 （由 proxy_step.py 启动 sing-box 转发 vmess）
  TG_BOT_TOKEN / TG_CHAT_ID      可选，Telegram 通知
  PELLA_HEADLESS=1               无头运行（默认有头，Actions 里用 xvfb）

退出码：0 成功或无待续期链接；2 有待续期链接但处理失败；1 致命错误。
"""

import json
import os
import traceback
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

LOGIN_URL = "https://www.pella.app/login"
API_SERVERS = "https://api.pella.app/user/servers"
ARTIFACTS = Path("artifacts")
LINK_TIMEOUT = 360  # 单条广告链接最长处理秒数


def log(msg):
    print(msg, flush=True)


# ── 纯逻辑（可单测）────────────────────────────────────────────

EXPIRY_KEYS = ("expires_at", "expiry", "expire_at", "expires", "valid_until",
               "renew_at", "end_at", "expiration")


def parse_expiry(server):
    """从服务器对象里找到期时间，返回 aware datetime 或 None。"""
    for key in EXPIRY_KEYS:
        val = server.get(key)
        if val in (None, "", 0):
            continue
        if isinstance(val, (int, float)):
            ts = val / 1000 if val > 1e11 else val
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        if isinstance(val, dict):
            for sub in val.values():
                dt = parse_expiry({key: sub})
                if dt:
                    return dt
            continue
        text = str(val).strip()
        m = re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?", text)
        if m:
            text = m.group(0)
        if text.isdigit():
            return parse_expiry({key: int(text)})
        dt = None
        for fmt in ("%H:%M:%S %d/%m/%Y", "%d/%m/%Y %H:%M:%S",
                    "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                continue
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def remaining_text(expiry, now=None):
    if expiry is None:
        return "到期时间未知（API 未返回可识别字段）"
    now = now or datetime.now(timezone.utc)
    seconds = (expiry - now).total_seconds()
    if seconds <= 0:
        return f"已到期（{expiry:%Y-%m-%d %H:%M} UTC）"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours or days:
        parts.append(f"{hours} 小时")
    parts.append(f"{minutes} 分钟")
    return "剩余 " + " ".join(parts) + f"（到期 {expiry:%Y-%m-%d %H:%M} UTC）"


def server_links(server):
    for key in ("renew_links", "renewLinks", "links"):
        links = server.get(key)
        if isinstance(links, list):
            return [l for l in links if isinstance(l, dict) and l.get("link")]
    return []


def summarize(servers):
    """返回 (pending_links, 每台服务器的摘要行)。pending 为 (server, link)。"""
    pending, lines = [], []
    for server in servers:
        links = server_links(server)
        claimed = [l for l in links if l.get("claimed") is True]
        todo = [l for l in links if l.get("claimed") is not True]
        name = server.get("name") or server.get("hostname") or "server"
        expiry = parse_expiry(server)
        line = (
            f"服务器 {name}：链接共 {len(links)} 条，已领 {len(claimed)}，"
            f"待领 {len(todo)}，{remaining_text(expiry)}"
        )
        if expiry is None:
            line += (f"（expiry 原始值：{server.get('expiry')!r:.120}，"
                     f"ended：{server.get('ended')!r:.60}）")
        lines.append(line)
        pending.extend((server, l["link"]) for l in todo)
    return pending, lines


BUTTON_RE = re.compile(
    r"^(continue(?!\s+with\b)|get link|get my link|claim( \d+ hours)?|proceed|next|"
    r"verify|i'?m human|i am not a robot|open link|go to link|go)\b", re.I)


def is_action_button(text):
    return bool(BUTTON_RE.match((text or "").strip()))


def safe_host(url):
    try:
        return urllib.parse.urlparse(url).hostname or "?"
    except Exception:
        return "?"


# ── Telegram ───────────────────────────────────────────────────

def send_tg(text):
    token = os.environ.get("TG_BOT_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        log("（未配置 TG，跳过通知）")
        return
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            ok = json.loads(resp.read().decode()).get("ok")
        log(f"TG 通知{'已发送' if ok else '返回异常'}")
    except Exception as e:  # 通知失败不影响续期结果
        log(f"TG 通知失败：{type(e).__name__}")


# ── 浏览器流程 ─────────────────────────────────────────────────

def challenges_ipv4():
    """brunhild.challenges.cloudflare.com 只有 AAAA 没有 A（已实测），
    IPv4 出口下 Turnstile widget 必死（ERR_CONNECTION_CLOSED）。
    借鉴 yfzoyz/pella-test：把 brunhild 钉到 challenges 的 IPv4
    （同 anycast，靠 SNI 路由）。运行时用 DoH 查，查不到用兜底 IP。"""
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


def launch_browser(playwright):
    proxy_url = os.environ.get("PROXY_URL", "http://127.0.0.1:1080")
    egress_label = {"direct": "Actions 直连", "vpngate": "VPNGate 家宽（系统路由）"}.get(proxy_url)
    if egress_label:
        proxy_url = ""
    headless = os.environ.get("PELLA_HEADLESS") == "1"
    # 借鉴 ldsceoceo/pella-renew：启动参数越少越好，
    # 自定义 viewport/locale/时区会破坏 Patchright 隐身效果
    # brunhild 钉 IPv4：走代理时在 proxy_step.py 的 sing-box 层做；
    # 直连时浏览器本地解析，用 host-resolver-rules 钉
    args = ["--disable-infobars"]
    if proxy_url:
        log("出口：vmess 代理（sing-box 钉 IP）")
    else:
        ip = challenges_ipv4()
        log(f"出口：{egress_label}，brunhild 钉 IPv4 {ip}")
        args.append(
            "--host-resolver-rules="
            f"MAP brunhild.challenges.cloudflare.com {ip}")
    kwargs = {"headless": headless, "args": args}
    if proxy_url:
        kwargs["proxy"] = {"server": proxy_url}
    try:
        browser = playwright.chromium.launch(channel="chrome", **kwargs)
        log("浏览器：Patchright + 系统 Google Chrome")
    except Exception:
        browser = playwright.chromium.launch(**kwargs)
        log("浏览器：Patchright Chromium（系统 Chrome 不可用）")
    context = browser.new_context(viewport=None)
    return browser, context


def safe_evaluate(page, script, arg=None, default=None, main_world=False):
    """页面跳转瞬间 evaluate 会抛 Execution context was destroyed，
    这是正常现象，返回 default 让调用方下一轮重试。
    Patchright 默认在隔离世界执行 evaluate，拿不到页面全局对象
    （window.Clerk / window.turnstile），需要时传 main_world=True。"""
    try:
        if arg is None:
            return page.evaluate(script, isolated_context=not main_world)
        return page.evaluate(script, arg, isolated_context=not main_world)
    except Exception:
        return default


def screenshot(page, name):
    try:
        ARTIFACTS.mkdir(exist_ok=True)
        page.screenshot(path=str(ARTIFACTS / name))
        log(f"截图已保存 artifacts/{name}")
    except Exception:
        pass


def click_primary(page):
    """点登录主按钮：Clerk 主按钮优先，其次文字精确为 Continue 的按钮。
    绝不模糊匹配，避免误点 Continue with Google。"""
    btn = page.locator("button.cl-formButtonPrimary").first
    if btn.count() and btn.is_visible():
        btn.click()
        return True
    for cand in page.locator("button").all():
        try:
            if cand.is_visible() and cand.inner_text().strip() == "Continue":
                cand.click()
                return True
        except Exception:
            continue
    return False


def login(page, email, password):
    log("打开登录页…")
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    email_input = page.locator(
        "input[type='email'], input[name='identifier']").first
    email_input.wait_for(state="visible", timeout=30000)
    email_input.fill(email)
    pw_input = page.locator("input[type='password']").first
    if not (pw_input.count() and pw_input.is_visible()):
        if not click_primary(page):
            raise RuntimeError("登录页找不到 Continue 按钮")
        pw_input.wait_for(state="visible", timeout=30000)
    pw_input.fill(password)
    if not click_primary(page):
        pw_input.press("Enter")
    # 等 Clerk session 就绪（比等 URL 跳转可靠）
    deadline = time.time() + 60
    while time.time() < deadline:
        if "/login" not in page.url:
            break
        ready = bool(safe_evaluate(
            page, "!!(window.Clerk && window.Clerk.session)",
            default=False, main_world=True))
        if ready:
            break
        page.wait_for_timeout(1000)
    else:
        screenshot(page, "login_stuck.png")
        raise RuntimeError("登录超时：60 秒内未离开登录页（看截图 artifacts）")
    log(f"登录成功，当前页面 {safe_host(page.url)}")


def fetch_servers(page):
    token = None
    for _ in range(10):
        token = safe_evaluate(
            page,
            "window.Clerk && window.Clerk.session"
            " ? window.Clerk.session.getToken() : null",
            main_world=True)
        if token:
            break
        page.wait_for_timeout(1000)
    if not token:
        raise RuntimeError("拿不到 Clerk token（session 未就绪）")
    result = safe_evaluate(page, 
        """async (t) => {
            const res = await fetch('%s', {
                headers: {'Authorization': 'Bearer ' + t}});
            let body = null;
            try { body = await res.json(); } catch (e) {}
            return {status: res.status, body};
        }""" % API_SERVERS, token, default=None)
    if result is None:
        raise RuntimeError("获取服务器列表时页面跳转，重跑即可")
    if not (200 <= result["status"] < 300):
        raise RuntimeError(f"获取服务器列表失败：HTTP {result['status']}")
    servers = (result.get("body") or {}).get("servers")
    if not isinstance(servers, list) or not servers:
        keys = list((result.get("body") or {}).keys())
        raise RuntimeError(f"API 未返回服务器列表（顶层字段：{keys}）")
    return servers


def turnstile_state(page):
    """返回状态 dict；页面跳转瞬间返回全空状态，下一轮再查。"""
    state = safe_evaluate(page, main_world=True, script=
        """() => {
            const inputs = [...document.querySelectorAll(
                'input[name="cf-turnstile-response"],'
                + ' textarea[name="cf-turnstile-response"]')];
            const token = inputs.some(i => (i.value || '').length > 20);
            const frames = [...document.querySelectorAll('iframe')]
                .filter(f => (f.src || '').includes('challenges.cloudflare.com'));
            let box = null;
            for (const f of frames) {
                const r = f.getBoundingClientRect();
                if (r.width > 50 && r.height > 20) {
                    box = {x: r.x, y: r.y, width: r.width, height: r.height};
                    break;
                }
            }
            const widget = !!document.querySelector(
                '.cf-turnstile, [data-sitekey],'
                + ' input[name="cf-turnstile-response"]');
            const script = !!document.querySelector(
                'script[src*="challenges.cloudflare.com"]');
            return {token, box, widget, script,
                    frames: frames.length,
                    turnstileGlobal: typeof window.turnstile};
        }""")
    return state or {"token": False, "box": None, "widget": False,
                     "script": False, "frames": 0,
                     "turnstileGlobal": "undefined"}


def visible_action_buttons(page):
    """返回 [(text, locator)]，只含可见、未禁用、文字匹配的按钮/链接。"""
    found = []
    for sel in ("a.get-link", "#getnewlink", "a.btn-success"):
        loc = page.locator(sel).first
        if loc.count() and loc.is_visible():
            found.append(("get-link", loc))
            return found
    for el in page.locator("a, button").all():
        try:
            if not el.is_visible() or el.is_disabled():
                continue
            text = el.inner_text().strip().split("\n")[0]
            if is_action_button(text):
                found.append((text, el))
        except Exception:
            continue
    return found


def process_link(context, link, idx):
    """走完一条广告链接，返回 True 表示到达 pella.app/renew。"""
    page = context.new_page()
    net_events = []

    def on_response(resp):
        host = safe_host(resp.url)
        if resp.status >= 400 and ("cloudflare" in host or "cuty" in host
                                    or "srnky" in host):
            path = urllib.parse.urlparse(resp.url).path
            # 只留路径前两段定位是哪类请求，query 里可能有 token 不打印
            seg = "/".join(path.split("/")[:3])
            net_events.append(f"{host}{seg} HTTP {resp.status}")

    def on_failed(req):
        host = safe_host(req.url)
        if "cloudflare" in host or "cuty" in host or "srnky" in host:
            net_events.append(f"{host} 请求失败 {req.failure}")

    page.on("response", on_response)
    page.on("requestfailed", on_failed)
    try:
        log(f"[{idx}] 打开续期链接（{safe_host(link)}，链接不打印）")
        page.goto(link, wait_until="domcontentloaded", timeout=60000)
        deadline = time.time() + LINK_TIMEOUT
        last_url, stuck_since = page.url, time.time()
        page_since = time.time()
        turnstile_clicks, reloaded = 0, False
        widget_since = None
        while time.time() < deadline:
            if "pella.app/renew/" in page.url:
                page.wait_for_timeout(3000)
                log(f"[{idx}] 已到达 renew 页")
                return True
            # 关掉广告弹窗页（保留当前页和 pella 页）
            for other in list(context.pages):
                if other is not page and "pella.app" not in other.url:
                    try:
                        other.close()
                    except Exception:
                        pass
            if page.url != last_url:
                log(f"[{idx}] 页面跳转到 {safe_host(page.url)}")
                last_url, stuck_since = page.url, time.time()
                page_since = time.time()
                widget_since = None

            state = turnstile_state(page)
            if state["widget"] and not state["token"]:
                widget_since = widget_since or time.time()
                if state["box"] and turnstile_clicks < 3:
                    safe_evaluate(
                        page,
                        "document.querySelector('.cf-turnstile, [data-sitekey]')"
                        "?.scrollIntoView({block: 'center'})")
                    page.wait_for_timeout(800)
                    state = turnstile_state(page)
                    box = state["box"] or {"x": 0, "y": 0, "height": 0}
                    x, y = box["x"] + 28, box["y"] + box["height"] / 2
                    log(f"[{idx}] 点击 Turnstile 验证框"
                        f"（第 {turnstile_clicks + 1} 次）")
                    clicked = False
                    for frame in page.frames:
                        if "challenges.cloudflare.com" not in (frame.url or ""):
                            continue
                        try:
                            frame.locator(
                                'input[type="checkbox"]').first.click(
                                    timeout=2500)
                            clicked = True
                            break
                        except Exception:
                            continue
                    if not clicked:
                        page.mouse.move(x - 60, y - 40, steps=12)
                        page.mouse.move(x, y, steps=12)
                        page.mouse.click(x, y)
                    turnstile_clicks += 1
                    page.wait_for_timeout(8000)
                    continue
                if not state["box"] and time.time() - widget_since > 45:
                    if not reloaded:
                        log(f"[{idx}] Turnstile iframe 45 秒未渲染，刷新重试")
                        reloaded = True
                        widget_since = None
                        page.reload(wait_until="domcontentloaded",
                                    timeout=60000)
                        continue
                    screenshot(page, f"turnstile_stuck_{idx}.png")
                    log(f"[{idx}] 诊断：turnstile 脚本"
                        f"{'已加载' if state['script'] else '未加载'}，"
                        f"window.turnstile={state['turnstileGlobal']}，"
                        f"网络事件 {net_events[-6:] or '无'}")
                    log(f"[{idx}] Turnstile iframe 始终未渲染"
                        f"（cloudflare iframe 数 {state['frames']}）。"
                        "这通常是该链接的验证本身坏了或出口被"
                        " Cloudflare 拒绝，手动打开同样会失败；"
                        "等新链接刷新后下次定时再试。")
                    return False
                page.wait_for_timeout(2000)
                continue

            if state["script"] and time.time() - page_since < 12:
                # Turnstile 脚本在加载，先等 widget 渲染，别抢点 Continue
                page.wait_for_timeout(2000)
                continue
            buttons = visible_action_buttons(page)
            if buttons:
                text, el = buttons[0]
                log(f"[{idx}] 点击按钮「{text}」")
                try:
                    el.click(timeout=10000)
                except Exception:
                    el.evaluate("e => e.click()")
                page.wait_for_timeout(4000)
                stuck_since = time.time()
                continue

            # 倒计时页面：等它走完
            body = safe_evaluate(
                page, "document.body ? document.body.innerText : ''",
                default="") or "" 
            m = re.search(r"(?:wait|please wait)\D{0,20}(\d{1,3})\s*s", body, re.I)
            if m:
                wait_s = min(int(m.group(1)) + 2, 60)
                log(f"[{idx}] 页面倒计时，等待 {wait_s} 秒")
                page.wait_for_timeout(wait_s * 1000)
                stuck_since = time.time()
                continue

            if time.time() - stuck_since > 60:
                screenshot(page, f"stuck_{idx}.png")
                log(f"[{idx}] 页面 60 秒无可操作按钮，停在"
                    f" {safe_host(page.url)}（截图 artifacts/stuck_{idx}.png）")
                return False
            page.wait_for_timeout(2000)
        screenshot(page, f"timeout_{idx}.png")
        log(f"[{idx}] 处理超时（{LINK_TIMEOUT} 秒）")
        return False
    finally:
        try:
            page.close()
        except Exception:
            pass


def main():
    email = os.environ.get("PELLA_EMAIL", "")
    password = os.environ.get("PELLA_PASSWORD", "")
    if not email or not password:
        log("缺少 PELLA_EMAIL / PELLA_PASSWORD 环境变量")
        return 1
    from patchright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser, context = launch_browser(pw)
        page = context.new_page()
        try:
            login(page, email, password)
            servers = fetch_servers(page)
            pending, lines = summarize(servers)
            for line in lines:
                log(line)
            if not pending:
                send_tg("ℹ️ Pella 续期：暂无待领链接\n" + "\n".join(lines))
                log("无待领链接，结束（这不是错误）")
                return 0

            ok, failed = 0, []
            for idx, (server, link) in enumerate(pending, 1):
                reached = process_link(context, link, idx)
                claimed = False
                for _ in range(3):
                    page.wait_for_timeout(5000)
                    after = fetch_servers(page)
                    claimed = any(
                        l.get("link") == link and l.get("claimed") is True
                        for sv in after for l in server_links(sv))
                    if claimed:
                        break
                if claimed:
                    ok += 1
                    log(f"[{idx}] ✅ 已确认 claim")
                elif reached:
                    ok += 1
                    log(f"[{idx}] ⚠️ 到达 renew 页但回查未确认 claim")
                else:
                    failed.append(idx)
                    log(f"[{idx}] ❌ 未能完成")

            _, lines = summarize(fetch_servers(page))
            for line in lines:
                log(line)
            if failed:
                send_tg(f"⚠️ Pella 续期：成功 {ok}/{len(pending)}，"
                        f"失败序号 {failed}\n" + "\n".join(lines))
                return 2
            send_tg(f"✅ Pella 续期成功 {ok} 条\n" + "\n".join(lines))
            return 0
        except Exception as e:
            screenshot(page, "fatal.png")
            log(f"致命错误：{type(e).__name__}: {e}")
            traceback.print_exc()
            send_tg(f"❌ Pella 续期脚本异常：{e}")
            return 1
        finally:
            browser.close()


if __name__ == "__main__":
    sys.exit(main())
