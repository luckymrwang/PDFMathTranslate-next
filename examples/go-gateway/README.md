# go-gateway — 微信小程序登录网关

纯 Go 标准库实现（无第三方依赖）的微信小程序网关，负责：

- 用 `wx.login` 返回的 `code` 调用微信 `code2session` 换取 `openid` / `session_key`
- 签发自实现的 HS256 JWT 会话 token（`session_key` 永不下发给客户端）
- 校验 Bearer token 的鉴权中间件，保护后续业务接口

现已对接 Python 翻译 API、任务归属校验、可选 OSS 结果归档和个人主体虚拟支付。支付订单和付费任务归属可从磁盘恢复；普通任务归属和 Python 任务状态仍在内存中。尚未实现分布式队列或完整任务恢复。

虚拟支付配置见 [VIRTUAL_PAYMENT.md](VIRTUAL_PAYMENT.md)，逐项部署验收见 [VIRTUAL_PAYMENT_ACCEPTANCE.md](VIRTUAL_PAYMENT_ACCEPTANCE.md)。未配置时支付默认关闭；启用后普通提交接口拒绝绕过支付。

## 环境变量

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `WECHAT_APPID` | 否 | `wx760bf26760f46645` | 小程序 AppID |
| `WECHAT_APPSECRET` | **是** | — | 小程序 AppSecret（机密，仅经环境变量传入） |
| `JWT_SECRET` | **是** | — | 签发 token 的 HMAC 密钥，至少 16 字节 |
| `PDF2ZH_API_URL` | 否 | `http://127.0.0.1:11008` | Python 翻译服务地址 |
| `GATEWAY_ADDR` | 否 | `:8080` | 监听地址 |

### 翻译引擎

Bing 默认可用。下列环境变量配置后会向小程序开放对应引擎；API Key 只存于 Go 进程环境，不下发给小程序。`GET /api/engines` 返回当前可选名称。

| 小程序选项 | 必需变量 | 可选变量 |
| --- | --- | --- |
| Google | `GOOGLE_API_KEY`（Google Cloud Translation API） | 无 key 时可设 `GOOGLE_FREE=true` 使用免费接口，但机房 IP 通常会被限流（HTTP 429） |
| GPT-6 | `OPENAI_API_KEY` | `OPENAI_MODEL`（默认 `gpt-6-luna`）、`OPENAI_BASE_URL`、`OPENAI_GPT6_REASONING_EFFORT`（默认 `low`） |
| GPT-5.6 | `OPENAI_API_KEY`（与 GPT-6 共用 key 和 `OPENAI_BASE_URL`） | `OPENAI_GPT56_MODEL`（默认 `gpt-5.6-luna`）、`OPENAI_GPT56_REASONING_EFFORT`（默认 `low`） |
| DeepSeek-V4.1-Flash | `DEEPSEEK_API_KEY` | `DEEPSEEK_MODEL`（默认 `deepseek-flash`）；`DEEPSEEK_BASE_URL` 改用代理地址，默认官方 `https://api.deepseek.com/v1` |
| Gemini 2.5 Pro | `GEMINI_API_KEY` | `GEMINI_MODEL`（默认 `gemini-2.5-pro`） |
| Claude 3.7 Sonnet | `CLAUDE_CODE_PATH`（Python 服务可执行的 Claude Code CLI 路径） | `CLAUDE_CODE_MODEL` |

模型名称与实际供应商版本可能发生变化，生产环境应核对对应模型 ID。Go 会覆盖客户端传来的 `translate_engine_settings`，避免客户端注入密钥或选择未开放模型。

配置 `AZURE_TRANSLATOR_KEY` 后，小程序里的 Bing 选项按以下顺序降级：Azure Translator → OpenAI 兼容模型 → Bing 网页接口。模型密钥只在 Go 进程配置，不通过接口下发。

Bing 默认关闭动态术语提取。`AZURE_FALLBACK_*` 仅用于正文翻译容灾，其他大模型引擎继续使用原有术语提取逻辑。

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `AZURE_FALLBACK_API_KEY` | 启用模型降级时必填 | — | 模型接口的 Bearer API Key（机密）；未配置时直接使用原有 Bing 网页降级 |
| `AZURE_FALLBACK_BASE_URL` | 否 | `https://2026669.xyz:63425/v1` | OpenAI 兼容接口地址 |
| `AZURE_FALLBACK_MODEL` | 否 | `workbuddy-ai/hy4flash-free` | 模型 ID |

Bing 网页接口返回 HTTP 403 后，当前翻译轮次立即停止继续请求 Bing。默认由网关统一控制重试，Python 服务本轮仍不完整时立即返回 `incomplete_translation`，网关不会归档或向用户交付带漏翻的结果。独立部署的 Python 服务仍可用 `PDF2ZH_INCOMPLETE_RETRIES`、`PDF2ZH_INCOMPLETE_RETRY_DELAY` 开启短间隔任务内补翻。

网关会把上游失败或译文不完整的付费订单保存到持久重试队列，服务重启后继续按计划执行。同一订单同时只提交一个上游任务；每次等待依次为 15 分钟、30 分钟、之后每小时，并附加按订单固定的 0–5 分钟抖动。最多自动重试 6 次，累计留出约 5 小时处理窗口。等待期间页面只显示“正在翻译文档，请稍候”，不暴露引擎、限流或重试次数。订单首次进入队列时向运维推送一次，停留期间每 2 小时最多再提醒一次。第 6 次仍失败就停止重试并把订单标为失败：积分订单自动退回积分，现金订单推送人工退款告警并在微信支付商户平台处理。

> 安全：`WECHAT_APPSECRET` 与 `JWT_SECRET` 绝不要写进代码或日志；`session_key` 只保存在服务端。

### 对象存储（可选，用于结果转存 + 临时下载链接）

配置后启用 `GET /api/translate/{id}/result`，网关会把翻译结果 PDF 转存到 S3 兼容存储，并返回预签名临时 URL（小程序直接下载，省网关带宽）。兼容 AWS S3 / 阿里云 OSS（S3 协议端点）/ MinIO / Cloudflare R2。四项必填齐全即自动启用，否则该接口返回 501。

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `OSS_ENDPOINT` | 是 | — | 如 `https://oss-cn-hangzhou.aliyuncs.com` |
| `OSS_BUCKET` | 是 | — | 存储桶名 |
| `OSS_ACCESS_KEY` | 是 | — | AccessKeyID（机密） |
| `OSS_SECRET_KEY` | 是 | — | AccessKeySecret（机密） |
| `OSS_REGION` | 否 | `us-east-1` | 区域，如 `cn-hangzhou` |
| `OSS_PATH_STYLE` | 否 | `true` | path-style URL（MinIO 用 true；OSS 虚拟主机风格设 `false`） |
| `OSS_URL_TTL` | 否 | `3600` | 预签名链接有效期（秒） |
| `STORAGE_DOWNLOAD_MODE` | 否 | OSS 为 `presign`，R2 为 `proxy` | `proxy`：经网关下载（`/result` 返回 501，小程序自动改走 `/mono`、`/dual`）；`presign`：返回预签名直链（存储域名须加入小程序 downloadFile 合法域名） |

#### Cloudflare R2

配置以下四项即启用 R2（优先于 `OSS_*`）。网关自动使用 `https://<账号ID>.r2.cloudflarestorage.com`、`region=auto`、path-style。R2 的 S3 域名无法备案、不能加入小程序合法域名，因此默认经网关代理下载。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `R2_ACCOUNT_ID` | 是 | Cloudflare 账号 ID（32 位十六进制） |
| `R2_BUCKET` | 是 | 存储桶名 |
| `R2_ACCESS_KEY_ID` | 是 | R2 API 令牌的 Access Key ID（机密，建议仅授予该桶“对象读写”） |
| `R2_SECRET_ACCESS_KEY` | 是 | R2 API 令牌的 Secret Access Key（机密） |
| `R2_JURISDICTION` | 否 | `eu` 或 `fedramp`，桶建在对应辖区时填写 |

付费订单翻译完成后，网关先把结果落盘到 `VIRTUALPAY_DATA_DIR/results/`，再上传到对象存储并删除本地副本；上传失败会保留本地文件，由对账任务每分钟重试。对象路径为 `results/<openid>/<订单号>-mono|dual.pdf`，可在 R2 控制台给 `results/` 配置生命周期规则自动过期。

## 运行

```bash
export WECHAT_APPSECRET=你的小程序AppSecret
export JWT_SECRET=$(openssl rand -hex 32)
go run .
```

本地模型配置已保存在 Git 忽略的 `.env` 中。设置好微信登录所需环境变量后，用 `./start.sh` 启动即可加载该文件；直接 `go run .` 不会自动加载 `.env`。不要提交或分享 `.env`。

小程序标准翻译默认选择 Bing。翻译 API 默认 `skip_image_translation: true`：识别到的图片及图内文字保持原样，关闭图片 OCR，图外正文和图注继续翻译。该保护依赖版面识别，未识别成图片的区域仍可能按正文处理。
下单接口（`/pay/order/prepared`、`/pay/order`）可传 `translate_figures: true`（小程序首页「翻译图表里的文字」开关，默认关闭），订单据此发送 `skip_image_translation: false`，图表、流程图里可选中的文字一并翻译；截图、照片里的像素文字不做 OCR，仍保持原样。订单视图返回同名字段。

## 接口

### `POST /api/login`

```jsonc
// 请求
{ "code": "wx.login 返回的 code" }

// 响应
{ "token": "<jwt>", "expires_in": 604800, "openid": "o_xxx" }
```

小程序端：

```js
wx.login({
  success: ({ code }) => {
    wx.request({
      url: 'https://你的域名/api/login',
      method: 'POST',
      data: { code },
      success: ({ data }) => wx.setStorageSync('token', data.token),
    })
  },
})
```

### `GET /api/me`（需鉴权）

请求头携带 `Authorization: Bearer <token>`，返回当前用户：

```json
{ "openid": "o_xxx" }
```

### 翻译代理（均需鉴权，`Authorization: Bearer <token>`）

网关把请求转发给 Python 翻译服务（`PDF2ZH_API_URL`，即 `pdf2zh --api`），并按 `openid` 做任务归属校验——用户只能访问自己提交的任务。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/engines` | 返回可用引擎名称列表，不含密钥 |
| `POST` | `/api/engines/check` | 后台检查选中引擎；Python 成功结果缓存 5 分钟 |
| `POST` | `/pay/prepare` | 提前上传 PDF 并读取页数，返回用户绑定的 file_token、page_count、expires_at |
| `POST` | `/pay/prepare/order` | 重新下单时复用已关闭/退款订单的服务器 PDF；JSON 参数 order_id，返回新的文件凭证及原页数，不创建订单 |
| `POST` | `/pay/order/prepared` | JSON 提交 file_token、engine、lang_in、lang_out；复用文件创建订单 |
| `POST` | `/api/translate` | `multipart/form-data`（`file` + `data` JSON，PDF 最大 50 MB），返回 `{ "id": "<taskID>" }` |
| `GET` | `/api/translate/{id}` | 查询任务状态 |
| `GET` | `/api/translate/{id}/stream` | SSE 实时进度 |
| `GET` | `/api/translate/{id}/mono` | 下载单语结果 PDF（经网关代理） |
| `GET` | `/api/translate/{id}/dual` | 下载双语结果 PDF（经网关代理） |
| `GET` | `/api/translate/{id}/result` | 转存结果到对象存储，返回预签名临时下载 URL（需配置 OSS） |
| `DELETE` | `/api/translate/{id}` | 取消任务 |

文件预处理在选完 PDF 后开始，与模型预检查并行。文件凭证有效期为 30 分钟，
每用户最多保留 5 份、单进程最多 100 份准备文件；到期删除准备文件，
已创建订单持有独立硬链接，不受凭证到期影响。未命中模型缓存时，下单仍会检查引擎。
旧版 multipart `/pay/order` 保留兼容。

付款弹层只预览页数和页面金额，点击支付后才创建正式订单。
每次支付尝试生成新的业务单号，打开或关闭弹层不会产生待支付订单。
创建订单按用户限流为每分钟 10 单，历史待支付订单保留但不永久阻止新订单。
微信查单失败时，网关日志会记录操作和错误码；接口返回
`wechat_error_code`（如微信提供），不会输出密钥或原始上游消息。

凭证仅在单个 Go 进程内有效，重启后客户端需要重新准备文件；启动时会清理
上一进程留下的 `.prepare-*.pdf`。当前部署应使用单个网关进程及本地持久化订单目录，
多实例部署需要共享凭证存储与文件存储。更新时先部署 Python，再重启 Go，最后编译小程序。

`GET /api/translate/{id}/result` 响应（任务完成后调用；首次调用触发转存，之后幂等返回新签名）：

```json
{
  "mono_url": "https://.../results/<openid>/<id>-mono.pdf?X-Amz-Signature=...",
  "dual_url": "https://.../results/<openid>/<id>-dual.pdf?X-Amz-Signature=...",
  "expires_in": 3600
}
```

`data` 字段结构（由 Go 校验并映射到 Python API）：

```jsonc
{
  "lang_in": "en",
  "lang_out": "zh",
  "qps": 4,
  "pages": "1-5",
  "engine": "Google"
}
```

小程序端提交示例：

```js
wx.uploadFile({
  url: 'https://你的域名/api/translate',
  filePath: tempFilePath,
  name: 'file',
  header: { Authorization: 'Bearer ' + wx.getStorageSync('token') },
  formData: { data: JSON.stringify({ lang_in: 'en', lang_out: 'zh', engine: 'Google' }) },
  success: ({ data }) => {
    const { id } = JSON.parse(data)
    // 之后用 id 轮询 /api/translate/{id} 或下载 /api/translate/{id}/dual
  },
})
```

> 注意：微信小程序端不支持 SSE，建议用 `GET /api/translate/{id}` 轮询进度；`/stream` 供 Web/服务端消费。

### 与小程序联调

积分服务始终启用并使用 SQLite 持久化；现金支付由 `VIRTUALPAY_ENABLED` 单独控制。
`POST /api/login` 接收 `code` 和可选的 `ref`，微信校验成功后的首次持久化登录绑定邀请。
新用户首次登录获 30 积分。通过有效邀请码注册时，邀请人另获 50 积分。邀请人每天最多因 2 位新用户获奖，累计最多 10 位；超出后不记录该邀请关系（新用户的注册奖励照发，邀请人不获积分）。两类奖励均独立于日常积分上限。
钱包字段 `first_ad` 表示该用户从未成功领取过广告奖励。小程序按北京时间当天成功领奖次数 `ad_views` 选择广告位。当天首次使用 15 秒广告位，领奖后使用 30 秒广告位，次日零点重置。

没有每日登录领取；`POST /pay/points/ad` 在用户看完激励视频后发放最多 10 积分，每人每天最多 5 次。
广告积分受限于北京时间自然日 100 积分获取上限及 100 积分余额上限。历史余额及退款保留，余额已满或达到每日上限时，观看不消耗机会。响应的 `awarded` 是实际发放数。
微信激励视频没有服务端回调，接口只能靠每日次数防刷。响应字段同 `GET /pay/referral`。

`GET /pay/referral` 和 `GET /pay/config` 返回 `points_balance`（总可用积分）、`bonus_points_balance`（奖励积分）、`points_balance_limit`（日常积分余额上限）、`daily_earned`、
`daily_limit`、`reward_points`（邀请人）、`signup_points`（新用户）、`points_per_page`、
`engine_points_per_page`、`points_enabled`、`ad_reward`、`ad_limit`、`ad_views`；前者另有 `code`/`invited`，后者的 `enabled` 只代表现金支付。
这些路由均需 Bearer 鉴权。

仅 Bing 和 DeepSeek-V4.1-Flash 支持积分抵扣，Bing 10 积分、DeepSeek 20 积分抵扣 1 整页；积分不足的剩余页按引擎原价
付费（Bing 0.1 元/页，DeepSeek 0.2 元/页），不足整页所需积分的部分保留。
Google 和其他引擎原价付费。DeepSeek 页价独立于增强档（默认 20 分），现金支付部署必须
配置专属微信商品 `VIRTUALPAY_DEEPSEEK_PRODUCT_ID` 与 `VIRTUALPAY_DEEPSEEK_PRICE_FEN=20`，
启用支付但缺少该商品时网关拒绝启动。
准备文件与直接上传两种下单路径都在单个事务中扣分、定价、保存订单。
订单 `points_spent` 是消耗积分，`points_covered_pages`/`credit_pages` 是积分抵扣页数，
`trial_credit_pages` 独立表示历史试译抵扣。全积分订单直接返回 paid，无 payData，
无需支付配置或会话签名；现金不足部分在支付关闭时明确报错，不免费放行。
现金余款仍使用既有 iOS 档位及最低金额规则。

新建 `trial:true` 明确拒绝，`trial_enabled`/`trial_available` 均为 false，旧 TRIAL 开关不再开放入口。
历史试译仍可查看、恢复，并用 `upgrade_from` 对同一文件合法抵扣一次已试译页数。
历史试译交付不再发奖励。全积分订单最终交付失败本地退分一次；含现金订单仍以平台确认
退款/关闭为准，单纯本地取消不释放预留积分。直接 `/api/translate` 免费全文入口被封锁。

1. 在本项目启动 Python 服务：`PDF2ZH_API_HOST=127.0.0.1 pdf2zh --api`（默认端口 `11008`）；不要把未鉴权的 Python API 直接暴露到公网。
2. 设置 `WECHAT_APPSECRET` 和至少 16 字节的 `JWT_SECRET` 后运行 `go run .`。
3. 小程序目录 `/Users/sino/Documents/www/bucket/wxapp/pdftranslate` 的 `config.js` 按版本选择地址：当前开发版、体验版和正式版均使用 `https://2026669.me`（开发版连开发后端时改为 `https://dev.2026669.me`，存储前缀会随之切换）。独立开发环境部署见 [开发环境操作说明](../../deploy/DEVELOPMENT.md)。如需本机联调，可临时修改 develop 对应地址为 `http://127.0.0.1:8080`，并在开发者工具关闭合法域名校验。
4. 在微信公众平台将正式和开发域名都配置为 request、uploadFile、downloadFile 合法域名。若启用对象存储直连下载，存储下载域名也须列入 downloadFile 合法域名；代理下载只需网关域名。`127.0.0.1` 在手机上指手机自身，不能用于真机。

真实模式确认弹层由服务器读取 PDF 实际页数并返回订单金额，再调用 `wx.requestVirtualPayment`。只有服务端确认已支付才能开始翻译。演示模式仍为本地估算，不扣费。

### `GET /health`

```json
{ "status": "ok" }
```

## 测试

```bash
go vet ./...
go test -race ./...   # JWT、支付门禁、签名、幂等、订单持久化与并发
node virtualpay-miniapp.test.cjs /Users/sino/Documents/www/bucket/wxapp/pdftranslate
```

Python 支付接口测试在项目根目录使用已安装项目依赖的环境运行：`python -m unittest discover -s tests -p test_virtualpay_api.py -v`。测试均使用本地模拟，不进行真实支付。

### 翻译完成提醒

默认 AppID 使用已配置的「全文翻译结果通知」一次性模板。可通过 `WECHAT_SCAN_TEMPLATE_ID` 覆盖，显式设为空字符串可关闭。其他 AppID 需单独配置。网关启动后从微信读取文档名字、翻译状态、时间、备注的字段编码，验证成功后记录 `scan reminder template ready`。验证失败时隐藏入口，每 5 分钟重试。时间采用北京时间。

所有翻译订单（含试译和积分订单）按首次提交时间计时。普通文档满 45 秒、扫描件满 60 秒后，首次进度刷新时显示提醒入口。重新进入页面及自动重试不重置计时。用户授权后按订单保存，交付（包括复核放行）时尝试发送一次，点击消息进入订单中心。发送失败只记录日志，不影响下载。
