#!/usr/bin/env python3
"""
Knowledge Base Vectorizer
Chunks text files from the Knowledge Base and stores them in ChromaDB
with sentence-transformer embeddings for semantic search.

Uses the same _index.json delta logic as convert_to_knowledge_base.py.

Usage:
    python3 kb_vectorize.py                   # delta run (only new/changed)
    python3 kb_vectorize.py --force           # re-vectorize everything
    python3 kb_vectorize.py --source /path    # specific source folder
"""

import os
import sys
import json
import time
import errno
import hashlib
import argparse
from pathlib import Path
from datetime import datetime

import chromadb
from sentence_transformers import SentenceTransformer

# ── Configuration ─────────────────────────────────────────────────────────────

KB_ROOT = Path("{{AI_VAULT}}/Claude Folder/Knowledge Base")
REGISTRY_FILE = KB_ROOT / "_customer_registry.json"
VECTOR_DB_PATH = KB_ROOT / "_vectordb"
VECTOR_INDEX_FILE = KB_ROOT / "_vector_index.json"

CHUNK_SIZE = 500       # words per chunk
CHUNK_OVERLAP = 50     # overlap words between chunks

# Directory names to skip anywhere in the tree, mirroring convert_to_knowledge_base.py.
# WHY: the converter pruned these, the vectorizer did not — so archived and vendor-backup
# trees under a customer's AI-INFO/converted folder were embedded anyway. On 2026-09-08 that
# was 19,297 of 33,886 chunks (57%), 18k of them one customer's Archive + "Qualisoft_BWBM
# Backup". Superseded documents competing with live ones at top_k=5 is a retrieval-quality
# problem, not just a size one.
# Matching is by directory NAME, not full path, and is deliberately fuzzy: real folders in the
# tree include "Archiv", "Archive RFQ 2024", "Archive_Sent to SAP", "Archivierung d.3",
# "Qualisoft_BWBM Backup" and "Qualysoft backup" — an exact-name set misses most of them.
EXCLUDE_DIR_NAMES = {".venv", "_vectordb", "_vectordb-hermes", "__pycache__", ".git",
                     "Sent", "diagrams", "Archive Estimates"}

# NOTE: "AI-INFO - DO NOT DELETE" is NOT excluded here. The converter skips it because the
# general pass must not walk into customer territory; the vectorizer reaches that same tree
# on purpose via --customer. Excluding it here would silently drop the entire customer tier.


def is_excluded_dir(name: str) -> bool:
    """True if a directory with this name should never be indexed."""
    n = name.lower()
    return name in EXCLUDE_DIR_NAMES or n.startswith("archiv") or "backup" in n


def is_excluded_path(path) -> bool:
    """True if any parent directory of `path` is excluded (the filename itself is not tested)."""
    return any(is_excluded_dir(part) for part in Path(path).parent.parts)
EMBEDDING_MODEL = "all-MiniLM-L6-v2"
COLLECTION_NAME = "knowledge_base"

# ── Helpers ───────────────────────────────────────────────────────────────────

def load_vector_index() -> dict:
    if VECTOR_INDEX_FILE.exists():
        with open(VECTOR_INDEX_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_vector_index(index: dict):
    with open(VECTOR_INDEX_FILE, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)


# OneDrive Files On-Demand: at night a file can be locked by the sync client or still a
# cloud-only placeholder, and a read then fails with EDEADLK ("Resource deadlock avoided"),
# EAGAIN or EBUSY (seen 2026-11-08 .. 2026-12-08). A plain read is what triggers the download,
# so retry with backoff, then skip the file with a WARN instead of aborting the whole run.
LOCK_ERRNOS = {errno.EDEADLK, errno.EAGAIN, errno.EBUSY, errno.ETIMEDOUT}
RETRY_DELAYS = (2, 5, 15, 30)   # seconds between attempts (5 attempts, ~52 s worst case)


class LockedFile(Exception):
    """File stayed locked / cloud-only after all retries; the caller skips it."""


def read_bytes_retry(path: Path) -> bytes:
    delays = list(RETRY_DELAYS)
    while True:
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError as e:
            if e.errno not in LOCK_ERRNOS:
                raise
            if not delays:
                raise LockedFile(f"{path}: {e}") from e
            time.sleep(delays.pop(0))


def file_checksum(path: Path) -> str:
    return hashlib.md5(read_bytes_retry(path)).hexdigest()


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping word-based chunks."""
    words = text.split()
    if not words:
        return []

    chunks = []
    start = 0
    while start < len(words):
        end = start + chunk_size
        chunk = " ".join(words[start:end])
        if chunk.strip():
            chunks.append(chunk)
        if end >= len(words):
            break
        start = end - overlap

    return chunks


def extract_metadata(txt_path: Path, kb_root: Path, override: dict = None) -> dict:
    """Extract region, customer, and other metadata from the file path."""
    if override:
        meta = dict(override)
        meta["filename"] = txt_path.name
        meta["source_path"] = str(txt_path)
        meta["doc_type"] = txt_path.suffix
        return meta

    try:
        rel = txt_path.relative_to(kb_root)
        parts = rel.parts
        region = parts[0] if len(parts) > 1 else "Unknown"
        customer = parts[1] if len(parts) > 2 else "Unknown"
    except ValueError:
        region = "Unknown"
        customer = "Unknown"

    return {
        "region": region,
        "customer": customer,
        "filename": txt_path.name,
        "source_path": str(txt_path),
        "doc_type": txt_path.suffix,
    }


def load_registry() -> dict:
    if REGISTRY_FILE.exists():
        with open(REGISTRY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"customers": {}}


def resolve_customer(name_or_slug: str) -> tuple[str, dict]:
    """Return (slug, entry) for a customer by display name or slug."""
    reg = load_registry()
    customers = reg.get("customers", {})
    if name_or_slug in customers:
        return name_or_slug, customers[name_or_slug]
    for slug, entry in customers.items():
        if entry.get("display_name", "").lower() == name_or_slug.lower():
            return slug, entry
    import re
    slug = re.sub(r"[^a-z0-9]+", "-", name_or_slug.lower()).strip("-")
    if slug in customers:
        return slug, customers[slug]
    raise KeyError(f"Customer not found in registry: {name_or_slug}")


def iter_worklog_targets(registry: dict) -> list:
    """Return [(slug, entry, worklog_path)] for non-archived customers with a resolvable
    Team-tier worklog.md. NEVER resolves restricted_ai_info. Skips missing files."""
    targets = []
    for slug, entry in registry.get("customers", {}).items():
        if entry.get("status", "active") == "archived":
            continue
        wl = entry.get("worklog")
        if wl:
            wl_path = Path(wl)
        elif entry.get("ai_info_folder"):
            wl_path = Path(entry["ai_info_folder"]) / "worklog.md"
        else:
            continue
        if wl_path.is_file():
            targets.append((slug, entry, wl_path))
    return targets


def vectorize_worklogs(registry: dict, collection, model, vector_index: dict, force: bool = False):
    """Delta-vectorize each registered customer's Team-tier worklog.md into the collection.
    Reuses file_checksum + chunk_text. Returns (vectorized, skipped, total_chunks)."""
    targets = iter_worklog_targets(registry)
    print(f"Found {len(targets)} customer worklog(s) to consider")
    vectorized = skipped = total_chunks = 0
    for slug, entry, wl_path in targets:
        src_key = str(wl_path)
        try:
            data = read_bytes_retry(wl_path)
        except LockedFile as e:
            print(f"  WARN locked/cloud-only, skipped: {e}")
            skipped += 1
            continue
        checksum = hashlib.md5(data).hexdigest()
        if not force and vector_index.get(src_key, {}).get("checksum") == checksum:
            skipped += 1
            continue
        text = data.decode("utf-8", errors="replace")
        chunks = chunk_text(text)
        if not chunks:
            vector_index[src_key] = {"checksum": checksum, "chunks": 0,
                                     "vectorized_at": datetime.now().isoformat()}
            skipped += 1
            continue
        metadata = {
            "customer": entry.get("display_name", slug),
            "customer_slug": slug,
            "region": entry.get("region", "Unknown"),
            "filename": f"{slug}/worklog.md",
            "source_path": src_key,
            "doc_type": "worklog",
        }
        old_ids = [f"{src_key}::chunk_{j}" for j in range(1000)]
        try:
            collection.delete(ids=old_ids)
        except Exception:
            pass
        embeddings = model.encode(chunks, show_progress_bar=False).tolist()
        ids = [f"{src_key}::chunk_{j}" for j in range(len(chunks))]
        metadatas = [{**metadata, "chunk_index": j, "total_chunks": len(chunks)} for j in range(len(chunks))]
        collection.upsert(ids=ids, embeddings=embeddings, documents=chunks, metadatas=metadatas)
        total_chunks += len(chunks)
        vectorized += 1
        vector_index[src_key] = {
            "checksum": checksum,
            "chunks": len(chunks),
            "vectorized_at": datetime.now().isoformat(),
        }
        print(f"  VECTORIZED {slug}/worklog.md ({len(chunks)} chunks)")
    return vectorized, skipped, total_chunks


# ── Main logic ────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Vectorize Knowledge Base text files into ChromaDB.")
    parser.add_argument("--force", action="store_true", help="Re-vectorize all files.")
    parser.add_argument("--source", type=Path, default=None, help="Override source folder.")
    parser.add_argument("--customer", type=str, default=None,
                        help="Customer name or slug — vectorize just that customer's AI-INFO/converted folder.")
    parser.add_argument("--worklogs", action="store_true",
                        help="Vectorize each registered customer's Team-tier worklog.md (delta).")
    args = parser.parse_args()

    if args.worklogs and (args.customer or args.source):
        parser.error("--worklogs cannot be combined with --customer or --source")

    metadata_override = None
    if args.customer:
        try:
            slug, entry = resolve_customer(args.customer)
        except KeyError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(2)
        source = Path(entry["ai_info_folder"]) / "converted"
        metadata_override = {
            "customer": entry.get("display_name", slug),
            "customer_slug": slug,
            "region": entry.get("region", "Unknown"),
        }
        print(f"Customer   : {entry['display_name']}  (slug: {slug})")
        print(f"Source     : {source}")
    else:
        source = args.source if args.source else KB_ROOT

    vector_index = load_vector_index()

    # Initialize ChromaDB
    print(f"Initializing ChromaDB at {VECTOR_DB_PATH}")
    client = chromadb.PersistentClient(path=str(VECTOR_DB_PATH))

    if args.force and not args.worklogs:
        # Delete and recreate collection on force
        try:
            client.delete_collection(COLLECTION_NAME)
            print("Deleted existing collection (--force)")
        except Exception:
            pass
        vector_index = {}

    collection = client.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )

    # Load embedding model
    print(f"Loading embedding model: {EMBEDDING_MODEL}")
    model = SentenceTransformer(EMBEDDING_MODEL)

    if args.worklogs:
        registry = load_registry()
        v, s, c = vectorize_worklogs(registry, collection, model, vector_index, force=args.force)
        save_vector_index(vector_index)
        print(f"\n── Worklog summary ───────────────────────")
        print(f"  Vectorized : {v} worklog(s) ({c} chunks)")
        print(f"  Skipped    : {s} (unchanged)")
        print(f"  Collection : {collection.count()} total chunks in DB")
        print("\n⚠ kb_search reads the ttc-kb VM, not this local store.")
        print("  Run: Agents/Infrastructure/kb-remote/sync-to-vm.sh   to push + restart the VM.")
        return

    # Discover all .txt files (skip index files, vector DBs, and AI-INFO notes/memory/README at top level)
    skip_names = {"_index.json", "_vector_index.json", "notes.md", "memory.md", "README.md"}
    all_files = [
        p for p in source.rglob("*.txt")
        if p.is_file()
        and "_vectordb" not in str(p)
        and p.name not in skip_names
        and not is_excluded_path(p)
    ]

    print(f"Found {len(all_files)} text files in {source}")
    print(f"Vector index has {len(vector_index)} previously vectorized entries\n")

    vectorized = 0
    skipped = 0
    errors = []
    locked = []
    total_chunks = 0

    for i, txt_path in enumerate(all_files, start=1):
        src_key = str(txt_path)
        try:
            data = read_bytes_retry(txt_path)
        except LockedFile as e:
            locked.append(txt_path)
            print(f"[{i}/{len(all_files)}] WARN       locked/cloud-only, skipped: {e}")
            continue
        checksum = hashlib.md5(data).hexdigest()

        # Delta check
        if not args.force and src_key in vector_index:
            if vector_index[src_key].get("checksum") == checksum:
                skipped += 1
                continue

        try:
            text = data.decode("utf-8", errors="replace")
            if not text.strip():
                skipped += 1
                continue

            chunks = chunk_text(text)
            if not chunks:
                skipped += 1
                continue

            metadata = extract_metadata(txt_path, KB_ROOT, override=metadata_override)

            # Remove old chunks for this file if re-processing
            old_ids = [f"{src_key}::chunk_{j}" for j in range(1000)]
            try:
                collection.delete(ids=old_ids)
            except Exception:
                pass

            # Embed chunks
            embeddings = model.encode(chunks, show_progress_bar=False).tolist()

            # Prepare batch data
            ids = [f"{src_key}::chunk_{j}" for j in range(len(chunks))]
            metadatas = [
                {**metadata, "chunk_index": j, "total_chunks": len(chunks)}
                for j in range(len(chunks))
            ]

            # Upsert into ChromaDB (batch if needed — max 5000 per call)
            BATCH = 5000
            for b_start in range(0, len(ids), BATCH):
                b_end = b_start + BATCH
                collection.upsert(
                    ids=ids[b_start:b_end],
                    embeddings=embeddings[b_start:b_end],
                    documents=chunks[b_start:b_end],
                    metadatas=metadatas[b_start:b_end],
                )

            total_chunks += len(chunks)
            vectorized += 1

            # Update vector index
            vector_index[src_key] = {
                "checksum": checksum,
                "chunks": len(chunks),
                "vectorized_at": datetime.now().isoformat(),
            }

            try:
                display_rel = txt_path.relative_to(KB_ROOT)
            except ValueError:
                display_rel = txt_path
            print(f"[{i}/{len(all_files)}] VECTORIZED {display_rel} ({len(chunks)} chunks)")

        except Exception as e:
            errors.append((txt_path, str(e)))
            print(f"[{i}/{len(all_files)}] ERROR      {txt_path.relative_to(KB_ROOT)} — {e}")

        # Save index periodically
        if i % 50 == 0:
            save_vector_index(vector_index)

    # Final save
    save_vector_index(vector_index)

    print(f"\n── Summary ───────────────────────────────")
    print(f"  Vectorized : {vectorized} files ({total_chunks} chunks)")
    print(f"  Skipped    : {skipped} (unchanged or empty)")
    print(f"  Errors     : {len(errors)}")
    if locked:
        print(f"  WARN locked: {len(locked)} file(s) skipped (locked/cloud-only), retried next run")
    print(f"  Collection : {collection.count()} total chunks in DB")
    print(f"  Index      : {VECTOR_INDEX_FILE}")
    if errors:
        print(f"\n── Errors ────────────────────────────────")
        for src, msg in errors[:20]:
            print(f"  {src.name}: {msg}")
        if len(errors) > 20:
            print(f"  ... and {len(errors) - 20} more")


if __name__ == "__main__":
    main()
