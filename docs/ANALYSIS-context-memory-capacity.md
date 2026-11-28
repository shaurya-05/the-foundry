# Context, memory and capacity: the math behind H3RO learning from you

Written 2026-11-25 on branch `perf/context-budget`. Every number below was measured on
this machine (RTX 4070 SUPER 12 GB, Ollama 0.34.4, qwen2.5 Q4_K_M) unless marked
**[Inference]** or **[Unverified]**. Reproduce with the commands in section 9.

## 1. The result

H3RO's goal is to remember what you told it, apply it without being asked again, and get
better across conversations. On the local planner that goal was being defeated by plain
arithmetic, silently. Fixed on this branch, with evidence:

| # | Finding | Evidence | Status |
|---|---|---|---|
| 1 | The planner window is **4,096 tokens**, and the server drops the **oldest** context first, which is exactly the learned context (digest, memory) | digest fact recalled 7/8 inside the window, **0/8** past it; newest slot 8/8 throughout | Fixed: loop budgets its own prompt and sheds in a stated order |
| 2 | System prompt + 10 tool schemas consume **2,215 of 4,096** tokens (54%) before anyone speaks | `measure_context_window.py overhead` | Measured; lever in section 5 |
| 3 | Memory was injected as JSON, cut at 3,500 characters. **That cut removed the newest entries**, and cost ~58 tokens per fact | 2,336 tokens for 40 entries; compact form 780 (**3.0x denser**) | Fixed |
| 4 | Concurrent memory writes were **silently lost** | **39/40** lost on SQLite, **33/40** on Postgres; **0/40** after the fix, both backends | Fixed (stopgap, see 7.3) |
| 5 | A failed embedding was cached for 5 minutes and searched with | regression test fails on old code, passes on new | Fixed. No zero-vector is actually stored in the production database, so this was latent, not active |
| 6 | The unit tests for the agent loop had been broken since Stage 4 (patched a symbol that no longer exists) and CI never runs them | 2 errors on pristine `main` | Repaired; they now run |

End to end, on the real `qwen2.5:7b` planner, same inputs, old loop loaded from `main`
(8 trials each, `verify_context_budget_live.py`):

| Scenario | old loop | new loop |
|---|---|---|
| Long thread: finds both the memory fact and the digest fact | **0/8** | **8/8** |
| Control (everything fits) | 8/8 | 8/8 (no regression) |
| Paraphrase: question shares no words with the stored fact | 0/8 | **3/8**, a known limit (section 3) |

## 2. A prompt is a budget

    free(W) = W  -  F  -  R          W window, F fixed prompt, R reserved output

With measured F = 2,215 and R = 400:

| window | true free | what the budgeter allots | memory budget | VRAM for the 7B |
|---|---|---|---|---|
| 4,096 | **1,481** | 815 | 244 tokens (~12 facts) | 4.75 GB |
| 8,192 | **5,577** (3.8x) | 4,911 | 1,473 tokens (~75 facts) | 5.13 GB (+0.38) |
| 16,384 | 13,769 (9.3x) | 13,103 | 3,930 tokens | 5.62 GB (+0.87) |

Because F is constant, **the first token of window past F is worth far more than the
last**: doubling W gives 3.8x the room for learned context, for +8% VRAM on that one
model. That asymmetry is the whole capacity argument.

**Why oldest-first eviction is the worst policy for an assistant that learns.** The
digest is the oldest non-system message, so it is the first thing the server drops; the
newest slot is the last. Learned context is, by construction, old. The loop now sheds
in the opposite order of how much the founder can re-supply: stale tool results, then old
turns of this thread, then the digest, then durable memory, and never the system prompt,
the goal, or anything the model has not yet read. This is a policy choice, not a derived
optimum, and it is reported on every trim (`agent_context_trimmed` log).

**Representation.** Information per token is a design variable. Qwen tokenizes **every
digit separately** (a string of numbers measured exactly 1.00 characters/token), so an
ISO date costs ~11 tokens of a ~30-token memory line. The compact form drops keys,
braces and dates; selection already used recency and order is chronological, so the
model loses nothing it was using.

**The estimator.** A budget is only as good as its token count. A single chars-per-token
ratio per "kind of text" ran from **0.24x to 1.90x** of the truth across 13 real texts:
unsafe (undercounts digit-heavy text 4x) and wasteful (priced the tool schemas at 1.9x,
so the budgeter shed memory the window could hold). It is now a least-squares fit on word
pieces, digits, punctuation, newlines and non-ASCII (leave-one-out 0.88-1.07 on the fit
corpus). Held-out fixtures never undercount. It is English-calibrated: Spanish/French/
German undercount ~7% before the margin, and treating accented letters as part of a word
(the obvious fix) made it *worse* (French 0.76x). The margin is 1.18, the smallest value
that brings the worst measured text to ~0.99.

**The uncomfortable part.** At 4k that margin spends **666 of the 1,481 truly-free
tokens (45%)**; at 8k the same 666 is 12%. Fail-safe estimation is expensive in a small
window. The principled fix is closed-loop: read `usage.prompt_tokens` from the previous
planner call and correct the estimate, instead of padding it. That needs the Model Gateway
to surface usage (it does not today) and is a gateway change, so it is a decision, not a
quiet edit (7.4).

## 3. Memory selection

    standing channel   35% of budget   rank by 0.5*provenance + 0.5*recency
    relevance channel  the rest        rank by 0.60*BM25 + 0.25*recency + 0.15*provenance
    recency            2^(-age / 30 days)         (exponential forgetting)
    duplicates         skipped when token-set Jaccard >= 0.8   (MMR stand-in)

Two channels because relevance-only retrieval has a known failure: "keep answers short"
shares no words with today's question, so a pure relevance ranking drops exactly the
facts that should shape every answer. **The weights are priors.** There is no labelled
data to fit them; the tests prove the mechanism (a relevant old fact beats recent noise;
a standing preference survives an unrelated query; the newest entry is never the one cut),
not an optimum.

**The limit, measured.** BM25 is lexical. Ask "who do I run this company with?" against
"The user's cofounder is named X" and there is no shared content word: the fact was found
**3/8** times (1/6 in an earlier run), through the recency/standing channel by luck. The
digest still passes 8/8 because it is not query-selected. Closing this needs semantic
matching (7.2). I did not paper over it with a bigger lexical net.

## 4. Concurrency

`append_memory_entry` was SELECT, mutate in Python, UPSERT: three round trips. With N
writers reading the same snapshot, the last UPSERT wins and expected survivors tend to
**1**, which is what was measured (1/40 on SQLite, 7/40 on Postgres, where some calls
interleave luckily). The fix serialises the read-modify-write per (workspace, user): an
in-process lock (SQLite, and the single-worker Postgres deployment) plus a
transaction-scoped advisory lock on Postgres so it also holds across processes (a
`FOR UPDATE` cannot, because the first insert has no row to lock). It matters now because
the BUILD_LOG records that Stage 5 adds a second writer.

## 5. Capacity (measured, not theoretical)

| num_ctx | VRAM | step | prefill |
|---|---|---|---|
| 4,096 | 4.75 GB | n/a | 5,385 tok/s |
| 8,192 | 5.13 GB | +0.38 GB | 5,346 tok/s |
| 16,384 | 5.62 GB | +0.87 GB | 5,356 tok/s |

The increments run 1.25-1.7x the pure KV-cache arithmetic (56 KiB/token for this 7B:
8k measured +378 MiB vs 224 predicted, 16k +842 MiB vs 672), because llama.cpp also
allocates compute buffers that scale with context: **plan from measured, not theoretical
numbers.** Prefill is flat at ~5.3k tok/s, so a bigger window costs
latency only in proportion to tokens actually sent (~0.19 ms per token, ~0.9 s for a
4,900-token prompt, **[Unmeasured]** end to end through the voice path).

Do **not** raise `OLLAMA_CONTEXT_LENGTH`: it is global, and the 14B tier plus the 3B
classifier already sit at ~11.2 GB on a 12 GB card (the earlier measurement recorded in
`model_provider.py`), so any extra KV on the 14B pushes layers to the CPU. Raise it per
model, for the planner only (decision 7.1).

## 6. Retrieval at this scale

The knowledge base is tiny (single digits). Exact cosine search is optimal at
this size (a full scan is n x 1,024 multiply-adds: ~10^8 operations, tens of milliseconds,
at n = 10^5 **[Inference]**), so index structure (HNSW, IVF, recall@k tuning) is
irrelevant until the corpus is several orders of magnitude larger. The binding constraints are different: embedding-provider
availability, semantic coverage of the *memory* store (which has no embeddings at all),
and `SIMILARITY_THRESHOLD = 0.3`, a magic number never calibrated for `voyage-3`
**[Unverified]**: calibrating it needs real embedding calls with your API key, which I did
not make.

## 7. Decisions for you (recommendation first)

1. **Raise the planner window to 8k** (+0.38 GB, 3.8x room). Per-model alias, planner only:
   `ollama create qwen2.5:7b-instruct-8k` from a Modelfile with `PARAMETER num_ctx 8192`,
   then set `OLLAMA_FACTUAL_MODEL=qwen2.5:7b-instruct-8k` and `AGENT_CONTEXT_TOKENS=8192`
   in the production env and rebuild `backend_prod`. FACTUAL is also used outside the
   agent loop; those calls just gain headroom. I have not done this: it changes
   production runtime config.
2. **Semantic memory selection.** Options: a local embedding model through Ollama
   (`nomic-embed-text`, ~274 MB download, private, matches your local-first direction) or
   Voyage (already configured; sends your most personal text, the memory, to a cloud
   API). I recommend local. It needs a download from you (I will not pull without a yes)
   and a per-entry embedding cache keyed by text hash.
3. **Stage 5 storage.** The JSON-array design cannot satisfy MK-3 (append-only) or give
   bounded reads or per-entry embeddings; this branch's atomic append is a stopgap. A
   row-per-entry `memory_entries` table (supersession, embedding column, DB-enforced
   provenance) fixes all three. It is a migration plus a contract bump, so it is yours to
   approve.
4. **Closed-loop token calibration**: surface `usage.prompt_tokens` through the gateway
   and correct the estimate online. Returns most of the 666 margin tokens at 4k.
5. **Tool pruning** **[Inference, unmeasured]**: the 10 tool schemas are ~1,062 tokens on
   every turn; routing only the relevant tools could return several hundred.
6. **Learning your style, mathematically.** `h3ro_style` is last-writer-wins on explicit
   statements: right for commands, but implicit evidence ("shorter" asked three times)
   never accumulates. A decayed count per dimension (n_k <- lambda*n_k + 1[observed=k],
   choose argmax with hysteresis) would let weak evidence add up without letting one
   offhand remark flip a stable preference. **[Proposal, not built.]**

## 8. What this does not prove

- 8 trials, one model, a scenario *constructed* around the failure. The 0/8 to 8/8 shows
  the mechanism works and the old behaviour fails; it does not give a real-world
  frequency of the failure.
- Small-model recall is noisy (a 3B missed 1 of 8 even inside the window), so single
  trials mean nothing; only counts do.
- Latency was not measured through the whole voice pipeline, and whether trimming
  perturbs Ollama's prompt-prefix cache between iterations is **[Unmeasured]**.
- Nothing here is deployed. Production (`backend_prod`) still runs the old loop until you
  rebuild it.

## 9. Reproduce

    cd backend
    python -m unittest tests.test_context_budget tests.test_agent_loop_budget \
        tests.test_agent_retrieval_embedding tests.test_memory_concurrency \
        tests.test_agent_loop_refinements
    python scripts/measure_context_window.py window
    python scripts/measure_context_window.py overhead
    python scripts/measure_context_window.py calibrate --fit     # exits 1 on an undercount
    python scripts/measure_context_window.py vram                # unloads resident models
    python scripts/verify_context_budget_live.py --trials 8      # old (git main) vs new, real planner

Postgres concurrency (throwaway database only; the test deletes rows):

    FOUNDRY_TEST_BACKEND=postgres DATABASE_URL=postgresql://... \
        python -m unittest tests.test_memory_concurrency
