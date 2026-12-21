# EXP-007 — corpus-v2

**Decision:** adopted (2026-12-19): runtime configuration of the pilot; EXP-008 and EXP-013 could not be measured

## Setup
EXP-002 unchanged (fixed 1000-char windows, `google/embeddinggemma-300m`, dense only, top_k=8) on corpus v2 = corpus
v1 + the Credicorp (BAP) 20-F FY2025. Index `idx_b14fc7c0cb11`: 24 docs, 4,416 chunks (+1,528, all BAP), embedded in
625 s on CPU (local, USD 0). `rag.evaluation.verify` passes. Dev split only; test has not been looked at.

## Update 2026-12-19: golden v2 reviewed
The user accepted b01-b06 and relabelled u07 as answerable (BCP branches: 316 or 318, both stated in the 20-F). Both
experiments were run again on dev with the corrected golden v2; these are the current numbers for v2:

| Run | n | Hit@8 | MRR@8 | NoAns AUROC |
|---|---|---|---|---|
| EXP-002, golden v2 | 60 | 0.660 [0.53, 0.79] | 0.443 [0.34, 0.56] | 0.841 [0.73, 0.93] |
| **EXP-007, golden v2** | 60 | 0.736 [0.62, 0.85] | 0.504 [0.40, 0.61] | 0.801 [0.55, 0.97] |

Paired MRR@8: +0.061 [+0.006, +0.132]; fixed b01, b05, b06, u07; broken none. As below, this gain comes from having the
20-F in the index, not from better ranking. The threshold does not move (0.51296). It now abstains on 6 of 7
unanswerable questions; the miss is u05. Against SPEC-retrieval: Hit@8 (target 0.76), MRR@8 (0.51) and AUROC (0.90) are
still not met. Abstention therefore cannot rest on the threshold alone: the answer step has to catch near-misses.

The sections below were written before the review and keep the numbers of that moment.

## Result (dev)
| Run | n | Hit@8 | MRR@8 | NoAns AUROC |
|---|---|---|---|---|
| EXP-002, golden v1 | 54 | 0.761 [0.63, 0.89] | 0.510 [0.40, 0.63] | 0.927 [0.84, 0.99] |
| **EXP-007, golden v1** | 54 | 0.761 [0.63, 0.89] | 0.508 [0.40, 0.62] | **0.736 [0.49, 0.94]** |
| EXP-002, golden v2 | 60 | 0.673 [0.54, 0.81] | 0.451 [0.35, 0.57] | 0.875 [0.77, 0.96] |
| EXP-007, golden v2 | 60 | 0.731 [0.62, 0.85] | 0.494 [0.39, 0.61] | 0.757 [0.53, 0.94] |

| Paired vs EXP-002 | ΔMRR@8 [95% CI] | Fixed | Broken |
|---|---|---|---|
| golden v1 (the distractor question) | -0.002 [-0.005, 0.000] | none | none |
| golden v2 | +0.043 [-0.002, +0.103] | b01, b05, b06 | none |

The v2 gain is not evidence of better retrieval: EXP-002 has no BAP document, so it fails b01-b06 by construction.
Latency p95 was 52 ms (v1) and 81 ms (v2), under the 500 ms limit.

## Reading
- **Ranking is not hurt by the 20-F.** BAP chunks enter the top 8 of 10 of the 46 answerable v1 questions, but only
  p06 changes (rank 3 -> 4).
- **Abstention is.** Two of the eight unanswerable dev questions now match the 20-F; the other six keep their score:
  - u07 "¿Cuántas agencias tiene el Banco de Crédito del Perú?": 0.214 -> 0.577. The label looks wrong for corpus v2:
    the 20-F gives BCP branch counts (316 in Item 4.B, 318 in Item 4.D). **Needs a human decision.**
  - u05 "¿Cuál es la tasa de referencia del BCRP este mes?": 0.279 -> 0.669. The 20-F describes the BCRP rate during
    2025, not the current one, so the label still holds. It is a topical near-miss, which a cosine threshold cannot
    separate from an answer: the prompt and the answer step have to catch it.
- AUROC on golden v2 without u07 is 0.799 [0.55, 0.97]; without u05 and u07 it is 0.913 [0.83, 0.98]. Those subsets
  were chosen after seeing the scores: they explain the drop and are not a result.
- With 8 negatives, one case moves the true-negative rate by 12.5 points. More unanswerable questions about
  Credicorp would be needed for a firm AUROC.
- **BAP questions are weak:** risk_20f Hit@8 is 0.40 (2 of 5). b02, b03 and b04 retrieve BAP chunks from other sections,
  and the expected section is not in the top 24 either, so a reranker would not recover them.

## Threshold
`best_threshold` on dev gives 0.51296, the same as EXP-002, with golden v1, with golden v2, and with u05/u07 removed.
`config/runtime.yaml` uses 0.5129: the best threshold is exactly the score of one answerable case (d05/r19), and
rounding down classifies dev identically without depending on the last float digit. On golden v2 it keeps 83% of the
answerable questions and abstains on 6 of 8 unanswerable ones (balanced accuracy 0.79, against 0.90 in EXP-002).

## Success criteria of SPEC-retrieval (dev, golden v2)
Hit@8 0.731 (target 0.76), MRR@8 0.494 (target 0.51), AUROC 0.757 (target 0.90): not met. The first two fall only because
of the new BAP cases (on golden v1 they are 0.761 and 0.508); the third because of u05 and u07.
