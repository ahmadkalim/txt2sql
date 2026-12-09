# Stock-risk accuracy: measured

Harness: `_qa/stock_risk_accuracy.py` (seed 20261209). Simulated shop: 24 branches x 90 products x 210 days, lead-time replenishment, lost sales, 8% slow movers. Labels come from the simulated future, never from the engine formula.

The risk question is: does this pair hit zero stock in the next 14 days? Pairs already at zero are left out of the ranking score, because they already happened; the shipped engine reports them as a separate count instead of spending list slots on them.

## Old method vs shipped method (14-day window, 3 cutoffs)

| Variant | P@10 | P@25 | P@100 | Recall@100 | AUC | MAE days | At-risk pairs it cannot show |
|---|---|---|---|---|---|---|---|
| Old: stock>0, sales>0, stock ÷ 14-day rate | 47% | 36% | 31% | 15% | 0.58 | 1.8 | 535 |
| Shipped: all in-stock pairs, 90-day fallback, status flags | 50% | 36% | 30% | 14% | 0.60 | 1.8 | 537 |
| Shipped + open-order table | 50% | 49% | 48% | 23% | 0.59 | 1.1 | 484 |

Chance is 10% (share of pairs that really ran out). Ranking by lowest stock alone reaches 32% at 25 rows. A reorder-point alert over the full population gets precision 17%, recall 27%.

## What the fix is worth

- With stock and sales only, the shipped method matches the old one at the top (P@25 36% vs 36%). It does not add accuracy by itself: it adds coverage. No pair is dropped without a reason, and each status is named in the answer.
- With an open-order table the top of the list improves for real: P@25 49% (old 36%), P@100 48% (old 31%), recall@100 23% (old 15%), days error 1.1 vs 1.8 days. That is 5.0x better than chance at 25 rows.
- Without an order table, 535 of the truly at-risk pairs stay beyond the 100-row cap. With one, that falls to 484, because the list is not wasted on pairs that have a delivery on the way.
- AUC stays near 0.6 in every variant. The list is useful at the top and unreliable after about 40 rows; the answer says so instead of pretending one number is a probability.
- Lead time per pair is still not in the data. The score uses one assumed lead time and says so in every answer.

## Per cutoff (shipped method, 14-day window)

| Cutoff | Pairs | Really ran out | P@10 | P@25 | P@100 | Recall@100 | AUC | MAE days | Bias days |
|---|---|---|---|---|---|---|---|---|---|
| 2025-11-18 | 2129 | 200 | 60% | 32% | 28% | 14% | 0.6111 | 1.9 | -1.2 |
| 2025-12-03 | 2136 | 205 | 70% | 52% | 34% | 17% | 0.6324 | 2.0 | -1.5 |
| 2025-12-18 | 2135 | 222 | 20% | 24% | 28% | 13% | 0.5474 | 1.4 | -0.6 |

## Does the velocity window matter?

| Window | P@25 | P@100 | Recall@100 | AUC | MAE days |
|---|---|---|---|---|---|
| 7 days | 39% | 31% | 15% | 0.58 | 1.9 |
| 14 days | 36% | 30% | 14% | 0.60 | 1.8 |
| 28 days | 40% | 31% | 15% | 0.56 | 1.9 |

## Where the method is still blind

- 80 pair-days were already at zero. The answer now names that count instead of dropping it silently; those pairs need a restock, not a forecast.
- 193 pair-days sold nothing in the 14-day window, and **0** of them ran out anyway. The old method dropped them from the answer. The new one keeps them, uses a whole-history rate, and marks them `NO_RECENT_SALES` (or `NO_SALES` when there is no history).
- Lead time per pair is not in the data. The score uses one assumed lead time and says so.
- If the workspace has no open-order table, a delivery already on its way still looks like it does not exist. That is the largest remaining limit, and the `orders` row above measures it.

## How to read this

- This is evidence about the *method* on realistic synthetic data, not about your live data.
- `_qa/stock_risk_backfill.py` repeats this test on your own file. You supply no labels: the labels are the stockouts already in your inventory history.
- The weak AUC means the list is useful at the very top and blurs after that.

## Reproduce

```
cd sql_console_v2
py -3 _qa/stock_risk_accuracy.py
```
