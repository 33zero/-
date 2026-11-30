# -*- coding: utf-8 -*-
"""
笔记向量存量重建脚本：整篇单条 → 按 1024 字符切片

背景（2026-10 性能修复）：
- 原先一篇笔记 = notes_collection 里的一条向量，正文整篇塞进 embedding。
  长笔记被 embedding 输入上限截断，后半篇的内容根本进不了向量，检索永远搜不到。
- 新代码（note_service._build_note_chunks）改为按 config/chroma.yaml 的
  chunk_size=1024 / chunk_overlap=150 切片，与知识库文档粒度一致。
- 但**存量笔记仍是旧格式**（id = note_{note_id}），必须重建一次。

迁移原理（无损、可重复执行）：
- 逐篇读 MySQL 笔记 → 调 NoteService._build_note_chunks 生成分片
  （直接 import 业务代码，不复制一份，避免两处逻辑漂移）
  → VectorStoreService.upsert_note_chunks 写入并清理旧分片
- 该方法的陈旧分片清理会**自动删掉旧格式的 note_{note_id}**，
  因此不需要手工先删——走的就是应用运行时同一条路径。
- 脚本可重复执行：分片 id 是 note_{id}_{i}，重跑只是覆盖同样的内容。

前置：
  1. 起 Docker（MySQL 3308 / Redis 6380）：docker compose up -d mysql redis
  2. （推荐）暂停后端服务，避免 ChromaDB 的 SQLite 文件锁冲突
  3. .env 里 DASHSCOPE_API_KEY 有效（重建需要重新计算 embedding）

用法：
  python scripts/manual/rebuild_note_vectors.py            # 执行
  python scripts/manual/rebuild_note_vectors.py --dry-run  # 只统计，不写库
"""

import argparse
import asyncio
import os
import sys

import dotenv

# 允许从项目根运行：注入项目路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

dotenv.load_dotenv()

from sqlalchemy import select  # noqa: E402

from app.db.database import async_session_factory, engine  # noqa: E402
from app.models.note import Note  # noqa: E402
from app.services.note_service import NoteService  # noqa: E402
from app.utils.config import get_chroma_config  # noqa: E402


async def _build_services():
    """构造带 embedding 模型的 VectorStoreService（重建必须真正重算向量）"""
    from langchain_community.embeddings import DashScopeEmbeddings

    from app.rag.vector_store import VectorStoreService

    model_name = os.getenv("DASHSCOPE_EMBED_MODEL", "qwen3.7-text-embedding")
    api_key = os.getenv("DASHSCOPE_API_KEY", "")
    if not api_key:
        print("[ERROR] DASHSCOPE_API_KEY 未配置")
        sys.exit(1)
    print(f"Embedding 模型: {model_name}")

    embed_model = DashScopeEmbeddings(model=model_name, dashscope_api_key=api_key)
    vector_store = VectorStoreService(embed_model=embed_model)
    vector_store._ensure_initialized()
    return vector_store, NoteService(vector_store=vector_store)


async def main() -> None:
    # Windows 控制台默认 GBK：强制 UTF-8 输出，避免中文编码错误
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="笔记向量存量重建（整篇 → 分片）")
    parser.add_argument("--dry-run", action="store_true", help="只统计将要处理的内容，不写库")
    args = parser.parse_args()

    cfg = get_chroma_config()
    notes_name = cfg.get("collections", {}).get("notes", "notes_collection")
    splitter_cfg = cfg.get("text_splitter", {})
    print(
        f"目标集合: {notes_name} | 切片参数: "
        f"chunk_size={splitter_cfg.get('chunk_size', 1024)} "
        f"chunk_overlap={splitter_cfg.get('chunk_overlap', 150)}"
    )

    vector_store, note_service = await _build_services()
    col = vector_store._notes_collection
    before = col.count()

    # 旧格式条目数（id 形如 note_{uuid}，没有第二段下划线）
    existing = col.get(include=[])
    old_format = [i for i in (existing.get("ids") or []) if i.count("_") == 1]
    print(f"重建前: {before} 条向量，其中旧格式（整篇）{len(old_format)} 条")

    async with async_session_factory() as db:
        result = await db.execute(select(Note).where(Note.deleted_at.is_(None)))
        notes = result.scalars().all()
        print(f"待处理笔记: {len(notes)} 篇")

        if args.dry_run:
            for note in notes:
                docs, _, ids = await note_service._build_note_chunks(note)
                print(f"  [dry-run] {note.id} 《{note.title}》 → {len(ids)} 个分片")
            print("dry-run 结束，未写入任何数据。")
            return

        ok, failed = 0, []
        total_chunks = 0
        for idx, note in enumerate(notes, 1):
            try:
                # 直接调业务方法：与应用运行时走完全同一条路径
                documents, metadatas, ids = await note_service._build_note_chunks(note)
                await vector_store.upsert_note_chunks(
                    note_id=note.id,
                    documents=documents,
                    metadatas=metadatas,
                    ids=ids,
                )
                ok += 1
                total_chunks += len(ids)
                print(f"  [{idx}/{len(notes)}] 《{note.title}》 → {len(ids)} 个分片")
            except Exception as e:
                # 逐篇隔离：一篇失败不阻塞其余笔记
                failed.append((note.id, note.title, str(e)))
                print(f"  [{idx}/{len(notes)}] [FAIL] {note.id} 《{note.title}》: {e}")

    after = col.count()
    print()
    print(f"重建完成: 成功 {ok} 篇 / 失败 {len(failed)} 篇，共写入 {total_chunks} 个分片")
    print(f"向量总数: {before} → {after}")

    if failed:
        print()
        print("[FAILED] 以下笔记未能重建，请检查后重跑本脚本：")
        for nid, title, err in failed:
            print(f"  - {nid} 《{title}》: {err}")

    print()
    print("请重启后端，然后用 semantic_search 验证笔记检索正常（同一篇笔记只应返回一次）。")


async def _run() -> None:
    try:
        await main()
    finally:
        # 显式关闭连接池：否则脚本退出时 aiomysql 的 __del__ 会在已关闭的
        # 事件循环上 close()，打出一串 "Event loop is closed" 噪音
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_run())
