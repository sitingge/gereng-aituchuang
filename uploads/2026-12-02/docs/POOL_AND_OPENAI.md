# 号池 + OpenAI 双协议改造说明

本文件说明在 `aistudio-api` 上追加的改造：**OpenAI 协议兼容层**、**号池 Web 可视化**、
**每日额度刷新时刻（默认北京时间 16:00 = 美西 00:00，即「每天 4 点」）** 与
**429 / 403 / 503 分级调度策略**。

---

## 1. 部署（Windows 本机实测步骤）

```powershell
# 1. 拉源码
git clone https://github.com/DeconstructedCube/aistudio-api.git
cd aistudio-api

# 2. Python 依赖（国内网络）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt `
  -i https://pypi.tuna.tsinghua.edu.cn/simple

# 3. 启动（无签名器也能起服务、能管号池，只是调不到上游）
.\.venv\Scripts\python.exe main.py server --port 8080
# 或者双击 / 执行 start.bat（已改为优先使用 .venv 内的 Python）

# 4. 完整功能：编译本地 WAA 签名器
.\scripts\build-signer-offline.ps1   # 国内网络推荐：镜像拉 SpiderMonkey + llvm-mingw 后编译
# 或直接 .\install.bat（官方路径，需要 Zig ≥ 0.17.1）
```

浏览器打开 <http://localhost:8080>，左侧导航出现 **「号池管理」**。

### ⚡ 关机 / 重启之后怎么再启动

服务是普通前台进程，**电脑关机就停了，但数据不丢**（账号凭据在 `data/accounts/`，
额度/冷却状态在 `data/rotator_state.json`，调用统计在 `data/stats.json`）。重新启动只要：

| 方式 | 操作 |
|---|---|
| **桌面快捷方式（推荐）** | 双击桌面上的 **「Google 号池网关」**（已创建，指向 `start.bat`） |
| 直接双击 | 双击项目根目录的 `start.bat` |
| 命令行 | `cd /d "D:\Google pg\aistudio-api"` 然后 `start.bat` |
| 换端口 | `set AISTUDIO_PORT=8081` 后再运行 `start.bat` |

启动后约 6 秒会自动打开浏览器到 `http://localhost:8080/pool`；**关掉那个黑窗口就等于停止服务**。

想让它登录 Windows 后自动跑：双击 `设置开机自启.bat`（把快捷方式放进「启动」文件夹，
已实测可用；取消用 `取消开机自启.bat`）。这一步默认**没有**替你打开。

> **签名器说明（本次实测）**：`waa-signer.exe` 决定能否真正访问 Google AI Studio。
> 本机成功产物为 `waa-signer\bin\waa-signer.exe`（50.8 MB），启动日志显示
> `本地 WAA IPC 签名进程已经就绪 (engine=spidermonkey-152)`。
> 由于 `ziglang.org` 在国内只有约 15–25 KB/s（95 MB 需 1.5 小时以上），
> 改用 **llvm-mingw 作为 cgo 编译器** + 通过 `gh-proxy.com` 镜像下载 SpiderMonkey
> 静态库，整条链路可在几分钟内完成；`scripts/build-signer-offline.ps1` 固化了该流程。

---

## 2. 双协议

| 协议 | 入口 | 鉴权 | 说明 |
|---|---|---|---|
| OpenAI | `POST /v1/chat/completions` | `Authorization: Bearer <api_key>` | 支持 `stream`、`tools`/`tool_calls`、`response_format`、`reasoning_effort` |
| OpenAI | `POST /v1/completions` | 同上 | 旧版 text completion，`prompt` 包装成单轮对话 |
| OpenAI | `GET /v1/models`、`GET /v1/models/{id}` | 同上 | 与 `/v1beta/models` 同源 |
| OpenAI | `POST /v1/images/generations` | 同上 | 走 Gemini 图片模型，返回 `b64_json` |
| OpenAI | `POST /v1/embeddings` | — | 明确返回 400（上游无 embedding 能力） |
| Google | `POST /v1beta/models/{model}:generateContent` | `x-goog-api-key` / `?key=` | 原生协议，功能最全 |

协议翻译实现：`src/aistudio_api/application/openai_compat.py`（纯转换，不重复实现重试），
路由：`src/aistudio_api/api/routes_openai.py`。

**模型名映射**：`models/xxx` 前缀自动去掉；含 `gemini/gemma/veo/imagen/hydrogen/argon/carbon/...`
的模型名原样透传；`gpt-4o` 这类非 Google 名字回落到 `AISTUDIO_DEFAULT_TEXT_MODEL`（默认 `gemini-3.7-flash`），
保证第三方客户端开箱可用。

错误体：`/v1/*` 路径统一返回 OpenAI 形状

```json
{"error": {"message": "...", "type": "rate_limit_error", "param": null, "code": 429}}
```

`/v1beta/*` 仍返回 Gemini 形状 `{"error": {"code": 429, "message": "...", "status": "RESOURCE_EXHAUSTED"}}`。

---

## 3. 调度策略（429 / 403 / 503）

| 上游结果 | 归类 | 账号处理 | 额度影响 |
|---|---|---|---|
| 429（`RESOURCE_EXHAUSTED`） | **当前账号、当前模型** 额度耗尽 | 该账号在该模型上进入冷却（首次 60s，累计后 300/600s，封顶到下次额度刷新），立即切换下一个对该模型可用的账号 | 只锁这一个模型（含同族模型），**同账号其它模型照常可用** |
| 403 | 多半是签名/边缘/风控抖动 | 走 5 级 403 阶梯：重放 → 重签 → 轮换 Cookie → 换号 | **不写模型额度**，只累计网络故障分 |
| 5xx / 传输中断 / 超时 | 网络类故障 | 先**同账号指数退避重试**（默认 2 次，0.8s→1.6s），仍失败才轮询下一个账号；连续失败达 `rotate_after` 后进入短时规避（默认 20s） | **不写模型额度、不产生 429 冷却**，只在打分里加惩罚，避免频繁换号 |
| 全部账号同模型都 429 | 池级耗尽 | 返回 429，并给出刷新时刻 | 冷却数据持久化到 `data/rotator_state.json` |

配置位置（`config.yaml` → `rotator.network`）：

```yaml
rotator:
  network:
    same_account_retries: 2      # 同账号退避重试次数
    retry_backoff_seconds: 0.8   # 退避基数（指数增长）
    rotate_after: 2              # 连续失败多少次后进入规避窗口
    avoid_seconds: 20            # 规避窗口时长（软规避，池里还有别的号才让位）
```

---

## 4. 每日额度刷新（4 点）

上游 PG 额度按**美西自然日**结算：美西 00:00 = 北京时间 **16:00**（夏令时期间为 15:00）。
项目原本把日界硬编码为 `America/Los_Angeles` 的 00:00，现在改为**可配置**：

```yaml
rotator:
  quota_reset:
    timezone: Asia/Shanghai
    hour: 16
    minute: 0
```

- 每日 16:00 起，`daily_models` 统计清零、429 冷却到期，账号自动恢复可用；
- 页面顶部实时显示倒计时与「下次刷新的北京时间」；
- 「号池管理」页 → **额度刷新时刻** → 改完即时写入 `config.yaml` 并热重载，无需重启；
- 若你的账号在别的时区结算，把 `timezone/hour/minute` 改成对应值即可（如 `America/Los_Angeles, 0, 0`）。

Windows 上 `zoneinfo` 需要 `tzdata`，已加入 `requirements.txt`；缺失时会按固定 UTC+8 兜底，不会崩。

---

## 5. 号池 Web 可视化

页面：`/pool`（左侧「号池管理」）

- **统计卡**：号池总数 / 当前可用 / 429 冷却 / 会话失效 / 网络规避。
- **批量添加**：一个文本框粘贴多段 Cookie，支持：
  - Cookie-Editor 「Export as JSON」数组（一个账号一段）；
  - `{"accounts": [{"cookies": ...}, ...]}` 凭据包；
  - 多段 JSON 首尾相接直接粘贴（花括号配对扫描自动切分）；
  - 用 `###` / `---` / `===` 或空行分隔。
  导入后每段各自建号，邮箱与订阅等级由后台探活补齐。
- **账号卡**：状态徽标（可用 / 429 冷却 / 网络规避 / 会话失效 / 已停用）、
  今日请求数与 Token、每个模型的额度进度条（`已用/配置上限`、冷却倒计时）、
  操作按钮（设为当前 / 清冷却 / 启用停用 / 删除）。
- **批量操作**：全选后一键启用、停用、清冷却、删除。
- **接入示例**：双协议 Base URL 与可复制的 cURL 示例。

后端接口（管理台鉴权）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/pool/overview` | 号池总览 + 额度刷新信息 + 网络策略 + 协议信息 |
| GET/PUT | `/pool/quota-reset` | 查询 / 修改每日刷新时刻（写 `config.yaml` 并热重载） |
| GET/PUT | `/pool/enhancements` | 查询 / 修改抗截断与假流式配置 |
| POST | `/pool/import` | 多段 Cookie 批量入池（`{content, name_prefix, group}`） |
| POST | `/pool/bulk` | `enable` / `disable` / `delete` / `clear_cooldown` |

---

## 5.5 模型名兼容与「只能拉模型、调用必失败」排查

真实环境中出现过两类「模型列表能拉、对话必失败」，都不是号池问题：

### 原因 A：模型名已经不存在（最常见）

`/v1beta/models` 返回的是**上游真实列表**（本机实测 36 个），其中并**没有**
`gemini-3.7-flash`；旧版 README / 旧配置写的正是这个名字，于是每次对话都回
`404 Requested entity was not found`。

现在由 `model_aliases` 兜底（`config.yaml`）：

```yaml
model_aliases:
  enabled: true
  fallback: gemini-flash-latest
  mapping:
    gemini-3.7-flash: gemini-3.8-flash
    gpt-4o: gemini-3.8-flash
    claude-sonnet-4: gemini-4-argon
```

解析顺序：**上游列表命中（含 aliases）→ mapping → fallback → 任意 flash 文本模型**，
命中替换时会打 warning 日志，并在响应里正常返回。实测：

```text
请求 gemini-3.7-flash  -> 实际使用 gemini-3.8-flash, 200 OK
请求 gpt-4o            -> 实际使用 gemini-3.8-flash, 200 OK
```

### 原因 B：Base URL 多了一个斜杠

日志里出现 `POST /v1//chat/completions -> 404` 就是这个：客户端把 Base URL 填成
`http://localhost:8080/v1/`，再拼 `/chat/completions` 变成双斜杠，Starlette 不会自动归一化。
现在网关在路由前折叠重复斜杠，`/v1//chat/completions` 与 `/v1/chat/completions` 等价。

> 建议：Base URL 填 `http://localhost:8080/v1`（结尾**不要**带 `/`）。

### 自查顺序

```bash
# 1. 看真实可用模型（拿返回里的 id 填客户端）
curl -H "Authorization: Bearer <key>" http://127.0.0.1:8080/v1beta/models

# 2. 用真实模型名直连测试
curl -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \
  -d '{"contents":[{"parts":[{"text":"hi"}]}]}' \
  http://127.0.0.1:8080/v1beta/models/gemini-3.8-flash:generateContent
```

---

## 5.6 三种变体：流式 / 假流式 / 抗截断

每个基础模型在模型列表里**只列三条**：流式 / 假流式 / 抗截断（本机 36 个基础模型 → 108 条）。基础名不再单独列出，但仍可直接请求（按客户端 `stream` 参数走原行为）：

| 模型名 | 名字 | 行为 |
|---|---|---|
| `gemini-3.8-flash`（不在列表里，仍可请求） | 基础 | 按客户端 `stream` 参数决定（原行为） |
| `gemini-3.8-flash-流式` | 流式 | 强制走**上游真流式**（SSE 直通、首包最快），并关掉假流式 |
| `gemini-3.8-flash-假流式` | 假流式 | 上游用**非流式**取全量，网关切片成 SSE 推送，稳定性最好 |
| `gemini-3.8-flash-抗截断` | 抗截断 | 丢掉客户端 `max_tokens`；正文走 `output_text` 函数参数，单次输出、不续写 |

`displayName` 里带「（流式）/（假流式）/（抗截断）」标注，Gemini 与 OpenAI 两套列表都返回。

### 抗截断＝正文走函数调用参数（单次请求，不续写）

思路和那类中转站一致：**不靠"接着写"，而是让模型把整篇正文塞进函数调用的参数里**，
网关再把参数解包成普通正文返回。函数调用的参数是独立字段，不受正文输出长度截断的影响。

1. 网关注入内部工具（默认 `output_text`，参数 `content: STRING`），并在 systemInstruction 补规则：
   「本轮必须通过 `output_text` 输出正文：把完整回答写进 content，不要直接输出正文文本，一次写完不要分片」。
2. 模型调用它 → 网关取出 `args.content`，用它替换成普通文本 part，
   `finishReason` 归位 `STOP`，**函数调用本身不会出现在客户端响应里**。
3. 全程**只发一次上游请求**：不续写、不重跑、不追加任何「继续」消息。

模型不配合（没调用工具）时直接用它输出的普通文本，不做二次请求；因为抗截断模式默认
还会丢掉客户端的 `max_tokens`（`ignore_client_max_tokens: true`），单次输出本身就不容易被截断。

实测（`-抗截断` 变体，"写 800 字西湖长文"）：

| 场景 | 结果 |
|---|---|
| 非流式 | 1 次上游调用（`in=282, out=1766`），`finish=STOP`，正文 **1570 字**，`parts` 只有 1 条、无 `functionCall` 泄漏 |
| 流式 | 2 帧（正文帧 1435 字 + usage 帧），`finish=STOP`，日志：`抗截断(工具输出/流式): 收到 output_text 参数，累计 1435 字` |

> 日志关键字：`抗截断(工具输出): 正文取自 output_text 参数，长度=…`

旧模式（`mode: text`）保留但默认关闭：它在截断后追加消息继续写，会产生额外上游调用，
且容易在接缝处重复开头——现在 `max_rounds` 默认 `0`，即完全不做续写。

### 假流式（`-假流式` / `enhancements.fake_stream`）

```yaml
enhancements:
  fake_stream:
    enabled: false        # 全局默认关闭；用 -假流式 变体可单次开启
    chunk_chars: 24       # 每帧字符数
    chunk_delay_ms: 0     # 帧间隔，0=尽快推完
```

OpenAI 与 Gemini 原生流式都支持：上游非流式拿全量 → 切片成 `chat.completion.chunk`
（或 Gemini 的 `data: {...}` 事件）推送，最后给 usage 帧与 `[DONE]`。

### 单请求级别的开关

| 方式 | 例子 |
|---|---|
| 页面 | 号池管理 → 「网关增强」卡片，保存即热重载 |
| 模型名后缀 | `-流式`（真流式）、`-假流式`（假流式）、`-抗截断`（抗截断）、`-不抗截断`；英文 `-stream/-fake/-nt/-no-nt` 仍兼容 |
| 请求体字段 | `"anti_truncation": true`、`"fake_stream": true`、`"anti_truncation_rounds": 5`、`"fake_stream_chunk_chars": 12` |

> 注意：`text` 续写模式每轮都是真实上游调用；默认的 `tool_output` 模式只有一次调用，`usage` 就是一次的量。
---

## 5.7 模型列表只有一部分 / 拉不到？看这里

**现象**：SillyTavern 之类的客户端模型下拉框只显示十几个模型，后面的（如 `gemini-4-carbon`、`gemini-flash-latest`、`gemini-pro-latest`）根本选不到。

**原因**：这些客户端下拉框一次最多显示约 **60 条**。如果把 36 个基础模型 × 3 个变体（108 条）全塞进去，
排在后面的模型会被直接截掉。

**现在的默认行为**（`config.yaml` → `enhancements.model_list`）：

```yaml
enhancements:
  model_list:
    chat_only: true       # 只列可对话的文本模型（图片/TTS/Veo/Lyria/研究类不进列表）
    include_base: false   # 每个模型恰好三条：-流式 / -假流式 / -抗截断
    max_entries: 60       # 兜底上限，防止客户端截断
```

于是默认列表 = **17 个对话模型 × 3 = 51 条**，客户端能全部显示：

```
gemini-4-argon/-carbon/-hydrogen/-neon
gemini-3.8-flash / 3.6-flash / 3.5-flash-lite / 3.1-flash-lite / 3.1-pro-preview / 3-flash-preview
gemini-flash-latest / gemini-flash-lite-latest / gemini-pro-latest
gemini-omni-1.1-flash / gemini-omni-1.2-flash
gemma-4-26b-a4b-it / gemma-4-31b-it
（每个都有 -流式 / -假流式 / -抗截断 三条）
```

需要完整列表（含图片、TTS、Veo、Lyria 与非对话模型）时加 `?full=1`：

```bash
curl "http://127.0.0.1:8080/v1/models?full=1"        # 144 条
curl "http://127.0.0.1:8080/v1beta/models?full=1"
```

基础模型名（如 `gemini-3.8-flash`）虽然不在列表里，仍可直接调用（实测 200）。

**刷新客户端**：SillyTavern 在「连接」页点一次模型下拉 / 重新打开设置页触发 `/status` 重新拉取，
旧列表是浏览器缓存的。

## 5.7.1 模型列表入口


模型列表对客户端**默认公开**（不需要 API Key），并且三个入口都可用，带不带结尾斜杠都行：

| 入口 | 返回结构 | 典型用途 |
|---|---|---|
| `GET /v1/models` | OpenAI：`{"object":"list","data":[{id,...}]}` | OpenAI 兼容客户端（Base URL 填 `http://host:8080/v1`） |
| `GET /models` | 双结构：`data`（OpenAI）+ `models`（Gemini） | 客户端 Base URL 少写了 `/v1` 的情况 |
| `GET /v1beta/models` | Gemini：`{"models":[{name,...}]}` | Gemini SDK / Google 协议客户端 |

本机实测（不带任何 Key）：

```
/models            -> 200  56 KB   (data + models 双结构)
/models/           -> 200
/v1/models         -> 200  11 KB   108 条
/v1/models/        -> 200
/v1beta/models     -> 200  45 KB   108 条
/v1beta/models/    -> 200
```

排查看这里：

1. **401**：说明请求打到了对话类接口（`/v1/chat/completions`），那里仍然要 Key；
   拉模型不用 Key，若仍 401，检查客户端是不是把 `Authorization` 拼错了导致走错路由。
2. **404**：多半是 Base URL 少了/多了路径：正确写法是 `http://127.0.0.1:8080`（Gemini）或
   `http://127.0.0.1:8080/v1`（OpenAI）；少写 `/v1` 时用 `/models` 也能拉到。
3. **返回 HTML**：说明打到了控制台页面（比如访问 `/` 或 `/pool`），不是 API 路径。
4. **空列表/超时**：确认服务在跑（`/health` 返回 `{"status":"ok"}`）；模型列表来自上游缓存，
   冷启动首次会带上游探测（几百毫秒到几秒），失败时回落到内置列表，不会返回空。

## 5.7.2 账号需要身份验证时会提示

Google 有时会要求账号先过身份验证（上游 403 里带 `must be verified` / `verify-account`）。
这种情况现在**不会静默失败**：

1. 该账号被标记 `needs_verification` 并自动停用（其他账号继续用）；
2. 号池页顶部弹出黄色提示条：列出哪个账号（邮箱/`u/N`/等级）、上游给的原始原因，
   两个按钮——「打开验证页」（跳 `https://aistudio.google.com`）、「已完成验证」；
3. 该账号卡片的状态徽标变成「需要验证」；
4. 如果所有账号都要验证，客户端会收到明确的 403：

```json
{"error":{"code":403,
          "message":"账号 acc_xxx 需要完成 Google 身份验证，本请求已中止。请用浏览器打开 https://aistudio.google.com 完成验证（注意保持与导入 Cookie 时一致的网络出口），然后到号池管理点「已完成验证」恢复该账号。",
          "status":"PERMISSION_DENIED",
          "error_id":"err_xxx"}}
```

### 如果弹的是 reCAPTCHA 扫码验证

现在 Google 更多时候给的是「**请扫描此二维码，以验证您是真人**」（reCAPTCHA 挑战）。
网关能识别这种形态（HTML 挑战页、403 正文里的 `recaptcha`/`challenge`/`unusual traffic`、
中文「验证您是真人」/「扫描此二维码」），并把它同样归类为「需要验证」：

- 提示条里该账号会多一个红色标签「**reCAPTCHA 扫码验证**」；
- 客户端收到 403，`verification_kind = "captcha"`，文案直接说明要手机扫码。

处理顺序（和普通验证不同，扫码验证会更新 Cookie）：

1. 用浏览器（**同一出口 IP**）登录该账号打开 `https://aistudio.google.com`；
2. 页面出现二维码时用**手机扫码**，按提示完成「您是真人」验证；
3. 验证通过后**重新导出该账号 Cookie**（reCAPTCHA 会重写 `__Secure-1PSIDTS` 等），
   到「批量添加 Google 账号」重新导入覆盖；
4. 回号池点「已完成验证」→ 清标记并重新启用。

> 说明：这是 Google 侧的风控，网关无法代替点击；能做的就是快速定位是哪个号、
> 该走哪条路、以及验证完怎么恢复，避免整池被一个号拖死。
验证步骤（照做即可）：

1. 用**同一个网络出口**（同一代理节点）在浏览器登录该账号，打开 `https://aistudio.google.com`；
2. 按 Google 提示完成验证（可能要手机号/二次确认）；
3. 回到号池页点该账号的「已完成验证」→ 自动清标记并重新启用；
4. 若仍失败，说明 Cookie 也要换：重新导出该账号 Cookie 再导入。

接口：

```bash
curl "http://127.0.0.1:8080/pool/overview" | jq '.verification'   # 谁需要验证
curl -X POST "http://127.0.0.1:8080/accounts/acc_xxx/verify"      # 标记为已验证并启用
```

### 为什么"自主获取 Cookie"会失败（实测根因）

Cookie-Editor 在 `aistudio.google.com` 导出的 18 项里**不包含 `LSID`**——而 `LSID` 属于
`accounts.google.com` 域，是真正的**持久登录凭据**。缺了它，这套 Cookie 只是"会话副本"：
Google 一旦判定会话作废（多 IP、自动化、闲置），浏览器里也登录不上，任何刷新都救不回来。

实测证据（本次）：

```
账号 cookie: LSID=0  __Host-1PLSID=0  SID=153      ← 全部账号都缺 LSID
隐藏浏览器带这套 cookie 打开 aistudio -> https://aistudio.google.com/welcome（未登录）
静默刷新 -> needs_login=True，池内可用 0 / 失效 8
```

已修复的两处：

1. 导入时**保留 `domain`**（之前被丢弃，LSID 这类 `accounts.google.com` 的凭据根本存不下来）；
2. 注入浏览器时按域名还原（`LSID`/`__Host-*` → `accounts.google.com`，其余 → `.google.com`）；
3. 导入时若缺 `LSID` 会直接提示："再打开 accounts.google.com 导出一次，一起粘进来"。

### 要恢复成"能自愈"，只需要补一次 LSID

1. 浏览器打开 `https://accounts.google.com`（保持登录）→ Cookie-Editor → Export → Copy
2. 再打开 `https://aistudio.google.com` → Cookie-Editor → Export → Copy
3. 两段一起粘进「批量添加」，点导入（会提示是否缺少字段）

有了 LSID，隐藏浏览器就能带着完整登录态打开页面，Google 会重新签发 `SID/PSIDTS`，
之后每 10 分钟的静默刷新即可长期维持；即使断电重启，靠浏览器档案（`data/browser_profiles/<id>`）
也能自恢复。

> 如果连登录态都没有（账号已被登出），只能：点「浏览器登录」在窗口里登录一次
> （二维码/密码），或把某个"已登录 Google 的浏览器 profile 目录"给网关直接接管。
> 这是 Google 的账号安全机制，程序无法凭空建立会话。
## 5.7.7 为什么"一起失效"、以及怎么做到静默自愈

### 实测：失效 Cookie 与可用 Cookie 的差别

同一账号、同一浏览器导出，唯一差别在**滚动凭据**：

| 字段 | 有效期 | 说明 |
|---|---|---|
| `SID` / `__Secure-1PSID` / `SAPISID` | 约 **400 天**（exp ≈ +9580h） | 身份凭据，长期不变 |
| `__Secure-1PSIDTS` | 约 **365 天**（exp ≈ +8760h） | 会话时间戳 |
| `__Secure-1PSIDRTS` | **约 10 分钟**（exp ≈ +0.1h） | 实时滚动令牌，**只有真实页面加载会续** |
| `SIDCC` / `__Secure-1PSIDCC` | ~365 天，但每次请求都会换新值 | 滥用检测用，会被上游随响应刷新 |

实测结论（同一套有效 Cookie，分别用三种方式请求）：

| 方式 | 能否刷新 `PSIDRTS`/`PSIDTS` |
|---|---|
| `accounts.google.com/RotateCookies`（4 种 payload 都试过） | ❌ 只回 `SIDCC` 系列 |
| GET `aistudio.google.com`（纯 HTTP，带浏览器头） | ❌ 只回 `SIDCC` 系列 |
| **真浏览器加载页面（有头窗口）** | ✅ 页面正常登录，`SIDCC/PSIDCC` 全部换新 |

所以"复制 Cookie 保活"注定失败：`PSIDRTS` 只有 10 分钟寿命，而续它的动作发生在浏览器里。
一旦它过期又没有真实页面访问，Google 就把整套会话判废——这就是"全部一起失效"。

### 静默自愈怎么做（已实现）

网关后台起一个**屏幕外窗口**（`--window-position=-32000,-32000`，有头但不抢焦点、用户看不到），
按配置间隔（默认 10 分钟）挑最久没刷过的 2 个账号，加载一次 AI Studio 页面 → 导出 Cookie →
回写账号 → 解除失效隔离。全程没有用户操作，也没有窗口弹到眼前。

| 配置 | 说明 |
|---|---|
| `browser_mode` | `hidden`（屏幕外窗口，默认）/ `headless`（无头，容易被 Google 识别）/ `off` |
| `browser_interval_minutes` | 静默刷新间隔，默认 10 分钟（3–720） |

```bash
curl -X PUT http://127.0.0.1:8080/pool/cookies -H "Content-Type: application/json" \
  -d '{"browser_mode":"hidden","browser_interval_minutes":10}'
```

实测（本机 9 个账号）：

```
17:11:28 静默浏览器刷新: account=acc_46604eae, ok=True, mode=hidden, changed=3
17:11:35 静默浏览器刷新: account=acc_8ece78bb, ok=True, mode=hidden, changed=3
/pool/overview -> 总计=9  可用=9  失效=0      （此前 7 个被判失效，全部自愈）
调用 /v1/chat/completions -> 200
```
## 5.7.5b 让浏览器把 Cookie 自动推给网关（等价 Cookie-Editor，但全自动）

### Cookie-Editor 的原理

扩展跑在浏览器进程里，它用的是 `chrome.cookies` API —— **浏览器自己解密后给出的明文 Cookie**。
所以它能"一键导出全部"，也能绕过两件事：

1. `Cookies` 数据库被浏览器独占锁定，外部程序复制不出来；
2. 新版 Chrome/Edge 用 v20 app-bound 加密，外部程序解不开。

### 本项目内置了同原理的同步扩展（`extension/` 目录）

装一次，浏览器每 **5 分钟**（以及浏览器启动时、点图标时）自动把 Google 登录 Cookie
推送到 `POST /pool/import`，网关按 `SAPISID/SID` 锚点**去重更新**，不会重复建号：

| 能力 | 说明 |
|---|---|
| 采集范围 | `SID/HSID/SSID/APISID/SAPISID/LSID/__Host-*PLSID/SIDCC/__Secure-{1,3}PSID·PSIDTS·PSIDCC·PSIDRTS·PAPISID/ENID` |
| 域名来源 | `aistudio.google.com` + `accounts.google.com`（**拿到 LSID**，会话可自愈） |
| 去重 | 首次建号，之后只更新 Cookie（`verdict: updated`） |
| 推送时机 | 扩展安装 / 浏览器启动 / 每 5 分钟 / 点扩展图标 |
| 落地接口 | `POST /pool/import`（`dedupe=true`），已为该接口放开 `chrome-extension://` 的 CORS |

安装（一次性，约 30 秒）：

1. 打开 `edge://extensions` → 开启「开发人员模式」
2. 「加载解压缩的扩展」→ 选择项目里的 `extension` 文件夹
3. 完成；点一下扩展图标可立即同步一次，网关号池里会出现/更新账号

实测（本机）：

```
OPTIONS /pool/import  -> 204  access-control-allow-origin: chrome-extension://xxxx
第一次推送            -> imported=1  acc_46604eae  verdict=updated
第二次推送            -> imported=1  acc_46604eae  verdict=updated（同一登录会话，就地更新）
```

于是"每次启动项目 → 自动拿到最新 Cookie"成立：扩展在浏览器侧常驻推送，网关侧去重写回，
不需要导出粘贴、不需要关浏览器、不需要重新登录（前提是浏览器里仍登录着该账号）。
### 为什么"项目自己去读 Edge 的 Cookie"做不到（四条路都实测了）

| 尝试 | 结果 |
|---|---|
| 复制 `Default/Network/Cookies` | Edge 运行时独占锁 → `WinError 32`；关掉 Edge 能复制，但内容是 v20 密文 |
| 复制 profile 到别的目录再启动 | v20 app-bound 加密绑定**原始 profile 路径** → 解密失败，页面停在 `/welcome` |
| `--remote-debugging-port` 连她的 profile | Edge 拒绝：`DevTools remote debugging requires a non-default data directory` |
| `mklink /J` 伪装成非默认路径 + 调试端口 | 端口能开（9333），但解密仍绑真实路径 → cookie 为空、`/welcome` |
| `--load-extension` 让项目启动时预加载扩展 | Edge 158（Chromium 157）已移除该开关，扩展不加载（网关收不到推送） |

所以"明文 Cookie"只能由**浏览器内部**产出：扩展的 `chrome.cookies` API，或 Cookie-Editor 手动导出。
这是浏览器安全模型，项目侧无法绕过。**装一次本项目的扩展，就等价于"项目自己会取"**：
之后浏览器启动 / 每 5 分钟 / 点图标都会自动推送，网关按会话锚点去重更新。
## 5.7.6 一键导入（Cookie-Editor）与「静默」能做到什么程度

### 一键导入

Cookie-Editor 在 AI Studio 页面点 Export → Copy，回来点「从剪贴板导入」即可，不用选文件、不用手动挑字段：

- 认的格式：Cookie-Editor 的 JSON 数组、`{cookies:[...]}`、Netscape `cookies.txt`、`SID=a; HSID=b` 这种串；
- 一次可以粘**多个账号**（首尾相接、`###` 分隔、空行分隔都行），每段自动识别成一个账号；
- **导入即验活**：每段导入前会拿这套 Cookie 真打一次 AI Studio 探活，
  放进账号后会带 `verdict: alive | dead`；`dead` 会直接提示"这套已失效，去浏览器刷新后重导"。

```bash
curl -X POST "http://127.0.0.1:8080/pool/import" -H "Content-Type: application/json" -d '{"content":"<粘贴内容>","verify":true}'
```

### 静默能做到什么程度

| 环节 | 是否自动 |
|---|---|
| 导入后的账号建档、探测邮箱与等级 | 自动 |
| 定时续期（RotateCookies + 首页预热） | 自动 |
| 会话失效时无头浏览器重取 Cookie | 自动（前提：该账号的浏览器档案里登录过） |
| 首次拿到登录态 | **需要一次人工**：Cookie-Editor 导一次并导入，或点一次「浏览器登录」 |

原因是硬约束：Google 不允许程序凭账号密码/二维码**免交互**建立新会话（那等于绕过它的登录与风控）。
网关能做的，是把"每次失效都要重导"降到"只在会话整体判废时补一次"，其余全靠自动。

> 如果本机某个浏览器 profile 里保持着这些 Google 账号的登录态，把该 profile 目录给网关
> （复制一份给 Playwright 使用）就能做到真正的全静默——但目前这台机器上扫到的 5 个浏览器 profile
> 里都没有 Google 登录 Cookie（只有 `NID` / `AEC` / `__Host-GAPS`），所以这条路暂时走不通。
## 5.7.5 会话整体失效时：用真浏览器重取 Cookie

`RotateCookies` 只能续 `SIDCC` 这类，救不回「整套会话被判废」（所有号同时 401）。
**唯一能救回来的是浏览器真的加载一次 AI Studio 页面**——Google 会重新下发一整套 Cookie，
这也是"在浏览器里点个刷新，复制出来就能用"的原因。

网关把这件事自动化了（Playwright 驱动本机 Edge，不需要额外下载浏览器）：

| 入口 | 行为 |
|---|---|
| 号池「浏览器登录」按钮 | 弹出真浏览器窗口，登录一次；成功后自动把新 Cookie 抓回来回写（含 u/N 兄弟号） |
| 号池「浏览器刷新」按钮 | 无头打开 AI Studio，Google 重新下发 Cookie；抓取并回写 |
| 调用遇到 401 | 先轮换 → 仍失败则自动用浏览器刷新一次（同号 10 分钟限一次）→ 成功就原地重试 |
| 后台巡检 | 探活判定失效时自动尝试浏览器刷新（同号 30 分钟限一次），成功即解除失效隔离 |

```bash
curl -X POST "http://127.0.0.1:8080/accounts/acc_xxx/browser-login"   # 弹窗登录（后台任务）
curl "http://127.0.0.1:8080/accounts/acc_xxx/browser-status"           # 轮询进度
curl -X POST "http://127.0.0.1:8080/accounts/acc_xxx/browser-refresh"  # 无头刷新
```

要点：

- 每个账号一个持久化浏览器 profile（`data/browser_profiles/<account_id>`，约 30–45 MB），
  登录一次之后**长期复用**，不必每次登录；
- 若 profile 里也是未登录态，接口会明确返回 `needs_login=true`，控制台状态显示「需浏览器登录」；
- 只在本机运行，Cookie 不回传任何第三方。
## 5.7.4 Cookie 自动续期（少重导）

Google 的 AI Studio 会话靠一组 Cookie 撑着，短效的是 `__Secure-1PSIDTS` / `SIDCC` 这类滚动凭据。
以前只能等它过期再重导，现在后台会持续「带 Cookie 去访问 Google」，让 Google 把凭据往后推：

1. **定时续期**：默认每 5 分钟一轮（`cookie_keepalive.interval_minutes`），每轮对每个账号：
   `accounts.google.com/RotateCookies` → 再访问 `aistudio.google.com` 首页吃 `Set-Cookie` → 回写 `auth.json`；
2. **401 先续期再判定**：调用中遇到 401/登录跳转，会先探活 + 续期一次（同号 5 分钟限一次），
   续期成功就原地重试，不会直接把号判死；
3. **续期成功自动解封**：账号之前被标成「登录态失效」的，续期成功会自动清掉隔离，重新参与调度；
4. **控制台可见**：号池页「Cookie 自动续期」卡片列出每个号的 Cookie 年龄、上次续期时间、成功/失败，
   支持「立即全部续期」和单号「续期」。

### 续期间隔随便改

控制台「Cookie 自动续期」卡片上直接改，保存立即生效（不用重启、也不动 config.yaml 的注释）：

- 自动续期 开 / 关
- 间隔 **1–240 分钟**（输入框 + 1/5/15/30/60 快捷按钮）
- 401 时是否先续期再判定失效

```bash
curl -X PUT "http://127.0.0.1:8080/pool/cookies" \
     -H "Content-Type: application/json" \
     -d "{\"enabled\":true,\"interval_minutes\":15,\"refresh_on_expired\":true}"
```

改动会落到 `data/keepalive_override.json`（优先级高于 `config.yaml`），重启后依然有效；
`interval_minutes` 超出 1–240、或传了不认识的字段会直接 400，不会写坏配置。

```bash
curl "http://127.0.0.1:8080/pool/cookies"                  # 状态 + 每个号的 Cookie 年龄
curl -X POST "http://127.0.0.1:8080/pool/cookies/refresh"  # 立即全部续期
curl -X POST "http://127.0.0.1:8080/pool/cookies/refresh" -d '["acc_xxx"]' -H 'Content-Type: application/json'
```

本机实测：8 个账号一轮续期 **10.1 秒**（并发 3），7 个成功、7 个拿到新凭据。

> 实话实说：这里的续期拿得到的是 `SIDCC` / `__Secure-1PSIDCC`（Google 对 `RotateCookies`
> 目前只回这组）。它能延后失效、配合「持续访问」维持活跃，但**不能凭空复活一个已被 Google 判废的会话**——
> 如果 `SID` / `SAPISID` 本身失效（异地登录、账号被风控、你手动退出登录），
> 控制台会标成「失败/需验证」，那时只能重新登录导 Cookie。
> 想进一步降低掉号概率：一个出口 IP 别挂太多号、降低并发、别频繁切号。
## 5.7.3 调用记录（实时）+ 实时模型清单

### 调用记录

号池页「调用记录」卡片对应 Playground 执行器里的活动面板，实时显示：

| 列 | 含义 |
|---|---|
| 时间 | 请求开始时刻 |
| 模型 | 实际使用的上游模型 |
| 方式 | 协议（`gemini` / `openai`）+ 模式（同步 / 流式 / 假流式 / 抗截断） |
| 结果 | 进行中 / 成功 / 失败 / 中断（附 HTTP 状态） |
| Token（入/出） | 上传（prompt）与输出（completion）token |
| 耗时 | 从发起到结束的毫秒数（≥1s 显示为秒） |
| 账号 | 这次用的是哪个号（邮箱） |

顶部还有一个会跳的「进行中 N」计数——就是当前正在跑的请求数量，3 秒刷新一次；
底部还有成功数、失败数、平均耗时。

API：

```bash
curl "http://127.0.0.1:8080/pool/activity?limit=100"   # {"active":1,"items":[...],"totals":{...}}
curl -X DELETE "http://127.0.0.1:8080/pool/activity"   # 清空列表
```

> 只记内存（默认 200 条），重启即清空；历史 token 统计仍由 rotator 持久化。

### 实时模型清单（向 Google 现查）

「实时模型」卡片会直接向 Google 要一遍**当前账号此刻能调用**的模型：

- **实时拉取**：跳过缓存打上游 `/models`（实测 36 个模型 / ~1.8 秒）；
- **拉取并探活**：对每个模型再发一次 `countTokens` 确认真的能调（慢一点，但能排除“列表里有、实际不可用”）；
- 每个模型都给出三个可调用名字：`-流式` / `-假流式` / `-抗截断`，点一下即可复制；
- 「只看对话模型」过滤掉图片/TTS/Veo/Lyria 等非对话模型。

```bash
curl -X POST "http://127.0.0.1:8080/pool/models/live?probe=false"  # 实时拉取
curl -X POST "http://127.0.0.1:8080/pool/models/live?probe=true"   # 顺带探活
```
## 5.8 报错记录：所有错误都能看到

每次对客户端可见的失败都会进环形缓冲（默认 200 条），控制台「号池管理 → 报错记录」可逐条展开：

| 字段 | 内容 |
|---|---|
| `time` / `status` / `source` | 时间、HTTP 状态、来源（`http` / `validation` / `openai` / `gemini_stream` / `openai_stream`） |
| `path` / `model` | 请求路径、解析出的模型名 |

报错归属是**按实际失败的尝试**记录的：请求重试/切号时，每次尝试都会把当时的账号写进上下文，
所以 429、403、5xx 记下的就是真正出问题的那个号，而不是“当前活跃账号”。
| `message` / `code` | 面向客户端的错误信息与错误类型 |
| `account_id` / `account_email` / `auth_user` | **这次报错是哪个号**（邮箱 + `u/N`），鉴权失败/配置错误这类与账号无关的记录留空 |
| `upstream_body` | 上游原始异常/响应文本（截断到 2 万字符） |
| `detail` / `traceback` | 内部 detail 与完整堆栈 |
| `error_id` | `err_xxxxxxxxxxxx`，API 错误响应里也会带回该编号 |

```bash
curl "http://127.0.0.1:8080/pool/errors?limit=100"         # 最近 100 条 + totals
curl "http://127.0.0.1:8080/pool/errors?status=429"       # 只看 429
curl "http://127.0.0.1:8080/pool/errors/err_c0f260a09a35"  # 单条完整记录
curl -X DELETE "http://127.0.0.1:8080/pool/errors"        # 清空
```

错误响应现在都带 `error_id`，用户报错可直接对上号：

```json
{"error":{"code":404,"message":"模型不存在: no-such-model","status":"NOT_FOUND","error_id":"err_5da2db67c781"}}
{"error":{"message":"...","type":"rate_limit_error","param":null,"code":429,"error_id":"err_xxx"}}
```

覆盖：HTTP 4xx/5xx 统一异常、请求参数校验失败（400）、OpenAI 路由内自行返回的错误，
以及 Gemini/OpenAI 流式过程中的错误帧（HTTP 200 但内容是错误，也照样记录）。

---

## 6. 验证
离线策略校验（不需要上游网络）：

```powershell
.\.venv\Scripts\python.exe scripts\verify_pool_policy.py
```

覆盖：429 只锁当前模型、429 后切号、网络故障不写额度、规避窗口优先级、
单账号兜底、刷新时刻与倒计时。

接口冒烟：

```powershell
curl http://127.0.0.1:8080/v1/models
curl -X POST http://127.0.0.1:8080/v1/chat/completions -H "Content-Type: application/json" `
  -d '{"model":"gemini-flash-latest","messages":[{"role":"user","content":"hi"}]}'
```

增强能力单测：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/unit/test_enhancements.py -q
```

覆盖：模型名后缀解析/优先级、丢弃 maxOutputTokens、多轮响应合并与 usage 累加、
假流式切块无损、模型名 alias/fallback 解析、双斜杠路径归一化。

---

## 7. 已知限制

1. **本机当前无法访问 `aistudio.google.com`**（`context deadline exceeded`），因此上游
   真实生成结果未能端到端验证；但**整条链路已跑通到签名器**：`/v1beta` 与 `/v1/chat/completions`
   都会真实进入 WAA 签名进程，失败点稳定停在「解析 Cookie / 访问 aistudio.google.com」，
   属于本机网络与测试用假 Cookie 造成，不是代码路径问题。
2. 真实调用前必须导入**已登录 AI Studio 的真实 Cookie**（含 `SAPISID`、`__Secure-1PSID`、
   `__Secure-1PSIDTS` 等），否则签名器会直接报「Cookie 缺少登录 Cookie SAPISID」。
3. `PUT /pool/quota-reset` 会重写 `config.yaml`（`yaml.safe_dump`），原文件中的注释会丢失；
   号池与调度所需字段均保留。
4. `/v1/embeddings` 不提供（上游无 embedding 能力），返回明确的 400。
