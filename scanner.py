import os
import datetime import date, timedelta
import requests
import pandas as pd
from dhanhq import DhanContext, dhanhq

DHAN_CLIENT_ID = os.environ["DHAN_CLIENT_ID"]
DHAN_ACCESS_TOKEN = os.environ["DHAN_ACCESS_TOKEN"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

UNDERLYING_ID = 13  # NIFTY 50 Security ID on Dhan
UNDERLYING_SEG = "IDX_I"
EXPIRY_DATE = "2027-01-05"  # Next NIFTY weekly expiry (YYYY-MM-DD)

dhan_context = DhanContext(DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN)
dhan = dhanhq(dhan_context)


def send_telegram(message: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(
        url,
        data={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "Markdown"},
        timeout=15,
    )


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
    if not data or data.get("status") != "success":
        print("Dhan API response:", data)
        return None, 0.0


    df = pd.DataFrame(data["data"])
    df["close"] = df["close"].astype(float)
    df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()

    delta = df["close"].diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-9)
    df["rsi"] = 100 - (100 / (1 + rs))

    last = df.iloc[-1]
    spot = float(last["close"])

    if last["ema9"] > last["ema20"] and last["rsi"] > 55:
        return "BULLISH", spot
    if last["ema9"] < last["ema20"] and last["rsi"] < 45:
        return "BEARISH", spot
    return "SIDEWAYS", spot


def scan_option_chain(bias: str, spot: float):
    resp = dhan.option_chain(
        under_security_id=UNDERLYING_ID,
        under_exchange_segment=UNDERLYING_SEG,
        expiry=EXPIRY_DATE,
    )
    if not resp or resp.get("status") != "success":
        return None

    chain = resp["data"]["oc"]
    atm_strike = round(spot / 50) * 50

    best_strike = None
    best_score = 0
    best_info = {}

    for offset in [-100, -50, 0, 50, 100]:
        strike_key = f"{atm_strike + offset:.6f}"
        if strike_key not in chain:
            continue

        row = chain[strike_key]
        ce = row.get("ce", {})
        pe = row.get("pe", {})

        ce_oi_chg = ce.get("oi", 0) - ce.get("previous_oi", 0)
        pe_oi_chg = pe.get("oi", 0) - pe.get("previous_oi", 0)
        ce_vol = ce.get("volume", 0)
        pe_vol = pe.get("volume", 0)
        ce_ltp = ce.get("last_price", 0)
        pe_ltp = pe.get("last_price", 0)

        if bias == "BULLISH" and pe_oi_chg > 0 and ce_oi_chg < pe_oi_chg:
            score = (pe_oi_chg - ce_oi_chg) + ce_vol
            if score > best_score and ce_ltp > 0:
                best_score = score
                best_strike = f"{atm_strike + offset} CE"
                best_info = {
                    "ltp": ce_ltp,
                    "vol": ce_vol,
                    "ce_oi_chg": ce_oi_chg,
                    "pe_oi_chg": pe_oi_chg,
                }

        elif bias == "BEARISH" and ce_oi_chg > 0 and pe_oi_chg < ce_oi_chg:
            score = (ce_oi_chg - pe_oi_chg) + pe_vol
            if score > best_score and pe_ltp > 0:
                best_score = score
                best_strike = f"{atm_strike + offset} PE"
                best_info = {
                    "ltp": pe_ltp,
                    "vol": pe_vol,
                    "ce_oi_chg": ce_oi_chg,
                    "pe_oi_chg": pe_oi_chg,
                }

    return (best_strike, best_info) if best_strike else None


if __name__ == "__main__":
    bias, spot = get_spot_bias()
    print(f"Spot: {spot:.2f} | Bias: {bias}")

    if bias in ("BULLISH", "BEARISH"):
        result = scan_option_chain(bias, spot)
        if result:
            strike, info = result
            sl_est = round(info["ltp"] * 0.85, 2)
            tgt_est = round(info["ltp"] * 1.25, 2)
            msg = (
                f"🚨 *NIFTY SETUP ({bias})*\n"
                f"• Spot: `{spot:.2f}`\n"
                f"• Strike: *{strike}*\n"
                f"• LTP: `₹{info['ltp']}`\n"
                f"• Risk Guide (15% SL / 25% Tgt): SL `₹{sl_est}` | Tgt `₹{tgt_est}`\n"
                f"• OI Shift: CE `{info['ce_oi_chg']:,}` | PE `{info['pe_oi_chg']:,}`\n"
                f"• Volume: `{info['vol']:,}`"
            )
            send_telegram(msg)
            print("Alert sent!")
