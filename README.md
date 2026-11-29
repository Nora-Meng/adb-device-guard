# adb_tool.py — 设备探活与自动恢复

> 解决你面试被问倒的那个问题：**"夜间设备死机离线，有没有自动复位方案？"**
> 上次你答"人工刷机"，面试官提继电器，你答"行不通"。这个脚本就是那个方案。

## v1.0 功能清单

- [x] 双重探活（`shell echo ok` + `sys.boot_completed`），避免"假在线"
- [x] 分级恢复：软复位（`adb reboot`）→ 失败再硬复位（继电器断电）
- [x] 命令超时控制 + 恢复重试上限
- [x] 端到端耗时统计（软复位、硬复位两条路径都记录）
- [x] 巡检统计与平均恢复耗时
- [x] JSON 配置驱动，换设备/换环境不改代码
- [x] `--mock` 演示模式，无设备也能验证完整流程

---

## 30 秒跑起来（不需要设备）

```bash
# 0. 确认 Python 已安装
python --version

# 1. 无设备演示：模拟一台设备第 4 轮"死机"，然后自动恢复
python adb_tool.py watch --mock --rounds 6 --interval 1
```

你会看到：

```
[INFO] ========== 第 4 轮 ==========
[ERROR] [MOCK-01] 异常（adb 状态=device），开始恢复
[WARNING] [MOCK-01] 第 1/3 次恢复尝试 → 软复位
[INFO] [MOCK-01] 软复位成功
[INFO] ========== 第 5 轮 ==========
[INFO] [MOCK-01] 在线，探活通过
[INFO] 统计｜巡检=6｜异常=1｜软复位=1｜硬复位=0｜恢复成功=1
```

---

## 四个命令

| 命令 | 作用 |
|---|---|
| `python adb_tool.py list` | 列出当前连接的设备 |
| `python adb_tool.py probe --serial XXX` | 探活单台（能 shell 且开机完成才算通过） |
| `python adb_tool.py reboot --serial XXX` | 重启并等待开机完成 |
| `python adb_tool.py watch --config config.json` | 循环巡检，异常自动复位 |

---

## 代码结构（学的时候重点看这个）

```
adb_tool.py
│
├── 【驱动层】class Adb
│     只做一件事：拼 adb 命令、执行、解析输出
│     不含任何"该不该重启"的判断
│     方法：devices / shell / getprop / reboot / wait_boot / probe
│
├── 【外设层】class Relay
│     ├── HttpRelay      通过 HTTP 控制智能插座（最便宜，几十块）
│     └── CommandRelay   通过本地命令控制（树莓派 GPIO、继电器 CLI）
│
├── 【业务层】class DeviceGuard
│     探活策略、复位顺序（先软后硬）、重试次数、统计
│     这是"怎么做决策"的地方
│
├── 【配置层】load_config
│     JSON 配置文件，换设备/换环境不用改代码
│
└── 【入口层】main
      argparse 命令行
```

**为什么要这样拆？**
因为你以后写任何自动化脚本，都是这个骨架：
`驱动层只管命令` → `业务层只管理逻辑` → `配置层管变化`。
一开始就养成这个习惯，代码才不会写成一个 500 行的 while 循环。

---

## 接真实设备（4 步）

**第 1 步**：装 adb，命令行能跑通
```bash
adb devices
```

**第 2 步**：复制配置
```bash
copy config.example.json config.json
```

**第 3 步**：把 `devices` 改成你设备的序列号（就是 `adb devices` 第一列）

**第 4 步**：跑
```bash
python adb_tool.py watch --config config.json
```

> 如果 adb 没配环境变量，把 `config.json` 里的 `adb_path` 改成绝对路径，
> 例如 `"C:/platform-tools/adb.exe"`。

---

## 接继电器（这才叫"硬复位"）

### 方案 A：智能插座 / 网络继电器（推荐，最便宜）

淘宝几十块的"网络继电器模块"或"WiFi 智能插座（带 HTTP API）"，
串在设备电源上，配置里填 URL 就行：

```json
"relay": {
  "type": "http",
  "on_url": "http://192.168.1.50/relay?ch=1&action=on",
  "off_url": "http://192.168.1.50/relay?ch=1&action=off",
  "timeout": 10
}
```

### 方案 B：本地命令（树莓派 GPIO / USB 继电器 CLI）

```json
"relay": {
  "type": "command",
  "on_cmd": "python gpio.py 17 1",
  "off_cmd": "python gpio.py 17 0"
}
```

### 没有继电器

把 `"relay"` 设为 `null`，脚本只会做软复位（adb reboot），硬复位那步自动跳过。

---

## 设计上想清楚的几件事（面试可以讲）

| 问题 | 做法 | 为什么 |
|---|---|---|
| 怎么判断"真的在线"？ | `echo ok` + `sys.boot_completed == 1` | 只看 `adb devices` 会出现 device 但系统没起来 |
| 重启命令返回码不可靠怎么办？ | `reboot()` 不检查返回码 | 设备立刻断连，adb 返回非 0 是正常的 |
| 重启过程中 adb 报错怎么办？ | `wait_boot` 里吞掉 `AdbError` 继续轮询 | 重启期间掉线是预期行为，不是故障 |
| 复位后怎么恢复测试？ | 等 `sys.boot_completed` 再继续 | 否则脚本会在系统没起来时就开始跑用例 |
| 继电器坏了会不会拖垮主流程？ | `except Exception` 兜底，只记日志 | 外设故障不应中断巡检 |
| 怎么防止无限重启？ | `max_retry` 限制轮数，失败告警 | 真坏了要人工介入，不能一直电它 |
| 耗时怎么统计？ | 从进入 `recover()` 开始计时，**包含失败尝试** | 要的是"端到端恢复时间"，不是"最后一次成功花了多久" |
| 两条恢复路径都要记耗时？ | 软复位、硬复位都累加 | **漏掉硬复位会让平均值偏低一个数量级**——这是开发时真实踩到的 bug，而且因为两条路径都返回 `True`，测试时完全看不出来 |

---

## 课后练习（做完就是你的作品）

按难度排序，做完哪个算哪个：

1. **加串口 log 抓取**：复位前把串口最后 200 行存下来（`pyserial`），这就是死机现场
2. **加钉钉/企业微信通知**：恢复失败时推一条消息（`requests`）
3. **多设备并行**：现在是一台一台串行巡检，改成 `ThreadPoolExecutor` 并行
4. **加成功率统计**：输出"本晚巡检 120 轮，异常 3 次，全部自动恢复"，写进日报
5. **接 Jenkins**：作为流水线的前置健康检查（你有 Jenkins 经验，这条最好写）

---

## 常见问题

**中文乱码？**
命令行执行 `chcp 65001` 再跑。

**`adb` 找不到？**
把 `adb_path` 改成绝对路径。

**设备序列号怎么查？**
`adb devices` 输出第一列就是。

**`--mock` 是干什么的？**
纯演示用的假设备，让你没硬件也能跑通流程。真跑的时候不要加这个参数。

---

## 版本记录

**v1.0**
- 完成分层结构（驱动 / 业务 / 外设 / 配置 / 入口）
- 双重探活 + 软硬分级复位 + 重试上限
- 端到端耗时统计、平均恢复耗时
- 修复：硬复位路径漏记耗时，导致平均值偏低
- 新增 `--mock` 演示模式

### 后续可做（v1.1+）

1. 串口 log 抓取：复位前保存最后 200 行，保留死机现场（`pyserial`）
2. 告警推送：恢复失败时推钉钉/企业微信（`requests`）
3. 多设备并行巡检：`ThreadPoolExecutor`
4. 接 Jenkins：作为流水线前置健康检查
5. `wait_boot` 优化：先检测设备消失再等上线，避免死等满 `boot_timeout`
