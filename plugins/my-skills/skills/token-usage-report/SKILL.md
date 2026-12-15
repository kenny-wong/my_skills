---
name: token-usage-report
description: Make an HTML report of the user's Claude Code token usage on this PC - total, per day, per project, per model, for each subscription period (Pro, Max) - with what the same use would cost at API prices, the plan prices beside it, and a GBP / HKD / USD switch. Keeps its own ledger of token counts so totals survive the transcript cleanup. Also makes a month-by-month page, with a tab for each month and an All tab. Use whenever the user asks how many tokens they have used, for usage month by month or per month, for a usage / token / cost report, what their usage would cost on the API, whether Pro or Max is worth it, usage in the last subscription, month or week, or to update or redo the usage report, even without naming the skill.
argument-hint: "[periods, e.g. 'last Max subscription', 'since 1 Dec', 'all']"
---

# Token usage report

`scripts/report.py` does the counting, pricing, page and checks (Python, standard library only). Your part is the three things it can't know: the subscription periods, today's prices, and what to tell the user.

```bash
python "${CLAUDE_SKILL_DIR}/scripts/report.py" scan
```

The user's own data is in the state folder, `~/.claude/token-usage-report/` (`state/` below). It is outside the skill so that updating or removing the skill doesn't lose it. `assets/` is in the skill's folder, `${CLAUDE_SKILL_DIR}`.

| File | What it is |
|---|---|
| `state/config.json` | the subscription periods, what was paid, notes. `end: null` = still running. Missing on a new install: ask for the periods (or find them in the receipts) and start from `assets/config.example.json` |
| `state/ledger.sqlite` | one row per response (counts, model, folder name, time; no conversation text). Don't delete it: for older months it is the only record left |
| `assets/prices.json` | API prices per model and plan prices, with the date each was checked |
| `state/projects.json` | optional: rules from the folder each response ran in (and its git branch) to a project name, as in `assets/projects.example.json` |
| `assets/template.html` | the page for subscription periods |
| `assets/months.html` | the month-by-month page |

## Steps

1. **`scan`** adds new transcripts to the ledger and prints the months on record, where records may be missing, models without a price, the known periods and the account's current plan.

2. **Periods.** Default to every period in `state/config.json`. For "my last Max subscription", "this month" or "since 1 Dec", write a config with only those periods to the scratchpad and pass its path to `build`; keep `state/config.json` as the full history.
   Has a running period ended, or the plan changed? Compare the account's plan in the scan output with the last period, and look for newer receipts in Gmail (ToolSearch `select:mcp__claude_ai_Gmail__search_threads,mcp__claude_ai_Gmail__get_thread`; query `from:stripe.com anthropic after:<last start>`). The receipt gives the plan, its dates, the price before and after VAT and any credit; the mail's time is the time of the switch. Then close the old period and add the new one:
   - `paid_with_tax`: the amount on the receipt.
   - `plan_cost_before_tax`: the plan price before VAT, less any "unused time" credit that came back on the next receipt. This is what the API price is compared with, as API prices are before tax too.
   - No receipt found or no Gmail: leave both amounts out (the comparison table is then left out) and ask the user for the dates only if the scan doesn't settle them.

3. **Prices.** If `prices.json` was checked more than about two weeks ago, or the scan names a model without a price, read the official pages again (`web-fetch` agent, or WebFetch) and update the values and both `checked` dates:
   - API: https://platform.claude.com/docs/en/about-claude/pricing (cache read rates and long-prompt tiers differ by model, so copy every column; don't work them out).
   - Plans: https://claude.com/pricing for US prices. The page gives no UK prices: those come from the receipts. Add a plan when the user starts using it.

   Never price from memory; say so if a page can't be read and keep the older date.

4. **`build`** writes `~/Documents/claude-code-usage-<start>-to-<end>.html`, with today's European Central Bank rates:
   ```bash
   python "${CLAUDE_SKILL_DIR}/scripts/report.py" build [config.json] [--out FILE] [--force]
   ```
   It stops rather than guess on a missing price or overlapping periods, and won't replace an existing report without `--force`. Use that when the user asked to update that report.

   **Month by month** ("summarise by month", "usage per month", "a tab for each month"): `months` instead of `build`. It needs no periods or receipts, so skip step 2. It writes `~/Documents/claude-code-usage-by-month-<first>-to-<last>.html`, with an All tab (a month-by-month table, and projects and models with a column per month) and a tab for each calendar month in this PC's local time:
   ```bash
   python "${CLAUDE_SKILL_DIR}/scripts/report.py" months [--from YYYY-MM] [--to YYYY-MM] [--out FILE] [--force]
   ```
   A month marked INCOMPLETE is a minimum, and the page compares a month with the one before only per day and only when both are complete.

5. **`shots`** takes a desktop and a phone screenshot and clicks through the currencies (on the month page, through every tab in every currency):
   ```bash
   python "${CLAUDE_SKILL_DIR}/scripts/report.py" shots "<report>" "<scratchpad folder>"
   ```
   Every line must say `ok`. Read both pictures, mainly when the number of periods changed.

6. **Open it** in a visible browser window.

## Getting the numbers right

- A period marked INCOMPLETE is a minimum: write "at least". Claude Code deletes transcripts after `cleanupPeriodDays` (30 unless set in `~/.claude/settings.json`); `scan` prints from when records may be missing. The ledger closes this gap as long as the skill runs at least once per cleanup period; `scan` alone is enough.
- Nearly all tokens are cache reads (98% in practice). Always give the figure without them too, or the total misleads.
- Name the currency on every amount (GBP, HKD, USD), never a bare "$": US and Hong Kong dollars are easily mixed up.
- The API price is an estimate at today's prices, not money they paid.
- It covers Claude Code on this PC only: not claude.ai chats, cloud sessions or other computers.

## Changing the report

Edit `assets/template.html` (or `assets/months.html`) for the page and `report.py` for the figures, then run `build` (or `months`) and `shots` again. Period colours are fixed slots in an order checked for colour blindness, so add to the end and don't reorder; 8 periods is the limit. Ranges over 120 days are drawn by week.

The report and `state/` hold the user's project names and payments. Keep them on this PC: don't publish, commit or upload them unless the user asks. Anything personal belongs in `state/`, so that the rest of the skill can be shared.

## Report back

Short: the total with and without cache reads, the API price and plan cost for each period (each month, for the month page), the biggest project and model, what is incomplete, and the file's full path.
