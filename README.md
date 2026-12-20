<div align="center">

# FormAgent

**一句话填表、一句话查账的本地共享台账与对话工作台**

把「模板配置 → 自然语言填表 → 旧 Excel 续记 → 统一查账与原格式导出」串成一条确定性链路的单机 Web 工具。默认离线运行，不依赖桌面 Office；可选接入 OpenAI 兼容模型，且绝不外发台账历史明细。

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/Web-FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![SQLite](https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Frontend](https://img.shields.io/badge/Frontend-Native%20HTML%20%2F%20CSS%20%2F%20JS-F7DF1E?style=flat-square&logo=javascript&logoColor=black)](#界面设计要点)
[![Offline](https://img.shields.io/badge/Offline-默认零外发-0EA5E9?style=flat-square)](#默认离线与可选模型)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

[界面预览](#界面预览) · [为什么做](#为什么做-formagent) · [核心能力](#核心能力) · [系统架构](#系统架构) · [快速开始](#快速开始) · [验收范围](#验收范围与边界) · [安全边界](#安全与隐私边界) · [仓库结构](#仓库结构)

</div>

> **发布状态**：`main` 已合并 V1 基座与 V2 全部功能，最后功能提交为 `0755a13`（深色模式、全站字号 +2px、Apple 风格台账续记；此前包含 V2 对话工作台、受限自然语言查账、模型配置持久化、软删除与恢复、模板中心改版）。本仓库不含真实业务数据与密钥；README 截图来自独立隔离预览的**虚构示范数据**，详见[验收范围与边界](#验收范围与边界)。

---

## 界面预览

### 台账与续记：浅色 / 深色双主题

<table>
<tr>
<td width="50%"><img src="assets/light_01_ledger_hero_desktop.png" alt="浅色主题台账与续记：大数字概览、金额趋势、分类排行与日期分组清单" width="100%" /></td>
<td width="50%"><img src="assets/dark_01_ledger_hero_desktop.png" alt="深色主题台账与续记：石墨面板与系统蓝高亮" width="100%" /></td>
</tr>
<tr>
<td align="center"><sub>浅色：雾灰底 + 白面板，大数字概览 / 日趋势柱图 / 分类排行 / 日期分组清单</sub></td>
<td align="center"><sub>深色：近黑底 + 石墨面板，同一套语义 Token，首帧不闪白</sub></td>
</tr>
</table>

**筛选联动与口径一致**：点击「差旅费」后再点 `2026-12-16`，顶部大数字、趋势图标题、分类排行范围、明细清单与「导出筛选报表」共用同一口径：

<div align="center">
  <img src="assets/dark_02b_ledger_combo_filter_desktop.png" alt="深色主题组合筛选：差旅费 + 2026-12-16，当前筛选总额 680 元，趋势标题明示仅含差旅费，排行明示仅 2026-12-16 全部分类" width="100%" />
  <br />
  <sub>组合筛选：Hero 显示 680 元 / 1 单 / 1 行明细；趋势标题写明「仅含 费用类别：差旅费」；排行保留当日全部分类可切换；筛选条件胶囊可逐项清除。</sub>
</div>

### 对话工作台：一句话填表，一句话查账

<div align="center">
  <img src="assets/light_04_chat_welcome_desktop.png" alt="对话工作台欢迎页：新建对话、历史对话与四张虚构示例卡片" width="100%" />
  <br />
  <sub>类 ChatGPT 对话工作台：自动识别模板、多轮追问补全、人工确认后才入账；查账只读已确认台账，对话删除绝不删账。</sub>
</div>

### 模板中心：可浏览、可预览、双入口添加

<table>
<tr>
<td width="50%"><img src="assets/light_05_templates_library_desktop.png" alt="模板中心模板库：卡片式缩略图、搜索与格式筛选、预览版式与直接使用" width="100%" /></td>
<td width="50%"><img src="assets/dark_07_tpl_word_modal_desktop.png" alt="深色主题下 Word 模板真实版式预览弹窗：段落顺序、占位符胶囊与表格" width="100%" /></td>
</tr>
<tr>
<td align="center"><sub>模板库：真实缩略图、搜索与 Excel/Word 筛选、版本管理</sub></td>
<td align="center"><sub>点击预览：Word 按正文 XML 真实顺序还原段落与表格；Excel 保留合并单元格与公式</sub></td>
</tr>
</table>

### Excel 续记：三步核对、去重与冲突对照

<table>
<tr>
<td width="50%"><img src="assets/light_03_legacy_drawer_diff_desktop.png" alt="无业务键模板的续记核对页：琥珀警示、无法可靠去重计数卡与中文字段行卡" width="100%" /></td>
<td width="50%"><img src="assets/dark_03b_legacy_bizkey_3state_desktop.png" alt="含业务键模板的续记核对页：新增/重复跳过/冲突待裁决三态与 680 到 750 冲突字段对照" width="100%" /></td>
</tr>
<tr>
<td align="center"><sub>无 <code>business_key</code>：明说「无法可靠去重 / 未启用冲突检测」，不显示误导性的裸 0</sub></td>
<td align="center"><sub>含 <code>business_key</code>：三态计数、逐字段冲突对照与保留原值 / 修订覆写 / 作为新行裁决</sub></td>
</tr>
</table>

### 手机端

<div align="center">
  <img src="assets/dark_mobile_ledger_390.png" alt="390px 手机端深色台账：6 天趋势柱图完整显示，标题精简为台账与续记" width="46%" />
  <br />
  <sub>390px 手机端：6 天以内趋势柱图 Grid 自适应、数字与日期不截断；超过 6 天横向滑动并提示「左右滑动查看更多」。标题精简为「台账与续记」。</sub>
</div>

---

## 为什么做 FormAgent

工程与费用台账的真实工作流往往不是「在网页里填一张表」，而是同时存在三件互相拉扯的事：**旧 Excel 要继续用、新数据要能一句话录入、月底要能查得清并导出能签字的表**。常见做法各自有硬伤：

1. **旧 Excel 续记靠手工复制粘贴**：重传时容易重复入账、漏掉同值合法多行，合计行、前导零编码、缺价行一混就出错，改值冲突也说不清改了什么。
2. **自然语言填表交给大模型不可靠**：日期臆造、金额算错、覆盖人工修正、连点重复提交；把台账历史喂给外部模型又带来数据外泄风险。
3. **查账口径不统一**：筛选「差旅费」后汇总显示 1,220，图表却还是全量 3,015；混合单把其他费用串进来；缺价被当成 0；吨与方直接相加；筛选、明细与导出各算各的。
4. **单机工具被做成重型系统**：依赖桌面 Office、需要前端构建链、要联网拉 CDN，拷到另一台电脑就跑不起来。

**FormAgent** 的答案是：把「确定性」放在中心，把「智能」放在可选层。

- **模板驱动 + 离线规则提取**：默认零外部网络、零 API Key 即可完成填单、续记、查账与出表；模板字段用中文绑定，不写 JSON、不依赖硬编码模板。
- **统一 QuerySpec 查询引擎**：网页筛选、筛选双 Sheet 导出与受控集成查询 100% 共用同一只读引擎，SQL 经过参数化编译与 `sqlglot` 只读 AST 五道防线。
- **人工确认与可追溯**：两阶段提交 + 幂等键 + 手改锁；续记只读封存原件、冲突逐字段裁决、修订留痕；软删除可恢复；热备脚本校验 SHA-256 与 SQLite 完整性。
- **原生前端、零构建、零 CDN**：三份静态文件（`index.html` / `styles.css` / `app.js`）承载对话、台账、模板中心与全部弹层，支持浅色 / 深色 / 跟随系统。

---

## 核心能力

### 1. 对话工作台与动态选模板

- **统一入口**：新建对话、历史对话、消息流、草稿卡片、底部输入框；Enter 发送、Shift+Enter 换行；插问查账不会覆盖当前未确认草稿。
- **意图分类**：区分 `query`（查账）、`entry`（填单/补全草稿）、`switch_template`、`cancel_draft` 与 `clarify`；即使存在未确认草稿，明显查询句也不会被误当成草稿补充。
- **动态选模板**：从 `IntegrationService.list_ledgers()` 读取全部启用模板的名称、别名与字段语义，新建自定义模板立即纳入自动路由；同类多模板冲突、低置信度或无匹配时保守澄清，绝不盲猜建草稿。
- **多轮补全与手改锁**：缺失必填项追问；相对日期按 `FORMAGENT_TIMEZONE` 换算；`manually_edited` 字段不被后续提取静默覆盖；混合单位危险公式实时预警。
- **两阶段入账与幂等**：草稿先试算、人工确认后才写入正式台账；每份草稿独立幂等键，入账后历史草稿卡片锁定为 `locked=True`，刷新或旧卡重点击不会重复生成单据。
- **受限自然语言查账**：人员筛选严格作用于表头人员字段，费用类别严格作用于明细类别字段（混合单只统计命中明细行，不把办公费混入差旅费）；本地确定性渲染查账结果，不把历史查询结果或明细发给模型；聊天中请求删除台账会被拦截并引导至人工确认入口。

### 2. 模板中心：模板库、真实版式预览与双入口安全添加

- **模板库首页**：卡片式展示已有模板、真实缩略图（Excel 合并网格 / Word 段落表格骨架）、搜索、Excel/Word 格式筛选与版本管理；字段绑定、试填与版本管理保留为次级操作。
- **真实版式预览**：
  - Excel：只读读取工作表前 40 行 × 20 列，保留合并单元格 `rowspan / colspan`、边框、粗体、底色、对齐与公式标识，并标注已绑定的表头/明细列；
  - Word：严格按 `doc.element.body` XML 真实顺序遍历段落与表格，保留标题、正文、`{{占位符}}` 胶囊、表格横向合并与交错顺序；
  - 历史模板原件缺失或损坏时回退为结构兜底预览，不抛 500；预览弹窗支持「使用此模板填表」一键带模板切入对话。
- **双入口添加**：
  - 网页上传 `.xlsx` / `.docx`（自动拒绝 `.xls` / `.doc` / `.xlsm`）；
  - 专用收件目录 `<data_dir>/template_inbox/`（可用 `FORMAGENT_TEMPLATE_INBOX_DIR` 独立覆盖，与只读封存目录 `templates/` 严格分离），支持复制目录路径、刷新选取、粘贴目录内文件路径；
  - 两种入口共用同一预览确认、重名/同内容提醒与人工保存流程，**不自动入库、不覆盖原件**。
- **安全护栏**：收件目录拒绝 `..` 越界、目录外绝对路径、UNC 网络路径、`\\?\` / `\\.\` 设备路径、`file://` 协议、NTFS 备用数据流（ADS）、符号链接 / NTFS Junction / 重解析点；拒绝跟随链接遍历，20 MB 与 200 项上限；扫描损坏文件不残留只读孤儿；升级路径拦截跨格式（`.docx` ↔ `.xlsx`）与跨模板重名撞车；复用 `/openapi.json` 能力探测，旧后端自动降级隐藏不可用入口。

### 3. 台账与续记：Apple 风格交互与口径联动

- **信息结构**：大数字概览 + 时间分段控件（全部 / 本月 / 近30天 / 上月 / 自定义）+ 右侧「续记 Excel」主操作；下方单块宽面板依次承载趋势柱图、分类排行条，以及「日期清单 / 明细表 / 回收站」与筛选导出。
- **三层 QuerySpec，口径写在标题里**：

  | 查询口径 | 包含 | 不包含 | 驱动 |
  | :--- | :--- | :--- | :--- |
  | `buildTrendQuerySpec()` | 时间范围 + 高级筛选 + **已选分类** | 图表选中日期 | 趋势柱图（选类别后只看该类别的日/月分布） |
  | `buildRankingQuerySpec()` | 时间范围 + 高级筛选 + **已选日期** | 已选分类 | 分类排行（保留同日期其他类别，便于横向切换） |
  | `buildCurrentQuerySpec()` | 时间范围 + 高级筛选 + **已选日期 + 已选分类** | — | Hero 摘要、日期分组清单、明细表、`POST /api/exports/filtered` |

  实测链路：全量 `3,015 元 / 6 单 / 8 行 / 1 行缺价` → 点「差旅费」`1,220 元 / 2 单 / 2 行`（趋势 680 + 540 = 1,220，无其他类别缺价点）→ 再点 `2026-12-16` `680 元 / 1 单 / 1 行`（同口径导出 `.xlsx` 回读含 680）→ 清除筛选恢复 `3,015 元`。
- **缺价绝不计 0**：Hero 标题改「已知金额汇总（不含缺价行）」并给琥珀提示；趋势柱在数值右侧内联小黄点而非遮住数字；日期分组与明细行标「缺价未计零 / 含缺价」；无金额模板自动切换为「共 N 单」与「单量趋势」；空数据态显示「暂无记录」，零 NaN、零虚构 `0 元`。缺价按 `matched_items` 精确累计，混合单按类别筛选时不会把同单其他类别的缺价点串进来。
- **无金额模板、单笔、空态与演示数据**均独立验证；亮/暗主题与 390 / 375 窄屏无横向溢出。

### 4. Excel 续记：三步、去重与冲突都不糊弄

- **三步抽屉**：`1 选择旧表 → 2 差异核对 → 3 确认入账`。步骤 1 选定模板、来源标识、工作表并上传 `.xlsx`，后端先只读封存原件再返回预览；步骤 2 展示能力提示、三张计数卡、状态胶囊与逐行中文业务内容卡片；步骤 3 显式确认才调用 `/api/legacy/commit`。**关闭或收起抽屉绝不触发 commit**（取消零写入）。
- **有没有 `business_key`，能力完全不同**：
  - 无业务键：琥珀警示条明确「无法按业务单号可靠去重或识别字段变更冲突；仅同工作表完全一致的历史行跳过，且不与对话录入自动判重」，计数卡显示 `N 待人工确认导入 / 无法可靠去重 / 未启用冲突检测`，不显示误导性的裸 `0`；
  - 有业务键：按业务编码与整行内容指纹比对，展示 `新增行 / 重复跳过 / 冲突待裁决` 三态计数，支持状态胶囊筛选；
  - 冲突行逐字段对照「系统原值 / 本次新值」，可选保留原值、修订覆写（写入 `record_revisions`）或作为新行；重传同文件按 SHA-256 识别重复批次，重传变动文件用多重集频次比对，保留同值合法多行。
- **续记后实时同步**：入账后台账金额、趋势图、分组清单即时刷新，并保留原始旧表只读封存与导入批次追溯。

### 5. 模型配置持久化（可选）

- 默认离线规则模式（`FORMAGENT_LLM_ENABLED=false`），无需任何密钥；开启后仍只发送模板脱敏元信息、当前输入与草稿最小必要字段，**绝不发送台账历史明细、查询结果或密钥**。
- 网页左下角「模型配置」支持填写 Base URL、模型名称、API Key，提供「测试连接」「记住配置并应用」「仅本次使用」「清除保存配置」；也支持通过环境变量临时配置。
- **Windows 凭据管理器持久化**：非敏感字段（开关、Base URL、Model、端点指纹、凭据目标名、更新时间）白名单写入 `<data_dir>/llm_profile.json`，严禁任何密钥落盘；API Key 与规范化服务端点封装为结构化信封，经 `advapi32.dll` 写入 Windows 凭据管理器，采用「目标名端点哈希 + 密文信封端点」双层绑定与写时复制随机 slot，跨进程重启自动恢复；非 Windows 平台明确返回不支持，**绝不降级写明文**。
- `FORMAGENT_FORCE_OFFLINE=true`（或启动脚本 `-ForceOffline`）可强制离线，忽略已保存模型配置并拒绝发起任何外部模型请求。

### 6. 软删除与恢复、导出与备份

- **可恢复软删除**：台账记录与对话徽标联动；删除必须人工确认，支持回收站恢复；自动删除防护；旧后端通过 `/openapi.json` 能力探测隐藏不可用删除 UI。
- **三种导出**：
  1. 单笔记录按原模板格式回填下载（Excel 命中合并锚点、保护公式格；Word 支持跨 Run `{{placeholder}}` 替换与表格样例行扩展；超行容量拒绝生成并保留草稿）；
  2. 标准连续台账全量新副本 `.xlsx`（保留来源追溯列与前导零编码）；
  3. 筛选结果双 Sheet 报表 `.xlsx`：Sheet 1「单据汇总」按 `record_id` 去重并分列「整单参考金额 / 本次筛选小计」，Sheet 2「匹配明细」按单位分组汇总数量，缺价单元格留空并标注未计入行数；与网页筛选共用同一 QuerySpec。
  - 所有导出先写同目录 `.tmp` 再原子替换，绝不修改封存的模板或旧表原件。
- **在线热备与恢复抽检**：`scripts/backup_restore.py` 使用 `sqlite3.Connection.backup()` 做一致性快照，打包 `templates/`、`imports/`、`exports/` 与 SHA-256 清单；恢复时逐文件核对指纹并执行 `PRAGMA integrity_check` 与只读抽检；备份明确排除 `llm_profile.json` 与任何密钥/凭据文件。
- **受控只读集成接口**：`GET /api/integration/ledgers`、`POST /api/integration/query`、`GET /api/integration/managed-sources`、`POST /api/integration/drafts`（仅生成待人工确认草稿与网页跳转 URL，不提供直接入账通道），供 TestAgent 等总控按托管源哈希防双算。

---

## 界面设计要点

- **主题系统与防闪白**：`<head>` 中在样式表之前同步内联一段脚本，读取 `localStorage["formagent_theme"]`（仅接受 `light / dark / system`）并结合 `prefers-color-scheme`，在样式表解析前即写入 `html[data-theme]`、`color-scheme` 与背景色（深色 `#0b0b0d` / 浅色 `#f2f2f7`），首帧不闪白；运行期提供浅色 / 深色 / 跟随系统三态控件与左右方向键，仅在「跟随系统」时响应系统主题变化。
- **语义 Token**：`styles.css` 以浅色默认、`[data-theme="dark"]` 覆盖的语义变量（`--bg`、`--card`、`--text`、`--border`、`--primary`、`--teal`、`--paper-*` 等）驱动全部组件；`localStorage` 只存非敏感键 `formagent_theme`。
- **全站字号 +2px**：界面字号逐选择器精确 +2px（侧栏小节标题 11→13、字段标签 12→14、导航与主按钮 13→15、输入框 14→16、顶栏标题 15→17、品牌名与抽屉标题 16→18），`body` 保持 16px 避免整体二次放大；模板缩略图、Excel / Word 文档纸面保持原始比例与白纸黑字，不被界面字号撑破；金额、日期、笔数统一 `tabular-nums` 右对齐。
- **手机适配**：`<=6` 天趋势柱图使用 Grid 自适应全量并排（390px 实测 `chartSw=328 == chartCw=328`，末柱数字与日期零截断）；`>6` 天切换为横向滚动并显示「共 N 项 · 左右滑动查看更多 →」；Y 轴 0 / 50% / 100% 三档刻度完整可见；窄屏标题精简为「台账与续记」。
- **零构建与克制交互**：原生 HTML/CSS/JS，无外部 CDN、无外部脚本、无 `alert/confirm/prompt`、无 `target="_blank"`、无 `sessionStorage` / `indexedDB`；所有用户文本经安全转义后渲染。

---

## 系统架构

```mermaid
flowchart LR
    U["浏览器 · 原生 HTML/CSS/JS 单页"] --> W["FastAPI 路由 formagent/web/app.py（40 路由）"]
    W --> C["对话编排 chat/service.py"]
    C --> R["意图分类与动态选表 chat/router.py"]
    C --> N["受限自然语言查账 chat/nl_query.py"]
    C --> E["填单提取 extraction/（离线规则 / 可选 OpenAI 兼容模型）"]
    W --> Q["统一查询引擎 query/engine.py"]
    N --> Q
    Q --> G["只读 SQL 审计 query/sql_guard.py（sqlglot AST 5 道防线）"]
    Q --> DB["SQLite WAL · 11 张表 db/repository.py"]
    W --> T["模板中心 templates/（scanner · preview · inbox · renderer · exporter）"]
    W --> L["旧表续记 legacy/importer.py"]
    L --> DB
    T --> FS["数据目录 templates/ · template_inbox/ · imports/ · exports/"]
    W --> CS["模型配置持久化 config_store.py（llm_profile.json + Windows 凭据管理器）"]
    W --> I["受控只读集成 integration/service.py（供 TestAgent / 总控）"]
```

**请求主链路**

1. 浏览器加载单页应用 → `GET /api/status` 获取运行模式（离线 / 兼容模型 / 强制离线）与数据目录。
2. 对话消息进入 `chat/service.py` → `router.py` 判定意图与候选模板 → 填单走 `extraction/`（默认离线规则，可选模型仅作辅助）生成/更新草稿 → 人工确认后经 `POST /api/chat/sessions/{id}/draft/commit` 幂等入账。
3. 查账请求经 `nl_query.py` 解析为结构化 `QuerySpec` → `QueryEngine` 编译参数化 SQL → `sql_guard` 五道只读审计 → 只读连接执行 → 严格按单位/去重/缺价规则聚合。
4. 模板上传/收件目录扫描经 `templates/scanner.py` 只读封存到 `templates/` 并生成字段绑定候选；`preview.py` 只读生成真实版式预览；导出由 `renderer.py`（原格式回填）与 `exporter.py`（连续台账 / 筛选双 Sheet）完成。

**数据目录布局**

```text
<FORMAGENT_DATA_DIR>/
├── formagent.db              SQLite 主库（WAL）
├── templates/                原模板只读封存（按 SHA-256 归档）
├── template_inbox/           专用模板待导入收件目录（可独立覆盖）
├── imports/                  旧 Excel 原件只读封存
├── exports/
│   ├── generated/            单笔原格式回填
│   ├── previews/             试填预览
│   ├── continuous/           连续台账全量导出
│   └── filtered/             筛选双 Sheet 报表
└── llm_profile.json          可选模型非敏感配置（绝不含密钥）
```

**数据库 11 张表**：`templates`、`template_versions`、`managed_sources`、`import_batches`、`form_records`、`form_line_items`、`record_field_values`、`record_revisions`、`audit_logs`、`chat_sessions`、`chat_messages`。

**HTTP 路由 40 个**（含首页），按域分组：状态与模型配置（`/api/status`、`/api/llm-config*`）、模板中心（`/api/templates*`）、填单与台账（`/api/entry/*`、`/api/records/*`、`/api/records-deleted`）、查询与导出（`/api/query`、`/api/exports/*`）、旧表续记（`/api/legacy/*`）、受控集成（`/api/integration/*`）、对话工作台（`/api/chat/sessions*`）。

---

## 快速开始

### 环境要求

- Python 3.12（代码使用 3.10+ 类型语法；验收环境为 Python 3.12.10）
- 无需安装桌面 Office：Excel / Word 解析与回填由 `openpyxl`、`python-docx` 完成
- 无需 Node.js 构建：前端为仓库内原生静态文件

### Windows（通用手动启动）

```powershell
# 1. 创建虚拟环境（建议放在仓库外或使用 .venv，已被 .gitignore 忽略）
py -3.12 -m venv .venv

# 2. 安装依赖
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 3. 可选：复制配置模板并修改数据目录
Copy-Item .env.example .env

# 4. 启动本机服务（默认仅监听回环地址）
$env:FORMAGENT_DATA_DIR = "D:\FormAgentData"
.\.venv\Scripts\python.exe -m uvicorn formagent.web.app:app --host 127.0.0.1 --port 8000
```

打开 <http://127.0.0.1:8000/>。

> 仓库同时提供 Windows 快捷脚本 `start_web.ps1` 与 `打开FormAgentV2工作台.bat`（默认端口 `8021`）。它们内含作者本机的外置虚拟环境路径与默认数据目录，克隆到其他机器后请先按本机环境调整 `$PythonExe`、`$DefaultData` 等变量，或直接使用上面的通用 `uvicorn` 命令。

### Linux

```bash
python3.12 -m venv /opt/venvs/formagent
/opt/venvs/formagent/bin/pip install -r requirements.txt

export FORMAGENT_DATA_DIR=/var/lib/formagent
./deploy/linux/start.sh
```

systemd 单元与部署、备份恢复步骤见 [docs/LINUX_DEPLOY.md](docs/LINUX_DEPLOY.md) 与 [deploy/linux/formagent.service](deploy/linux/formagent.service)。Linux 部署脚本与文档已随仓库交付，但尚未在真实 Linux 主机执行实机部署验证（见[验收范围与边界](#验收范围与边界)）。

### 首次使用

1. 打开左侧「模板中心」→ 点击「添加模板」：上传 `.xlsx` / `.docx`，或把文件放入数据目录的 `template_inbox/` 后在页面刷新选取；预览版式 → 确认字段绑定（中文步骤，免写 JSON）→ 保存模板版本。
2. 返回「对话工作台」：直接用一句话描述业务（或点击示例卡片），系统自动选模板、追问缺失字段，生成待确认草稿；核对后点击确认入账。
3. 在「台账与续记」查看大数字概览、趋势与分类排行，点击图表或分类联动筛选；点击右上角「续记 Excel」按三步核对旧表差异后确认导入。
4. 想先体验？用脚本生成 4 份虚构验收样表（材料进场单 Excel/Word、费用报销申请单、含 100 条历史数据与缺价行的旧台账）：

```powershell
.\.venv\Scripts\python.exe scripts\build_sample_templates.py --out-dir .\sample_templates
```

### 默认离线与可选模型

默认以离线规则模式运行，不发起任何外部网络请求。需要接入 OpenAI 兼容模型时，有两种方式：

- **网页配置（推荐）**：左下角「模型配置」→ 填写 Base URL、模型名称、API Key → 「测试连接」→「记住配置并应用」。Windows 下 API Key 加密保存到当前用户凭据管理器，非敏感配置写入 `<data_dir>/llm_profile.json`；重启服务或电脑后自动恢复。非 Windows 平台不支持凭据持久化，仅可使用环境变量或「仅本次使用」。
- **环境变量**：在 `.env` 或启动前设置 `FORMAGENT_LLM_ENABLED=true`、`FORMAGENT_LLM_BASE_URL`、`FORMAGENT_LLM_MODEL`、`FORMAGENT_LLM_API_KEY`。

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FORMAGENT_DATA_DIR` | `./data` | 持久化数据根目录（数据库、模板封存、导入原件、导出文件） |
| `FORMAGENT_TIMEZONE` | `Asia/Shanghai` | 项目时区，用于「今天 / 昨天」等相对日期换算 |
| `FORMAGENT_HOST` / `FORMAGENT_PORT` | `127.0.0.1` / `8000` | 监听地址与端口（默认仅本机回环） |
| `FORMAGENT_LLM_ENABLED` | `false` | 是否显式启用可选外部模型 |
| `FORMAGENT_LLM_BASE_URL` / `FORMAGENT_LLM_MODEL` / `FORMAGENT_LLM_API_KEY` | 空 | OpenAI 兼容接口配置（API Key 仅内存持有，不落日志） |
| `FORMAGENT_LLM_TIMEOUT` | `20.0` | 外部模型请求超时秒数 |
| `FORMAGENT_TEMPLATE_INBOX_DIR` | `<data_dir>/template_inbox` | 专用模板收件目录独立覆盖 |
| `FORMAGENT_FORCE_OFFLINE` | 未设置 | 设为 `1/true/yes/on` 时强制离线，忽略已保存模型配置 |
| `FORMAGENT_CREDENTIAL_NAMESPACE` | `FormAgent` | Windows 凭据管理器目标命名空间 |
| `FORMAGENT_VENV` | `/opt/venvs/formagent` | Linux `deploy/linux/start.sh` 使用的外置虚拟环境路径 |

---

## 验收范围与边界

所有验收均在**独立隔离环境 + 虚构示范数据**下完成，未使用真实业务数据、未调用真实付费外部模型；界面截图与测试证据留存于独立验收工作区，**本仓库不附带自动化测试套件**。以下为 `main` 当前功能提交所依据的验收结果：

| 验收组 | 覆盖范围 | 关键结果 |
| :--- | :--- | :--- |
| **V1 两阶段实机验收与前端改版** | 模板扫描 / 绑定 / 试填、填单两阶段提交与原格式回填、旧表续记、受限查询与导出、备份恢复 | 两阶段实机验收通过（18 组隔离、0 阻断；9 份 WPS 重算 / 导出 PDF 均为 1 页）；前端改版验收通过 |
| **V2 对话工作台与受限查账（V2–V7）** | 自动选模板与澄清、多轮填单、混合单查账、Mock LLM、旧库兼容、真实 Chrome 双端 | 示例四原句得 `1000.0 元`；韩总 5000 全链路；混合单只答 `5,000 元`；Mock LLM `canary_hits=0`；旧库 9→11 表兼容、5 笔历史零丢失且 SHA-256 一致；双端零溢出 / 零报错；原地编辑保焦点 |
| **模型配置持久化（`5e83e3c`）** | Windows 凭据管理器保存密钥、跨进程重启自动恢复、清除配置与离线降级、密钥防泄露与端点绑定 | 全部通过；更新前数据备份与完整性校验保留 |
| **模板中心改版（`d26df36` → `c0badde`，T1–T5）** | 模板库与真实版式预览、双入口添加、收件目录安全护栏、旧后端降级、亮暗双端截图 | 15 项路径 / 格式负例全部 HTTP 400（含真实 NTFS Junction 拒读）、缺 CSRF / 跨站 Origin 403；跨格式升级与升级重名撞车拒 400；旧后端 `5e83e3c` 降级提示正常；7 张截图逐图审看；`console_errors=[]`、`page_errors=[]`、`dialogs=[]` |
| **界面改版（`0755a13`，U1–U5 + V-R1/R2/R3）** | 深浅主题与防闪白、全站字号 +2px、台账联动口径、续记三态 / 冲突 / 取消零写入、手机 390 / 375 | 深色首帧 `rgb(11,11,13)`、浅色 `#f2f2f7`；9 个选择器逐项 +2px、`body` 0；`3,015 → 1,220 → 680` 四处一致且导出回读 680；无业务键警示与中文字段行卡；有业务键三态 `1/1/1`、冲突 `680→750`、取消零写入、覆写 `added=1, revisions=1`；390px 6 天 `328==328` 零截断、11 项 `656>328` 横滑提示；22 张截图逐图审看 |

**明确未验证 / 边界**

- 未调用真实付费外部大模型（仅验证离线规则、Mock LLM 与模型配置持久化链路）。
- 未在真实 Linux 主机执行 systemd 部署与运维级恢复演练；`deploy/linux/` 与 `docs/LINUX_DEPLOY.md` 仅完成静态检查。
- 未使用真实现场脱敏模板或真实业务数据；所有验收基于虚构样表与虚构模板。
- 未在真实桌面操作系统中人工切换深浅外观（使用 CDP `Emulation.setEmulatedMedia` 验证系统主题实时跟随）；未验证真实桌面剪贴板权限弹窗交互（提供 textarea 降级路径）与真实 >20 MB 超大上传（按 64 KB 流式截断保护）。
- 含 `business_key` 的三态续记与冲突覆写已在独立临时库用虚构模板验证；随仓库生成的示范模板默认不含业务编码列。
- 当前定位单机回环使用，无登录鉴权、无多用户权限体系，不适合直接暴露到局域网或公网。

---

## 安全与隐私边界

- **默认只监听 `127.0.0.1`**：单机工具，无内置登录鉴权；如需多人访问应自行前置鉴权与 TLS 反向代理。
- **只读 SQL 纵深防御**：不接受任何自由 SQL；`QuerySpec` 经模板白名单字段与参数化编译后，由 `sql_guard.py` 用 `sqlglot` 做五道静态 AST 审计（单语句、根节点白名单、禁止写/DDL 节点、禁止系统表、禁止危险函数），再走只读连接执行。
- **模板与原件不可变**：上传模板经 SHA-256 只读封存到 `templates/`；旧 Excel 原件只读封存到 `imports/`；回填与导出始终基于原件生成新副本，原子落盘，绝不修改原件；上传仅允许 `.xlsx` / `.docx`。
- **收件目录防越界**：`template_inbox/` 校验拒绝路径穿越、UNC、设备路径、协议前缀、NTFS ADS、符号链接 / Junction 重解析点，限制 20 MB / 200 项，扫描不修改、不移动原件。
- **最小化外发**：离线模式下零外部网络请求；启用可选模型后仅发送脱敏模板元信息、当前用户输入与草稿最小必要字段，绝不发送台账历史明细、查询结果或密钥。
- **密钥不落盘明文**：Windows 下 API Key 经 Windows 凭据管理器加密保存并做端点双层绑定；`llm_profile.json` 仅存白名单非敏感字段；日志与异常文本对密钥脱敏；备份归档明确排除 `llm_profile.json`；非 Windows 平台不降级明文存储。
- **对话不删账**：聊天中请求删除已入账台账会被拦截并引导到人工确认入口；删除对话绝不删除台账；台账删除为可恢复软删除并需显式确认；草稿入账使用幂等键与锁定卡片防重复提交。
- **前端安全约束**：无外部 CDN / 外部脚本，无 `alert/confirm/prompt` 与 `target="_blank"`，浏览器存储仅 `localStorage["formagent_theme"]`，用户输入统一转义后渲染。

---

## 仓库结构

```text
FormAgent/
├── formagent/
│   ├── web/                    FastAPI 路由（app.py）与原生前端三文件（index.html / styles.css / app.js）
│   ├── chat/                   对话编排、意图分类与动态选表、受限自然语言查账
│   ├── extraction/             离线确定性规则提取、可选 OpenAI 兼容模型提取、共享 HTTP 连接池
│   ├── query/                  QuerySpec 编译与计量聚合、sqlglot 只读 SQL 审计
│   ├── templates/              扫描封存、真实版式预览、收件目录护栏、原格式回填、Excel 导出
│   ├── legacy/                 旧 Excel 续记与重传冲突比对
│   ├── db/                     SQLite 连接、仓储与 11 表 schema
│   ├── integration/            供 TestAgent / 总控的受控只读集成门面
│   ├── config.py               环境变量与目录配置
│   ├── config_store.py         模型配置持久化与 Windows 凭据管理器封装
│   └── schemas.py              Pydantic 数据契约
├── deploy/linux/               systemd 服务单元与启动脚本
├── docs/LINUX_DEPLOY.md        Linux 部署与备份恢复指南
├── scripts/
│   ├── backup_restore.py       在线一致性热备与恢复抽检
│   └── build_sample_templates.py  虚构验收样表生成
├── assets/                     README 界面截图（独立隔离预览的虚构示范数据）
├── start_web.ps1               Windows 启停 / 状态脚本（默认 8021，含本机路径需按需调整）
├── 打开FormAgentV2工作台.bat    Windows 双击启动入口
├── .env.example / requirements.txt / .gitignore / LICENSE / README.md
```

**相关文档**

- [Linux 单机部署与备份恢复指南](docs/LINUX_DEPLOY.md)
- [环境变量模板](.env.example)
- [在线热备与恢复抽检脚本](scripts/backup_restore.py)
- [虚构验收样表生成脚本](scripts/build_sample_templates.py)

---

## 许可

本项目采用 [MIT License](LICENSE) 开源，Copyright (c) 2026 sasaku-s。
