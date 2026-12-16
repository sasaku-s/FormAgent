"""
FormAgent 数据目录一致性在线热备与恢复抽检脚本。

模块定位：
    1. backup：使用 sqlite3.Connection.backup() 在不锁死服务的情况下完成 SQLite
       一致性在线快照，并一并打包 templates/、imports/、exports/ 目录与 SHA-256 清单；
    2. restore：将备份归档恢复到指定目标目录，逐文件核对清单 SHA-256 指纹，
       并执行 PRAGMA integrity_check 与只读记录抽检，验证历史单据与文件可追溯。

核心边界：
    - 严禁直接 cp/copy 正在写入 WAL 模式的 SQLite 文件，必须走 sqlite3.Connection.backup()。
    - 本脚本仅交付代码，按需在运维/验收时显式运行。

外部依赖：
    - argparse / hashlib / json / shutil / sqlite3 / tarfile / tempfile / datetime / pathlib
"""

# ==================== 【块 1】标准库导入 ====================
from __future__ import annotations

import argparse  # 命令行子命令解析
import hashlib  # 计算备份文件 SHA-256 清单
import json  # 读写 manifest.json 校验清单
import shutil  # 拷贝模板/导入/导出目录
import sqlite3  # SQLite 在线一致性热备 API
import tarfile  # 打包与解压归档文件
import tempfile  # 临时组装备份目录
from datetime import datetime, timezone  # 生成备份时间戳
from pathlib import Path  # 路径处理


# ==================== 【块 2】文件指纹计算辅助 ====================
def _sha256_file(path: Path) -> str:
    """
    计算单个文件的 SHA-256 十六进制摘要。

    参数：
        path: 目标文件路径。

    返回值：
        64 位 SHA-256 十六进制字符串。
    """
    # 调用 hashlib.sha256() 并赋值给 h
    h = hashlib.sha256()
    with path.open("rb") as f:
        # 遍历 iter() 中的每一项
        for chunk in iter(lambda: f.read(65536), b""):
            # 调用 h.update
            h.update(chunk)
    # 返回 h.hexdigest() 处理结果
    return h.hexdigest()


# ==================== 【块 3】在线一致性热备实现 ====================
def run_backup(data_dir: Path, out_archive: Path) -> Path:
    """
    对 FormAgent 数据目录执行在线一致性热备并打包为 .tar.gz 归档。

    参数：
        data_dir: 源 FORMAGENT_DATA_DIR 目录。
        out_archive: 输出归档文件路径（.tar.gz）。

    返回值：
        生成的归档文件绝对路径。
    """
    # 调用 data_dir.resolve() 并赋值给 data_dir
    data_dir = data_dir.resolve()
    db_src = data_dir / "formagent.db"
    # 判断条件 UnaryOp 是否成立
    if not db_src.exists():
        raise FileNotFoundError(f"未找到数据库文件：{db_src}")

    # 调用 out_archive.resolve() 并赋值给 out_archive
    out_archive = out_archive.resolve()
    # 确保目标目录存在
    out_archive.parent.mkdir(parents=True, exist_ok=True)

    # 进入上下文管理器并自动管理资源生命周期
    with tempfile.TemporaryDirectory() as tmp_str:
        stage_dir = Path(tmp_str) / "formagent_backup"
        # 确保目标目录存在
        stage_dir.mkdir(parents=True, exist_ok=True)

        # 1. 使用 SQLite 官方在线 backup API 做一致性快照，避免 WAL 撕裂
        db_dst = stage_dir / "formagent.db"
        src_conn = sqlite3.connect(f"{db_src.as_uri()}?mode=ro", uri=True, timeout=30.0)
        # 调用 sqlite3.connect() 并赋值给 dst_conn
        dst_conn = sqlite3.connect(str(db_dst))
        # 捕获并处理执行过程中的异常
        try:
            # 调用 src_conn.backup
            src_conn.backup(dst_conn)
        finally:
            # 关闭资源连接（dst_conn.close）
            dst_conn.close()
            # 关闭资源连接（src_conn.close）
            src_conn.close()

        # 2. 拷贝封存模板、导入原件与导出目录
        for sub_name in ("templates", "imports", "exports"):
            # 设置 src_sub 的值
            src_sub = data_dir / sub_name
            # 判断条件 src_sub.exists() 是否成立
            if src_sub.exists():
                # 调用 shutil.copytree
                shutil.copytree(src_sub, stage_dir / sub_name, dirs_exist_ok=True)

        # 3. 生成全量文件 SHA-256 校验清单
        manifest_files: dict[str, str] = {}
        for p in sorted(stage_dir.rglob("*")):
            # 判断条件 p.is_file() 是否成立
            if p.is_file():
                # 调用 p.relative_to().as_posix() 并赋值给 rel
                rel = p.relative_to(stage_dir).as_posix()
                # 调用 _sha256_file() 并赋值给 manifest_files[...]
                manifest_files[rel] = _sha256_file(p)

        # 设置 manifest 的值
        manifest = {
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "file_count": len(manifest_files),
            "files": manifest_files,
        }
        (stage_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 4. 打包为压缩归档
        with tarfile.open(out_archive, "w:gz") as tar:
            tar.add(stage_dir, arcname=".")

    # 返回 out_archive 处理结果
    return out_archive


# ==================== 【块 4】独立恢复与完整性抽检实现 ====================
def run_restore(archive_path: Path, target_data_dir: Path) -> dict[str, object]:
    """
    将备份归档安全恢复至目标目录，并核对清单指纹与 SQLite 完整性。

    参数：
        archive_path: 备份 .tar.gz 文件路径。
        target_data_dir: 恢复目标数据目录（建议为空目录）。

    返回值：
        包含校验文件数、数据库完整性结果与已确认记录数的报告字典。
    """
    # 调用 archive_path.resolve() 并赋值给 archive_path
    archive_path = archive_path.resolve()
    # 调用 target_data_dir.resolve() 并赋值给 target_data_dir
    target_data_dir = target_data_dir.resolve()
    # 确保目标目录存在
    target_data_dir.mkdir(parents=True, exist_ok=True)

    # 安全解压（防路径穿越：过滤含 .. 或绝对路径成员）
    with tarfile.open(archive_path, "r:gz") as tar:
        # 遍历 tar.getmembers() 中的每一项
        for member in tar.getmembers():
            # 调用 Path() 并赋值给 member_path
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"检测到非法归档成员路径：{member.name}")
        # 调用 tar.extractall
        tar.extractall(path=target_data_dir)

    manifest_path = target_data_dir / "manifest.json"
    # 判断条件 UnaryOp 是否成立
    if not manifest_path.exists():
        raise FileNotFoundError("备份归档缺少 manifest.json 清单文件。")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # 逐文件核对 SHA-256 指纹
    verified_count = 0
    for rel_path, expected_hash in manifest.get("files", {}).items():
        # 设置 fp 的值
        fp = target_data_dir / rel_path
        # 判断条件 UnaryOp 是否成立
        if not fp.exists():
            raise FileNotFoundError(f"恢复后缺少文件：{rel_path}")
        # 调用 _sha256_file() 并赋值给 actual_hash
        actual_hash = _sha256_file(fp)
        # 判断条件 Compare 是否成立
        if actual_hash != expected_hash:
            raise ValueError(f"文件指纹校验失败：{rel_path}")
        # 累加更新 verified_count
        verified_count += 1

    # 执行 SQLite 完整性检查与记录抽检
    db_file = target_data_dir / "formagent.db"
    conn = sqlite3.connect(f"{db_file.as_uri()}?mode=ro", uri=True)
    # 捕获并处理执行过程中的异常
    try:
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        # 设置 committed_cnt 的值
        committed_cnt = conn.execute(
            "SELECT COUNT(*) FROM form_records WHERE status = 'committed'"
        ).fetchone()[0]
        tpl_cnt = conn.execute("SELECT COUNT(*) FROM templates").fetchone()[0]
    finally:
        # 关闭资源连接（conn.close）
        conn.close()

    # 返回 Dict 处理结果
    return {
        "verified_files": verified_count,
        "sqlite_integrity": integrity,
        "templates_count": int(tpl_cnt),
        "committed_records_count": int(committed_cnt),
    }


# ==================== 【块 5】命令行入口 ====================
def main() -> None:
    """
    解析 backup / restore 子命令并输出结构化执行结果。

    参数：
        无。

    返回值：
        None。
    """
    parser = argparse.ArgumentParser(description="FormAgent 在线热备与恢复抽检工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="执行在线一致性热备")
    p_bak.add_argument("--data-dir", type=Path, required=True, help="源数据目录")
    p_bak.add_argument("--out", type=Path, required=True, help="输出 .tar.gz 归档路径")

    p_res = sub.add_parser("restore", help="恢复归档并执行指纹与库完整性抽检")
    p_res.add_argument("--archive", type=Path, required=True, help="备份 .tar.gz 路径")
    p_res.add_argument("--target-dir", type=Path, required=True, help="恢复目标数据目录")

    # 调用 parser.parse_args() 并赋值给 args
    args = parser.parse_args()
    if args.command == "backup":
        # 调用 run_backup() 并赋值给 out
        out = run_backup(args.data_dir, args.out)
        print(json.dumps({"status": "ok", "archive": str(out)}, ensure_ascii=False))
    else:
        # 调用 run_restore() 并赋值给 report
        report = run_restore(args.archive, args.target_dir)
        print(json.dumps({"status": "ok", "report": report}, ensure_ascii=False))


if __name__ == "__main__":
    main()
