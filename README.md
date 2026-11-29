# Regelkoll

Regelkoll is a question-answering system for heat pump manuals. When it is done, it will answer installers' and homeowners' questions in English and Swedish from the manufacturers' own manuals, and show the page each answer comes from.

It is also a learning project. Over 12 weeks (November 2026 to February 2027) I am building a production-style RAG and agent system, one layer at a time: retrieval with citations, evaluation, an agent with tools, MCP servers, and production concerns such as access control and guardrails. I design every part myself and must be able to explain each line. I use Claude Code as a pair programmer, and the rules it works under are in `CLAUDE.md`.

The name means "rule check" in Swedish. It comes from the project's first idea, an assistant for vehicle regulations. I kept it when the corpus changed to heat pump manuals.

## Why heat pump manuals

Before I moved into software, I worked as an HVAC engineer, so this is a domain I know. It is also a good test for a RAG system, because the manuals have the same problems as real company documents:

- **Two languages.** Most manuals exist in Swedish and English, and a user may ask in Swedish about a manual that only exists in English.
- **Look-alike models.** The S1156 and the S1256 share one user manual, but only the S1256 has a built-in water heater. Answering from the wrong model's manual is the classic failure.
- **Variants and revisions.** One manual can come in versions for copper or stainless tanks, for 1x230 V or 3x400 V, and in several editions over the years.
- **Hard content.** Data tables, alarm lists, wiring diagrams and PDFs with three languages in one file.
- **Audiences and safety.** Some content is for installers only. Questions about refrigerant, electrical or pressure work must end with "contact a certified installer", not with instructions.

The same problems show up in automotive and manufacturing service documentation.

## Status (29 November 2026)

Week 1 is done:

- **Pilot corpus:** 28 NIBE manuals for ground source, air source and exhaust air heat pumps and an indoor module (S1256, S1155, F2120, S735, VVM S320 and others). That is 15 installer manuals, 12 user manuals and 1 service instruction: 15 in Swedish, 12 in English and 1 in three languages.
- **Fetch script:** builds `corpus/raw/` from the manifest, checks every file and records it in a lock file. It has 6 tests.

Next: the vector store decision (ADR 001), a golden set of test questions, and the first ingest pipeline (parse, chunk, embed, store).

## How it works today

```
corpus/manifest.yaml  ->  fetch script  ->  corpus/raw/<id>.pdf
  (what I want)            (checks)         corpus/manifest.lock.json (what I got)
```

1. `corpus/manifest.yaml` lists every document, written by hand: what it is, which models it covers, its language and revision, and where it came from.
2. `src/regelkoll/ingest/fetch.py` makes `corpus/raw/` match the manifest. For each entry it:
   - skips the file if it is already in `raw/` with the hash recorded in the lock file
   - otherwise takes `corpus/inbox/<id>.pdf`, if I saved the file there by hand
   - otherwise downloads it, but only if the site's robots.txt allows it
   - checks that the file is a real PDF under 200 MB before it goes into `raw/`
3. `corpus/manifest.lock.json` records what the script stored: SHA-256, size, source and time. If a file ever changes, the hash shows it.

Downloads use an honest User-Agent, a 2-second pause between files, and at most 3 retries with backoff. NIBE's professional document site disallows automated access in its robots.txt, so most manuals are saved by hand into the inbox, and the script takes them from there.

## The manifest

An example entry:

```yaml
- id: nibe-s735-stainless-ihb-en-2647-4
  work: nibe-s735-ihb
  variant: stainless
  brand: nibe
  product: [S735]
  doc_type: installation_manual
  audience: installer
  language: en
  revision: "2647-4"
  doc_code: "IHB EN 2647-4 M13212"
  url: "https://professional.nibe.eu/..."
  licence: "© NIBE. Local study only."
```

| Field | Meaning |
|---|---|
| `id` | Unique key and file name: `<brand>-<product>[-<variant>]-<doctype>-<lang>-<revision>`. Frozen after the first fetch. |
| `work` | One manual across all its languages, revisions and variants. Evaluation and revision comparison group on it. |
| `variant` | Only when the document is for one hardware variant, such as `copper` or `1x230v`. |
| `product` | The models the document covers: a family name (`F2120`) when it covers every size, sizes (`S1155-25`) when it covers only some. |
| `doc_type` | `installation_manual`, `user_manual` or `service_instruction`. |
| `audience` | `installer` or `homeowner`. Later this decides who may see the content. |
| `language` | `en`, `sv` or `multi`. For `multi` files, the language will be detected page by page. |
| `revision` | The edition code printed on the manual, such as `2214-1`. |
| `doc_code` | The full code as printed, so a reader can match a citation to the paper copy. |
| `url` | Where the file came from, also when it was saved by hand. |
| `licence` | The terms I use the file under. |

Phase 1 uses Swedish-market editions only. UK and other market editions are left out.

## Stack

- Python 3.14, managed with uv
- PostgreSQL 17 with pgvector 0.8.7, in Docker Compose on port 5433
- Ollama on the host (macOS app): `gemma4:26b-mlx` for chat and `bge-m3` for embeddings (1024 dimensions)
- httpx2 and PyYAML for fetching, pytest for tests
- DVC with a local MinIO remote for the PDFs (planned)

Everything runs locally. Paid services, if any, stay under $20 a month.

## Getting started

You need uv, Docker and the Ollama macOS app (`brew install --cask ollama-app`). Use the app rather than the `ollama` Homebrew formula: structured output needs the xgrammar library, which the formula build lacked when I set this up.

```bash
# Python dependencies
uv sync

# Database. The password goes in .env, which is never committed. First time only:
echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)" > .env
docker compose up -d

# Models
ollama pull bge-m3
ollama pull gemma4:26b-mlx

# Corpus
uv run python -m regelkoll.ingest.fetch

# Tests
uv run pytest
```

The corpus needs one manual step. On the first run, the fetch script prints the file name it wants for each manual it may not download, such as `corpus/inbox/nibe-s1256-ihb-sv-2545-2.pdf`. Open that entry's `url` in your browser, save the PDF under that name, and run the script again. A second run should report every entry as `unchanged`.

## Repository layout

```
compose.yaml               Postgres 17 + pgvector
pyproject.toml, uv.lock    Python project and locked dependencies
CLAUDE.md                  rules for my AI coding assistant
.claude/settings.json      enforced rules for that assistant
corpus/
  manifest.yaml            written by hand: one entry per document
  manifest.lock.json       written by the fetch script
  inbox/                   manuals saved by hand (not in git)
  raw/                     the checked PDFs (not in git)
src/regelkoll/
  ingest/fetch.py          builds corpus/raw from the manifest
tests/
  test_fetch.py
```

More packages arrive phase by phase: ingestion, the API, the agent, the MCP servers and evaluation. Design decisions will go in `docs/adr/`.

## Roadmap

1. **Baseline RAG.** Parse, chunk, embed and store the NIBE pilot. An `/ask` endpoint that answers with page citations. A golden set of questions and an evaluation harness, so every later change is measured against a baseline.
2. **Better retrieval.** More makers (Daikin, Mitsubishi Electric, CTC, Thermia, IVT) and scanned pages, with Docling and OCR. Hybrid search with Swedish full-text search, reranking and metadata filters. What happens when a manual gets a new revision.
3. **Agent.** Tools to search manuals, look up product specs, compare two revisions and draft a service ticket, which needs human approval. A structured troubleshooting report. Tests against prompt injection.
4. **MCP.** A read server for search, specs and revisions, and a separate write server for service tickets.
5. **Production concerns.** Guardrails for safety-critical topics, access control by user group (installer or public), monitoring and deployment.
6. **Fine-tuning.** A small model trained to produce the structured troubleshooting report.

## Data and copyright

The manuals are copyrighted by their makers. They are not in this repository and must never be added: `corpus/raw/` and `corpus/inbox/` are in `.gitignore`. The repository holds the code, the manifest (metadata and links) and the lock file (hashes). I use the manuals for local study only.

The fetch script respects robots.txt and identifies itself honestly. Sites that disallow automated access are never fetched by script.

## Licence

Not chosen yet.
