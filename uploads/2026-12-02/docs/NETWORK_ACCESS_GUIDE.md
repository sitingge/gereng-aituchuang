# 局域网、公网与域名调用接入指南

`aistudio-api` 网关默认绑定在 `0.0.0.0:8080`（可通过环境变量 `AISTUDIO_PORT` 或启动参数 `--port` 修改），已开启反代头识别（`X-Forwarded-For` / `X-Forwarded-Proto`）与对外 API 路径（`/v1/*`、`/v1beta/*`、`/health`）的浏览器跨域支持（CORS）。

> [!IMPORTANT]
> **浏览器扩展同步要求不变**：Google PG Cookie 同步扩展仍只在**运行网关的这台电脑本机**通过 `http://127.0.0.1:8080` 推送 Cookie；其他电脑/手机/网页客户端则通过下方对应的局域网、公网 IP 或域名地址来调用对话/生图 API。

---

## 一、局域网调用（同 Wi-Fi / 内网设备直接访问）

适用场景：Windows 电脑跑网关，同一局域网里的手机（SillyTavern / ChatBox）、Mac、Linux 或另一台 Windows 电脑调用。

### 1. 查看本机局域网 IP
- 打开 Web 控制台 → **「系统设置」→「API 密钥与客户端接入」→「局域网 / 公网 / 域名调用接入指南」**，页面会自动列出当前机器检测到的局域网 IPv4。
- 或在 CMD / PowerShell 运行 `ipconfig`，找到当前连接网卡的 `IPv4 地址`（常见如 `192.168.1.100`、`192.168.31.88`、`10.0.0.5`）。

### 2. 放行 Windows 防火墙（推荐仅放行“专用网络”）
以**管理员身份**打开 PowerShell 执行（若改过端口，把 `8080` 换成实际端口）：

```powershell
New-NetFirewallRule -DisplayName "aistudio-api-8080" -Direction Inbound -Protocol TCP -LocalPort 8080 -Action Allow -Profile Private
```

### 3. 客户端填写地址与测试
假设局域网 IP 为 `192.168.1.100`，端口 `8080`：
- **OpenAI 兼容客户端**（Cherry Studio / SillyTavern / NextChat / ChatBox）：
  - API Base URL：`http://192.168.1.100:8080/v1`
  - API Key：若未在 `config.yaml` 配置 `api_keys`，随便填任意字符串即可；若已配置，填其中之一。
- **Google Gemini 原生 SDK / 客户端**：
  - Base URL：`http://192.168.1.100:8080`（系统内部会自动接 `/v1beta`）

```bash
curl http://192.168.1.100:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-your-key" \
  -H "Content-Type: application/json" \
  -d '{"model":"gemini-3.8-flash","messages":[{"role":"user","content":"你好"}]}'
```

---

## 二、公网调用（公网 IP 直连 / 路由器端口映射）

适用场景：部署在带公网 IP 的云服务器，或者家宽有公网 IP 并在路由器做了端口映射。

### 1. 暴露公网前必须完成的安全配置
默认配置中 `api_keys: []` 且未设置 `AISTUDIO_WEB_PASSWORD`。**切勿在未加密的情况下直接暴露到公网**，否则任何扫描到端口的人都能白嫖你的账号额度、甚至打开控制台看到/操作账号状态。

1. **设置 API Key**（二选一）：
   - 在 Web 控制台「系统设置 → API 密钥管理」新增强密钥；或
   - 编辑根目录 `config.yaml`：
     ```yaml
     api_keys:
       - sk-my-strong-secret-key-2026
     ```
2. **设置 Web 管理后台密码**：
   启动服务前设置环境变量（可写入 `.env` 文件）：
   ```env
   AISTUDIO_WEB_PASSWORD=换成你的强管理密码
   ```
   > 若改了 `AISTUDIO_WEB_PASSWORD`，本机浏览器扩展弹窗里的「管理密码」也需要填同一密码，扩展才能继续推送 Cookie。

### 2. 端口开放
- **云服务器**（阿里云 / 腾讯云 / AWS 等）：到云控制台「安全组」入方向放行 TCP `8080`（或反代所需的 `80/443`）；Linux 若启用 `ufw` 需执行 `sudo ufw allow 8080/tcp`。
- **家宽有公网 IP**：在路由器后台配置「端口转发 / 虚拟服务器」，将外部端口（例如 `18080`）映射到本机局域网 `192.168.1.100:8080`。

### 3. 调用方式
- OpenAI Base URL：`http://<你的公网IP>:8080/v1`（若映射成 `18080` 则写 `:18080/v1`）
- Gemini Base URL：`http://<你的公网IP>:8080`

---

## 三、域名调用（推荐：HTTPS 反向代理 / 内网穿透）

适用场景：使用自己的域名 `https://api.yourdomain.com` 对外提供稳定 HTTPS 服务（适配微信小程序、网页端 AI 工具、iOS 客户端等强制要求 HTTPS 的环境）。

### 方案 A：有公网 IP + Nginx 反向代理（含流式输出优化）
把域名 A 记录解析到服务器/家宽公网 IP，然后配置 Nginx（**关键是关闭 `proxy_buffering`，否则流式输出会整段卡完才显示**）：

```nginx
server {
    listen 443 ssl http2;
    server_name api.yourdomain.com;

    ssl_certificate     /etc/letsencrypt/live/api.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/api.yourdomain.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # 关闭代理缓冲，保障 SSE 流式响应实时推送
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding on;
        proxy_read_timeout 300s;
    }
}
```

### 方案 B：有公网 IP + Caddy（零配置自动申请 HTTPS 证书）
```caddyfile
api.yourdomain.com {
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

### 方案 C：家里无公网 IP —— 使用 Cloudflare Tunnel / FRP 绑定域名
如果本机 Windows 没有公网 IPv4，可通过 Cloudflare Tunnel 直接把 `http://127.0.0.1:8080` 映射到你的域名（自带 HTTPS）：

```bash
# 1. 临时体验域名（每次启动生成随机 trycloudflare.com 地址）
cloudflared tunnel --url http://127.0.0.1:8080

# 2. 固定自己域名（在 Cloudflare Zero Trust 后台绑定 Public Hostname -> http://127.0.0.1:8080）
cloudflared tunnel run --token <你的TunnelToken>
```

### 客户端调用域名示例
```python
from openai import OpenAI

client = OpenAI(
    base_url="https://api.yourdomain.com/v1",
    api_key="sk-my-strong-secret-key-2026",
)

resp = client.chat.completions.create(
    model="gemini-3.8-flash",
    messages=[{"role": "user", "content": "Hello"}],
)
print(resp.choices[0].message.content)
```

---

## 四、常见踩坑排查
1. **模型列表能拉取，发消息报 404**：多半是客户端 Base URL 多写或漏写了 `/v1`（OpenAI 类客户端应填 `.../v1`；Google Gemini SDK 填根域名/IP，不要自己加 `/v1beta`）。本网关已支持自动折叠路径双斜杠 `//`。
2. **局域网访问超时**：检查 Windows 当前网络是否处于「公用网络」导致防火墙拦截，或是否开了系统代理/VPN 接管了内网段。
3. **域名调用时流式回复是一整段突然蹦出**：反代层没有关闭缓冲，请在 Nginx 中确认 `proxy_buffering off;`，或在 Caddy 中确认 `flush_interval -1`。
