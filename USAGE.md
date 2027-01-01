# 使用教程（从零到挂机）

> 面向第一次使用的用户。5 分钟完成配置，先演习、后投递、全程可控。

---

## 一、这是什么

一个**跑在你自己电脑上**的求职助手：自动浏览招聘平台岗位 → 按你的简历打分 → 生成打招呼话术 → 真实投递 → 托管 HR 消息回复。所有数据存在本地 SQLite，浏览器用的是你自己的登录态。

它**不会**绕过平台风控，相反内置了多重护栏：每日投递轮次限制、验证码当日冻结、话术自动脱敏（不会把你的手机号/微信号发给陌生人）、首次投递必须人工验收。

---

## 二、准备工作（一次性）

| 需要 | 说明 |
|---|---|
| Windows 电脑 + Chrome 浏览器 | macOS 也可以，启动方式略不同（见下） |
| Python 3.11+ | [python.org](https://www.python.org/downloads/) 安装时勾选 **Add to PATH** |
| 一个大模型 API Key | 推荐[阿里云百炼](https://bailian.console.aliyun.com/)注册后创建 API Key（默认用 qwen-plus，便宜够用） |

---

## 三、三分钟上手

### 第 1 步：安装依赖

```bash
cd 项目目录
pip install -r requirements.txt
```

### 第 2 步：配置大模型 Key（二选一）

```bash
# 方式 a：环境变量（推荐，Key 不进代码库）
set JOBPILOT_LLM_API_KEY=sk-xxxx        # Windows CMD
$env:JOBPILOT_LLM_API_KEY="sk-xxxx"     # Windows PowerShell
export JOBPILOT_LLM_API_KEY=sk-xxxx     # macOS / Linux

# 方式 b：编辑 config/settings.yaml，填进 llm.api_key
```

### 第 3 步：解析你的简历

```bash
python main.py --init --resume ./我的简历.pdf --role "Python后端"
```

- `--role` 填你的目标职业，用于匹配岗位
- 简历建议用 PDF，解析结果存进本地画像库，之后打分、写话术都基于它

### 第 4 步：首次运行，扫码登录

```bash
python main.py --scan --limit 5
```

- 会自动弹出一个 Chrome 窗口，**用手机扫码登录**招聘平台
- 登录态保存在 `data/chrome_profile`，**之后不用再扫码**
- 首次会抓 5 条岗位入库，先看看抓取是否正常

### 第 5 步：演习（不真实投递）

```bash
python main.py --run --limit 6
```

走完「过滤 → 打分 → 生成话术」全流程，但**不点击发送**。打开面板（见下）看匹配分和话术质量，不满意就调整 `config/settings.yaml` 里的关键词、黑名单和画像。

---

## 四、日常怎么用

### 玩法 A：只点鼠标（推荐新手）

双击项目根目录的 **`start.bat`**——自动启动面板并打开浏览器，关掉窗口即停止。面板里：

- 「操作台」点按钮启动/停止巡航投递、收件箱托管、自动跟进
- 「岗位库」看每条岗位的匹配分、理由、话术，可导出 CSV
- 「待人工接管」HR 的关键消息（约面/谈薪/要联系方式）会出现在这里，你决定怎么回
- 首次真实投递后会出现**验收横幅**，点按钮即可

### 玩法 B：命令行全自动挂机

```bash
# 开启真实投递（编辑 config/settings.yaml：dry_run: false）后：
python main.py --auto --limit 30     # 全自动巡航：抓取→过滤→打分→投递
python main.py --continue            # 验证码/审批挂起后恢复
python main.py --inbox --loop        # 持续托管收件箱（自动回复常规问题）
python main.py --followup            # 给 2 天未回复的 HR 自动跟进
python main.py --status              # 查看轮次、配额、冻结状态
python main.py --doctor              # 环境与配置自检（出问题先跑这个）
```

> 遇到任何异常（登录过期、Key 失效、页面改版、选择器失效）先跑 `python main.py --doctor`，或在面板顶栏点「体检」：8 项检查会直接告诉你哪里不通、怎么修。

建议挂在作息窗口内跑（默认工作时间），Agent 会自己控制节奏，跑完自动休眠。

### 玩法 C：只管消息，投递手动

不开 `--auto`，只跑 `python main.py --inbox`——已投递岗位的 HR 回复由 Agent 分类：常规问题自动回、重要事项升级给你、明确拒绝自动归档。

---

## 五、真实投递前的两道人工闸门

第一道 **投递前审批**（默认关闭，建议新手开启）：
在 `config/settings.yaml` 设置 `workflow.apply_approval: "once"`（第一条）或 `"every"`（每条）。投递前状态机暂停，面板弹出**审批卡片**（公司/岗位/匹配分/话术预览），点「确认投递 / 跳过」放行；命令行等价 `python main.py --continue` / `python main.py --continue --skip`。

第二道 **首次投递验收**（默认开启）：
第一条真实投递成功后状态机自动暂停（`awaiting_review`）。请打开浏览器会话，**亲眼核对话术气泡确实发出去了**，然后：
- 已送达：面板点「确认已送达，继续投递」，或命令行 `python main.py --continue`
- 没发出：面板点「未送达，回滚」，或命令行 `python main.py --continue --reject`

验收通过一次后，后续投递不再暂停。

---

## 六、面板功能速览

打开方式：双击 `start.bat`，或 `python main.py --web`（地址 `http://127.0.0.1:8765`）。

- **今日概览**：KPI、配额进度、七步漏斗、近 7 日趋势、话术 A/B 回复率对比
- **岗位库**：搜索/筛选/排序，行展开看 JD 与话术，一键复制，按筛选导出 CSV
- **待人工接管**：按类型筛选（约面/薪资/联系方式…），一键复制消息、批量已处理
- **投递失败诊断**：卡在哪一步（stage/code）+ 自动截图，点「查看截图」看失败现场
- **人工闸门审计**：谁在什么时候放行/跳过/回滚了哪个岗位、当时话术是什么
- **系统体检**：顶栏「体检」按钮，8 项自检报告 + 修复建议
- **运行日志**：级别筛选、关键词搜索、一键复制
- **快捷键**：`R` 刷新 · `/` 搜索 · `T` 明暗主题 · `Esc` 清空

---

## 七、安全机制（为什么它不会乱来）

| 机制 | 行为 |
|---|---|
| 轮次护栏 | 真实投递默认每天最多 1 轮，轮间隔 4 小时冷却 |
| 验证码冻结 | 一旦命中验证码，当天所有写操作停止，次日自动恢复 |
| 话术脱敏 | 外发消息自动删除含手机号/邮箱/微信号的句子，要联系方式的事升级给你 |
| 防幻觉 | 回复前校验：不编造数字、不做出承诺、字数受限、不合格自动重写 |
| 黑名单 | 公司名/JD 命中黑名单词直接淘汰（支持「非外包」这类否定写法不误杀） |
| 全程本地 | 数据库、简历、登录态都在本机，不上传任何第三方 |

---

## 八、常见问题

**Q：双击 start.bat 一闪而过？**
Python 没装好或没加 PATH。重装 Python 并勾选 Add to PATH，或命令行手动 `python main.py --web`。

**Q：提示需要扫码登录？**
登录态过期（平台一般几天~几周失效）。重新跑一次 `python main.py --scan` 扫码即可，历史数据不受影响。

**Q：LLM 报错 / 超时？**
检查 Key 是否有效、账户是否有余额；`llm.base_url` 用的是阿里云百炼的 OpenAI 兼容接口，其他兼容接口改 base_url 即可。

**Q：匹配分都很低 / 全被过滤？**
检查画像是否准确（重新 `--init`）、`scan.blacklist_keywords` 是否过严、目标职业 `--role` 是否和投递岗位一致。

**Q：验证码冻结了怎么办？**
当天别再跑了，次日自动解冻。频繁触发验证码说明频率过高——保持默认护栏设置即可。确要当天继续，可临时将 `guardian.freeze_after_captcha` 设为 `false`（不推荐）。

**Q：投递失败了？**
`python main.py --status` 看「最近投递失败」的 `stage/code`（卡在哪一步、什么原因），或面板「投递失败诊断」/ 岗位库展开对应岗位看诊断列；失败时已自动截图存到 `logs/screenshots/`，面板里点「查看截图」看现场（默认保留 7 天）。

**Q：出问题不知道哪坏了？**
先跑 `python main.py --doctor` 或面板点「体检」：会逐项检查配置、大模型连通性、画像、登录缓存、Chrome、选择器、数据库与风控护栏，并给出修复建议。

**Q：想彻底重置？**
删除 `data/` 目录即可（会清空岗位库、消息、登录态，谨慎操作）。

---

## 九、常用配置速查

| 配置项 | 默认 | 说明 |
|---|---|---|
| `dry_run` | `true` | **改为 false 才会真实投递**，先演习！ |
| `scan.city_code` / `city_codes` | 杭州 / 空 | 城市码，支持多城市轮换 |
| `scan.blacklist_keywords` | 外包、驻场 | 黑名单词，按需增删 |
| `workflow.apply_approval` | `off` | 投递前审批：`once` / `every` |
| `workflow.require_first_apply_review` | `true` | 首次投递人工验收 |
| `guardian.rounds_per_day` | `1` | 每日投递轮次上限 |
| `guardian.round_cooldown_hours` | `4` | 轮次间隔冷却 |
| `concierge.*` / `followup.*` | — | 收件箱托管与自动跟进细节见 `config/settings.yaml` 注释 |
| `notify.enabled` | `false` | 开启后飞书/钉钉/企业微信收到验证码、约面等推送 |

更多配置见 `config/settings.yaml` 内注释与 `README.md`。
