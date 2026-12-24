# Reply graph and knowledge retrieval (LangGraph, LangChain, RAG)

Status (2026-12-18): **on in production** with the in-memory backend (`bots_rag_enabled = true`,
`bots_rag_backend = "memory"`, set in `ci.yml`). The Terraform default is still off.
On the Pi the embedder needed a 1Gi limit: 768Mi was OOM-killed while it loaded the model. Deploying the new bots image changes one
thing even with RAG off: human-addressed replies run through the LangGraph graph below instead
of the inline code in `Brain.reply`. Behaviour is the same and the 476 existing tests still pass.

## At a glance

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/rag-flow-dark.svg">
  <img src="images/rag-flow-light.svg" width="480" alt="A question goes through a topic check. Game questions search the knowledge base and pass the top 3 matches to Claude Haiku; anything else goes straight to Claude Haiku. The answer is validated and sent.">
</picture>

This is the main path only; the full graph, with its local answers and the fallback, is below.
`validate` is plain code, with no second model call:

| Check | How |
|---|---|
| Numbers | Every price, time or number of two digits or more must be in the data the model got. If not, the penguin says it does not know |
| Links | A regex filter catches links, domains and emails, and a safe local line replaces the reply |
| Length | Longer than 54 characters: cut at the end of a sentence, clause or word |

[Grounding](#grounding) covers the number check and its limits.

## What changed

```mermaid
flowchart LR
  D["Director: gate, room queue, who answers"] --> G
  subgraph G["reply_graph.REPLY_GRAPH (ainvoke)"]
    C[classify] -->|AI question| A[ai_answer]
    C -->|model off| L[local]
    C -->|game question| R[retrieve]
    C -->|small talk| Gen[generate]
    R --> Gen
    Gen -->|ok| V[validate]
    Gen -->|asks for a lookup| T[tools]
    T -->|once| Gen
    Gen -->|ProviderError| F[fallback]
  end
  Gen --> K["ProviderChatModel (BaseChatModel)"] --> P["Provider client: spend ledger, retries, semaphore, metrics"]
  R --> Ret["KnowledgeRetriever"] --> E["embedder sidecar 127.0.0.1:9104"]
  Ret --> S[("memory index or rag-postgres (pgvector)")]
  G --> Pub["Director publishes (typing delay, pose)"]
```

| Piece | Where | Notes |
|---|---|---|
| Knowledge base | `containers/bots/knowledge/*.md` | 31 chunks: rooms, events, café and pizzeria menus, player guide. One `##` section is one chunk. Facts match `rooms.json` and `events.py`, and a test checks the rooms. Menus list no prices. |
| Corpus embeddings | `Dockerfile` stage `index` | Computed once at build time, then shipped as `/app/knowledge/kb_index.json` with the model's SHA-256 and a corpus hash. |
| Query embeddings | `containers/bots/embedder/` | fastembed (ONNX Runtime) running `paraphrase-multilingual-MiniLM-L12-v2` (384 dims). Loopback-only HTTP sidecar. The model is baked into the image and makes no egress. |
| Vector store | `vectorstore.py` | Both stores are LangChain `VectorStore`s. `IndexVectorStore` is an exact cosine search in RAM. `PgVectorStore` uses pgvector over async psycopg, opens one connection lazily and reconnects once. |
| Router | `retrieval.route` | Local regex plus section vocabulary. No model call decides whether to retrieve. |
| Graph | `reply_graph.py` | `StateGraph` with 8 nodes, compiled once and shared by all bots. The bot's `Brain` travels in `config["configurable"]`. |
| Chat model | `chat_model.py` | `ProviderChatModel(BaseChatModel)` wraps the existing provider. `bind_tools` works only on Claude. |
| Tools | `tools.py` | Two read-only lookups, off by default. See [Tools](#tools). |
| Evals | `evals/` | Free retrieval + router eval by category (v2 datasets). DeepEval + GEval generation eval, spend-gated, cross-provider judge. |

## Decisions, against the original plan

- **Embeddings are local.** Moonshot's official endpoint list (platform.kimi.ai, API overview) has no `/v1/embeddings`. A paid embedding API would charge for every question.
- **The embedder runs as a sidecar, not in-process.** The smallest multilingual model that handles Spanish measured **575–605 MiB RSS** on ARM64. The bots container limit is 320 MiB. If the sidecar is OOM-killed, the bots keep answering (retrieval returns nothing), and the bots process stays small.
- **pgvector runs in a dedicated `rag-postgres` instance, not as a new database in the game's PostgreSQL.** The game image is `postgres:16` without pgvector. Changing it would restart Houdini's database on deploy and put the bots' credentials next to game data. The instance measured 28–68 MiB.
- **`langchain-postgres` is not used.** It adds SQLAlchemy and NumPy (+118 MB on disk, +40 MB RSS). A ~100-line `VectorStore` over psycopg covers search and sync.
- **The reply gate and publishing stay in the director, outside the graph.** The director already decides whether and who answers (`ReplyGate`, room queue, attention) and owns typing delays. Doing that again inside the graph would gate twice.
- **Memory stays in `ConversationMemory`; there is no LangGraph checkpointer.** The 8-turn, 10-minute, per-speaker limits and `recall` already exist. `MemorySaver` keyed by `thread_id` would keep every thread forever unless those limits were re-implemented.
- **Tools were left out at first and added later, read-only and opt-in.** The model still cannot act on the game. See [Tools](#tools).
- **The reply limit is 54 characters, not 48.** That is what `GLOBAL_RULES` and the output filter enforce today.
- **The embedder listens on port 9104.** The x402 bridge already listens on 9103 inside the bots pod.

## Price joke

A price question («cuanto cuesta», «how much is») gets a fixed line from `easter_eggs.py`, such as
"Aqui somos comunistas, pero no le digas a nadie...". It never reaches the model, so it is free and always
fits the balloon.

## Grounding

Retrieval alone did not stop inventions, so three things back it up:

- A penguin posted at a counter (rooms 110 and 330) always gets the whole menu file of that counter.
- The rules tell the model to admit what is not in its data.
- `grounding.py` runs in `validate`: a price, time or number of two digits or more that appears in none of
  the data the model got becomes a local "I don't know" line, counted as
  `bots_output_filtered_total{reason="unsupported_number"}`. It cannot catch inventions without numbers.

Results: [bots-rag-eval.md](bots-rag-eval.md).

## Tools

Off by default (`BOTS_TOOLS_ENABLED`, `bots_tools_enabled`), and only with Claude Haiku 5.5.

| Tool | Returns | Offered when |
|---|---|---|
| `buscar_conocimiento` | Knowledge chunks from the same retriever | RAG is on and the router did not already retrieve |
| `ubicar_pinguino` | The room of another penguin, if this character knows it | Always, in replies to a person |

- **The router stays first.** It is free and catches most game questions in one completion. The
  tool covers what it misses, so only those replies cost a second completion.
- **One round.** The second completion sends `tool_choice: none`, so a reply costs two at most.
  Up to two lookups run per round. Both completions go through the spend ledger.
- **No human can be located.** `ubicar_pinguino` searches the cast only, and follows the same
  "who knows whom" rule as the local answer.
- **Not everywhere.** Greetings, scenes, event scripts and paid x402 questions never get tools.
- `bots_tool_calls_total{tool,result}` counts them.

## Safety

- Retrieved chunks enter the prompt as a `CONOCIMIENTO (datos …)` system block, the same way as the card and the situation. Every reply still goes through `parse_reply` and then `Brain.safe`: sanitize, output filter (links, domains, emails, digits) and the length cap.
- The model can only ask for the read-only lookups in [Tools](#tools), when they are on, and its output decides nothing beyond `{"say","do"}`.
- The embedder binds 127.0.0.1, holds no secret and makes no outbound connection. The bots reject vectors from a different model file, using the SHA-256 in every response.
- `rag-postgres` accepts only the bots pod. It is excluded from `game-ingress`, has no egress, and the bots log in as a role that can only use its own two tables. The DSN comes from a Secret and `repr` hides it.
- LangSmith ships inside `langchain-core`. Tracing is set off in the image, and the egress policy blocks it anyway.
- Dependencies are hash-pinned (`requirements.txt`, `embedder/requirements.txt`, `pip --require-hashes`). `pip-audit` found no known vulnerabilities on 2026-12-17.

## Measured trade-off: stdlib-only to dependencies

Measured on Apple silicon (ARM64, same architecture as the Pi 5) in Docker with `--cpus=1`.
**Latencies on a Pi 5 will be higher. Re-measure there before enabling.**

| Metric | Before (stdlib) | After |
|---|---|---|
| bots image | 221 MB | 358 MB (+137 MB) |
| bots RSS after imports | 27 MB | 72 MB (+45 MB) |
| bots import time | 75 ms | 423 ms |
| reply overhead, excluding the model (p50 / p95) | 0.04 / 0.05 ms | 1.0 / 1.9 ms (graph + LangChain) |
| Third-party packages in the bots image | 0 | 42, hash-pinned |
| embedder image (opt-in) | — | 986 MB (model 225 MB, ONNX Runtime, tokenizers) |
| embedder RSS (opt-in) | — | 575–605 MiB across runs |
| query embedding (p50 / p95) | — | 7.6 / 12.5 ms |
| retrieval, embed + search, memory / pgvector (p50) | — | 8.0 / 7.8 ms |
| rag-postgres RSS (opt-in, pgvector backend) | — | 28–68 MiB |

The graph and LangChain add about 1 ms to a reply whose model call takes seconds. The real costs
are memory (the embedder roughly doubles the bots pod's footprint) and the attack surface of 42
pinned packages. Before enabling RAG, raise `bots_memory_limit` from 320Mi to about 384Mi.

## Retrieval quality (free, deterministic)

> **Superseded by [bots-rag-eval.md](bots-rag-eval.md).** The numbers below are the v1 set
> (22 questions written by the same author as the corpus, all answerable) and overstate quality.
> With the realistic v2 set (56 cases in four categories) hit@3 is 0.750 and only 0.607 of
> answerable questions reach the model with the right chunk. `run-retrieval-eval.sh` now runs v2.

v1 results, kept for history (22 player-style questions in `evals/rag_questions.json`):

| | hit@1 | hit@3 | MRR | min relevant score |
|---|---|---|---|---|
| memory | 0.682 | 0.909 | 0.788 | 0.437 |
| pgvector | 0.682 | 0.909 | 0.788 | 0.437 |

- The router sends 21 of 22 game questions to retrieval and 0 of 8 small-talk lines. The one question it misses («¿son robots?») is answered by the local honesty node.
- `rag.min_score = 0.35` keeps every relevant hit. Small talk reaches at most 0.42, which is why the router, not the score, keeps chit-chat out.
- Two questions miss: «qué más venden además de pizza» and «regálame monedas». That is a limit of the small model, left in place rather than tuning the corpus to the eval set.

## Generation quality (DeepEval, spends balance)

`evals/deepeval_rag.py` runs the v2 cases through the real reply graph (`evals/bot_harness.py`) and judges them with DeepEval (faithfulness, answer relevancy, contextual recall/precision) plus four game-specific GEval metrics. Details, the cost estimate and its sources are in [bots-rag-eval.md](bots-rag-eval.md).
- It never runs in CI. It needs `--authorize-spend`, a typed confirmation (`gastar`) and a hard `--max-calls` cap on generator + judge requests. DeepEval telemetry is forced off.
- The judge must be a different provider from the generator (Kimi generates, OpenAI judges, or the reverse); the script refuses otherwise.
- `--dry-run` runs every metric against stand-ins (no provider, no balance) to count calls and estimate cost. **The paid run has not been executed.**

## Tests

- `tests/test_rag.py` and `tests/test_reply_graph.py`: 31 tests that run offline in the normal suite. They cover corpus parsing and its link to `rooms.json` and the eval set, the router, retrieval timeouts and errors, sidecar model-mismatch refusal, config validation (DSN never printed) and manager wiring. They also cover graph topology, every route, the fallback on `ProviderError`, unsafe model output on the knowledge route, and `MoonshotClient` retries working behind LangChain.
- `tests/test_rag_pgvector.py` (3 tests, via `scripts/test-rag-pgvector.sh <bots-image>`) runs real pgvector with the least-privilege role. It checks idempotent sync, agreement with the in-memory store, and a reconnect after the server kills the connection.
- CI now runs the bot suite in the **bots** image, because the runtime image lacks the new dependencies.

## Enabling it (plan only; nothing here has been applied)

1. Publish the embedder image. It is not in `scripts/release.py` / `build-images.py` yet. Build it with `docker buildx build --platform linux/arm64 containers/bots/embedder`.
2. Re-measure embedder RSS and latency on the Pi. Check node memory headroom with `kubectl top node` on `~/.kube/clubpenguin-pi.yaml`.
3. In a reviewed plan, set `bots_rag_enabled = true`, `bots_rag_backend = "memory"`, `bots_embedder_image_tag` and `bots_memory_limit = "384Mi"`. Expect only the bots Deployment (new sidecar and env) to change. The Deployment stays at 1 replica with `Recreate`, and `bots-budget` is untouched.
4. Watch `bots_rag_retrievals_total` and `bots_reply_graph_routes_total` on `/metrics`.
5. Only then, optionally switch to `bots_rag_backend = "pgvector"`. A second plan adds `rag-postgres` (StatefulSet, Service, PVC, Secret, init ConfigMap, NetworkPolicy) and one bots egress rule.
