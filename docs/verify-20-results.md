# The 20 questions, answered by the API

Server: http://127.0.0.1:8013

## Q1. What were total net sales and the number of invoices on the latest business date?

- answer_type: **sql** | sql_valid: **True** | 1634 ms | schema: bi-data-2026.12.2

```sql
SELECT ROUND(SUM(Net), 2) AS TotalNetSales, COUNT(DISTINCT InvoiceNo) AS InvoiceCount FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate = (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0);
```

chat: This query computes the total net sales and the total number of distinct invoices for the latest available business date in the analytics table.

## Q2. What are the total gross sales, discount and net sales for the last 7 days?

- answer_type: **sql** | sql_valid: **True** | 1059 ms | schema: bi-data-2026.12.2

```sql
SELECT ROUND(SUM(Gross), 2) AS TotalGrossSales, ROUND(SUM(Disc), 2) AS TotalDiscount, ROUND(SUM(Net), 2) AS TotalNetSales FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -7, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0);
```

chat: Here are the total gross sales, discounts, and net sales for the last 7 days, anchored to the latest business date in the analytics table.

## Q3. Show net sales and invoice count by branch on the latest business date, highest first.

- answer_type: **sql** | sql_valid: **True** | 928 ms | schema: bi-data-2026.12.2

```sql
SELECT BranchCode, BranchName, ROUND(SUM(Net), 2) AS NetSales, COUNT(DISTINCT InvoiceNo) AS InvoiceCount FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate = (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY BranchCode, BranchName ORDER BY NetSales DESC;
```

chat: Computing net sales and invoice count by branch for the latest business date, sorted by net sales in descending order.

## Q4. Top 10 branches by net sales in the last 30 days.

- answer_type: **sql** | sql_valid: **True** | 1049 ms | schema: bi-data-2026.12.2

```sql
SELECT TOP (10) [BranchCode], [BranchName], ROUND(SUM([Net]), 2) AS [TotalNetSales] FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0 AND [BusinessDate] > DATEADD(day, -30, (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0)) AND [BusinessDate] <= (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0) GROUP BY [BranchCode], [BranchName] ORDER BY [TotalNetSales] DESC;
```

chat: This query computes the top 10 branches by total net sales for the last 30 business days, anchored on the latest BusinessDate available in the dataset, filtering out deleted records.

## Q5. Net sales by month for the last 12 months.

- answer_type: **sql** | sql_valid: **True** | 1139 ms | schema: bi-data-2026.12.2

```sql
SELECT 
    YEAR(BusinessDate) AS [Year],
    MONTH(BusinessDate) AS [Month],
    ROUND(SUM(Net), 2) AS [NetSales]
FROM BI_DSR_Analytics
WHERE IsDeleted = 0
  AND BusinessDate >= DATEADD(month, -11, DATEFROMPARTS(YEAR((SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)), MONTH((SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)), 1))
  AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)
GROUP BY YEAR(BusinessDate), MONTH(BusinessDate)
ORDER BY YEAR(BusinessDate), MONTH(BusinessDate);
```

chat: Computing net sales grouped by month for the last 12 months based on the latest business date in the analytics table.

## Q6. Daily net sales and discount for the last 14 days.

- answer_type: **sql** | sql_valid: **True** | 1004 ms | schema: bi-data-2026.12.2

```sql
SELECT BusinessDate, ROUND(SUM(Net), 2) AS NetSales, ROUND(SUM(Disc), 2) AS TotalDiscount FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -14, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY BusinessDate ORDER BY BusinessDate DESC;
```

chat: The following query computes the daily net sales and total discounts for each of the last 14 days, anchored on the latest BusinessDate available in the data.

## Q7. Payment method breakdown for the last 30 days: cash, card, insurance, Nujoom, loyalty, credit, coupon, wallet and pay later.

- answer_type: **sql** | sql_valid: **True** | 1406 ms | schema: bi-data-2026.12.2

```sql
SELECT 
    ROUND(SUM(CashPaid), 2) AS TotalCash,
    ROUND(SUM(CardPaid), 2) AS TotalCard,
    ROUND(SUM(InsrPaid), 2) AS TotalInsurance,
    ROUND(SUM(NujoomPaid), 2) AS TotalNujoom,
    ROUND(SUM(LoyaltyPaid), 2) AS TotalLoyalty,
    ROUND(SUM(CreditPaid), 2) AS TotalCredit,
    ROUND(SUM(CouponPaid), 2) AS TotalCoupon,
    ROUND(SUM(Wallet), 2) AS TotalWallet,
    ROUND(SUM(PayLater), 2) AS TotalPayLater,
    ROUND(SUM(TotAmtPaid), 2) AS TotalAmtPaid,
    ROUND(SUM(Net), 2) AS NetSales
FROM BI_DSR_Analytics
WHERE IsDeleted = 0
  AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0))
  AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0);
```

chat: This query computes the payment method breakdown (Cash, Card, Insurance, Nujoom, Loyalty, Credit, Coupon, Wallet, and Pay Later) along with Total Paid and Net Sales for the last 30 days based on the latest available BusinessDate.

## Q8. Top 10 branches by average net sales per invoice in the last 30 days.

- answer_type: **sql** | sql_valid: **True** | 1089 ms | schema: bi-data-2026.12.2

```sql
SELECT TOP (10) [BranchCode], [BranchName], ROUND(CAST(SUM([Net]) AS decimal(18,4)) / NULLIF(COUNT(DISTINCT [InvoiceNo]), 0), 2) AS [AvgNetSalesPerInvoice] FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0 AND [BusinessDate] > DATEADD(day, -30, (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0)) AND [BusinessDate] <= (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0) GROUP BY [BranchCode], [BranchName] ORDER BY [AvgNetSalesPerInvoice] DESC;
```

chat: This query computes the top 10 branches by average net sales per invoice over the last 30 days, calculated relative to the latest business date in the dataset.

## Q9. Which branches have the highest discount rate in the last 30 days? Show the top 10.

- answer_type: **sql** | sql_valid: **True** | 1351 ms | schema: bi-data-2026.12.2

```sql
SELECT TOP (10) BranchCode, BranchName, ROUND(SUM(Disc) * 100.0 / NULLIF(SUM(Gross), 0), 2) AS DiscountRatePct, ROUND(SUM(Gross), 2) AS TotalGross, ROUND(SUM(Disc), 2) AS TotalDisc, ROUND(SUM(Net), 2) AS TotalNet FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY BranchCode, BranchName ORDER BY DiscountRatePct DESC;
```

chat: This query calculates the top 10 branches with the highest discount rate (total discount divided by gross sales) over the last 30 days based on the latest available business date in the analytics table. It ensures deleted rows are ignored, handles division safely, and rounds the resulting discount percentage to two decimal places.

## Q10. Net sales by area manager for the last 30 days.

- answer_type: **sql** | sql_valid: **True** | 992 ms | schema: bi-data-2026.12.2

```sql
SELECT AMCode, AMName, ROUND(SUM(Net), 2) AS NetSales FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY AMCode, AMName ORDER BY NetSales DESC;
```

chat: Computing total net sales grouped by area manager for the last 30 business days based on the latest available business date in the analytics table.

## Q11. Net sales by branch type for the last 30 days.

- answer_type: **sql** | sql_valid: **True** | 962 ms | schema: bi-data-2026.12.2

```sql
SELECT BranchType, ROUND(SUM(Net), 2) AS NetSales FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY BranchType ORDER BY NetSales DESC;
```

chat: Computing net sales grouped by branch type for the last 30 business days based on the latest available BusinessDate.

## Q12. Top 10 cashiers by net sales in the last 30 days, with the number of branches they worked in.

- answer_type: **sql** | sql_valid: **True** | 1075 ms | schema: bi-data-2026.12.2

```sql
SELECT TOP (10) UserCode, MAX(UserName) AS UserName, ROUND(SUM(Net), 2) AS TotalNetSales, COUNT(DISTINCT BranchCode) AS BranchCount FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY UserCode ORDER BY TotalNetSales DESC
```

chat: This query computes the top 10 cashiers by total net sales over the last 30 business days (anchored on the latest business date in the analytics table), along with the count of distinct branches each cashier worked in.

## Q13. For each cashier in the last 30 days: number of lines, number of invoices, total net sales and average net per invoice.

- answer_type: **sql** | sql_valid: **True** | 1170 ms | schema: bi-data-2026.12.2

```sql
SELECT UserCode, UserName, COUNT(*) AS LineCount, COUNT(DISTINCT InvoiceNo) AS InvoiceCount, ROUND(SUM(Net), 2) AS TotalNetSales, ROUND(CAST(SUM(Net) AS decimal(18,4)) / NULLIF(COUNT(DISTINCT InvoiceNo), 0), 2) AS AvgNetPerInvoice FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY UserCode, UserName ORDER BY TotalNetSales DESC
```

chat: Computing the number of lines, number of distinct invoices, total net sales, and average net per invoice for each cashier over the last 30 business days.

## Q14. Net sales by hour of the day for the last 7 days.

- answer_type: **sql** | sql_valid: **True** | 929 ms | schema: bi-data-2026.12.2

```sql
SELECT DATEPART(hour, InvoiceDate) AS [HourOfDay], ROUND(SUM(Net), 2) AS [NetSales] FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -7, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY DATEPART(hour, InvoiceDate) ORDER BY [HourOfDay];
```

chat: This query computes the net sales grouped by the hour of the day (0 through 23) based on the invoice time (InvoiceDate) for the last 7 trading days, anchored on the latest business date in the analytics table.

## Q15. Member and non-member sales for the last 30 days: invoices, net sales and average invoice value.

- answer_type: **sql** | sql_valid: **True** | 1159 ms | schema: bi-data-2026.12.2

```sql
SELECT 
    CASE WHEN [MemberCode] IS NOT NULL THEN 'Member' ELSE 'Non-Member' END AS [CustomerType],
    COUNT(DISTINCT [InvoiceNo]) AS [InvoiceCount],
    ROUND(SUM([Net]), 2) AS [NetSales],
    ROUND(CAST(SUM([Net]) AS decimal(18,4)) / NULLIF(COUNT(DISTINCT [InvoiceNo]), 0), 2) AS [AvgInvoiceValue]
FROM [BI_DSR_Analytics]
WHERE [IsDeleted] = 0
  AND [BusinessDate] > DATEADD(day, -30, (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0))
  AND [BusinessDate] <= (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0)
GROUP BY CASE WHEN [MemberCode] IS NOT NULL THEN 'Member' ELSE 'Non-Member' END;
```

chat: This query computes the number of unique invoices, net sales, and average invoice value for members (where MemberCode is not null) and non-members (where MemberCode is null) over the last 30 days based on the latest business date.

## Q16. Loyalty points gained and redeemed in the last 30 days, by branch, top 10 by points redeemed.

- answer_type: **sql** | sql_valid: **True** | 1164 ms | schema: bi-data-2026.12.2

```sql
SELECT TOP (10) [BranchCode], [BranchName], ROUND(SUM([PointsGained]), 2) AS [TotalPointsGained], ROUND(SUM([PointsRedeemed]), 2) AS [TotalPointsRedeemed] FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0 AND [BusinessDate] > DATEADD(day, -30, (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0)) AND [BusinessDate] <= (SELECT MAX([BusinessDate]) FROM [BI_DSR_Analytics] WHERE [IsDeleted] = 0) GROUP BY [BranchCode], [BranchName] ORDER BY SUM([PointsRedeemed]) DESC;
```

chat: This query computes the total loyalty points gained and redeemed by branch over the last 30 days, based on the latest BusinessDate in the analytics table. It returns the top 10 branches ordered descending by points redeemed.

## Q17. For the latest business date: how many shift sessions, how many are still open, and what is the total opening balance?

- answer_type: **sql** | sql_valid: **True** | 1081 ms | schema: bi-data-2026.12.2

```sql
SELECT COUNT(*) AS TotalSessions, SUM(CASE WHEN dt_End IS NULL THEN 1 ELSE 0 END) AS OpenSessions, ROUND(CAST(SUM(OpnBal) AS decimal(18,4)), 2) AS TotalOpeningBalance FROM BI_DSR_Session WHERE CAST(dt_Start AS date) = (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0);
```

chat: The query calculates the total number of shift sessions, the number of open sessions (where the end time is NULL), and the sum of the opening balances (OpnBal) for sessions starting on the latest BusinessDate found in the analytics table.

## Q18. Cash and card reconciliation for the latest business date: compare the session totals with the sum of the invoice lines per branch.

- answer_type: **sql** | sql_valid: **True** | 1859 ms | schema: bi-data-2026.12.2

```sql
WITH LatestDate AS (
    SELECT MAX(BusinessDate) AS MaxDate
    FROM BI_DSR_Analytics
    WHERE IsDeleted = 0
),
SessionTotals AS (
    SELECT 
        s.Branch_Id,
        SUM(CAST(ISNULL(s.CashD, 0) AS decimal(19,4))) AS SessionCash,
        SUM(CAST(ISNULL(s.CardD, 0) AS decimal(19,4))) AS SessionCard
    FROM BI_DSR_Session s
    INNER JOIN LatestDate ld ON CAST(s.dt_Start AS date) = ld.MaxDate
    GROUP BY s.Branch_Id
),
LineTotals AS (
    SELECT 
        a.BranchId,
        a.BranchCode,
        a.BranchName,
        SUM(a.CashPaid) AS LineCash,
        SUM(a.CardPaid) AS LineCard
    FROM BI_DSR_Analytics a
    CROSS JOIN LatestDate ld
    WHERE a.IsDeleted = 0 
      AND a.BusinessDate = ld.MaxDate
    GROUP BY a.BranchId, a.BranchCode, a.BranchName
)
SELECT TOP (100)
    l.BranchCode,
    l.BranchName,
    ROUND(s.SessionCash, 2) AS SessionCashTotal,
    ROUND(l.LineCash, 2) AS LineCashTotal,
    ROUND(s.SessionCash - l.LineCash, 2) AS CashDifference,
    ROUND(s.SessionCard, 2) AS SessionCardTotal,
    ROUND(l.LineCard, 2) AS LineCardTotal,
    ROUND(s.SessionCard - l.LineCard, 2) AS CardDifference
FROM LineTotals l
LEFT JOIN SessionTotals s ON l.BranchId = s.Branch_Id
ORDER BY l.BranchCode;
```

chat: Comparing session cash and card totals (from BI_DSR_Session aggregated per session) with the sum of cash and card paid on invoice lines (from BI_DSR_Analytics) for the latest business date per branch.

## Q19. Net sales and invoices by sales channel for the last 30 days.

- answer_type: **sql** | sql_valid: **True** | 1089 ms | schema: bi-data-2026.12.2

```sql
SELECT TOP (100) ChannelType, ROUND(SUM(Net), 2) AS TotalNetSales, ROUND(SUM(Gross), 2) AS TotalGrossSales, ROUND(SUM(Disc), 2) AS TotalDiscounts, COUNT(DISTINCT InvoiceNo) AS InvoiceCount FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0) GROUP BY ChannelType ORDER BY TotalNetSales DESC;
```

chat: This query computes the total net sales, gross sales, discounts, and distinct invoice counts broken down by each sales channel for the last 30 days, anchored on the latest business date in the analytics table.

## Q20. For the last 30 days: how many business days, branches and cashiers had sales, and what is the average net sales per branch per business day?

- answer_type: **sql** | sql_valid: **True** | 1148 ms | schema: bi-data-2026.12.2

```sql
SELECT COUNT(DISTINCT BusinessDate) AS BusinessDaysCount, COUNT(DISTINCT BranchCode) AS BranchesCount, COUNT(DISTINCT UserCode) AS CashiersCount, ROUND(SUM(Net), 2) AS TotalNetSales, ROUND(CAST(SUM(Net) AS decimal(18,4)) / NULLIF(CAST(COUNT(DISTINCT BranchCode) * COUNT(DISTINCT BusinessDate) AS decimal(18,4)), 0), 2) AS AvgNetSalesPerBranchPerDay FROM BI_DSR_Analytics WHERE IsDeleted = 0 AND BusinessDate > DATEADD(day, -30, (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0)) AND BusinessDate <= (SELECT MAX(BusinessDate) FROM BI_DSR_Analytics WHERE IsDeleted = 0);
```

chat: This query computes the number of distinct business days, branches, and cashiers with sales over the last 30 days, along with the total net sales and the average net sales per branch per business day.


Questions asked in this run: **20**, valid SQL: **20**
