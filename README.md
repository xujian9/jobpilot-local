# JobPilot-Local

本地运行的求职自动化 Agent：接管你本机的 Chrome，在目标招聘平台上完成「简历解析 → 岗位巡航 → 匹配打分 → 生成打招呼语 → 投递 → HR 消息托管」全流程，所有数据（画像、岗位、聊天记录、Cookie）都留在本地。

> ⚠️ **仅供学习与个人效率实践**。自动化操作招聘平台可能违反平台用户协议并触发风控，请自行评估风险、控制频率、遵守平台规则。默认 `dry_run: true` 演习模式，不会发送任何消息。

---

## 特性

- **简历画像（Phase 1）**：PDF 简历经 LLM 解析为结构化画像（技能、项目、年限、期望薪资、搜索关键词），写入本地 SQLite。
- **真实浏览器巡航（Phase 1）**：通过 CDP 接管真实 Chrome（DrissionPage），持久化用户目录复用登录态；抓取岗位列表 + 详情页 JD，清洗反爬噪音。
- **零 Token 硬过滤**：公司名/JD 黑名单（外包、驻场…）、HR 活跃度、薪资区间等在调用 LLM 前先筛掉。
- **匹配打分与话术生成（Phase 2）**：LLM 按画像给岗位打分并给出理由；通过后生成 60~90 字打招呼语，带**质检 + 重写**（字数硬约束、禁用 AI 模板腔词、必须引用简历中的具体项目/数据）。支持**话术 A/B**：`match.greeting_variants` 配置多套风格指令随机分流，落库 `greeting_variant`，按变体统计回复率。
- **风控与作息（Phase 3）**：`guardian.py` 限制工作时间窗口、每日投递配额、每日轮次与轮间冷却、城市数量上限、连续操作后强制休眠；**命中验证码立即熔断并冻结当日运行**（验证码是封号前兆），可 `--continue` 从 LangGraph checkpoint 恢复。
- **消息托管（Phase 4）**：轮询未读会话，意图分类——纯打招呼零 Token 固定回复、标准问答库（到岗时间/学历/工作年限/所在城市/专业）零 Token 直答、索要简历自动发附件（发送后校验简历卡片/气泡出现）、涉及面试/薪资/联系方式等敏感话题升级人工接管、HR 明确拒绝自动标记 `rejected` 且不回复不打扰；越权承诺词一律拦截；**自动回复出现手机号/邮箱/微信号时自动删句**，不主动交换联系方式。
- **自动跟进**：`--followup` 对投递后 2~7 天仍无回复、且未跟进过的岗位发一条礼貌跟进（同岗位仅一次；HR 已有来消息或待接管时跳过；受 `dry_run` 与验证码冻结约束）。
- **本地面板（Phase 4）**：FastAPI + 单页控制台（`127.0.0.1:8765`，前端在 `web/static/index.html`），支持明暗主题、拖拽上传简历、一键启停、阶段漏斗与岗位状态分布、话术变体回复率、岗位筛选展开、待接管消息（复制消息 / 标记已处理 / 全部标记已处理）、失败诊断与截图查看、人工闸门审计、系统体检与实时日志。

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
├── start.bat                   # Windows 双击启动：起面板 + 自动开浏览器
├── main.py                     # CLI 入口（各 Phase 命令）
├── requirements.txt
├── ROADMAP.md                  # 优化改进方案（P0/P1/P2 与安全边界）
├── config/
│   ├── settings.yaml           # 全局配置（LLM / 浏览器 / 风控 / 匹配 / 托管 / 面板）
│   └── selectors/platform.yaml # 招聘平台 DOM 选择器（页面改版只改这里）
├── browser/
│   ├── platform_base.py        # 平台适配层抽象（接口契约，接新平台只需实现它）
│   ├── driver.py               # Chrome 启动、元素查找、拟人操作、验证码检测
│   └── platform_adapter.py     # PlatformBase 实现：登录、搜索、抓取、投递、聊天页读写
├── core/
│   ├── profiler.py             # 简历解析 → 画像
│   ├── matcher.py              # 打分 + 话术生成 + 质检重写
│   ├── concierge.py            # 未读消息分类 / 自动回复 / 发简历 / 升级人工
│   ├── guardian.py             # 作息窗口、每日配额、轮次冷却、城市上限、验证码冻结、强制休眠
│   ├── doctor.py               # 环境与配置自检（--doctor / 面板体检）
│   └── llm.py                  # OpenAI 兼容 LLM 客户端
├── graph/workflow.py           # LangGraph 全自动状态机（checkpoint 可恢复）
├── storage/db.py               # SQLite 表结构与读写（含审计日志 audit_log）
├── utils/                      # 配置加载、通知推送、失败截图留痕（screenshots.py）
└── web/
    ├── app.py                  # 本地面板后端（FastAPI）
    └── static/index.html       # 面板前端（单页，无外部依赖）
```

## 快速开始

环境要求：Windows / macOS，Python 3.11+，本机已安装 Chrome。

> **完整教程见 [USAGE.md](USAGE.md)**：从装环境到挂机投递的分步指南、两道人工闸门说明、常见问题与配置速查。

**Windows 一键启动**：双击项目根目录的 `start.bat`——自动探测 Python、启动面板（`http://127.0.0.1:8765`）并打开浏览器，关掉窗口即停止。命令行方式：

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
python main.py --followup        # 自动跟进长期未回复的 HR
python main.py --web             # http://127.0.0.1:8765
python main.py --status
python main.py --doctor          # 环境与配置自检（配置/LLM/画像/登录/浏览器/选择器/数据库/护栏）
```

### 真实投递

`config/settings.yaml` 中 `dry_run: false` 后才会真正点击「立即沟通」并发送话术。**建议先用演习模式确认打分与话术质量，再小批量开启。**

- **投递前审批卡片**：`workflow.apply_approval` 档位控制——`off` 不审批（默认）、`once` 第一条真实投递前放行一次、`every` 每条都审批。审批挂起时面板出现审批卡片（公司/岗位/匹配分/话术预览 + 「确认投递 / 跳过」按钮），命令行等价 `python main.py --continue` / `python main.py --continue --skip`。
- **首次投递人工验收**：第一条真实投递成功后状态机会停在 `awaiting_review`，请到浏览器会话核对发送话术的气泡——确认已送达执行 `python main.py --continue`，若未送达执行 `python main.py --continue --reject` 回滚该岗位状态并扣减计数；**也可以直接在面板验收横幅里点按钮完成**（等价接口 `/api/review`）。验收通过后（`first_apply_reviewed` 标记）后续投递不再暂停。可通过 `workflow.require_first_apply_review: false` 关闭。
- **投递失败诊断**：每次失败会记录卡在哪一步（`stage/code/detail`，如 `find_chat_button/button_missing`、`verify_bubble/bubble_not_found`），并自动截取失败现场存到 `logs/screenshots/`（默认保留 7 天，`logging.screenshot_dir` / `screenshot_keep_days` 可调）；可在 `python main.py --status` 的「最近投递失败」与面板「投递失败诊断」/ 岗位库展开里查看，面板可直接点开截图。
- **人工闸门审计**：审批放行/跳过、首次投递验收确认/回滚都会写入 `audit_log`（动作、岗位、当时话术快照、来源 `web`/`cli`、时间）；`--status` 显示最近 5 条，面板「人工闸门审计」卡片显示最近 20 条。
- **系统体检**：`python main.py --doctor` 或面板顶栏「体检」按钮，逐项检查配置解析、大模型连通性（真实调用一次极小请求）、画像与附件简历、Chrome 登录缓存、浏览器与依赖、关键选择器完整性、数据库与迁移、风控护栏状态，给出通过/警告/失败与修复建议。
- **频率护栏**：真实投递模式下 `--auto` 受 `guardian.rounds_per_day`（默认 1 轮/日）与 `round_cooldown_hours`（默认 4 小时）限制，`--status` 与面板可看今日轮次、冷却剩余与冻结状态；多城市轮换列表 `scan.city_codes` 受 `guardian.max_cities`（默认 5）限制。
- **验证码当日冻结**：任意命令命中验证码后记录当日冻结，当天不再允许 `--scan` / `--auto` / `--inbox` / `--continue`，次日自动恢复。如已人工确认账号安全，可将 `guardian.freeze_after_captcha` 设为 `false`。
- **黑名单否定词**：`scan.blacklist_keywords` 支持「非外包」「不驻场」「无需驻场」等否定写法不误杀，ASCII 关键词按词边界匹配。

## 面板功能（`python main.py --web`）

- **今日概览**：KPI、投递配额进度、岗位状态分布、阶段漏斗、话术 A/B 回复率、**近 7 日趋势**（浏览/投递/回复柱状）。
- **操作台**：一键启停巡航/收件箱/自动跟进（子进程），运行中显示模式、PID、命令与耗时。
- **岗位库**：状态筛选、关键词搜索、下拉或点击表头排序、行展开看 JD/话术/失败诊断，详情一键复制话术与 JD，**按当前筛选导出 CSV**。
- **待人工接管**：按升级类型（面试/薪资/联系方式…）筛选，一键复制消息、单条或全部标记已处理。
- **失败诊断**：最近 10 条投递失败的 `stage/code/detail`，有截图时带「查看截图」链接。
- **人工闸门审计**：最近 20 条审批/验收操作（动作、岗位、来源、话术片段、时间）。
- **系统体检**：顶栏「体检」按钮查看 8 项自检报告（配置/LLM/画像/登录/浏览器/选择器/数据库/护栏）与修复建议。
- **运行日志**：级别筛选（全部/警告与错误/仅错误）、关键词搜索、自动滚动、一键复制。
- **快捷键**：`R` 立即刷新 · `/` 聚焦岗位搜索 · `T` 切换明暗主题 · `Esc` 清空搜索/失焦。

## 测试

```bash
python -m pytest -q        # 114 个用例：黑名单/否定词、意图分类、脱敏、护栏、DB 迁移、审批闸门、面板 API、通知渠道、体检、截图留痕、审计日志
```

## Webhook 通知（可选）

`notify.enabled: true` 后按 `notify_on` 订阅事件推送（验证码、配额用尽、约面、需人工接管、任务异常）。支持飞书 / 钉钉 / 企业微信 / Server酱；**webhook 建议放环境变量 `JOBPILOT_WEBHOOK`**，不要提交进版本库。通知失败只记日志，不影响主流程。

## 配置要点（`config/settings.yaml`）

| 配置段 | 说明 |
|---|---|
| `dry_run` / `debug` | 演习开关 / 调试开关（放宽作息与延迟） |
| `llm.*` | OpenAI 兼容接口（DeepSeek、Qwen、Moonshot、Gemini 等均可） |
| `scan.city_code` | 站点城市码（如 `101210100` 杭州、`101010100` 北京） |
| `scan.city_codes` | 可选的多城市轮换列表（留空只用 `city_code`，数量受 `guardian.max_cities` 限制） |
| `scan.max_pages` | 每个关键词最多翻几页（默认 1；翻页失败会自动停止，不影响原流程） |
| `scan.blacklist_keywords` | 命中即淘汰的公司/JD 关键词（支持否定词，如「非外包」不误杀） |
| `match.pass_score` | 放行分数线（默认 70） |
| `match.greeting_length` | 打招呼语字数区间（默认 60~90） |
| `match.banned_words` | 话术禁用词（AI 模板腔） |
| `match.greeting_variants` | 话术 A/B 变体列表（`name` + `instruction`），每次匹配随机选一套；留空则用默认风格 |
| `guardian.*` | 工作时段、每日配额、每日轮次与轮间冷却、城市上限、验证码当日冻结、强制休眠 |
| `workflow.require_first_apply_review` | 首次真实投递后是否暂停等待人工验收（默认 `true`） |
| `workflow.apply_approval` | 投递前人工审批档位：`off` / `once`（第一条前）/ `every`（每条前），面板审批卡片确认或跳过 |
| `concierge.*` | 自动回复字数、升级人工关键词、越权承诺词、联系方式关键词、回复脱敏词表、标准问答库 `qa_library`、拒绝关键词 `reject_keywords` |
| `followup.*` | 自动跟进：开关、投递后等待天数 `after_days`、最长天数 `max_days`、单次上限、跟进话术模板 |
| `web.*` | 面板监听地址与端口（默认仅本机） |
| `logging.screenshot_dir` / `screenshot_keep_days` | 投递失败现场截图目录（默认 `./logs/screenshots`）与保留天数（默认 7 天，超期自动清理） |

## 数据与隐私

- 所有运行数据在 `data/` 与 `logs/`：SQLite 数据库、Chrome 用户目录（含登录 Cookie）、上传简历、LangGraph checkpoint、日志。**这些均已加入 `.gitignore`，不会进入版本库。**
- 发送给 LLM 的内容仅限简历文本、岗位 JD 与必要的会话文本；请勿在简历中放入敏感信息。

## 已知限制

- 招聘平台页面结构与反爬策略会不定期变化，`config/selectors/platform.yaml` 与 `browser/platform_adapter.py` 中的清洗逻辑需随页面更新维护。
- 翻页已接入（`scan.max_pages`，默认 1），但翻页选择器尚未在登录态下实测；如翻页失败会自动回退为只抓第一页。
- 「发送附件简历」已加入发送后气泡/卡片确认（未确认即降级人工接管），但上传控件与简历卡片选择器尚未在真实会话里全链路实测，首次使用请盯一下。
- 未读角标选择器仅在无未读会话的场景下验证过，首次遇到 HR 主动回复时建议核对面板/日志。
- 测试套件在 `tests/`（114 个 pytest 用例，`python -m pytest -q` 一键运行），覆盖黑名单否定词、意图分类、脱敏、护栏、DB 迁移、面板 API、通知渠道、体检、截图留痕与审计日志；浏览器真实交互（翻页、发附件、未读角标）无法离线验证，首次使用请盯着面板/日志。

## License

MIT
