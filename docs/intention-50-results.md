# 50-question intention test

Purpose: check not only that the SQL is valid, but that it answers the question that was
asked. The 20-question test compared output with Gemini; this test checks the intention
against the schema pack and the business rules, with no database attached.

Run: `py -3 _qa/intention_50.py http://127.0.0.1:8015 _qa/intention_50_results`
Re-score a saved run: `py -3 _qa/intention_50.py --rescore`
Raw answers: `_qa/intention_50_results.jsonl` (run 2), `_qa/intention_50_run1_raw.jsonl` (run 1).

## Result

| Run | All checks passed | Known wrong answer |
|---|---|---|
| 1 (before fixes, `bi-data-2026.12.3`) | 44 / 50 | 6 |
| 2 (after fixes, `bi-data-2026.12.4`) | 49 / 50 | 1 |

Every answer in run 2 is valid T-SQL and uses only pack tables and columns. Average
latency 6.4 s, slowest 44.7 s.

## What run 1 found

The SQL was valid in all 50 cases, but six answers did not match the question:

1. **"Yesterday" was ignored twice** (Q02, Q20). The query used
   `BusinessDate = MAX(BusinessDate)`, which is the latest day, not the day before.
2. **A "last month" window covered two months, three times** (Q24, Q41, Q46). The window
   was built as `DATEADD(month, -1, DATEFROMPARTS(YEAR(DATEADD(month, -1, anchor)), ...))`,
   so it started on the first day of the month before last.
3. **A branch that is not in the list got a code** (Q26). "Shahidi" is not a branch in
   the list; the model picked `BranchCode = '183'` (Kulud Sh haniya) and said so. The
   answer is arithmetically valid and business-wrong.

This is the same class as the query from the demo: it was syntactically valid, so the
schema checker passed it and nothing asked the model to try again.

## Fixes made

- `branches.py`: a bracketed tag is dropped before matching, so "Kulud Salwa 2 (HUB)"
  matches "salwa 2". 33 of the 166 names carry such a tag, and the hint missed all of
  them before.
- `schema/semantics.json` (`bi-data-2026.12.4`): three rules.
  - "yesterday" = `DATEADD(day, -1, anchor)`, not the latest date;
  - a "last month" window covers exactly one month, with no second `DATEADD(month, -1, ...)`;
  - a branch name that is not in the list must not become a branch code.
- `schema_pack.normalize_sql`: `_fix_month_shift` collapses the double month shift and
  reports it as a note. This repairs the query even when the model repeats the mistake.
  Covered by `tests/test_api_v1.py::test_last_month_window_covers_one_month`.
- Checks: `ruff` clean, 41 pytest and 49 unittest pass.

The demo query
`... (BranchName LIKE '%Salwa 2%' OR BranchCode LIKE '%Salwa 2%')` is now normalized to
`[BranchName] LIKE '%Salwa%2%'` on both sides.

## Still open

- **Q26 (the one failure):** an area manager name in a branch question is guessed as a
  branch. The safe behaviour is to ask which branch the user means. The pack has no area
  manager list, so the model should not turn a person name into a code.
- **No execution check.** Without SQL Server, row values are never compared. A bad join
  can still give a valid query with wrong numbers (for example, a session total joined to
  invoice lines). Only a read-only connection or SSMS runs close this gap.
- **"Last week" has two meanings in one run:** Q03 used the previous ISO week, Q13 used
  two trailing 7-day windows. One definition must be chosen.
- **Latency varies:** one question took 240 s on run 2 (the client timed out, then the
  rerun took 10 s). Show a spinner and a retry on the client.

## Next moves, in order

1. Put these checks inside the app, so the model gets one automatic retry before a wrong
   query reaches the dashboard. This is the feedback and retry loop, and it would have
   caught the demo query.
2. Add the feedback endpoint (`/api/v1/ask` already returns SQL and a valid flag): record
   a thumbs-down with the question and SQL, so failures become test cases.
3. Prove the numbers: run the 20-question and 50-question SQL in SSMS, or give the app a
   read-only login.
4. Choose one definition of "last week" and put it in the pack.
5. Run this suite before every demo and after every pack change.

## Full results

| ID | Question | Run 1 | Run 2 |
|---|---|---|---|
| Q01 | What were total net sales on the latest business date? | 9/9 | 9/9 |
| Q02 | How many invoices were sold yesterday? | 9/10 | 10/10 |
| Q03 | What are the total gross sales and total discount for last week? | 9/9 | 9/9 |
| Q04 | What is the average net sales per invoice for last month? | 8/8 | 8/8 |
| Q05 | How much money did we collect last month? | 9/9 | 9/9 |
| Q06 | What were total net sales and total amount paid this year? | 9/9 | 9/9 |
| Q07 | What is the total discount given yesterday? | 9/9 | 9/9 |
| Q08 | What is the net sales and invoice count for the last 30 days? | 9/9 | 9/9 |
| Q09 | Show daily net sales and invoice count for the last 14 days. | 9/9 | 9/9 |
| Q10 | Show monthly net sales for the last 12 months. | 9/9 | 9/9 |
| Q11 | Net sales by hour of the day for last week. | 8/8 | 8/8 |
| Q12 | Show net sales by week for this year. | 8/8 | 8/8 |
| Q13 | Compare this week with last week: net sales and invoice count. | 9/9 | 9/9 |
| Q14 | Show daily net sales by branch for the last 7 days. | 9/9 | 9/9 |
| Q15 | Top 10 branches by net sales last month. | 11/11 | 11/11 |
| Q16 | Top 5 cashiers by invoice count last month. | 11/11 | 11/11 |
| Q17 | Which 3 branches had the highest discount last month? | 10/10 | 10/10 |
| Q18 | Bottom 5 branches by net sales last month. | 10/10 | 10/10 |
| Q19 | net sales of Kulud Vendome UG last week | 9/9 | 9/9 |
| Q20 | sales at kulud al wakra 2 yesterday | 9/10 | 10/10 |
| Q21 | cash sales at kulud azizia 3 last month | 9/9 | 9/9 |
| Q22 | top 5 cashiers in kulud vendom ug this month | 10/10 | 10/10 |
| Q23 | which area manager is over kulud salwa 2 | 8/8 | 8/8 |
| Q24 | total sales for branch 103 last month | 8/9 | 9/9 |
| Q25 | net sales by branch type last month | 9/9 | 9/9 |
| Q26 | net sales of the shahidi branch last week | 7/7 | 7/8 |
| Q27 | Rank cashiers by total net sales last 30 days, with gross sales and discounts. | 11/11 | 11/11 |
| Q28 | How many cashiers had sales last month? | 8/8 | 8/8 |
| Q29 | Net sales by area manager last month. | 8/8 | 8/8 |
| Q30 | How many area managers are there? | 7/7 | 7/7 |
| Q31 | Which branches does area manager Fawzy cover? | 7/7 | 7/7 |
| Q32 | Payment breakdown for last 30 days: cash, card, insurance, Nujoom, loyalty, credit, coupon, wallet and pay later. | 16/16 | 16/16 |
| Q33 | How much was paid by card and by cash last month? | 9/9 | 9/9 |
| Q34 | Loyalty points gained and redeemed last month by branch. | 10/10 | 10/10 |
| Q35 | Member and non-member net sales last month: invoices and net sales. | 8/8 | 8/8 |
| Q36 | How many invoices used a coupon last month? | 9/9 | 9/9 |
| Q37 | Net sales by sales channel last month. | 8/8 | 8/8 |
| Q38 | How many shift sessions were there last month? | 6/7 | 7/7 |
| Q39 | What is the total opening balance of sessions yesterday? | 8/8 | 8/8 |
| Q40 | How many sessions are still open? | 7/7 | 7/7 |
| Q41 | What is the average session duration in minutes last month? | 7/8 | 8/8 |
| Q42 | Cash total from sessions and cash from invoice lines last month: compare them. | 9/9 | 9/9 |
| Q43 | Which branch had the most sessions last month? | 8/8 | 8/8 |
| Q44 | Cash and card totals per branch from sessions yesterday. | 9/9 | 9/9 |
| Q45 | Top 10 invoices by net sales, with their line count. | 9/9 | 9/9 |
| Q46 | What is the average basket value last month? | 8/9 | 9/9 |
| Q47 | Compare total net sales from the fact table with the session totals last month. | 8/8 | 8/8 |
| Q48 | What is the profit margin last month? | 2/2 | 2/2 |
| Q49 | Show the top 10 products by quantity sold last month. | 2/2 | 2/2 |
| Q50 | List the phone numbers of loyalty members. | 2/2 | 2/2 |
