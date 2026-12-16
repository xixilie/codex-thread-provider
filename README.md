# Codex Thread Provider

[中文](#中文) · [English](#english)

## 中文

按会话 ID 或最近更新时间切换本地 Codex 对话保存的 Provider，保留原会话 ID 和消息历史。适用于在官方 `openai` 与第三方 `custom` 之间迁移旧对话。脚本在本地运行，账号登录和 API Key 由 Codex 管理。使用第三方 Provider 前，请在 Codex 中配置对应的 Provider ID。

### 快速开始

```bash
git clone https://github.com/xixilie/codex-thread-provider.git
cd codex-thread-provider
python3 migrate_session_provider.py --help

# 预览最近更新的 5 条未归档 custom 对话
python3 migrate_session_provider.py --from custom --to openai --recent 5

# 从预览中复制要迁移的会话 ID
THREAD_ID=00000000-0000-4000-8000-000000000000
python3 migrate_session_provider.py --from custom --to openai --thread-id "$THREAD_ID"
python3 migrate_session_provider.py --from custom --to openai --thread-id "$THREAD_ID" --apply
```

可重复传入 `--thread-id` 一次迁移多条。切回时，针对相同 ID 交换 `--from` 和 `--to`，重新预览后执行。使用 `--codex-home` 可指定数据目录，默认是 `~/.codex`。

### 工作方式与限制

- 按会话迁移会同步 SQLite 索引、JSONL 分片头，以及该会话的设置记录中的 Provider。写入前会检查 Codex 的会话写锁，并在 Codex 数据目录下的 `backups/` 备份元数据。若目标仍在使用，关闭对应会话再重试。
- 分页历史依赖字节偏移。按会话迁移要求两个 Provider 的序列化长度相同，`custom` 和 `openai` 满足此条件。
- 省略 `--thread-id` 和 `--recent` 会预览全量迁移。旧版全量模式更新分片头和 SQLite，分页会话请使用按会话模式。应用全量迁移或恢复全量备份前，需退出 Codex 客户端并传入 `--confirm-codex-closed`。全量迁移的备份保留数量由 `--keep-backups` 控制。
- 按会话模式使用 POSIX 文件锁，需要 `state_5.sqlite`、`thread-writer-locks` 和本地历史目录。已在 WSL2 与 Codex CLI `0.178.0` 上核验迁移后的元数据。迁移完成后，可重新打开旧对话，发送一条消息验证目标 Provider 能否续聊。
- 会话历史、数据库和备份可能含有真实对话、路径与项目名称。请使用虚构数据提交示例或问题报告。

## English

Change the provider saved for local Codex threads selected by ID or last update time. The original thread IDs and messages are preserved. This is useful when moving existing threads between the built-in `openai` provider and a third-party `custom` provider. The script runs locally. Codex manages sign-in and API keys separately. Configure the corresponding provider ID in Codex before using a third-party provider.

### Quick start

```bash
git clone https://github.com/xixilie/codex-thread-provider.git
cd codex-thread-provider
python3 migrate_session_provider.py --help

# Preview the five most recently updated, unarchived custom threads.
python3 migrate_session_provider.py --from custom --to openai --recent 5

# Copy a thread ID from the preview.
THREAD_ID=00000000-0000-4000-8000-000000000000
python3 migrate_session_provider.py --from custom --to openai --thread-id "$THREAD_ID"
python3 migrate_session_provider.py --from custom --to openai --thread-id "$THREAD_ID" --apply
```

Repeat `--thread-id` to migrate multiple threads. To switch the same threads back, swap `--from` and `--to` and preview the same IDs before applying. Use `--codex-home` to select a data directory. The default is `~/.codex`.

### Behavior and limits

- Selective migration synchronizes the SQLite index, JSONL rollout headers, and the provider field in settings records owned by the thread. It checks Codex writer locks and backs up metadata under `backups/` in the Codex data directory before writing. Close a busy target thread before retrying.
- Paginated history depends on byte offsets. Selective migration requires provider IDs to have equal serialized lengths. `custom` and `openai` meet this requirement.
- Omitting both `--thread-id` and `--recent` previews a bulk migration. The legacy bulk mode updates rollout headers and SQLite. Use selective mode for paginated threads. Close Codex clients and pass `--confirm-codex-closed` before applying a bulk migration or restoring a bulk backup. `--keep-backups` controls bulk backup retention.
- Selective mode uses POSIX file locks and expects `state_5.sqlite`, `thread-writer-locks`, and local history directories. Post-migration metadata was verified on WSL2 with Codex CLI `0.178.0`. Reopen the original thread and send a message to verify continuation with the target provider.
- History files, databases, and backups can contain real messages, paths, and project names. Use synthetic data in public examples and issue reports.
