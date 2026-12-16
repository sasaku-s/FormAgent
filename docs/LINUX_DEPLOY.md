# FormAgent Linux 单机部署与备份恢复指南

> **状态声明**：本文档随 V2 首版代码交付，当前仅完成静态语法校验，尚未在真实 Linux 主机执行实机部署与运行验证。

## 1. 环境准备（外置虚拟环境）

不要在代码仓库内部创建 `.venv`。建议将共享运行环境放在 `/opt/venvs/formagent`：

```bash
python3.12 -m venv /opt/venvs/formagent
/opt/venvs/formagent/bin/pip install -r /opt/FormAgent/requirements.txt
```

## 2. 创建非 root 运行用户与持久化数据目录

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin formagent
sudo mkdir -p /var/lib/formagent
sudo chown -R formagent:formagent /var/lib/formagent
```

所有持久化资产均保存在 `FORMAGENT_DATA_DIR=/var/lib/formagent`：
- `formagent.db`：SQLite 主台账数据库（WAL 模式）
- `templates/`：原模板只读封存目录
- `imports/`：旧 Excel 原件只读封存目录
- `exports/`：试填、单笔原格式生成、连续台账与筛选双 Sheet 导出目录

## 3. 使用 systemd 启动服务

```bash
chmod +x /opt/FormAgent/deploy/linux/start.sh
sudo cp /opt/FormAgent/deploy/linux/formagent.service /etc/systemd/system/formagent.service
sudo systemctl daemon-reload
sudo systemctl enable --now formagent
sudo systemctl status formagent
```

## 4. 在线热备与恢复验证步骤

```bash
# 在线一致性热备（通过 sqlite3.Connection.backup()，不中断服务）
/opt/venvs/formagent/bin/python /opt/FormAgent/scripts/backup_restore.py backup \
  --data-dir /var/lib/formagent \
  --out /var/backups/formagent_$(date +%F).tar.gz

# 恢复到独立目录并自动核对 SHA-256 清单与 PRAGMA integrity_check
/opt/venvs/formagent/bin/python /opt/FormAgent/scripts/backup_restore.py restore \
  --archive /var/backups/formagent_2026-12-16.tar.gz \
  --target-dir /tmp/formagent_restore_verify
```

## 5. 联网多人访问安全红线

首版默认仅绑定 `127.0.0.1:8000`，面向单机本地使用，**未内置多用户登录鉴权与角色隔离**。
若需开放局域网或公网多人访问，必须前置：
1. Nginx / Caddy HTTPS 反向代理；
2. 身份验证（SSO / Basic Auth / OAuth2 Proxy）与网络访问控制；
3. 按需补充租户/操作员审计隔离。
