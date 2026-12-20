"""
DocSearch AI — offline retrieval evaluation.

Runs the real ingestion + hybrid retrieval pipeline in-process, with no API
server and no Gemini key, so the retrieval numbers in the README can be
reproduced by anyone in one command:

    python evaluation/run_eval_offline.py

What it does
------------
1. Ingests every file in sample_docs/ through the same services the API uses
   (parse -> chunk -> embed -> FAISS + BM25 + registry), into a throwaway
   directory so your own data/ is never touched.
2. Runs every question in evaluation/eval_dataset.json through
   HybridRetriever at several settings: BM25 only (alpha=0), hybrid
   (alpha=0.5), semantic only (alpha=1.0), and hybrid with the cross-encoder
   reranker.
3. Reports Recall@1, Recall@3, Recall@5, MRR and retrieval latency.

Two levels of relevance are measured:

  document level — a retrieved passage counts as relevant if it comes from a
                   document listed in the question's `relevant_docs`
  passage level  — a retrieved passage counts as relevant if it contains one
                   of the question's `relevant_passages_contain` strings

Passage level is the stricter and more honest number: a long document can be
retrieved by the right file and still return the wrong paragraph.

Questions marked `expects_no_answer` are excluded from retrieval metrics
(there is nothing to retrieve) and counted separately. Answer fidelity needs
the Gemini call, so it is measured by the server-based run_eval.py instead.

Options
-------
    --dataset PATH     default evaluation/eval_dataset.json
    --docs-dir PATH    default sample_docs
    --top-k N          default 5
    --json-out PATH    write the full per-question results as JSON
    --no-reranker      skip the hybrid+reranker mode
    --quiet            only print the summary table
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.services.bm25_store import BM25Store                      # noqa: E402
from app.services.document_registry import DocumentRegistry        # noqa: E402
from app.services.embedder import EmbeddingService                 # noqa: E402
from app.services.ingestion import IngestionService                # noqa: E402
from app.services.retriever import CrossEncoderReranker, HybridRetriever  # noqa: E402
from app.services.vector_store import FAISSVectorStore             # noqa: E402


# ── Metrics ──────────────────────────────────────────────────────────────────

def recall_at_k(relevant: List[str], retrieved: List[str], k: int) -> float:
    """Fraction of the expected documents that appear in the top k."""
    if not relevant:
        return 1.0
    top = set(retrieved[:k])
    return sum(1 for r in relevant if r in top) / len(relevant)


def precision_at_k(relevant: List[str], retrieved: List[str], k: int) -> float:
    """Fraction of the top k documents that are expected."""
    if not retrieved:
        return 0.0
    top = retrieved[:k]
    return sum(1 for r in top if r in relevant) / min(k, len(top))


def reciprocal_rank(relevant: List[str], retrieved: List[str]) -> float:
    """1 / rank of the first expected document, or 0 if it never appears."""
    for rank, doc in enumerate(retrieved, start=1):
        if doc in relevant:
            return 1.0 / rank
    return 0.0


def passage_hit_at_k(phrases: List[str], passages: List[str], k: int) -> float:
    """1.0 if any of the top k passages contains an expected phrase."""
    if not phrases:
        return 1.0
    lowered = [p.lower() for p in phrases]
    for passage in passages[:k]:
        if any(phrase in passage.lower() for phrase in lowered):
            return 1.0
    return 0.0


def passage_precision_at_k(phrases: List[str], passages: List[str], k: int) -> float:
    """Fraction of the top k passages that contain an expected phrase."""
    if not passages:
        return 0.0
    lowered = [p.lower() for p in phrases]
    top = passages[:k]
    hits = sum(1 for p in top if any(phrase in p.lower() for phrase in lowered))
    return hits / min(k, len(top))


def passage_reciprocal_rank(phrases: List[str], passages: List[str]) -> float:
    """1 / rank of the first passage containing an expected phrase."""
    lowered = [p.lower() for p in phrases]
    for rank, passage in enumerate(passages, start=1):
        if any(phrase in passage.lower() for phrase in lowered):
            return 1.0 / rank
    return 0.0


# ── Index building ───────────────────────────────────────────────────────────

def build_index(
    docs_dir: Path,
    embedder: EmbeddingService,
    work_dir: Path,
    reranker: Optional[CrossEncoderReranker] = None,
) -> HybridRetriever:
    """Ingest every file in docs_dir into a throwaway store and return a retriever."""
    store_dir = work_dir / "vectorstore"
    vector_store = FAISSVectorStore(persist_dir=store_dir, dimension=embedder.dimension)
    bm25_store = BM25Store(persist_dir=store_dir)
    registry = DocumentRegistry(persist_dir=store_dir)
    ingestion = IngestionService(
        vector_store=vector_store,
        bm25_store=bm25_store,
        registry=registry,
        embedder=embedder,
    )

    files = sorted(p for p in docs_dir.iterdir() if p.is_file())
    if not files:
        raise SystemExit(f"No documents found in {docs_dir}")

    for path in files:
        result = ingestion.ingest(file_path=path, original_filename=path.name)
        print(f"  ingested {path.name:<28} {result.total_pages} pages  "
              f"{result.total_chunks} chunks")

    print(f"  index: {vector_store.total_vectors} vectors, "
          f"{bm25_store.total_chunks} BM25 chunks\n")
    return HybridRetriever(
        vector_store=vector_store,
        bm25_store=bm25_store,
        embedder=embedder,
        reranker=reranker,
    )


# ── Evaluation ───────────────────────────────────────────────────────────────

def run_mode(
    retriever: HybridRetriever,
    dataset: List[Dict[str, Any]],
    top_k: int,
    alpha: float,
    label: str,
    use_reranker: bool,
    verbose: bool,
) -> Dict[str, Any]:
    doc_recall_1, doc_recall_3, doc_recall_k = [], [], []
    doc_precision, doc_mrr = [], []
    pas_hit, pas_precision, pas_mrr = [], [], []
    latencies: List[float] = []
    per_question: List[Dict[str, Any]] = []
    skipped = 0

    print(f"Mode: {label}  (alpha={alpha}, top_k={top_k}, reranker={use_reranker})")

    for item in dataset:
        if item.get("expects_no_answer"):
            skipped += 1
            continue

        relevant_docs = item.get("relevant_docs", [])
        phrases = item.get("relevant_passages_contain", [])

        t0 = time.perf_counter()
        citations, _ = retriever.retrieve(
            query=item["query"],
            top_k=top_k,
            alpha=alpha,
            enable_reranker=use_reranker,
        )
        latency_ms = (time.perf_counter() - t0) * 1000
        latencies.append(latency_ms)

        filenames = [c.filename for c in citations]
        passages = [c.passage for c in citations]

        r1 = recall_at_k(relevant_docs, filenames, 1)
        r3 = recall_at_k(relevant_docs, filenames, 3)
        rk = recall_at_k(relevant_docs, filenames, top_k)
        p = precision_at_k(relevant_docs, filenames, top_k)
        m = reciprocal_rank(relevant_docs, filenames)
        ph = passage_hit_at_k(phrases, passages, top_k)
        pp = passage_precision_at_k(phrases, passages, top_k)
        pm = passage_reciprocal_rank(phrases, passages)

        doc_recall_1.append(r1); doc_recall_3.append(r3); doc_recall_k.append(rk)
        doc_precision.append(p); doc_mrr.append(m)
        pas_hit.append(ph); pas_precision.append(pp); pas_mrr.append(pm)

        per_question.append({
            "id": item["id"],
            "query": item["query"],
            "recall_at_1": r1, "recall_at_3": r3, "recall_at_k": rk,
            "precision": p, "mrr": m,
            "passage_hit": ph, "passage_precision": pp, "passage_mrr": pm,
            "latency_ms": round(latency_ms, 1),
            "retrieved": [
                {"filename": c.filename, "page": c.page_number, "score": c.score}
                for c in citations
            ],
        })

        if verbose:
            print(f"  [{item['id']}] R@1={r1:.2f} R@{top_k}={rk:.2f} MRR={m:.2f} "
                  f"passage_hit={ph:.0f} passage_mrr={pm:.2f} {latency_ms:5.0f} ms")

    n = len(doc_recall_k) or 1
    summary = {
        "mode": label,
        "alpha": alpha,
        "reranker": use_reranker,
        "top_k": top_k,
        "questions_scored": len(doc_recall_k),
        "questions_skipped_no_answer": skipped,
        "recall_at_1": sum(doc_recall_1) / n,
        "recall_at_3": sum(doc_recall_3) / n,
        "recall_at_k": sum(doc_recall_k) / n,
        "precision_at_k": sum(doc_precision) / n,
        "mrr": sum(doc_mrr) / n,
        "passage_hit_at_k": sum(pas_hit) / n,
        "passage_precision_at_k": sum(pas_precision) / n,
        "passage_mrr": sum(pas_mrr) / n,
        "avg_latency_ms": sum(latencies) / n,
        "p95_latency_ms": sorted(latencies)[max(0, int(0.95 * len(latencies)) - 1)] if latencies else 0.0,
        "per_question": per_question,
    }
    print()
    return summary


def print_table(summaries: List[Dict[str, Any]]) -> None:
    print("| Retrieval mode | R@1 | R@3 | R@5 | MRR | Passage hit@5 | Passage MRR | Avg latency |")
    print("|---|---|---|---|---|---|---|---|")
    for s in summaries:
        print(f"| {s['mode']} | {s['recall_at_1']:.3f} | {s['recall_at_3']:.3f} | "
              f"{s['recall_at_k']:.3f} | {s['mrr']:.3f} | "
              f"{s['passage_hit_at_k']:.3f} | {s['passage_mrr']:.3f} | "
              f"{s['avg_latency_ms']:.0f} ms |")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description="DocSearch AI offline retrieval evaluation")
    parser.add_argument("--dataset", default=str(ROOT / "evaluation" / "eval_dataset.json"))
    parser.add_argument("--docs-dir", default=str(ROOT / "sample_docs"))
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--no-reranker", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    dataset = json.loads(Path(args.dataset).read_text())
    docs_dir = Path(args.docs_dir)
    print(f"Loaded {len(dataset)} questions from {args.dataset}")
    print(f"Building an index from {docs_dir} …")

    embedder = EmbeddingService("all-MiniLM-L6-v2")
    work_dir = Path(tempfile.mkdtemp(prefix="docsearch-eval-"))
    print(f"Throwaway store: {work_dir}\n")

    reranker = None if args.no_reranker else CrossEncoderReranker()
    retriever = build_index(docs_dir, embedder, work_dir, reranker)

    modes = [
        (0.0, "BM25 only", False),
        (0.5, "Hybrid", False),
        (1.0, "Semantic only", False),
    ]
    if reranker is not None:
        modes.append((0.5, "Hybrid + reranker", True))

    summaries = []
    for alpha, label, use_reranker in modes:
        summaries.append(
            run_mode(retriever, dataset, args.top_k, alpha, label, use_reranker,
                     verbose=not args.quiet)
        )

    print_table(summaries)

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summaries, indent=2))
        print(f"Full results written to {args.json_out}")


if __name__ == "__main__":
    main()
