# memory — 持久记忆

对应文章的第三个原语。每次 run 都是新会话，连续性靠记忆：run 开始时加载精简基线，
run 结束时把新学到的内容写回磁盘。

## 目录约定

```
data/memory/<user_id>/
├── instructions.md   # 用户长期指令，每次运行全文加载
├── notes/            # 关于用户的笔记，按需读取
├── progress/         # 长任务进度，按需读取
└── messages.jsonl    # 已经告诉过用户的内容，避免重复
```

基线里只放 instructions、notes/progress 的**文件名索引**和最近几条已发送消息；
`memory_read` 按需打开具体文件。

## 核心能力

- `load_baseline()`：生成每次 run 的初始记忆上下文。
- `read()/write()`：安全路径校验、原子写入。
- `record_outgoing()`：记录已发送的消息。
- 只保存“无法再次查到”的信息；外部系统里的东西应保存指针（见系统提示）。

## 扩展点

- 把文件迁到对象存储/数据库：替换 `MemoryStore` 的读写实现。
- 增加 dreaming：离线读取历史 session，合并/清理记忆。
- 增加全文检索：在 `load_baseline` 或新工具中加入 embedding 检索。
