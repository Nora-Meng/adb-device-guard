# adb_tool — Android 设备探活与自动恢复

面向**无人值守测试**的设备健康守护工具。

夜间执行稳定性 / 兼容性测试时，设备死机会导致 adb 掉线、整晚用例中断，次日还需逐台
人工刷机。本工具通过定时巡检与分级复位，把这类故障从「人工处理」转为「自动恢复」，
并输出巡检统计与恢复耗时。

## 功能特性

- **双重探活**：`shell echo ok` + `sys.boot_completed`，避免「设备在线但系统未就绪」的误判
- **分级恢复**：软复位（`adb reboot`）失败后自动降级为硬复位（继电器断电）
- **耗时统计**：端到端计时，软 / 硬两条恢复路径均计入，输出平均恢复耗时
- **配置驱动**：设备清单、超时阈值、继电器接入方式均由 JSON 配置，换环境不改代码
- **可验证**：内置 mock 模式，无硬件也能跑通完整恢复流程

---

## 快速开始

不需要真机，直接看效果：

```bash
# 模拟一台设备在第 4 轮巡检时死机，观察自动恢复过程
python adb_tool.py watch --mock --rounds 6 --interval 1
```

输出示例：

```
[INFO] ========== 第 3 轮 ==========
[INFO] [MOCK-01] 在线，探活通过
[INFO] ========== 第 4 轮 ==========
[ERROR] [MOCK-01] 异常（adb 状态=device），开始恢复
[WARNING] [MOCK-01] 第 1/3 次恢复尝试 → 软复位
[INFO] [MOCK-01] 软复位成功
[INFO] [MOCK-01] 恢复耗时 6.0 秒
[INFO] ========== 第 5 轮 ==========
[INFO] [MOCK-01] 在线，探活通过
[INFO] 统计｜巡检=6｜异常=1｜软复位=1｜硬复位=0｜恢复成功=1｜总耗时=6.00
[INFO] 平均恢复耗时 6.0 秒
```

---

## 命令

| 命令 | 作用 |
|---|---|
| `python adb_tool.py list` | 列出当前连接的设备 |
| `python adb_tool.py probe --serial <SN>` | 探活单台（shell 可用且开机完成才算通过） |
| `python adb_tool.py reboot --serial <SN>` | 重启并等待开机完成 |
| `python adb_tool.py watch --config config.json` | 循环巡检，异常自动复位 |

---

## 架构

```
adb_tool.py
│
├── 驱动层  class Adb
│     只负责拼接 adb 命令、执行、解析输出
│     不含任何「该不该重启」的判断
│     devices / shell / getprop / reboot / wait_boot / probe
│
├── 外设层  class Relay
│     ├── HttpRelay     通过 HTTP 控制智能插座或网络继电器
│     └── CommandRelay  通过本地命令控制（树莓派 GPIO、继电器 CLI）
│
├── 业务层  class DeviceGuard
│     探活策略、复位顺序（先软后硬）、重试上限、统计
│
├── 配置层  load_config
│     JSON 配置，换设备 / 换环境不改代码
│
└── 入口层  main
      argparse 命令行
```

分层的目的是隔离变化：**驱动层只管命令，业务层只管理决策，配置层管环境差异**。
这样新增一种继电器只需实现 `Relay` 接口，不影响巡检逻辑。

---

## 设计要点

| 问题 | 做法 | 原因 |
|---|---|---|
| 如何判断「真的在线」？ | `echo ok` + `sys.boot_completed == 1` | 只看 `adb devices` 会出现状态为 device 但系统未启动的情况 |
| 重启命令返回码不可靠？ | `reboot()` 不检查返回码 | 设备立即断连，adb 返回非 0 属正常现象 |
| 重启过程中 adb 报错？ | `wait_boot` 内捕获 `AdbError` 继续轮询 | 重启期间掉线是预期行为，不是故障 |
| 复位后如何恢复测试？ | 等待 `sys.boot_completed` 再继续 | 否则会在系统未就绪时就开始跑用例 |
| 继电器故障会拖垮主流程？ | `except Exception` 兜底并记录日志 | 外设异常不应中断巡检 |
| 如何避免无限重启？ | `max_retry` 限制轮数，超限告警 | 真故障需人工介入，不能持续断电 |
| 耗时如何统计？ | 从进入 `recover()` 开始计时，包含失败尝试 | 关注端到端恢复时间，而非最后一次成功的耗时 |
| 两条恢复路径都要计时？ | 软复位、硬复位均累加 | 仅统计一条会让平均值偏低一个数量级；两条路径都返回 `True`，单看结果无法发现 |

---

## 接入真实设备

1. 安装 adb，确认命令行可用

```bash
adb devices
```

2. 复制配置模板

```bash
copy config.example.json config.json
```

3. 将 `devices` 改为目标设备序列号（`adb devices` 输出第一列）

4. 启动巡检

```bash
python adb_tool.py watch --config config.json
```

> adb 未加入环境变量时，将 `config.json` 中的 `adb_path` 改为绝对路径，
> 例如 `"C:/platform-tools/adb.exe"`。

---

## 继电器接入

### 方式 A：网络继电器 / 智能插座（推荐）

将网络继电器模块串联在设备电源上，配置控制 URL：

```json
"relay": {
  "type": "http",
  "on_url": "http://192.168.1.50/relay?ch=1&action=on",
  "off_url": "http://192.168.1.50/relay?ch=1&action=off",
  "timeout": 10
}
```

### 方式 B：本地命令（树莓派 GPIO / USB 继电器 CLI）

```json
"relay": {
  "type": "command",
  "on_cmd": "python gpio.py 17 1",
  "off_cmd": "python gpio.py 17 0"
}
```

### 未接入继电器

将 `"relay"` 设为 `null`，仅执行软复位，硬复位环节自动跳过。

---

## 常见问题

**终端中文乱码**
先执行 `chcp 65001` 再运行。

**提示找不到 adb**
将 `adb_path` 配置为绝对路径。

**如何获取设备序列号**
`adb devices` 输出第一列即为序列号。

**`--mock` 的作用**
使用内置的模拟设备，便于在无硬件环境下验证完整流程；接入真机时不要加该参数。

---

## 版本记录

**v1.0**
- 完成五层结构拆分（驱动 / 业务 / 外设 / 配置 / 入口）
- 双重探活 + 软硬分级复位 + 重试上限
- 端到端耗时统计与平均恢复耗时
- 修复：硬复位路径漏记耗时导致平均值偏低
- 新增 `--mock` 演示模式

## Roadmap

- [ ] 串口 log 抓取：复位前保存最后 200 行，保留死机现场（`pyserial`）
- [ ] 告警推送：恢复失败时推送钉钉 / 企业微信（`requests`）
- [ ] 多设备并行巡检：`ThreadPoolExecutor`
- [ ] 接入 Jenkins：作为流水线前置健康检查
- [ ] `wait_boot` 优化：先检测设备离线再等待上线，避免空等满 `boot_timeout`
