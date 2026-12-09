# Stock-risk backtest: self-test

Self-test on the synthetic shop from `_qa/stock_risk_accuracy.py`, not your data.


Backtest of the shipped risk engine on `sim.duckdb`, 3 cutoff(s), 14-day outcome window, 14-day velocity window.

The labels are not reports. They are the stockouts your own inventory history already recorded after each cutoff, so no engine formula is used to make them.

## Headline

- Lift at 25 rows is **6.05x**. 1.00x means the list is no better than picking pairs at random.
- Raw hit rate at 25 rows: **51%** hit zero stock within 14 days. Chance is 9%, so read this against the lift.
- At 100 rows, precision is 35% and recall is 20%.
- The ranking score (AUC) is 0.63.
- For pairs that did run out, the days estimate misses by 1.2 days (bias -0.7).

## Per cutoff

| Cutoff | Pairs | Ran out | P@10 | P@25 | Lift | P@100 | Recall | AUC | MAE days |
|---|---|---|---|---|---|---|---|---|---|
| 2026-01-05 | 2129 | 226 | 70% | 56% | 5.28x | 37% | 16% | 0.616 | 1.127027027027027 |
| 2026-01-12 | 2122 | 217 | 30% | 44% | 4.30x | 32% | 15% | 0.6455 | 1.990625 |
| 2026-01-19 | 2126 | 129 | 50% | 52% | 8.57x | 37% | 29% | 0.6416 | 0.6189189189189189 |

## Verdict

- The ranking works: the first rows find at-risk pairs 6.0 times more often than chance.

## Mapping used

- inventory table: `fact_inventory_daily`
- inventory date: `snapshot_date`
- inventory stock: `stock_on_hand`
- inventory product: `product_id`
- inventory branch: `branch_id`
- sales table: `fact_sales_line`
- sales date: `sale_date`
- sales quantity: `quantity`
- sales product: `product_id`
- sales branch: `branch_id`
- sales return flag: `is_return`

## What the engine said about its own inputs

- No open-order table was found, so incoming deliveries are not in this score. A delivery already on its way will look like it does not exist.
- Lead time assumed 3 day(s); ask with 'lead time of N days' to change it.
- 34 pair(s) are already at zero stock. They are not in this list: they need a restock now, not a forecast.
- 100 pair(s) run out before a new order could arrive (status RUNS_OUT_BEFORE_LEAD_TIME).
- Stock in this file does not follow sales (correlation +0.09 between the daily stock change and the quantity sold). Days of cover is then a rough guess, not a forecast. Check that the snapshots hold closing stock and cover the same days as the sales.

## Notes

- Inventory snapshots must exist after each cutoff, or there is no outcome to score.
- If the workspace has no open-order table, deliveries on the way are still invisible; that is the largest remaining limit of the score.
- A weak AUC means the list is only reliable at the top. Read the first rows, not the last.

Reproduce: `py -3 _qa/stock_risk_backfill.py "C:\Users\ahmad\AppData\Local\Temp\riskbackfill_4ujao82f\sim.duckdb"`
