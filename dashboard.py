import os
import json
import time
from datetime import datetime
import requests
from curl_cffi import requests as cf_requests
import pandas as pd
import streamlit as st
from dotenv import load_dotenv
from rapidfuzz import process, fuzz

load_dotenv()

st.set_page_config(page_title="CBB ProphetX Edge Dashboard", layout="wide")

BASE_URL = "https://cash.api.prophetx.co/partner"
TOURNAMENT_ID = 648
HCA = 3.5
ALIASES = {
    "Loyola Maryland": "Loyola MD",
}

def calc_confidence(edge, is_total, liq, price):
    base = 3.5 if is_total else 2.5
    edge_pts = min(50.0, 20.0 + max(0.0, edge - base) * 7.5)
    liq_pts = min(25.0, (liq / 500.0) * 25.0)

    if price >= 100:
        price_pts = 25.0
    elif price >= -102:
        price_pts = 22.0
    elif price >= -105:
        price_pts = 18.0
    elif price >= -108:
        price_pts = 13.0
    elif price >= -112:
        price_pts = 8.0
    else:
        price_pts = 3.0

    score = round(edge_pts + liq_pts + price_pts, 1)
    if score >= 80:
        tier = "🟢 High"
    elif score >= 65:
        tier = "🟡 Solid"
    else:
        tier = "⚪ Lean"
    return score, tier

def get_main_strike(market):
    best = None
    best_diff = 999999
    for s in market.get("market_strikes", []):
        sels = s.get("selections", [])
        if len(sels) == 2 and sels[0] and sels[1]:
            p1 = sels[0][0].get("price")
            p2 = sels[1][0].get("price")
            if p1 is None or p2 is None:
                continue
            diff = abs(p1) + abs(p2)
            if diff < best_diff:
                best_diff = diff
                v1 = sels[0][0].get("value") or 0
                v2 = sels[1][0].get("value") or 0
                best = {
                    "strike": float(s["strike"]),
                    "sel1": sels[0][0],
                    "sel2": sels[1][0],
                    "liq": round(v1 + v2, 2),
                }
    return best

def scan_slate(spread_min, total_min, min_liq, max_spread):
    login_resp = requests.post(
        f"{BASE_URL}/auth/login",
        json={
            "access_key": os.getenv("PROPHETX_ACCESS_KEY"),
            "secret_key": os.getenv("PROPHETX_SECRET_KEY"),
        },
        timeout=15,
    )
    login_resp.raise_for_status()
    token = login_resp.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    try:
        bt_resp = cf_requests.get("https://barttorvik.com/2027_team_results.json", impersonate="chrome", timeout=15)
        bt_resp.raise_for_status()
        bt_data = bt_resp.json()
    except Exception:
        with open("torvik.json", "r") as f:
            bt_data = json.load(f)
    torvik = {}
    for row in bt_data:
        try:
            name = str(row[1])
            torvik[name] = {
                "adjoe": float(row[4]),
                "adjde": float(row[6]),
                "adjt": float(row[44]) if len(row) > 44 and row[44] else 68.0,
            }
        except (ValueError, IndexError, TypeError):
            continue

    bt_names = list(torvik.keys())
    avg_eff = sum(t["adjoe"] for t in torvik.values()) / len(torvik)
    avg_t = sum(t["adjt"] for t in torvik.values()) / len(torvik)

    def match_team(px_name):
        if px_name in ALIASES and ALIASES[px_name] in torvik:
            return ALIASES[px_name]
        match, score, _ = process.extractOne(px_name, bt_names, scorer=fuzz.token_sort_ratio)
        return match if score >= 75 else None

    events_resp = requests.get(
        f"{BASE_URL}/mm/get_sport_events",
        headers=headers,
        params={"tournament_id": TOURNAMENT_ID},
        timeout=15,
    )
    events_resp.raise_for_status()
    events = events_resp.json().get("data", {}).get("sport_events", [])

    event_ids = [str(e["event_id"]) for e in events]
    markets_by_event = {}
    for i in range(0, len(event_ids), 10):
        batch = ",".join(event_ids[i:i+10])
        m_resp = requests.get(
            f"{BASE_URL}/v4/mm/get_multiple_markets",
            headers=headers,
            params={"event_ids": batch},
            timeout=15,
        )
        if m_resp.status_code == 200:
            batch_data = m_resp.json().get("data", {})
            if isinstance(batch_data, dict):
                markets_by_event.update(batch_data)
        time.sleep(1.1)

    rows = []
    for e in events:
        eid = str(e["event_id"])
        name = e.get("display_name") or e.get("name", "")
        if " at " not in name:
            continue
        away_px, home_px = [x.strip() for x in name.split(" at ", 1)]
        away_bt, home_bt = match_team(away_px), match_team(home_px)
        if not away_bt or not home_bt:
            continue

        h, a = torvik[home_bt], torvik[away_bt]
        poss = h["adjt"] + a["adjt"] - avg_t
        h_pts = (h["adjoe"] + a["adjde"] - avg_eff) * (poss / 100.0) + (HCA / 2.0)
        a_pts = (a["adjoe"] + h["adjde"] - avg_eff) * (poss / 100.0) - (HCA / 2.0)
        bt_spread = round(a_pts - h_pts, 1)
        bt_total = round(h_pts + a_pts, 1)

        ev_markets = markets_by_event.get(eid, [])
        if isinstance(ev_markets, dict):
            ev_markets = ev_markets.get("markets", [])

        px_spread, px_total = None, None
        for m in ev_markets:
            if m.get("name") == "Spread":
                px_spread = get_main_strike(m)
            elif m.get("name") == "Total Points":
                px_total = get_main_strike(m)

        if px_spread and abs(px_spread["strike"]) < max_spread and px_spread["liq"] >= min_liq:
            s_edge = round(abs(bt_spread - px_spread["strike"]), 1)
            if s_edge >= spread_min:
                pick = px_spread["sel1"] if bt_spread < px_spread["strike"] else px_spread["sel2"]
                score, tier = calc_confidence(s_edge, False, px_spread["liq"], pick["price"])
                rows.append({
                    "Confidence": score,
                    "Tier": tier,
                    "Market": "Spread",
                    "Game": f"{away_px} @ {home_px}",
                    "Recommended Play": f"{pick['display_name']} ({pick['display_price']})",
                    "Torvik": f"Home {bt_spread:+}",
                    "ProphetX": f"Home {px_spread['strike']:+}",
                    "Edge (pts)": s_edge,
                    "Liquidity ($)": px_spread["liq"],
                    "Torvik Match": f"{away_bt} @ {home_bt}",
                })

        if px_total and px_total["liq"] >= min_liq:
            t_edge = round(abs(bt_total - px_total["strike"]), 1)
            if t_edge >= total_min:
                want_over = bt_total > px_total["strike"]
                s1, s2 = px_total["sel1"], px_total["sel2"]
                s1_is_over = "over" in s1["display_name"].lower()
                pick = s1 if (want_over == s1_is_over) else s2
                score, tier = calc_confidence(t_edge, True, px_total["liq"], pick["price"])
                rows.append({
                    "Confidence": score,
                    "Tier": tier,
                    "Market": "Total",
                    "Game": f"{away_px} @ {home_px}",
                    "Recommended Play": f"{pick['display_name']} ({pick['display_price']})",
                    "Torvik": f"{bt_total}",
                    "ProphetX": f"{px_total['strike']}",
                    "Edge (pts)": t_edge,
                    "Liquidity ($)": px_total["liq"],
                    "Torvik Match": f"{away_bt} @ {home_bt}",
                })

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(by="Confidence", ascending=False).reset_index(drop=True)
    return df, len(events)

st.title("🏀 CBB ProphetX Edge Dashboard")
st.caption("Ranked by Confidence Score (50% Model Edge · 25% Liquidity · 25% Price Quality)")

with st.sidebar:
    st.header("Filters")
    spread_min = st.slider("Min Spread Edge (pts)", 1.5, 6.0, 2.5, 0.5)
    total_min = st.slider("Min Total Edge (pts)", 2.0, 8.0, 3.5, 0.5)
    min_liq = st.number_input("Min Liquidity ($)", min_value=0, max_value=2000, value=100, step=50)
    max_spread = st.slider("Max Spread (Blowout Filter)", 10.0, 35.0, 20.0, 1.0)
    refresh = st.button("🔄 Refresh Live Slate", type="primary", use_container_width=True)

if "df" not in st.session_state or refresh:
    with st.spinner("Pulling BartTorvik ratings & live ProphetX markets..."):
        df, total_games = scan_slate(spread_min, total_min, min_liq, max_spread)
        st.session_state["df"] = df
        st.session_state["total_games"] = total_games
        st.session_state["updated"] = datetime.now().strftime("%I:%M %p")

df = st.session_state["df"]
total_games = st.session_state["total_games"]

c1, c2, c3, c4 = st.columns(4)
c1.metric("Games Scanned", total_games)
c2.metric("Filtered Edges", len(df))
c3.metric("🟢 High Confidence", int((df["Confidence"] >= 80).sum()) if not df.empty else 0)
c4.metric("Last Updated", st.session_state["updated"])

st.divider()

if df.empty:
    st.info("No plays matched your current filters. Try lowering the edge or liquidity thresholds in the sidebar.")
else:
    st.dataframe(df, use_container_width=True, hide_index=True)

    csv_data = df.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="⬇️ Download Ranked Slate (CSV)",
        data=csv_data,
        file_name=f"cbb_dashboard_{datetime.now().strftime('%Y-%m-%d_%H%M')}.csv",
        mime="text/csv",
    )
