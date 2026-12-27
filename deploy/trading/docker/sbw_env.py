#!/usr/bin/env python3
"""Linux control point for the two pinned, isolated Kiri paper deployments."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

if __package__:
    from . import standby_history as archive
else:
    import standby_history as archive

require = archive.require

BASE = Path.home() / ".local/share/sbw-drill"
TICKET = BASE / "local-owner"
SSH = ["ssh", "-o", "HostName=192.168.2.200", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=5", "mac"]
ROLES = ("valkey", "executor", "watch", "daily")
STOPPED = ("exited", "created")
IMAGES = {
    "local": ("028c0b9d651996572b8cef2a89706133424b0fc2b716f1cbbae7b46d444a08be",
              "723f5e668f1236dad0dddf33cafd94cf6761ae91d42885cc04213133fb41d6d9"),
    "mac": ("765006bf49f22c913126b87878eb7635a273c4c813a184902d55bb5c0e3f0712",
            "cdb18f199a08339bec8793e16f9c38251d7b91fd1dcf76461279f78aaf069cad"),
}
COMMANDS = {
    "daily": ["python", "-m", "deploy.trading.docker.daily_drill", "run"],
    "executor": ["python", "-m", "deploy.trading.docker.kiri_service", "executor"],
    "watch": ["python", "-m", "deploy.trading.docker.watch_loop"],
    "valkey": ["/etc/valkey/valkey.conf"],
}


class Offline(Exception):
    pass


def run(args, data=None):
    result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=40,
                            env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        if (args[0] == "ssh" and result.returncode == 255
                and any(s in result.stderr for s in ("Connection timed out", "No route to host",
                                                     "Network is unreachable", "Connection refused"))):
            raise Offline("Mac 无法通过 SSH 确认，请检查网络和主机身份")
        raise RuntimeError((result.stderr.strip() or "命令失败")[-300:])
    return result.stdout


def verify(item, host, role):
    config, opts = item["Config"], item["HostConfig"]
    mounts = {m["Destination"]: m for m in item["Mounts"] if m["Destination"] != "/tmp"}
    paths = {"/app": "app-20261224-r2" if host == "mac" and role == "watch" else "app-20261224-r3",
             "/site": "runtime-20261224/site", "/libs": "runtime-20261224/libs"}
    if role == "valkey":
        paths = {"/data": "data", "/etc/valkey/valkey.conf": "conf/valkey.conf",
                 "/etc/valkey/users.acl": "conf/users.acl", "/run/sbw-secrets/health.pass": "secrets/health.pass"}
    elif role == "daily":
        paths.update({"/daily": "daily-v1/state", "/jobs": "daily-v1/jobs"})
    elif role == "executor":
        paths.update({"/ledger": "ledger", "/public": "public"})
    else:
        paths.update({"/watch": "watch", "/public": "public"})
    root = str(BASE) if host == "local" else "/Users/lijing/.local/share/sbw-drill"
    writable = {"daily": "/daily", "executor": "/public", "watch": "/watch", "valkey": "/data"}[role]
    require(item["Name"] == "/sbw-" + role and config["Labels"].get("sbw.drill") == "1"
            and config["Cmd"] == COMMANDS[role] and item["Image"] == "sha256:" + IMAGES[host][role != "valkey"]
            and opts["NetworkMode"] == ("sbw-drill" if role == "valkey" else "none")
            and not opts["Privileged"] and not opts["PortBindings"] and opts["ReadonlyRootfs"]
            and opts["RestartPolicy"]["Name"] == "unless-stopped"
            and mounts.keys() == paths.keys() and all(mounts[k]["Source"] == root + "/" + v
            and mounts[k]["RW"] == (k == writable) for k, v in paths.items()),
            f"{host} 的 sbw-{role} 与隔离部署不符")
    state = item["State"]
    return item["Id"], state["Status"], (state.get("Health") or {}).get("Status", "-")


class Host:
    def __init__(self, name):
        self.name = name

    def docker(self, *args):
        if self.name == "local":
            return run(["/usr/bin/docker", "-H", "unix:///run/kiri/docker.sock", *args])
        return run(SSH + ['"$HOME/.kiri/bin/docker" ' + shlex.join(args)])

    def inspect(self, roles=ROLES):
        items = json.loads(self.docker("container", "inspect", *["sbw-" + r for r in roles]))
        by_name = {item["Name"]: item for item in items}
        return {r: verify(by_name["/sbw-" + r], self.name, r) for r in roles}

    def stop(self):
        failures = []
        for role in reversed(ROLES):
            try:
                cid, state, _ = self.inspect([role])[role]
                if state not in STOPPED:
                    print(f"正在停止 {self.name} 的 {role}", flush=True)
                    self.docker("stop", cid)
                require(self.inspect([role])[role][1] in STOPPED, role + " 仍在运行")
            except Offline:
                raise
            except Exception as exc:
                failures.append(f"{role} {exc}")
        require(not failures, "部分服务未确认停止 " + "，".join(failures))
        print(self.name, "四个服务已停止")

    def start(self, role):
        cid, state, _ = self.inspect([role])[role]
        if state in STOPPED:
            print(f"正在启动 {self.name} 的 {role}", flush=True)
            self.docker("start", cid)
        end = time.monotonic() + 50
        while time.monotonic() < end:
            if self.inspect([role])[role] == (cid, "running", "healthy"):
                return
            time.sleep(1)
        raise RuntimeError(f"{self.name} {role} 未通过健康检查")

    def transfer(self, days=None):
        if self.name == "local":
            archive.verify_release("local")
            return archive.history() if days is None else archive.install(days)
        script = Path(archive.__file__).read_text()
        command = shlex.join(["/usr/bin/python3", "-c", script, "export" if days is None else "import"])
        output = run(SSH + [command], None if days is None else json.dumps(days))
        if days is None:
            return json.loads(output)


def healthy(states):
    return all(v[1:] == ("running", "healthy") for v in states.values())


def stopped(states):
    return all(v[1] in STOPPED for v in states.values())


def observer(host=None):
    """Only the synthetic observer task on the third device. No QMT IPC or configuration."""
    if host not in (None, "local", "mac"):
        raise ValueError("未知观察目标")
    action = "report" if host is None else "follow " + host
    command = (
        'powershell.exe -NoProfile -NonInteractive -Command "'
        "$ErrorActionPreference='Stop'; Set-Location (Join-Path $env:USERPROFILE 'sbw-observer'); "
        "$task=Get-ScheduledTask 'SBW-Drill-Observer'; "
        "if ($task.State -ne 'Running') { throw 'observer stopped' }; "
        "$py=$task.Actions.Execute; & $py -I -B drill_observer.py " + action + '; exit $LASTEXITCODE"'
    )
    result = subprocess.run(["ssh", "-o", "HostName=192.168.0.100", "-o", "BatchMode=yes",
                             "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
                             "dell-pc", command], capture_output=True, timeout=16)
    require(result.returncode == 0, "第三台设备不可达、观察任务未运行或认证探测未通过")
    return json.loads(result.stdout)


def observing(row, host, since=0):
    now = int(time.time())
    last = row["last"]
    return (row["host"] == host and not row["pending"] and row["connected"] and not row["active"]
            and -5 <= now - row["checked"] <= 15 and last["ok"] and last["safe"]
            and all(max(since, now - 30) <= last[k] <= now + 5 for k in ("time", "daily", "executor")))


def confirm(host, issued):
    deadline = time.monotonic() + 30
    while True:
        row = observer()
        if observing(row, host, issued):
            print("Windows 已确认主机及双心跳", host, row["checked"], flush=True)
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("观察机未确认目标双心跳")
        time.sleep(2)


def handover(target, other, prepare=False):
    current = target.inspect()
    active = current["daily"][1] == "running"
    try:
        peer = other.inspect()
    except Offline:
        if (prepare or target.name != "local" or not TICKET.is_file()
                or TICKET.read_text() != current["daily"][0]):
            raise
        peer = None
        print("Mac 离线，沿用此前已完成的本机交接记录")
    if active:
        require(not prepare and (peer is None or stopped(peer)), "对端未停或当前日程正在运行")
        require(healthy(current), "当前服务未全部健康，请检查")
        confirm(target.name, observer(target.name)["issued"])
        if target.name == "mac":
            TICKET.unlink(missing_ok=True)
        print(target.name, "已在运行")
        return
    require(current["daily"][1] in STOPPED, "目标日程状态异常")
    if prepare:
        require(healthy(peer), "Mac 健康检查失败")
    if peer is not None:
        here, there = target.transfer(), other.transfer()
        require(all(here[k] == there[k] for k in here.keys() & there.keys()), "两端历史冲突")
        merged = {**here, **there}
        archive.check_window(merged)
        if prepare:
            require(merged == there, "Mac 缺少本机历史")
            target.stop()
            target.transfer(there)
            print("已校验并同步至", max(there, default="首日之前"), "本机待命")
            return
    else:
        archive.check_window(target.transfer())
    requested = False
    try:
        for role in ROLES[:-1]:
            target.start(role)
        print("正在验证 Windows 到目标机的认证通道", flush=True)
        issued = observer(target.name)["issued"]
        requested = True
        if peer is not None:
            archive.check_window(merged)
            TICKET.unlink(missing_ok=True)
            if not stopped(peer):
                other.stop()
            require(stopped(other.inspect()) and other.transfer() == there, "原主机未停稳或归档已变")
            target.transfer(merged)
            require(stopped(other.inspect()), "启动前发现对端已恢复")
        archive.check_window(target.transfer())
        target.start("daily")
        require(healthy(target.inspect()), "服务未全部健康")
        if peer is not None:
            require(stopped(other.inspect()), "启动后发现对端异常")
        confirm(target.name, issued)
        if target.name == "local":
            TICKET.write_text(current["daily"][0])
    except Exception:
        target.stop()
        if requested and peer is not None and healthy(other.inspect()):
            observer(other.name)
        raise
    print(target.name, "四个服务均健康，合成日程已开启")


def main(action):
    local, mac = Host("local"), Host("mac")
    if action in ("stop", "status"):
        errors = []
        running = []
        for host in (local, mac):
            try:
                if action == "stop":
                    host.stop()
                else:
                    states = host.inspect()
                    if states["daily"][1] not in STOPPED:
                        running.append(host.name)
                    state = "待机" if stopped(states) else "运行正常" if healthy(states) else "请检查"
                    print("本机" if host.name == "local" else "Mac", state, "  ".join(f"{r} {s if s != 'running' else h}" for r, (_, s, h) in states.items()))
                    if not stopped(states) and not healthy(states):
                        errors.append(host.name + " 部分运行或健康异常")
            except Exception as exc:
                errors.append(f"{host.name} 未确认 {exc}")
        if action == "status":
            print(f"仅合成演练，登记至 {archive.DAYS[-1]}，正式委托关闭")
            row = observer()
            print("Windows 观察源", row["host"], "待切换", row["pending"] or "无", "告警", row["active"] or "无")
            if len(running) == 1 and not observing(row, running[0]):
                errors.append("观察源、告警或双心跳异常")
        require(len(running) <= 1, "双端日程同时运行，请立即停止")
        require(not errors, "，".join(errors))
    elif action in ("local", "prepare"):
        handover(local, mac, action == "prepare")
    elif action == "mac":
        handover(mac, local)
    else:
        raise ValueError("sbw-env status | local | mac | stop | prepare")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        with (BASE / "controller.lock").open("a") as lock:
            action = sys.argv[1] if len(sys.argv) == 2 else ""
            if action != "status":
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | (0 if action == "stop" else fcntl.LOCK_NB))
                except BlockingIOError:
                    sys.exit("已有操作进行中，请稍后查看状态")
            main(action)
    except Exception as exc:
        sys.exit(f"操作未完成，请核对两端状态。{exc}")
