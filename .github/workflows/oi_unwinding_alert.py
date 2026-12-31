import json
import os
from pathlib import Path
import requests
from dhanhq import DhanHQ

# --- Config from Environment / GitHub Secrets ---
DHAN_CLIENT_ID = os.environ["DHAN_CLIENT_ID"]
DHAN_ACCESS_TOKEN = os.environ["DHAN_ACCESS_TOKEN"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# NIFTY underlying security ID (verify in Dhan scrip master if needed)
UNDERLYING_SCRIP = 13
UNDERLYING_SEG = "IDX_I"
EXPIRY_DATE = os.environ.get("NIFTY_EXPIRY", "")  # e.g. "2026-01-05"

OI_DROP_THRESHOLD = -5.0  # Alert if strike OI drops by >= 5% vs last check
STATE_FILE = Path("oi_state.json")

dhan = DhanHQ(DHAN_CLIENT_ID, DHAN_ACCESS_TOKEN)


def send_telegram(msg: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    requests.post(
        url,
        json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
        timeout=10,
    )


def fetch_option_chain():
    # Adjust method/payload to match your installed dhanhq SDK version
    payload = {
        "UnderlyingScrip": UNDERLYING_SCRIP,
        "UnderlyingSeg": UNDERLYING_SEG,
        "Expiry": EXPIRY_DATE,
    }
    resp = dhan.option_chain(payload)  # or dhan.get_option_chain(...)
    data = resp.get("data", {})
    spot = float(data.get("last_price", 0))
    oc = data.get("oc", {})

    atm = round(spot / 50) * 50
    target_strikes = {atm - 100, atm - 50, atm, atm + 50, atm + 100}

    snapshots = {}
    for strike_str, chain in oc.items():
        try:
            strike = int(float(strike_str))
        except ValueError:
            continue
        if strike in target_strikes:
            ce_oi = float(chain.get("ce", {}).get("oi", 0))
            pe_oi = float(chain.get("pe", {}).get("oi", 0))
            snapshots[str(strike)] = {"ce_oi": ce_oi, "pe_oi": pe_oi}

    return spot, snapshots


def load_prev_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def main():
    spot, current = fetch_option_chain()
    prev = load_prev_state()
    alerts = []

    if prev:
        for strike_str, vals in current.items():
            if strike_str not in prev:
                continue
            strike = int(strike_str)
            prev_ce = prev[strike_str].get("ce_oi", 0)
            prev_pe = prev[strike_str].get("pe_oi", 0)

            ce_chg_pct = ((vals["ce_oi"] - prev_ce) / prev_ce * 100) if prev_ce > 0 else 0.0
            pe_chg_pct = ((vals["pe_oi"] - prev_pe) / prev_pe * 100) if prev_pe > 0 else 0.0

            # Call unwinding + spot breaking above strike
            if ce_chg_pct <= OI_DROP_THRESHOLD and spot > strike:
                alerts.append(
                    f"*CALL UNWINDING @ {strike}* | Spot: *{spot:.2f}*\n"
                    f"CE OI: `{int(prev_ce):,}` → `{int(vals['ce_oi']):,}` (*{ce_chg_pct:.1f}%*)"
                )

            # Put unwinding + spot breaking below strike
            if pe_chg_pct <= OI_DROP_THRESHOLD and spot < strike:
                alerts.append(
                    f"*PUT UNWINDING @ {strike}* | Spot: *{spot:.2f}*\n"
                    f"PE OI: `{int(prev_pe):,}` → `{int(vals['pe_oi']):,}` (*{pe_chg_pct:.1f}%*)"
                )

    save_state(current)

    if alerts:
        message = "🚨 *NIFTY OI Unwinding Alert*\n\n" + "\n\n".join(alerts)
        send_telegram(message)


if __name__ == "__main__":
    main()
