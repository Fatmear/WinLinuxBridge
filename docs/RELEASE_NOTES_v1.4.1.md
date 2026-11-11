# WinLinuxBridge v1.4.1

发布日期：2026-11-11。重点：命令响应变快、输出实时可见、AI 技能库。

## 一句话

`wl run` 从「启动一个解释器慢慢跑」变成「把命令交给常驻 shell」，
端到端从 ~500 ms 降到 ~150 ms，并且输出边跑边打印、到达节奏跟随程序本身。

## 性能

实测（本机，Windows 10/11）：

| 场景 | 1.4.0 | 1.4.1 |
| --- | --- | --- |
| `wl run 'Get-Date'` | ~700 ms | **~145 ms** |
| `wl run --shell cmd 'echo hi'` | ~375 ms | **~150 ms** |
| 单次请求往返 | ~105 ms | **~4 ms** |
| 每秒打印一行的命令 | 0~400 ms 随机抖动 | 稳定 ≈1 s |

### 常驻 shell

Windows 上启动解释器比执行命令本身贵得多（cmd ~110 ms、PowerShell ~370 ms，
本机连 `where.exe` 都要 ~190 ms）。代理现在在启动时拉起一个 cmd 与一个
PowerShell 并保持常驻，命令通过 stdin 送进去：

```
cmd:        120 ms  -> 16 ms
powershell: 390 ms  -> 1.5 ms
```

预热命令在代理启动时执行，所以**用户的第一个命令就已经变快**。

行为上的保守约束（都可以验证）：

| 场景 | 行为 |
| --- | --- |
| `exit` / `set` / `cd` | 每条命令仍以嵌套 `cmd /c` 执行，状态不会泄漏到下一条 |
| shell 被长任务占用 | 退回正常 spawn，不排队（否则「快」会变成「更慢」） |
| 命令超时 | `taskkill /T` 杀**整个进程树** |
| 命令含 `%`（cmd） | 不走常驻路径（喂给 `cmd /K` 的文本按批处理解析，`%i`/`%var%` 语义不同） |
| 自带 stdin / cwd / env / 显式 exe | 一律正常 spawn |

关闭方式：设置环境变量 `WL_WARM_SHELLS=0`（代理启动时读取）。

### 网络与客户端

- 服务端关闭 Nagle 并整段下发响应，客户端设 `TCP_NODELAY` 并复用连接。
  修掉了每条请求都踩两次「Nagle + 延迟 ACK」的问题。
- 客户端改用裸 socket 直连回环，去掉 `http.client` 导入（约 48 ms）。
- 客户端以 `-S -B` 启动，纯标准库、不在交付目录写字节码缓存。
- 完成任务的文件只读一次就同时得出大小与摘要；`request_id` 映射改为内存缓存。

## 输出实时可见

1.4.0 的 `wl run` 要等命令结束才打印，`while (1 -eq 1)` 这类命令看起来像卡死。
现在文本模式**边跑边打印**。

到达节奏也修了：原先客户端「取一次日志 → 等最多 400 ms → 再取」，
一行输出如果刚好错过一次取，就要等整个 tick，于是每秒打印一行的命令
看起来忽快忽慢。现在 `/job/logs` 支持字节游标并同时返回新输出与任务状态，
**输出增长或状态变化时立即返回**，节奏跟随程序本身。

实测每秒一行的命令：间隔 970~1101 ms（spread 131 ms）。

`--json` / `--output summary` 不流式（它们需要完整记录），结束后一次给出。

## AI 技能库 `example/`

交付目录下新增 `example/`，给 AI 代理沉淀经验：

```
example/
├── README.md        产品文档：规则、拆分原则、怎么加技能
├── SKILLS.md        技能清单（本地资产，永不覆盖）
├── _template/       新建技能的骨架
└── <skill>/         技能：README.md + 入口脚本
```

- **一个技能只讲一件事**（一个工具 / 一个动作 / 一个平台）。既讲「工具怎么用」
  又讲「业务流程」就拆成两个技能，用路径互相引用，不复制内容。
- 每个技能 `README.md` 写六段：用途 / 前置条件 / 用法 / 判定标准 / 已知坑 / 验证。
- **技能是本地资产**：不提交到仓库（`.gitignore` 已排除），打包不会收进发布包，
  安装与更新**不会覆盖或删除** `SKILLS.md` 与已有技能目录 —— 只有产品文档
  `README.md` 和 `_template/` 会随版本刷新。
- `docs/AI-AGENT.md` 现在明确要求：先查已有技能再动手；同一件事做了第二遍、
  排查超过 15 分钟、结论依赖本机事实时，收工前必须沉淀成技能。

## 新增命令

```bash
wl version            # 客户端与 Windows 代理各自版本；不一致会提示
wl --version | wl -V  # 同上
```

## 修复

- 常驻 shell 被占用时，错误信息被当成命令输出返回（`[winbridge] warm shell busy`
  并以退出码 0 结束）。并发执行两个命令时第二个会静默返回假输出。现在这种情况
  与「shell 不可用」一样回退到正常 spawn。
- 命令超时后 2 秒的预算实际要 29 秒才返回：只杀 shell 时子进程仍占着继承的管道。
  改为杀整棵进程树。
- 本地读端关闭（Ctrl+C、`| head`）时客户端以 `BrokenPipeError` 崩溃。现在停止打印、
  继续跟踪任务，并仍报告真实状态与退出码。
- 常驻路径的输出原本只在命令结束后写入，会悄悄丢掉实时输出。改为逐行落盘。

## 下载与安装

- 下载本 Release 附件 `WinLinuxBridge-1.4.1.zip` 与 `SHA256SUMS.txt`。
- **使用完整发布包**，不要用 GitHub 自动生成的 Source code 压缩包：
  后者不含便携运行时与供应商二进制。
- Windows 完整解压后双击 `win\start-gui.vbs` 打开控制面板，不弹命令行窗口。
- 填写 Linux SSH 信息，确认主机指纹，点「安装并启动」。安装器可自动上传交付目录。
- Linux 交付目录放在 SSH 登录用户家目录 `~/WinLinuxBridge`，不是 `/root`，不需要 root。

Windows 校验：

```powershell
Get-FileHash .\WinLinuxBridge-1.4.1.zip -Algorithm SHA256
```

Linux 校验与解压：

```bash
sha256sum -c SHA256SUMS.txt
unzip WinLinuxBridge-1.4.1.zip -d ~
```

## 升级说明

1. 完整解压 `1.4.1`，**保留**用户目录下的 `.winlinuxbridge` 状态与 `.ssh` 密钥，
   不要删除任务记录或令牌。
2. 双击 `win\start-gui.vbs`，重新执行「安装并启动」以刷新程序、自启动记录与看门狗入口。
   已配置密钥时可用：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File win\install-win.ps1 -NonInteractive -SkipKeys
```

3. Linux 侧重新打开 shell 后执行 `wl version` 确认两端都是 `1.4.1`，
   而不只是目录里的版本文件变了。
4. 已有 `example/SKILLS.md` 与技能目录会被保留，不会被本次升级覆盖。
5. 若之前用 `WL_WARM_SHELLS=0` 之类变量调试过，请确认环境变量未残留在代理进程上。

## 已知限制

- 截图与桌面控制依赖已登录、未锁定的 Windows 交互会话。
- 登录自启动需要用户登录；看门狗注册权限不足时安装器会明确提示，登录启动项仍可使用。
- 常驻 shell 只覆盖 `cmd` 与 `powershell` 两条路径；`--exe`、自带 stdin/cwd/env、
  以及含 `%` 的 cmd 命令仍按原方式启动进程，延迟特征是 1.4.0 的水平。
- 本机进程创建受安全软件影响明显（连 `where.exe` 都要 ~190 ms）。若该问题排除，
  常驻 shell 的收益会更明显。
- 自动同步仍是周期扫描，较大文件建议用显式 `wl put` / `wl get`。
- 客户端等待超时仍不等于任务执行失败；应按持久化任务标识继续查询。

完整历史见 [CHANGELOG.md](../CHANGELOG.md)，操作说明见 [docs/USAGE.md](USAGE.md)。
项目采用 MIT 许可证；便携组件的许可证随包提供。
