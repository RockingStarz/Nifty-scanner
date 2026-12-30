import os
from datetime import date, timedelta
import requests
import pandas as pd
from dhanhq import DhanContext, dhanhq

# Environment / Secrets
CLIENT_ID = os.environ["DHAN_CLIENT_ID"]
ACCESS_TOKEN = os.environ["DHAN_ACCESS_TOKEN"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# NIFTY 50 Index & Weekly Expiry Settings
UNDERLYING_ID = 13
UNDERLYING_SEG = "IDX_I"
EXPIRY_DATE = "2027-01-05"  # Fallback expiry; scanner checks active expiries first

dhan_context = DhanContext(client_id=CLIENT_ID, access_token=ACCESS_TOKEN)
dhan = dhanhq(dhan_context)


def compute_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)


def get_spot_bias():
    today = date.today().strftime("%Y-%m-%d")
    start_date = (date.today() - timedelta(days=5)).strftime("%Y-%m-%d")

    data = dhan.intraday_minute_data(
        security_id=str(UNDERLYING_ID),
        exchange_segment=UNDERLYING_SEG,
        instrument_type="INDEX",
        from_date=start_date,
        to_date=today,
    )

    if not isinstance(data, dict) or data.get("status") != "success":
        print("Dhan intraday API response:", data)
        return None, 0.0

    payload = data.get("data", {})
    closes = payload.get("close", [])
    if not closes:
        print("No intraday close candles returned:", data)
        return None, 0.0

    df = pd.DataFrame({"close": closes})
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna().reset_index(drop=True)

    if len(df) < 20:
        print(f"Not enough candles ({len(df)}) to compute 20 EMA.")
        return None, float(df["close"].iloc[-1]) if not df.empty else 0.0

    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["rsi14"] = compute_rsi(df["close"], 14)

    spot = float(df["close"].iloc[-1])
    ema9 = float(df["ema9"].iloc[-1])
    ema20 = float(df["ema20"].iloc[-1])
    rsi14 = float(df["rsi14"].iloc[-1])

    if spot > ema9 > ema20 and rsi14 >= 55:
        bias = "BULLISH"
    elif spot < ema9 < ema20 and rsi14 <= 45:
        bias = "BEARISH"
    else:
        bias = "SIDEWAYS"

    return bias, spot


def get_nearest_expiry() -> str:
    try:
        exp_resp = dhan.expiry_list(
            under_security_id=UNDERLYING_ID,
            under_exchange_segment=UNDERLYING_SEG,
        )
        if isinstance(exp_resp, dict) and exp_resp.get("status") == "success":
            expiries = exp_resp.get("data", [])
            if isinstance(expiries, list) and expiries:
                return str(expiries[0])
    except Exception as exc:
        print("Expiry list lookup warning:", exc)
    return EXPIRY_DATE


def scan_option_chain(bias: str, spot: float):
    if bias not in ("BULLISH", "BEARISH"):
        return None

    expiry_to_use = get_nearest_expiry()
    resp = dhan.option_chain(
        under_security_id=UNDERLYING_ID,
        under_exchange_segment=UNDERLYING_SEG,
        expiry=expiry_to_use,
    )

    if not isinstance(resp, dict) or resp.get("status") != "success":
        print(f"Option chain failed (expiry={expiry_to_use}):", resp)
        return None

    chain = resp.get("data", {}).get("oc")
    if not isinstance(chain, dict) or not chain:
        print(f"No 'oc' data returned (expiry={expiry_to_use}):", resp)
        return None

    atm_strike = round(spot / 50) * 50
    best_strike = None
    best_score = 0
    best_info = {}

    for offset in [-100, -50, 0, 50, 100]:
        strike = atm_strike + offset
        strike_key = f"{strike:.6f}"
        if strike_key not in chain:
            continue

        row = chain[strike_key] or {}
        ce = row.get("ce") or {}
        pe = row.get("pe") or {}

        ce_oi_chg = (ce.get("oi") or 0) - (ce.get("previous_oi") or 0)
        pe_oi_chg = (pe.get("oi") or 0) - (pe.get("previous_oi") or 0)
        ce_vol = ce.get("volume") or 0
        pe_vol = pe.get("volume") or 0
        ce_ltp = ce.get("last_price") or 0
        pe_ltp = pe.get("last_price") or 0

        if bias == "BULLISH" and pe_oi_chg > 0 and ce_oi_chg < pe_oi_chg:
            score = (pe_oi_chg - ce_oi_chg) + ce_vol
            if score > best_score and ce_ltp > 0:
                best_score = score
                best_strike = f"{strike} CE"
                best_info = {
                    "expiry": expiry_to_use,
                    "ltp": ce_ltp,
                    "vol": ce_vol,
                    "ce_oi_chg": ce_oi_chg,
                    "pe_oi_chg": pe_oi_chg,
                }

        elif bias == "BEARISH" and ce_oi_chg > 0 and pe_oi_chg < ce_oi_chg:
            score = (ce_oi_chg - pe_oi_chg) + pe_vol
            if score > best_score and pe_ltp > 0:
                best_score = score
                best_strike = f"{strike} PE"
                best_info = {
                    "expiry": expiry_to_use,
                    "ltp": pe_ltp,
                    "vol": pe_vol,
                    "ce_oi_chg": ce_oi_chg,
                    "pe_oi_chg": pe_oi_chg,
                }

    return (best_strike, best_info) if best_strike else None


def send_telegram_alert(text: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
    }
    response = requests.post(url, json=payload, timeout=15)
    response.raise_for_status()
    print("Alert sent!")


def main():
    bias, spot = get_spot_bias()
    print(f"Spot: {spot:.2f} | Bias: {bias}")

    if not bias or spot <= 0:
        return

    result = scan_option_chain(bias, spot)
    if not result:
        print("No qualifying option setup found on this scan.")
        return

    strike_label, info = result
    message = (
        f"NIFTY 5m Scanner Alert ({bias})\n"
        f"Spot: {spot:.2f}\n"
        f"Setup: {strike_label} (Expiry: {info['expiry']})\n"
        f"LTP: {info['ltp']} | Volume: {info['vol']}\n"
        f"CE OI Chg: {info['ce_oi_chg']} | PE OI Chg: {info['pe_oi_chg']}"
    )
    send_telegram_alert(message)


if __name__ == "__main__":
    main()
