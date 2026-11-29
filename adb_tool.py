#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
adb_tool.py — 测试设备探活与自动恢复工具

解决的问题
----------
夜间跑稳定性/兼容性测试时，设备死机会导致 adb 掉线，整晚的用例白跑，
第二天早上还要人工一台台刷机。这个脚本负责：
    定时探活 → 发现掉线 → 软复位(adb reboot) → 失败则硬复位(继电器断电)
    → 等待开机完成 → 记录日志与统计

分层设计（学的时候重点看这个）
------------------------------
    驱动层  Adb          只负责拼 adb 命令、解析输出，不含任何业务判断
    业务层  DeviceGuard  探活策略、复位顺序、重试次数
    外设层  Relay        继电器/智能插座（HTTP 或本地命令两种接法）
    配置层  load_config  JSON 配置文件
    入口层  main         命令行参数

快速开始
--------
    # 1. 不接设备，先看效果（模拟一台设备死机后被自动恢复）
    python adb_tool.py watch --mock --rounds 3 --interval 2

    # 2. 看当前连了哪些设备
    python adb_tool.py list

    # 3. 探活单台
    python adb_tool.py probe --serial R58M12345

    # 4. 正式巡检（读配置文件，无限循环）
    python adb_tool.py watch --config config.json
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

IS_WINDOWS = os.name == "nt"
log = logging.getLogger("adb_tool")


# ============================================================
# 异常
# ============================================================
class AdbError(Exception):
    """adb 命令执行失败（找不到 adb / 超时 / 返回码非 0）"""


# ============================================================
# 驱动层：只封装 adb，不做业务判断
# ============================================================
class Adb:
    def __init__(self, adb_path="adb", serial=None, timeout=20):
        self.adb_path = adb_path
        self.serial = serial
        self.timeout = timeout

    # ---------- 内部：拼命令 + 执行 ----------
    def _build_cmd(self, args):
        cmd = [self.adb_path]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd + list(args)

    def _run(self, args, timeout=None):
        cmd = self._build_cmd(args)
        kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout or self.timeout,
        }
        if IS_WINDOWS:
            # 不弹出黑色窗口
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            return subprocess.run(cmd, **kwargs)
        except FileNotFoundError as exc:
            raise AdbError(f"找不到 adb 可执行文件：{self.adb_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"命令超时({kwargs['timeout']}s)：{' '.join(cmd)}") from exc

    # ---------- 对外接口 ----------
    def devices(self):
        """返回 {序列号: 状态}，状态为 device / offline / unauthorized"""
        proc = self._run(["devices"])
        if proc.returncode != 0:
            raise AdbError(f"adb devices 失败：{proc.stderr.strip()}")
        result = {}
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                result[parts[0]] = parts[1]
        return result

    def shell(self, command, timeout=None):
        proc = self._run(["shell", command], timeout=timeout)
        if proc.returncode != 0:
            raise AdbError(f"shell 失败：{command}｜{proc.stderr.strip()}")
        return proc.stdout

    def getprop(self, key):
        return self.shell(f"getprop {key}").strip()

    def reboot(self):
        """软复位。reboot 会立刻断连，返回码不可靠，所以不检查返回值。"""
        try:
            self._run(["reboot"], timeout=10)
        except AdbError:
            pass  # 设备已经断开，属于正常现象

    def wait_boot(self, timeout=180, interval=3):
        """轮询 sys.boot_completed，直到开机完成或超时"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.getprop("sys.boot_completed") == "1":
                    return True
            except AdbError:
                pass  # 重启过程中掉线是正常的，继续等
            time.sleep(interval)
        return False

    def probe(self, timeout=None):
        """探活：能执行 shell 且开机已完成，才算真正可用"""
        try:
            if self.shell("echo ok", timeout=timeout).strip() != "ok":
                return False
        except AdbError:
            return False
        try:
            boot = self.getprop("sys.boot_completed")
        except AdbError:
            return True  # shell 通了但读不到属性，按在线处理
        return boot in ("1", "")


# ============================================================
# 外设层：继电器 / 智能插座
# ============================================================
class Relay:
    def power_cycle(self, off_seconds):
        raise NotImplementedError


class HttpRelay(Relay):
    """通过 HTTP 控制智能插座 / 网络继电器模块"""

    def __init__(self, on_url, off_url, timeout=10):
        self.on_url = on_url
        self.off_url = off_url
        self.timeout = timeout

    def _get(self, url):
        with urllib.request.urlopen(url, timeout=self.timeout) as resp:
            return resp.read()

    def power_cycle(self, off_seconds):
        self._get(self.off_url)
        time.sleep(off_seconds)
        self._get(self.on_url)


class CommandRelay(Relay):
    """通过本地命令控制（比如继电器自带的 CLI、或者 Python 控制 GPIO）"""

    def __init__(self, on_cmd, off_cmd):
        self.on_cmd = on_cmd
        self.off_cmd = off_cmd

    def power_cycle(self, off_seconds):
        subprocess.run(self.off_cmd, shell=True, check=False)
        time.sleep(off_seconds)
        subprocess.run(self.on_cmd, shell=True, check=False)


def build_relay(cfg):
    if not cfg:
        return None
    kind = cfg.get("type")
    if kind == "http":
        return HttpRelay(cfg["on_url"], cfg["off_url"], cfg.get("timeout", 10))
    if kind == "command":
        return CommandRelay(cfg["on_cmd"], cfg["off_cmd"])
    raise ValueError(f"不支持的继电器类型：{kind}")


# ============================================================
# 业务层：探活 + 恢复
# ============================================================
class DeviceGuard:
    def __init__(self, make_adb, config):
        self.make_adb = make_adb
        self.cfg = config
        self.relay = build_relay(config.get("relay"))
        self.stats = {"巡检": 0, "异常": 0, "软复位": 0, "硬复位": 0, "恢复成功": 0, "总耗时": 0.0}

    # ---------- 单台恢复 ----------
    def recover(self, serial):
        adb = self.make_adb(serial)
        start = time.time()
        for attempt in range(1, self.cfg["max_retry"] + 1):
            log.warning("[%s] 第 %d/%d 次恢复尝试 → 软复位",
                        serial, attempt, self.cfg["max_retry"])
            adb.reboot()
            self.stats["软复位"] += 1
            if adb.wait_boot(timeout=self.cfg["boot_timeout"]):
                elapsed = time.time() - start
                log.info("[%s] 软复位成功", serial)
                log.info("[%s] 恢复耗时 %.1f 秒", serial, elapsed)
                self.stats["总耗时"] += elapsed
                return True

            if self.relay:
                log.warning("[%s] 软复位无效 → 继电器断电 %ss",
                            serial, self.cfg["off_seconds"])
                try:
                    self.relay.power_cycle(self.cfg["off_seconds"])
                    self.stats["硬复位"] += 1
                except Exception as exc:  # 外设异常不能中断主流程
                    log.error("[%s] 继电器操作失败：%s", serial, exc)
                if adb.wait_boot(timeout=self.cfg["boot_timeout"]):
                    elapsed = time.time() - start
                    log.info("[%s] 硬复位成功", serial)
                    log.info("[%s] 恢复耗时 %.1f 秒", serial, elapsed)
                    self.stats["总耗时"] += elapsed
                    return True
            else:
                log.warning("[%s] 未配置继电器，无法硬复位", serial)

        return False

    # ---------- 巡检一轮 ----------
    def scan_once(self, serials):
        self.stats["巡检"] += 1
        adb = self.make_adb(None)
        try:
            online = adb.devices()
        except AdbError as exc:
            log.error("adb devices 执行失败：%s", exc)
            return

        for serial in serials:
            state = online.get(serial)
            healthy = state == "device" and self.make_adb(serial).probe()
            if healthy:
                log.info("[%s] 在线，探活通过", serial)
                continue

            log.error("[%s] 异常（adb 状态=%s），开始恢复", serial, state or "未识别")
            self.stats["异常"] += 1
            if self.recover(serial):
                self.stats["恢复成功"] += 1
            else:
                log.error("[%s] 恢复失败，需要人工介入", serial)

    # ---------- 循环 ----------
    def watch(self, serials, interval, rounds=0):
        log.info("开始巡检，设备：%s｜间隔 %ss｜轮数 %s",
                 ", ".join(serials), interval, "不限" if not rounds else rounds)
        n = 0
        while True:
            n += 1
            log.info("========== 第 %d 轮 ==========", n)
            self.scan_once(serials)
            if rounds and n >= rounds:
                break
            time.sleep(interval)

    def summary(self):
        parts = []
        for key, value in self.stats.items():
            if isinstance(value, float):        # 小数保留 2 位
                parts.append(f"{key}={value:.2f}")
            else:                               # 整数原样输出
                parts.append(f"{key}={value}")
        log.info("统计｜" + "｜".join(parts))

        if self.stats["恢复成功"]:
            avg = self.stats["总耗时"] / self.stats["恢复成功"]
            log.info("平均恢复耗时 %.1f 秒", avg)

# ============================================================
# 演示用 Mock（没有设备也能跑通，学完可以删掉）
# ============================================================
MOCK_STATE = {}


class MockAdb(Adb):
    """模拟设备：每探活 4 次就“死机”一次，复位数秒后恢复"""

    def __init__(self, adb_path="adb", serial=None, timeout=20, fail_after=4):
        super().__init__(adb_path, serial, timeout)
        self.fail_after = fail_after
        self.st = MOCK_STATE.setdefault(
            serial, {"online": True, "boot": True, "probes": 0})

    def devices(self):
        return {s: ("device" if v["online"] else "offline")
                for s, v in MOCK_STATE.items() if s}

    def shell(self, command, timeout=None):
        if not self.st["online"]:
            raise AdbError("error: device offline")
        if command == "echo ok":
            self.st["probes"] += 1
            if self.fail_after and self.st["probes"] % self.fail_after == 0:
                self.st["online"] = False
                raise AdbError("error: device offline（模拟死机）")
        return "ok"

    def getprop(self, key):
        if not self.st["online"]:
            raise AdbError("error: device offline")
        if key == "sys.boot_completed":
            return "1" if self.st["boot"] else ""
        return ""

    def reboot(self):
        self.st["online"] = False
        self.st["boot"] = False

        def come_back():
            self.st["online"] = True
            self.st["boot"] = True

        threading.Timer(3.0, come_back).start()


# ============================================================
# 配置 & 日志
# ============================================================
DEFAULT_CONFIG = {
    "adb_path": "adb",
    "poll_interval": 60,
    "probe_timeout": 10,
    "boot_timeout": 180,
    "max_retry": 3,
    "off_seconds": 5,
    "devices": [],
    "relay": None,
}


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            cfg.update(json.load(fh))
        log.info("已加载配置：%s", path)
    return cfg


def setup_logging(verbose=False, logfile="adb_tool.log"):
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    handlers = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(logfile, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=fmt, datefmt="%H:%M:%S", handlers=handlers)


# ============================================================
# 入口层
# ============================================================
def main(argv=None):
    parser = argparse.ArgumentParser(
        description="adb 设备探活与自动恢复工具（支持软复位 + 继电器硬复位）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="列出当前连接的设备")
    p_list.add_argument("--mock", action="store_true", help="演示模式")

    p_probe = sub.add_parser("probe", help="探活单台设备")
    p_probe.add_argument("--serial", required=True)
    p_probe.add_argument("--mock", action="store_true")

    p_reboot = sub.add_parser("reboot", help="重启单台设备并等待开机完成")
    p_reboot.add_argument("--serial", required=True)
    p_reboot.add_argument("--timeout", type=int, default=180)
    p_reboot.add_argument("--mock", action="store_true")

    p_watch = sub.add_parser("watch", help="循环巡检，异常自动复位")
    p_watch.add_argument("--config", default="config.json")
    p_watch.add_argument("--serial", action="append", help="可重复指定多台")
    p_watch.add_argument("--interval", type=int, help="巡检间隔秒数")
    p_watch.add_argument("--rounds", type=int, default=0, help="0 表示无限循环")
    p_watch.add_argument("--mock", action="store_true")

    args = parser.parse_args(argv)
    setup_logging()

    adb_path = "adb"
    if args.cmd == "watch":
        cfg = load_config(args.config)
        adb_path = cfg.get("adb_path", "adb")
    else:
        cfg = dict(DEFAULT_CONFIG)

    def make_adb(serial):
        if getattr(args, "mock", False):
            return MockAdb(adb_path, serial, cfg["probe_timeout"])
        return Adb(adb_path, serial, cfg["probe_timeout"])

    # ---------- list ----------
    if args.cmd == "list":
        if args.mock:
            MOCK_STATE.update({"MOCK-01": {"online": True, "boot": True, "probes": 0}})
        try:
            devices = make_adb(None).devices()
        except AdbError as exc:
            log.error("%s", exc)
            return 2
        if not devices:
            print("没有检测到设备")
        for serial, state in devices.items():
            print(f"{serial}\t{state}")
        return 0

    # ---------- probe ----------
    if args.cmd == "probe":
        adb = make_adb(args.serial)
        ok = adb.probe()
        print(f"{args.serial}\t{'在线' if ok else '离线/异常'}")
        return 0 if ok else 1

    # ---------- reboot ----------
    if args.cmd == "reboot":
        adb = make_adb(args.serial)
        log.info("重启 %s ...", args.serial)
        adb.reboot()
        ok = adb.wait_boot(timeout=args.timeout)
        log.info("%s %s", args.serial, "已重启并开机完成" if ok else "重启后未就绪")
        return 0 if ok else 1

    # ---------- watch ----------
    if args.cmd == "watch":
        serials = args.serial or cfg.get("devices") or []
        if args.mock:
            serials = serials or ["MOCK-01"]
            for serial in serials:
                MOCK_STATE.setdefault(
                    serial, {"online": True, "boot": True, "probes": 0})
        if not serials:
            log.error("没有配置设备：请在 config.json 的 devices 里填写，或用 --serial 指定")
            return 2

        guard = DeviceGuard(make_adb, cfg)
        try:
            guard.watch(serials,
                        interval=args.interval or cfg["poll_interval"],
                        rounds=args.rounds)
        except KeyboardInterrupt:
            log.info("收到 Ctrl+C，退出巡检")
        finally:
            guard.summary()
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
