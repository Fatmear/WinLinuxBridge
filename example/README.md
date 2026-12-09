# example/ — AI 技能库

`example/` 是 **AI 自己积累的技能库**：把"已经跑通过一次"的做法固化成技能，
下次同类任务直接复用，不重复造轮子。

## 目录里谁归谁

| 文件 | 归属 | 安装/更新时 |
| --- | --- | --- |
| `README.md`（本文件） | 产品文档 | **会被更新**（改进说明用） |
| `_template/` | 产品骨架 | 缺失才补，不覆盖已有 |
| `SKILLS.md` | **本地资产** | **永不覆盖、永不删除** |
| `<skill>/` 其他目录 | **本地资产** | **永不覆盖、永不删除** |

所以：**你在这里写的技能和清单，产品升级不会动。**
（`README.md` 是有意例外的产品文档，别把自己的笔记写在它里面。）

技能也**不提交到仓库**：仓库只保留本文件、`_template/` 和 `SKILLS.md` 的空壳。

```gitignore
example/*
!example/README.md
!example/SKILLS.md
!example/_template/
```

## 怎么用（AI 每次开工都做）

```bash
ls ~/WinLinuxBridge/example/                   # 1. 有哪些技能
cat ~/WinLinuxBridge/example/README.md         # 2. 本文件：规则与原则
cat ~/WinLinuxBridge/example/SKILLS.md         # 3. 技能清单：哪个技能解决哪类问题
cat ~/WinLinuxBridge/example/<skill>/README.md # 4. 只读你要用的那一个
```

- 本文件讲**规则**，`SKILLS.md` 讲**有哪些技能**，技能的 `README.md` 讲**怎么做**。
- **先查再写**：已有技能能覆盖需求就改参数复用，别另起一份几乎一样的脚本。
- 命中技能后，先跑一遍它 README 里的"最常用命令"，确认环境还正常
  （端口、工具路径、板子状态都可能变了）。

## 怎么记（一条命令，别手抄模板）

**只有你知道这次有多难**——CLI 看不到你试了几次。所以：

```bash
wl skill nudge        # 列出"花时间/反复失败但还没写成技能"的任务
wl skill new <名称> --summary "一句话说明它解决什么" \
  --command '<你实际跑通的那条命令>'
wl skill list         # 已经有哪些技能
```

`wl skill new` 会建好目录、写好六段骨架、把命令填进「用法」，并自动在
`SKILLS.md` 登记一行。你只需要把 `……` 换成真实内容（尤其是**踩过的坑**）。

此外，当你同一条命令失败 3 次、或单次跑超 5 分钟，`wl run` 会在 stderr
自己提醒你该沉淀了——看到就立刻记，别拖。

## 一个技能只讲一件事

技能要**解耦**，否则越长越没人读，改一次影响一片。写之前自问：

| 问题 | 若"是" | 做法 |
| --- | --- | --- |
| 既有"工具怎么用"又有"业务流程"？ | 拆开 | 例：`omnicom-serial`（工具）与 `beken-flash`（流程）分开 |
| 换个芯片/项目，还有一半内容能用？ | 拆开 | 平台无关部分独立成技能 |
| 换了团队/产品线还成立？ | 拆开 | 公共操作独立成技能 |
| 超过 ~120 行还没讲完？ | 先想想是不是两个技能 | 太长则复用率低 |

拆分后靠**引用**串起来，而不是复制：

```markdown
前置条件：串口必须由 OmniCOM 独占。
见 `../omnicom-serial/README.md`（open/close 与坑）。
```

参考划分（按需创建，别预先塞满）:

| 例子 | 只回答 | 明确不写 |
| --- | --- | --- |
| `omnicom-serial` | OmniCOM 有哪些子命令、端口怎么开、日志怎么读、坑在哪 | 烧录参数、镜像地址 |
| `beken-flash` | bk_loader/BKFIL 怎么调、支持哪些芯片、`-p/-b/-s/-i/-c` 含义 | 串口怎么读写（引用上一条） |
| `boot-log-capture` | reboot 后怎么分段采集不掉帧、日志怎么拼、什么算成功 | 谁来开串口（引用 `omnicom-serial`） |

## 目录约定

```
example/<skill>/
├── README.md       必须有：用途 / 前置条件 / 用法 / 判定标准 / 已知坑 / 验证
├── <entry>.py|sh   入口脚本（可选）：只依赖标准库 + wl，参数自解释
└── notes.md        可选：更长的事实（寄存器、厂商参数、日志关键字）
```

`README.md` 的六段（缺了就等于没沉淀）：

1. **用途**：一句话说明它只解决什么，以及**不解决**什么（给出别的技能路径）。
2. **前置条件**：工具路径与版本、端口号、谁必须先完成、板子状态。
3. **用法**：可直接复制的命令行，含默认参数含义。
4. **判定标准**：什么算成功、什么算失败、超时怎么处理。
5. **已知坑**：踩过一次就写下来（版本差异、独占、编码、路径）。
6. **验证**：证明这个技能当前还能用的最小命令。

## 什么时候必须新建技能

出现下面任一情况，**在收工前**沉淀成一个技能：

- 同一件事做了第二遍（同一段命令、同一个脚本改了两轮）；
- 排查超过 15 分钟才定位（"怎么定位"比结论更值钱）；
- 结论依赖本机事实（COM 口、工具版本、波特率、单板差异、路径）；
- 你写了临时脚本并跑通了。

```bash
ls ~/WinLinuxBridge/example/                        # 先搜，避免重复
cp -r ~/WinLinuxBridge/example/_template ~/WinLinuxBridge/example/<skill>
vim ~/WinLinuxBridge/example/<skill>/README.md      # 按六段写
vim ~/WinLinuxBridge/example/SKILLS.md              # 清单加一行
```

## 红线

- **不写秘密**：令牌、密码、私钥不进 `example/`（令牌的家是 `config/bridge.env`）。
- **不写大文件**：>1 MB 的日志、固件、抓包放 `shared/` 或 `/tmp`。
- **不改写厂商输出**：原样记录关键字，方便下次精确 grep。
- **不复制别的技能**：引用路径即可，复制会产生两份互相矛盾的真相。
- **不跳过验证**：README 里的命令必须是你**实际跑通过**的那一条。

## 相关文档

- 桥接怎么用：`~/WinLinuxBridge/docs/AI-AGENT.md`
- 安装与配置：`~/WinLinuxBridge/docs/USAGE.md`
- 自检：`~/WinLinuxBridge/tools/verify.sh`
