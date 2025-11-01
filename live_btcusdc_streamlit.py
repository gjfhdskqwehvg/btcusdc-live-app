#!/usr/bin/env python3
import time, math, json
from datetime import datetime
from typing import Dict, Tuple, List

import streamlit as st
import pandas as pd
import ccxt

# ---- Local sizing helper ----
def _clamp(v, lo, hi): 
    return max(lo, min(hi, v))

def decide_size_simple(
    *, price: float, equity: float,
    mode: str = "fixed", fixed_quote: float = 300.0, percent: float = 0.05,
    floor_q: float = 0.0, ceiling_q: float = 1e9
) -> Tuple[float, float]:
    if price <= 0: return 0.0, 0.0
    if mode == "fixed":
        q = fixed_quote
    elif mode == "percent":
        q = equity * percent
    else:
        q = min(equity * 0.01, 100.0)
    q = _clamp(q, floor_q, ceiling_q)
    return q, q / price

def eff_fee(taker: float, maker: float, maker_ratio: float) -> float:
    maker_ratio = max(0.0, min(1.0, maker_ratio))
    return maker_ratio * maker + (1.0 - maker_ratio) * taker

def gross_net(ask: float, bid: float, buy_fee: float, sell_fee: float, slip_b: float, slip_s: float) -> Tuple[float, float]:
    gross = (bid - ask) / ask
    net = gross - (buy_fee + sell_fee) - (slip_b + slip_s)
    return gross, net

def fetch_best(exs, symbol: str):
    quotes = []
    for ex in exs:
        try:
            t = ex['client'].fetch_ticker(symbol)
            if t and t.get('bid') and t.get('ask'):
                quotes.append((ex, t))
        except Exception:
            pass
    if len(quotes) < 2:
        return None, None, None, None
    buy_ex, buy_t = min(quotes, key=lambda x: x[1]['ask'])
    sell_ex, sell_t = max(quotes, key=lambda x: x[1]['bid'])
    return buy_ex, buy_t, sell_ex, sell_t

def init_exchange(name: str, taker: float, maker: float):
    cls = getattr(ccxt, name)
    cli = cls({'enableRateLimit': True})
    mkts = cli.load_markets()
    return {'name': name, 'client': cli, 'markets': mkts, 'taker': taker, 'maker': maker}

# ------------------- Streamlit UI -------------------
import streamlit as st
st.set_page_config(page_title="BTC/USDC Live PnL (Paper)", layout="wide")
st.title("📈 BTC/USDC Live Arbitrage PnL (Paper Trading)")

with st.sidebar:
    st.header("Settings")
    exchanges = st.multiselect("Exchanges", ["okx","kraken","coinbase"], ["okx","kraken","coinbase"])
    maker_buy_ratio = st.slider("Maker ratio (Buy leg)", 0.0, 1.0, 1.0, 0.05)
    maker_sell_ratio = st.slider("Maker ratio (Sell leg)", 0.0, 1.0, 1.0, 0.05)
    slippage = st.number_input("Per-leg slippage (fraction)", value=0.0001, format="%.6f")
    min_edge = st.number_input("Min EstNet (fraction) to trade", value=0.000005, format="%.6f")
    poll_sec = st.number_input("Refresh seconds", value=2.0, format="%.1f")
    start_equity = st.number_input("Starting equity (USDC)", value=10000.0, step=100.0, format="%.2f")

    st.subheader("Sizing")
    sizing_mode = st.selectbox("Sizing Mode", ["fixed","percent"], index=0)
    fixed_quote = st.number_input("Fixed quote per trade (if fixed)", value=300.0, step=50.0, format="%.2f")
    percent = st.number_input("Percent of equity (if percent)", value=0.05, step=0.01, format="%.3f")
    floor_q = st.number_input("Min quote per trade", value=0.0, step=10.0, format="%.2f")
    ceiling_q = st.number_input("Max quote per trade", value=2000.0, step=100.0, format="%.2f")

    st.subheader("Fees override")
    okx_taker   = st.number_input("OKX taker", value=0.0008, format="%.6f")
    okx_maker   = st.number_input("OKX maker", value=0.0002, format="%.6f")
    krk_taker   = st.number_input("Kraken taker", value=0.0016, format="%.6f")
    krk_maker   = st.number_input("Kraken maker", value=0.0000, format="%.6f")
    cb_taker    = st.number_input("Coinbase taker", value=0.0040, format="%.6f")
    cb_maker    = st.number_input("Coinbase maker", value=0.0000, format="%.6f")

    st.divider()
    run = st.checkbox("Run live", value=False)
    reset = st.button("Reset equity + stats")

# Session init
if "equity" not in st.session_state or reset:
    st.session_state.equity = start_equity
    st.session_state.start_equity = start_equity
    st.session_state.trades = []
    st.session_state.series = []  # (ts, equity)
    st.session_state.last_ts = time.time()
    st.session_state.wins = 0
    st.session_state.losses = 0

# Load exchanges (once and cache)
@st.cache_resource(show_spinner=False)
def load_exchanges(names, okx_taker, okx_maker, krk_taker, krk_maker, cb_taker, cb_maker):
    exs = []
    for n in names:
        if n == "okx":
            exs.append(init_exchange("okx", okx_taker, okx_maker))
        elif n == "kraken":
            exs.append(init_exchange("kraken", krk_taker, krk_maker))
        elif n == "coinbase":
            exs.append(init_exchange("coinbase", cb_taker, cb_maker))
    return exs

exs = load_exchanges(exchanges, okx_taker, okx_maker, krk_taker, krk_maker, cb_taker, cb_maker)
symbol = "BTC/USDC"

# KPI area
k1, k2, k3, k4 = st.columns(4)
k5, k6, k7, k8 = st.columns(4)

# Live chart container
chart_ph = st.empty()
table_ph = st.empty()
log_ph = st.empty()

def refresh_once():
    # Best quotes
    buy_ex, buy_t, sell_ex, sell_t = fetch_best(exs, symbol)
    if not buy_ex or not sell_ex:
        return False

    ask = buy_t['ask']; bid = sell_t['bid']
    buy_fee = eff_fee(buy_ex['taker'], buy_ex['maker'], maker_buy_ratio)
    sell_fee = eff_fee(sell_ex['taker'], sell_ex['maker'], maker_sell_ratio)
    gross, net = gross_net(ask, bid, buy_fee, sell_fee, slippage, slippage)

    # Update scan table
    scan_row = {
        "Time": datetime.utcnow().strftime("%H:%M:%S"),
        "Buy@Ex": buy_ex['name'], "Buy@Ask": ask,
        "Sell@Ex": sell_ex['name'], "Sell@Bid": bid,
        "Gross%": round(gross*100,4), "EstNet%": round(net*100,4),
        "BuyFee%": round(buy_fee*100,4), "SellFee%": round(sell_fee*100,4), "Slip%": round((2*slippage)*100,4)
    }
    table_ph.dataframe(pd.DataFrame([scan_row]))

    # Trade only if positive net >= threshold
    traded = False
    if net >= min_edge and st.session_state.equity > 0:
        qsize, amount = decide_size_simple(
            price=ask, equity=st.session_state.equity,
            mode=sizing_mode, fixed_quote=fixed_quote, percent=percent,
            floor_q=floor_q, ceiling_q=ceiling_q
        )
        if qsize > 0 and amount > 0 and qsize <= st.session_state.equity:
            buy_cost = qsize * (1.0 + buy_fee + slippage)
            sell_proceeds = (amount * bid) * (1.0 - sell_fee - slippage)
            pnl = sell_proceeds - buy_cost
            st.session_state.equity += pnl
            st.session_state.series.append((time.time(), st.session_state.equity))
            st.session_state.trades.append({
                "ts": datetime.utcnow().isoformat(timespec="seconds"),
                "buy_ex": buy_ex['name'], "sell_ex": sell_ex['name'],
                "ask": ask, "bid": bid, "gross": gross, "net": net,
                "quote_size": qsize, "base_amount": amount, "pnl": pnl
            })
            if pnl >= 0: st.session_state.wins += 1
            else: st.session_state.losses += 1
            traded = True

    # KPIs
    pnl_total = st.session_state.equity - st.session_state.start_equity
    trades_n = len(st.session_state.trades)
    wr = (st.session_state.wins / trades_n) if trades_n else 0.0
    k1.metric("Equity (USDC)", f"{st.session_state.equity:,.2f}")
    k2.metric("PnL Total", f"{pnl_total:,.2f}")
    k3.metric("Trades", f"{trades_n}")
    k4.metric("Win Rate", f"{wr*100:.1f}%")
    k5.metric("Gross%", f"{gross*100:.3f}%")
    k6.metric("EstNet%", f"{net*100:.3f}%")
    k7.metric("Buy", f"{buy_ex['name']} @ {ask:,.2f}")
    k8.metric("Sell", f"{sell_ex['name']} @ {bid:,.2f}")

    # Chart
    if st.session_state.series:
        ts = [t for t,_ in st.session_state.series]
        eq = [e for _,e in st.session_state.series]
        if len(ts) > 1000:
            ts, eq = ts[-1000:], eq[-1000:]
            st.session_state.series = list(zip(ts, eq))
        df_plot = pd.DataFrame({"t": ts, "Equity": eq}).set_index("t")
        chart_ph.line_chart(df_plot)

    # Log last few trades
    if st.session_state.trades:
        df_log = pd.DataFrame(st.session_state.trades).tail(10)
        log_ph.dataframe(df_log)

    return traded

if run:
    # Simple loop controlled by checkbox & rerun
    while run:
        traded = refresh_once()
        time.sleep(float(poll_sec))
        st.experimental_rerun()
else:
    refresh_once()
