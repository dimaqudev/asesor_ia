# EXP-001 — baseline

**Decision:** baseline (reference for all later experiments)

## Setup
Fixed 1000-char windows, no overlap, no contextual header, `BAAI/bge-small-en-v1.5`, dense only, top_k=8.
Index: 2,888 chunks, embedding 93 s on CPU.

## Result (dev, n=54: 46 answerable + 8 unanswerable)
| Hit@8 | MRR@8 | nDCG@8 | EvidRecall@8 | NoAns AUROC | p50 |
|---|---|---|---|---|---|
| 0.391 [0.26, 0.54] | 0.267 [0.16, 0.39] | 0.279 [0.18, 0.39] | 0.391 [0.26, 0.54] | 0.663 [0.42, 0.88] | 14 ms |

By stratum: policy 0.90 hit (Spanish question → Spanish doc), risk_10k 0.25, fact_10k 0.33, fact_10q 0.00,
education 0.17. Candidate recall (top-24) only 0.53: a reranker alone could not fix this.

## Failure analysis
Inspected misses (r02, q01): for Spanish questions about English filings the top hits are the Spanish policy
documents (e.g. r02 "tipo de cambio del dólar… Apple" → "Cuestionario de perfilamiento" at rank 1). The
English-only embedder matches language, not topic. → Next: multilingual embedding model (EXP-002).
