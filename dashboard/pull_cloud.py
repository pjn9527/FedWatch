"""Download a consistent copy of the cloud collector's SQLite database over SSH."""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]
REMOTE_DB = "/home/ubuntu/fedwatch-cloud/data/FedWatch.sqlite3"
BACKUP_PROGRAM = """
from contextlib import closing
from pathlib import Path
import sqlite3, sys, tempfile, zipfile
database = Path(sys.argv[1]).resolve()
source = database.as_uri() + "?mode=ro"
with tempfile.TemporaryDirectory(prefix="fedwatch-export-") as folder:
    snapshot = Path(folder) / "snapshot.sqlite3"
    with closing(sqlite3.connect(source, uri=True)) as src, closing(sqlite3.connect(snapshot)) as dst:
        src.backup(dst, pages=256)
    log = database.parent.parent / "logs" / "fedwatch_open.log"
    with zipfile.ZipFile(sys.stdout.buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(snapshot, "FedWatch.sqlite3")
        if log.is_file():
            archive.write(log, "fedwatch_open.log")
"""


def verify(snapshot):
    with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("下载的数据库未通过 SQLite 完整性检查")
        return db.execute(
            "SELECT count(*), max(captured_at_utc) FROM poll_runs WHERE status='success'"
        ).fetchone()


def pull(target, destination, port=None):
    if not target or target.startswith("-") or any(c.isspace() for c in target):
        raise ValueError("请输入 SSH 目标，例如 ubuntu@主机地址，或 SSH 别名")
    ssh = shutil.which("ssh")
    if not ssh:
        raise ValueError("本机未找到 OpenSSH 客户端 ssh")
    command = [ssh, "-T"]
    if port is not None:
        command.extend(["-p", str(port)])
    command.extend([target, shlex.join(["python3", "-c", BACKUP_PROGRAM, REMOTE_DB])])
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".fetch-", dir=destination) as tmp:
        work = Path(tmp)
        bundle = work / "transfer.zip"
        with bundle.open("wb") as output:
            subprocess.run(command, stdout=output, check=True)
        ready = work / "verified"
        ready.mkdir()
        with zipfile.ZipFile(bundle) as archive:
            for name in ("FedWatch.sqlite3", "fedwatch_open.log"):
                if name == "fedwatch_open.log" and name not in archive.namelist():
                    continue
                with archive.open(name) as src, (ready / name).open("xb") as dst:
                    shutil.copyfileobj(src, dst)
        snapshot = ready / "FedWatch.sqlite3"
        count, latest = verify(snapshot)
        folder = destination / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        ready.rename(folder)
        result = folder / snapshot.name
    print(f"已保存 {result}\n历史成功记录 {count} 条，最近一次采集 UTC {latest or '—'}")
    print("采集日志已下载" if (folder / "fedwatch_open.log").is_file() else "服务器上未找到采集日志")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", nargs="?", help="ubuntu@服务器公网地址或 SSH 别名")
    parser.add_argument("-p", "--port", type=int, help="SSH 端口，默认沿用 OpenSSH 配置")
    args = parser.parse_args()
    target = args.target or input("SSH 目标（ubuntu@服务器公网地址或 SSH 别名）：").strip()
    try:
        pull(target, ROOT / "data" / "cloud", args.port)
    except subprocess.CalledProcessError as exc:
        sys.exit(f"SSH 传输失败（退出码 {exc.returncode}），请查看上方 SSH 消息。")
    except (OSError, sqlite3.Error, ValueError, zipfile.BadZipFile, KeyError) as exc:
        sys.exit(f"下载失败：{exc}")
    export = subprocess.run([sys.executable, "-B", "-m", "dashboard.export_static",
                             "--data-dir", str(ROOT / "data")], cwd=ROOT)
    if export.returncode:
        sys.exit("下载已完成。修正上方报错后，运行 python -m dashboard.export_static 即可重新生成页面。")


if __name__ == "__main__":
    main()
