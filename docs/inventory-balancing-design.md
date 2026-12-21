# Inventory balancing: the logic

Status: design only. No stock schema yet, so no code runs against real data.

## In one line

For each branch + item pair, work out how many days of stock it holds. Compare that
number to how fast the item sells there and how long a delivery takes. Move stock from
pairs that hold too many days to pairs that will run out. Never move so much that the
sending branch becomes short.

## The three answers that come from one table

All three answers use the same two numbers: stock on hand `S`, and daily demand `D`.

| Answer | Question it serves |
|---|---|
| Risk list | Which pairs run out before a normal delivery can arrive? |
| Transfer plan | Move what, from where, to where, how many, and in what order? |
| Overstock list | Where must buying stop, and where is stock dead? |

If `D` is wrong, all three answers are wrong. So `D` gets the most rules.

## Step 1: daily demand `D`

| Rule | Why |
|---|---|
| Net of returns: `SUM(CASE WHEN is_return = 1 THEN -quantity ELSE quantity END)` | A branch that sold 10 and took 4 back has demand 6, not 10. |
| 28-day window, anchored on the latest data date, never on `GETDATE()` | The data can be days behind. Anchoring on today makes every pair look dead. |
| Count the zero-sale days | This is the most common error. 14 units in a table with 10 rows over 28 days is `14/28 = 0.5` per day, not `14/10 = 1.4`. Build the days from the stock snapshot dates, `LEFT JOIN` sales, `COALESCE` to 0. |
| Keep the daily series, not just the total | You need `STDEV` of daily units for safety stock. |
| If the 28-day demand is 0 but the pair sold in the last 90 days, use the 90-day rate and flag `NO_RECENT_SALES` | A slow mover is not a non-seller. Do not drop the row. |
| If the pair only had returns, set `D = 0` and state `NO_SALES` | Negative demand is not a thing you can order against. |

Output per pair: `d_day`, `sigma_day`, `days_observed`, `zero_days`, `last_sale_date`.

## Step 2: cover, safety stock, reorder point

```
DOS  = S / D                                  -- days of supply
SS   = MAX(z * sigma * SQRT(L), D * safety_days)
ROP  = D * L + SS                             -- reorder point
P(out in H days) ~ 1 / (1 + EXP(-1.702 * (S - D*H) / (sigma * SQRT(H))))
```

- `L` = lead time in days (delivery delay). Use a per-branch or per-item value if the
  data has one. If not, use one number and say so in every answer. Do not hide it.
- `z` from the service level of the item class (see Step 3).
- The `MAX` in `SS` has two jobs. The `sigma` term covers normal day-to-day noise. The
  `D * safety_days` floor covers short history: with 5 days of history `sigma` is small,
  `SS` goes near zero, and the pair looks critical on day one.
- The probability formula assumes demand is roughly normal and has no season. It is an
  estimate, ranked, not a promise. Label it "risk estimate", never "chance".

## Step 3: class items by money, not by units

Units make cheap fast movers look important. Class by revenue share over 90 days:
A = first 80% of net sales, B = next 15%, C = last 5%.

| Class | `z` (service) | Target cover | Safety floor | Overstock line |
|---|---|---|---|---|
| A | 1.88 (~97%) | 21 days | 5 days | 28 days |
| B | 1.65 (~95%) | 30 days | 4 days | 45 days |
| C | 1.28 (~90%) | 45 days | 3 days | 60 days |

This stops two common failures: top sellers kept as thin as slow movers, and slow movers
refilled like top sellers.

## Step 4: one state per pair

| State | Test | Action |
|---|---|---|
| `DEAD` | `S > 0` and no sale in 30 days | Send out first. Then discount. Never buy. |
| `OUT` | `S <= 0` | Fill now: transfer first, purchase order second. |
| `CRITICAL` | `S < D * L` | Runs out before a normal order can land. |
| `LOW` | `S < ROP` | Order this cycle. |
| `HEALTHY` | `ROP <= S <= overstock line` | No action. |
| `OVERSTOCK` | `S > overstock line` | Donor candidate. Stop buying. |

Precedence is the table order. `DEAD` comes before `OUT` on purpose: a pair with stock and
no sales is a donor, not a crisis.

## Step 5: the relocation math

Two levels per pair. These two lines are the whole safety of the method.

```
MIN  = D * (L + review_days) + SS   -- never go below this
TGT  = D * target_cover + SS        -- fill up to this
```

```
surplus = MAX(0, S - MIN)           -- donor can give this much, and still be safe
need    = MAX(0, TGT - S)           -- receiver wants at most this much
qty     = MIN(surplus, need)
```

Then three cuts: floor to the pack size, require `qty >= min_move`, and require the value
to beat the cost of the move (see Step 7).

Hard rules, in order of importance:

1. **A transfer must never push the donor below `MIN`.** If it does, skip the move. This
   is what stops the plan from robbing one branch to starve another.
2. **Never send to a pair with `D = 0`.** A branch with no demand for the item is a
   warehouse, not a receiver. Dead stock moves out; stock does not move in.
3. **One item only, same item.** No substitution. A different item needs a different query.
4. **Nearest branch first, when the branch master has region or district.** A long move
   can cost more than the margin it saves.
5. **One direction only.** The plan is greedy, largest need first, and a receiver never
   becomes a donor in the same run. This means no circular moves by construction.
6. **Cap the week.** A plan with 400 moves is not a plan; the stores cannot do it. Rank by
   value and cut at a fixed number (`TOP (40)`).

## Step 6: match all donors to all receivers in one query

You do not need a loop. Build two running totals per item:

- each receiver: `cum_start`, `cum_end` over need, largest need first
- each donor: `cum_start`, `cum_end` over surplus, largest surplus first

Two intervals that overlap give the quantity of that move:

```
qty = MIN(recv.cum_end, don.cum_end) - MAX(recv.cum_start, don.cum_start)
```

This is a single `SELECT`, it scales to millions of pairs, and it fills the largest need
from the largest surplus first without any procedural code.

## Step 7: order the plan by value, not by quantity

```
value = qty * unit_net_price_at_receiver * (1 - cost_ratio)   -- when a cost column exists
value = qty * unit_net_price_at_receiver                      -- otherwise
```

Without a cost column you cannot claim profit. Call it "sales value protected" and say so.
Then order by: value protected desc, receiver days of cover asc, then distance asc. Only
keep moves where `value >= 3 * move_cost` (or a flat minimum value).

## The query (T-SQL template)

Rename the tables and columns to the stock schema. The shape stays the same.

```sql
WITH par AS (
    SELECT CAST(28 AS int) AS vel_days,
           CAST(3  AS int) AS lead_days,
           CAST(7  AS int) AS review_days,
           CAST(1  AS int) AS min_move
),
snap AS (SELECT MAX(snapshot_date) AS d FROM fact_inventory_daily),
cal AS (
    SELECT DISTINCT snapshot_date AS d
    FROM fact_inventory_daily
    WHERE snapshot_date > DATEADD(day, -(SELECT vel_days FROM par), (SELECT d FROM snap))
      AND snapshot_date <= (SELECT d FROM snap)
),
inv AS (
    SELECT branch_id, product_id,
           CAST(stock_on_hand AS decimal(18,4)) AS s
    FROM fact_inventory_daily
    WHERE snapshot_date = (SELECT d FROM snap)
),
daily AS (
    SELECT branch_id, product_id, sale_date AS d,
           SUM(CASE WHEN is_return = 1 THEN -quantity ELSE quantity END) AS units
    FROM fact_sales_line
    WHERE sale_date > DATEADD(day, -(SELECT vel_days FROM par), (SELECT d FROM snap))
      AND sale_date <= (SELECT d FROM snap)
      AND quantity IS NOT NULL
    GROUP BY branch_id, product_id, sale_date
),
dem AS (
    SELECT i.branch_id, i.product_id,
           CAST(SUM(COALESCE(d.units, 0)) AS decimal(18,4)) / (SELECT vel_days FROM par) AS d_day,
           COALESCE(STDEV(COALESCE(d.units, 0)), 0) AS sigma_day
    FROM inv AS i
    CROSS JOIN cal AS c
    LEFT JOIN daily AS d
           ON d.branch_id = i.branch_id AND d.product_id = i.product_id AND d.d = c.d
    GROUP BY i.branch_id, i.product_id
),
lastsale AS (
    SELECT branch_id, product_id, MAX(sale_date) AS last_sale_date
    FROM fact_sales_line
    WHERE is_return = 0 AND quantity > 0
    GROUP BY branch_id, product_id
),
abc AS (
    SELECT product_id,
           SUM(CAST(SUM(net_amt) AS decimal(18,4))) OVER (ORDER BY SUM(net_amt) DESC ROWS UNBOUNDED PRECEDING)
             / NULLIF(SUM(CAST(SUM(net_amt) AS decimal(18,4))) OVER (), 0) AS cum_share
    FROM fact_sales_line
    WHERE is_return = 0
    GROUP BY product_id
),
pos AS (
    SELECT i.branch_id, i.product_id, i.s,
           dm.d_day, dm.sigma_day,
           CASE WHEN COALESCE(a.cum_share, 1) <= 0.80 THEN 'A'
                WHEN COALESCE(a.cum_share, 1) <= 0.95 THEN 'B' ELSE 'C' END AS abc_class,
           CASE WHEN ls.last_sale_date IS NULL THEN 999
                ELSE DATEDIFF(day, ls.last_sale_date, (SELECT d FROM snap)) END AS days_since_sale
    FROM inv AS i
    JOIN dem AS dm ON dm.branch_id = i.branch_id AND dm.product_id = i.product_id
    LEFT JOIN abc AS a ON a.product_id = i.product_id
    LEFT JOIN lastsale AS ls ON ls.branch_id = i.branch_id AND ls.product_id = i.product_id
),
calc AS (
    SELECT p.*,
           CASE p.abc_class WHEN 'A' THEN 21 WHEN 'B' THEN 30 ELSE 45 END AS tgt_cover,
           CASE p.abc_class WHEN 'A' THEN 1.88 WHEN 'B' THEN 1.65 ELSE 1.28 END AS z,
           CASE p.abc_class WHEN 'A' THEN 5 WHEN 'B' THEN 4 ELSE 3 END AS safety_days,
           CASE p.abc_class WHEN 'A' THEN 28 WHEN 'B' THEN 45 ELSE 60 END AS over_line
    FROM pos AS p
),
lvl AS (
    SELECT c.*,
           MAX(c.z * c.sigma_day * SQRT((SELECT lead_days FROM par)
               + (SELECT review_days FROM par)), c.d_day * c.safety_days) AS ss,
           CAST(c.d_day * (SELECT lead_days FROM par) AS decimal(18,4)) AS lead_demand
    FROM calc AS c
),
state AS (
    SELECT l.*,
           CASE WHEN l.d_day > 0 THEN l.s / l.d_day END AS dos,
           CASE
               WHEN l.d_day = 0 AND l.s > 0 THEN 'DEAD'
               WHEN l.s <= 0 THEN 'OUT'
               WHEN l.s < l.lead_demand THEN 'CRITICAL'
               WHEN l.s < l.lead_demand + l.ss THEN 'LOW'
               WHEN l.d_day > 0 AND l.s > l.d_day * l.over_line + l.ss THEN 'OVERSTOCK'
               ELSE 'HEALTHY'
           END AS state
    FROM lvl AS l
),
donor AS (
    SELECT branch_id, product_id, s, d_day,
           s - (d_day * ((SELECT lead_days FROM par) + (SELECT review_days FROM par)) + ss) AS surplus
    FROM state
    WHERE state IN ('OVERSTOCK', 'DEAD')
      AND s - (d_day * ((SELECT lead_days FROM par) + (SELECT review_days FROM par)) + ss)
          >= (SELECT min_move FROM par)
),
recv AS (
    SELECT branch_id, product_id, s, d_day, dos,
           d_day * tgt_cover + ss - s AS need
    FROM state
    WHERE state IN ('OUT', 'CRITICAL', 'LOW')
      AND d_day > 0
      AND d_day * tgt_cover + ss - s >= (SELECT min_move FROM par)
),
dmatch AS (
    SELECT branch_id, product_id, surplus,
           SUM(surplus) OVER (PARTITION BY product_id ORDER BY surplus DESC, branch_id
                              ROWS UNBOUNDED PRECEDING) AS cum_end,
           SUM(surplus) OVER (PARTITION BY product_id ORDER BY surplus DESC, branch_id
                              ROWS UNBOUNDED PRECEDING) - surplus AS cum_start
    FROM donor
),
rmatch AS (
    SELECT branch_id, product_id, need, dos,
           SUM(need) OVER (PARTITION BY product_id ORDER BY need DESC, branch_id
                           ROWS UNBOUNDED PRECEDING) AS cum_end,
           SUM(need) OVER (PARTITION BY product_id ORDER BY need DESC, branch_id
                           ROWS UNBOUNDED PRECEDING) - need AS cum_start
    FROM recv
)
SELECT TOP (40)
       r.product_id,
       d.branch_id AS from_branch,
       r.branch_id AS to_branch,
       CAST(
           CASE WHEN r.cum_end < d.cum_end THEN r.cum_end ELSE d.cum_end END
         - CASE WHEN r.cum_start > d.cum_start THEN r.cum_start ELSE d.cum_start END
       AS int) AS move_qty,
       r.dos AS receiver_days_of_cover
FROM rmatch AS r
JOIN dmatch AS d
  ON d.product_id = r.product_id
 AND r.cum_start < d.cum_end
 AND d.cum_start < r.cum_end
WHERE CASE WHEN r.cum_end < d.cum_end THEN r.cum_end ELSE d.cum_end END
    - CASE WHEN r.cum_start > d.cum_start THEN r.cum_start ELSE d.cum_start END
    >= (SELECT min_move FROM par)
ORDER BY r.dos ASC, move_qty DESC;
```

Notes on this template:

- `MAX(a, b)` works on SQL Server 2022 and later. On older versions write
  `CASE WHEN a > b THEN a ELSE b END`. Do this everywhere before it runs in production.
- `CASE WHEN s > 0 THEN s / d_day END` gives `NULL` for `d_day = 0` instead of a divide
  error. Keep the `WHERE d_day > 0` filter in the donor and receiver sets.
- The plan must also be written down. Materialise it nightly into a table such as
  `fact_transfer_plan (plan_date, product_id, from_branch, to_branch, move_qty, value, state)`
  so the console and the stores see the same list all week.

## Step 8: four data checks before you trust any of it

1. **Does stock move with sales?** Correlation between the daily drop in stock and daily
   units sold. If it is near zero, the stock column is not sales-driven, and every number
   above is noise.
2. **One snapshot per day per pair.** Duplicates double the stock and hide stockouts.
3. **Every branch + item that ever sold has a row at the snapshot.** A missing row is not
   zero stock. Treat it as unknown and list it, do not rank it.
4. **Do lead times and open purchase orders exist?** Without them, the plan can order what
   is already on its way and look correct while doing nothing.

### What your own data said

The risk engine was already tested on `retail_s1.duckdb`:

- correlation between daily stock change and units sold: **+0.00**
- lift at 25 rows: **1.07x** over picking pairs at random
- mean error of the days-to-stockout estimate: **159 days**

That file cannot support a transfer plan. Six hundred days of history and a clean item
master will not fix a stock column that does not follow sales. Check this first, before
the schema work, or the algorithm will produce beautiful, wrong moves.

## Step 9: how to prove it works

Backtest, four cutoffs, all data cut at the cutoff date:

| Measure | Target |
|---|---|
| Stockouts in the 14 days after the plan, receivers vs similar pairs with no transfer | Lower for receivers. This is the only number that matters. |
| Donors that went short after sending stock | Zero. If not zero, rule 1 is broken. |
| Sales value protected per move | Above 3x move cost. |
| Moves per week | Inside the store capacity you choose. |
| Share of pairs inside their target band, and spread of cover days per item across branches | Up and down. This is the "balanced" measure. |

Report a control group. Without it, a good week in sales looks like a good plan.

## Step 10: what I need from you

Exact column names, not descriptions:

**Stock snapshot (daily):** date, branch, item, quantity on hand. Optional but valuable:
reserved or locked quantity, in-transit quantity, cost per unit, bin or shelf capacity.

**Item master:** item id, name, pack or case size, unit cost, category, active flag.

**Sales at item grain:** date, branch, item, units, returns. Your current pack has
`AccountId` / `AccountName` (revenue account), not an item. `BI_DSR_Analytics` cannot
answer "which item sells where". Either the sales rows carry an item column somewhere, or
the stock system has its own sales table. This is the one hard blocker.

**Branch master:** branch id and code, region or district (for distance), type.

**Purchase orders:** item, branch, open quantity, expected date. Without this, inbound
stock is invisible.

**One decision:** is the snapshot opening or closing stock, and does its date match the
sales date of the same day? An off-by-one here shifts every number by one day of demand.

## How it fits the console

Same pattern as the stockout engine that already ships:

1. Add an intent check, for example `is_inventory_balance_request`.
2. Add a deterministic builder `run_deterministic_balance(eng, question)` that returns the
   SQL, the plan, and the assumptions it used (lead time, window, class table).
3. The model never writes the math. It only explains the plan in words, and it must repeat
   the assumptions.

That keeps the numbers stable from run to run, which a demo needs.
