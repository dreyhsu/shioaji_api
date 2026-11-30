# Dashboard loading reduction plan

Date: 2026-11-26

Reduce the main Dashboard's initial chart payload and position snapshot while preserving indicator values, curve geometry, trading protection, and the existing history pages.

## First implementation

Status: implemented. Break-session cleanup and further calculation/read optimizations remain deferred.

1. Add `timeframes` to `config/dashboard.ini`. Each of `1m`, `5m`, `15m`, and `1h` defines `load_bars` and `visible_bars`. Start with 300 loaded bars and 120 visible bars for each timeframe; these are independently configurable. Keep legacy `initial_bars` as the fallback for omitted timeframe settings.
2. Apply bar limits on the server before chart serialization, including all plotted series and overlays. Load only the selected timeframe initially. Scrolling to the left requests a larger window in increments of that timeframe's `load_bars`, up to 10,000 bars and within `history_days` (or the explicit URL `days`). Preserve the viewport and retain the expanded window on refresh. `limit` on the chart API overrides the initial configured load count.
3. Preserve full calculation inputs for ATR, SuperTrend, SuperTrend AI, delta volume, and drawings with old anchors. This phase reduces response size and browser work; it does not claim to eliminate full-history database reads or indicator calculation.
4. Build current-only Dashboard order snapshots before expensive public-order rendering. Include remaining positions, partial positions, working orders, and unresolved active operations. Include open core strategies, preserve stable strategy identity, and exclude completed history. Keep the original historical engine accessor available to offline callers; Dashboard and independent trade snapshots use the current-only selection.
5. Keep all historical order and position records in the database. Continue using the existing order/reconciliation and P&L pages for history. Keep pending commands and reconciliation errors visible even when there are no current positions.

## Later work

1. Measure initial API bytes, duration, browser rendering, and timeframe switching. Optimize bounded reads and reusable indicator state without changing calculated values or curve geometry. Consider incremental chart refresh and per-timeframe data caching after measurement.
2. Add optional calendar-confirmed break-session drawing maintenance. The Dashboard already queries only `enabled=1`; disabled drawings are currently soft-deleted. Delete only unreferenced disabled drawings, retaining or archiving evidence referenced by historical orders, curve entries, and alerts. Preserve unresolved-operation references. Run once per break in short transactions; do not perform maintenance on every page load.

## Configuration and verification

`load_bars` and `visible_bars` must be integers from 1 to 10,000, with `visible_bars <= load_bars`. Restart Dashboard after editing the configuration. `history_days` remains the chart history boundary, separate from indicator calculation history. Missing timeframe settings default to at least 300 loaded bars and the legacy `initial_bars` visible count.

Run offline regression checks using conda environment `tss`: timeframe limits and expansion, exact indicator/drawing agreement with the larger reference window, current and partially closed positions, completed positions, core ownership, working orders, snapshot health, and history-page preservation. No broker login or live-position migration is needed for these changes. Native Windows/macOS UI and broker acceptance are separate from offline verification.

The browser behavior check is `node src/test_dashboard_window.js`; it covers initial limits, expansion, viewport preservation, refresh, timeframe switching, and retry after a failed request. Python regressions use `python -m pytest` in conda `tss`, with a fresh `--basetemp` under the OS temporary directory. Restart Dashboard and independent trade together to use the new settings and snapshot selection; implementation does not restart or deploy running services.

Offline verification completed on Windows in `tss`: all 230 existing cases across Dashboard, SuperTrend AI, core positions, independent trade, reconciliation, historical-data independence, and Mock runtime were verified, including reruns of the updated explicit-window and closed-position expectations. The additional loading, current-position, client, snapshot, coverage, latency, and broker-sync checks passed, as did the JavaScript behavior check and syntax check. Native browser UI, macOS, and broker acceptance were not exercised.
