"""Transfer completed paper days only. Also runs under macOS Python 3.9 over SSH."""
import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

ROOT = Path.home() / ".local/share/sbw-drill/daily-v1/state"
DAYS = ("2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31")
JOBS = ("preflight small_prepare husky_prepare morning collect auction sell execute resume_am "
        "resume_pm small_cleanup husky_cleanup small_check husky_check small_final husky_final archive").split()
FILES = ["backup.sqlite"] + [name + ext for name in JOBS for ext in (".started", ".json")]
TZ = timezone(timedelta(hours=8))
FILLS = {"attack_husky_milestone_1": 5, "small_cap_v5_blend50": 14}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify_release(host, base=ROOT.parents[1]):
    manifests = {
        "daily-v1/jobs.sha256": "9941064dcfdbbe1e646958f2a1ef90679933019838498656de0d8d2eb74cc056",
        "app-20261224-r3/files.sha256": (
            "a47502aaa193d0714dea3f16d8682c40fdd4d8665a082ec1fcd5fed81693eb60" if host == "local"
            else "a03396f9adc02e0f3fa54257f04b40d4ced2b7de674f8981289cc8e723d9ad40"),
    }
    if host == "mac":
        manifests["app-20261224-r2/files.sha256"] = "8821aae620b5050d836df22de7210169f2f949ccda0e3fc994941f693710b68e"
    for name, digest in manifests.items():
        manifest = base / name
        content = manifest.read_bytes()
        require(hashlib.sha256(content).hexdigest() == digest, "发布清单变化 " + name)
        for line in content.decode().splitlines():
            expected, relative = line.split("  ", 1)
            path = manifest.parent / relative
            require(not path.is_symlink() and hashlib.sha256(path.read_bytes()).hexdigest() == expected,
                    "发布文件变化 " + relative)


def validate(folder, day):
    data = {}
    for name in FILES:
        path = folder / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 512_000,
                day + " 阶段缺失或文件异常 " + name)
        data[name] = path.read_bytes()
    for job in JOBS:
        result = json.loads(data[job + ".json"])
        started = json.loads(data[job + ".started"])["at"]
        require(result["stage"] == job and started == result["started"] and started.startswith(day + "T")
                and result["ended"].startswith(day + "T"), day + " 阶段日期异常")
    require(json.loads(data["preflight.json"])["result"]["reference"] ==
            "a3592e65afd6f9ea107876cbb0e7e1d575def0ccfe40c558e45dc2ba45d6e1b2", "合成基准不符")
    archive = json.loads(data["archive.json"])["result"]
    require(archive["mode"] == "emergency_stop" and archive["pending"] == 0
            and archive["backup"] == hashlib.sha256(data["backup.sqlite"]).hexdigest()
            and {k: v["filled"] for k, v in archive["balances"].items()} == FILLS,
            day + " 停发、成交或备份校验失败")
    uri = (folder / "backup.sqlite").as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("pragma trusted_schema=off")
        require(db.execute("pragma integrity_check").fetchall() == [("ok",)], "备份损坏")
        rows = db.execute("select account, strategy, status, quantity=filled, count(*) "
                          "from orders group by 1,2,3,4").fetchall()
        require(sorted(rows) == sorted(("synthetic", key, "filled", 1, n) for key, n in FILLS.items())
                and not db.execute("select 1 from cancel_requests limit 1").fetchone(), "模拟委托不一致")
        risk = db.execute("select detail from risk_events where account='synthetic' and kind='control' "
                          "order by id desc limit 1").fetchone()
        require(risk and json.loads(risk[0])["mode"] == "emergency_stop", "备份未急停")
    return {name: base64.b64encode(content).decode() for name, content in data.items()}


def history(root=ROOT):
    require(root.is_dir() and not root.is_symlink(), "日程目录异常")
    days = sorted(p.name for p in root.iterdir() if p.is_dir())
    require(days == list(DAYS[:len(days)]), "日程不连续或有未登记日期")
    require(not any((root / day).is_symlink() for day in days), "日程目录不能为链接")
    return {day: validate(root / day, day) for day in days if any((root / day).iterdir())}


def check_window(days, now=None):
    now = now or datetime.now(TZ)
    today = now.date().isoformat()
    require(today <= DAYS[-1], "登记日程已到期")
    if today in DAYS:
        require(now.strftime("%H%M") < "0725" or now.strftime("%H%M") >= "1645",
                "07:25 至 16:45 之间禁止交接，仍可停止")
    expected = [d for d in DAYS if d < today or (d == today and now.hour >= 16)]
    require(sorted(days) == expected, "归档日期与日程不符，禁止跳过或补跑")


def install(days, root=ROOT):
    current = history(root)
    check_window(days)
    require(all(days.get(day) == files for day, files in current.items()), "两端归档冲突")
    for day in sorted(days.keys() - current.keys()):
        files = days[day]
        require(set(files) == set(FILES) and not (root / day).is_symlink(), "拒绝覆盖已有目录")
        tmp = Path(tempfile.mkdtemp(dir=root.parent))
        try:
            for name in FILES:
                (tmp / name).write_bytes(base64.b64decode(files[name], validate=True))
            require(validate(tmp, day) == files, "归档复核失败")
            tmp.rename(root / day)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
    require(history(root) == days, "导入后归档不一致")


if __name__ == "__main__":
    os.umask(0o077)
    verify_release("mac")
    if sys.argv[1:] == ["export"]:
        print(json.dumps(history()))
    elif sys.argv[1:] == ["import"]:
        install(json.load(sys.stdin))
    else:
        raise SystemExit(2)
