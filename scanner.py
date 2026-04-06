"""
╔══════════════════════════════════════════════╗
║   MPWFO — BREAKOUT ALERT SYSTEM              ║
║   Scans for signals → sends Telegram alerts  ║
║   + Capital simulation (₹1L per week)        ║
╚══════════════════════════════════════════════╝

HOW IT WORKS:
  1. Every morning at 09:20 IST it fetches fresh data
  2. Scans all tickers for breakout signals
  3. Sends BUY alert on Telegram with entry / target / SL
     → also shows: shares to buy, capital deployed, expected profit/loss in ₹
  4. Tracks open trades in trades.json
  5. At 15:25 IST checks open trades for exit (target / SL hit or time exit)
  6. Sends SELL / EXIT alert on Telegram with actual ₹ P&L
  7. Weekly summary shows total ₹ made/lost on the simulated ₹1L
"""

import yfinance as yf
import pandas as pd
import requests
import json
import os
import schedule
import time
from datetime import datetime, date
import pytz
import math

# ──────────────────────────────────────────────
# USER CONFIG  ← edit these
# ──────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = "8787170403:AAEmm26hWONTm51H5fgRqLo9U5OGQTtuovU"   # from @BotFather
TELEGRAM_CHAT_ID   = "904850494"    # from @userinfobot

TICKERS = [
    "RELIANCE.NS", "TCS.NS", "INFY.NS", "HDFCBANK.NS",
    "ICICIBANK.NS", "SBIN.NS", "LT.NS", "ITC.NS",
    "HINDUNILVR.NS", "KOTAKBANK.NS"
]

# Best params from sweep (2y result)
TARGET    =  0.04    # 4% profit target
STOPLOSS  = -0.01    # 1% stop loss
HOLD_DAYS =  3       # exit after 3 trading days if neither hit

# ── CAPITAL SIMULATION CONFIG ──────────────────
WEEKLY_CAPITAL      = 100_000  # ₹1,00,000 per week to simulate
MAX_TRADES_PER_WEEK = 5        # split capital across max 5 signals per week
                                # e.g. 2 signals → ₹50,000 each
                                #      5 signals → ₹20,000 each

# NSE brokerage simulation (Zerodha flat fee model)
BROKERAGE_PER_ORDER = 20       # ₹20 flat per order (Zerodha)
STT_PCT             = 0.001    # 0.1% STT on sell side
EXCHANGE_CHARGES    = 0.00035  # 0.035% exchange + SEBI charges
GST_ON_BROKERAGE    = 0.18     # 18% GST on brokerage

# Fixed filters
LOOKBACK         = 5
VOL_WINDOW       = 10
VOL_MULT         = 1.5
MIN_BREAKOUT_PCT = 0.005
MAX_GAP_PCT      = 0.01
ENTRY_SLIP       = 0.001

IST = pytz.timezone("Asia/Kolkata")

TRADES_FILE  = "trades.json"   # tracks open/closed paper trades
CAPITAL_FILE = "capital.json"  # tracks weekly capital state


# ──────────────────────────────────────────────
# BROKERAGE CALCULATOR
# ──────────────────────────────────────────────
def calc_charges(entry_price: float, exit_price: float, qty: int) -> dict:
    """
    Calculate realistic NSE equity delivery charges.
    Returns breakdown dict with total charges in rupees.
    """
    buy_value  = entry_price * qty
    sell_value = exit_price  * qty

    brokerage = BROKERAGE_PER_ORDER * 2               # buy + sell
    stt       = sell_value * STT_PCT                   # STT on sell side only
    exchange  = (buy_value + sell_value) * EXCHANGE_CHARGES
    gst       = (brokerage + exchange) * GST_ON_BROKERAGE
    total     = brokerage + stt + exchange + gst

    return {
        "brokerage": round(brokerage, 2),
        "stt"      : round(stt, 2),
        "exchange" : round(exchange, 2),
        "gst"      : round(gst, 2),
        "total"    : round(total, 2)
    }


# ──────────────────────────────────────────────
# CAPITAL STATE  (resets every Monday)
# ──────────────────────────────────────────────
def load_capital() -> dict:
    if os.path.exists(CAPITAL_FILE):
        with open(CAPITAL_FILE, "r") as f:
            return json.load(f)
    return _fresh_capital_state()


def _fresh_capital_state() -> dict:
    return {
        "week_start"       : str(date.today()),
        "total_capital"    : WEEKLY_CAPITAL,
        "deployed"         : 0.0,
        "available"        : float(WEEKLY_CAPITAL),
        "trades_this_week" : 0,
        "realised_pnl"     : 0.0,
        "total_charges"    : 0.0
    }


def save_capital(cap: dict):
    with open(CAPITAL_FILE, "w") as f:
        json.dump(cap, f, indent=2)


def reset_weekly_capital():
    cap = _fresh_capital_state()
    save_capital(cap)
    print(f"  [Capital] Weekly capital reset to Rs.{WEEKLY_CAPITAL:,.0f}")
    return cap


def get_capital_per_trade(cap: dict, signals_today: int) -> float:
    """
    Split available capital equally across today's signals,
    respecting the weekly max trades limit.
    """
    slots_remaining = MAX_TRADES_PER_WEEK - cap['trades_this_week']
    trades_to_take  = min(signals_today, slots_remaining)
    if trades_to_take <= 0:
        return 0.0
    return cap['available'] / trades_to_take


# ──────────────────────────────────────────────
# TELEGRAM
# ──────────────────────────────────────────────
def send_telegram(message: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id"   : TELEGRAM_CHAT_ID,
        "text"      : message,
        "parse_mode": "HTML"
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            print(f"[Telegram] Sent: {message[:60]}...")
        else:
            print(f"[Telegram] Error {r.status_code}: {r.text}")
    except Exception as e:
        print(f"[Telegram] Failed: {e}")


# ──────────────────────────────────────────────
# TRADES FILE
# ──────────────────────────────────────────────
def load_trades() -> list:
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, "r") as f:
            return json.load(f)
    return []


def save_trades(trades: list):
    with open(TRADES_FILE, "w") as f:
        json.dump(trades, f, indent=2, default=str)


def add_trade(ticker, entry_price, target_price, stop_price,
              signal_date, qty, capital_deployed):
    trades = load_trades()
    trades.append({
        "ticker"           : ticker,
        "entry_price"      : round(entry_price, 2),
        "target_price"     : round(target_price, 2),
        "stop_price"       : round(stop_price, 2),
        "signal_date"      : str(signal_date),
        "entry_date"       : str(date.today()),
        "hold_days_left"   : HOLD_DAYS,
        "status"           : "OPEN",
        "qty"              : qty,
        "capital_deployed" : round(capital_deployed, 2)
    })
    save_trades(trades)


# ──────────────────────────────────────────────
# DATA FETCH
# ──────────────────────────────────────────────
def fetch_latest(ticker: str) -> pd.DataFrame | None:
    try:
        df = yf.download(
            ticker,
            period="60d",
            interval="1d",
            auto_adjust=True,
            progress=False,
            threads=False
        )
        if df.empty:
            return None

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        df = df.loc[:, ~df.columns.duplicated()]
        required = ['Open', 'High', 'Low', 'Close', 'Volume']
        if not all(c in df.columns for c in required):
            return None

        return df[required].dropna().reset_index(drop=True)

    except Exception as e:
        print(f"  Fetch error for {ticker}: {e}")
        return None


# ──────────────────────────────────────────────
# SIGNAL CHECK
# ──────────────────────────────────────────────
def check_signal(df: pd.DataFrame) -> dict | None:
    n = len(df)
    if n < max(LOOKBACK, VOL_WINDOW) + 2:
        return None

    i = n - 1

    current_close = float(df.at[i, 'Close'])
    past_close    = float(df.at[i - LOOKBACK, 'Close'])
    if current_close <= past_close:
        return None

    prev_high  = float(df.at[i - 1, 'High'])
    today_high = float(df.at[i, 'High'])
    today_open = float(df.at[i, 'Open'])

    if today_high <= prev_high:
        return None
    if (today_high - prev_high) / prev_high < MIN_BREAKOUT_PCT:
        return None
    if (today_open - prev_high) / prev_high > MAX_GAP_PCT:
        return None

    avg_vol      = df['Volume'].iloc[i - VOL_WINDOW : i].mean()
    breakout_vol = float(df.at[i, 'Volume'])
    if avg_vol > 0 and breakout_vol < VOL_MULT * avg_vol:
        return None

    entry_price  = prev_high * (1 + ENTRY_SLIP)
    target_price = entry_price * (1 + TARGET)
    stop_price   = entry_price * (1 + STOPLOSS)

    return {
        "entry"        : round(entry_price, 2),
        "target"       : round(target_price, 2),
        "stop"         : round(stop_price, 2),
        "prev_high"    : round(prev_high, 2),
        "breakout_pct" : round((today_high - prev_high) / prev_high * 100, 2),
        "vol_ratio"    : round(breakout_vol / avg_vol, 2) if avg_vol > 0 else 0
    }


# ──────────────────────────────────────────────
# MORNING SCAN  (09:20 IST)
# ──────────────────────────────────────────────
def morning_scan():
    now = datetime.now(IST).strftime("%d %b %Y %H:%M IST")
    print(f"\n[{now}] Running morning scan...")

    cap = load_capital()

    # Reset capital every Monday
    if datetime.now(IST).weekday() == 0:
        cap = reset_weekly_capital()
        send_telegram(
            f"<b>Weekly Capital Reset</b>\n"
            f"Fresh capital: Rs.{WEEKLY_CAPITAL:,.0f}\n"
            f"Week of: {now}"
        )

    # Check weekly trade limit
    if cap['trades_this_week'] >= MAX_TRADES_PER_WEEK:
        send_telegram(
            f"<b>MPWFO Morning Scan</b>\n{now}\n\n"
            f"Max {MAX_TRADES_PER_WEEK} trades already taken this week.\n"
            f"Sitting out today."
        )
        return

    # Scan signals
    signals_found = []
    for ticker in TICKERS:
        df = fetch_latest(ticker)
        if df is None:
            continue
        signal = check_signal(df)
        if signal:
            signals_found.append((ticker, signal))

    if not signals_found:
        msg = (
            f"<b>MPWFO Morning Scan</b>\n"
            f"Date: {now}\n\n"
            f"No breakout signals found today.\n"
            f"Watching: {len(TICKERS)} stocks\n\n"
            f"Capital available: Rs.{cap['available']:,.0f}"
        )
        send_telegram(msg)
        print("  No signals found.")
        return

    # Allocate capital across signals (respect weekly limit)
    slots_left      = MAX_TRADES_PER_WEEK - cap['trades_this_week']
    signals_to_take = signals_found[:slots_left]
    capital_each    = cap['available'] / len(signals_to_take)

    for ticker, sig in signals_to_take:
        short = ticker.replace(".NS", "")
        rr    = round(TARGET / abs(STOPLOSS), 2)

        # Capital simulation
        qty             = max(1, math.floor(capital_each / sig['entry']))
        actual_deployed = qty * sig['entry']
        exp_profit      = round(qty * (sig['target'] - sig['entry']), 2)
        max_loss        = round(qty * (sig['stop']   - sig['entry']), 2)
        charges_if_tgt  = calc_charges(sig['entry'], sig['target'], qty)

        # Update capital state
        cap['deployed']         += actual_deployed
        cap['available']        -= actual_deployed
        cap['trades_this_week'] += 1
        save_capital(cap)

        # Log trade
        add_trade(ticker, sig['entry'], sig['target'], sig['stop'],
                  date.today(), qty, actual_deployed)

        msg = (
            f"BUY SIGNAL - {short}\n"
            f"Date: {now}\n\n"
            f"Entry:  Rs.{sig['entry']}\n"
            f"Target: Rs.{sig['target']}  (+{TARGET*100:.0f}%)\n"
            f"Stop:   Rs.{sig['stop']}  (-{abs(STOPLOSS)*100:.0f}%)\n\n"
            f"Breakout: +{sig['breakout_pct']}% above prev high\n"
            f"Volume:  {sig['vol_ratio']}x avg\n"
            f"R:R Ratio: 1:{rr}\n\n"
            f"--- CAPITAL SIMULATION ---\n"
            f"Shares to buy : {qty}\n"
            f"Capital used  : Rs.{actual_deployed:,.2f}\n"
            f"If target hit : +Rs.{exp_profit:,.2f}\n"
            f"If stop hit   : -Rs.{abs(max_loss):,.2f}\n"
            f"Est. charges  : Rs.{charges_if_tgt['total']:,.2f}\n\n"
            f"Remaining cap : Rs.{cap['available']:,.0f}\n"
            f"Trades this wk: {cap['trades_this_week']}/{MAX_TRADES_PER_WEEK}\n\n"
            f"Paper trade only - do NOT use real money yet"
        )
        send_telegram(msg)
        print(f"  Signal: {ticker} @ Rs.{sig['entry']} | Qty:{qty} | Deployed:Rs.{actual_deployed:,.0f}")

    print(f"  Total signals taken: {len(signals_to_take)}")


# ──────────────────────────────────────────────
# EOD EXIT CHECK  (15:25 IST)
# ──────────────────────────────────────────────
def eod_exit_check():
    now = datetime.now(IST).strftime("%d %b %Y %H:%M IST")
    print(f"\n[{now}] Running EOD exit check...")

    trades = load_trades()
    cap    = load_capital()
    open_trades = [t for t in trades if t['status'] == 'OPEN']

    if not open_trades:
        print("  No open trades.")
        return

    for trade in open_trades:
        ticker = trade['ticker']
        df = fetch_latest(ticker)
        if df is None:
            continue

        latest = df.iloc[-1]
        high   = float(latest['High'])
        low    = float(latest['Low'])
        close  = float(latest['Close'])

        entry  = trade['entry_price']
        target = trade['target_price']
        stop   = trade['stop_price']
        qty    = trade.get('qty', 1)
        short  = ticker.replace(".NS", "")

        outcome    = None
        exit_price = close

        # Check SL first (conservative)
        if low <= stop:
            outcome    = "STOPLOSS"
            exit_price = stop
        elif high >= target:
            outcome    = "TARGET"
            exit_price = target
        else:
            trade['hold_days_left'] -= 1
            if trade['hold_days_left'] <= 0:
                outcome    = "TIME_EXIT"
                exit_price = close

        if outcome:
            charges   = calc_charges(entry, exit_price, qty)
            gross_pnl = round((exit_price - entry) * qty, 2)
            net_pnl   = round(gross_pnl - charges['total'], 2)
            pnl_pct   = round((exit_price - entry) / entry * 100, 3)
            pnl_sign  = "+" if net_pnl >= 0 else "-"

            # Return capital + net P&L to pool
            cap['available']    += trade.get('capital_deployed', 0) + net_pnl
            cap['deployed']     -= trade.get('capital_deployed', 0)
            cap['realised_pnl'] += net_pnl
            cap['total_charges']+= charges['total']
            save_capital(cap)

            emoji_map = {"TARGET": "TARGET HIT", "STOPLOSS": "STOP LOSS HIT", "TIME_EXIT": "TIME EXIT"}

            msg = (
                f"EXIT - {short}  [{emoji_map[outcome]}]\n"
                f"Date: {now}\n\n"
                f"Entry:  Rs.{entry}  x  {qty} shares\n"
                f"Exit:   Rs.{exit_price}  ({'+' if pnl_pct>=0 else ''}{pnl_pct}%)\n\n"
                f"--- P&L IN RUPEES ---\n"
                f"Gross P&L : {'+' if gross_pnl>=0 else ''}Rs.{abs(gross_pnl):,.2f}\n"
                f"Charges   : -Rs.{charges['total']:,.2f}\n"
                f"  (Brok:Rs.{charges['brokerage']} | STT:Rs.{charges['stt']} | "
                f"Exch:Rs.{charges['exchange']} | GST:Rs.{charges['gst']})\n"
                f"Net P&L   : {pnl_sign}Rs.{abs(net_pnl):,.2f}\n\n"
                f"Capital now : Rs.{cap['available']:,.0f}\n"
                f"Week P&L    : {'+' if cap['realised_pnl']>=0 else ''}Rs.{cap['realised_pnl']:,.2f}\n\n"
                f"Paper trade - log this in your tracker"
            )
            send_telegram(msg)

            trade['status']     = "CLOSED"
            trade['outcome']    = outcome
            trade['exit_price'] = exit_price
            trade['exit_date']  = str(date.today())
            trade['pnl_pct']    = pnl_pct
            trade['gross_pnl']  = gross_pnl
            trade['net_pnl']    = net_pnl
            trade['charges']    = charges['total']

            print(f"  {outcome}: {ticker} @ Rs.{exit_price} | Net: {pnl_sign}Rs.{abs(net_pnl):,.2f}")

    save_trades(trades)


# ──────────────────────────────────────────────
# WEEKLY SUMMARY  (Sunday 20:00 IST)
# ──────────────────────────────────────────────
def weekly_summary():
    trades = load_trades()
    cap    = load_capital()

    closed = [t for t in trades if t.get('status') == 'CLOSED']
    today  = date.today()
    recent = [
        t for t in closed
        if t.get('exit_date') and
        (today - date.fromisoformat(t['exit_date'])).days <= 7
    ]

    if not recent:
        send_telegram("Weekly Summary\n\nNo closed trades this week yet.")
        return

    total         = len(recent)
    wins          = sum(1 for t in recent if t.get('net_pnl', 0) > 0)
    losses        = total - wins
    total_net     = sum(t.get('net_pnl', 0) for t in recent)
    total_charges = sum(t.get('charges', 0) for t in recent)
    targets       = sum(1 for t in recent if t.get('outcome') == 'TARGET')
    stops         = sum(1 for t in recent if t.get('outcome') == 'STOPLOSS')
    timeexits     = sum(1 for t in recent if t.get('outcome') == 'TIME_EXIT')
    final_capital = WEEKLY_CAPITAL + total_net

    lines = []
    for t in recent:
        npnl  = t.get('net_pnl', 0)
        icon  = "WIN " if npnl > 0 else "LOSS"
        lines.append(
            f"  [{icon}] {t['ticker'].replace('.NS','')}: "
            f"{'+' if npnl>=0 else '-'}Rs.{abs(npnl):,.2f}  "
            f"({'+' if t.get('pnl_pct',0)>=0 else ''}{t.get('pnl_pct',0)}%)"
        )

    msg = (
        f"WEEKLY CAPITAL REPORT\n"
        f"----------------------------\n"
        f"Started with  : Rs.{WEEKLY_CAPITAL:,.0f}\n"
        f"Ended with    : Rs.{final_capital:,.2f}\n"
        f"Net P&L       : {'+' if total_net>=0 else ''}Rs.{abs(total_net):,.2f}\n"
        f"Total charges : Rs.{total_charges:,.2f}\n\n"
        f"Trades : {total}  (W:{wins} L:{losses})\n"
        f"Targets: {targets}  Stops: {stops}  Time: {timeexits}\n"
        f"Win Rate: {round(wins/total*100,1)}%\n\n"
        f"Trade Breakdown:\n" + "\n".join(lines)
    )
    send_telegram(msg)
    print("[Weekly Summary] Sent.")


# ──────────────────────────────────────────────
# SCHEDULER
# ──────────────────────────────────────────────
def run_scheduler():
    print("=" * 50)
    print("  MPWFO Alert System")
    print(f"  Weekly capital : Rs.{WEEKLY_CAPITAL:,.0f}")
    print(f"  Max trades/wk  : {MAX_TRADES_PER_WEEK}")
    print("  Morning scan   : 09:20 IST (weekdays)")
    print("  Exit check     : 15:25 IST (weekdays)")
    print("  Weekly recap   : Sunday 20:00 IST")
    print("=" * 50)

    send_telegram(
        f"MPWFO Alert Bot Started\n"
        f"Simulating Rs.{WEEKLY_CAPITAL:,.0f}/week\n"
        f"Morning scan at 09:20 IST\n"
        f"Exit check at 15:25 IST\n"
        f"Paper trading mode"
    )

    schedule.every().monday.at("09:20").do(morning_scan)
    schedule.every().tuesday.at("09:20").do(morning_scan)
    schedule.every().wednesday.at("09:20").do(morning_scan)
    schedule.every().thursday.at("09:20").do(morning_scan)
    schedule.every().friday.at("09:20").do(morning_scan)

    schedule.every().monday.at("15:25").do(eod_exit_check)
    schedule.every().tuesday.at("15:25").do(eod_exit_check)
    schedule.every().wednesday.at("15:25").do(eod_exit_check)
    schedule.every().thursday.at("15:25").do(eod_exit_check)
    schedule.every().friday.at("15:25").do(eod_exit_check)

    schedule.every().sunday.at("20:00").do(weekly_summary)

    print("\nScheduler running. Press Ctrl+C to stop.\n")
    while True:
        schedule.run_pending()
        time.sleep(30)


# ──────────────────────────────────────────────
# MANUAL COMMANDS
# ──────────────────────────────────────────────
if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1:
        cmd = sys.argv[1]

        if cmd == "test":
            send_telegram(
                "MPWFO Bot Test\n"
                "Telegram connection working!\n"
                "Your alerts will appear here."
            )
            print("Test message sent. Check Telegram.")

        elif cmd == "scan":
            morning_scan()

        elif cmd == "exit":
            eod_exit_check()

        elif cmd == "summary":
            weekly_summary()

        elif cmd == "capital":
            cap          = load_capital()
            deployed_pct = (cap['deployed'] / WEEKLY_CAPITAL * 100) if WEEKLY_CAPITAL > 0 else 0
            pnl_sign     = "+" if cap['realised_pnl'] >= 0 else "-"

            print("\n" + "=" * 44)
            print("  CAPITAL STATUS")
            print("=" * 44)
            print(f"  Week start     : {cap['week_start']}")
            print(f"  Total capital  : Rs.{cap['total_capital']:,.0f}")
            print(f"  Deployed       : Rs.{cap['deployed']:,.2f}  ({deployed_pct:.1f}%)")
            print(f"  Available      : Rs.{cap['available']:,.2f}")
            print(f"  Trades taken   : {cap['trades_this_week']} / {MAX_TRADES_PER_WEEK}")
            print(f"  Realised P&L   : {pnl_sign}Rs.{abs(cap['realised_pnl']):,.2f}")
            print(f"  Total charges  : Rs.{cap['total_charges']:,.2f}")
            print("=" * 44)

            send_telegram(
                f"Capital Status\n"
                f"Week of: {cap['week_start']}\n\n"
                f"Total   : Rs.{cap['total_capital']:,.0f}\n"
                f"Deployed: Rs.{cap['deployed']:,.2f}\n"
                f"Available: Rs.{cap['available']:,.2f}\n"
                f"Trades  : {cap['trades_this_week']}/{MAX_TRADES_PER_WEEK}\n"
                f"P&L     : {pnl_sign}Rs.{abs(cap['realised_pnl']):,.2f}\n"
                f"Charges : Rs.{cap['total_charges']:,.2f}"
            )

        elif cmd == "trades":
            trades = load_trades()
            if not trades:
                print("No trades logged yet.")
            else:
                print(f"\n{'Ticker':<16} {'Status':<10} {'Qty':>5} {'Entry':>8} "
                      f"{'Exit':>8} {'Net P&L':>12} {'Outcome'}")
                print("-" * 72)
                for t in trades:
                    net = t.get('net_pnl')
                    if net is not None:
                        net_str = f"+Rs.{net:,.2f}" if net >= 0 else f"-Rs.{abs(net):,.2f}"
                    else:
                        net_str = "-"
                    print(
                        f"{t['ticker']:<16} {t['status']:<10} "
                        f"{t.get('qty', '-'):>5} "
                        f"Rs.{t['entry_price']:>7} "
                        f"Rs.{str(t.get('exit_price', '-')):>7} "
                        f"{net_str:>12}  "
                        f"{t.get('outcome', '-')}"
                    )

        elif cmd == "reset":
            confirm = input("Reset weekly capital? This clears the week state. (y/n): ")
            if confirm.lower() == 'y':
                reset_weekly_capital()
                print("Capital reset done.")

    else:
        run_scheduler()