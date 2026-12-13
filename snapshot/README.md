# Snapshot · 参数快照

每个快照对应一轮已经完成的 `model.Context`，格式版本为 3.0.0。Snapshot 只处理传入的数据，离线回读不需要本机采集环境或 SQLite。每轮原子发布一个 UUID 目录，目录名必须与清单中的 `snapshot_id` 一致。复制快照时请保留这个目录名。

- `manifest.json` 保存除 `records` 外的 Context 字段，以及快照标识、实验、调度信息、计数和观测文件的 SHA-256。采样时间来自 L2。
- `observations.jsonl` 每行保存一条原始成功或失败读数。`counts.records` 按实例读数计数，`counts.discovered` 按发现的参数 ID 计数，`counts.skipped` 单独统计跳过的请求。

```python
import collection
import snapshot

context = collection.read("linux.cgroup.cpu.max")
path, manifest = snapshot.save(context, experiment="trial")
manifest, restored = snapshot.load_context(path)
```

```sh
python3 -B -m collection capture --experiment trial --id linux.cgroup.cpu.max --id linux.cgroup.cpu.stat
python3 -B -m snapshot verify "$DIRECTORY"
python3 -B -m snapshot compare "$BEFORE" "$AFTER" --id linux.cgroup.cpu.max
```

capture 输出目录路径。退出码 0 表示完整，1 表示部分成功，2 表示命令错误。默认归档父目录为 snapshot/runs。可用 `--store PATH` 指定其他位置。传入 `--memory-db PATH` 会在发布后登记到 [Memory](../memory/README.md)。

原始读数只保存在快照中。发布时，Snapshot 在编码 JSONL 的同时为每行计算字节偏移、长度和 SHA-256。Memory 直接登记这些位置和原始 Context 的索引字段。离线导入可从原文件重新计算位置，无需额外的索引文件。

查询单条或一组读数时，Snapshot 按快照合并定位读取，核对清单摘要与各行校验值。未请求的行不会被逐条校验。检查整个快照请用 `verify`。

`verify` 校验读取结果的结构、观察者身份、实例唯一性、覆盖清单和摘要。离线处理只需要快照文件。比较按参数 ID、主机、启动、作用域及实例对齐。同一实例成功读取且来源、单位和数值类型一致时才比较原始值。缺少对应实例、读取失败、来源变化分别返回 no_matching_observation、reading_unavailable、source_changed。按 ID 比较时，`before_coverage` 和 `after_coverage` 给出该 ID 的请求、发现和跳过证据。

`compare` 的 `counts` 和 `items` 描述实例读数比较。`coverage_counts` 和 `coverage_changes` 另按参数统计覆盖差异，包含跳过、读取失败、未请求、未发现和实例覆盖变化。两轮都没有成功读数时仍可查看这些差异。采样方式、来源或目标筛选条件不同时，还会给出 `selection_change`。
