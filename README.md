# Vynoriq FX Pilot

> 🌐 **More free tools and Windows software at [vynoriq.com](https://vynoriq.com)**: [Free tools](https://vynoriq.com/tools/) · [Toolbox](https://vynoriq.com/tools/all/) · [Software](https://vynoriq.com/software/)

## In short

- **What it does:** A forex paper-trading bot: backtests, out-of-sample auto-tune and strict risk guards, on MetaTrader 5 prices or a demo market.
- **Why use it:** Test trading ideas safely. It never sends a real order, so no real money is ever at risk.
- **Price:** Free. More free tools and software at [vynoriq.com](https://vynoriq.com).


**A forex paper-trading bot with real backtests, out-of-sample auto-tune and strict risk guards. Free, open source, and it runs on your own computer.**

FX Pilot reads prices from your own MetaTrader 5 terminal (demo or real login), or from a built-in demo market. It trades **on paper only**: every order is simulated in a local ledger. The program has no code that can send an order to a broker.

Use it to test strategies honestly before risking anything, and to learn how professional risk management works.

> **Not financial advice.** Trading forex and gold carries a high risk of loss. Good paper results do not mean future profit.

![Dashboard](docs/dashboard.jpg)

## What it does

| Part | What you get |
| --- | --- |
| **PRO engine** | Four strategies, chosen by market regime. **Pullback** buys the dip in a trend. **Breakout** trades a Donchian break with rising volatility. **Trend** trades an EMA cross confirmed by RSI. **Reversion** fades the Bollinger bands, only in quiet ranges. |
| **Filters** | The higher-timeframe trend must agree. An ADX regime check separates trend from range. Spread is checked against ATR. Trades only open in session hours. A symbol cools down after a loss. |
| **Trade management** | The stop moves to breakeven at +1R, and an ATR trailing stop starts after +1.5R. Fills are honest (a gap through the stop fills at the worse price). Spread and commission are counted. |
| **Account guards** | Risk % per trade, daily, weekly and max-drawdown limits, max open trades, and max exposure per currency (no three "short USD" trades at once). A **safety floor** locks in a share of every new profit peak. |
| **Auto-tune** | Each symbol tries 10 strategy sets on the first 70% of its history. A set is kept **only if it is also profitable on the unseen last 30%**. Otherwise the symbol is not traded. This is the main protection against curve-fitting. It re-tunes by itself every week. |
| **Self-correction** | A symbol + strategy that keeps losing on live paper trades is paused automatically, and the screen shows what it learned (by symbol, strategy, session and weekday). |
| **News filter** | No new trades 30 minutes before and after high-impact news (rate decisions, CPI, jobs data) for the currencies involved. |
| **Backtest** | Trades, win rate, profit factor, expectancy in R, return, max drawdown and worst losing streak, per symbol and per strategy. |
| **AI review (optional)** | A local model through [Ollama](https://ollama.com), or any OpenAI-compatible endpoint, reviews your paper trades as a strict risk manager. It is told never to suggest more risk, martingale or grid. |

![Backtest and auto-tune](docs/backtest.jpg)

## Start

You need **Python 3.10+**. No other package is needed for the demo market.

**Windows:** double-click `START_WINDOWS.bat`. It opens `http://127.0.0.1:3230`.

**Any system:**

```bash
python -m fxpilot            # opens http://127.0.0.1:3230
```

It opens on the **demo market**, a made-up market that moves by itself, so you can try every screen at once. Demo prices are not real, and results on them mean nothing for real markets.

### Use real prices from MetaTrader 5 (Windows)

1. Install [MetaTrader 5](https://www.metatrader5.com) and log in. A **demo account** is strongly recommended.
2. Run `pip install MetaTrader5`.
3. In **Settings**, set *Price feed* to MetaTrader 5 and save.
4. Press **Check**, then **Safe setup + tune**, then **Start paper trading**.

FX Pilot only reads prices and account information. It never stores a password and never places an order, even on a real account.

### Command line

```bash
python -m fxpilot serve --port 3230 --no-browser
python -m fxpilot backtest "EURUSD, XAUUSD" --bars 8000 --timeframe H1
```

## Safe defaults

*Safe setup* applies these defaults:

- 0.5% risk per trade, a 2% daily limit, a 5% weekly limit and an 8% max drawdown, with at most 3 open trades.
- The PRO engine, with the session and news filters on.
- A safety floor 8% below the start, raised by half of every new profit peak.

When a guard stops the bot, nothing restarts by itself. You review what happened and press **Reset guard**.

## Files

Everything lives in `~/VynoriqFXPilot`. Set `FXPILOT_HOME` to move it.

| File | Contents |
| --- | --- |
| `settings.json` | settings and tuned profiles |
| `paper.json` | the paper ledger |
| `reports.json` | backtests, tunes and reviews |
| `knowledge.json` | what it learned |
| `news.json` | calendar cache |

For an OpenAI-compatible AI endpoint, put the key in the `FXPILOT_AI_KEY` environment variable, not in a file.

## Develop

```bash
python -m unittest discover -s tests -v    # standard library only; no MetaTrader or network needed
```

| File | Job |
| --- | --- |
| `fxpilot/engine.py` | indicators, position size, P&L, classic strategy and paper ledger |
| `fxpilot/pro.py` | PRO strategies, filters, trade management, guards, backtest, auto-tune, insights |
| `fxpilot/feeds.py` | MetaTrader 5 reader and the demo market |
| `fxpilot/news.py` | economic calendar filter |
| `fxpilot/pilot.py` | settings, paper loop, jobs, checks, AI review |
| `fxpilot/server.py`, `web/index.html` | the local screen (127.0.0.1 only) |

## Licence

MIT. MetaTrader 5 and its Python package belong to MetaQuotes and are installed separately under their own terms. The default news calendar is a public third-party feed. Check its terms before heavy use, or set your own `news_url` in `settings.json`.

Made by [Vynoriq](https://vynoriq.com). More free tools: [github.com/vynoriq](https://github.com/vynoriq).

## More from Vynoriq

🌐 **Visit [vynoriq.com](https://vynoriq.com)** for more free tools and software, all free to start and with no sign-up:

- **[Free browser tools](https://vynoriq.com/tools/)**: PDF, images, video, Urdu, construction calculators. Everything runs in your browser and nothing is uploaded.
- **[Toolbox](https://vynoriq.com/tools/all/)**: hundreds of small tools in one place.
- **[Windows software](https://vynoriq.com/software/)**: Planner Pro, Commercial, DocControl, ShowMe, Dub, Enhance and more.
