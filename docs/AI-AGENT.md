# 给 Linux 上的 AI / 自动化用的操作手册

你可以把这台机器（Linux）当成主控，通过 `wl` 直接操作那台 Windows。
不需要图形界面、不需要人在旁边。

## 0. 三条铁律（先读完再动手）

1. **`transport_ok` 为 true 只说明"桥接通了"**，不代表测试通过。
   判定顺序永远是：`transport_ok` → `state` → `error_code` → `exit_code`。
2. **退出码 124 不是失败**。它表示"我等到极限了，任务还在跑，状态未知"。
   这时**不要重跑**，用 `wl job status/logs` 去看。
3. **要重试就先给 `--request-id`**。同一个 id 只会得到同一个任务，
   不会把烧录/重启/串口测试跑第二遍。

## 1. 开工三件事

```bash
wl status            # 隧道 + 代理 + 三车道；'tunnel: OK' 才继续
wl doctor --json     # 版本、可用 shell、超时上限、可访问路径、任务统计
wl version           # 客户端/代理各自版本；不一致会提示（先修再干活）
wl lanes             # 看共享目录里有什么
```

如果 `wl status` 显示 `tunnel: not listening`：**不要循环重试**，报告
"Windows 侧守护未运行"，并提示在 Windows 上双击 `win\start-gui.cmd` 点「启动」。
守护每 10s 自愈一次，等 10~30s 再试一次即可。

### 收工前 10 秒自检（别跳过）

任务结束时问自己一句：**这次有没有"试了很多次才对"的地方？**
有就立刻记，没有就跳过。两条命令足够：

```bash
wl skill nudge                     # 有哪些疑难任务还没写成技能
wl skill new <名称> --summary "..." --command '<实际跑通的那条>'
```

## 2. 技能库 `example/`：先复用，再动手

`~/WinLinuxBridge/example/` 是**给 AI 的技能库**，里面每个子文件夹都是一件
已经跑通过的事（OmniCOM 怎么用、怎么烧录、怎么抓启动日志……）。

**技能是本地资产**：由 AI 在本机创建和维护，**不提交到仓库**，
安装/更新也**不会覆盖或删除** `SKILLS.md` 与已有的技能目录
（只有产品文档 `README.md` 和 `_template/` 会随版本刷新）。

开工前按这个顺序做，别上来就写新脚本：

```bash
ls ~/WinLinuxBridge/example/                   # 1. 有哪些技能
cat ~/WinLinuxBridge/example/README.md         # 2. 规则与拆分原则
cat ~/WinLinuxBridge/example/SKILLS.md         # 3. 技能清单：哪个技能解决哪类问题
cat ~/WinLinuxBridge/example/<skill>/README.md # 4. 只读你要用的那一个
```

- 三个文件分工不同：`README.md` 讲规则，`SKILLS.md` 讲有哪些技能，
  技能的 `README.md` 讲怎么做。**不要**把细节堆进前两个。
- **先查，再写**。已有技能能覆盖 80% 的需求时，改参数复用它；
  不要另起一份几乎一样的脚本。
- 命中技能后，用它 README 里那条"最常用命令"先跑一次，
  确认环境还是好的（端口、工具路径、板子状态都可能变了）。

### 一个技能只讲一件事

技能要**解耦**，否则越长越没人读，改一次影响一片。判据：

| 问题 | 若"是" | 做法 |
| --- | --- | --- |
| 既有"工具怎么用"又有"业务流程"？ | 拆开 | 例：`omnicom-serial`（工具）与 `beken-flash`（流程）分开 |
| 换个芯片/项目还有一半内容能用？ | 拆开 | 平台无关部分独立成技能 |
| 超过 ~120 行还没讲完？ | 想想是不是两个技能 | 过长则复用率低 |

拆分后靠**引用**串起来，而不是复制：

```markdown
前置条件：串口必须由 OmniCOM 独占。
见 `../omnicom-serial/README.md`（open/close 与坑）。
```

参考划分（按需创建，别预先塞满）：

| 技能 | 只回答 | 明确不写 |
| --- | --- | --- |
| `omnicom-serial` | OmniCOM 子命令、开/关端口、读日志、坑 | 烧录参数、镜像地址 |
| `beken-flash` | bk_loader/BKFIL 参数、支持哪些芯片、烧完怎么验 | 串口怎么写读（引用上一条） |
| `boot-log-capture` | reboot 后分段采集、日志拼接、成功判据 | 谁来开串口（引用 `omnicom-serial`） |

### 必须主动沉淀技能

下面任一情况出现，**在收工前**把一个新技能写进 `example/`，
否则下一次还要重新试错：

- 同一件事做了第二遍（同一段命令、同一个脚本改了第二轮）；
- 排查超过 15 分钟才定位（"怎么定位"比结论更值得留下）；
- 结论依赖本机事实（COM 口、工具版本、波特率、单板差异、路径）；
- 你写了临时脚本并跑通了。

**只有你知道有多难**：CLI 看不到你试了几次，所以 `wl run` 会在客观证据出现时
自己提醒你——同一条命令失败 3 次，或单次跑了 5 分钟以上，stderr 会打出：

```
[skill] 这次的 'bk_loader -p' 尝试了 4 次、累计 120s（3 次失败）。
        ...
            wl skill new bk-loader-p
```

看到这段就用它给的命令立刻记，别拖到"下次再说"（拖了一定会忘）。手动查还有哪些
疑难任务没记录：

```bash
wl skill nudge        # 列出"花时间/反复失败但还没写成技能"的任务
```

一条命令生成骨架并登记到清单，不需要手抄模板：

```bash
wl skill new bk-loader --summary "BKFIL 烧录参数与判据" \
  --command 'wl run --shell cmd "bk_loader -p COM3 -b 1500000 fw.bin"'
wl skill list         # 看已经有哪些技能
```

`wl skill new` 已经把六段结构写好并预填了命令，你只需把 `……` 换成真实内容
（尤其是**踩过的坑**）。不要自己 `mkdir` + 抄 `_template`，多一步就容易跳过。

写 `README.md` 的六段：**用途 / 前置条件 / 用法 / 判定标准 / 已知坑 / 验证**。
命令必须是你**实际跑通过**的那一条，去掉令牌和密码。

红线：令牌、密码、私钥不进 `example/`；超过 ~1 MB 的日志、固件、抓包
放 `shared/` 或 `/tmp`；厂商输出原样记录，不要改写；
**不要复制别的技能的内容**，引用路径即可。

## 3. 短命令

```bash
wl version                                  # 客户端与 Windows 代理各自版本
wl run "dir C:\Users"                       # 默认 PowerShell
wl run --shell cmd "ipconfig /all"
wl run --exe ping -- -n 2 127.0.0.1         # 结构化 argv，绕开所有引号层
wl run --json "Get-Date"                    # 完整结构化结果
```

`wl run` 在文本模式下**边跑边打印**：命令还在执行时，新输出就会出现在终端里，
和本地终端一致。输出到达跟随程序本身，不受固定轮询间隔影响——每秒打印一行的
命令就是每秒出现一行，不会忽快忽慢。所以下面这种写法不会再"卡住到超时"：

```bash
wl run --timeout 30 'while (1 -eq 1) { Get-Date -Format "HH:mm:ss"; Start-Sleep -Seconds 1 }'
# 每秒打印一行；30 秒后 agent 杀掉进程树并报告 execution timeout
```

- `--json` / `--output summary` 不能流式（它们要完整记录），
  只在命令结束后一次给出。
- 流式输出保留 Windows 原始行尾（`\r\n`）。要在 Linux 上做文本比较，
  先 `tr -d '\r'`。
- 客户端中途断线/按 Ctrl+C **不会**杀掉 Windows 任务；用
  `wl job status <id>` 继续跟，`wl job cancel <id>` 才终止。

**两侧版本要一致**：`wl version` 会分别打印客户端和 agent 版本，不一致时给
提示。1.4.1 客户端跟 1.4.0 之前的 Windows agent 通信时，agent 不认识
`/job/logs` 的 `follow` 游标协议，只在回包里给单流文本、不给作业状态；客户端
会自动降级成"按游标读输出 + 轮询 `job status`"，并在 stderr 打一行：

```
[winbridge] agent does not support streamed job output; falling back to status
polling (update the Windows side to 1.4.1+)
```

降级后行为是正确的（命令结束就立即返回），只是每条命令多几次往返。看到这行就
在 Windows 侧重跑一次安装器升级 agent，升级后这行消失。

`--exe ... -- args...` 是**首选**写法：路径含空格、单引号、中文、UNC 时不会出错。
`--shell none` 后的多个参数也按 argv 传递，保留空参数、引号和 shell 元字符；
单个完整命令行字符串仍兼容旧调用，由 Windows 原生解析，不经过 shell。
`.cmd` / `.bat` 本身仍需命令解释器；任意数据应优先传给实际的 `.exe`，
不要把设备命令拼进 `--shell cmd` 的脚本文本。

### 3.1 从 Windows 再去连第三台设备（ssh / plink / scp）

常见用法：Linux 上让 AI 通过 `wl` 让 Windows 去 `ssh` 另一台板子。
**交互式 ssh 在这里没有意义**：没有终端，而且它会吃掉后面的任务。

```bash
# 推荐：一次性执行远端命令后退出（不进交互）
wl run --exe ssh -- -T -o BatchMode=yes -o ConnectTimeout=8 \
        user@192.168.1.104 "uname -a"

# cmd 字符串写法也可以，但必须给远端命令，并加 -n（禁止读 stdin）
wl run --shell cmd 'ssh -n -o BatchMode=yes user@192.168.1.104 "uname -a"'
```

要点：

- **一定带远端命令**（`ssh host "cmd"`）。不带就是交互式 shell，
  会一直等输入直到超时被杀。
- 用 `--exe ssh -- ...` 或加 `-n`；两者都让 ssh 不读 stdin，也避开下一个坑。
- **曾经的真故障**：早先 `wl run "ssh host"`（交互式、无 `-n`）会把
  **下一条 `wl run` 的命令送给远端设备执行**——本机该跑的 `dir` 跑到板子上
  变成 `-bash: line 2: cmd: command not found`，客户端却看着像"成功"。
  现在这类命令会被识别并绕开常驻 shell，但**仍应显式写 `-n` 或给远端命令**。
- 需要交互输入（输 yes、密码）的 ssh 在 `wl run` 下**做不到**：
  用密钥 + `BatchMode=yes`，或改用 `plink -pw`（明文风险自负）。
- 要反复下命令的长会话，用 `wl run --no-wait` 起远端脚本，
  再用 `wl job logs` 跟进度；不要指望保持交互会话。

`wl job result` 与 `wl run` 一样传播任务退出码；未结束返回 124，
启动失败返回 126，取消返回 130。`wl batch` 桥接失败返回 125，
等待未完成返回 124，已结束但存在失败步骤返回 1。
`--wait` 包含提交请求与后续轮询的等待时间，耗尽预算不会取消 Windows 任务。

`wl job status <id> --wait S` 同样遵守这条规则：预算耗尽仍在运行则打印
`state is unknown` 并返回 124；不带 `--wait` 的查询是快照，运行中仍返回 0。
`wl job logs` 返回的 `reset` 为 true 时表示游标越过了当前文件长度
（采集上限截断或任务被重建），客户端的 `--since` 已回退到 0 并在 stderr
提示，此时按从头读取处理，不要把它当成数据丢失的错误。

## 4. 长任务（本手册最重要的一节）

```bash
# 1) 给一个稳定的 request-id：网络抖动后重发同一条，不会重复执行
wl run --request-id test-$(date +%Y%m%d-%H%M%S)-mesh --timeout 900 \
       --no-wait "run_mesh_test.ps1"        # 立刻返回 job id
# 2) 之后所有查询都用这个 id，随时可查、可断线重连
wl job status  <id> --json
wl job logs    <id> --since <cursor>        # 用返回的 next 作为下次的 since
wl job result  <id> --output summary        # 摘要：状态/退出码/字节数/sha256/路径
wl job cancel  <id>                         # 只杀这个任务的进程树
```

不要让 `wl run` 一直挂着等：`--no-wait` + 轮询 `job status` 更稳，
重连后还能接着看，不会因为一次网络抖动就丢掉任务。

## 5. 大输出：不要灌进上下文

```bash
wl run --output summary "Get-ChildItem C:\Reports -Recurse | Select-Object -First 500"
wl run --json "..." | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["stdout"]["bytes"], d["stdout"]["path"], d["stdout"]["sha256"])'
```

规则：

- 默认 `text` 模式对超大输出只给 **head + tail + 省略字节数**，全文在
  `stdout_path`，并附 `sha256` 供校验。
- 需要原文时用 **游标**读，不要一次读几十 KB：

```bash
CUR=0
while :; do
  OUT=$(wl job logs "$ID" --since "$CUR" --json)
  printf '%s' "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["text"],end="")'
  CUR=$(printf '%s' "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["next"])')
  DONE=$(printf '%s' "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["eof"])')
  [ "$DONE" = "True" ] && break
done
```

- **不要**擅自改写工具输出的原文（比如 OmniCOM 的 hex 字段）。
  桥接只做"截断/摘要/落盘"，不会把厂商 JSON 中的 `ok:false` 自动转换成
  进程失败；调用方仍需判断厂商的业务结果。
- JSON 中 `stdout/stderr.omitted_bytes` 是摘要省略量；`capture_truncated=true`
  表示磁盘采集触及 32 MB 上限，原始数据已有丢弃，下载文件也不能恢复。
  `truncated` 在任一种截断发生时为 true。文本模式会向 stderr 告警，
  不往 stdout 混入额外诊断；`--output summary` 同样包含两种截断标记。
- 采集上限是原地截断，文件不会出现 NUL 填充，也不会短暂膨胀到上限的数倍：
  并发读取方看到的始终是"至多 32 MB、全为真实输出"的内容。

## 6. 多步与串口互斥

一次提交多步，减少跨桥往返：

```bash
cat > /tmp/plan.json <<'JSON'
{"resource": "serial:COM139", "timeout": 120,
 "steps": [
   {"name": "probe",  "cmd": "echo probe", "shell": "cmd"},
   {"name": "config", "exe": "OmniCOM.exe", "argv": ["cli", "info"]},
   {"name": "run",    "exe": "OmniCOM.exe", "argv": ["cli", "send", "--port", "COM139"]}
 ]}
JSON
wl batch --file /tmp/plan.json
```

- 同一 `resource` 键的任务在 Windows 侧**串行**执行，不会交错。
- 不同串口给不同键（`serial:COM139` / `serial:COM143`）才能并行。
- 观察类任务（读日志）与设备控制任务建议用不同 resource，
  避免观察任务抢走控制权。
- **不要**给 OmniCOM 另开端口或绕过它的 GUI 转发规则。

## 7. GUI 自动化

```bash
wl ps                     # 找目标窗口
wl focus "记事本"
wl key CTRL+N
wl type "hello"
wl shot /tmp/after.png    # 每步之后截图确认
```

## 8. 文件交换

| 方向 | 做法 | 延迟 |
| --- | --- | --- |
| Linux → Windows，立刻 | `wl put ./a.csv shared/to_win/a.csv` | 立即 |
| Linux → Windows，不着急 | `cp ./a.csv ~/WinLinuxBridge/shared/to_win/` | ≤ 30s |
| Windows → Linux，立刻 | `wl get "C:\Users\<you>\a.csv" ./a.csv` | 立即 |
| 读 Windows 目录 | `wl ls .` / `wl ls C:\Users\<you>\Downloads` | 立即 |

相对路径基于 Windows 的 `%USERPROFILE%\WinLinuxBridge`；绝对路径只能在
`%USERPROFILE%` 之内，越界返回 403。

单文件上限 64 MB。`wl put` 在本地先检查大小，`wl get` 的父目录不存在会自动创建。
退出码：`0` 成功，`2` 代理拒绝或本地写入失败，`7` 隧道不可达，`1` 本地前置条件不满足。

## 9. 访问 Windows 本机接口

```bash
wl http http://127.0.0.1:5000/health
wl http http://127.0.0.1:5000/api/items -X POST -d '{"name":"x"}' -H 'Content-Type: application/json'
```

这里 `127.0.0.1` 指的是 **Windows 的回环**，不是 Linux 的。

## 10. 硬性规矩

1. **不要**从 Linux 反向连 Windows 端口；只有隧道这一条路。
2. **不要**把大输出直接打印进上下文——用 `--output summary` 或游标读。
3. **不要**在 Windows 上开新的常驻监听端口。
4. **不要**把令牌、密码写进脚本、日志、共享目录。
5. **不要**用 `wl job cancel` 去"清理"你不确定的进程；它只杀你指定任务的进程树，
   但误取消会让别人正在跑的测试失败。
6. 遇到 `wl: cannot reach ... 127.0.0.1:18080`：
   - `wl status` 看隧道；
   - 等 30s（Windows 自愈）；
   - 仍失败就上报，不要盲目重跑任务。

## 11. 自检

```bash
~/WinLinuxBridge/tools/verify.sh          # 布局 + 链路
~/WinLinuxBridge/tools/verify_jobs.sh     # 超时语义/去重/游标/批处理
~/WinLinuxBridge/tools/verify_cancel.sh   # 取消隔离性
python3 ~/WinLinuxBridge/tools/test_bridge_jobs.py -v  # 无隧道回归；Windows 上另测真实进程
```

输出里 `[FAIL]` 为 0 才继续做正事。
