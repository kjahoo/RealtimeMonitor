"""
withdraw_calc.py — (2026-11-27) 신용 보유 중 N원 출금을 만들려면 현금·신용 물량을 각각 얼마나 팔아야 하는지 계산(주문 없음).

[계좌 실측으로 확인한 산식 — 2026-11-27]
  담보비율(kt00001 crd_grnt_rt) = (예수금 entr + 전 보유주식 평가액 합계) ÷ 신용융자 총액(kt00018 tot_crd_loan_amt)
    실측: (5,458 + 155,100,045) ÷ 108,503,180 = 142.95% = crd_grnt_rt 142.95
  신용융자 = 신용 트랜치(crd_tp 01·03) 매입금액 합계와 일치(보증금을 대용으로 충당해 매입금액 전액이 융자).
    → 트랜치별 융자금 = 매입금액 × (tot_crd_loan_amt ÷ 신용 매입금액 합계)  (보증금 일부를 현금으로 냈으면 비율 < 1)

[매도 효과 모델] (s = 매도 평가액, c = 매도비용률, l = 매도분 융자금, i = 매도분 이자)
  현금 물량 매도 : 현금 +s(1−c)                 · 담보총액 −s·c                 · 융자 0
  신용 물량 매도 : 현금 +s(1−c) − l − i (상환) · 담보총액 −s·c − l − i         · 융자 −l
  출금 N 이 가능하려면 (결제일 D+2 기준)
    ① 출금가능 현금 ≥ N
    ② (담보총액 − N) ≥ 유지비율 k × 융자   ⇔  출금여유 H = 담보총액 − k·융자 ≥ N
  결제일 예측(11-27 검토 반영): 예수금 = min(entr, d2_entra)(미결제 매수대금 차감, 음수 허용),
    남는 주식 평가 = 종목별 min(전일종가, 현재가) — 키움 장중 담보비율은 전일종가 기준이라 하락일엔 과대평가되므로.
    출금가능 현금 = min(pymn, d2_pymn, d2_entra) − 미수·미납이자.
  각 풀(현금·신용)을 '보유 종목 전부 같은 비율로' 판다고 보고(비례 매도) 두 조건을 만족하는
  최소 매도금액을 2변수 선형계획으로 구한 뒤, 종목별 주수(올림)로 바꿔 다시 검산한다.

※ 추정치다. 실제 출금 가능액은 키움이 계산한 kt00001 pymn_alow_amt / d2_pymn_alow_amt 로 확인할 것.
"""
import math
import time
import datetime

from kis_api import kiwoom_trading as kt

KEEP_RATIO_DEFAULT = 1.45     # 목표 담보비율 = 유지비율 140% + 여유 5%p (주가 소폭 하락에도 바로 140% 깨지지 않게)
BROKER_MIN_RATIO   = 1.40     # 키움 담보유지비율(가정) — 이보다 낮은 목표는 받지 않음
SELL_COST          = 0.0025   # 매도비용(증권거래세 0.20% + 수수료·여유)
CREDIT_INT_RATE    = 0.095    # 신용이자 연율(보수적 가정) — 상환 시 매도대금에서 차감
CREDIT_TPS         = ("01", "03")
CASH_TP            = "00"


# ──────────────────────────── 금액 파싱 ────────────────────────────
def parse_amount(s):
    """한국식 금액 → 원(int). 실패 None. 억·만 단위로 묶어 읽는다(천·백·십은 그 묶음 안):
         '500만' '2천5백만'(2,500만) '1.5억' '1억5천'(1억5천만) '3억 2000'(3억2000만) '3억2000만' '5,000,000' '300만원'
       억 뒤에 단위 없이 남은 수(또는 천·백)는 만원 묶음으로 본다('1억5000' = 1억5000만, 1만 이상이면 원).
       만 뒤에 남은 수는 원('500만 3000' = 500만3천원). 단위가 하나도 없고 1만 미만이면 만원('500' = 500만, '2천' = 2천만)."""
    t = str(s or "").replace(",", "").replace(" ", "").replace("원", "").strip()
    if not t:
        return None
    small_u = {"천": 1_000, "백": 100, "십": 10}
    big_u = {"억": 100_000_000, "만": 10_000}
    total, small, num, last_big = 0.0, 0.0, "", None
    i = 0

    def _num():
        try:
            return float(num) if num else None
        except ValueError:
            raise ValueError
    try:
        while i < len(t):
            ch = t[i]
            if ch.isdigit() or ch == ".":
                num += ch
            elif ch in small_u:
                v = _num()
                small += (1.0 if v is None else v) * small_u[ch]
                num = ""
            elif ch in big_u:
                v = _num()
                grp = small + (v or 0.0)
                if grp == 0:
                    grp = 1.0
                total += grp * big_u[ch]
                small, num, last_big = 0.0, "", ch
            else:
                return None
            i += 1
        v = _num()
    except ValueError:
        return None
    rest = small + (v or 0.0)
    if rest:
        if last_big == "만":
            total += rest
        elif rest >= 10_000:            # 단위 없는 큰 수('5000000') 또는 억 뒤 1만 이상 → 원
            total += rest
        else:                           # 억 뒤·단위 없음의 1만 미만 → 만원 묶음
            total += rest * 10_000
    n = int(round(total))
    return n if n > 0 else None


def fmt_krw(n):
    """150000000 → '1억 5,000만원' · 5000000 → '500만원' · 12345 → '12,345원'."""
    n = int(n)
    eok, rem = divmod(n, 100_000_000)
    man, won = divmod(rem, 10_000)
    parts = []
    if eok:
        parts.append(f"{eok:,}억")
    if man:
        parts.append(f"{man:,}만")
    if won or not parts:
        parts.append(f"{won:,}")
    return " ".join(parts) + "원"


def parse_ratio(s):
    """'150' '150%' '1.5' → 1.50. 실패 None."""
    try:
        v = float(str(s).replace("%", "").strip())
    except (ValueError, TypeError):
        return None
    if v > 10:
        v /= 100.0
    return v if 1.0 < v < 5.0 else None


# ──────────────────────────── 조회 ────────────────────────────
def _days_between(d1, d2):
    try:
        a = datetime.datetime.strptime(str(d1), "%Y%m%d").date()
        return max(0, (d2 - a).days)
    except Exception:
        return 0


def settle_date(today=None, n=2):
    """오늘 매도의 결제일(거래일 D+n)."""
    d = today or datetime.date.today()
    k = 0
    while k < n:
        d += datetime.timedelta(days=1)
        try:
            ok = kt.is_trading_day(datetime.datetime.combine(d, datetime.time(10, 0)))
        except Exception:
            ok = d.weekday() < 5
        if ok:
            k += 1
    return d


def fetch_snapshot():
    """계좌 스냅샷 dict. 실패 시 (None, 사유)."""
    dep = kt._post("kt00001", "/api/dostk/acnt", {"qry_tp": "3"})
    if not dep or dep.get("return_code") != 0:
        return None, "예수금 조회 실패"
    time.sleep(0.35)
    top = kt._post("kt00018", "/api/dostk/acnt", {"qry_tp": "2", "dmst_stex_tp": "KRX"})
    if not top or top.get("return_code") != 0:
        return None, "잔고 합계 조회 실패"
    time.sleep(0.35)
    items = None
    for i in range(3):
        items = _fetch_items()
        if items is not None:
            break
        time.sleep(1.5 * (i + 1))
    if items is None:
        return None, "잔고 조회 실패"
    try:
        ratio = float(str(dep.get("crd_grnt_rt") or "0").strip() or 0) / 100.0
    except ValueError:
        ratio = 0.0
    P = kt._pint
    snap = {
        "entr": P(dep.get("entr")),
        "d2_entra": P(dep.get("d2_entra")),
        "pymn": P(dep.get("pymn_alow_amt")),
        "d2_pymn": P(dep.get("d2_pymn_alow_amt")),
        "ratio_broker": ratio,
        "loan_sum": P(dep.get("loan_sum")),                  # 결제 완료된 신용융자
        "other_loan": (P(dep.get("dpst_grntl_remn")) + P(dep.get("sell_grntl_remn"))
                       + P(dep.get("etc_loan_tot")) + P(dep.get("nrpy_loan"))),
        "unpaid": P(dep.get("ch_uncla_tot")) + P(dep.get("int_npay_amt_tot")) + P(dep.get("crd_int_npay")),
        "crd_loan": P(top.get("tot_crd_loan_amt")),          # 미결제 신용매수분 포함 신용융자 총액
        "tot_evlt": P(top.get("tot_evlt_amt")),
        "stock_loan": P(top.get("tot_loan_amt")),            # 주식담보대출 등
        "tranches": [],
    }
    A = lambda v: abs(P(v))
    for it in items:
        raw = str(it.get("stk_cd", ""))
        code = raw[1:] if (len(raw) == 7 and raw[0].isalpha()) else raw
        qty = P(it.get("rmnd_qty"))
        if not code or qty <= 0:
            continue
        cur = A(it.get("cur_prc"))
        snap["tranches"].append({
            "code": code, "name": str(it.get("stk_nm", "")).strip().lstrip("#*").strip() or code,
            "tp": str(it.get("crd_tp") or "00").strip() or "00",
            "qty": qty, "sellable": P(it.get("trde_able_qty")),
            "cur": cur, "prev": A(it.get("pred_close_pric")) or cur,
            "pur": P(it.get("pur_amt")), "loan_dt": str(it.get("crd_loan_dt") or "").strip(),
        })
    # 담보 평가 기준가: 키움 담보비율과 맞는 쪽(장중엔 전일종가, 장후엔 오늘 종가=현재가로 실측 일치)
    L = snap["crd_loan"]
    if L > 0 and snap["ratio_broker"] > 0:
        rp = (snap["entr"] + sum(t["qty"] * t["prev"] for t in snap["tranches"])) / L
        rc = (snap["entr"] + sum(t["qty"] * t["cur"] for t in snap["tranches"])) / L
        snap["basis"] = "prev" if abs(rp - snap["ratio_broker"]) < abs(rc - snap["ratio_broker"]) else "cur"
    else:
        snap["basis"] = "cur"
    return snap, ""


def _fetch_items():
    """kt00018 개별(qry_tp=2) 전 페이지 원본 행. 한 페이지라도 실패하면 None."""
    import requests
    out, cont, nk, retried, n429 = [], "N", "", False, 0
    while True:
        h = kt._headers("kt00018")
        h["cont-yn"], h["next-key"] = cont, nk
        try:
            res = requests.post(kt.KIWOOM_URL_BASE + "/api/dostk/acnt", headers=h,
                                json={"qry_tp": "2", "dmst_stex_tp": "KRX"}, timeout=5)
        except Exception:
            return None
        if res.status_code == 429 and n429 < 4:
            n429 += 1
            time.sleep(0.6)
            continue
        if res.status_code != 200:
            return None
        d = res.json()
        if d.get("return_code", 0) != 0:
            if d.get("return_code") == 3 and not retried:
                retried = True
                kt.kiwoom_auth.refresh_after_auth_fail()
                continue
            return None
        out += d.get("acnt_evlt_remn_indv_tot", []) or []
        if res.headers.get("cont-yn") == "Y" and res.headers.get("next-key"):
            cont, nk = "Y", res.headers.get("next-key")
            time.sleep(0.3)
            continue
        return out


# ──────────────────────────── 계산 ────────────────────────────
def _bp(t, basis):
    """담보 평가 단가. prev=전일종가(키움 장중 담보비율 재현용) · cur=현재가 ·
       min=둘 중 낮은 값(결제일 D+2 예측용 — 오늘 하락분은 반영, 상승분은 아직 안 믿음, 11-27 검토 반영)."""
    p, c = (t.get("prev") or t["cur"]), t["cur"]
    if basis == "prev":
        return p
    if basis == "min":
        return min(p, c) if c > 0 else p
    return c


def _tranche_effects(t, frac_qty, loan_scale, sdate, cost, basis="cur"):
    """트랜치 t 에서 frac_qty 주를 현재가에 매도 시 (매도액, 현금Δ, 담보Δ, 융자Δ).
       담보Δ = 현금Δ − 빠지는 주식의 담보평가액(basis 가격 × 주수)."""
    if frac_qty <= 0 or t["qty"] <= 0:
        return 0.0, 0.0, 0.0, 0.0
    s = frac_qty * t["cur"]
    out_val = frac_qty * _bp(t, basis)
    if t["tp"] in CREDIT_TPS:
        l = t["pur"] * loan_scale * frac_qty / t["qty"]
        i = l * CREDIT_INT_RATE * _days_between(t["loan_dt"], sdate) / 365.0
        dc = s * (1 - cost) - l - i
        return s, dc, dc - out_val, -l
    dc = s * (1 - cost)
    return s, dc, dc - out_val, 0.0


def _lp_min(Vc, ac, hc, Vk, ak, hk, needC, needH):
    """min x·Vc + y·Vk  s.t. x·ac + y·ak ≥ needC, x·hc + y·hk ≥ needH, 0≤x,y≤1. 해 없으면 None."""
    eps = 1e-9
    cands = set()
    lines = [(ac, ak, needC), (hc, hk, needH), (1, 0, 0), (1, 0, 1), (0, 1, 0), (0, 1, 1)]
    for a in range(len(lines)):
        for b in range(a + 1, len(lines)):
            a1, b1, c1 = lines[a]
            a2, b2, c2 = lines[b]
            det = a1 * b2 - a2 * b1
            if abs(det) < 1e-15:
                continue
            x = (c1 * b2 - c2 * b1) / det
            y = (a1 * c2 - a2 * c1) / det
            cands.add((x, y))                  # (11-27 검토) 반올림하면 아주 작은 부족분의 최적점이 탈락 → 원값 그대로
    best = None
    for x, y in cands:
        if x < -eps or y < -eps or x > 1 + eps or y > 1 + eps:
            continue
        x, y = min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)
        if (x * ac + y * ak < needC - max(1.0, 1e-9 * abs(needC))
                or x * hc + y * hk < needH - max(1.0, 1e-9 * abs(needH))):
            continue
        cost = x * Vc + y * Vk
        if best is None or cost < best[0] - eps:
            best = (cost, x, y)
    return best


def plan(snap, N, keep=KEEP_RATIO_DEFAULT, cost=SELL_COST, today=None):
    """N원 출금용 매도 계획. dict 반환(ok False 면 reason)."""
    sdate = settle_date(today)
    tr = snap["tranches"]
    cr = [t for t in tr if t["tp"] in CREDIT_TPS]
    cs = [t for t in tr if t["tp"] == CASH_TP]
    other = [t for t in tr if t["tp"] not in CREDIT_TPS and t["tp"] != CASH_TP]
    cr_pur = sum(t["pur"] for t in cr)
    L = snap["crd_loan"] if snap["crd_loan"] > 0 else cr_pur
    loan_scale = (L / cr_pur) if cr_pur > 0 else 1.0
    # 현재 담보비율 재현(키움 표시값과 대조) = 오늘 예수금 + 키움 기준가(장중 전일종가) 평가
    rb = snap.get("basis", "cur")
    ratio_calc = ((snap["entr"] + sum(t["qty"] * _bp(t, rb) for t in tr)) / L) if L > 0 else None
    # 결제일(D+2) 예측 = 결제 후 예수금(min(entr, d2_entra), 음수 허용) + 보수적 평가(min(전일종가, 현재가))
    basis = "min"
    dep = min(snap["entr"], snap.get("d2_entra", snap["entr"]))
    V = sum(t["qty"] * _bp(t, basis) for t in tr)
    C0 = dep + V
    E0 = min(snap["d2_pymn"], snap["pymn"], snap.get("d2_entra", snap["pymn"])) - max(0, snap.get("unpaid", 0))
    H0 = C0 - keep * L

    # 풀별 '전량(매도가능분) 매도' 효과
    def pool(ts):
        S = dc = dC = dL = 0.0
        for t in ts:
            s, a, b, c = _tranche_effects(t, t["sellable"], loan_scale, sdate, cost, basis)
            S += s; dc += a; dC += b; dL += c
        return S, dc, dC - keep * dL      # 매도액, 현금Δ, 출금여유Δ
    Vc, ac, hc = pool(cs)
    Vk, ak, hk = pool(cr)
    res = {"N": N, "keep": keep, "sdate": sdate, "L": L, "V": V, "C0": C0, "E0": E0, "H0": H0,
           "ratio_calc": ratio_calc, "ratio_broker": snap["ratio_broker"], "Vc": Vc, "Vk": Vk,
           "cash_per": (ac / Vc) if Vc else 0, "head_per_cr": (hk / Vk) if Vk else 0, "cash_per_cr": (ak / Vk) if Vk else 0,
           "other": other, "loan_scale": loan_scale, "ok": False, "reason": "", "rows": []}
    if L <= 0:
        res["no_credit"] = True
    sol = _lp_min(Vc, ac, hc, Vk, ak, hk, N - E0, N - H0)
    if sol is None:
        # 다 팔아도 부족 → 최대 출금 가능액 = max_{x,y} min(현금, 출금여유) (격자 탐색)
        best = -1e30
        for i in range(101):
            for j in range(101):
                xx, yy = i / 100.0, j / 100.0
                best = max(best, min(E0 + xx * ac + yy * ak, H0 + xx * hc + yy * hk))
        res["reason"] = "매도가능 물량을 전부 팔아도 부족"
        res["max_all"] = max(0, int(best))
        return res
    _, x, y = sol
    # 종목별 주수(올림) → 검산, 모자라면 부족한 조건을 채우는 쪽 비율을 조금씩 올림
    for _ in range(600):
        rows, cash, head, sold_c, sold_k, out_v = [], E0, H0, 0.0, 0.0, 0.0
        for t in cs + cr:
            f = x if t["tp"] == CASH_TP else y
            q = min(t["sellable"], math.ceil(t["sellable"] * f - 1e-9)) if f > 0 else 0
            if q <= 0:
                continue
            s, a, b, c = _tranche_effects(t, q, loan_scale, sdate, cost, basis)
            cash += a; head += b - keep * c; out_v += q * _bp(t, basis)
            if t["tp"] == CASH_TP:
                sold_c += s
            else:
                sold_k += s
            rows.append({**t, "sell_qty": q, "sell_amt": s, "dcash": a})
        if cash >= N - 1 and head >= N - 1:
            break
        if x >= 1.0 and y >= 1.0:
            break
        if cash < N - 1:                      # 현금 부족 → 현금 기여가 큰 풀
            if ac > 0 and x < 1.0 and (ak <= 0 or ac / max(Vc, 1) >= ak / max(Vk, 1) or y >= 1.0):
                x = min(1.0, x + 0.002)
            elif ak > 0 and y < 1.0:
                y = min(1.0, y + 0.002)
            else:
                break
        if head < N - 1:                      # 담보여유 부족 → 신용 풀(상환)
            if hk > 0 and y < 1.0:
                y = min(1.0, y + 0.002)
            else:
                break
    res.update(ok=(cash >= N - 1 and head >= N - 1), rows=rows, x=x, y=y, sold_cash=sold_c, sold_credit=sold_k,
               cash_after=cash, head_after=head)
    L_after = L + sum(-(r["pur"] * loan_scale * r["sell_qty"] / r["qty"]) for r in rows if r["tp"] in CREDIT_TPS)
    C_after = head + keep * L_after                     # 담보총액(출금 전)
    res["L_after"] = L_after
    res["ratio_after"] = ((C_after - N) / L_after) if L_after > 0 else None
    stock_after = V - out_v
    res["drop_tol"] = (((C_after - N) - BROKER_MIN_RATIO * L_after) / stock_after) if (L_after > 0 and stock_after > 0) else None
    if not res["ok"]:
        res["reason"] = "주수 올림 검산 실패"
    return res


def capacity_now(snap, keep=BROKER_MIN_RATIO, today=None):
    """지금 팔지 않고 출금할 수 있는 추정 상한(결제 후 현금·담보여유 중 작은 값)."""
    r = plan(snap, 1, keep=keep, today=today)
    return max(0, int(min(r["E0"], r["H0"] if r["L"] > 0 else r["E0"]))), r


# ──────────────────────────── 문구 ────────────────────────────
def _m(v):
    return f"{v / 10000:,.0f}만"


def report(snap, N=None, keep=KEEP_RATIO_DEFAULT, today=None):
    cap, base = capacity_now(snap, BROKER_MIN_RATIO, today)
    L = base["L"]
    rc, rb = base["ratio_calc"], base["ratio_broker"]
    lines = ["🏧 출금 계산기 (주문 안 냄 · 추정치)"]
    rtxt = f"{rb * 100:.2f}%" if rb else "-"
    lines.append(f"  · 담보비율(키움) {rtxt} · 신용융자 {_m(L)} · 예수금 {snap['entr']:,}원 (D+2 {snap.get('d2_entra', 0):,}원)")
    if L > 0:
        lines.append(f"  · 결제일 예측 담보비율 {base['C0'] / L * 100:.2f}% — 주식은 전일종가·현재가 중 낮은 값 {_m(base['V'])}, 예수금은 결제 후")
    lines.append(f"  · 지금 출금가능(키움) {snap['pymn']:,}원 · D+2 {snap['d2_pymn']:,}원")
    lines.append(f"  · 안 팔고 뺄 수 있는 추정 상한(140% 유지) {cap:,}원 — 담보여유 {_m(base['H0'])}")
    warn = []
    if snap.get("d2_entra") is not None and snap.get("d2_entra") != snap["entr"]:
        warn.append(f"ℹ️ 미결제 매매 있음(예수금 {snap['entr']:,} → 결제 후 {snap['d2_entra']:,}원) — 결제 후 값으로 계산")
    if rc and rb and abs(rc - rb) > 0.005:
        warn.append(f"⚠️ 담보비율 산식 불일치(계산 {rc * 100:.2f}% vs 키움 {rb * 100:.2f}%) — 결과 신뢰도 낮음")
    if base["other"] or snap["stock_loan"] > 0 or snap["other_loan"] > 0:
        warn.append("⚠️ 주식담보대출 등 다른 대출이 있음 — 그 물량·대출은 계산에서 빠져 있어 실제와 다를 수 있음")
    if snap["unpaid"] > 0:
        warn.append(f"⚠️ 미수·미납이자 {snap['unpaid']:,}원 — 출금보다 변제가 먼저")
    if base.get("loan_scale") and abs(base["loan_scale"] - 1) > 0.02:
        warn.append(f"ℹ️ 신용융자/신용매입 비율 {base['loan_scale']:.2f} — 종목별 융자금은 매입금액 비례로 추정")
    if N is None:
        lines += warn
        lines += ["", "사용법: /출금계산 500만  (목표 담보비율 기본 145% = 유지 140% + 여유 5%p)",
                  "        /출금계산 1.5억 150   (목표 담보비율 직접 지정, 140 이상)",
                  "        (영문 /wd 5000000)"]
        return lines
    r = plan(snap, N, keep, today=today)
    sd = r["sdate"].strftime("%m-%d")
    lines.append("")
    lines.append(f"🎯 {fmt_krw(N)} ({N:,}원) 출금 · 출금 후 담보비율 {keep * 100:.0f}% 이상 · 결제일 {sd}(D+2) 출금 기준")
    if not r["ok"]:
        lines.append(f"  ❌ {r['reason']}")
        if "max_all" in r:
            lines.append(f"  · 매도가능 물량을 다 팔아도 추정 최대 약 {r['max_all']:,}원")
        lines += warn
        return lines
    if not r["rows"]:
        lines.append("  ✅ 팔지 않아도 됩니다 — 지금 현금·담보여유로 출금 가능(추정)")
    else:
        lines.append(f"  · 현금 물량 매도 약 {_m(r['sold_cash'])}원 (보유 현금물량의 {r['x'] * 100:.1f}%)")
        if r["Vk"] > 0:
            lines.append(f"  · 신용 물량 매도 약 {_m(r['sold_credit'])}원 (보유 신용물량의 {r['y'] * 100:.1f}%)")
        lines.append(f"  · 합계 {_m(r['sold_cash'] + r['sold_credit'])}원 → 결제 후 현금 약 {_m(r['cash_after'])} · 출금여유 약 {_m(r['head_after'])}")
        if r.get("ratio_after"):
            lines.append(f"  · 출금 후 예상 담보비율 {r['ratio_after'] * 100:.1f}%"
                         + (f" — 주가가 약 {r['drop_tol'] * 100:.1f}% 더 빠지면 140% 아래" if r.get("drop_tol") is not None else ""))
    # 140% 딱 맞출 때 비교
    if keep > BROKER_MIN_RATIO + 1e-9 and r["rows"] and r["L"] > 0:
        r2 = plan(snap, N, BROKER_MIN_RATIO, today=today)
        if r2["ok"]:
            lines.append(f"  (140% 딱 맞추면: 현금 {_m(r2['sold_cash'])} · 신용 {_m(r2['sold_credit'])} — 여유 없음)")
    if r["rows"] and r["Vk"] > 0:
        lines.append("")
        lines.append(f"  1원어치 매도 효과: 현금물량 → 현금 +{r['cash_per']:.3f} · 신용물량 → 현금 {r['cash_per_cr']:+.3f}, 출금여유 {r['head_per_cr']:+.3f}")
        lines.append("  (신용물량은 판 돈이 융자 상환에 먼저 쓰여 손실 종목이면 현금이 오히려 들어가고, 대신 담보비율을 올립니다)")
    if r["rows"]:
        lines.append("")
        lines.append("📋 종목별 예시 (각 풀을 같은 비율로 · 현재가 기준)")
        agg = {}
        for x in r["rows"]:
            k = (x["code"], "신용" if x["tp"] in CREDIT_TPS else "현금")
            a = agg.setdefault(k, {"name": x["name"], "q": 0, "amt": 0.0, "dc": 0.0})
            a["q"] += x["sell_qty"]; a["amt"] += x["sell_amt"]; a["dc"] += x["dcash"]
        for kind in ("현금", "신용"):
            items = sorted(((k, v) for k, v in agg.items() if k[1] == kind), key=lambda kv: -kv[1]["amt"])
            if not items:
                continue
            lines.append(f"[{kind} 물량]")
            for (code, _), v in items:
                tail = f" · 결제 후 현금 {v['dc'] / 10000:+,.0f}만" if kind == "신용" else ""
                lines.append(f"  · {v['name']}({code}) {v['q']:,}주 ≈ {_m(v['amt'])}{tail}")
    lines += [""] + warn
    lines += ["⚠️ 팔기 전 /매수정지 — 안 그러면 들어온 현금·신용여력으로 자동매수가 다시 삽니다",
              "※ 추정치(매도비용 0.25%·신용이자 연 9.5% 가정, 체결가=현재가, 남는 주식은 전일종가·현재가 중 낮은 값). 실제 출금가능은 결제일에 키움 출금가능금액으로 확인",
              "※ 이익 난 신용 종목을 고르면 현금이 더 나와 덜 팔아도 됩니다 — 직접 고를 땐 위 '1원어치 효과'를 참고"]
    return lines
