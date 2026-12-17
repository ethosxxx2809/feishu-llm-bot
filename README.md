# 飞书大模型机器人 · feishu-llm-bot

把 OpenAI 兼容的大模型 API 接到飞书里的单进程 Python 机器人：长连接收消息、流式回复、可打断、多模型/多档位、联网搜索、画图、视频、办公文件导出、资源检索和卡片交互。

> 模型能力来自你自己配置的 API；仓库不包含模型权重，也不包含任何真实密钥或运行数据。

<p align="center">
  <img src="docs/chat.svg" width="380" alt="在飞书里和机器人对话">
</p>

## 主要能力

- **飞书长连接接入**：使用 `lark-oapi` 的 WebSocket 长连接接收 `im.message.receive_v1` 事件，不需要公网 IP 或回调域名；支持单聊、群聊 @、图片/文件消息。
- **多模型路由**：`config.json` 的 `llm_profiles` 配置多个 OpenAI 兼容模型档案，按会话记住当前模型；主 key 失败可自动切换备用 key / 降级档案。
- **多种对话模式**：`/mode` 或控制台卡片切换：普通、资源搜索（纯本地检索，不调模型）、思考、多模型协同、速度。
- **Agent 意图分流**：`app/agent_router.py` 用结构化 JSON 判断 `chat / task` 并抽取任务参数；确定性的执行器负责资源检索、画图、视频和办公导出。复合提问可先回答附带问题，再继续原任务。
- **联网搜索与链接直读**：支持 Bing CN、博查、Kimi 等搜索后端；发送网址会直接抓取正文；纯链接消息不会误触发搜索。
- **画图与视频**：文生图 / 图生图 / 参考图、角色卡、画风；视频生成入口支持文生视频和图生视频（具体可用通道取决于你在配置里填写的服务）。
- **办公与数据**：Word、Excel、PPT 生成导出；表格理解、图表渲染；上传表格后可提问或生成新表。
- **资源检索**：`/找` 查询 FMHY 资源目录并分页（`/翻` `/回`）；`/看` 影视搜索；`/下` 软件搜索；`/种` 磁力搜索；`/nav` 中文导航。资源模式只在本地检索，不调用模型。
- **交互体验**：流式进度卡、随时打断（发送“停”等）、控制台卡片 `/panel`、卡片回调去重、菜单事件去重、任务完成回写历史。
- **上下文与状态**：SQLite 保存会话设置、用量与长期记忆；会话上下文摘要、话题清理、闲置会话回收；`/status`、`/usage`、`/memory`、运行时自检。
- **安全边界**：真实配置与密钥放在被忽略的 `config.json`；日志、数据库、备份文件、会话记录均不提交到仓库。

## 目录结构

```text
feishu-llm-bot/
├── main.py                  # 扩展层入口：口令、线程池、卡片回调、任务分发
├── main_lite.py             # 轻量版入口（使用独立配置）
├── bot.py                   # 内核：飞书长连接、消息接收、基础模型调用
├── app/
│   ├── agent_router.py      # Agent 意图分流（chat/task）与结构化抽取
│   ├── router.py            # 模型档案、模式、搜索、流式与协同
│   ├── commands.py          # 命令解析
│   ├── tasks.py             # 任务闸门与任务参数
│   ├── imagegen.py          # 画图通道与确认流程
│   ├── refimg.py            # 参考图/角色卡
│   ├── video.py             # 视频任务
│   ├── office.py            # Word / Excel / PPT
│   ├── tables.py            # 表格处理
│   ├── charts.py            # 图表渲染
│   ├── fmhy.py / finder.py / soft.py / magnet.py / watch.py / nav.py
│   ├── card.py / progress.py / menu.py / convs.py
│   ├── store.py / state.py / topic.py / housekeeper.py / convlog.py
│   ├── search.py / webfetch.py / vision.py
│   ├── wallet.py / imgquota.py / stat.py / health.py / selfcheck.py
│   └── ...
├── config.example.json      # 配置模板（占位符）
├── configs/                 # 厂商配置样例
├── deploy/                  # systemd / supervisord 部署辅助脚本
├── scripts/                 # 配置向导、部署自检、回归脚本
├── tests/                   # 离线单测
├── tools/                   # 辅助工具（菜单、通道自检）
├── docs/                    # README 界面示意图
├── requirements.txt
├── install.sh               # 一键安装/启动/停止
├── VERSION
└── README.md
```

## 快速开始

### 环境要求

- Python 3.9+（推荐 3.10/3.12）
- 一台可长期在线的 Linux 主机（1 核 1G 可运行普通聊天；画图/图表建议更多内存）
- 一个飞书企业自建应用
- 至少一个 OpenAI 兼容模型 API Key

### 方式一：一键安装

```bash
git clone https://github.com/ethosxxx2809/feishu-llm-bot.git
cd feishu-llm-bot
bash install.sh
```

脚本会创建 `.venv`、安装依赖、调用 `scripts/setup_config.py` 询问飞书 App ID/Secret 和模型 Key，生成权限为 `600` 的 `config.json`，然后后台启动 `main.py`。

日常命令：

```bash
bash install.sh status
bash install.sh logs
bash install.sh restart
bash install.sh stop
```

### 方式二：手动启动

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 scripts/setup_config.py
python3 main.py
```

### 方式三：Docker

```bash
cp config.example.json config.json
# 编辑 config.json，填入飞书与模型凭证
docker compose up -d
docker compose logs -f
```

### 飞书后台配置

1. 打开 [open.feishu.cn](https://open.feishu.cn) → 开发者后台 → 创建企业自建应用。
2. 添加应用能力 → 机器人。
3. 权限管理中至少开通：
   - `im:message:send_as_bot`：以机器人身份发消息
   - `im:message.p2p_msg:readonly`：读取单聊消息
   - `im:message.group_at_msg:readonly`：读取群聊 @ 消息
   - `im:resource`：收发图片和文件
   - `im:chat:readonly`：读取群信息
   - `im:chat`：可选，建群/改群名（多对话功能）
4. 事件与回调 → 事件配置 → 订阅方式选择“使用长连接接收事件”，添加 `im.message.receive_v1`。
5. 版本管理与发布 → 创建版本并发布。可用范围仅选自己通常可免审。
6. 凭证与基础信息 → 复制 App ID / App Secret 填入 `config.json` 的 `feishu` 段。

在飞书里给机器人发“你好”，能收到回复即表示链路正常。也可以用部署自检脚本检查：

```bash
python3 scripts/check_deploy.py
```

## 配置说明

完整字段见 `config.example.json`。最常改的是 `feishu` 和 `llm`：

| 字段 | 说明 |
|---|---|
| `feishu.app_id` / `feishu.app_secret` | 飞书自建应用凭证（必填） |
| `feishu.ready_chat_id` | 可选：启动后发送一条“已就绪”消息的会话 `chat_id`；也可用环境变量 `FEIYU_READY_CHAT_ID` 指定，不填则不发送 |
| `feishu.admin_chat_id` | 可选：允许使用 `/cli` 的管理员单聊 `chat_id` |
| `llm` | 默认模型配置：`base_url`、`api_key`、`model`、上下文与超时参数 |
| `llm_profiles[]` | 多模型档案；每项可配置 `id / label / base_url / model / api_keys / tier / vision / enabled` |
| `features` | 功能开关：多模型、搜索、记忆、自检、视觉、表格、链接直读等 |
| `search` | 搜索后端与结果数量 |
| `image` | 画图开关、通道、尺寸、超时、各通道密钥（例如 `ark`、`zhipu`、`pollinations` 等） |

配置会在运行时热加载；修改代码后需要重启进程。不要把真实的 `config.json`、`config_lite.json`、`configs/config.local*.json` 提交到 Git。

## 口令速查

| 口令 | 作用 |
|---|---|
| `/model` / `/model 2` | 查看或切换模型 |
| `/mode` | 切换模式：普通 / 资源 / 思考 / 协同 / 快速 |
| `/search on\|off` | 开关联网搜索 |
| `/panel` | 打开控制台卡片 |
| `/status` | 当前模型、模式、联网状态与上下文轮数 |
| `/usage` | 本会话 token 用量 |
| `/memory` | 查看长期记忆；`/memory del N` 删除；`/memory clear` 清空 |
| `/new 名字` / `/rename 名字` / `/convs` | 多对话管理（需要相应权限） |
| `/draw 描述` | 文生图入口（确认画图通道后再执行） |
| `/export` / `/word` / `/ppt` | 把上一条回答导出为表格 / Word / PPT |
| `/find`（`/找`） | 查询资源目录；`/翻` `/回` 翻页 |
| `/watch`（`/看`）、`/down`（`/下`）、`/magnet`（`/种`）、`/nav` | 看片、软件、磁力、导航 |
| `/clear` | 清空当前会话历史（长期记忆需用 `/memory clear`） |
| `停` / `停下` / `别说了` | 打断正在生成的回答 |
| `/help` | 查看机器人返回的完整帮助 |

## 测试

```bash
python3 -m unittest discover -s tests -v
```

脚本 `scripts/regress_chat.py` 可用于对话链路回归（会调用已配置模型，不会写入真实聊天记录）；`scripts/check_deploy.py` 用于检查飞书凭证、权限和长连接状态。

## 安全说明

- `config.json`、`config_lite.json`、`configs/config.local*.json`、`data/`、`*.log`、备份与虚拟环境已在 `.gitignore` 中忽略。
- 开源版本不包含任何真实密钥、飞书会话 ID、个人路径或聊天记录。
- 本仓库代码会以你的飞书应用身份读写消息，并把对话发送给你配置的模型/搜索/画图服务；请只部署在自己的可信环境中。
- 发现安全问题请通过仓库 Issue 或私密渠道联系维护者，不要在公开 Issue 中粘贴密钥或会话数据。

## License

[MIT](LICENSE) © 2026 ethosxxx2809