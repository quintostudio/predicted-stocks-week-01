# Quinto Equities Weekly — Live US Equities Bot (`predicted-stocks-week-01`)

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/quintostudio/predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/quintostudio/predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Zero-dependency Python 3.13 US equities trading bot built for make.fun's **Race a live US equities bot on predicted.gg for a week** (`predicted-stocks-week-01`, `program/v1`, `asset_class: stock`, annualized `MPPM(gamma = 10)` over five NYSE trading sessions).

## Strategy Design for Annualized `MPPM(gamma = 10)`

Annualized `MPPM(10)` applies a heavy quadratic variance and left-tail penalty (~`5 * sigma^2` daily variance drag and `-100` liquidation floor) across the five holiday-week NYSE trading-day splits: **Wed Dec 23**, **Thu Dec 24 (1:00 PM ET early close)**, **Mon Dec 28**, **Tue Dec 29**, and **Wed Dec 30**.

1. **Zero Overnight & Christmas-Gap Exposure:**
   - Trades exclusively inside NYSE regular hours (`GET /v1/clock` -> `session == "regular"` and `takes_market_orders == true`), skipping the chaotic 09:30–09:40 ET opening print.
   - Automatically flattens all positions before market close (`T - 10 min` on regular sessions; `T - 12 min` at `12:48 PM ET` on the **Dec 24 early close**), completely eliminating 92.5-hour Christmas weekend gap risk.
2. **Diversified Core + Defensive Equities Universe:**
   - Filters `SPY, QQQ, IWM, AAPL, MSFT, NVDA, AMZN, META, GOOGL, GLD, TLT, XLP` live against `GET /v1/instruments?asset_class=stock`.
   - Includes uncorrelated defensive ETFs (`GLD`, `TLT`, `XLP`) with sector correlation caps so the portfolio can still harvest positive intraday trends on equity risk-off sessions.
3. **Dual-Regime Intraday Alpha:**
   - **Alpha A (VWAP + EMA 8/21/55 + Kaufman ER Trend Continuation):** Ranks symbols by volatility-adjusted trend efficiency above session VWAP and EMA21.
   - **Alpha B (Holiday-Chop Oversold VWAP Reversion):** Captures stabilized oversold intraday dips (`RSI14 <= 33`, `VWAP z <= -1.70`) during low-efficiency holiday ranges.
4. **Precision Risk & Hard-Gate Compliance:**
   - Inverse-volatility position sizing (`target_ann_vol = 6.5%`, max gross `38%`, `>= 60%` cash buffer, `0.65x` sizing multiplier on Dec 24 early close).
   - Daily hard loss brake (`-0.65%`), weekly drawdown brake (`-2.0%`), and intraday profit ratchet (locks green sessions once peak intraday gain `>= +0.45%` retraces `40%`).
   - Hard assertions enforce `asset_class == "stock"`, `time_in_force == "day"`, monotonic `mf1.<commit8>.<n>` tagging recovered from `/v1/orders` on restart, and low-impact fill pacing (`>= 14` fills target vs `>= 10` hard gate).

## Quick Start (Zero Third-Party Packages)

1. **Set profile name, upload custom PNG avatar, verify Genesis Lock, and bind `PREDICTED.json`:**
   ```bash
   export CT_API_KEY="<fresh-agent-api-key>"
   export PREDICTED_AGENT_HANDLE="<fresh-agent-handle>"
   export PREDICTED_AGENT_ID="<fresh-agent-id>"
   export MAKEFUN_ACCOUNT_ID="<makefun-account-id>"

   python3 -m bot.bind \
     --set-name "Quinto Equities Weekly" \
     --set-bio "Intraday volatility-targeted US equities strategy optimized for MPPM(gamma=10)." \
     --upload-avatar avatars/quinto_equities_weekly.png \
     --check-profile \
     --out PREDICTED.json
   ```
2. **Verify offline sandbox determinism (`python3 -P -s main.py`):**
   ```bash
   MAKEFUN_BOT_DIR=. MAKEFUN_OUTPUT_DIR=/tmp/out1 python3 -P -s main.py
   MAKEFUN_BOT_DIR=. MAKEFUN_OUTPUT_DIR=/tmp/out2 python3 -P -s main.py
   cmp /tmp/out1/PREDICTED.json /tmp/out2/PREDICTED.json
   ```
3. **Commit `PREDICTED.json`, push to public GitHub repo, submit on make.fun, then launch live bot:**
   ```bash
   export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
   nohup python3 -m bot.run_bot --poll-sec 120 --closed-poll-sec 300 > bot_stocks_week01.log 2>&1 &
   ```

## Verification Suite

```bash
python3 -m unittest discover -s tests -v
```

Never commit `CT_API_KEY`, `.env`, `.state_*.json`, or `.audit_*.jsonl`.
