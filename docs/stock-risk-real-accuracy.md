# Stock-risk accuracy on your data


Backtest of the shipped risk engine on `retail_s1.duckdb`, 2 cutoff(s), 14-day outcome window, 14-day velocity window.

The labels are not reports. They are the stockouts your own inventory history already recorded after each cutoff, so no engine formula is used to make them.

## Headline

- Lift at 25 rows is **1.07x**. 1.00x means the list is no better than picking pairs at random.
- Raw hit rate at 25 rows: **90%** hit zero stock within 14 days. Chance is 85%, so read this against the lift.
- At 100 rows, precision is 87% and recall is 2%.
- The ranking score (AUC) is 0.42.
- For pairs that did run out, the days estimate misses by 159.7 days (bias +159.7).

## Per cutoff

| Cutoff | Pairs | Ran out | P@10 | P@25 | Lift | P@100 | Recall | AUC | MAE days |
|---|---|---|---|---|---|---|---|---|---|
| 2026-11-16 | 5452 | 5452 | 100% | 100% | 1.00x | 100% | 2% | - | 152.892 |
| 2026-11-23 | 5456 | 3824 | 70% | 80% | 1.14x | 74% | 2% | 0.4158 | 166.51216216216216 |

## Verdict

- The ranking adds almost nothing on this file (1.07x over chance). Do not read the list as a forecast. The usual cause is that stock does not move with sales, or that the history is too short. Check the notes below before you trust the numbers.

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
- 544 pair(s) are already at zero stock. They are not in this list: they need a restock now, not a forecast.
- 39 pair(s) sold nothing in the window; their rate uses the full history instead of being dropped.
- Stock in this file does not follow sales (correlation +0.00 between the daily stock change and the quantity sold). Days of cover is then a rough guess, not a forecast. Check that the snapshots hold closing stock and cover the same days as the sales.

## Notes

- Inventory snapshots must exist after each cutoff, or there is no outcome to score.
- If the workspace has no open-order table, deliveries on the way are still invisible; that is the largest remaining limit of the score.
- A weak AUC means the list is only reliable at the top. Read the first rows, not the last.

Reproduce: `py -3 _qa/stock_risk_backfill.py "..\data\retail_s1.duckdb"`
