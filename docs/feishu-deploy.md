# 飞书机器人部署指南

## 架构

```
飞书用户 @机器人 "写 AI趋势"
        ↓
飞书服务器 POST → https://your-domain/api/feishu/webhook
        ↓
Nginx → Flask 后端 → /api/chat/* 对话式写作 API
        ↓
飞书 API ← 回复消息到群聊
```

## 多用户隔离

每个飞书用户（open_id）独立一个写作会话，互不干扰：
- 用户 A 在群里发 "写 AI趋势" → 只影响 A 的会话
- 用户 B 在同一群里发 "写 区块链" → 只影响 B 的会话
- 后端 WritingSession 按 user_id 过滤

## 本地开发

```bash
# 1. 配置 .env
FEISHU_APP_ID=cli_xxxxxxxxxx
FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxx
FEISHU_VERIFICATION_TOKEN=xxxxxxxxxx
FEISHU_PUBLISH_PLATFORM=csdn
FEISHU_PUBLISH_COOKIES_FILE=secrets/csdn-cookies.json

# 2. 启动后端
cd backend && python app.py

# 3. 暴露公网（二选一）
npx localtunnel --port 5001     # 免注册
ngrok http 5001                  # 需注册

# 4. 飞书后台配置 webhook URL
# https://xxxx.loca.lt/api/feishu/webhook
```

## 远程服务器部署（Docker）

### 前置条件
- 服务器有公网 IP 或域名
- 已安装 Docker + Docker Compose
- 域名已解析到服务器（推荐）

### 步骤

```bash
# 1. 克隆代码
git clone <repo> && cd vibe-blog

# 2. 配置环境变量
cp backend/.env.example backend/.env
# 编辑 .env，填入飞书凭证和其他 API Key

# 3. 启动
cd docker
docker compose up -d

# 4. 飞书后台配置 webhook URL
# https://your-domain/api/feishu/webhook
# Nginx 已自动将 /api/ 代理到后端
```

### 环境变量（也可通过 docker-compose 传入）

```bash
# docker compose 启动时传入
FEISHU_APP_ID=xxx FEISHU_APP_SECRET=xxx docker compose up -d

# 或在 .env 文件中配置（推荐）
```

## 飞书开发者后台配置

1. 打开 https://open.feishu.cn/app → 创建企业自建应用
2. 添加应用能力 → **机器人**
3. 凭证与基础信息 → 复制 App ID / App Secret
4. 事件与回调 → 请求地址: `https://your-domain/api/feishu/webhook`
5. 添加事件 → `im.message.receive_v1`（接收消息 v2.0）
6. 权限管理 → 开通:
   - `im:message` — 以应用身份发消息
   - `im:message.receive_v1` — 接收消息
7. 版本管理与发布 → 创建版本 → 发布
8. 在飞书群中添加机器人

> 当前 Webhook 使用 Verification Token 校验。若飞书后台开启了事件加密，
> 还需要增加加密报文解密支持；本地首次接入建议先不要开启 Encrypt Key。

## 审核与发布配置

生成完成后，机器人只会进入 `awaiting_review`，不会自动发布。用户可以多轮发送
修改建议，只有明确发送 `确认发布` 后才会操作外部平台。

发布支持 `csdn`、`zhihu`、`juejin` 和 `xiaohongshu`，默认平台由以下变量决定：

```bash
FEISHU_PUBLISH_PLATFORM=csdn
```

发布器使用平台登录 Cookie。推荐把 Cookie 放在 `backend/secrets/` 下的本地 JSON
文件中，并确保该文件不会提交到 Git：

```json
[
  {
    "name": "cookie_name",
    "value": "cookie_value",
    "domain": ".csdn.net",
    "path": "/"
  }
]
```

然后配置：

```bash
FEISHU_PUBLISH_COOKIES_FILE=secrets/csdn-cookies.json
```

也可以使用 `FEISHU_PUBLISH_COOKIES_JSON` 直接填写 JSON；Cookie 等同登录凭据，
禁止提交到仓库或发送到聊天中。

首次启用自动发布需要安装 Chromium：

```bash
python -m playwright install chromium
```

如果本机已经安装 Google Chrome，也可以跳过下载并配置：

```bash
PUBLISH_BROWSER_CHANNEL=chrome
```

## 飞书指令

| 指令 | 功能 |
|------|------|
| `写 <主题>` | 一键生成完整博客 |
| `新话题 <主题>` | 创建写作会话 |
| `搜索` | 调研当前主题 |
| `大纲` | 生成文章大纲 |
| `写作` | 开始一键生成 |
| `预览` | 预览文章 |
| `修改 <建议>` | Agent 按建议逐章修改并再次送审 |
| 审核阶段直接发送自然语言 | 自动作为修改建议处理 |
| `发布` | 显示外部发布确认提示，不执行发布 |
| `确认发布` | 发布到默认平台 |
| `确认发布到掘金` | 发布到指定平台，也支持 CSDN、知乎、小红书 |
| `状态` | 查看当前进度 |
| `列表` | 查看所有文章 |
| `帮助` | 显示帮助 |
| 直接发主题 | 自动创建并一键生成 |

## 故障排查

```bash
# 检查 webhook 是否可达
curl -X POST https://your-domain/api/feishu/webhook \
  -H "Content-Type: application/json" \
  -d '{"challenge": "test123"}'
# 应返回: {"challenge": "test123"}

# 查看后端日志
docker logs vibe-blog-backend -f --tail 50
```
