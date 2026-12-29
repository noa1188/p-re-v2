# Pella Renew v2

Pella.app 免费服务器自动续期，全新实现（2026-12-29），不依赖旧项目。

## 为什么重写

旧脚本靠抓服务器页上 "Claim 16 Hours" 按钮文字找链接，Pella 改版后
按钮/链接形态变了，脚本找到 0 条、剩余时间也读不到，却误报
"两条都已领过"。本版改为 API 优先：

1. 浏览器登录 Pella（Clerk），拿 JWT；
2. 调 `api.pella.app/user/servers`，按 `renew_links[].claimed`
   判断待领链接，并打印每台服务器的链接总数/已领/待领/到期时间；
3. 逐条用浏览器走完广告链接流程（Turnstile、Continue、倒计时、
   Get Link），到达 `pella.app/renew/` 后回查 API 确认 `claimed`；
4. 结果推 Telegram；失败截图存为 Actions artifact（保留 3 天）；
5. 运行记录只保留最近 3 次。

浏览器优先用 runner 系统 Google Chrome，指纹与英国出口对齐
（en-GB / Europe/London），不注入广告拦截、不改 DOM。

## 部署

1. 新建一个 GitHub 仓库（建议私有），把本目录所有文件传上去，
   包括 `.github/workflows/renew.yml`；
2. 仓库 Settings → Secrets and variables → Actions 添加：

   | Secret | 说明 |
   | --- | --- |
   | `PELLA_EMAIL` | Pella 账号邮箱 |
   | `PELLA_PASSWORD` | Pella 账号密码 |
   | `VMESS_PROXY` | 上游节点，整条 `vmess://` 链接（也支持 `socks5://` / `http://`，或改用旧名 `UK_PROXY`） |
   | `TG_BOT_TOKEN` | 可选，Telegram 机器人 token |
   | `TG_CHAT_ID` | 可选，Telegram 通知目标 |

3. Actions → Pella Renew v2 → Run workflow 手动跑一次验证；
4. **关掉旧两个项目（p-re / p-renew）的定时任务**，避免三个脚本
   抢同一批链接、互相报失败。

定时：北京时间每天 06:17 / 14:17 / 22:17 各跑一次。无待领链接时
正常退出并推一条信息通知，不算失败。

## 已知限制

- 广告页的 Turnstile 有时本身是坏的（iframe 不渲染、challenges
  返回 401），手动打开同样失败时，任何脚本都过不了。本版会明确
  报这个原因并截图，等新链接刷新后下一次定时自动重试；
- vmess 节点若是 XHTTP 传输，sing-box 1.11.15 不支持，
  `proxy_step.py` 会直接报错，换 ws/grpc/tcp 节点；
- 本地单测：`python3 checks/test_renew.py`（纯逻辑，不联网）。
