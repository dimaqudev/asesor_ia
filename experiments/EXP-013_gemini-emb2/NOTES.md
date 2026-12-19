# EXP-013: Gemini embeddings

**Status: not run (blocked by quota).** No quality numbers exist for this model yet.

- The key in `.env` is on Gemini's free tier: 100 embedded texts per minute for `gemini-embedding-2` (the API's own
  429 message names this limit). The first batch of 100 chunks succeeded and is in the embedding cache; the second
  got 429 five times and the atomic build left no index behind.
- The corpus has 4,416 chunks, so even at the per-minute limit a build takes at least 45 minutes, and free-tier
  daily limits may stop it earlier. Serving would share the same limit.
- With billing enabled on that key the expected cost is about USD 0.25. Run:
  `uv run python -m evaluation.retrieval.run experiments/EXP-013_gemini-emb2 --split dev`
- Until then EXP-007 (local embeddinggemma-300m) stays the runtime configuration: no key, no cost per query.
