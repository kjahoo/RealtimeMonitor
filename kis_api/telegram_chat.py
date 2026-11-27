"""
telegram_chat.py - 텔레그램 종목 조회 봇
종목명 또는 종목코드를 입력받아 V3 분석 결과를 텔레그램으로 전송합니다.

[사용법]
  python kis_api/telegram_chat.py

[텔레그램 입력 형식]
  - 종목코드 6자리: 005930
  - 종목명 (부분 일치): 삼성전자, 카카오, KODEX200
"""

import os
import sys
import csv
import json
import time
import shutil
import pickle
import warnings
import requests
import pandas as pd
import tensorflow as tf
from datetime import datetime, timedelta

os.environ['CUDA_VISIBLE_DEVICES'] = '-1'
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'
warnings.filterwarnings("ignore")

# 프로젝트 루트를 경로에 추가
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from config import secrets
from kis_api import auth, inquiry, indicators, kiwoom_trading, sell_strategy_b, trade_switches
from tensorflow.keras.models import load_model

# ====================================================
# ⚙️ 설정
# ====================================================
MODEL_DIR      = secrets.V3_MODEL_DIR
DATA_DIR_STOCK = os.path.join(PROJECT_DIR, "Data", "Stock")
DATA_DIR_ETF   = os.path.join(PROJECT_DIR, "Data", "ETF")
LOG_DIR        = os.path.join(PROJECT_DIR, "logs")

MODEL_SETTINGS = {
    "target1":  {"lb": 65,  "thr": 0.5256, "weight": 0.1775},
    "target5":  {"lb": 55,  "thr": 0.6484, "weight": 0.3639},
    "target20": {"lb": 95,  "thr": 0.9197, "weight": 0.4586},
    "drop1":    {"lb": 80,  "thr": 0.4018, "weight": 0.2544},
    "drop5":    {"lb": 85,  "thr": 0.5041, "weight": 0.3376},
    "drop20":   {"lb": 85,  "thr": 0.5723, "weight": 0.4079},
}

V3_FEATURES = [
    'change_pct', 'volume_ratio', 'vol_power',
    'prog_net_ratio', 'prog_ratio_vol',
    'disparity_5', 'disparity_20',
    'rsi', 'bb_p', 'bb_w', 'adx',
    'kospi_change', 'kosdaq_change',
]

POLL_TIMEOUT = 30   # long polling 대기 시간 (초)


# ====================================================
# 📡 텔레그램 API
# ====================================================
def _tg_url(method):
    return f"https://api.telegram.org/bot{secrets.TELEGRAM_BOT_TOKEN}/{method}"


def send_message(chat_id, text):
    try:
        requests.post(
            _tg_url("sendMessage"),
            data={"chat_id": chat_id, "text": text},
            timeout=5,
        )
    except Exception as e:
        print(f"⚠️ 텔레그램 전송 실패: {e}")


def get_updates(offset):
    try:
        res = requests.get(
            _tg_url("getUpdates"),
            params={"timeout": POLL_TIMEOUT, "offset": offset},
            timeout=POLL_TIMEOUT + 5,
        )
        return res.json().get("result", [])
    except Exception:
        return []


# ====================================================
# 📋 명령어 메뉴 등록 (입력란 '/' 드롭다운 + 메뉴 버튼)
#    ⚠️ 명령어 이름은 소문자 영문/숫자/_ 만 허용 → 한글 명령(/보유종목)은 메뉴 불가.
#       영문 별칭(holdings/cleanup)을 등록하고 한글 명령도 그대로 동작하게 유지.
# ====================================================
# ====================================================
# 📉 관심종목 평활점수 (B 매도전략 sell_state_b.json)
# ====================================================
SELL_STATE_FILE = os.path.join(LOG_DIR, "sell_state_b.json")
SMOOTH_THRESH   = sell_strategy_b.SELL_THRESH    # 평활 매도임계
SMOOTH_CONFIRM  = sell_strategy_b.CONFIRM_DAYS   # 연속 거래일수


def get_smoothed_scores():
    """sell_state_b.json 을 매번 새로 읽어 code별 평활점수 상태 반환(다른 프로세스가 갱신).
       {code: {"smoothed": float|None, "raw": float|None, "below_days": int}}"""
    try:
        with open(SELL_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        return {}
    out = {}
    for code, e in state.items():
        if not isinstance(e, dict):
            continue
        c = str(code).split('.')[0].zfill(6)
        out[c] = {
            "smoothed":   e.get("last_smoothed"),
            "raw":        e.get("last_raw"),
            "below_days": e.get("below_days", 0),
        }
    return out


# ====================================================
# ⚙️ 매매 운영 스위치 (2026-11-09) — 신용매수 우선 / 가격 손절 켜기·끄기 (소유자 전용)
#    값은 logs/trading_switches.json(kis_api/trade_switches.py). 매수·매도 프로그램이 매 판정마다 다시 읽어
#    재시작 없이 반영된다.
# ====================================================
def _credit_room_line():
    """신용주문가능금액(삼성전자 기준, kt00012) 한 줄."""
    try:
        room, info = kiwoom_trading.fetch_credit_room("005930")
    except Exception as e:
        return f"  · 신용주문가능: 조회 오류({e})"
    if room is None:
        return f"  · 신용주문가능: 조회 불가({info})"
    tail = " — 미수·예수금 부족 등으로 지금은 신용매수가 나가지 않고 현금·당초 비중으로 대체" if room <= 0 else ""
    return f"  · 신용주문가능 {room:,}원 (삼성전자 기준·{info}){tail}"


def _stop_preview():
    """손절이 켜져 있을 때 '지금' 대상이 될 보유종목(예상): 평단 대비 STOP_PCT 이하 & 현재 점수 < STOP_SCORE_KEEP.
       반환 [(name, code, 수익률, raw|None)] · 조회 실패 None. (실제 판정은 Update_Promising 의 최신 점수·평단 기준)"""
    tm = kiwoom_trading.fetch_holdings_tranche_map()
    if tm is None:
        return None
    names = {h["code"]: h.get("name", "") for h in (kiwoom_trading.fetch_all_holdings() or [])}
    sm = get_smoothed_scores()
    out = []
    for code, poss in tm.items():
        qty = sum(p["qty"] for p in poss)
        if qty <= 0:
            continue
        avg = sum(p["qty"] * p["avg_buy_price"] for p in poss) / qty
        cur = max((p.get("cur_price", 0) or 0) for p in poss)
        if avg <= 0 or cur <= 0:
            continue
        r = cur / avg - 1
        raw = (sm.get(code) or {}).get("raw")
        if r <= sell_strategy_b.STOP_PCT and (raw is None or raw < sell_strategy_b.STOP_SCORE_KEEP):
            out.append((names.get(code, ""), code, r, raw))
    out.sort(key=lambda x: x[2])
    return out


def send_long(chat_id, lines, limit=3800):
    """줄 목록을 텔레그램 길이 제한(4096자) 안쪽으로 나눠 여러 메시지로 보낸다."""
    buf = ""
    for ln in lines:
        if buf and len(buf) + len(ln) + 1 > limit:
            send_message(chat_id, buf)
            buf = ""
        buf = f"{buf}\n{ln}" if buf else ln
    if buf:
        send_message(chat_id, buf)


def _latest_ai_map(today, max_files=15):
    """종목별 가장 최근 AI 평가 {code: (date, result)}. 오늘은 results_all + results(큐 우선), 이전은 날짜별 results_all."""
    import glob
    out = {}
    files = sorted(glob.glob(os.path.join(LOG_DIR, "*_claude_results_all.json")), reverse=True)[:max_files]
    q = os.path.join(LOG_DIR, f"{today}_claude_results.json")
    # 오래된 것부터 덮어써서 최신이 남게 — 오늘 큐(results.json)가 마지막
    for fp in list(reversed(files)) + ([q] if os.path.exists(q) else []):
        d = os.path.basename(fp)[:8]
        try:
            with open(fp, encoding="utf-8-sig") as f:
                data = json.loads(f.read())
        except Exception:
            continue
        data = data.get("results", []) if isinstance(data, dict) else data
        for r in data or []:
            if not isinstance(r, dict) or r.get("claude_score") in (None, ""):
                continue
            c = str(r.get("code", "")).split(".")[0].strip().zfill(6)
            if c:
                out[c] = (d, r)
    return out


def _fmt_man(v):
    """원 → 만원 단위 문자열(부호 유지)."""
    return f"{v / 10000:,.0f}만"


def _portfolio_report():
    """(2026-11-24) /현황: 보유종목 현황(수량·평단·현재가·손익·비중) + 점수(V3 현재·평활·AI)·매도/매수 상태.
       반환 = 줄 목록, 잔고 조회 실패 시 None."""
    tm = None
    for i in range(3):                              # kt00018 유량(429) 대비 짧게 재시도
        tm = kiwoom_trading.fetch_holdings_tranche_map()
        if tm is not None:
            break
        time.sleep(1.5 * (i + 1))
    if tm is None:
        return None
    now = datetime.now()
    today = now.strftime("%Y%m%d")
    time.sleep(0.3)
    total = kiwoom_trading.fetch_total_assets()
    time.sleep(0.3)
    cash = kiwoom_trading.fetch_order_cash()

    names = {}
    try:
        with open(os.path.join(LOG_DIR, "stock_master.json"), encoding="utf-8") as f:
            names = {c: str((v or {}).get("name") or "") for c, v in (json.load(f).get("stocks") or {}).items()}
    except Exception:
        pass
    plan = {}
    try:
        with open(os.path.join(LOG_DIR, f"{today}_autobuy_plan.json"), encoding="utf-8") as f:
            plan = json.load(f) or {}
    except Exception:
        pass
    targets = plan.get("targets") or {}
    held_note = plan.get("held") or {}
    sm = get_smoothed_scores()
    ai = _latest_ai_map(today)
    stop_on = sell_strategy_b.stop_enabled()
    thr = SMOOTH_THRESH

    rows = []
    for code, ps in tm.items():
        qty = sum(p["qty"] for p in ps)
        if qty <= 0:
            continue
        pur = sum(p.get("purchase_amount") or p["qty"] * p["avg_buy_price"] for p in ps)
        avg = pur / qty
        cur = max((p.get("cur_price", 0) or 0) for p in ps)
        ev = cur * qty if cur > 0 else pur
        crd = sum(p["qty"] for p in ps if p.get("crd_type") in ("01", "03"))
        dam = sum(p["qty"] for p in ps if p.get("crd_type") == "08")
        name = names.get(code) or next((p["name"] for p in ps if p.get("name")), "") or code
        rows.append(dict(code=code, name=name, qty=qty, avg=avg, cur=cur, pur=pur, ev=ev, crd=crd, dam=dam))
    if not rows:
        return [f"📭 보유종목이 없습니다. ({now:%m/%d %H:%M})"]
    rows.sort(key=lambda r: -r["ev"])

    tot_ev = sum(r["ev"] for r in rows)
    tot_pur = sum(r["pur"] for r in rows)
    pl = tot_ev - tot_pur
    # 비중 분모 = 오늘 plan 기준 총자산(목표 비중·1%p 추가매수 판정과 같은 기준), 없으면 지금 총자산
    denom = int(plan["base"]) if plan.get("base") else (total if total and total > 0 else None)
    lines = [f"📊 보유 현황 ({now:%m/%d %H:%M}) · {len(rows)}종목"
             + (f" (신용 {sum(1 for r in rows if r['crd'])})" if any(r["crd"] for r in rows) else "")]
    lines.append(f"총자산 {_fmt_man(total)}원" if total else "총자산 조회 실패")
    lines.append(f"주식평가 {_fmt_man(tot_ev)}원 · 평가손익 {pl / 10000:+,.0f}만원"
                 f" ({(pl / tot_pur * 100) if tot_pur else 0:+.1f}%)")
    if cash is not None:
        lines.append(f"주문가능현금 {_fmt_man(cash)}원")
    if plan.get("base"):
        lines.append(f"매수 기준 총자산 {_fmt_man(int(plan['base']))}원 (오늘 plan)")
    try:
        if not trade_switches.get("buy"):
            lines.append("⏸️ 자동매수 일시정지 중 (/매수재개)")
    except Exception:
        pass
    lines.append("")

    flag_cnt = {"sell": 0, "warn": 0, "stop": 0}
    for i, r in enumerate(rows, 1):
        code = r["code"]
        rt = (r["cur"] / r["avg"] - 1) if r["avg"] > 0 and r["cur"] > 0 else None
        wt = f"{r['ev'] / denom * 100:.1f}%" if denom else "-"
        kind = []
        if r["crd"]:
            kind.append(f"신용 {r['crd']:,}")
        if r["dam"]:
            kind.append(f"담보 {r['dam']:,}")
        kind_s = f" ({' · '.join(kind)})" if kind else ""

        info = sm.get(code) or {}
        raw, smv = info.get("raw"), info.get("smoothed")
        t = targets.get(code) or {}
        if raw is None and t.get("score100") is not None:
            raw = float(t["score100"]) / 100
        flags = []
        if smv is not None and smv < thr:
            streak = info.get("below_days", 0) + 1
            if streak >= SMOOTH_CONFIRM:
                flags.append(f"🚨 매도구간({streak}일)"); flag_cnt["sell"] += 1
            else:
                flags.append(f"⚠️ 평활<{thr * 100:.0f}({streak}일)"); flag_cnt["warn"] += 1
        if raw is not None and raw < 0:
            flags.append("🚨 점수<0")
        if (stop_on and rt is not None and rt <= sell_strategy_b.STOP_PCT
                and (raw is None or raw < sell_strategy_b.STOP_SCORE_KEEP)):
            flags.append("🛑 손절대상"); flag_cnt["stop"] += 1
        sc = f"점수 {raw * 100:.1f}" if raw is not None else "점수 -"
        sc += f" · 평활 {smv * 100:.1f}" if smv is not None else " · 평활 -"

        a = ai.get(code)
        if a:
            d, ar = a
            rec = str(ar.get("recommendation", "")).upper()
            op = ("강력매수" if rec == "BUY" and ar.get("grade") == "강력매수"
                  else {"BUY": "매수", "HOLD": "관망", "AVOID": "회피"}.get(rec, ar.get("grade") or rec))
            try:
                asc = f"{float(ar.get('claude_score')):.0f}"
            except (TypeError, ValueError):
                asc = str(ar.get("claude_score"))
            ai_s = f"AI {asc} {op}" + ("" if d == today else f"({d[4:6]}/{d[6:]})")
        else:
            ai_s = "AI -"

        if t:
            buy_s = f"목표 {t.get('alloc', 0):g}%" + (" 신용" if t.get("credit") else "")
            if (t.get("target_qty") or 0) > r["qty"]:
                buy_s += f" · 목표까지 {t['target_qty'] - r['qty']:,}주"
        else:
            buy_s = {"ai_hold": "AI 관망·회피 → 추가매수 없음", "prior_hold": "직전 AI 관망·회피 → 추가매수 없음",
                     "wait": "정규장 재평가 대기", "below": "정규장 60점 미만 → 추가매수 없음",
                     "lowheld": "40점 보조·보유 → 추가매수 없음"}.get(held_note.get(code), "")

        lines.append(f"{i}. {r['name']}({code}) {r['qty']:,}주{kind_s}")
        lines.append(f"   평단 {r['avg']:,.0f} → {r['cur']:,.0f}"
                     + (f" ({rt * 100:+.1f}%)" if rt is not None else "")
                     + f" · 평가 {_fmt_man(r['ev'])} · 비중 {wt}")
        lines.append(f"   {sc} · {ai_s}" + (f"  {' '.join(flags)}" if flags else ""))
        if buy_s:
            lines.append(f"   {buy_s}")

    lines.append("")
    summ = []
    if flag_cnt["sell"]:
        summ.append(f"🚨 매도구간 {flag_cnt['sell']}")
    if flag_cnt["warn"]:
        summ.append(f"⚠️ 평활 경고 {flag_cnt['warn']}")
    if flag_cnt["stop"]:
        summ.append(f"🛑 손절대상 {flag_cnt['stop']}")
    if summ:
        lines.append(" · ".join(summ))
    lines.append(f"※ 점수=V3 현재(×100) · 평활=3일 평균, 평활<{thr * 100:.0f}점 {SMOOTH_CONFIRM}거래일 연속 시 전량청산"
                 + ("" if stop_on else " · 가격 손절 꺼짐"))
    lines.append("※ 비중=평가금액÷" + ("매수 기준 총자산" if plan.get("base") else "총자산")
                 + " · 목표=오늘 매수 plan 비중(신용 종목은 2배)")
    return lines


def _buy_resume_kick():
    """(2026-11-20) 매수 재개: ① 재개 시각 기록(execution_monitor 가 이보다 새 plan 이 나올 때까지 매수 대기)
       ② 오늘 기준 총자산(매수한도) 스냅샷을 치워 지금 값으로 다시 잡게 하고 ③ auto_buy 를 바로 실행해 plan 재산출.
       반환 = 안내 줄 목록."""
    import subprocess
    today = datetime.now().strftime("%Y%m%d")
    log_dir = os.path.join(PROJECT_DIR, "logs")
    now = datetime.now()
    rz = os.path.join(log_dir, f"{today}_buy_resume.json")
    tmp = rz + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": time.time(), "at": now.strftime("%H:%M:%S")}, f)
    os.replace(tmp, rz)
    out = []
    bp = os.path.join(log_dir, f"{today}_autobuy_base.json")
    try:
        with open(bp, encoding="utf-8") as f:
            old = int((json.load(f) or {}).get("base") or 0)
        os.replace(bp, bp + f".bak_resume_{now.strftime('%H%M%S')}")
        out.append(f"  · 이전 매수한도(기준 총자산) {old:,}원 → 지금 총자산으로 재산정")
    except FileNotFoundError:
        out.append("  · 매수한도(기준 총자산)를 지금 총자산으로 산정")
    except Exception as e:
        out.append(f"  ⚠️ 기준 총자산 파일 처리 실패({e}) — 기존 한도로 재산출")
    try:
        after = ["--after"] if kiwoom_trading.is_nxt_after_buy_window() else []   # 장후 NXT 창이면 장후 plan 으로
        subprocess.Popen([sys.executable, os.path.join(PROJECT_DIR, "auto_buy.py")] + after, cwd=PROJECT_DIR,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out.append("  · 매수 plan 재산출 시작 — 새 plan 이 나오면(보통 1분 이내) 매수가능금액을 비중대로 재배분해 매수")
    except Exception as e:
        out.append(f"  ⚠️ plan 재산출 실행 실패({e}) — 다음 정기 갱신(10분 이내)부터 매수")
    return out


# ── (2026-11-27) 출금 계산: /출금계산 N [목표담보비율] — 계산만, 주문 없음(kis_api/withdraw_calc.py) ──
def _withdraw_command(args):
    """줄 목록 반환. args 예: ['500만'] · ['3억', '2000만'] · ['1.5억', '150']."""
    import re
    from kis_api import withdraw_calc as wc
    toks = [a for a in args if a.strip()]
    keep = wc.KEEP_RATIO_DEFAULT
    # 마지막 토큰이 '150%' 또는 단위 없는 100~500 숫자면 목표 담보비율('1억 2' 같은 금액 끝자리를 비율로 오인하지 않게 100 이상만)
    if len(toks) >= 2 and re.fullmatch(r"\d+(\.\d+)?%?", toks[-1]) \
            and (toks[-1].endswith("%") or 100 <= float(toks[-1]) <= 500):
        keep = wc.parse_ratio(toks[-1])
        toks = toks[:-1]
        if keep is None or keep < wc.BROKER_MIN_RATIO - 1e-9:
            return [f"❓ 목표 담보비율은 {wc.BROKER_MIN_RATIO * 100:.0f}% 이상으로 넣어 주세요. 예) /출금계산 500만 150"]
    N = None
    if toks:
        if sum(1 for x in toks if re.fullmatch(r"[\d,.]+원?", x)) > 1:   # '500 600' 처럼 단위 없는 수가 둘 이상 → 이어붙이면 오독
            return ["❓ 금액이 모호합니다. 단위를 붙여 주세요. 예) /출금계산 500만 · /출금계산 1억 5000만 · /출금계산 500만 150"]
        N = wc.parse_amount("".join(toks))
        if N is None:
            return ["❓ 금액을 읽지 못했습니다. 예) /출금계산 500만 · /출금계산 1.5억 · /출금계산 5000000 · /출금계산 500만 150"]
    snap, err = wc.fetch_snapshot()
    if snap is None:
        return [f"❌ {err} — 잠시 후 다시 시도해 주세요. (주문 안 냄)"]
    return wc.report(snap, N, keep)


# ── (2026-11-27) 신용매수 한계 담보비율: /담보비율 150 · /담보비율 끄기 · /담보비율(현황) ──
def _ratio_status_lines(lim):
    """현재 담보비율·한도까지 신용으로 더 살 수 있는 금액(execution_monitor 와 같은 식)."""
    dep = kiwoom_trading._post("kt00001", "/api/dostk/acnt", {"qry_tp": "3"})
    time.sleep(0.35)
    top = kiwoom_trading._post("kt00018", "/api/dostk/acnt", {"qry_tp": "2", "dmst_stex_tp": "KRX"})
    if not dep or dep.get("return_code") != 0 or not top or top.get("return_code") != 0:
        return ["  · 담보비율 조회 실패"]
    P = kiwoom_trading._pint
    entr, d2, L = P(dep.get("entr")), P(dep.get("d2_entra")), P(top.get("tot_crd_loan_amt"))
    try:
        rb = float(str(dep.get("crd_grnt_rt") or "0").strip() or 0) / 100.0
    except ValueError:
        rb = 0.0
    c_cur = entr + P(top.get("tot_evlt_amt"))
    C = (min(rb * L, c_cur) if (L > 0 and rb > 0) else c_cur) - max(0, entr - d2)
    out = [f"  · 지금 담보비율(키움) {rb * 100:.2f}% · 보수적 추정 {C / L * 100:.2f}% · 신용융자 {L:,}원" if L > 0
           else "  · 신용융자 없음"]
    if lim:
        r = lim / 100.0
        cap = max(0, int((C - r * L) / (r - 1.0)))
        out.append(f"  · 한도 {lim:.0f}%까지 신용으로 더 살 수 있는 금액 약 {cap:,}원"
                   + (" — 지금은 신용매수 안 함(현금 매수는 담보비율에 영향 없음)" if cap < 10_000 else ""))
    return out


def _ratio_command(args, chat_id):
    usage = ("사용법: /담보비율 150 (신용매수 후 담보비율이 150% 아래로 내려가지 않게) · /담보비율 끄기\n"
             "        (영문 /ratio 150 · /ratio off)")
    cur = trade_switches.get_num("credit_ratio_min")
    if not args:
        lines = ["🛡️ 신용매수 한계 담보비율: " + (f"{cur:.0f}%" if cur else "꺼짐")]
        lines += _ratio_status_lines(cur)
        return "\n".join(lines + ["", usage])
    w = args[0].strip().replace("%", "")
    if trade_switches.parse_onoff(w) is False or w in ("해제",):
        k, prev, new = trade_switches.set_num("credit_ratio_min", None, by=f"telegram:{chat_id}")
        print(f"   🛡️ [{chat_id}] 담보비율 한도 {prev} → 꺼짐", flush=True)
        return "🛡️ 신용매수 한계 담보비율 꺼짐 — 신용주문가능금액까지 종전대로 신용매수"
    try:
        v = float(w)
    except ValueError:
        return "❓ 숫자를 넣어 주세요.\n" + usage
    if not (100 < v <= 500):
        return "❓ 100 초과 ~ 500 이하로 넣어 주세요.\n" + usage
    k, prev, new = trade_switches.set_num("credit_ratio_min", v, by=f"telegram:{chat_id}")
    print(f"   🛡️ [{chat_id}] 담보비율 한도 {prev} → {new}", flush=True)
    lines = [f"🛡️ 신용매수 한계 담보비율: {('꺼짐' if not prev else f'{prev:.0f}%')} → {v:.0f}%",
             "  · 신용으로 사면 담보비율이 이 값 아래로 내려가는 만큼은 신용으로 사지 않음(다음 틱부터, 재시작 불필요)",
             "  · 한도에 걸리면 신용 소진과 같이 처리(신용가능 종목도 현금으로 2배 목표까지) — 현금 매수는 담보비율 영향 없음",
             "  · 담보비율은 키움 값과 현재가 기준 중 낮은 값, 미결제 현금매수 대금 차감(보수적)"]
    if v < 140:
        lines.append("  ⚠️ 140% 미만 — 키움 담보유지비율(140% 가정) 아래라 추가담보·반대매매 위험")
    lines += _ratio_status_lines(v)
    return "\n".join(lines)


# ── (2026-11-23) 신용 물량 일괄매도: /신용매도(미리보기) → /신용매도 확인(집행은 execution_monitor) ──
CS_CONFIRM_SEC = 180
CS_MSG_MAX_AGE = 60        # 이보다 오래된 텔레그램 메시지의 미리보기·확인은 무시
_cs_preview = {"ts": 0.0}


def _cs_paths():
    today = datetime.now().strftime("%Y%m%d")
    d = os.path.join(PROJECT_DIR, "logs")
    return today, os.path.join(d, f"{today}_credit_sell_cmd.json"), os.path.join(d, f"{today}_credit_sell_exec.json")


def _cs_read(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except Exception:
        return None


def _cs_write(path, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _credit_sell_active():
    """오늘 신용매도가 정규장에서 진행 중인가(취소·완료 전)."""
    if not kiwoom_trading.is_market_open():
        return False
    _, cp, ep = _cs_paths()
    cmd = _cs_read(cp)
    if not cmd or cmd.get("cancel"):
        return False
    st = _cs_read(ep) or {}
    return not (st.get("id") == cmd.get("id") and st.get("done"))


def _cs_positions():
    """신용융자 트랜치 종목별 집계 [{code,name,qty,sellable,cur,avg}]. 잔고 조회 실패 시 None."""
    tm = None
    for i in range(3):
        tm = kiwoom_trading.fetch_holdings_tranche_map()
        if tm is not None:
            break
        time.sleep(1.5)
    if tm is None:
        return None
    # 종목명: 주식 마스터 우선, 없으면 같은 잔고 응답의 종목명(추가 잔고 조회는 429 로 실패해 이름이 비던 문제 — 11-23)
    names = {}
    try:
        with open(os.path.join(PROJECT_DIR, "logs", "stock_master.json"), encoding="utf-8") as f:
            names = {c: str((v or {}).get("name") or "") for c, v in (json.load(f).get("stocks") or {}).items()}
    except Exception:
        pass
    out = []
    for code, ps in tm.items():
        cr = [p for p in ps if str(p.get("crd_type") or "").strip() in ("01", "03")]
        qty = sum(int(p["qty"]) for p in cr)
        if qty < 1:
            continue
        cur = max(int(p.get("cur_price", 0) or 0) for p in ps)
        avg = sum(int(p["qty"]) * float(p["avg_buy_price"]) for p in cr) / qty
        out.append({"code": code, "name": names.get(code) or next((p["name"] for p in ps if p.get("name")), ""), "qty": qty,
                    "sellable": sum(int(p.get("sell_possible_qty", 0) or 0) for p in cr), "cur": cur, "avg": avg})
    return sorted(out, key=lambda x: -x["qty"] * x["cur"])


def _credit_sell_command(args, chat_id, msg_ts=None):
    word = (args[0].lower() if args else "")
    today, cp, ep = _cs_paths()
    # 봇 재시작 등으로 밀려 온 옛 메시지가 미리보기·확인을 재생해 매도가 나가지 않게(메시지 발송 시각 기준)
    stale = msg_ts is not None and time.time() - float(msg_ts) > CS_MSG_MAX_AGE
    if stale and word not in ("취소", "중지", "cancel", "stop"):
        return "⌛ 오래전에 보낸 신용매도 명령이라 무시했습니다(주문 안 냄). 필요하면 다시 보내 주세요."
    if word in ("취소", "중지", "cancel", "stop"):
        if not _credit_sell_active():
            return "ℹ️ 진행 중인 신용매도가 없습니다."
        _cs_write(cp, {"date": today, "id": f"c{int(time.time() * 1000)}", "cancel": True})
        print(f"   💳 [{chat_id}] 신용매도 취소", flush=True)
        return "🛑 신용매도 취소 요청 — 다음 틱(4초)에 남은 주문을 취소합니다. 자동매수는 정지 상태로 유지됩니다(/매수재개)."
    pos = _cs_positions()
    if pos is None:
        return "❌ 잔고 조회 실패 — 잠시 후 다시 시도해 주세요. (주문 안 냄)"
    if not pos:
        return "ℹ️ 신용으로 보유한 종목이 없습니다."
    if word in ("확인", "실행", "confirm", "yes"):
        if time.time() - _cs_preview["ts"] > CS_CONFIRM_SEC:
            word = ""                    # 미리보기 없음·만료 → 아래에서 다시 보여줌
        elif not kiwoom_trading.is_market_open():
            return "⏰ 정규장 시간에만 실행됩니다. (주문 안 냄)"
        else:
            _cs_preview["ts"] = 0.0
            bad = [p for p in pos if p["cur"] <= 0]
            good = [p for p in pos if p["cur"] > 0]
            if not good:
                return "❌ 현재가 조회 실패 — 주문 안 냄"
            prices = {p["code"]: kiwoom_trading.normalize_krx_price(p["cur"]) for p in good}
            names = {p["code"]: p["name"] for p in good}
            # 판 돈·신용여력으로 다시 사지 않도록 자동매수를 먼저 정지
            trade_switches.set_switch("buy", False, by=f"telegram:{chat_id}:credit_sell")
            _cs_write(cp, {"date": today, "id": f"s{int(time.time() * 1000)}", "cancel": False,
                           "at": datetime.now().strftime("%H:%M:%S"), "prices": prices, "names": names})
            print(f"   💳 [{chat_id}] 신용매도 실행 {len(prices)}종목", flush=True)
            amt = sum(p["qty"] * prices[p["code"]] for p in good)
            lines = [f"💳 신용매도 시작 — {len(good)}종목 · 약 {amt:,}원",
                     "  · 기준가(지금 현재가) 이상 매수호가만 매도, 현금·담보 물량은 안 팝니다",
                     "  · 자동매수는 정지했습니다(끝난 뒤 /매수재개)",
                     "  · 가격이 기준가 아래로 내려가면 대기 → /신용매도 다시 보낸 뒤 확인하면 그때 현재가로 재산정",
                     "  · 중단: /신용매도 취소"]
            if bad:
                lines.append("  ⚠️ 현재가 없어 제외: " + ", ".join(p["name"] or p["code"] for p in bad))
            return "\n".join(lines)
    _cs_preview["ts"] = time.time()
    total = sum(p["qty"] * p["cur"] for p in pos)
    lines = [f"💳 신용매도 미리보기 — {len(pos)}종목 · 약 {total:,}원 (아직 주문 안 냄)"]
    for p in pos[:30]:
        r = (p["cur"] / p["avg"] - 1) * 100 if p["avg"] > 0 else 0
        lock = f" (매도가능 {p['sellable']:,})" if p["sellable"] < p["qty"] else ""
        lines.append(f"  · {p['name'] or p['code']}({p['code']}) {p['qty']:,}주{lock} × {p['cur']:,}원 · 평단대비 {r:+.1f}%")
    if _credit_sell_active():
        lines.append("\n⚠️ 지금 신용매도 진행 중 — 확인하면 남은 물량 기준가를 현재가로 재산정합니다.")
    lines += ["", f"실행: {CS_CONFIRM_SEC // 60}분 안에 /신용매도 확인",
              "  · 현재가 이상 매수호가로 매도 · 현금·담보 물량 제외 · 자동매수 정지"]
    return "\n".join(lines)


def _switch_command(cmd, args, chat_id):
    """/스위치 · /신용 [켜기|끄기] · /손절 [켜기|끄기] (영문 /switch · /credit · /stoploss) → 응답 문자열."""
    if cmd in ("/매수정지", "/매수재개"):          # (2026-11-20) 일시 매수정지·재개 단축 명령
        args = ["끄기" if cmd == "/매수정지" else "켜기"]
        cmd = "/매수"
    key = (None if cmd in ("/스위치", "/switch")
           else "buy" if cmd in ("/매수", "/buy")
           else "credit_buy" if cmd in ("/신용", "/credit")
           else "nxt_buy" if cmd in ("/nxt", "/넥스트") else "stop_loss")
    usage = ("바꾸기: /매수정지 · /매수재개 · /신용 켜기|끄기 · /nxt 켜기|끄기 · /손절 켜기|끄기\n"
             "        (영문 /buy off|on · /credit on|off · /nxt on|off · /stoploss on|off)\n"
             "신용 물량 일괄매도: /신용매도(미리보기) → /신용매도 확인 · 중단 /신용매도 취소\n"
             "        (영문 /creditsell · /creditsell 확인 · /creditsell 취소)")
    stop_p = abs(sell_strategy_b.STOP_PCT) * 100
    keep_p = sell_strategy_b.STOP_SCORE_KEEP * 100
    if key is None or not args:
        lines = ["⚙️ 매매 스위치 현황", trade_switches.status_text()]
        if key in (None, "credit_buy", "nxt_buy"):
            lines.append(_credit_room_line())
        if key == "nxt_buy":
            lines.append("  · NXT 애프터 신용매수: 거래일 15:35~19:55, 오늘 매수 plan 의 신용가능 종목 중 "
                         "NXT 시장 평균(종가 대비)이 마이너스일 때 NXT 매도호가 ≤ 종가×(1+평균−3%p) 물량을 신용 2배 목표까지(신용매수 우선도 켜져 있어야 동작)")
        if key == "stop_loss" and not trade_switches.get("stop_loss"):
            pv = _stop_preview()
            if pv is not None:
                lines.append(f"  · 지금 손절을 켜면 예상 대상 {len(pv)}종목"
                             + ("".join(f"\n     - {n}({c}) {r*100:+.1f}%" for n, c, r, _ in pv[:15]) if pv else ""))
        lines += ["", usage]
        return "\n".join(lines)
    v = trade_switches.parse_onoff(args[0])
    if v is None:
        return "❓ 켜기/끄기 를 붙여 주세요.\n" + usage
    if key == "buy" and v and _credit_sell_active():
        return "⛔ 신용매도 진행 중이라 매수를 재개할 수 없습니다. 끝난 뒤 또는 /신용매도 취소 후 /매수재개"
    k, prev, new = trade_switches.set_switch(key, v, by=f"telegram:{chat_id}")
    print(f"   ⚙️ [{chat_id}] 스위치 {k}: {prev} → {new}", flush=True)
    onoff = lambda b: "켜짐" if b else "꺼짐"
    same = " (이미 같은 상태)" if prev == new else ""
    if k == "buy":
        if new:
            body = [f"▶️ 자동매수 재개{same}"]
            if not prev:
                body += _buy_resume_kick()
            body.append("  · 매도(점수 청산·손절)는 정지 중에도 계속 동작했습니다")
        else:
            body = [f"⏸️ 일시 매수정지{same}",
                    "  · 다음 틱(4초)부터 미체결 매수주문 취소 · 새 매수 없음(정규장·NXT)",
                    "  · 순위교체 매도도 멈춤 — 수기 매도·출금 후 /매수재개",
                    "  · 보유종목 자동매도(점수 청산·손절)는 그대로 동작",
                    "  · 재개하면 그때 총자산으로 매수한도를 다시 잡고 비중대로 재배분"]
    elif k == "credit_buy":
        if new:
            body = ["💳 신용매수 우선: " + f"{onoff(prev)} → {onoff(new)}{same}",
                    "  · 신용가능 종목 = 신용매수 · 비중 2배(60점대 10%~90점대 40%, 100점 50%, 40점 보조 10%)",
                    "  · 신용불가 종목 = 현금 · 당초 비중(5~25%)",
                    "  · 매수 순서: 신용가능(신규→보유) → 신용불가",
                    "  · 실시간 집행은 바로, 목표수량은 다음 매수 plan 갱신(10분 이내)부터 반영",
                    _credit_room_line()]
        else:
            body = ["💳 신용매수 우선: " + f"{onoff(prev)} → {onoff(new)}{same}",
                    "  · 전 종목 현금 · 당초 비중(5~25%) — 11-09 이전 방식",
                    "  · 진행 중인 신용매수는 다음 틱(4초)부터 멈추고 현금·당초 비중 목표로 전환",
                    "  · 이미 신용으로 산 물량은 그대로 보유(매도 규칙 동일, 교체매도 대상 제외)"]
    elif k == "nxt_buy":
        if new:
            body = ["🌙 NXT 애프터 신용매수: " + f"{onoff(prev)} → {onoff(new)}{same}",
                    "  · 거래일 15:35~19:55 NXT 애프터마켓에서",
                    "  · 오늘 매수 plan 의 신용가능 종목 중 NXT 시장 평균(전 NXT 종목 시총가중·오늘 KRX 종가 대비)이 마이너스일 때 그보다 3%p 이상 더 빠진 물량을",
                    "  · 신용으로 2배 비중 목표까지 매수 (신용불가 종목은 제외)",
                    "  · 점수(정규장 60점+)·청산예정·당일매도 재매수 규칙은 정규장과 동일",
                    "  · 신용매수 우선(/신용)이 꺼져 있으면 동작 안 함",
                    _credit_room_line()]
            if not trade_switches.get("credit_buy"):
                body.append("  ⚠️ 지금 신용매수 우선이 꺼져 있어 NXT 매수도 동작하지 않습니다 — /신용 켜기")
        else:
            body = ["🌙 NXT 애프터 신용매수: " + f"{onoff(prev)} → {onoff(new)}{same}",
                    "  · 장후 NXT 매수 안 함 (정규장 매수는 그대로)",
                    "  · 이미 낸 NXT 미체결 주문은 20:00 에 자동 만료"]
    else:
        if new:
            body = ["🛑 가격 손절: " + f"{onoff(prev)} → {onoff(new)}{same}",
                    f"  · 평단 대비 -{stop_p:.0f}% 이하 & 현재 점수 {keep_p:.0f}점 미만 → 전량 매도",
                    "  · 다음 매도 판정(수십 초 이내)부터 반영 — 정규장이면 바로 매도 집행"]
            pv = _stop_preview()
            if pv is None:
                body.append("  · 현재 해당 종목: 잔고 조회 실패")
            else:
                body.append(f"  · 지금 기준 예상 대상 {len(pv)}종목"
                            + ("".join(f"\n     - {n}({c}) {r*100:+.1f}%" for n, c, r, _ in pv[:15]) if pv else ""))
        else:
            body = ["🛑 가격 손절: " + f"{onoff(prev)} → {onoff(new)}(일시 중지){same}",
                    "  · 점수 청산(평활<10점 2일 연속 · 점수 0 미만 30분)은 그대로 동작",
                    "  · 다음 매도 판정부터 손절 대상 제외(매도 plan 에서도 다음 갱신 때 빠짐)"]
    return "\n".join(body + ["", "⚙️ 현재\n" + trade_switches.status_text()])


def set_bot_commands():
    # 공통(모든 사용자에게 노출) — 매매/보유 관련 명령 제외
    common = [
        {"command": "help",  "description": "📖 사용법 안내"},
        {"command": "list",  "description": "📋 내 추적 종목 목록"},
        {"command": "top5",  "description": "🏆 점수 상위 5종목"},
        {"command": "top10", "description": "🏆 점수 상위 10종목"},
        {"command": "top20", "description": "🏆 점수 상위 20종목"},
        {"command": "del",    "description": "🗑️ 추적목록에서 종목 삭제 (예: /del 삼성전자, 카카오)"},
        {"command": "delall", "description": "🗑️ 내 추적목록 전체 삭제"},
    ]
    # 소유자 전용 — 키움 보유종목·방문자(chat_id) 관련 (친구 메뉴에는 표시하지 않음)
    owner_only = [
        {"command": "users",    "description": "👥 방문자 목록"},
        {"command": "pf",       "description": "📊 보유 현황·점수(V3·평활·AI) (=/현황)"},
        {"command": "wd",       "description": "🏧 출금 계산: /wd 500만 → 현금·신용 각각 얼마 팔지(주문 없음) (=/출금계산)"},
        {"command": "holdings", "description": "📥 키움 보유종목을 추적목록에 추가 (=/보유종목)"},
        {"command": "cleanup",  "description": "🧹 키움 미보유 종목 정리 (=/종목정리)"},
        {"command": "smooth",   "description": "📉 관심종목 평활점수 (=/평활)"},
        {"command": "switch",   "description": "⚙️ 매매 스위치 현황 (=/스위치)"},
        {"command": "buy",      "description": "⏸️ 자동매수 일시정지/재개: /buy off|on (=/매수정지 · /매수재개)"},
        {"command": "creditsell", "description": "💳 신용매도: 신용 물량 일괄매도 미리보기 → /creditsell 확인 · 취소 (=/신용매도)"},
        {"command": "credit",   "description": "💳 신용매수 우선 켜기/끄기: /credit on|off (=/신용 켜기|끄기)"},
        {"command": "ratio",    "description": "🛡️ 신용매수 한계 담보비율: /ratio 150 · /ratio off (=/담보비율)"},
        {"command": "nxt",      "description": "🌙 NXT 애프터 신용매수(시장평균 −3%p↓) 켜기/끄기: /nxt on|off"},
        {"command": "stoploss", "description": "🛑 가격 손절 켜기/끄기: /stoploss on|off (=/손절 켜기|끄기)"},
    ]
    try:
        # 1) 기본 스코프(모든 사용자): 공통 명령만
        requests.post(_tg_url("setMyCommands"), json={"commands": common}, timeout=5)
        # 2) 소유자 채팅 스코프: 공통 + 매매 명령
        res = requests.post(_tg_url("setMyCommands"), json={
            "commands": common + owner_only,
            "scope": {"type": "chat", "chat_id": int(secrets.TELEGRAM_CHAT_ID)},
        }, timeout=5)
        if res.json().get("ok"):
            print("   ✅ 텔레그램 명령어 메뉴 등록 완료 (소유자/공통 분리)", flush=True)
        else:
            print(f"   ⚠️ 명령어 메뉴 등록 실패: {res.text}", flush=True)
    except Exception as e:
        print(f"   ⚠️ 명령어 메뉴 등록 오류: {e}", flush=True)


# ====================================================
# 🗂️ 종목명 캐시 (종목명 → (코드, is_etf))
# ====================================================
def build_name_cache():
    """Data/Stock, Data/ETF 전체를 스캔해 종목명 → 코드 매핑 구축"""
    print("🗂️  종목명 캐시 구축 중...", flush=True)
    cache = {}  # {정규화된 이름: (code, is_etf)}

    for is_etf, data_dir in [(False, DATA_DIR_STOCK), (True, DATA_DIR_ETF)]:
        if not os.path.exists(data_dir):
            continue
        for fname in os.listdir(data_dir):
            if not (fname.startswith("A") and fname.endswith(".csv")):
                continue
            code = fname[1:7]
            try:
                df = pd.read_csv(
                    os.path.join(data_dir, fname),
                    nrows=1,
                    encoding="utf-8-sig",
                    usecols=["name"],
                )
                if not df.empty:
                    name = str(df["name"].iloc[0]).strip()
                    if name:
                        cache[name.lower()] = (code, is_etf)
            except Exception:
                pass

    print(f"   ✅ {len(cache)}개 종목 캐시 완료", flush=True)
    return cache


def find_by_query(query: str, name_cache: dict):
    """
    코드(6자리 숫자) 또는 종목명(부분 일치)으로 (code, is_etf) 반환.
    여러 개 일치할 경우 완전 일치 우선, 그 다음 첫 번째 부분 일치.
    """
    q = query.strip()

    # 6자리 숫자면 코드로 처리
    if q.isdigit() and len(q) == 6:
        # is_etf는 나중에 API로 확인
        return q, None

    q_lower = q.lower()

    # 완전 일치
    if q_lower in name_cache:
        return name_cache[q_lower]

    # 부분 일치 (짧은 이름 우선 정렬)
    matches = [(name, info) for name, info in name_cache.items() if q_lower in name]
    if matches:
        matches.sort(key=lambda x: len(x[0]))
        return matches[0][1]

    return None, None


# ====================================================
# 🤖 V3 모델 로드
# ====================================================
def load_models():
    models = {}
    print(f"📂 모델 로드 중... ({MODEL_DIR})", flush=True)

    if not os.path.exists(MODEL_DIR):
        print("❌ 모델 폴더 없음")
        return models

    for m_name, settings in MODEL_SETTINGS.items():
        m_path = os.path.join(MODEL_DIR, f"{m_name}_lstm_v3.h5")
        s_path = os.path.join(MODEL_DIR, f"{m_name}_lstm_v3.scaler")
        if os.path.exists(m_path) and os.path.exists(s_path):
            try:
                model = load_model(m_path)
                with open(s_path, "rb") as f:
                    scaler = pickle.load(f)
                models[m_name] = {
                    "model": model, "scaler": scaler,
                    "lookback": settings["lb"], "threshold": settings["thr"],
                    "weight": settings["weight"],
                    "type": "surge" if "target" in m_name else "drop",
                }
                print(f"   ✅ {m_name} (LB:{settings['lb']})")
            except Exception as e:
                print(f"   ⚠️ {m_name} 로드 실패: {e}")

    return models


# ====================================================
# 🔬 종목 분석 (Search_Stock_V3 로직)
# ====================================================
def analyze(code, models, max_lb):
    """
    종목 코드를 받아 V3 예측을 수행하고 결과 dict 반환.
    실패 시 None 반환.
    """
    k_val  = inquiry.fetch_index_change("0001")
    kq_val = inquiry.fetch_index_change("1001")

    kind   = inquiry.fetch_stock_kind(code)
    is_etf = kind in ("ETF", "ETN")

    rt = inquiry.fetch_realtime_price(code)
    if not rt:
        return None, "존재하지 않는 종목코드입니다."

    curr = inquiry.safe_int(rt.get("stck_prpr"))
    oprc = inquiry.safe_int(rt.get("stck_oprc"))
    if oprc == 0:
        oprc = curr

    stock_name = rt.get("hts_kor_isnm", "").strip() or inquiry.fetch_stock_name(code)

    target_date = pd.Timestamp.today().normalize()
    prog = inquiry.fetch_program_today(code, target_date.strftime("%Y%m%d"))
    p_net, p_ratio = 0, 0.0
    if prog:
        p_net  = inquiry.safe_int(prog.get("whol_smtn_ntby_qty"))
        p_tot  = inquiry.safe_int(prog.get("acml_vol"))
        if p_tot > 0:
            p_ratio = round(
                (inquiry.safe_int(prog.get("whol_smtn_shnu_vol")) +
                 inquiry.safe_int(prog.get("whol_smtn_seln_vol"))) / p_tot, 4
            )

    # 데이터 파일 찾기
    base_dir  = DATA_DIR_ETF if is_etf else DATA_DIR_STOCK
    file_path = os.path.join(base_dir, f"A{code}.csv")
    if not os.path.exists(file_path):
        alt_dir  = DATA_DIR_STOCK if is_etf else DATA_DIR_ETF
        alt_path = os.path.join(alt_dir, f"A{code}.csv")
        if os.path.exists(alt_path):
            file_path = alt_path
        else:
            # 이력 CSV 없으면 즉시 백필 생성 — 수동 추가 종목은 조건 미달이어도 추적하기 위해
            try:
                import build_stock_master as _bsm
                new_path = _bsm.ensure_stock_csv(code, stock_name)
            except Exception:
                new_path = None
            if new_path and os.path.exists(new_path):
                file_path = new_path
            else:
                return None, f"데이터 파일(A{code}.csv)이 없어 생성에 실패했습니다."

    df = pd.read_csv(file_path, encoding="utf-8-sig")
    df["date"] = pd.to_datetime(df["date"])
    if stock_name:
        df["name"] = stock_name
    elif "name" in df.columns:
        stock_name = df["name"].iloc[0]

    vol = inquiry.safe_int(rt.get("acml_vol"))
    today_row = {
        "date": target_date, "code": code, "name": stock_name,
        "open": oprc,
        "high": inquiry.safe_int(rt.get("stck_hgpr")),
        "low":  inquiry.safe_int(rt.get("stck_lwpr")),
        "close": curr, "volume": vol,
        "change_pct":    indicators.today_change_pct(rt, curr, df, target_date),  # 전일종가 대비(학습과 동일)
        "kospi_change":  k_val,
        "kosdaq_change": kq_val,
        "prog_net_qty":   p_net,
        "prog_ratio_vol": p_ratio,
    }

    # 휴장일(주말·KRX_HOLIDAYS) 가드(2026-11-09): 시세 API 는 휴장일에도 직전 거래일 값을 돌려준다 →
    #   오늘 행을 붙여 저장하면 직전일 복제 행이 일봉에 남는다(2026-08-22·10-05 수동 조회 사례).
    #   비거래일엔 오늘 행 없이 기존 일봉(직전 거래일 종가 기준)으로만 점수를 내고 CSV 는 저장하지 않는다.
    trading_today = kiwoom_trading.is_daily_row_date(target_date)
    df = df[df["date"] != target_date]
    if trading_today:
        df = pd.concat([df, pd.DataFrame([today_row])])
    df = df.sort_values("date").reset_index(drop=True)
    df = indicators.calculate_indicators_v3_save(df)

    df = indicators.fill_prog_net_ratio(df)   # 오늘 행 포함(기존: 열 존재 시 건너뛰어 오늘 행 0)
    for col in V3_FEATURES:
        if col not in df.columns:
            df[col] = 0.0
    df = df.fillna(0)

    # 원자적 저장 (temp + os.replace) — 동시 쓰기로 인한 줄바꿈 유실/파일 손상 방지 (거래일만)
    if trading_today:
        _tmp_path = file_path + ".tmp"
        df.to_csv(_tmp_path, index=False, encoding="utf-8-sig")
        os.replace(_tmp_path, file_path)

    if len(df) < max_lb:
        return None, f"데이터 부족 (필요: {max_lb}행, 현재: {len(df)}행)"

    # 예측
    probs  = {}
    s_sum, d_sum   = 0.0, 0.0
    s_hits, d_hits = 0, 0

    for m_name, info in models.items():
        try:
            window    = df.iloc[-info["lookback"]:][V3_FEATURES].values
            scaled    = info["scaler"].transform(window).reshape(1, info["lookback"], len(V3_FEATURES))
            tensor_in = tf.convert_to_tensor(scaled, dtype=tf.float32)
            prob      = float(info["model"](tensor_in, training=False)[0, 0])
            probs[m_name] = round(prob, 4)
            if prob > info["threshold"]:
                if info["type"] == "surge":
                    s_sum += prob * info["weight"]; s_hits += 1
                else:
                    d_sum += prob * info["weight"]; d_hits += 1
        except Exception:
            probs[m_name] = 0.0

    total_score = round(s_sum - d_sum, 4)
    cap         = inquiry.fetch_market_cap(code)
    avg_val     = (df["close"] * df["volume"]).tail(20).mean() if len(df) >= 20 else 0
    change_pct  = today_row["change_pct"]

    result = {
        "code": code, "name": stock_name, "kind": kind,
        "curr": curr, "change_pct": change_pct,
        "cap": cap, "avg_val": avg_val,
        "p_net": p_net,
        "total_score": total_score,
        "s_hits": s_hits, "d_hits": d_hits,
        "probs": probs,
    }

    return result, None


def _save_search_log(code, name, curr, cap, change_pct, total_score, s_hits, d_hits, is_etf, probs, chat_id=None):
    if not os.path.exists(LOG_DIR):
        os.makedirs(LOG_DIR)

    today_str  = datetime.now().strftime("%Y%m%d")
    hist_path  = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
    hist_exists = os.path.exists(hist_path)
    hist_fields = ["timestamp", "code", "name", "current_price", "market_cap",
                   "change_pct", "total_score", "net_hits", "surge_hits", "drop_hits", "signal", "chat_id"]

    type_str   = "ETF" if is_etf else "Stock"
    v3_path    = os.path.join(LOG_DIR, f"{today_str}_{type_str}_V3.csv")
    v3_exists  = os.path.exists(v3_path)
    v3_fields  = ["code", "name", "close_price", "market_cap", "score_total",
                  "net_hits", "surge_hits", "drop_hits", "time",
                  "target1", "target5", "target20", "drop1", "drop5", "drop20"]

    try:
        new_row = {
            "timestamp":     datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "code": code, "name": name,
            "current_price": curr, "market_cap": cap,
            "change_pct":    round(change_pct * 100, 2),
            "total_score":   total_score,
            "net_hits":      s_hits - d_hits,
            "surge_hits":    s_hits, "drop_hits": d_hits,
            "signal":        f"Target {s_hits} / Drop {d_hits}",
            "chat_id":       str(chat_id) if chat_id else "",
        }
        if hist_exists:
            df = _read_history_csv(hist_path)
            cid = str(chat_id) if chat_id else ""
            dup = (df['code'].astype(str).str.strip().str.zfill(6) == str(code)) & \
                  (df.get('chat_id', pd.Series(dtype=str)).fillna('') == cid)
            if dup.any():
                # 기존 행 업데이트
                for col, val in new_row.items():
                    if col in df.columns:
                        df.loc[dup, col] = val
                df.to_csv(hist_path, index=False, encoding='utf-8-sig')
                return  # 파일 저장 완료, 아래 append 생략
        with open(hist_path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=hist_fields, extrasaction="ignore")
            if not hist_exists:
                w.writeheader()
            w.writerow(new_row)
    except Exception as e:
        print(f"⚠️ 검색기록 저장 실패: {e}")

    try:
        with open(v3_path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=v3_fields, extrasaction="ignore")
            if not v3_exists:
                w.writeheader()
            w.writerow({
                "code": code, "name": name,
                "close_price": curr, "market_cap": cap,
                "score_total": total_score,
                "net_hits":    s_hits - d_hits,
                "surge_hits":  s_hits, "drop_hits": d_hits,
                "time":        datetime.now().strftime("%H:%M:%S"),
                **{k: probs.get(k, 0) for k in ["target1", "target5", "target20", "drop1", "drop5", "drop20"]},
            })
    except Exception as e:
        print(f"⚠️ V3 로그 저장 실패: {e}")


def _read_history_csv(hist_path):
    """컬럼 수가 다른 구/신 행이 섞인 Search_History.csv를 안전하게 읽는다."""
    try:
        return pd.read_csv(hist_path, encoding='utf-8-sig', dtype=str, on_bad_lines='skip')
    except TypeError:
        # pandas < 1.3 fallback
        return pd.read_csv(hist_path, encoding='utf-8-sig', dtype=str, error_bad_lines=False)


def delete_codes_from_history(codes, chat_id, today_str):
    """Search_History에서 해당 chat_id 의 codes 행을 한 번에 삭제.
       반환: (removed [(code,name)], missing [code]) — 오류 시 None"""
    hist_path = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
    if not os.path.exists(hist_path):
        return [], list(codes)
    try:
        df = _read_history_csv(hist_path)
        if 'code' not in df.columns or 'chat_id' not in df.columns:
            return [], list(codes)
        df['code'] = df['code'].apply(lambda x: str(x).strip().zfill(6) if str(x).strip().isdigit() else str(x).strip())
        mask = (df['chat_id'].fillna('') == str(chat_id)) & df['code'].isin(codes)
        names = {}
        for _, r in df[mask].iterrows():
            names.setdefault(r['code'], r['name'] if pd.notna(r.get('name')) else "")
        removed = [(c, names[c]) for c in codes if c in names]
        missing = [c for c in codes if c not in names]
        if removed:
            # 원자적 저장(temp + os.replace) — 동시 재작성으로 인한 파일 손상/행 유실 방지
            _tmp = hist_path + ".tmp"
            df[~mask].to_csv(_tmp, index=False, encoding='utf-8-sig')
            os.replace(_tmp, hist_path)
        return removed, missing
    except Exception as e:
        print(f"⚠️ 삭제 실패: {e}")
        return None


def delete_all_from_history(chat_id, today_str):
    """해당 chat_id 의 추적목록 전체 삭제. 반환: removed [(code,name)] — 오류 시 None"""
    mine = [c for c, _n, _s, _t in get_my_watchlist(chat_id, today_str)]
    if not mine:
        return []
    res = delete_codes_from_history(mine, chat_id, today_str)
    return None if res is None else res[0]


def get_my_watchlist(chat_id, today_str):
    """오늘 Search_History에서 해당 chat_id가 추가한 종목 목록 반환. [(code, name, total_score, timestamp), ...]"""
    hist_path = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
    if not os.path.exists(hist_path):
        return []
    try:
        df = _read_history_csv(hist_path)
        if 'code' not in df.columns or 'chat_id' not in df.columns:
            return []
        df['code'] = df['code'].apply(lambda x: str(x).strip().zfill(6) if str(x).strip().isdigit() else str(x).strip())
        df = df[df['chat_id'].fillna('') == str(chat_id)]
        df = df.sort_values('timestamp').drop_duplicates(subset='code', keep='last')
        return [
            (row['code'], row.get('name', ''), row.get('total_score', ''), row.get('timestamp', ''))
            for _, row in df.iterrows()
        ]
    except Exception as e:
        print(f"⚠️ 목록 조회 실패: {e}")
        return []


def add_holdings_to_history(holdings, chat_id, today_str):
    """키움 보유종목을 Search_History의 해당 chat_id 행으로 추가 (중복 code 건너뜀).
       반환: (added: [(code,name)], skipped: [(code,name)])"""
    if not os.path.exists(LOG_DIR):
        os.makedirs(LOG_DIR)
    hist_path   = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
    hist_exists = os.path.exists(hist_path)
    hist_fields = ["timestamp", "code", "name", "current_price", "market_cap",
                   "change_pct", "total_score", "net_hits", "surge_hits", "drop_hits", "signal", "chat_id"]
    cid = str(chat_id)

    # 기존 내 종목 코드 집합
    existing = set()
    if hist_exists:
        try:
            df = _read_history_csv(hist_path)
            if 'code' in df.columns and 'chat_id' in df.columns:
                mine = df[df['chat_id'].fillna('') == cid]
                existing = set(mine['code'].apply(
                    lambda x: str(x).strip().zfill(6) if str(x).strip().isdigit() else str(x).strip()))
        except Exception as e:
            print(f"⚠️ 보유종목 추가-기존조회 실패: {e}")

    added, skipped, rows_to_add = [], [], []
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for h in holdings:
        code = str(h['code']).strip().zfill(6)
        name = h.get('name', '')
        if code in existing:
            skipped.append((code, name))
            continue
        existing.add(code)
        rows_to_add.append({
            "timestamp": now_str, "code": code, "name": name,
            "signal": "보유종목", "chat_id": cid,
        })
        added.append((code, name))

    if rows_to_add:
        try:
            # append 는 utf-8(무BOM). utf-8-sig 로 열면 append 위치(파일 중간)에 BOM 이 끼어
            # 뒤 재작성 시 행 파싱이 깨질 수 있으므로 사용하지 않는다.
            with open(hist_path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=hist_fields, extrasaction="ignore")
                if not hist_exists:
                    w.writeheader()
                for r in rows_to_add:
                    w.writerow(r)
        except Exception as e:
            print(f"⚠️ 보유종목 추가 저장 실패: {e}")
            return [], skipped
    return added, skipped


def cleanup_history_by_holdings(chat_id, today_str, holding_codes):
    """내 Search_History 종목 중 키움 보유에 없는 종목 삭제.
       반환: removed [(code,name)] (오류 시 None)"""
    hist_path = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
    if not os.path.exists(hist_path):
        return []
    # 보유 목록이 비면(조회 실패·부분응답 등) 추적목록 전체가 삭제되는 사고 방지 → 정리 건너뜀
    holding_set = set(str(c).strip().zfill(6) for c in (holding_codes or []) if str(c).strip())
    if not holding_set:
        print("⚠️ 종목정리: 보유종목 코드 0개 → 전체 삭제 방지 위해 건너뜀")
        return []
    try:
        df = _read_history_csv(hist_path)
        if 'code' not in df.columns or 'chat_id' not in df.columns:
            return []
        df['code'] = df['code'].apply(
            lambda x: str(x).strip().zfill(6) if str(x).strip().isdigit() else str(x).strip())
        cid = str(chat_id)
        mask_mine   = df['chat_id'].fillna('') == cid
        mask_remove = mask_mine & (~df['code'].isin(holding_set))

        removed, seen = [], set()
        for _, r in df[mask_remove].iterrows():
            c = r['code']
            if c not in seen:
                seen.add(c)
                removed.append((c, r.get('name', '')))
        # 원자적 저장(temp + os.replace) — 동시 재작성으로 인한 파일 손상/행 유실 방지
        _tmp = hist_path + ".tmp"
        df[~mask_remove].to_csv(_tmp, index=False, encoding='utf-8-sig')
        os.replace(_tmp, hist_path)
        return removed
    except Exception as e:
        print(f"⚠️ 종목정리 실패: {e}")
        return None


def sync_owner_holdings(today_str):
    """정규장 마감 후 소유자(TELEGRAM_CHAT_ID) 추적목록을 키움 보유종목과 동기화.
    보유종목 추가(중복 제외) + 미보유 종목 삭제 (=/holdings + /cleanup 자동 수행).
    조회 실패 시 아무것도 지우지 않고 건너뛴다."""
    owner = secrets.TELEGRAM_CHAT_ID
    holdings = kiwoom_trading.fetch_all_holdings()
    if holdings is None:                      # 조회 실패 → 깜깜이 삭제 금지
        print("   ⚠️ [장마감 동기화] 보유종목 조회 실패 → 건너뜀", flush=True)
        return
    added, skipped = add_holdings_to_history(holdings, owner, today_str)
    holding_codes  = [h['code'] for h in holdings]
    removed = cleanup_history_by_holdings(owner, today_str, holding_codes)
    if removed is None:                       # 정리 오류 → 삭제 0 처리
        print("   ⚠️ [장마감 동기화] 종목정리 실패", flush=True)
        removed = []

    # 정리(add+cleanup) 완료 후에 다음 거래일 파일로 복사한다.
    # 스케줄러가 20:00 에 먼저 복사하지만 그건 정리 전 스냅샷이므로, 여기서 정리본으로 덮어써
    # 익일 추적목록이 '보유종목 = 추적목록' 상태로 시작되게 한다.
    try:
        src = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
        if os.path.exists(src):
            nd = datetime.strptime(today_str, "%Y%m%d").date() + timedelta(days=1)
            while nd.weekday() >= 5:           # 5=토, 6=일 → 다음 평일(거래일)
                nd += timedelta(days=1)
            dst = os.path.join(LOG_DIR, f"{nd.strftime('%Y%m%d')}_Search_History.csv")
            shutil.copy2(src, dst)
            print(f"   📋 [장마감 동기화] 정리본 → 다음거래일 복사: {today_str} → {nd.strftime('%Y%m%d')}", flush=True)
    except Exception as e:
        print(f"   ⚠️ [장마감 동기화] 다음거래일 복사 실패: {e}", flush=True)
    lines = ["🔄 [장마감 자동 동기화] 추적목록 = 키움 보유종목",
             f"📥 추가 {len(added)}개 · 기존 {len(skipped)}개 · 🧹 삭제 {len(removed)}개"]
    if added:
        lines.append("추가: " + ", ".join(f"{n}({c})" for c, n in added[:20]))
    if removed:
        lines.append("삭제: " + ", ".join(f"{n}({c})" for c, n in removed[:20]))
    send_message(owner, "\n".join(lines))
    print(f"   🔄 [장마감 동기화] 추가{len(added)}/기존{len(skipped)}/삭제{len(removed)}", flush=True)


def get_all_watchlists(today_str):
    """오늘 Search_History 전체를 chat_id별로 묶어 반환. {chat_id: [(code, name, score, ts), ...]}"""
    hist_path = os.path.join(LOG_DIR, f"{today_str}_Search_History.csv")
    if not os.path.exists(hist_path):
        return {}
    try:
        df = _read_history_csv(hist_path)
        if 'code' not in df.columns or 'chat_id' not in df.columns:
            return {}
        df['code'] = df['code'].apply(lambda x: str(x).strip().zfill(6) if str(x).strip().isdigit() else str(x).strip())
        df = df.sort_values('timestamp').drop_duplicates(subset=['code', 'chat_id'], keep='last')
        result = {}
        for cid, group in df.groupby(df['chat_id'].fillna('')):
            if not cid:
                continue
            result[cid] = [
                (row['code'], row.get('name', ''), row.get('total_score', ''), row.get('timestamp', ''))
                for _, row in group.iterrows()
            ]
        return result
    except Exception as e:
        print(f"⚠️ 전체 목록 조회 실패: {e}")
        return {}


# ====================================================
# 📨 응답 메시지 포맷
# ====================================================
def format_result(result: dict) -> str:
    score     = result["total_score"]
    score_100 = score * 100
    probs     = result["probs"]

    # 매수 등급
    if score >= 0.8:
        grade = "⭐⭐⭐ 강력매수 (80점+)"
    elif score >= 0.7:
        grade = "⭐⭐ 매수우세 (70점+)"
    elif score >= 0.6:
        grade = "⭐ 관심 (60점+)"
    elif score >= 0.5:
        grade = "👀 주시 (50점+)"
    elif score <= 0:
        grade = "🔴 매도우세"
    else:
        grade = "⚪ 중립"

    lines = [
        f"📊 {result['name']} ({result['code']}) [{result['kind']}]",
        f"💰 현재가: {result['curr']:,}원  ({result['change_pct']*100:+.2f}%)",
        f"🏢 시총: {result['cap']:,}억  |  20일평균거래대금: {result['avg_val']/1e8:.1f}억",
        f"🤖 프로그램 순매수: {result['p_net']:,}주",
        "",
        f"🎯 종합점수: {score_100:.1f}점  →  {grade}",
        f"🚩 매수시그널: {result['s_hits']}개  /  매도시그널: {result['d_hits']}개",
        "",
        "[ 상세 확률 ]",
        f"  target1 : {probs.get('target1',0)*100:.1f}%",
        f"  target5 : {probs.get('target5',0)*100:.1f}%",
        f"  target20: {probs.get('target20',0)*100:.1f}%",
        f"  drop1   : {probs.get('drop1',0)*100:.1f}%",
        f"  drop5   : {probs.get('drop5',0)*100:.1f}%",
        f"  drop20  : {probs.get('drop20',0)*100:.1f}%",
        "",
        f"🕐 {datetime.now().strftime('%H:%M:%S')}",
    ]
    return "\n".join(lines)


# ====================================================
# 🔄 메인 루프
# ====================================================
def run():
    print("=" * 55)
    print("📱 텔레그램 종목 조회 봇 시작")
    print("=" * 55)

    if not auth.get_access_token():
        print("❌ 토큰 발급 실패")
        return

    set_bot_commands()   # 입력란 '/' 드롭다운 메뉴 등록

    models = load_models()
    if not models:
        print("❌ 모델 로드 실패")
        return

    max_lb     = max(m["lookback"] for m in models.values())
    name_cache = build_name_cache()

    print(f"\n✅ 준비 완료. 텔레그램 메시지 대기 중...\n")

    offset   = None
    visitors = {}  # {chat_id: {"name": ..., "username": ..., "last_seen": ..., "count": ...}}
    last_sync_date = None  # 장마감 보유종목 동기화 실행일(YYYYMMDD) — 하루 1회

    while True:
        try:
            # ── 장 마감 후 1회: 소유자 추적목록 ↔ 키움 보유종목 동기화 ──
            #    20:05 로 잡는다. Update_Promising_Stocks(장중 08:00~20:00, 30초마다 Search_History
            #    전체 재작성)와 평가 파이프라인(~16:30)이 모두 멈춘 뒤라야, sync 가 추가·정리한
            #    행(특히 담보대출 보유종목)이 동시 재작성에 덮여 유실되지 않는다.
            #    (16:35 에 돌리면 Update_Promising 의 오래된 스냅샷 재작성과 충돌해 담보 유실)
            _now = datetime.now()
            if (last_sync_date != _now.strftime("%Y%m%d") and _now.weekday() < 5
                    and (_now.hour > 20 or (_now.hour == 20 and _now.minute >= 5))):
                last_sync_date = _now.strftime("%Y%m%d")
                try:
                    sync_owner_holdings(last_sync_date)
                except Exception as e:
                    print(f"   ⚠️ 장마감 동기화 오류: {e}", flush=True)

            updates = get_updates(offset)
            for update in updates:
                offset = update["update_id"] + 1
                msg     = update.get("message", {})
                chat_id = msg.get("chat", {}).get("id")
                text    = msg.get("text", "").strip()

                if not text or not chat_id:
                    continue

                # 발신자 정보 출력 (chat_id 확인용)
                user      = msg.get("from", {})
                username  = user.get("username", "")
                firstname = user.get("first_name", "")
                known     = str(chat_id) in secrets.TELEGRAM_NOTIFY_IDS
                known_str = "✅ 등록됨" if known else "🚫 미등록"
                print(f"📩 [{chat_id}] {firstname}(@{username}) {known_str} | 입력: '{text}'", flush=True)

                # 방문자 기록 (등록 여부 무관하게 모두 기록)
                visitors[chat_id] = {
                    "name":      firstname,
                    "username":  username,
                    "known":     known,
                    "last_seen": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "count":     visitors.get(chat_id, {}).get("count", 0) + 1,
                }

                # 미등록 사용자: /start 에만 본인 ID 를 안내하고, 그 외 메시지는 응답하지 않는다
                if not known:
                    if text.split()[0] == "/start":
                        send_message(chat_id,
                            "❌ 등록되지 않은 사용자입니다.\n"
                            "봇 소유자에게 아래 ID로 등록을 요청하세요.\n"
                            f"ID: {chat_id}")
                    continue

                # /start
                if text == "/start":
                    send_message(chat_id,
                        "안녕하세요! 주식 분석 봇입니다.\n"
                        "종목코드(6자리) 또는 종목명을 입력하면 V3 모델 분석 결과를 알려드립니다.\n"
                        "분석한 종목은 내 추적 목록에 자동 추가되고, 매도 시그널이 나오면 알림을 보내드립니다.\n\n"
                        "📋 /list  내 추적 목록\n"
                        "🗑️ /del 종목1, 종목2  ·  /delall  추적 목록 삭제\n\n"
                        "자세한 사용법은 /help 를 입력하세요."
                    )
                    continue

                # /help — 소유자/친구별 안내. 매도 기준 수치는 sell_strategy_b 상수에서 가져온다.
                if text == "/help":
                    is_owner = str(chat_id) == secrets.TELEGRAM_CHAT_ID
                    thr      = sell_strategy_b.SELL_THRESH * 100
                    confirm  = sell_strategy_b.CONFIRM_DAYS
                    raw_m    = sell_strategy_b.RAW_NEG_HOLD_SEC // 60
                    late_t   = sell_strategy_b.late_raw_neg_start().strftime("%H:%M")   # 수능일 16:00
                    help_text = (
                        "📖 사용법 안내\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "🔍 종목 분석\n"
                        "  종목코드(6자리) 또는 종목명 입력\n"
                        "  예) 005930  /  삼성전자  /  카카오\n"
                        "  → 현재가·시총·종합점수·매수/매도 시그널 표시\n"
                        "  → 분석한 종목은 내 추적 목록에 자동 추가\n"
                        "\n"
                        "📋 /list\n"
                    )
                    if is_owner:
                        help_text += "  전체 사용자의 추적 종목 목록 조회\n\n"
                    else:
                        help_text += "  내 추적 종목 목록 조회 (다른 사용자의 목록은 보이지 않음)\n\n"
                    help_text += (
                        "🏆 /top5  /top10  /top20  (또는 /top 숫자)\n"
                        "  오늘 스캔된 종목 중 기술적 분석(V3) 점수 상위 N개\n"
                        "  (AI 평가가 있으면 기본적 분석(AI) 점수도 함께 표시)\n"
                        "\n"
                        "🗑️ /del <종목>\n"
                        "  내 추적 목록에서 종목 삭제 (',' 로 여러 종목)\n"
                        "  예) /del 005930  /  /del 삼성전자, 카카오\n"
                        "  ※ 종목명은 정확히 입력해야 합니다\n"
                        "\n"
                        "🗑️ /delall\n"
                        "  내 추적 목록 전체 삭제\n"
                    )
                    if is_owner:
                        help_text += "  ※ 소유자는 '/delall 확인' 으로 실행 (자동매매 기준 목록)\n"
                    help_text += "\n"
                    # 보유/매매·방문자 관련 명령은 소유자에게만 안내
                    if is_owner:
                        help_text += (
                            "📊 /현황 (또는 /pf)\n"
                            "  보유종목 수량·평단·손익·비중 + 점수(V3 현재·평활·AI)·매도경고·매수예정\n"
                            "\n"
                            "🏧 /출금계산 500만 (또는 /wd 500만) · /출금계산 500만 150\n"
                            "  신용 보유 중 N원 출금하려면 현금·신용 물량을 각각 얼마나 팔지 계산(주문 안 냄)\n"
                            "  목표 담보비율 기본 145%(유지 140%+여유 5%p) · 금액만 빼면 지금 상태만 표시\n"
                            "\n"
                            "📥 /보유종목 (또는 /holdings)\n"
                            "  키움 계좌 보유종목을 내 추적 목록에 추가 (중복 제외)\n"
                            "\n"
                            "🧹 /종목정리 (또는 /cleanup)\n"
                            "  내 추적 목록에서 키움 미보유 종목 삭제\n"
                            "\n"
                            "📉 /평활 (또는 /smooth)\n"
                            "  내 관심종목의 평활점수(3일 이동평균) 조회\n"
                            "\n"
                            "👥 /users\n"
                            "  봇 방문자 목록 조회 (소유자 전용)\n"
                            "\n"
                            "⚙️ /스위치 (또는 /switch) — 매매 스위치 현황\n"
                            "  ⏸️ /매수정지 · /매수재개 (또는 /buy off|on)\n"
                            "     장중 출금 등 일시 매수정지(미체결 매수 취소) ↔ 재개(총자산으로 매수한도 재산정·재배분)\n"
                            "  💳 /신용매도 → /신용매도 확인 · /신용매도 취소\n"
                            "     신용 물량만 현재가 이상 매수호가로 일괄매도(자동매수 정지)\n"
                            "  💳 /신용 켜기|끄기 (또는 /credit on|off)\n"
                            "     신용가능 종목 신용매수·비중 2배 ↔ 전 종목 현금·당초 비중\n"
                            "  🛡️ /담보비율 150 · /담보비율 끄기 (또는 /ratio 150|off)\n"
                            "     신용매수 후 담보비율이 이 값 아래로 내려가지 않게 신용매수 한도 제한\n"
                            "  🌙 /nxt 켜기|끄기 (또는 /nxt on|off)\n"
                            "     장후 15:35~19:55 NXT 시장 평균이 마이너스일 때 그보다 3%p 이상 빠진 종목 신용 2배까지 매수\n"
                            "  🛑 /손절 켜기|끄기 (또는 /stoploss on|off)\n"
                            "     평단 -19% 가격 손절 켜기 ↔ 일시 중지(점수 청산은 항상 유지)\n"
                            "  ※ 재시작 없이 바로 반영\n"
                            "\n"
                        )
                    help_text += "💡 입력란의 '/' 버튼을 누르면 명령어 메뉴가 표시됩니다.\n\n"
                    if is_owner:
                        stop_p  = sell_strategy_b.STOP_PCT * 100
                        keep_p  = sell_strategy_b.STOP_SCORE_KEEP * 100
                        close_t = sell_strategy_b.close_auction_start().strftime("%H:%M")   # 수능일 16:20
                        help_text += (
                            "🚨 매도 기준 (B전략 · 보유종목 자동 전량청산)\n"
                            f"  · 3일 평활점수 < {thr:.0f}점 이 {confirm}거래일 연속 → 전량청산\n"
                            f"    (당일 점수 {thr:.0f}점 이상 회복 시·매수 당일은 보류)\n"
                            f"  · 점수 0 미만이 {raw_m}분 연속 → 전량청산\n"
                            f"    ({late_t} 이후 즉시, {close_t} 동시호가는 시장가)\n"
                            + (f"  · 평단 대비 {stop_p:.0f}% 이하 → 즉시 손절 (점수 {keep_p:.0f}점 이상이면 면제)\n"
                               if sell_strategy_b.stop_enabled() else
                               f"  · 평단 대비 {stop_p:.0f}% 손절 — ⏸️ 현재 일시 중지 (/손절 켜기)\n") +
                            "  ※ 하루 급락만으로는 매도하지 않음 (휩쏘 방지)"
                        )
                    else:
                        help_text += (
                            "🔔 받는 알림\n"
                            "  · 🚀 매수추천 / 🚪 제외: 스캔 점수 60점+ 진입·비중변경·이탈 종목\n"
                            "  · 🤖 AI평가: 60점+ 종목 기본적 분석(AI) 요약\n"
                            "  · 🚨 매도 시그널 (내 추적 종목)\n"
                            f"    - 3일 평활점수 < {thr:.0f}점 이 {confirm}거래일 연속\n"
                            f"      (당일 점수 {thr:.0f}점 이상 회복 시 보류)\n"
                            f"    - 점수 0 미만이 {raw_m}분 연속 ({late_t} 이후 즉시)\n"
                            "  · ⚠️ 평활 하락 / ✅ 평활 회복 (내 추적 종목)\n"
                            "  ※ 하루 급락만으로는 매도 시그널을 보내지 않음 (휩쏘 방지)"
                        )
                    send_message(chat_id, help_text)
                    continue

                # /보유종목 (=/holdings) — 키움 보유종목을 내 추적목록(Search_History)에 추가 (중복 건너뜀)
                if text in ("/보유종목", "/holdings"):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    holdings = kiwoom_trading.fetch_all_holdings()
                    if not holdings:
                        send_message(chat_id, "📭 키움 계좌에 보유종목이 없거나 조회에 실패했습니다.")
                        continue
                    added, skipped = add_holdings_to_history(holdings, chat_id, today_str_now)
                    lines = [f"📥 키움 보유종목 {len(holdings)}개 → 추가 {len(added)}개 / 기존 {len(skipped)}개"]
                    if added:
                        lines.append("\n[추가됨]")
                        lines += [f"• {n} ({c})" for c, n in added]
                    send_message(chat_id, "\n".join(lines))
                    print(f"   📥 [{chat_id}] 보유종목 추가 {len(added)}개 / 스킵 {len(skipped)}개", flush=True)
                    continue

                # /현황 (=/pf /portfolio) — 소유자 전용: 보유종목 현황 + 점수(V3·평활·AI) (2026-11-24)
                if text.strip().lower() in ("/현황", "/pf", "/portfolio"):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    try:
                        rep = _portfolio_report()
                        if rep is None:
                            send_message(chat_id, "❌ 키움 잔고 조회에 실패했습니다. 잠시 후 다시 시도해 주세요.")
                        else:
                            send_long(chat_id, rep)
                    except Exception as e:
                        send_message(chat_id, f"❌ 현황 조회 오류: {e}")
                    print(f"   📊 [{chat_id}] 보유 현황 조회", flush=True)
                    continue

                # /출금계산 (=/출금 /wd) — 소유자 전용: N원 출금하려면 현금·신용 물량을 각각 얼마나 팔지 계산만(주문 없음, 2026-11-27)
                _wd_parts = text.split()
                if _wd_parts and _wd_parts[0].lower() in ("/출금계산", "/출금", "/wd", "/withdraw"):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    try:
                        send_long(chat_id, _withdraw_command(_wd_parts[1:]))
                    except Exception as e:
                        send_message(chat_id, f"❌ 출금 계산 오류: {e}")
                    print(f"   🏧 [{chat_id}] 출금 계산 {' '.join(_wd_parts[1:])}", flush=True)
                    continue

                # /종목정리 (=/cleanup) — 내 추적목록 중 키움 미보유 종목 삭제
                if text in ("/종목정리", "/cleanup"):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    holdings = kiwoom_trading.fetch_all_holdings()
                    if holdings is None:
                        # 조회 실패 → 전체 삭제 방지를 위해 중단
                        send_message(chat_id, "❌ 키움 보유종목 조회에 실패했습니다. 정리를 중단합니다.")
                        continue
                    holding_codes = [h['code'] for h in holdings]
                    removed = cleanup_history_by_holdings(chat_id, today_str_now, holding_codes)
                    if removed is None:
                        send_message(chat_id, "❌ 종목정리 중 오류가 발생했습니다.")
                    elif not removed:
                        send_message(chat_id, "✅ 정리할 종목이 없습니다. (추적목록이 모두 보유종목입니다)")
                    else:
                        lines = [f"🧹 키움 미보유 {len(removed)}개 종목을 추적목록에서 삭제했습니다.\n"]
                        lines += [f"• {n} ({c})" for c, n in removed]
                        send_message(chat_id, "\n".join(lines))
                    print(f"   🧹 [{chat_id}] 종목정리 삭제 {0 if not removed else len(removed)}개", flush=True)
                    continue

                # /평활 (=/smooth /sm) — 소유자 전용: 내 관심종목(추적목록)의 평활점수 출력
                if text in ("/평활", "/smooth", "/sm"):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    watch = get_my_watchlist(chat_id, today_str_now)   # [(code,name,score,ts)]
                    if not watch:
                        send_message(chat_id, "📭 관심종목(추적목록)이 없습니다.")
                        continue
                    sm  = get_smoothed_scores()
                    thr = int(SMOOTH_THRESH * 100)
                    rows = [(c, n, sm.get(c)) for c, n, _s, _t in watch]
                    # 평활 낮은 순(위험 우선), 이력 없는 종목은 뒤로
                    rows.sort(key=lambda r: (
                        r[2] is None or r[2].get("smoothed") is None,
                        r[2]["smoothed"] if (r[2] and r[2].get("smoothed") is not None) else 9,
                    ))
                    lines = [f"📉 관심종목 평활점수  (매도임계 {thr}점)\n"]
                    for c, n, info in rows:
                        if not info or info.get("smoothed") is None:
                            lines.append(f"• {n} ({c})  평활 이력없음")
                            continue
                        smv = info["smoothed"]
                        rawv = info.get("raw")
                        raw_str = f"{rawv * 100:.0f}" if rawv is not None else "-"
                        below  = smv < SMOOTH_THRESH
                        streak = (info.get("below_days", 0) + 1) if below else 0
                        if below and streak >= SMOOTH_CONFIRM:
                            tag = f"🚨 매도구간({streak}일 연속)"
                        elif below:
                            tag = f"⚠️ 평활<{thr} ({streak}일)"
                        else:
                            tag = "✅"
                        lines.append(f"• {n} ({c})  현재 {raw_str} / 평활 {smv * 100:.1f}  {tag}")
                    lines.append(f"\n※ 평활점수 < {thr}점 이 {SMOOTH_CONFIRM}거래일 연속이면 B전략 전량청산")
                    send_message(chat_id, "\n".join(lines))
                    print(f"   📉 [{chat_id}] 평활점수 조회 {len(rows)}종목", flush=True)
                    continue

                # /스위치 (=/switch) · /신용 (=/credit) · /손절 (=/stoploss) — 소유자 전용 매매 운영 스위치(2026-11-09)
                _sw_parts = text.split()
                # (2026-11-23) 신용매도 — 소유자 전용(슬래시 없이 '신용매도'도 허용)
                if _sw_parts and (_sw_parts[0].lower() in ("/신용매도", "/creditsell")
                                  or (_sw_parts[0] == "신용매도" and str(chat_id) == secrets.TELEGRAM_CHAT_ID)):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    try:
                        send_message(chat_id, _credit_sell_command(_sw_parts[1:], chat_id, msg.get("date")))
                    except Exception as e:
                        send_message(chat_id, f"❌ 신용매도 처리 오류: {e}")
                    continue
                if _sw_parts and _sw_parts[0].lower() in ("/담보비율", "/ratio"):     # (2026-11-27) 신용매수 한계 담보비율
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    try:
                        send_message(chat_id, _ratio_command(_sw_parts[1:], chat_id))
                    except Exception as e:
                        send_message(chat_id, f"❌ 담보비율 설정 오류: {e}")
                    continue
                if _sw_parts and _sw_parts[0].lower() in ("/스위치", "/switch", "/신용", "/credit", "/nxt", "/넥스트",
                                                          "/손절", "/stoploss", "/매수", "/buy", "/매수정지", "/매수재개"):
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    try:
                        send_message(chat_id, _switch_command(_sw_parts[0].lower(), _sw_parts[1:], chat_id))
                    except Exception as e:
                        send_message(chat_id, f"❌ 스위치 처리 오류: {e}")
                    continue

                # 그 외 슬래시 커맨드
                if text.startswith("/") and text.split()[0] not in ("/users", "/del", "/delall", "/list", "/top5", "/top10", "/top20", "/top"):
                    send_message(chat_id, "알 수 없는 명령어입니다. /help 를 입력하면 사용법을 확인할 수 있습니다.")
                    continue

                # /top5 /top10 /top20 /top N — 점수 상위 N종목
                _top_n = 0
                _cmd = text.split()[0].lower()
                if _cmd in ("/top5", "/top10", "/top20"):
                    _top_n = int(_cmd[4:])
                elif _cmd == "/top" and len(text.split()) > 1:
                    try:
                        _top_n = int(text.split()[1])
                    except ValueError:
                        pass

                if _top_n > 0:
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    stock_path = os.path.join(LOG_DIR, f"{today_str_now}_Stock_V3.csv")
                    if not os.path.exists(stock_path):
                        send_message(chat_id, "📭 오늘 집계된 종목이 없습니다.")
                    else:
                        try:
                            df_v = pd.read_csv(stock_path, encoding="utf-8-sig", dtype=str)
                            df_v["score_total"] = pd.to_numeric(df_v["score_total"], errors="coerce").fillna(0)
                            df_v = df_v.sort_values("score_total", ascending=False).head(_top_n)
                            # AI 평가 로드 — 평가된 종목엔 기본적 분석(AI) 점수·판단 병기(2026-08-25).
                            #   누적풀(results_all) + 신규 큐(results), 같은 코드는 큐 우선(auto_buy plan 과 동일)
                            ai_map = {}
                            for _fn in (f"{today_str_now}_claude_results_all.json",
                                        f"{today_str_now}_claude_results.json"):
                                _ai_path = os.path.join(LOG_DIR, _fn)
                                if not os.path.exists(_ai_path):
                                    continue
                                try:
                                    with open(_ai_path, encoding="utf-8-sig") as _f:
                                        _ai = json.loads(_f.read())
                                    _ai = _ai.get("results", []) if isinstance(_ai, dict) else _ai
                                    for _r in _ai:
                                        if not isinstance(_r, dict):
                                            continue
                                        _c = str(_r.get("code", "")).split(".")[0].strip().zfill(6)
                                        if _c and _r.get("claude_score") not in (None, ""):
                                            ai_map[_c] = _r
                                except Exception:
                                    pass
                            if df_v.empty:
                                send_message(chat_id, "📭 오늘 집계된 종목이 없습니다.")
                            else:
                                lines = [f"🏆 점수 상위 {_top_n}종목 ({today_str_now})\n"]
                                for rank, (_, row) in enumerate(df_v.iterrows(), 1):
                                    score = float(row["score_total"]) * 100
                                    price = row.get("close_price", "-")
                                    time_str = row.get("time", "")
                                    _code6 = str(row["code"]).split(".")[0].strip().zfill(6)
                                    ai_str = ""
                                    if _code6 in ai_map:
                                        _r = ai_map[_code6]
                                        _rec = str(_r.get("recommendation", "")).upper()
                                        _op = ("✅강력매수" if _rec == "BUY" and _r.get("grade") == "강력매수"
                                               else {"BUY": "✅매수", "HOLD": "⚪관망", "AVOID": "🔴회피"}.get(
                                                   _rec, _r.get("grade") or _rec))
                                        try:
                                            _sc = f"{float(_r.get('claude_score')):.0f}/100"
                                        except (TypeError, ValueError):
                                            _sc = str(_r.get("claude_score"))
                                        ai_str = f"\n    기본적 분석(AI): {_sc} · {_op}"
                                    lines.append(
                                        f"{rank:2d}. {row.get('name','')} ({row['code']})\n"
                                        f"    기술적 분석(V3): {score:.1f}  현재가: {price}원  {time_str}{ai_str}"
                                    )
                                send_message(chat_id, "\n".join(lines))
                        except Exception as e:
                            send_message(chat_id, f"❌ top 조회 중 오류: {e}")
                    continue

                # /list — 추적 종목 목록
                if text == "/list":
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    is_owner = str(chat_id) == secrets.TELEGRAM_CHAT_ID

                    def _format_stock_line(code, name, score, ts):
                        try:
                            score_str = f"{float(score)*100:.1f}점" if score else "-"
                        except (ValueError, TypeError):
                            score_str = "-"
                        time_str = ts[11:16] if len(str(ts)) >= 16 else str(ts)
                        return f"• {name} ({code})  {score_str}  [{time_str}]"

                    if is_owner:
                        all_lists = get_all_watchlists(today_str_now)
                        if not all_lists:
                            send_message(chat_id, "📋 오늘 추적 중인 종목이 없습니다.")
                        else:
                            lines = []
                            for cid, stocks in all_lists.items():
                                info = visitors.get(int(cid) if str(cid).isdigit() else cid, {})
                                user_label = info.get('name', '') or info.get('username', '') or cid
                                lines.append(f"👤 {user_label} ({len(stocks)}개)")
                                for item in stocks:
                                    lines.append(_format_stock_line(*item))
                                lines.append("")
                            send_message(chat_id, "\n".join(lines).strip())
                    else:
                        watchlist = get_my_watchlist(chat_id, today_str_now)
                        if not watchlist:
                            send_message(chat_id, "📋 오늘 추적 중인 종목이 없습니다.\n종목을 검색하면 자동으로 추적 목록에 추가됩니다.")
                        else:
                            lines = [f"📋 내 추적 종목 ({len(watchlist)}개)\n"]
                            for item in watchlist:
                                lines.append(_format_stock_line(*item))
                            send_message(chat_id, "\n".join(lines))
                    continue

                # /delall — 내 추적 목록 전체 삭제
                #   소유자 목록은 자동매수 대상이자 보유종목 B전략 매도 감시 기준이라 확인 문구를 요구한다.
                if text.split()[0].lower() == "/delall":
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    if str(chat_id) == secrets.TELEGRAM_CHAT_ID and text.split()[1:] != ["확인"]:
                        n_mine = len(get_my_watchlist(chat_id, today_str_now))
                        send_message(chat_id,
                            f"⚠️ 내 추적 목록 {n_mine}개를 모두 삭제합니다.\n"
                            "소유자 목록은 자동매수 대상이자 보유종목 매도(B전략·가격 손절) 감시 기준입니다. "
                            "삭제하면 20:05 장마감 동기화(또는 /holdings) 전까지 보유종목 매도 감시가 멈추고, "
                            "60점+ 종목은 데몬이 10분 내 다시 자동 등록합니다.\n\n"
                            "진행하려면  /delall 확인  을 입력하세요.")
                        continue
                    removed = delete_all_from_history(chat_id, today_str_now)
                    if removed is None:
                        send_message(chat_id, "❌ 삭제 중 오류가 발생했습니다.")
                    elif not removed:
                        send_message(chat_id, "📋 삭제할 추적 종목이 없습니다.")
                    else:
                        send_message(chat_id, f"🗑️ 추적 목록 {len(removed)}개 종목을 모두 삭제했습니다.")
                        print(f"   🗑️ [{chat_id}] 전체 삭제 {len(removed)}개", flush=True)
                    continue

                # /del — 검색 기록에서 삭제 (완전 일치만 허용, ',' 로 여러 종목)
                if text.split()[0].lower() == "/del":
                    usage = ("사용법: /del <종목코드 또는 종목명>\n"
                             "예) /del 005930  /  /del 삼성전자\n"
                             "여러 종목: /del 삼성전자, 카카오, 005930")
                    parts = text.split(maxsplit=1)
                    if len(parts) < 2:
                        send_message(chat_id, usage)
                        continue
                    targets, not_found = [], []   # targets: [(입력값, code)]
                    for q in parts[1].split(","):
                        q = q.strip()
                        if not q:
                            continue
                        if q.isdigit() and len(q) == 6:
                            del_code = q
                        elif q.lower() in name_cache:
                            del_code, _ = name_cache[q.lower()]
                        else:
                            not_found.append(q)
                            continue
                        if del_code not in [c for _, c in targets]:
                            targets.append((q, del_code))
                    if not targets and not not_found:
                        send_message(chat_id, usage)
                        continue
                    today_str_now = datetime.now().strftime("%Y%m%d")
                    res = (delete_codes_from_history([c for _, c in targets], chat_id, today_str_now)
                           if targets else ([], []))
                    if res is None:
                        send_message(chat_id, "❌ 삭제 중 오류가 발생했습니다.")
                        continue
                    removed, missing = res
                    query_of = {c: q for q, c in targets}
                    lines = []
                    if removed:
                        lines.append(f"🗑️ {len(removed)}개 종목을 추적 목록에서 삭제했습니다.")
                        lines += [f"• {n or c} ({c})" for c, n in removed]
                        print(f"   🗑️ [{chat_id}] 삭제 {len(removed)}개: "
                              + ", ".join(f"{n}({c})" for c, n in removed), flush=True)
                    if missing:
                        lines.append("⚠️ 내 추적 목록에 없음: " + ", ".join(
                            c if query_of[c] == c else f"{query_of[c]}({c})" for c in missing))
                    if not_found:
                        lines.append("❌ 찾을 수 없음: " + ", ".join(not_found))
                    send_message(chat_id, "\n".join(lines))
                    continue

                # /users — 방문자 목록 (소유자 전용: 모든 방문자의 chat_id 가 노출됨)
                if text == "/users":
                    if str(chat_id) != secrets.TELEGRAM_CHAT_ID:
                        send_message(chat_id, "🔒 이 명령은 봇 소유자만 사용할 수 있습니다.")
                        continue
                    if not visitors:
                        send_message(chat_id, "아직 방문자가 없습니다.")
                    else:
                        lines = ["👥 방문자 목록\n"]
                        for vid, info in visitors.items():
                            status = "✅ 등록" if info["known"] else "🚫 미등록"
                            lines.append(
                                f"{status} {info['name']}(@{info['username']})\n"
                                f"  ID: {vid}\n"
                                f"  마지막: {info['last_seen']}  ({info['count']}회)"
                            )
                        send_message(chat_id, "\n\n".join(lines))
                    continue
                send_message(chat_id, f"⏳ [{text}] 분석 중...")

                code, is_etf_hint = find_by_query(text, name_cache)

                if not code:
                    send_message(chat_id, f"❌ '{text}' 종목을 찾을 수 없습니다.\n종목코드 6자리 또는 정확한 종목명을 입력해주세요.")
                    continue

                result, err = analyze(code, models, max_lb)

                if err:
                    send_message(chat_id, f"❌ {err}")
                else:
                    send_message(chat_id, format_result(result))
                    _save_search_log(
                        result['code'], result['name'], result['curr'], result['cap'],
                        result['change_pct'], result['total_score'],
                        result['s_hits'], result['d_hits'],
                        result['kind'] in ('ETF', 'ETN'), result['probs'],
                        chat_id,
                    )
                    print(f"   ✅ [{code}] {result['name']} 전송 완료", flush=True)

        except KeyboardInterrupt:
            print("\n🛑 종료")
            break
        except Exception as e:
            print(f"⚠️ 루프 오류: {e}")
            time.sleep(5)


if __name__ == "__main__":
    run()