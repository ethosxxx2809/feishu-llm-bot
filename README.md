# 飞书大模型机器人 · feishu-llm-bot

一个跑在飞书里的多模型 AI 助手：长连接收消息，模型层可插拔，带联网搜索、办公文档导出、表格与图表、多对话、可打断、自动清理。

单进程，纯 Python，不依赖公网域名（用飞书长连接），一台 1 核 1G 的小机器就能跑。

当前版本见 `VERSION`。

---

## 1. 它长什么样

在飞书里 @ 它或者单聊，直接说人话：

- 「帮我写个季度总结，导出成 Word」
- 「把这几个数据做成 Excel，带柱状图」
- 「搜一下最近的 XX 政策，给我链接」
- 「/panel」——打开控制台卡片，点按钮切模型、切档位、开关联网
- 「停」——正在生成时随时打断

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
        └── app/housekeeper.py 内存管家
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

---

## 4. 目录结构

```
feishu-llm-bot/
├── bot.py                  # 内核（不建议改）
├── main.py                 # 扩展层入口
├── main_lite.py            # 轻量版入口（换配置，共用扩展层）
├── config.json             # 实际配置（含密钥，.gitignore）
├── config_lite.json        # 轻量版配置（含密钥，.gitignore）
├── config.example.json     # 配置模板
├── configs/                # 各厂商配置样例
├── app/                    # 扩展能力包
├── deploy/
│   ├── supervisord.feishu-bot.v12.conf
│   ├── supervisord.feishu-lite.conf
│   └── recover.sh          # 容器重建后一键拉起
├── scripts/regress_chat.py # 回归脚本
├── requirements.txt
├── run.sh
├── VERSION
└── README.md
```

---

## 5. 快速开始

### 5.1 飞书侧

1. 在[飞书开放平台](https://open.feishu.cn)创建「企业自建应用」，添加「机器人」能力
2. **权限**（应用身份）：
   - `im:message:send_as_bot` 以应用身份发消息
   - `im:message.p2p_msg:readonly` 读单聊消息
   - `im:message.group_at_msg:readonly` 读群 @ 消息
   - `im:resource` 上传图片/文件
   - `im:chat:readonly` 读群信息（要多对话建群则需要 `im:chat` 写权限）
3. **事件**：订阅 `im.message.receive_v1`，订阅方式选「长连接」
4. **发布**：创建版本并发布（可用范围仅自己时免审核）
5. 拿到 App ID / App Secret

### 5.2 本地跑

```bash
pip install -r requirements.txt
cp config.example.json config.json   # 填入 feishu 凭证与模型 api_key
python3 main.py                      # 或 python3 bot.py 跑最简内核
```

### 5.3 常驻

```bash
sudo cp deploy/supervisord.feishu-bot.v12.conf /opt/gem/supervisord/feishu-bot.conf
sudo supervisorctl -c /opt/gem/supervisord.conf reread
sudo supervisorctl -c /opt/gem/supervisord.conf update
```

容器重建后配置会丢，`bash deploy/recover.sh` 一键装回。

---

## 6. 配置说明

`config.example.json` 是完整模板，主要字段：

| 字段 | 说明 |
|---|---|
| `feishu.app_id / app_secret` | 飞书应用凭证 |
| `llm` | 默认模型（单模型模式用） |
| `llm_profiles[]` | 多模型档案：`id / label / base_url / model / api_keys / tier / vision` |
| `llm.max_history_rounds` | 保留轮数，默认 40 |
| `llm.history_chars` | 历史字符上限，超出压缩 |
| `features.search` | 联网搜索开关 |
| `features.models` | 多模型路由开关 |
| `features.memory` | 长期记忆开关 |
| `search.provider` | `bocha` / `kimi` |
| `search.rewrite` | 是否先改写检索词 |

配置**热加载**：改 `config.json` 后不用重启（改代码才需要）。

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

- 非流式请求（部分中转站回退路径）打断要等请求返回，最长约 20 秒
- 协同模式吃资源，写长文时建议用单模型
- 多对话建立在飞书群上，需要 `im:chat` 写权限
- 长连接模式下应用必须保持在线，进程挂了就收不到消息（用 supervisord 兜底）

---

## 9. 开发约定

- **只加不改**：新功能写进 `app/`，`main.py` 里用猴子补丁挂上去，`bot.py` 保持原样
- **失败要降级**：搜索失败退化到直答，协同不足明说失败，不要假装成功
- **配置优于代码**：能通过 `config.json` 调的，不写死在代码里
- **日志要能定位**：所有关键路径（流式首字、完成、打断、路由、协同）都有带模块名的日志

---

## License

个人项目，未指定许可证。默认保留所有权利；如需复用请先联系。
