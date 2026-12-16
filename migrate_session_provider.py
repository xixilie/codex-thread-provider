#!/usr/bin/env python3
"""Safely reassign locally stored Codex sessions to another model provider.

Codex stores the provider in both the JSONL session metadata and the local
SQLite thread index.  This utility keeps those two locations in sync.
It previews by default.  Use --thread-id or --recent for a selective migration.
Close all Codex clients before applying a bulk migration or restoring its backup.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable


SESSION_DIRECTORIES = ("sessions", "archived_sessions")
DATABASE_NAME = "state_5.sqlite"


@dataclass(frozen=True)
class ProviderEdit:
    offset: int
    before: bytes
    after: bytes


@dataclass
class RolloutMigration:
    path: Path
    size: int
    first_line: bytes
    edits: list[ProviderEdit]


def fail(message: str) -> None:
    print(f"错误: {message}", file=sys.stderr)
    raise SystemExit(2)


def parse_providers(value: str) -> set[str]:
    providers = {item.strip() for item in value.split(",") if item.strip()}
    if not providers:
        fail("--from 至少需要一个 Provider 名称")
    return providers


def iter_sessions(codex_home: Path) -> Iterable[Path]:
    for directory in SESSION_DIRECTORIES:
        root = codex_home / directory
        if root.exists():
            yield from root.rglob("*.jsonl")


def read_session_provider(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            first_line = handle.readline()
        record = json.loads(first_line)
        if record.get("type") != "session_meta":
            return None
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return None
        provider = payload.get("model_provider")
        return provider if isinstance(provider, str) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def session_provider_counts(paths: Iterable[Path]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for path in paths:
        provider = read_session_provider(path)
        if provider:
            counts[provider] += 1
    return counts


def database_provider_counts(database: Path) -> Counter[str]:
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
        if "model_provider" not in columns:
            fail(f"{database} 的 threads 表不含 model_provider 字段")
        return Counter(
            provider
            for provider, in connection.execute(
                "SELECT model_provider FROM threads WHERE model_provider IS NOT NULL"
            )
        )


def print_counts(label: str, counts: Counter[str]) -> None:
    values = ", ".join(f"{provider}={count}" for provider, count in sorted(counts.items()))
    print(f"{label}: {values or '无'}")


def make_backup(codex_home: Path, session_paths: list[Path], database: Path) -> Path:
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_root = codex_home / "backups" / f"provider-migration-{timestamp}"
    session_root = backup_root / "sessions"
    session_root.mkdir(parents=True)

    manifest: dict[str, object] = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "codex_home": str(codex_home),
        "database": DATABASE_NAME,
        "session_files": [],
    }
    for source in session_paths:
        relative = source.relative_to(codex_home)
        destination = session_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        manifest["session_files"].append(str(relative))

    # sqlite backup() produces a consistent copy even when the source has a WAL.
    with sqlite3.connect(database) as source_connection:
        with sqlite3.connect(backup_root / DATABASE_NAME) as destination_connection:
            source_connection.backup(destination_connection)
    for suffix in ("-wal", "-shm"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, backup_root / sidecar.name)

    (backup_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return backup_root


def prune_migration_backups(codex_home: Path, current_backup: Path, keep: int) -> list[Path]:
    backup_directory = codex_home / "backups"
    candidates = sorted(
        (
            path
            for path in backup_directory.glob("provider-migration-*")
            if path.is_dir() and (path / "manifest.json").is_file()
        ),
        reverse=True,
    )
    keepers = [current_backup]
    additional_keepers = [path for path in candidates if path != current_backup][: max(0, keep - 1)]
    keepers.extend(additional_keepers)
    keeper_paths = {path.resolve() for path in keepers}
    removed: list[Path] = []
    for path in candidates:
        if path.resolve() in keeper_paths:
            continue
        shutil.rmtree(path)
        removed.append(path)
    return removed


def update_session(path: Path, target_provider: str) -> None:
    contents = path.read_text(encoding="utf-8")
    first_line, separator, remaining = contents.partition("\n")
    record = json.loads(first_line)
    record["payload"]["model_provider"] = target_provider
    replacement = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    temporary = path.with_name(path.name + ".provider-migration.tmp")
    temporary.write_text(replacement + (separator + remaining if separator else ""), encoding="utf-8")
    os.chmod(temporary, path.stat().st_mode)
    os.replace(temporary, path)


def verify_database(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        result = connection.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        fail(f"SQLite 完整性校验失败: {result}")


def restore(codex_home: Path, backup_root: Path) -> None:
    manifest_path = backup_root / "manifest.json"
    if not manifest_path.is_file():
        fail(f"备份目录中没有 manifest.json: {backup_root}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    session_files = manifest.get("session_files")
    if not isinstance(session_files, list) or not all(isinstance(item, str) for item in session_files):
        fail("备份清单格式无效")

    database_backup = backup_root / DATABASE_NAME
    if not database_backup.is_file():
        fail("备份中没有 SQLite 数据库")
    for relative in session_files:
        source = backup_root / "sessions" / relative
        destination = codex_home / relative
        if not source.is_file():
            fail(f"备份缺少会话文件: {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    shutil.copy2(database_backup, codex_home / DATABASE_NAME)
    for suffix in ("-wal", "-shm"):
        sidecar = codex_home / f"{DATABASE_NAME}{suffix}"
        if sidecar.exists():
            sidecar.unlink()
    verify_database(codex_home / DATABASE_NAME)
    print(f"已恢复 {len(session_files)} 个会话文件和 SQLite 索引。")


def select_threads(connection, thread_ids, recent, sources) -> list[sqlite3.Row]:
    connection.row_factory = sqlite3.Row
    columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
    title = "COALESCE(NULLIF(name, ''), title)" if "name" in columns else "title"
    updated = "COALESCE(updated_at_ms, updated_at * 1000)" if "updated_at_ms" in columns else "updated_at"
    keys = tuple(dict.fromkeys(thread_ids or sorted(sources)))
    placeholders = ", ".join("?" for _ in keys)
    query = f"SELECT id, rollout_path, model_provider, {title} AS label FROM threads"
    if thread_ids:
        rows = connection.execute(f"{query} WHERE id IN ({placeholders}) ORDER BY {updated} DESC, id DESC", keys).fetchall()
        missing = set(keys) - {row["id"] for row in rows}
        if missing:
            fail(f"SQLite 找不到会话: {', '.join(sorted(missing))}")
        return rows
    return connection.execute(
        f"{query} WHERE archived = 0 AND model_provider IN ({placeholders}) ORDER BY {updated} DESC, id DESC LIMIT ?",
        (*keys, recent),
    ).fetchall()


def provider_edit(raw, record, fields, offset, sources, target, path) -> ProviderEdit | None:
    container = record
    for field in fields[:-1]:
        container = container[field]
    key = fields[-1]
    previous = container[key]
    if previous == target:
        return None
    if previous not in sources:
        fail(f"{path} 中的 {key} 是 {previous!r}，超出指定来源范围")

    pattern = rb'"' + key.encode() + rb'"\s*:\s*("(?:[^"\\]|\\.)*")'
    matches = list(re.finditer(pattern, raw))
    if len(matches) != 1:
        fail(f"无法定位 {path} 中唯一的 {key} 字段")
    match = matches[0]
    before = match.group(1)
    after = json.dumps(target, ensure_ascii=False).encode()
    if len(before) != len(after):
        fail(f"{previous!r} 和 {target!r} 的序列化长度不同，按会话迁移必须保留历史字节偏移")
    start, end = match.span(1)
    container[key] = target
    if json.loads(raw[:start] + after + raw[end:]) != record:
        fail(f"替换会改变 {path} 中的其他字段")
    return ProviderEdit(offset + start, before, after)


def rollout_edits(stream: BinaryIO, path, header, thread_id, sources, target) -> list[ProviderEdit]:
    first = provider_edit(header, json.loads(header), ("payload", "model_provider"), 0, sources, target, path)
    edits = [first] if first else []
    offset = len(header)
    for raw in stream:
        if b'"thread_settings_applied"' in raw and b'"model_provider_id"' in raw:
            record = json.loads(raw)
            payload = record.get("payload", {})
            if record.get("type") == "event_msg" and payload.get("type") == "thread_settings_applied" and payload.get("thread_id") == thread_id:
                edit = provider_edit(raw, record, ("payload", "thread_settings", "model_provider_id"), offset, sources, target, path)
                if edit:
                    edits.append(edit)
        offset += len(raw)
    return edits


def plan_rollouts(codex_home, rows, sources, target) -> dict[str, list[RolloutMigration]]:
    plan = {row["id"]: [] for row in rows}
    for path in sorted(iter_sessions(codex_home)):
        if not any(thread_id in path.name for thread_id in plan):
            continue
        with path.open("rb") as stream:
            first = stream.readline()
            record = json.loads(first)
            thread_id = record.get("payload", {}).get("id")
            if record.get("type") != "session_meta" or thread_id not in plan:
                continue
            edits = rollout_edits(stream, path, first, thread_id, sources, target)
            plan[thread_id].append(RolloutMigration(path, os.fstat(stream.fileno()).st_size, first, edits))
    for row in rows:
        paths = {rollout.path for rollout in plan[row["id"]]}
        if not row["rollout_path"] or Path(row["rollout_path"]) not in paths:
            fail(f"未找到会话 {row['id']} 对应的 SQLite 主分片")
    return plan


def write_rollout(rollout: RolloutMigration, *, rollback: bool = False) -> None:
    with rollout.path.open("r+b", buffering=0) as stream:
        for edit in rollout.edits:
            stream.seek(edit.offset)
            value = edit.before if rollback else edit.after
            if stream.write(value) != len(value):
                raise OSError(f"写入不完整: {rollout.path}")
        os.fsync(stream.fileno())
        for edit in rollout.edits:
            stream.seek(edit.offset)
            expected = edit.before if rollback else edit.after
            if stream.read(len(expected)) != expected:
                raise OSError(f"写入验证失败: {rollout.path}@{edit.offset}")
        if os.fstat(stream.fileno()).st_size != rollout.size:
            raise OSError(f"分片文件长度发生变化: {rollout.path}")


def backup_thread(directory, timestamp, row, rollouts) -> Path:
    path = directory / f"session-provider-{row['id']}-{timestamp}.json"
    snapshot = {
        "thread_id": row["id"],
        "database_provider": row["model_provider"],
        "original_first_lines": {str(rollout.path): rollout.first_line.decode() for rollout in rollouts},
        "provider_edits": {
            str(rollout.path): [
                {"offset": edit.offset, "before": edit.before.decode(), "after": edit.after.decode()}
                for edit in rollout.edits
            ]
            for rollout in rollouts if rollout.edits
        },
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(snapshot, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path


def migrate_selection(codex_home, database, args, sources, target) -> None:
    import fcntl
    from contextlib import ExitStack, closing

    with ExitStack() as stack:
        if args.apply:
            locks = codex_home / "thread-writer-locks"
            coordination = stack.enter_context((locks / ".coordination.lock").open("r+b"))
            try:
                fcntl.flock(coordination, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fail("Codex 正在协调会话写入，稍后重试")
        mode = "rw" if args.apply else "ro"
        connection = stack.enter_context(closing(sqlite3.connect(f"{database.as_uri()}?mode={mode}", uri=True)))
        if args.apply:
            connection.execute("BEGIN IMMEDIATE")

        rows = select_threads(connection, args.thread_id, args.recent, sources)
        for row in rows:
            thread_id = row["id"]
            if row["model_provider"] not in sources | {target}:
                fail(f"会话 {thread_id} 的 SQLite Provider 是 {row['model_provider']!r}，超出指定来源范围")
            if args.apply and (locks / f"{thread_id}.lock").exists():
                fail(f"会话 {thread_id} 正在使用，关闭该会话后重试")

        plan = plan_rollouts(codex_home, rows, sources, target)
        changed = []
        for row in rows:
            rollouts = plan[row["id"]]
            count = sum(len(rollout.edits) for rollout in rollouts)
            title = " ".join((row["label"] or "").split())[:120]
            print(f"{row['id']} | {row['model_provider']} -> {target} | {len(rollouts)} 个分片，{count} 处 Provider 字段 | {title}")
            if count or row["model_provider"] != target:
                changed.append(row)
        if not args.apply or not changed:
            print("预览完成，未写入文件。" if not args.apply else "选定会话已同步到目标 Provider。")
            return

        directory = codex_home / "backups"
        timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        for row in changed:
            backup_thread(directory, timestamp, row, plan[row["id"]])
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

        written = []
        try:
            for row in changed:
                for rollout in plan[row["id"]]:
                    if rollout.edits:
                        written.append(rollout)
                        write_rollout(rollout)
                connection.execute("UPDATE threads SET model_provider = ? WHERE id = ?", (target, row["id"]))
                actual = connection.execute("SELECT model_provider FROM threads WHERE id = ?", (row["id"],)).fetchone()
                if actual[0] != target:
                    raise RuntimeError(f"SQLite Provider 校验失败: {row['id']}")
            connection.commit()
        except BaseException:
            connection.rollback()
            for rollout in reversed(written):
                write_rollout(rollout, rollback=True)
            raise
        print(f"迁移完成: {len(changed)} 条会话，修改 {len(written)} 个分片。备份: {directory}/session-provider-*-{timestamp}.json")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--to", help="迁移后的 Provider 名称，例如 custom")
    parser.add_argument("--from", dest="source", help="来源 Provider，多个值用逗号分隔")
    parser.add_argument("--apply", action="store_true", help="执行迁移；默认仅预览")
    parser.add_argument(
        "--confirm-codex-closed",
        action="store_true",
        help="全量迁移或全量恢复前确认已完全退出 VS Code 和 Codex",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--thread-id", action="append", help="按会话 ID 迁移，可重复指定")
    selection.add_argument("--recent", type=int, help="从来源 Provider 中按更新时间选最近 N 条未归档会话")
    selection.add_argument("--restore", type=Path, help="从全量迁移的备份目录恢复")
    parser.add_argument(
        "--keep-backups",
        type=int,
        default=1,
        help="迁移成功后保留的 provider 迁移备份数，默认 1",
    )
    parser.add_argument(
        "--codex-home", type=Path, default=Path.home() / ".codex", help="Codex 数据目录"
    )
    args = parser.parse_args()
    codex_home = args.codex_home.expanduser().resolve()
    database = codex_home / DATABASE_NAME
    if not database.is_file():
        fail(f"找不到数据库: {database}")
    if args.keep_backups < 1:
        fail("--keep-backups 必须至少为 1")

    if args.restore:
        if not args.confirm_codex_closed:
            fail("恢复前请退出 VS Code/Codex，并加 --confirm-codex-closed")
        restore(codex_home, args.restore.expanduser().resolve())
        return

    if not args.to or not args.source:
        fail("迁移需要同时指定 --from 和 --to")
    target_provider = args.to.strip()
    source_providers = parse_providers(args.source)
    if not target_provider:
        fail("--to 不能为空")
    if target_provider in source_providers:
        fail("目标 Provider 不应包含在 --from 中")
    if args.recent is not None and args.recent < 1:
        fail("--recent 必须至少为 1")
    if args.thread_id or args.recent is not None:
        migrate_selection(codex_home, database, args, source_providers, target_provider)
        return

    paths = list(iter_sessions(codex_home))
    selected_paths = [path for path in paths if read_session_provider(path) in source_providers]
    print_counts("JSONL 当前统计", session_provider_counts(paths))
    print_counts("SQLite 当前统计", database_provider_counts(database))
    print(f"将迁移: {', '.join(sorted(source_providers))} -> {target_provider}")
    print(f"命中的 JSONL 会话: {len(selected_paths)} 个")

    if not args.apply:
        print("预览完成，未写入任何文件。")
        return
    if not args.confirm_codex_closed:
        fail("执行前请退出 VS Code/Codex，并加 --confirm-codex-closed")

    backup_root = make_backup(codex_home, selected_paths, database)
    try:
        for path in selected_paths:
            update_session(path, target_provider)
        placeholders = ",".join("?" for _ in source_providers)
        with sqlite3.connect(database) as connection:
            cursor = connection.execute(
                f"UPDATE threads SET model_provider = ? WHERE model_provider IN ({placeholders})",
                (target_provider, *sorted(source_providers)),
            )
            changed_threads = cursor.rowcount
        verify_database(database)
    except Exception:
        try:
            restore(codex_home, backup_root)
            print("迁移失败，已自动恢复到迁移前状态。", file=sys.stderr)
        except Exception as restore_error:
            print(f"自动恢复失败: {restore_error}", file=sys.stderr)
        print(f"仍可使用以下命令手动恢复:\n  {Path(sys.argv[0])} --restore {backup_root} --confirm-codex-closed", file=sys.stderr)
        raise

    print(f"迁移完成: JSONL {len(selected_paths)} 个，SQLite threads {changed_threads} 条。")
    print(f"备份目录: {backup_root}")
    print_counts("SQLite 迁移后统计", database_provider_counts(database))
    removed_backups = prune_migration_backups(codex_home, backup_root, args.keep_backups)
    print(f"已删除旧迁移备份: {len(removed_backups)} 个；当前保留: {args.keep_backups} 个。")


if __name__ == "__main__":
    main()
