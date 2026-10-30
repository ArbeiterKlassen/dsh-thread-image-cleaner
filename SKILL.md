---
name: dsh-thread-image-cleaner
description: 清理 DSH 会话里累积的图片引用，解决读图过多导致的请求体过大（413 Payload Too Large / 首字延迟暴涨）与历史图片反复重发。用 DSH 原生 append-only 的 image/offload 事件卸载图片，并可在副本上做墓碑式重写。当用户说"读图太多""图片把上下文撑爆了""413""清理会话里的截图""这个 thread 太贵了只看图就占满"，或需要导出/归档不含图片的会话时使用。Codex 版 codex-thread-image-cleaner 的 DSH 适配版。
---

# DSH Thread Image Cleaner

DSH 每轮请求都会把整个 surface 重发一遍，图片也重发：一次 `read_image` 的 273KiB PNG，之后每一轮都要再付一次。攒上十几张，请求体就能把 provider 撑到 413。

这个技能不改字节、不搬偏移，走 DSH 自带的机制：追加一条 `image/offload` 事件，投影时把命中的图片块标成 `offloaded: true`，模型侧换成占位文本 + 附件只读路径。附件文件留在磁盘上，随时可查。

## 与 Codex 版的根本差异

Codex 版要做等长字节修补（rollout 里 imageView 引用 + SQLite path 两张表），因为 Codex 的 `history_base` 记了字节偏移。**DSH 不需要也不该这么做**：

- 会话日志是 `session.v4.jsonl.zstd`，zstd 多帧串联，每行一个事件，`seq` 从 0 连续；
- 真正的语义层是事件，清理的正规入口是 `image/offload` 事件（`dsh-compaction-image-offload` 包内置）；
- 改写整份日志只适合在**副本**上做（归档/导出），不要在运行中的会话文件上动刀。

## 脚本

都在 `scripts/`，纯 Python 标准库（zstd 用 ctypes 绑 `libzstd`，找不到就回退 `zstd` CLI）。

```bash
# 1. 先看清楚现在有多少图片、每轮在重发多少字节
python scripts/probe_images.py                     # 默认最新会话
python scripts/probe_images.py --session 94811e6d  # id 前缀
python scripts/probe_images.py --json

# 2. 卸载（默认只打印计划，不写文件）
python scripts/offload_images.py --oldest 5        # 最早的 5 张
python scripts/offload_images.py --largest 2       # 最大的 2 张
python scripts/offload_images.py --seq 423         # 指定事件
python scripts/offload_images.py --seq 3 --indexes 1,2   # 只卸该事件里的第 1、2 张

# 3. 真要写：先关掉 DSH 客户端（它拥有 seq 计数器）
python scripts/offload_images.py --oldest 5 --force
# 然后重开该会话，让投影重放
python scripts/verify_images.py                    # 复查：还剩多少要重发、结构是否有效

# 4. 需要日志本身变小（归档/移交）时，改写副本
python scripts/tombstone_images.py --copy C:\Users\deepd\tmp\thread-copy\session.v4.jsonl.zstd
```

退出码：`verify_images.py` 0 干净 / 1 结构有问题 / 2 找不到会话。

## 判读

- `probe_images.py` 里 **retained × bytes** 才是每轮成本；`unique` 只是磁盘占用（去重后）。
- `state=missing` 表示引用的附件已经不在 `attachments/v1/objects/<前2位>/<sha256>`，这种图无法再找回，只能墓碑。
- `verify_images.py` 的 `still sent` 归零才说明这轮的请求真的瘦了。
- 线上会话永远有 `tool/call is in flight` 和 `turn opened ... never ended` 两条 warning，属正常（正在跑的回合）。

## 硬规则

1. **追加 `image/offload` 必须在 DSH 关闭时做**。客户端自己在内存里分配 seq，你插一条它不知道的 seq，后面它写的 seq 会交错。`--allow-running` 只用于副本。
2. **`tombstone_images.py` 只写副本**。它会把 `image` 块换成 `text` 块、丢掉所有 `image/offload`、再把 seq 压成 0..N-1 并重映射 `surfaceOp`/`sourceEventSeqs`/`headerSeq`；这种改法只有在"文件里位置 = seq - baseSeq"被重新建立时才成立。
3. 图片索引是 **`message.content` 里深度优先的第几个 `image` 块**，只在 `user/message` 与 `tool/result` 上可卸载，索引必须严格递增、且不能重复卸载——脚本写入前会按 harness 规则本地复算一遍，不合格直接拒绝。
4. 附件文件永远不删。想真的回收磁盘，自己确认没有会话引用后再手动删 `attachments/v1/objects/...`。

## 已验证的事实（别凭猜）

- `image/offload` 事件形状：`{"type":"image/offload","seq":N,"time":<epoch ms>,"data":{"targets":[{"seq":S,"imageIndexes":[i,...]}]}}`，`data` 只允许 `targets` 一个键。
- 本技能追加的事件已用 **harness 自己的投影代码**（从 `app.asar` 抽出的 `types/projection.js` + `types/project-message.js`）验证：单图、多图（同一事件 3 张）、部分索引（3 张只卸第 1 张）全部正确标记；9 类畸形声明（空 targets / 多键 / 重复 seq / 递减索引 / -0 / 越界索引 / 非 surface 节点 / 非消息事件 / 重复卸载）全部被拒。
- 真实会话实测：本会话 607→938 事件时图片 1 张 273.2KiB；卸载后 `still sent` 归零；墓碑副本同样归零且结构校验通过。

## 失败排查

- `error: ... would be rejected by the harness`：目标 seq 已不在 surface（被压缩替换掉了）或索引算错，用 `probe_images.py` 重新确认。
- 追加成功但重开后图片还在：会话没真正重放（换会话或重启 DSH），或你改的是副本而客户端读的是原文件。
- `zstd: 找不到 libzstd`：装 zstd CLI（`/d/Anaconda/Library/bin/zstd` 已有就可）或确保 `libzstd.dll` 在 PATH。
