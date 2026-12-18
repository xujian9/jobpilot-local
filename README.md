# JobPilot-Local

本地运行的求职自动化 Agent：接管你本机的 Chrome，在目标招聘平台上完成「简历解析 → 岗位巡航 → 匹配打分 → 生成打招呼语 → 投递 → HR 消息托管」全流程，所有数据（画像、岗位、聊天记录、Cookie）都留在本地。

> ⚠️ **仅供学习与个人效率实践**。自动化操作招聘平台可能违反平台用户协议并触发风控，请自行评估风险、控制频率、遵守平台规则。默认 `dry_run: true` 演习模式，不会发送任何消息。

---

## 特性

- **简历画像（Phase 1）**：PDF 简历经 LLM 解析为结构化画像（技能、项目、年限、期望薪资、搜索关键词），写入本地 SQLite。
- **真实浏览器巡航（Phase 1）**：通过 CDP 接管真实 Chrome（DrissionPage），持久化用户目录复用登录态；抓取岗位列表 + 详情页 JD，清洗反爬噪音。
- **零 Token 硬过滤**：公司名/JD 黑名单（外包、驻场…）、HR 活跃度、薪资区间等在调用 LLM 前先筛掉。
- **匹配打分与话术生成（Phase 2）**：LLM 按画像给岗位打分并给出理由；通过后生成 60~90 字打招呼语，带**质检 + 重写**（字数硬约束、禁用 AI 模板腔词、必须引用简历中的具体项目/数据）。
- **风控与作息（Phase 3）**：`guardian.py` 限制工作时间窗口、每日投递配额、连续操作后强制休眠；命中验证码立即熔断并落盘状态，可 `--continue` 从 LangGraph checkpoint 恢复。
- **消息托管（Phase 4）**：轮询未读会话，意图分类——纯打招呼零 Token 固定回复、索要简历自动发附件、涉及面试/薪资等敏感话题升级人工接管，越权承诺词一律拦截。
- **本地面板（Phase 4）**：FastAPI + 单页控制台（`127.0.0.1:8765`，前端在 `web/static/index.html`），支持明暗主题、拖拽上传简历、一键启停、岗位漏斗与筛选展开、待接管消息处理、失败诊断与实时日志。

## 架构

```
                 ┌────────────────────────────────────────────┐
                 │              main.py (CLI)                 │
                 │  --init / --scan / --match / --run / --auto│
                 │  --inbox / --web / --status / --continue   │
                 └───────────────┬────────────────────────────┘
                                 │
      ┌──────────────────────────┼───────────────────────────────┐
      ▼                          ▼                               ▼
┌──────────────┐        ┌──────────────────┐             ┌──────────────┐
│ core/profiler│        │  graph/workflow  │             │  web/app.py  │
│ 简历→画像     │        │  LangGraph 状态机 │◄────────────│  本地面板     │
└──────┬───────┘        │ scan→filter→match│  启停/日志   └──────────────┘
       │                │ →apply→guardian  │
       ▼                └───┬──────────┬───┘
┌──────────────┐            │          │
│ core/matcher │◄───────────┘          ▼
│ 打分/话术/质检 │       ┌──────────────────┐      ┌──────────────────┐
└──────┬───────┘       │ browser/adapter  │─────►│ 真实 Chrome (CDP) │
       │               │ 招聘平台页面适配   │      │ data/chrome_profile│
       ▼               └────────┬─────────┘      └──────────────────┘
┌──────────────┐                │
│  core/llm.py │      ┌─────────▼────────┐      ┌──────────────────┐
│ OpenAI 兼容   │      │ config/selectors │      │  storage/db.py   │
└──────────────┘      │ platform.yaml    │      │  SQLite 持久化    │
                      └──────────────────┘      └──────────────────┘
      ┌──────────────────┐        ┌──────────────────┐
      │ core/concierge   │        │  core/guardian   │
      │ 未读消息托管       │        │  作息/配额/休眠    │
      └──────────────────┘        └──────────────────┘
```

## 目录结构

```
.
├── main.py                     # CLI 入口（各 Phase 命令）
├── requirements.txt
├── config/
│   ├── settings.yaml           # 全局配置（LLM / 浏览器 / 风控 / 匹配 / 托管 / 面板）
│   └── selectors/platform.yaml # 招聘平台 DOM 选择器（页面改版只改这里）
├── browser/
│   ├── driver.py               # Chrome 启动、元素查找、拟人操作、验证码检测
│   └── platform_adapter.py     # 登录、搜索、列表/详情抓取、投递、聊天页读写
├── core/
│   ├── profiler.py             # 简历解析 → 画像
│   ├── matcher.py              # 打分 + 话术生成 + 质检重写
│   ├── concierge.py            # 未读消息分类 / 自动回复 / 发简历 / 升级人工
│   ├── guardian.py             # 作息窗口、每日配额、强制休眠
│   └── llm.py                  # OpenAI 兼容 LLM 客户端
├── graph/workflow.py           # LangGraph 全自动状态机（checkpoint 可恢复）
├── storage/db.py               # SQLite 表结构与读写
├── utils/                      # 配置加载、通知推送
└── web/
    ├── app.py                  # 本地面板后端（FastAPI）
    └── static/index.html       # 面板前端（单页，无外部依赖）
```

## 快速开始

环境要求：Windows / macOS，Python 3.11+，本机已安装 Chrome。

```bash
pip install -r requirements.txt

# 1. 配置 LLM（二选一）
#    a) 在 config/settings.yaml 填 llm.api_key
#    b) 设置环境变量（推荐）
set JOBPILOT_LLM_API_KEY=sk-xxxx          # Windows
export JOBPILOT_LLM_API_KEY=sk-xxxx       # macOS / Linux

# 2. 解析简历生成画像
python main.py --init --resume ./path/to/resume.pdf --role "Python后端"

# 3. 首次运行会打开 Chrome，扫码登录招聘平台（登录态持久化到 data/chrome_profile）
python main.py --scan --limit 5

# 4. 演习：巡航 → 过滤 → 打分 → 生成话术（不发送）
python main.py --run --limit 6

# 5. 全自动挂机（需在作息窗口内，或临时 debug: true）
python main.py --auto --limit 30
python main.py --continue        # 验证码挂起后恢复

# 6. 消息托管 & 本地面板
python main.py --inbox --limit 10
python main.py --inbox --loop
python main.py --web             # http://127.0.0.1:8765
python main.py --status
```

### 真实投递

`config/settings.yaml` 中 `dry_run: false` 后才会真正点击「立即沟通」并发送话术。**建议先用演习模式确认打分与话术质量，再小批量开启。**

- **首次投递人工验收**：第一条真实投递成功后状态机会停在 `awaiting_review`，请到浏览器会话核对发送话术的气泡——确认已送达执行 `python main.py --continue`，若未送达执行 `python main.py --continue --reject` 回滚该岗位状态并扣减计数。验收通过后（`first_apply_reviewed` 标记）后续投递不再暂停。可通过 `workflow.require_first_apply_review: false` 关闭。
- **投递失败诊断**：每次失败会记录卡在哪一步（`stage/code/detail`，如 `find_chat_button/button_missing`、`verify_bubble/bubble_not_found`），可在 `python main.py --status` 的「最近投递失败」与面板岗位库的「诊断」列查看。

## 配置要点（`config/settings.yaml`）

| 配置段 | 说明 |
|---|---|
| `dry_run` / `debug` | 演习开关 / 调试开关（放宽作息与延迟） |
| `llm.*` | OpenAI 兼容接口（DeepSeek、Qwen、Moonshot、Gemini 等均可） |
| `scan.city_code` | 站点城市码（如 `101210100` 杭州、`101010100` 北京） |
| `scan.blacklist_keywords` | 命中即淘汰的公司/JD 关键词 |
| `match.pass_score` | 放行分数线（默认 70） |
| `match.greeting_length` | 打招呼语字数区间（默认 60~90） |
| `match.banned_words` | 话术禁用词（AI 模板腔） |
| `guardian.*` | 工作时段、每日配额、强制休眠 |
| `workflow.require_first_apply_review` | 首次真实投递后是否暂停等待人工验收（默认 `true`） |
| `concierge.*` | 自动回复字数、升级人工关键词、越权承诺词 |
| `web.*` | 面板监听地址与端口（默认仅本机） |

## 数据与隐私

- 所有运行数据在 `data/` 与 `logs/`：SQLite 数据库、Chrome 用户目录（含登录 Cookie）、上传简历、LangGraph checkpoint、日志。**这些均已加入 `.gitignore`，不会进入版本库。**
- 发送给 LLM 的内容仅限简历文本、岗位 JD 与必要的会话文本；请勿在简历中放入敏感信息。

## 已知限制

- 招聘平台页面结构与反爬策略会不定期变化，`config/selectors/platform.yaml` 与 `browser/platform_adapter.py` 中的清洗逻辑需随页面更新维护。
- 当前每个关键词只解析搜索结果第一页的卡片，候选岗位容易枯竭，`scan.max_pages` 尚未实际生效。
- 「发送附件简历」链路与未读角标选择器仅在部分场景下实测过，使用前建议先小流量验证。

## License

MIT
