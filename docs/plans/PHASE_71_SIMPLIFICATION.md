# Phase 71+: repairs and simplification

_Written 2026-12-22 from four code audits (backend errors, backend architecture, frontend, build and
docs). Branch: `refactor/phase-71-repairs`, on top of `refactor/data-layer`._

## 1. Architecture options

| Option | What changes | Gain | Cost and risk |
|---|---|---|---|
| **A. Simplify in place (recommended)** | Same stack. One FRED client, one cache layer, the screener on the main store, dead code gone | Removes the causes of the bugs we found; every step ships alone and is covered by the existing tests | Several small phases; no new technology |
| **B. A, then Rust for a measured hot spot** | Python stays; one slow calculation becomes a Rust extension | Speed where a profile shows CPU is the limit | A second toolchain in Docker, CI and three desktop builds. No such hot spot is known today |
| **C. Rust backend, keep the frontend** | Rewrite about 43,000 lines of Python; the API stays the same | Smaller desktop installer, faster start, no PyInstaller | Replacements needed for yfinance, edgartools, arch (GARCH), pandas-ta and the SDMX clients. User strategies are Python files, so Python still ships. No new features meanwhile |
| **D. Full Rust + Svelte** | Everything | As C, plus a smaller frontend | As C, plus the whole UI and its browser tests. Already rejected in `REFACTOR_PROPOSALS.md` §0 |

The audit found wrong units, wrong dates, duplicated logic and missed updates. A rewrite would carry
those over or add new ones. Revisit C only if installer size or start-up time becomes the main complaint.

## 2. Done in this phase

**Wrong results fixed**
- Calendar: events sat under the wrong day for anyone east of UTC; the New York countdown used the
  user's own summer time.
- Portfolio: the custom equity shock was 100x too large; P&L ignored current prices; return % was
  divided by the remaining cost only; saving transactions twice duplicated them.
- Links from Insider, Momentum and Sectors opened the default tickers, not the company clicked.
- Risk: a new ticker broke the correlation matrix; the GFC and dot-com stress tests had no data.
- Quotes for ETFs, indices and FX had no % change. Index YTD and momentum windows used the wrong base day.
- The FOMC event study stopped at 2025. Employment charts had no recession shading.
- A failed AAA-yield fetch was cached as a made-up 5%; the Graham model now locks instead.

**Reliability**
- Symbols that missed a closing snapshot (PC off or asleep) are re-fetched, checked hourly.
- Tasks that failed only because the network was down are retried.
- A locked database at start-up no longer ends the fetcher thread.
- Requests that change something are refused when they come from another website.
- Python dependencies are pinned in `backend/constraints.txt`.

**Removed:** about 4,000 lines (unused wiki copy, dead BIS functions, broken scripts, unused helpers,
two unused packages).

## 3. Next, in order

| # | Work | Why | Risk |
|---|---|---|---|
| 1 | One shared loading / error / retry component; click-to-run panels use `useMutation` | Failed requests look like endless loading or "no data" on Markets, Risk, Options and Research | Low |
| 2 | Calendar, event study and news/events read through the fetcher and store; failures are not cached as "no data" | Opening the Calendar can make about 1,000 Yahoo calls | Medium |
| 3 | Treemap and global indices use the 15-minute quotes | They stay on the previous close all day | Low |
| 4 | One FRED client with one rate limiter (8 copies today) | Seven of them bypass the quota guard | Medium-low |
| 5 | Stop jobs whose data nobody reads: `fx_daily`, `refresh_daily_macro`, BIS bulk | Wasted downloads, about 200 lines | Low |
| 6 | Fetch each option chain once | The same expiry is fetched twice in a request | Medium |
| 7 | `cache.py`: one memory tier; lock around reads; key store-backed pages on the latest snapshot | 862 lines, a rare race that gives a 500 | Medium |
| 8 | Screener reads the main store; drop its second database layer | Prices there are a day old | Medium-high |
| 9 | Shared macro-tab scaffold and helpers; split the admin, markets and yield pages and the macro and portfolio routers | Oversized, repeated code | Medium |
| 10 | Docker sets `ECONOSIFT_DATA_DIR=/app/data`; Node 22 everywhere; Next.js 14.2.35; blank keys in `.env.example`; host check | Without `DATABASE_URL` in `.env`, Docker keeps the database outside its volume | Low |
| 11 | Archive finished plans and fix contradictory docs | README, CLAUDE.md and INFO disagree with the app | Low |

## 4. Owner decisions

1. **Transactions:** should "Save to Server" also delete rows you removed locally? Today they stay on the
   server. Copies made by the old bug are not cleaned up.
2. **F-score and Altman Z:** two versions give different scores for the same company. Which rules win?
3. **Unused API endpoints** (FX history, annual Fama-French, portfolio drawdown and benchmarks): delete?
   The README documents the API.
4. **`releases/AxiomFinance-1.0.0-x64-setup.exe`** (173 MB, pre-rebrand debug build): delete?
5. **Branch protection** on `main`: require a pull request and green CI?
