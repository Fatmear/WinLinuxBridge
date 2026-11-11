# 技能清单（本地资产）

> 本文件由 **AI 在本机维护**。安装/更新**不会覆盖或删除**它，
> 也不提交到仓库。产品文档是 `README.md`，规则与拆分原则在那里。

## 怎么加一行

```bash
cp -r ~/WinLinuxBridge/example/_template ~/WinLinuxBridge/example/<skill>
vim ~/WinLinuxBridge/example/<skill>/README.md   # 六段：用途/前置/用法/判据/坑/验证
vim ~/WinLinuxBridge/example/SKILLS.md           # 在下面的表里加一行
```

一行只写**它解决什么问题**，细节写进该技能的 `README.md`。
一个技能只讲一件事；讲两件事就拆成两个技能，用路径互相引用。

## 清单

| 技能 | 单一职责（只解决这一件事） | 什么时候读它 |
| --- | --- | --- |
| _（还没有技能）_ | 按 `_template` 新建一个 | — |
