# FormAgent · 统一网页与共享台账（V2 首版）

> **当前交付边界声明**：本版本已完成 V2 联合终稿首版全部源码落地与**静态语法校验**；服务启动、功能实机运行、单元测试、样表生成、备份恢复、模型调用及真实 Linux 实测均**尚未执行**。

## 1. 核心定位与三入口

FormAgent 提供单一 FastAPI 网页入口，打通「模板配置 → 智能填表 → 旧表续记 → 统一查账与导出」全链路：

1. **模板中心**：上传 `.xlsx` / `.docx`（自动拒绝 `.xls/.doc/.xlsm`）→ 只读网格/占位符与结构预警预览 → 三步中文绑定字段（免写 JSON）→ 试填样例下载 → 保存不可变新版本（`template_versions`）。
2. **智能填表**：按模板动态字段进行自然语言录入与多轮补全 → 相对日期按 `FORMAGENT_TIMEZONE` 换算并提示 → 缺失/模糊日期/单位不明追问 → **手改优先锁保护**（不静默覆盖人工修正）→ 幂等防连点两阶段提交与原格式回填下载。
3. **台账查询与续记**：
   - **旧 Excel 续记**：只读封存原件、工作表登记、识别前导零编码与疑似合计行、基于多重集频次比对重传变动与冲突逐条裁决（保留历史修订前后值）。
   - **统一受限查账**：单据汇总视图（按 `record_id` 去重）与匹配明细视图切换；分单位数量汇总（绝不跨单位相加）；缺单价严格留空不计 0；支持单笔原格式、标准连续台账全量新副本、筛选双 Sheet 报表三种 `.xlsx` 导出。

## 2. 离线默认与可选模型边界

- **默认离线规则模式（`FORMAGENT_LLM_ENABLED=false`）**：零外部网络发送，不依赖任何模型密钥即可完成规则提取、手改编辑、出表与查账。
- **可选 OpenAI 兼容模型**：仅在显式开启且配置完整时启用；仅发送模板字段说明与本次用户输入，**绝不发送台账历史明细**。

## 3. 外置共享虚拟环境与启动说明（Windows / Linux）

严禁在仓库或 worktree 内创建 `.venv`，统一复用外置环境：

### Windows（PowerShell，外置环境 `D:\OcraWorkSpace\venvs\formagent`）

```powershell
# 首次创建外置共享 venv（仅需一次）
py -3.12 -m venv D:\OcraWorkSpace\venvs\formagent
D:\OcraWorkSpace\venvs\formagent\Scripts\pip.exe install -r requirements.txt

# 设置数据目录并启动本机服务（默认绑定 127.0.0.1:8000）
$env:FORMAGENT_DATA_DIR = "D:\OcraWorkSpace\FormAgent-data"
D:\OcraWorkSpace\venvs\formagent\Scripts\python.exe -m uvicorn formagent.web.app:app --host 127.0.0.1 --port 8000
```

### Linux（systemd + `/var/lib/formagent`）

详见 [docs/LINUX_DEPLOY.md](docs/LINUX_DEPLOY.md) 与 [deploy/linux/start.sh](deploy/linux/start.sh)。

## 4. 受控只读集成接口（供 TestAgent / 总控）

- `GET /api/integration/ledgers`：返回启用台账元信息与字段语义（零真实样本）。
- `POST /api/integration/query`：复用统一 `QueryEngine` 只读查账。
- `GET /api/integration/managed-sources`：返回精确到 `(source_key, sheet_name)` 的托管源哈希，供防双算核对。
- `POST /api/integration/drafts`：仅生成待人工确认草稿与网页跳转 URL，不提供直接入账通道。
