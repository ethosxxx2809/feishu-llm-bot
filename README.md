# 飞书大模型机器人 · feishu-llm-bot

<p align="center">
  <img src="docs/chat.svg" width="380" alt="在飞书里让它写文档并导出 Word">
</p>

## 先说清楚这是什么

把**外部大模型 API** 接到**飞书**里的一个机器人。你在飞书发消息 → 你自己的机器收到 → 转发给模型厂商 → 拿到回答发回飞书。

它本身**不含模型，也不训练模型**，模型能力来自你自己买的 API（DeepSeek、Kimi，或任何 OpenAI 兼容接口）。

**它天生是为飞书做的。** 长连接收消息、卡片按钮、群即对话、@ 触发、文件回传——这些都是照着飞书的机制写的。换到微信、钉钉、Slack 要重写整个接入层，不是改个配置的事。

**适合：**

- 在飞书里要一个能查资料、写文档、出表格和 PPT 的助手
- 公司本来就用飞书，想加一个不占公网入口的 AI 入口
- 在用豆包工作、不想碰命令行，愿意把 GitHub 临时授权给 AI 代劳的
- 想自己掌控模型选择和数据流向（消息先过自己的机器）

**不太适合：**

- 想开箱即用的：要先建飞书应用、先买模型 API
- 几十上百人同时用的：单进程，没做多租户，也没做过并发压测

> **只想快点跑起来**：在用豆包工作的话，连上 GitHub 连接器，一句话就能让它替你装完 —— 见第 5 节开头那条 5.0。

## 跑在哪

| 部署位置 | 情况 |
|---|---|
| **Linux 云主机** | 作者长期这么跑，**推荐**。1 核 1G 够，不需要公网 IP |
| Docker（任意装了 Docker 的机器） | 给了镜像，环境一致；没在 Windows 容器上验证过 |
| 自己的电脑（Windows / macOS / Linux） | **理论可行，作者没实测**。代码没写死云环境，Python 3.9+ 能跑；但电脑合盖、休眠、关机就断线，飞书那边就收不到消息 |

**关于本地部署**：这套东西不是只能在云上跑，也没绑任何一家云。但作者自己**只在 Linux 云主机上长期跑过**，个人电脑上没试过，所以不敢保证开箱即用——真要在本机跑，按第 5 节的方式三走，出问题得自己调。

## 它是三段拼起来的

```
飞书（入口）              你的机器（这个仓库）           模型厂商（大脑）
建个自建应用        →     跑 main.py，长连接收消息   →   DeepSeek / Kimi / 中转站
免费                     1 核 1G 够用，不要公网 IP      按 token 付费，钱花在这里
```

- **不用买服务器域名**：走飞书长连接（出站 WebSocket），不需要公网 IP、不需要备案、不用配回调地址
- **不用显卡**：模型在厂商那边跑，这里只发 HTTP 请求
- **要花钱的只有模型 API**：飞书自建应用免费；普通问答一次几分钱到几毛钱，看模型和长度
- **消息经过你的机器**：内容先进你的服务器再转给厂商，敏感信息别往里发

单进程，纯 Python。当前版本见 `VERSION`。

---

## 1. 它长什么样

在飞书里 @ 它或者单聊，直接说人话：

- 「帮我写个季度总结，导出成 Word」
- 「把这几个数据做成 Excel，带柱状图」
- 「搜一下最近的 XX 政策，给我链接」
- 「/panel」——打开控制台卡片，点按钮切模型、切档位、开关联网
- 「停」——正在生成时随时打断

<p align="center">
  <img src="docs/panel.svg" width="330" alt="控制台卡片：切模型、切档位、开关联网">
</p>

---

## 2. 架构：内核 + 扩展层

项目全名「飞书大模型机器人」，内部代号「肥鱼机器人」，仓库名用 feishu-llm-bot。

这套代码最重要的设计约束是 **`bot.py` 只读不改**。所有新能力都做在扩展层里，这样内核永远可以回滚到最简可用状态。

```
飞书长连接 (lark-oapi ws)
        │
        ▼
     bot.py            ← 内核：收消息、调模型、回复。稳定，不改
        │  (import 时被猴子补丁)
        ▼
     main.py           ← 扩展层：包装内核的每个出口，挂上新能力
        │
        ├── app/router.py      多模型路由 / 四档模式 / 协同 / 流式
        ├── app/progress.py    进度卡（流式正文 + 工具条）
        ├── app/card.py        控制台卡片与按钮回调
        ├── app/commands.py    口令解析：/model /mode /search /panel ...
        ├── app/store.py       SQLite 长期状态（会话、用量、记忆）
        ├── app/search.py      联网搜索（博查 / Kimi）
        ├── app/office.py      Word / Excel / PPT 导出
        ├── app/tables.py      表格理解与生成
        ├── app/charts.py      图表渲染
        ├── app/vision.py      图片理解
        ├── app/ctl.py         打断信号
        ├── app/convs.py       多对话（飞书群 = 对话）
        ├── app/topic.py       话题切换清理
        ├── app/housekeeper.py 内存管家
        ├── app/webfetch.py    链接直读（抓网页正文）
        └── app/health.py      运行时自检
```

**为什么这么拆**：飞书机器人的事故大多来自"越改越不敢动"。内核保持薄，扩展层可以整块禁用——`main.py` 起不来时直接 `python3 bot.py` 仍然是一个能用的最简机器人。

---

## 3. 能力清单

### 3.1 多模型路由

`config.json` 的 `llm_profiles` 是一组模型档案，每个档案独立配置 `base_url / api_key / model / 超时 / 视觉能力`。运行时按会话记忆当前选的是哪个，`/model` 或控制台按钮切换，下一条消息生效。

联网搜索时优先选支持工具调用的档案；长文场景自动挑上下文更大的模型。

### 3.2 四个档位

`/mode` 切换，或控制台点按钮：

| 档位 | 行为 |
|---|---|
| `off` 关闭 | 正常跑，用当前选的模型 |
| `think` 思考 | 先推理再给结论，响应慢但更稳 |
| `collab` 多模型协同 | 2–3 个模型并行回答，再汇总成一份 |
| `fast` 速度 | 跳过搜索与推理，直接答 |

协同模式有一条硬规则：**至少要两个模型真正答上来**，不足时明确告诉你谁失败了，不拿一个模型的答案冒充"协同结果"。

### 3.3 联网搜索

`features.search` 打开后，判断问题需要时效信息时自动检索，结果带来源链接。搜索词会先改写一轮，避免把口语直接丢给搜索引擎。也支持手动 `/search on|off`。

### 3.4 办公三件套

- **Word**：`.docx`，标题层级、正文、表格
- **Excel**：`.xlsx`，多 sheet、表头样式、列宽
- **PPT**：`.pptx`，封面 + 内容页

生成的文件直接发回飞书聊天，不落公网。

### 3.5 表格与图表

上传 Excel/CSV 可以直接问「这表里哪个月最差」「按区域汇总」，也可以让它生成新表或画图（柱状、折线、饼图）。

### 3.6 多对话

**一个飞书群 = 一个独立对话**。群名就是对话名，`chat_id` 不同则上下文、模式、模型全部隔离。

- `/new 名字`：新建一个对话（建群并拉你进去）
- `/rename 名字`：改当前对话名
- `/convs`：列出所有对话

### 3.7 可打断

生成过程中发「停」「停下」「别说了」或点卡片上的停止，会立刻掐断上游流。实现方式是流式读取放到后台线程 + 队列，主循环每 0.4 秒查一次中断信号，命中就关流。

### 3.8 上下文与内存

- 默认保留最近 40 轮，超长历史自动压缩
- `topic.py` 检测话题切换：连续几轮聊新话题时清掉旧话题历史，避免上下文被无关内容污染
- `housekeeper.py` 定期回收闲置会话（默认 24 小时）、限制单会话总量，防止长跑进程内存膨胀
- 长期记忆存 SQLite，进程重启不丢

### 3.9 链接直读

发一个网址过来，它直接打开页面抓正文，再基于正文回答，不是把网址丢给搜索引擎猜。

- 一条消息最多读 3 个链接，单页正文上限 6000 字（`features.webfetch_max_chars` 可调）
- 正文提取按 `<article>` → `<main>` → 公众号 `#js_content` 的优先级找容器，尽量避开导航栏噪声
- 抓不到会分三种说法：不是网页 / 要求登录或人机验证 / 抽不出正文（纯图片或前端渲染）
- 纯链接消息不再触发联网检索，避免几条无关摘要把刚抓到的正文盖掉
- 失败自动重试一次（超时缩到 5 秒），失败原因写进日志：`链接直读失败：<url> → <原因>`
- `features.webfetch: false` 可整体关掉

GitHub 仓库页、文档站、博客、公众号文章都能读。需要登录的页面和纯 JS 渲染的 SPA 抓不到，这时它直接说打不开，不编内容。

### 3.10 运行时自检

在飞书里问「你现在什么状态」「你会什么」「你缺什么」「你是什么模型」，回一份实测报告，不是念配置：

- 进程 pid、启动多久、占多少内存
- 当前档位和模型（显示名，不是内部 id）
- 六项开关的实际状态：联网 / 本会话联网 / 链接直读 / 记忆 / 复杂题自查 / 多模型协同
- 记忆上限，以及本会话已存多少轮
- 依赖版本：requests / openai / lark_oapi，缺哪个标 ❌
- 配置体检：飞书凭证、主模型 key、档案有没有 key、`config.json` 权限是不是 600、能不能读到配置
- 日志尾部约 500 行里的警告/错误条数，以及最后一条是什么

排障第一步先问它，能省掉好几轮来回。

---

## 4. 目录结构

```
feishu-llm-bot/
├── install.sh              # 一键安装/启动/停止（推荐先看这个）
├── Dockerfile              # 容器镜像
├── docker-compose.yml      # docker compose up -d
├── bot.py                  # 内核（不建议改）
├── main.py                 # 扩展层入口
├── main_lite.py            # 轻量版入口（换配置，共用扩展层）
├── config.json             # 实际配置（含密钥，.gitignore）
├── config_lite.json        # 轻量版配置（含密钥，.gitignore）
├── config.example.json     # 配置模板（完整字段）
├── configs/                # 各厂商配置样例
├── app/                    # 扩展能力包
│   ├── router.py           # 主路由：档位 / 搜索 / 链接直读 / 自检接入
│   ├── webfetch.py         # 链接直读：抓网页正文
│   └── health.py           # 运行时自检
├── docs/                   # README 用的界面图（SVG）
├── deploy/
│   ├── conf.d/             # 守护配置放这儿（持久目录，重启不丢）
│   │   ├── feishu-bot.conf
│   │   └── feishu-lite.conf
│   ├── supervisord.feishu-bot.v12.conf
│   ├── supervisord.feishu-lite.conf
│   └── recover.sh          # 容器重建后一键拉起（幂等）
├── scripts/
│   ├── setup_config.py     # 交互生成 config.json
│   ├── apply_extensions.py # 把链接直读 / 自检接进 router.py（幂等）
│   ├── check_deploy.py     # 部署自检：凭证 / 权限 / 长连接
│   └── regress_chat.py     # 对话质量回归
├── requirements.txt
├── run.sh
├── VERSION
└── README.md
```

---

## 5. 装起来

### 交接单：现在有什么，还缺什么

先看一眼再动手，省得重复造轮子。

**已经在这个仓库里、拿来就能用的：**

| 东西 | 在哪 |
|---|---|
| 全套运行代码（内核 + 扩展层，纯 Python，无编译步骤） | `bot.py`、`main.py`、`app/` |
| 一键安装脚本（建环境 → 装依赖 → 写配置 → 起进程 → 查连接） | `install.sh` |
| 交互式配置向导（问你 5 个值，自动写 `config.json`，权限 600） | `scripts/setup_config.py` |
| 部署自检（凭证 / 读群 / 收发文件 / 发消息 / 长连接） | `scripts/check_deploy.py` |
| 完整配置模板 + 三家厂商样例 | `config.example.json`、`configs/` |
| 容器化（自带中文字体，`data/` 挂载） | `Dockerfile`、`docker-compose.yml` |
| 进程守护与崩溃恢复 | `deploy/`（supervisord ×2、`conf.d/`、`recover.sh`） |
| 界面示意图 | `docs/` |

代码这部分**不用再写一行**，缺的是下面三样。

**必须你自己来、代码替不了你的：**

| 事项 | 为什么必须你做 | 成本 |
|---|---|---|
| 一台常开的 Linux | 长连接要一直在线，关机就收不到消息 | 1 核 1G 就够，云主机几十块一月；旧电脑 / NAS / 树莓派也行 |
| 飞书企业 + 自建应用 | 建应用、开权限、发布版本都得人在后台点 | 约 5 分钟，免费，见 5.5 |
| 模型 API Key | 用的是你自己的账号和额度 | 按 token 计费，一次问答几分到几毛 |

**可选，不做也能跑：** 想开机自启就配 supervisord（5.8）；想全公司用就走管理员审核（5.5）；机器上有 Docker 就走 5.3。

> 如果你是被派来部署这个仓库的 AI：代码是完整的，不用重写。按 5.2 装、用 5.5 的单子向人要凭证、最后跑 5.6 自检，把阻塞项报回去就行。

### 5.0 最省事：让豆包工作代劳（完全不碰命令行）

如果你在用**豆包工作**，走这条，不用自己敲任何命令：

1. 打开豆包工作，在**连接器**里连上 **GitHub**（首次会让你授权一次）
2. 把下面这段发给它：

```
帮我把 https://github.com/ethosxxx2809/feishu-llm-bot 部署起来。
先 clone 到 /opt/feishu-llm-bot，读 README 第 5 节，按方式一装。
需要飞书 App ID、App Secret、模型 API Key 的时候停下来问我。
装完跑 scripts/check_deploy.py 自检，把缺的权限告诉我。
```

3. 它会自己拉仓库、建虚拟环境、装依赖，然后停下来问你那三个值
4. 装完在飞书里发一句「你好」验收

**为什么这条路靠谱**：这套代码本身就是在豆包工作里写出来、并且用 GitHub 连接器一个文件一个文件推上去的。仓库结构、依赖、容易踩的坑它都熟，比自己从零摸快得多。

换成带 GitHub 的其它 AI 助手也行，提示词一样能用。

AI 替不了你的只有两件事：去飞书后台建应用拿凭证（见 5.5），以及买模型 API Key。

### 5.1 先准备三样东西

| 要什么 | 从哪拿 | 花钱吗 |
|---|---|---|
| 一台常开的 Linux | 最便宜的云主机（1 核 1G 够）、旧笔记本、NAS、树莓派都行 | 服务器钱 |
| 模型 API Key | DeepSeek 开放平台 / Kimi 开放平台 / 任意 OpenAI 兼容中转站 | 按 token 付费 |
| 一个飞书企业 + 自建应用 | 见 5.5，约 5 分钟。需要你是管理员，或被授予「开发者」权限 | 免费 |

Windows 用 WSL2；macOS 能直接跑，但合盖就断，只适合试。

### 5.2 方式一：一条命令（推荐）

```bash
git clone https://github.com/ethosxxx2809/feishu-llm-bot.git
cd feishu-llm-bot
bash install.sh
```

脚本做四件事：建 `.venv` → 装依赖 → 问你 5 个值写进 `config.json` → 后台起进程并检查是否连上飞书。

看到 `✓ 长连接已建立`，就去飞书发「你好」。

日常命令：

```bash
bash install.sh status    # 在不在跑
bash install.sh logs      # 跟日志
bash install.sh restart   # 改了代码
bash install.sh stop
```

pip 慢就换源：

```bash
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple bash install.sh
```

老仓库拉下来发现 `router.py` 是旧的、没有链接直读和自检？跑一次补丁脚本（幂等，接过的会跳过）：

```bash
.venv/bin/python3 scripts/apply_extensions.py
```

`install.sh` 已经自动带上这一步，不用手动跑。

### 5.3 方式二：Docker

机器上已经有 Docker，就用这个，省掉 Python 环境问题：

```bash
cp config.example.json config.json   # 先按 5.5 填好凭证和 key
docker compose up -d
docker compose logs -f
```

镜像自带中文字体（图表不变方框），`data/` 挂到宿主机，重启不丢记忆和用量。

### 5.4 方式三：先在自己电脑上试（不常驻）

只想看看它长什么样，不想先买机器：

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python3 scripts/setup_config.py
python3 scripts/apply_extensions.py
python3 main.py
```

`Ctrl+C` 停。

这条路线**作者没实测过**（他只跑过 Linux 云主机），而且电脑休眠、关机就断线，只适合验证，不适合日常挂机。Windows 建议用 WSL2 走方式一。

飞书那边照样要按 5.5 配好，否则收不到消息。

### 5.5 飞书后台：从建应用到上线（必做，约 5 分钟）

**先纠正一个说法**：飞书没有「上传应用包」这回事，不需要你准备 apk、zip 之类的文件。自建应用是在开发者后台**建**出来的，配好能力、权限、事件后**发布版本**，它就出现在企业工作台里。

**动手前确认三件事：**

1. 你有飞书**企业**（团队），不是个人版
2. 你是这个企业的**管理员**，或者被管理员授予了「开发者」权限
3. 企业没关掉自建应用（有些企业为了安全会关闭）

**企业侧要不要审核，取决于你想给谁用：**

| 可用范围 | 怎么选 | 审核 |
|---|---|---|
| 只有自己 | 指定成员 → 选自己 | 一般免审，发布即生效 |
| 几个人 / 某个部门 | 指定成员或部门 | 多数企业免审，看企业设置 |
| 全公司 | 全员 | 要走管理员审核，时间不定 |

个人玩、自己用，选第一种就行，不用等任何人。

**然后这六步：**

1. 打开 [open.feishu.cn](https://open.feishu.cn) → 开发者后台 → **创建企业自建应用**，名字随便起
2. 左侧「添加应用能力」→ 勾选 **机器人**
3. 左侧「权限管理」→ 搜索并开通下面这些：

| 权限 code | 用途 | 必需 |
|---|---|---|
| `im:message:send_as_bot` | 以机器人身份发消息 | 必需 |
| `im:message.p2p_msg:readonly` | 读单聊消息 | 必需 |
| `im:message.group_at_msg:readonly` | 读群里 @ 它的消息 | 必需 |
| `im:resource` | 收发图片和文件 | 必需 |
| `im:chat:readonly` | 读群信息 | 建议 |
| `im:chat` | 建群、改群名（`/new` 多对话要用） | 可选 |

4. 左侧「事件与回调」→ **事件配置** → 订阅方式选「**使用长连接接收事件**」→ 添加事件 `im.message.receive_v1`
5. 左侧「版本管理与发布」→ 创建版本 → 申请发布。可用范围只选自己时**免审核**，立刻生效
6. 左侧「凭证与基础信息」→ 复制 **App ID** 和 **App Secret**，填进 `config.json` 的 `feishu` 段

> 长连接不用填「请求地址」。只要进程在跑，飞书就会把消息推过来。

**卡在「没有权限创建应用」**：找企业管理员给你「开发者」角色，或让管理员代建一个把 App ID / Secret 给你。**企业关了自建应用**：需要管理员在管理后台的「应用管理」里打开。

### 5.6 自检：一条命令查出差在哪

装到一半不确定成没成，或者在替别人部署，直接跑：

```bash
python3 scripts/check_deploy.py
```

它依次查五件事：凭证能不能换 token、读群权限、收发文件权限、发消息权限、本地长连接有没有起来。缺什么当场告诉你去开哪个权限。

```
检查对象：cli_xxxxxxxxxxxx

✓ 凭证有效，换到了 tenant_access_token
✓ 读群列表通过（im:chat:readonly 已开）
✗ 没有文件收发权限
    → 权限管理 → 开通 im:resource，然后重新发布版本

结果：1 项阻塞。
```

想连发消息那条一起验，加自己的 open_id：

```bash
python3 scripts/check_deploy.py --send-to ou_你的open_id
```

open_id 从哪来：先给机器人随便发句话，再 `grep -o 'ou_[a-z0-9]*' bot.log | tail -1`。

**改完权限必须重新发布一次版本**，不发布等于没改——这是这套流程里最容易漏的一步，卡住的人九成卡在这。

### 5.7 怎么算装好了

先跑 5.6 的自检，阻塞项清零；然后在飞书里搜到这个机器人（单聊，或拉进群 @ 它），发一句「你好」：

- 回了 → 装完了
- 没反应 → 按顺序查两下：

```bash
bash install.sh status     # 进程在不在
tail -30 bot.log           # 有没有 connected to wss，报的什么错
```

最常见的三个原因：应用没发布、事件没订 `im.message.receive_v1`、权限没开通。

### 5.8 让它一直活着

`install.sh` 用的是 `nohup`，机器重启后不会自动起。要开机自启：

```bash
bash deploy/recover.sh
```

它做三件事：把两版守护配置装进 `deploy/conf.d/`（仓库内的持久目录）、把 supervisord 的 include 永久指过去、再 reread + update 拉起来。

**这里有个坑，值得单独说：`/opt/gem/supervisord/` 是临时目录**，容器一重启，里面的自定义 conf 就被重置了 —— 表现是飞书发消息没人回、进程凭空消失、`supervisorctl status` 报 `no such process`。所以守护配置必须放在仓库目录下，只有那里的文件活得比重启长。

放好之后，容器重启时 supervisord 会自己读到 `deploy/conf.d/*.conf`，两个机器人自动起来。万一 `supervisord.conf` 本体也被镜像覆盖了，再跑一次 `bash deploy/recover.sh` 就修好，脚本是幂等的。

conf 里的 `directory` 是绝对路径，clone 到别的位置记得改成实际路径。

起来了怎么确认：

```bash
sudo supervisorctl -c /opt/gem/supervisord.conf status feishu-bot feishu-lite
grep "connected to wss" bot.log | tail -1
```

冷启动时进程会卡在磁盘 IO 上一两分钟（`ps` 里状态是 `D`），别急着判定挂了；看到 `connected to wss` 才算连上。

---

## 6. 配置说明

`config.example.json` 是完整模板。**只想跑起来，改 `feishu` 和 `llm` 两段就够**，其余保持默认。

| 字段 | 说明 |
|---|---|
| `feishu.app_id / app_secret` | 飞书应用凭证（必填） |
| `llm` | 默认模型，也是单模型模式的全部配置 |
| `llm_profiles[]` | 多模型档案，控制台和在 `/model` 里能切的那些 |
| `llm.max_history_rounds` | 保留轮数，默认 40 |
| `llm.history_chars` | 历史字符上限，超出按字符压缩 |
| `features.models` | 多模型路由开关 |
| `features.search` | 联网搜索总开关 |
| `features.memory` | 长期记忆（「记住：…」） |
| `features.self_check` | 复杂题二次自查 |
| `features.webfetch` | 链接直读：发网址直接抓正文，不当搜索词用 |
| `features.webfetch_max_chars` | 单页正文上限，默认 6000 字 |
| `features.vision` | 图片理解 |
| `features.sheets` | 表格读写 |
| `search.provider` | `bing_cn`（免密钥）/ `bocha` / `kimi_pro` |
| `search.rewrite` | 是否先把口语改写成检索词 |

档案（`llm_profiles[]` 的一项）里值得注意的字段：

| 字段 | 说明 |
|---|---|
| `id` | 档案标识，`deepseek` / `kimi` 会被协同模式优先选中 |
| `api_keys[]` | 可以填多把，主 key 失败自动换下一把 |
| `tier` | `free` 的档位失败会自动降级到 `kimi` 档，并在回答前注明 |
| `vision` | `true` 才会被图片理解使用（纯文本模型硬发图只会瞎编，代码里直接拒答） |
| `enabled` | `false` 等于临时下线这个档案 |

配置**热加载**：改 `config.json` 后不用重启（改代码才需要）。

费用怎么算：`tier: paid` 的档案按用量计费，`tier: free` 的不扣费但有速率限制；控制台里用 🆓 / 💰 标出来了。

---

## 7. 口令表

| 口令 | 作用 |
|---|---|
| `/model` | 看模型列表；`/model 2` 直接切 |
| `/mode` | 四个档位切换 |
| `/search on\|off` | 联网开关 |
| `/panel` | 控制台卡片（按钮操作） |
| `/new 名字` | 新建对话 |
| `/rename 名字` | 重命名当前对话 |
| `/convs` | 对话列表 |
| `/status` | 当前模型、档位、联网、轮数 |
| `/memory` | 它记得你什么 |
| `/usage` | 用量统计 |
| `/clear` | 清空当前会话 |
| `停 / 停下 / 别说了` | 打断生成 |

---

## 8. 已知限制

- 模型能力完全取决于你接的那家 API：key 欠费、被限流、中转站挂了，机器人只能回错误
- 非流式请求（部分中转站回退路径）打断要等请求返回，最长约 20 秒
- 协同模式吃资源，写长文时建议用单模型
- 多对话建立在飞书群上，需要 `im:chat` 写权限
- 长连接模式下应用必须保持在线，进程挂了就收不到消息（用 supervisord 兜底）
- 只支持飞书自建应用，不支持商店应用；不支持多租户，一套部署服务一个企业
- 链接直读抓不到需要登录的页面和纯 JS 渲染的单页应用，这是抓取方式的边界，不是 bug

---

## 9. 开发约定

- **只加不改**：新功能写进 `app/`，`main.py` 里用猴子补丁挂上去，`bot.py` 保持原样
- **失败要降级**：搜索失败退化到直答，协同不足明说失败，不要假装成功
- **配置优于代码**：能通过 `config.json` 调的，不写死在代码里
- **日志要能定位**：所有关键路径（流式首字、完成、打断、路由、协同）都有带模块名的日志

---

## License

[MIT](LICENSE) © 2026 ethosxxx2809

随便用、随便改、随便商用，保留版权声明即可。
