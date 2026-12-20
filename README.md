# DocSearch AI — Document-Grounded Semantic Search

A production-ready, end-to-end AI search system. Upload PDF, DOCX, or TXT files and ask natural-language questions. Every answer is grounded strictly in the uploaded documents and includes clickable source citations.

![DocSearch AI architecture](docs/architecture.svg)

---

## Table of Contents

1. [Features](#features)
2. [Architecture](#architecture)
3. [Tech Stack](#tech-stack)
4. [Quick Start (Local)](#quick-start-local)
5. [Quick Start (Docker)](#quick-start-docker)
6. [Environment Variables](#environment-variables)
7. [API Reference](#api-reference)
8. [Search Pipeline](#search-pipeline)
9. [Project Structure](#project-structure)
10. [Running Tests](#running-tests)
11. [Evaluation](#evaluation)
12. [Example Queries](#example-queries)
13. [Configuration Tuning](#configuration-tuning)

---

## Features

| Feature | Detail |
|---|---|
| Document upload | PDF (PyMuPDF), DOCX (python-docx), TXT — up to 50 MB each |
| Semantic search | Sentence Transformers (`all-MiniLM-L6-v2`) + FAISS flat index |
| Keyword search | BM25Okapi (rank-bm25) |
| Hybrid retrieval | Reciprocal Rank Fusion with configurable α weight |
| Reranking | Optional cross-encoder (`ms-marco-MiniLM-L-6-v2`) |
| Answer generation | Google Gemini 1.5 Flash — strictly grounded, no hallucination |
| Citations | Filename, page number, passage excerpt per answer |
| Conversation | Follow-up questions with rolling history window |
| Dark / light theme | System preference detected; persisted in localStorage |
| Docker | Multi-stage images + Compose with health checks |

---

## Architecture

![DocSearch AI architecture](docs/architecture.svg)

Two paths share one embedding model and one pair of indexes.

**Write path (once per uploaded file).** The upload is validated on extension, MIME
type and size, then saved to `data/uploads/` under a UUID filename while the original
name is kept for citations. The parser turns it into a list of `(page_number, text)`
tuples: PyMuPDF gives real PDF pages, python-docx groups paragraphs into synthetic
30-paragraph pages, and a TXT file is split into 3000-character pages. The chunker cuts
each page into 512-character chunks with 64 characters of overlap, breaking on word
boundaries and recording the page number and character offsets on every chunk, which
is what makes a page-level citation possible later. Each chunk is embedded with
`all-MiniLM-L6-v2` (384 dimensions, L2-normalised) and written to three stores at once:
a FAISS `IndexFlatIP`, a BM25Okapi corpus, and a JSON document registry. All three
persist to `data/vectorstore/`, so a restart does not re-ingest anything.

**Read path (once per question).** The question is embedded with the same model, then
FAISS and BM25 run in parallel, each returning `4 x top_k` candidates. The two ranked
lists are fused with weighted Reciprocal Rank Fusion (`k = 60`, weight `alpha` on the
semantic list and `1 - alpha` on the keyword list), which sidesteps the fact that a
cosine similarity and a BM25 score are not on the same scale. Optionally the top `2 x top_k`
fused candidates are rescored by a cross-encoder (`ms-marco-MiniLM-L-6-v2`). The top
`k` passages become citations carrying filename, page number, chunk index and score, and
are pasted into a Gemini 1.5 Flash prompt whose system message forbids answering from
anything outside those passages. If the evidence is not there, the model returns a fixed
no-answer sentence instead of guessing.

Both paths must use the same embedding model: a document and a question only compare
meaningfully inside one vector space, and swapping the model without re-indexing is the
single most common way to get a system that returns plausible nonsense.

### Key design decisions

- **No hallucination** — the system prompt forbids Gemini from using any knowledge outside the retrieved passages. A sentinel phrase is returned when evidence is insufficient.
- **FAISS flat inner-product index** — L2-normalised vectors → cosine similarity via dot product. No approximate search needed at document-collection scale; full precision.
- **RRF fusion** — avoids score normalisation across heterogeneous retrieval systems. α=1 collapses to semantic-only; α=0 to BM25-only.
- **Persistent stores** — FAISS index, BM25 corpus, and document registry are all serialised to `data/vectorstore/` so the server survives restarts without re-ingesting.
- **Singleton services** — all heavy objects (embedding model, FAISS index) are created once at startup via `@lru_cache` and injected with FastAPI `Depends`.

---

## Tech Stack

| Layer | Technology |
|---|---|
| Frontend | React 18, TypeScript, Tailwind CSS 3, Vite, Axios |
| Backend | Python 3.11, FastAPI, Uvicorn |
| Embeddings | `sentence-transformers` (`all-MiniLM-L6-v2`, 384-dim) |
| Vector DB | FAISS (`IndexFlatIP`) |
| Keyword search | `rank-bm25` (`BM25Okapi`) |
| Reranker | `cross-encoder/ms-marco-MiniLM-L-6-v2` (optional) |
| LLM | Google Gemini 1.5 Flash (`google-generativeai`) |
| PDF parsing | `PyMuPDF` (fitz) |
| DOCX parsing | `python-docx` |
| Testing | `pytest`, `pytest-cov`, `httpx` |
| Containers | Docker (multi-stage), Docker Compose |

---

## Quick Start (Local)

### See it work in two commands

No API key needed for this part - it exercises ingestion and retrieval, not the LLM.

```bash
pip install -r backend/requirements.txt     # once: fastapi, sentence-transformers, faiss, rank-bm25
python evaluation/run_eval_offline.py       # ingests sample_docs/ and prints the results table
```

To run the full app you need a Gemini key (free tier is fine) for the answer step:

```bash
cp .env.example .env      # set GEMINI_API_KEY=...
cd backend && uvicorn app.main:app --reload      # API on :8000, interactive docs at /docs
cd frontend && npm install && npm run dev        # UI on :5173
```

### Prerequisites

- Python 3.11+
- Node.js 20+
- A Google Gemini API key — get one free at <https://aistudio.google.com>

### 1. Clone and configure

```bash
git clone <repo-url> "DocSearch AI"
cd "DocSearch AI"
cp .env.example .env
# Open .env and set GEMINI_API_KEY=your_key_here
```

### 2. Backend

```bash
cd backend

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# Install dependencies (first run downloads ~800 MB of models)
pip install -r requirements.txt

# Start the API server
uvicorn app.main:app --reload --port 8000
```

The API is now available at <http://localhost:8000>.  
Interactive docs: <http://localhost:8000/docs>

### 3. Frontend

```bash
cd frontend
npm install
npm run dev
```

Open <http://localhost:5173> in your browser.

> The Vite dev server proxies all `/api/*` requests to `http://localhost:8000` automatically.

---

## Quick Start (Docker)

```bash
cp .env.example .env
# Set GEMINI_API_KEY in .env

# Build images and start both services
docker compose up --build

# Or run detached
docker compose up --build -d
```

| Service | URL |
|---|---|
| Frontend (nginx) | <http://localhost> |
| Backend API | <http://localhost:8000> |
| API docs | <http://localhost:8000/docs> |

**First start** downloads the embedding model (~90 MB) and takes ~60–90 s.  
Subsequent starts are fast — the model is cached in the `huggingface_cache` Docker volume.

```bash
# Stop
docker compose down

# Stop and remove all data volumes
docker compose down -v
```

---

## Environment Variables

Copy `.env.example` to `.env` in the project root. All variables are optional except `GEMINI_API_KEY`.

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | _(required)_ | Google Gemini API key |
| `GEMINI_MODEL` | `gemini-1.5-flash` | Gemini model name |
| `EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | Sentence Transformers model |
| `VECTOR_STORE_TYPE` | `faiss` | `faiss` (only option currently) |
| `TOP_K_RESULTS` | `10` | Default top-k retrieval |
| `HYBRID_ALPHA` | `0.5` | Default α (0=BM25, 1=semantic) |
| `ENABLE_RERANKER` | `false` | Load cross-encoder at startup |
| `RERANKER_MODEL` | `cross-encoder/ms-marco-MiniLM-L-6-v2` | Cross-encoder model |
| `CHUNK_SIZE` | `512` | Characters per chunk |
| `CHUNK_OVERLAP` | `64` | Overlap between chunks |
| `MAX_FILE_SIZE_MB` | `50` | Max upload size |
| `ALLOWED_EXTENSIONS` | `pdf,docx,txt` | Accepted file types |
| `UPLOAD_DIR` | `data/uploads` | Saved upload files |
| `VECTORSTORE_DIR` | `data/vectorstore` | Persisted index files |
| `CORS_ORIGINS` | `http://localhost:5173,...` | Allowed CORS origins |

---

## API Reference

### Health

```
GET /api/health
```
Returns system status, document count, vector store type, and embedding model.

### Documents

| Method | Path | Description |
|---|---|---|
| `POST` | `/api/documents/upload` | Upload one or more files (`multipart/form-data`, field `files`) |
| `GET` | `/api/documents` | List all ingested documents |
| `GET` | `/api/documents/{doc_id}` | Get metadata for one document |
| `DELETE` | `/api/documents/{doc_id}` | Delete document from all stores |

**Upload example**
```bash
curl -X POST http://localhost:8000/api/documents/upload \
  -F "files=@report.pdf" \
  -F "files=@notes.txt"
```

**Response**
```json
[
  {
    "doc_id": "3f7a…",
    "filename": "report.pdf",
    "total_chunks": 42,
    "total_pages": 8,
    "message": "Document processed successfully"
  }
]
```

### Search

```
POST /api/search
Content-Type: application/json
```

**Request body**
```json
{
  "query": "What are the main risk factors identified?",
  "top_k": 5,
  "hybrid_alpha": 0.5,
  "enable_reranker": false,
  "conversation_history": [],
  "doc_ids": null
}
```

**Response**
```json
{
  "answer": "The report identifies three main risk factors… [Doc: report.pdf, Page 3]",
  "citations": [
    {
      "doc_id": "3f7a…",
      "filename": "report.pdf",
      "page_number": 3,
      "chunk_index": 14,
      "passage": "The primary risk factors are…",
      "score": 0.8821
    }
  ],
  "retrieved_passages": [...],
  "query": "What are the main risk factors identified?",
  "latency_ms": 1240.5
}
```

**GET convenience endpoint** (for quick testing)
```
GET /api/search?q=What+is+the+conclusion&top_k=3
```

---

## Search Pipeline

```
User query
    │
    ▼
1. Embed query          (SentenceTransformer, L2-normalised)
    │
    ├──────────────────────────────────────┐
    ▼                                      ▼
2a. FAISS semantic search            2b. BM25 keyword search
    (top 4×k candidates)                  (top 4×k candidates)
    │                                      │
    └──────────────┬───────────────────────┘
                   ▼
3. Reciprocal Rank Fusion
   score = α × semantic_rrf + (1-α) × bm25_rrf
                   │
                   ▼
4. [Optional] Cross-encoder reranking
                   │
                   ▼
5. Top-k Citation objects
                   │
                   ▼
6. Gemini prompt construction
   (system prompt + numbered passages + question)
                   │
                   ▼
7. Grounded answer + inline citations
```

---

## Project Structure

```
DocSearch AI/
├── .env.example
├── .dockerignore
├── docker-compose.yml
├── README.md
│
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── pytest.ini
│   ├── run.py
│   ├── app/
│   │   ├── main.py                   # FastAPI app factory + lifespan
│   │   ├── api/
│   │   │   ├── routes_documents.py   # Upload / list / delete
│   │   │   ├── routes_search.py      # POST & GET /search
│   │   │   └── routes_health.py      # /health
│   │   ├── core/
│   │   │   ├── config.py             # Pydantic settings
│   │   │   ├── dependencies.py       # DI container (lru_cache singletons)
│   │   │   └── logging.py            # Loguru setup
│   │   ├── models/
│   │   │   └── document.py           # Pydantic request/response models
│   │   ├── services/
│   │   │   ├── document_parser.py    # PDF / DOCX / TXT extraction
│   │   │   ├── chunker.py            # Overlapping text chunking
│   │   │   ├── embedder.py           # SentenceTransformer wrapper
│   │   │   ├── vector_store.py       # FAISS store (persistent)
│   │   │   ├── bm25_store.py         # BM25 store (persistent)
│   │   │   ├── document_registry.py  # JSON metadata store
│   │   │   ├── retriever.py          # Hybrid retrieval + RRF + reranker
│   │   │   ├── ingestion.py          # Upload pipeline orchestrator
│   │   │   └── llm.py                # Gemini client + AnswerService
│   │   └── utils/
│   │       └── validators.py         # File upload validation
│   ├── tests/
│   │   ├── conftest.py               # Fixtures + TestClient setup
│   │   ├── test_document_parser.py
│   │   ├── test_chunker.py
│   │   ├── test_retrieval.py
│   │   ├── test_llm.py
│   │   └── test_api.py
│   └── data/
│       ├── uploads/                  # Saved upload files
│       └── vectorstore/              # FAISS + BM25 + registry files
│
├── frontend/
│   ├── Dockerfile
│   ├── nginx.conf
│   ├── package.json
│   ├── vite.config.ts
│   ├── tailwind.config.js
│   ├── index.html
│   └── src/
│       ├── main.tsx
│       ├── App.tsx
│       ├── index.css
│       ├── types/index.ts
│       ├── services/api.ts
│       ├── utils/format.ts
│       ├── hooks/
│       │   ├── useTheme.ts
│       │   ├── useDocuments.ts
│       │   └── useSearch.ts
│       └── components/
│           ├── Navbar.tsx
│           ├── SearchBar.tsx
│           ├── SearchPanel.tsx
│           ├── ChatTurnView.tsx
│           ├── AnswerCard.tsx
│           ├── CitationCard.tsx
│           ├── UploadZone.tsx
│           ├── DocumentsPanel.tsx
│           └── SettingsPanel.tsx
│
├── evaluation/
│   ├── eval_dataset.json             # 41 questions with expected documents + passages
│   ├── run_eval_offline.py           # no server, no API key: prints the results table
│   └── run_eval.py                   # server run, also scores the generated answers
│
├── docs/
│   ├── architecture.svg
│   └── architecture.png
│
└── sample_docs/
    ├── ai_overview.txt
    ├── ml_concepts.txt
    ├── vector_databases.txt
    ├── software_engineering.txt
    ├── cloud_deployment.txt
    ├── search_engines.txt
    ├── data_pipelines.txt
    └── mlops.txt
```

---

## Running Tests

```bash
cd backend
source .venv/bin/activate

# Run all tests with coverage
pytest

# Run only fast unit tests (skip integration)
pytest -m "not integration"

# Run a specific test file
pytest tests/test_retrieval.py -v

# Coverage report (opens htmlcov/index.html)
pytest --cov=app --cov-report=html
open htmlcov/index.html
```

Tests use a `StubEmbedder` that produces deterministic random vectors without loading a real model, so the full suite runs in seconds without a GPU.

---

## Evaluation

The `evaluation/` directory holds a reproducible retrieval benchmark. It runs the real
ingestion and retrieval code in-process, with no API server and no Gemini key, against a
small corpus that ships with the repo (`sample_docs/`, 8 plain-text documents on machine
learning, vector indexes, software engineering, cloud deployment, search engines, data
pipelines and MLOps).

- `eval_dataset.json` - 41 questions: 39 answerable, 2 that must be answered with the
  no-answer sentinel. Each answerable question lists the documents that answer it and the
  exact passage phrases that a correct retrieval must surface.
- `run_eval_offline.py` - ingests `sample_docs/` into a throwaway index, runs every
  question at four retrieval settings, and prints the table below.
- `run_eval.py` - the server-based run, which also measures answer fidelity. It needs the
  API running and a Gemini key, because it scores the generated answer text.

```bash
python evaluation/run_eval_offline.py
```

Measured on the bundled corpus (8 documents, 85 chunks, 39 answerable questions),
retrieval only, single vCPU, no LLM call:

| Retrieval mode | R@1 | R@3 | R@5 | MRR | Passage hit@5 | Passage MRR | Avg latency |
|---|---|---|---|---|---|---|---|
| BM25 only (alpha=0.0) | 0.949 | 1.000 | 1.000 | 0.974 | 0.974 | 0.860 | 17 ms |
| Hybrid (alpha=0.5) | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 | 0.936 | 17 ms |
| Semantic only (alpha=1.0) | 0.949 | 1.000 | 1.000 | 0.970 | 1.000 | 0.902 | 17 ms |
| Hybrid + reranker | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 | 0.929 | 314 ms |

How to read it. Recall@k is the share of the expected documents that made the top k, so
R@5 = 1.000 means the right document was always somewhere in the top five. MRR is
1/rank of the first correct hit, so it measures ordering, not coverage. Passage hit@5 is
the stricter test: the retrieved chunk itself had to contain an expected phrase, which is
what the language model actually gets to read. Passage MRR is the number that separates
the settings: 0.860 for BM25 alone, 0.902 for semantic alone, 0.936 for fusion, which
means fusion is the setting that puts the right paragraph, not just the right file, at the
top.

The interesting part is that the two single-retriever settings fail on different
questions. BM25 alone returns the machine-learning concepts document for "What is machine
learning?" and the MLOps document for the canary deployment question, because those words
appear in more than one file. Semantic alone misses "how do I stop a model from memorising
its training data" and "difference between precision and recall", where the wording of the
question is far from the wording of the answer. Fusion gets all 39 questions right at rank
1, which is exactly what reciprocal rank fusion is for.

The cross-encoder does not improve passage MRR on this corpus (0.929 against 0.936) and
costs about 18x the retrieval latency, so it stays off by default. It is worth turning on
when answer quality matters more than a third of a second.

These numbers describe retrieval on this corpus. They are not a claim about answer quality,
and they are not a benchmark against other systems: the corpus is small, deliberately
plain, and written in one house style, which makes it easier than a real document set.

---

## Example Queries

After uploading the sample documents in `sample_docs/`:

| Query | Expected behaviour |
|---|---|
| `What is machine learning?` | Answer citing `ai_overview.txt` |
| `How does deep learning differ from machine learning?` | Multi-passage answer with page citations |
| `What is gradient descent?` | Specific algorithmic explanation |
| `What is the capital of France?` | Sentinel: "I couldn't find sufficient information…" |
| `Summarise all documents` | High-level summary grounded in uploaded content |

---

## Configuration Tuning

| Goal | Setting |
|---|---|
| Faster responses, lower accuracy | Reduce `TOP_K_RESULTS` to 3–5 |
| Better accuracy for long documents | Increase `CHUNK_SIZE` to 1024, `CHUNK_OVERLAP` to 128 |
| Improve ranking precision | Set `ENABLE_RERANKER=true` (adds ~500 ms) |
| Keyword-heavy technical docs | Lower `HYBRID_ALPHA` to 0.2–0.3 |
| Conceptual / semantic queries | Raise `HYBRID_ALPHA` to 0.7–0.9 |
| Larger embedding model | Set `EMBEDDING_MODEL=all-mpnet-base-v2` (slower, more accurate) |
