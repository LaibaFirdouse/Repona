# Repona

Repona is a repository intelligence system that indexes a Git repository and answers questions about its codebase with source-file and line-range citations. It combines structural code analysis, a relationship graph, full-text search and semantic retrieval to produce evidence-grounded answers.

## What it does

- **Code indexing:** Fetches a tracked Git commit, creates a source snapshot, filters indexable files and extracts symbols, imports, calls and references using Tree-sitter parsers and language adapters.
- **Repository graph:** Resolves supported code relationships and stores generation-scoped edges in Neo4j. Framework adapters also discover routes for FastAPI, Next.js, Express, Spring Boot and Go `net/http` projects.
- **Hybrid retrieval:** Combines symbol lookup, PostgreSQL full-text search, Qdrant vector search and multi-hop Neo4j expansion to find relevant source evidence.
- **Grounded answers:** Builds a bounded evidence packet for a configurable LLM provider. Returned claims must reference evidence from that packet; citations are mapped to repository paths and source line ranges.
- **Efficient indexing:** Reuses cached parse products and matching embeddings, and supports progressive indexing that can defer function and method body embeddings until a query needs them.
- **Versioned refreshes:** Stores commit snapshots and index generations. A new generation is activated only after its indexing steps complete; refresh leases, heartbeats and snapshot-recovery paths coordinate long-running work.
- **Evaluation:** Includes unit tests, retrieval and evidence-integrity evaluations, execution-trace checks and repeatable indexing/retrieval benchmarks.

## Architecture

```text
Git repository / commit
        |
        v
Snapshot -> file filtering -> Tree-sitter / language adapters
        |
        v
Symbols, chunks, technologies and relationships
        |
        +------------+-------------+
        |            |             |
        v            v             v
   PostgreSQL     Neo4j         Qdrant
   catalog,       code graph    chunk embeddings
   chunks, FTS
        |            |             |
        +------------+-------------+
                     |
                     v
       Symbol + lexical + vector retrieval
                     |
              Graph expansion
                     |
                     v
             Bounded evidence packet
                     |
                     v
             Configured LLM provider
                     |
                     v
          Claims and source citations
```

## Stack

| Area | Technologies |
|---|---|
| API and UI | Python, FastAPI, HTML/JavaScript |
| Parsing | Tree-sitter, `tree-sitter-language-pack`, language/framework adapters |
| Catalog and lexical search | PostgreSQL, SQLAlchemy, PostgreSQL full-text search |
| Relationship graph | Neo4j |
| Semantic retrieval | Qdrant, Sentence Transformers |
| Answer generation | Configurable LLM providers via the provider layer |
| Runtime | Docker, Docker Compose |

## Run locally

Requirements: Docker and Docker Compose, plus an API key for the configured LLM provider.

```bash
git clone https://github.com/LaibaFirdouse/Repona.git
cd Repona
cp .env.example .env
```

Set `OPENROUTER_API_KEY` in `.env` (OpenRouter is the configured default), then start the application and its data services:

```bash
docker compose up --build -d
```

Open **http://localhost:8000** to index a repository and ask questions. The Compose setup starts PostgreSQL, Neo4j, Qdrant and the FastAPI application.

## API

The API is served under `/api/v1`:

- `GET /client` — create or recover an anonymous browser client session.
- `POST /repository` — index or refresh a repository.
- `POST /ask` — ask a question about an indexed repository.
- `POST /ask/stream` — receive the answer workflow as newline-delimited JSON events.
- `GET /repositories` — list repositories available to the client.
- `GET /repositories/{id}/files` and `/files/content` — browse indexed source files.

## Important behavior

- Questions use the active indexed generation; they do not automatically fetch the latest remote commit. Submit another indexing request to pick up repository changes.
- Structural and relationship coverage varies by language and adapter. Repona records capability and relationship-resolution information; unresolved or ambiguous references should not be treated as verified calls.
- Browser client IDs provide anonymous session scoping, not user-account authentication.
