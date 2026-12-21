-- VENIX AI - 20 ACCURACY QUESTIONS FOR THE LIVE SQL SERVER (BI_Data)
-- =====================================================================
-- What this file is:
--   * 20 business questions your users type in the chat.
--   * The SQL we expect for each question. This is the "correct answer key".
--   * What to compare in the dashboard.
--
-- How to use it (about 20 minutes, no rows leave the server):
--   1. Send one question to the API (or the chat).
--   2. Run the SQL that the API returns in SSMS on the live server.
--   3. Run the expected SQL below in SSMS too, or read its numbers.
--   4. Compare the two result sets, then compare with the dashboard card.
--   5. Reply to us with only: "Q7 correct" or "Q7 wrong: API gave X, expected Y".
--
-- Rule for grading:
--   * Check the numbers, the grouping and the period. Formatting does not count.
--   * Wrong number or wrong filter = wrong, even when the SQL runs.
--   * A question that needs a table we do not have (product, customer, stock)
--     must be refused in chat. It must not invent SQL.
--
-- Dialect: Microsoft SQL Server (T-SQL), database BI_Data, schema dbo.
-- The tables hold one row per invoice line (BI_DSR_Analytics) and one row per
-- cashier shift session (BI_DSR_Session).
--
-- Two rules in every query:
--   IsDeleted = 0                deleted rows never count
--   anchor = MAX(BusinessDate)   "last N days" ends on the last day of DATA,
--                                not on GETDATE(). A backup can be old.
-- =====================================================================


-- ---------------------------------------------------------------------
-- Q1. What were total net sales and the number of invoices on the
--     latest business date?
-- Compare: dashboard "Net sales" and "Invoices" for the latest open day.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT anchor.D AS BusinessDate,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate = anchor.D
GROUP BY anchor.D;


-- ---------------------------------------------------------------------
-- Q2. What are the total gross sales, discount and net sales for the last
--     7 days?  "Total" means one row, not one row per day.
-- Compare: dashboard totals for the last 7 trading days.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT ROUND(SUM(a.Gross), 2) AS GrossSales,
       ROUND(SUM(a.Disc), 2) AS Discount,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -7, anchor.D)
  AND a.BusinessDate <= anchor.D;


-- ---------------------------------------------------------------------
-- Q3. Show net sales and invoice count by branch on the latest business
--     date, highest first.
-- Compare: branch table on the dashboard for that date.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT a.BranchCode,
       a.BranchName,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate = anchor.D
GROUP BY a.BranchCode, a.BranchName
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q4. Top 10 branches by net sales in the last 30 days.
-- Compare: dashboard "Top branches, last 30 days".
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT TOP (10) a.BranchCode,
       a.BranchName,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.BranchCode, a.BranchName
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q5. Net sales by month for the last 12 months.
--     12 rows, no partial 13th month.
-- Compare: monthly trend chart, last 12 points.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT DATEFROMPARTS(YEAR(a.BusinessDate), MONTH(a.BusinessDate), 1) AS MonthStart,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate >= DATEADD(month, -11, DATEFROMPARTS(YEAR(anchor.D), MONTH(anchor.D), 1))
  AND a.BusinessDate <= anchor.D
GROUP BY DATEFROMPARTS(YEAR(a.BusinessDate), MONTH(a.BusinessDate), 1)
ORDER BY MonthStart;


-- ---------------------------------------------------------------------
-- Q6. Daily net sales and discount for the last 14 days.
-- Compare: daily trend chart, last 14 trading days.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT a.BusinessDate,
       ROUND(SUM(a.Disc), 2) AS Discount,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -14, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.BusinessDate
ORDER BY a.BusinessDate;


-- ---------------------------------------------------------------------
-- Q7. Payment method breakdown for the last 30 days: cash, card,
--     insurance, Nujoom, loyalty, credit, coupon, wallet, pay later.
-- Compare: dashboard payment split.
-- Look at: the sum of the parts should equal TotAmtPaid. If it does not,
-- the difference is a data issue, not a query issue.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT ROUND(SUM(a.CashPaid), 2) AS CashPaid,
       ROUND(SUM(a.CardPaid), 2) AS CardPaid,
       ROUND(SUM(a.InsrPaid), 2) AS InsrPaid,
       ROUND(SUM(a.NujoomPaid), 2) AS NujoomPaid,
       ROUND(SUM(a.LoyaltyPaid), 2) AS LoyaltyPaid,
       ROUND(SUM(a.CreditPaid), 2) AS CreditPaid,
       ROUND(SUM(a.CouponPaid), 2) AS CouponPaid,
       ROUND(SUM(a.Wallet), 2) AS Wallet,
       ROUND(SUM(a.PayLater), 2) AS PayLater,
       ROUND(SUM(a.TotAmtPaid), 2) AS TotAmtPaid
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D;


-- ---------------------------------------------------------------------
-- Q8. Top 10 branches by average net sales per invoice in the last 30 days.
--     "Top by X" means sort by X. Here X is the average invoice value, not the total.
-- Compare: dashboard average basket / average invoice.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT TOP (10) a.BranchCode,
       a.BranchName,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices,
       ROUND(SUM(a.Net), 2) AS NetSales,
       ROUND(SUM(a.Net) / NULLIF(COUNT(DISTINCT a.InvoiceNo), 0), 2) AS AvgInvoiceValue
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.BranchCode, a.BranchName
ORDER BY AvgInvoiceValue DESC;


-- ---------------------------------------------------------------------
-- Q9. Which branches have the highest discount rate in the last 30 days?
--     Show the top 10.
-- Compare: dashboard discount percentage per branch.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT TOP (10) a.BranchCode,
       a.BranchName,
       ROUND(SUM(a.Gross), 2) AS GrossSales,
       ROUND(SUM(a.Disc), 2) AS Discount,
       ROUND(CAST(SUM(a.Disc) AS decimal(18,4)) * 100 / NULLIF(SUM(a.Gross), 0), 2) AS DiscountPercent
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.BranchCode, a.BranchName
ORDER BY DiscountPercent DESC;


-- ---------------------------------------------------------------------
-- Q10. Net sales by area manager for the last 30 days.
-- Compare: dashboard area manager summary.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT a.AMCode,
       a.AMName,
       COUNT(DISTINCT a.BranchId) AS Branches,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.AMCode, a.AMName
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q11. Net sales by branch type for the last 30 days.
-- Compare: dashboard branch type split.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT a.BranchType,
       COUNT(DISTINCT a.BranchId) AS Branches,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.BranchType
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q12. Top 10 cashiers by net sales in the last 30 days, with the number
--      of branches they worked in.
-- Compare: dashboard cashier ranking.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT TOP (10) a.UserCode,
       a.UserName,
       COUNT(DISTINCT a.BranchId) AS Branches,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.UserCode, a.UserName
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q13. For each cashier in the last 30 days: number of lines, number of
--      invoices, total net sales and average net per invoice.
-- Compare: cashier productivity report.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT a.UserCode,
       a.UserName,
       COUNT(*) AS Lines,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices,
       ROUND(SUM(a.Net), 2) AS NetSales,
       ROUND(SUM(a.Net) / NULLIF(COUNT(DISTINCT a.InvoiceNo), 0), 2) AS AvgInvoiceValue
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.UserCode, a.UserName
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q14. Net sales by hour of the day for the last 7 days.
-- Compare: hourly sales chart.
-- Note: the hour comes from InvoiceDate. The period filter uses BusinessDate.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT DATEPART(hour, a.InvoiceDate) AS HourOfDay,
       ROUND(SUM(a.Net), 2) AS NetSales,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -7, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY DATEPART(hour, a.InvoiceDate)
ORDER BY HourOfDay;


-- ---------------------------------------------------------------------
-- Q15. Member and non-member sales for the last 30 days: invoices, net
--      sales and average invoice value.
-- Compare: loyalty vs walk-in split on the dashboard.
-- A member row has a value in MemberCode. A non-member row has NULL.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT CASE WHEN a.MemberCode IS NULL THEN 'Non-member' ELSE 'Member' END AS CustomerType,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices,
       COUNT(DISTINCT a.MemberCode) AS Members,
       ROUND(SUM(a.Net), 2) AS NetSales,
       ROUND(SUM(a.Net) / NULLIF(COUNT(DISTINCT a.InvoiceNo), 0), 2) AS AvgInvoiceValue
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY CASE WHEN a.MemberCode IS NULL THEN 'Non-member' ELSE 'Member' END
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q16. Loyalty points gained and redeemed in the last 30 days, by branch,
--      top 10 by points redeemed.
-- Compare: loyalty points report.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT TOP (10) a.BranchCode,
       a.BranchName,
       ROUND(SUM(a.PointsGained), 2) AS PointsGained,
       ROUND(SUM(a.PointsRedeemed), 2) AS PointsRedeemed
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY a.BranchCode, a.BranchName
ORDER BY PointsRedeemed DESC;


-- ---------------------------------------------------------------------
-- Q17. For the latest business date: how many shift sessions, how many
--      are still open, and what is the total opening balance?
-- Compare: session and drawer summary.
-- Note: BI_DSR_Session holds session totals. Never add them to the fact
-- table in the same sum, or the money counts twice.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT anchor.D AS BusinessDate,
       COUNT(*) AS Sessions,
       SUM(CASE WHEN s.dt_End IS NULL THEN 1 ELSE 0 END) AS OpenSessions,
       ROUND(SUM(CAST(s.OpnBal AS decimal(18,4))), 2) AS TotalOpeningBalance
FROM BI_DSR_Session AS s
CROSS JOIN anchor
WHERE CAST(s.dt_Start AS date) = anchor.D
GROUP BY anchor.D;


-- ---------------------------------------------------------------------
-- Q18. Cash and card reconciliation for the latest business date:
--      compare session totals with the sum of the invoice lines.
-- Compare: dashboard cash and card totals, and the session report.
-- Expected: CashDiff and CardDiff are 0.00. A small difference is normal
-- when a session crosses midnight.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
),
sess AS (
    SELECT s.Id, s.Branch_Id, s.CashD, s.CardD
    FROM BI_DSR_Session AS s
    CROSS JOIN anchor
    WHERE CAST(s.dt_Start AS date) = anchor.D
),
fact AS (
    SELECT a.PosSessId,
           SUM(a.CashPaid) AS CashPaid,
           SUM(a.CardPaid) AS CardPaid
    FROM BI_DSR_Analytics AS a
    WHERE a.IsDeleted = 0
      AND a.PosSessId IS NOT NULL
    GROUP BY a.PosSessId
)
SELECT sess.Branch_Id AS BranchId,
       ROUND(SUM(CAST(sess.CashD AS decimal(18,4))), 2) AS SessionCash,
       ROUND(SUM(CAST(fact.CashPaid AS decimal(18,4))), 2) AS FactCash,
       ROUND(SUM(CAST(sess.CashD AS decimal(18,4))) - SUM(CAST(fact.CashPaid AS decimal(18,4))), 2) AS CashDiff,
       ROUND(SUM(CAST(sess.CardD AS decimal(18,4))), 2) AS SessionCard,
       ROUND(SUM(CAST(fact.CardPaid AS decimal(18,4))), 2) AS FactCard,
       ROUND(SUM(CAST(sess.CardD AS decimal(18,4))) - SUM(CAST(fact.CardPaid AS decimal(18,4))), 2) AS CardDiff
FROM sess
LEFT JOIN fact ON fact.PosSessId = sess.Id
GROUP BY sess.Branch_Id
ORDER BY BranchId;


-- ---------------------------------------------------------------------
-- Q19. Net sales and invoices by sales channel for the last 30 days.
-- Compare: dashboard channel split. ChannelType is text.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
)
SELECT COALESCE(a.ChannelType, 'Unknown') AS ChannelType,
       COUNT(DISTINCT a.InvoiceNo) AS Invoices,
       ROUND(SUM(a.Net), 2) AS NetSales
FROM BI_DSR_Analytics AS a
CROSS JOIN anchor
WHERE a.IsDeleted = 0
  AND a.BusinessDate > DATEADD(day, -30, anchor.D)
  AND a.BusinessDate <= anchor.D
GROUP BY COALESCE(a.ChannelType, 'Unknown')
ORDER BY NetSales DESC;


-- ---------------------------------------------------------------------
-- Q20. For the last 30 days: how many business days, branches and
--      cashiers had sales, and what is the average net sales per branch
--      per business day?
-- Compare: dashboard summary and average sales per branch per day.
-- ---------------------------------------------------------------------
WITH anchor AS (
    SELECT MAX(BusinessDate) AS D
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
),
windowed AS (
    SELECT a.*
    FROM BI_DSR_Analytics AS a
    CROSS JOIN anchor
    WHERE a.IsDeleted = 0
      AND a.BusinessDate > DATEADD(day, -30, anchor.D)
      AND a.BusinessDate <= anchor.D
)
SELECT COUNT(DISTINCT BusinessDate) AS BusinessDays,
       COUNT(DISTINCT BranchId) AS Branches,
       COUNT(DISTINCT UserId) AS Cashiers,
       ROUND(SUM(Net), 2) AS NetSales,
       ROUND(SUM(Net) / NULLIF(COUNT(DISTINCT BusinessDate) * COUNT(DISTINCT BranchId), 0), 2) AS AvgNetPerBranchPerDay
FROM windowed;


-- =====================================================================
-- CHECKS THAT ARE NOT SCORED (run them once, tell us the ANSWER only)
-- =====================================================================
-- These checks reveal a rule, not a number. Send back one line each,
-- for example: "DocType: 1 = sales, 2 = return".
--
-- C1. What are the document types and how many rows does each have?
--     SELECT DocType, COUNT(*) AS Rows, ROUND(SUM(Net), 2) AS Net
--     FROM BI_DSR_Analytics
--     WHERE IsDeleted = 0
--     GROUP BY DocType
--     ORDER BY Rows DESC;
--
-- C2. Are returns stored as negative Net rows?
--     SELECT COUNT(*) AS NegativeRows
--     FROM BI_DSR_Analytics
--     WHERE IsDeleted = 0 AND Net < 0;
--
-- C3. How many rows are soft-deleted?
--     SELECT IsDeleted, COUNT(*) AS Rows
--     FROM BI_DSR_Analytics
--     GROUP BY IsDeleted;
--
-- C4. Do the payment parts add up to TotAmtPaid?
--     SELECT TOP (20) RowId, Gross, Disc, Net, TotAmtPaid,
--            ROUND(CashPaid + CardPaid + InsrPaid + NujoomPaid + LoyaltyPaid
--                  + CreditPaid + CouponPaid + Wallet + PayLater - TotAmtPaid, 4) AS PartDiff
--     FROM BI_DSR_Analytics
--     WHERE IsDeleted = 0
--     ORDER BY ABS(CashPaid + CardPaid + InsrPaid + NujoomPaid + LoyaltyPaid
--                  + CreditPaid + CouponPaid + Wallet + PayLater - TotAmtPaid) DESC;
--
-- C5. Is Net always Gross - Disc?
--     SELECT COUNT(*) AS RowsWhereNetDiffers
--     FROM BI_DSR_Analytics
--     WHERE IsDeleted = 0 AND ABS(Net - (Gross - Disc)) > 0.01;
--
-- C6. What is the first and last BusinessDate?
--     SELECT MIN(BusinessDate) AS FirstDate, MAX(BusinessDate) AS LastDate
--     FROM BI_DSR_Analytics
--     WHERE IsDeleted = 0;
--     (We put these two dates in semantics.json "coverage", so "last month"
--      becomes a real date range instead of a MAX() anchor.)
