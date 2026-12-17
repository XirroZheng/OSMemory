# Snapshot · 单轮事实与物理日志

每个 `model.Context` 对应一个不可变快照。保留原始读数顺序、类型、时间、实例与定位信息、来源、错误、跳过、选择范围和采样元数据。快照内的 `partial` 表示本轮采集不完整，仍可完整保存和回放。归档不补值，也不重新发现目标。

## 使用

```python
import snapshot

sid, manifest = snapshot.save(context, store=root, experiment="trial")
saved_manifest, restored = snapshot.load_context(sid, store=root)
```

`root` 默认是项目下的 `snapshot/runs/`。常规录制走 [Memory](../memory/README.md) 的 `record`，便于批量更新索引。这里的独立读写同样使用提交日志，不需要额外导入。命令行接受快照 ID。

```bash
python3 -B -m snapshot verify "$SID" --store "$ROOT"
python3 -B -m snapshot compare "$BEFORE" "$AFTER" --id linux.cgroup.cpu.max --store "$ROOT"
```

## 格式与提交

借鉴 [Loom（SOSP 2025）](https://people.csail.mit.edu/tatbul/publications/loom_sosp25.pdf) 将追加日志与稀疏索引分开的设计。这里的持久化单位是完整的一轮 Context，只有派生索引按块延迟更新。

- `store.py` 校验 Context、目标覆盖和 JSON 无损往返。多 cgroup 采集时，明确指定的 ID 和包含前缀展开的字段在每个已绑定目标上应有读数或读取错误。整项跳过沿用 L2 的表示。没有指定 ID 或包含前缀时，允许每个实例具有不同的字段，即使后续轮次复用了初次发现的名称。
- 每帧由固定头、zlib 压缩的完整清单与读数、SHA-256、帧长度和结束标记组成。头中有格式版本、UUID、压缩前后长度。任何一帧都不依赖上轮取值。读回校验摘要、长度、清单身份、Context 约束和统计计数。
- `log.py` 在 `segments/` 下按实验、主机和启动周期隔离日志流。达到 512 帧、下一帧将超过 32 MiB 或段已打开一小时，下一次追加时换段。单个超大帧独占一段，始终整帧写入。
- 使用 Linux 目录锁协调本机进程。先同步数据文件，新段还要同步目录项。然后写入带校验的临时提交目录文件，经同步、原子替换与目录同步发布 `catalog`，并更新独立的 `catalog.copy`。两份完成后才确认写入。已确认帧不会等待索引攒满。段内按帧顺序累积校验链，重建时核验整段。
- 生命周期由 Memory 决定。物理清理时只复制混合段中的保留帧，原样保留快照 ID 和字节。原子发布新目录后才回收旧段。中断可能留下孤立文件，后续 `memory sync` 回收。

## 恢复边界

只读操作忽略已提交末尾之后的内容。下次追加同一段或执行 `sync` 会截去未提交尾部。主目录文件缺失或校验失败时使用副本，`sync` 修复副本。提交范围内损坏、缺段或两份目录同时失效会报错，禁止按文件大小猜测提交边界。重建索引无法修复原始观测的物理损坏。备份时暂停写入并一起复制两份提交目录和全部 `.seg`，`.idx` 可省略。

v2 采用新的归档格式和 ID 接口，不会导入或改写旧的单快照目录。建议为新实验选择独立根目录。
