# kis_api/kiwoom_trading.py
# 주문 API: 키움증권 REST (kt10001/kt10007/kt10003/kt10009)
# 잔고 조회: kt00018, 미체결 조회: ka10075
import math
import time
import datetime
import requests
import sys
import os

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import secrets
from kis_api import kiwoom_auth

KIWOOM_URL_BASE = "https://api.kiwoom.com"


# ====================================================
# ⏰ 정규장 시간 (평일 09:00~15:30 — 수능일 등 KRX_LATE_DAYS 는 10:00~16:30)
#    이 시간 외에는 매도 본주문을 내지 않고 체크만 수행
#    ※ MARKET_OPEN/MARKET_CLOSE 는 '평소' 기준값. 그날 실제 시각은 krx_open_time()/krx_close_time()/
#      krx_t() 로 구한다(2026-11-09 수능일 대응 — 정규장 판정 전반에 KRX_LATE_DAYS 반영).
# ====================================================
MARKET_OPEN  = datetime.time(9, 0)
MARKET_CLOSE = datetime.time(15, 30)

# KRX 공휴일(휴장일) — 결정적 판정용 하드코딩 목록. 휴장은 '오직 이 목록·주말'로만 판정한다.
#   ※ 시세 유무/신선도로 휴장을 '단정'하지 않는다 — 일시적 API·토큰 실패에 거래일을 휴장으로
#     오판하면 하루 매매·데이터를 통째로 놓친다(2026-07-21 삼성 시세 실패 → false holiday 사례).
#   ※ 신규/변경 공휴일은 반드시 여기에 "YYYYMMDD" 로 추가·관리한다(매년 갱신). 제헌절 2026 재지정.
#   ※ 목록에 없는 공휴일엔 시스템이 개장으로 간주해 돌지만, 실주문은 거래소가 거부(체결 0)한다.
KRX_HOLIDAYS = {
    # 2026 KRX 휴장일 (주말 제외 실효일). KRX 공식 캘린더와 대조 유지, 매년 갱신.
    "20260101",   # 신정
    "20260216", "20260217", "20260218",   # 설날 연휴
    "20260302",   # 삼일절 대체(3/1 일)
    "20260501",   # 노동절(근로자의 날) — KRX 매년 휴장. 2026-11-09 누락 발견·추가(당일 실시간 '오늘 행' 2,249건 오염)
    "20260505",   # 어린이날
    "20260525",   # 부처님오신날 대체(5/24 일)
    "20260603",   # 제9회 전국동시지방선거
    "20260717",   # 제헌절 (2026년 공휴일 재지정)
    "20260817",   # 광복절 대체(8/15 토)
    "20260924", "20260925",   # 추석 연휴 (9/26 토 겹침 — 추석은 토요일 대체공휴일 미적용, 9/28 정상 개장)
    "20261005",   # 개천절 대체(10/3 토)
    "20261009",   # 한글날
    "20261225",   # 성탄절
    "20261231",   # 연말 폐장일
    # 2027 KRX 휴장일 (주말 제외 실효일). 우주항공청 「2027년 월력요항」(2026-06-29 관보) 기준.
    #   휴장 근거: 관공서 공휴일(대체공휴일 포함)·노동절·12/31 — 유가증권시장 업무규정 제5조.
    #   KRX 2027 휴장일 공고(통상 12월) 나오면 대조. 현충일 6/6 일은 대체공휴일 대상 아님 → 휴장 없음.
    "20270101",   # 신정
    "20270208",   # 설날 연휴 (2/6 토·2/7 일 설날 겹침)
    "20270209",   # 설날 대체(2/7 일 — 2/6 토 분은 설날 토요일 대체 미적용)
    "20270301",   # 삼일절
    "20270503",   # 노동절 대체(5/1 토 — 2026년부터 관공서 공휴일)
    "20270505",   # 어린이날
    "20270513",   # 부처님오신날
    "20270719",   # 제헌절 대체(7/17 토 — 2026 재지정, 대체공휴일 적용)
    "20270816",   # 광복절 대체(8/15 일)
    "20270914", "20270915", "20270916",   # 추석 연휴 (주말 겹침 없음 → 대체 없음)
    "20271004",   # 개천절 대체(10/3 일)
    "20271011",   # 한글날 대체(10/9 토)
    "20271227",   # 성탄절 대체(12/25 토)
    "20271231",   # 연말 휴장일
}


def is_trading_day(now=None):
    """오늘이 KRX 거래일인가 — 주말·KRX_HOLIDAYS 만으로 판정(결정적, 무-API).
       시세/데이터에 의존하지 않는다: 일시적 조회 실패로 거래일을 휴장으로 오판하지 않기 위함."""
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    return now.strftime("%Y%m%d") not in KRX_HOLIDAYS


# 🎓 KRX 지연 개장일(수능일) — 장 시각이 통째로 1시간 순연되는 날(매년 갱신, 휴장일 목록과 함께 관리).
#   2026-11-19(2027학년도 수능) — KRX·NXT 2026-11-05 공동 보도 기준:
#     KRX  장전 시간외 종가 09:30~09:40 · 정규장 10:00~16:30(종가 단일가 16:20~16:30)
#          장후 시간외 종가 16:40~17:00 · 애프터마켓(시간외 접속) 17:00~20:00 (종료 20:00 동일)
#     NXT  프리마켓 미운영 · 메인마켓 10:00~16:20 · 애프터마켓 16:30~20:00 (종료 20:00 동일)
#   → 코드의 '평소 기준 KRX 장 시각'(09:00 개장·15:20 동시호가·15:30 마감·16:00 애프터 등)은
#     krx_t() 로 그날 시각으로 바꿔 쓴다. 장후 종료(20:00)·NXT 장전 시작(08:00)은 순연 없음.
KRX_LATE_DAYS = {"20261119"}   # 2027학년도 수능
KRX_LATE_SHIFT_MIN = 60


def _day_str(day=None):
    """'YYYYMMDD' 문자열 | datetime | date | None(오늘) → 'YYYYMMDD'."""
    if day is None:
        return datetime.datetime.now().strftime("%Y%m%d")
    if isinstance(day, str):
        return day
    return day.strftime("%Y%m%d")


def krx_shift_min(day=None):
    """그날 KRX 장 시각 순연(분) — KRX_LATE_DAYS 면 60, 평소 0."""
    return KRX_LATE_SHIFT_MIN if _day_str(day) in KRX_LATE_DAYS else 0


def krx_t(t, day=None):
    """평소 기준 KRX 장 시각 t(datetime.time) → 그날 실제 시각(수능일 등 KRX_LATE_DAYS 는 +60분).
       예) krx_t(time(15, 20), '20261119') = 16:20 (종가 단일가 시작)."""
    m = krx_shift_min(day)
    if not m:
        return t
    return (datetime.datetime.combine(datetime.date(2000, 1, 1), t)
            + datetime.timedelta(minutes=m)).time()


def krx_open_time(day=None):
    """그날 KRX 정규장 개장 시각 — 평소 09:00, KRX_LATE_DAYS 10:00."""
    return krx_t(MARKET_OPEN, day)


def krx_close_time(day=None):
    """그날 KRX 정규장 마감(종가 단일가) 시각 — 평소 15:30, KRX_LATE_DAYS 16:30."""
    return krx_t(MARKET_CLOSE, day)


def krx_hours_text(day=None):
    """표시용 '09:00~15:30' (수능일 '10:00~16:30')."""
    return f"{krx_open_time(day):%H:%M}~{krx_close_time(day):%H:%M}"


def in_krx_hours(now=None):
    """시각만으로 그날 KRX 정규장 시간대(개장~마감, 양끝 포함)인가 — 휴장 여부는 보지 않는다.
       (NXT 모드 봇의 '정규장 시간이면 자기 종료' 가드용)"""
    now = now or datetime.datetime.now()
    return krx_open_time(now) <= now.time() <= krx_close_time(now)


# 일봉 CSV 비거래일 행 가드(2026-11-09) — 휴장일에 실시간 시세 API 가 직전 거래일 값을 돌려줘
#   '오늘 행'이 복제·기록되던 문제(2026 05-01·05-25·06-03·07-17 등) 재발 방지용.
#   KRX_HOLIDAYS 가 관리되는 첫 해부터만 판정한다 — 1998-12 이전 토요일(반일장) 등 과거 정상 행 보호.
DAILY_GUARD_FROM = min(KRX_HOLIDAYS)[:4] + "0101"


def is_daily_row_date(d):
    """일봉 CSV 에 d 날짜 행을 기록/보존해도 되는가(=KRX 거래일).
       d: datetime·date·pd.Timestamp. DAILY_GUARD_FROM 이전 날짜는 판정하지 않고 True."""
    if d.strftime("%Y%m%d") < DAILY_GUARD_FROM:
        return True
    return is_trading_day(d)


def is_market_open(now=None):
    """평일 정규장(09:00~15:30, 수능일 10:00~16:30) + 거래일(주말·공휴일 제외) 여부.
       휴장일엔 시간이 정규장이어도 False → 매수/매도 집행 안 함."""
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:           # 토(5)·일(6) 휴장
        return False
    if not in_krx_hours(now):
        return False
    return is_trading_day(now)


# ⏰ 장후 거래 (2026-09-14 KRX 애프터마켓 신설: 16:00~20:00, NXT 애프터는 15:30~20:00)
#    수능일: KRX 애프터 17:00~·NXT 애프터 16:30~ (시작만 순연 — krx_t, 종료 20:00 동일)
AFTER_MARKET_START = datetime.time(16, 0)
AFTER_MARKET_END   = datetime.time(20, 0)


def is_post_close(now=None):
    """거래일 정규장 마감(15:30, 수능일 16:30) 후 ~ 20:00 인가 — 장후(NXT·KRX 애프터마켓) '모니터링 전용' 구간.
       이 구간 시세는 참고 점수·텔레그램 알림에만 쓰고, 주가 데이터(일봉 CSV·Stock_V3·promising·
       매도전략 상태)는 정규장 기준으로 보존한다. 자동매매 차단은 is_market_open() 이 담당(변경 없음)."""
    now = now or datetime.datetime.now()
    if not is_trading_day(now):
        return False
    return krx_close_time(now) < now.time() < AFTER_MARKET_END


# 🌙 NXT 애프터마켓 신용매수 창 (2026-11-09) — KRX 종가 확정(15:30) 직후부터 NXT 애프터 종료(20:00) 직전까지
#    수능일: 16:35~19:55 (KRX 종가 16:30 확정 후 — krx_t)
NXT_AFTER_BUY_START = datetime.time(15, 35)
NXT_AFTER_BUY_END   = datetime.time(19, 55)


def is_nxt_after_buy_window(now=None):
    """거래일 15:35~19:55(지연 마감일 16:35~) — NXT 애프터마켓 신용매수(오늘 종가 대비 하락분 매수) 집행 구간."""
    now = now or datetime.datetime.now()
    if not is_trading_day(now):
        return False
    return krx_t(NXT_AFTER_BUY_START, now) <= now.time() < NXT_AFTER_BUY_END


def post_close_label(now=None):
    """장후 알림 표시용 세션명 — 15:30~16:00 은 NXT 만 거래, 16:00~ 는 KRX 애프터마켓 병행(수능일 16:30/17:00)."""
    now = now or datetime.datetime.now()
    return "애프터마켓" if now.time() >= krx_t(AFTER_MARKET_START, now) else "NXT 장후"


def _pint(v):
    """0-padding 된 문자열 또는 숫자 → int"""
    try:
        return int(v or 0)
    except (ValueError, TypeError):
        return 0


def _headers(api_id):
    token = kiwoom_auth.get_access_token()
    return {
        "api-id":        api_id,
        "authorization": "Bearer " + (token or ""),
        "content-type":  "application/json;charset=UTF-8",
    }


# ====================================================
# 🚦 kt00018(계좌평가잔고) 유량 보호 (2026-11-27)
#    키움 kt00018 은 API ID 단위 '초당 1건'(429 응답 "유량=1") — 일반 5req/s 가 아님.
#    execution_monitor 한 루프의 매수·순위교체·매도 틱 + 연속조회 페이지(기존 0.25초 간격)가
#    연달아 불러 429 → 잔고 None → 그 틱 매수/매도 건너뜀이 잦았다.
#    ① 프로세스 내 kt00018 호출 간 최소 간격 KT00018_MIN_GAP 강제(페이지 포함)
#    ② 429 는 간격 대기 후 재시도(다른 데몬과 겹친 경우 흡수)
#    ③ KT00018_CACHE_SEC > 0 이면 qry_tp=2 잔고 원본을 그 시간 동안 재사용(기본 0=미사용,
#       execution_monitor 가 루프 내 재사용용으로 설정)
# ====================================================
import threading as _threading

KT00018_MIN_GAP   = 1.05   # 초 — kt00018 호출 간 최소 간격(유량 1req/s + 여유)
KT00018_RETRY_429 = 3      # 429 재시도 횟수(페이지마다)
KT00018_CACHE_SEC = 0.0    # qry_tp=2 잔고 원본 재사용 시간(초). 0 = 매번 새로 조회
_kt18_lock  = _threading.RLock()
_kt18_last  = [0.0]
_kt18_cache = {"ts": 0.0, "items": None}


def _kt18_wait():
    """직전 kt00018 호출 후 KT00018_MIN_GAP 이 지나도록 대기(프로세스 내)."""
    with _kt18_lock:
        gap = time.time() - _kt18_last[0]
        if gap < KT00018_MIN_GAP:
            time.sleep(KT00018_MIN_GAP - gap)
        _kt18_last[0] = time.time()


def invalidate_holdings_cache():
    """kt00018 잔고 캐시 무효화 — 다음 조회는 반드시 새로 받는다."""
    with _kt18_lock:
        _kt18_cache["ts"], _kt18_cache["items"] = 0.0, None


def _kt18_items(tag):
    """kt00018 qry_tp=2(개별) 전 페이지 원본 행 목록. 실패(한 페이지라도) 시 None.
       간격 제한·429 재시도·8005 토큰 복구 1회. KT00018_CACHE_SEC 내면 캐시 반환.
       tag: 로그 표기용 ("kt00018" / "kt00018/개별" / "kt00018/맵")."""
    with _kt18_lock:
        if (KT00018_CACHE_SEC > 0 and _kt18_cache["items"] is not None
                and time.time() - _kt18_cache["ts"] < KT00018_CACHE_SEC):
            return list(_kt18_cache["items"])
        items = []
        cont_yn, next_key = "N", ""
        auth_retried, rl_left = False, KT00018_RETRY_429
        t0 = None
        while True:
            _kt18_wait()
            if t0 is None:
                t0 = time.time()
            headers = _headers("kt00018")
            headers["cont-yn"]  = cont_yn
            headers["next-key"] = next_key
            try:
                res = requests.post(KIWOOM_URL_BASE + "/api/dostk/acnt", headers=headers,
                                    json={"qry_tp": "2", "dmst_stex_tp": "KRX"}, timeout=5)
            except Exception as e:
                print(f"   ❌ API 오류 [{tag}]: {e}")
                return None
            if res.status_code == 429 and rl_left > 0:
                rl_left -= 1               # 같은 페이지 재요청(다음 _kt18_wait 가 간격 보장)
                continue
            if res.status_code != 200:
                print(f"   ❌ API HTTP 실패 [{tag}]: {res.status_code} → {res.text[:200]}")
                return None
            data = res.json()
            if data.get("return_code", 0) != 0:
                if data.get("return_code") == 3 and not auth_retried:
                    auth_retried = True
                    print(f"   🔄 [{tag}] 인증실패(8005) → 토큰 복구 후 재시도")
                    kiwoom_auth.refresh_after_auth_fail()
                    continue
                print(f"   ❌ [{tag}] return_code={data.get('return_code')} msg={data.get('return_msg','')}")
                return None
            items.extend(data.get("acnt_evlt_remn_indv_tot", []) or [])
            if res.headers.get("cont-yn") == "Y" and res.headers.get("next-key"):
                cont_yn, next_key = "Y", res.headers.get("next-key")
                rl_left = KT00018_RETRY_429
                continue
            break
        _kt18_cache["ts"], _kt18_cache["items"] = t0, list(items)   # 첫 페이지 요청 시각 기준
        return items


def _post(api_id, url_path, body):
    """POST 공통. HTTP 429(유량 초과)는 게이트웨이에서 거부된 것(미처리)이므로
    짧게 대기 후 최대 2회 재시도한다 — execution_monitor 매수 틱이 종목별
    ka10004 를 연사할 때 유량(5req/s)에 걸려 후순위 종목이 '호가 없음(0,0)'으로
    오판돼 sweep 매수가 누락되던 문제 방지(2026-08-25).
    kt00018(초당 1건)은 _kt18_wait 로 호출 간격을 강제한다(2026-11-27)."""
    url = KIWOOM_URL_BASE + url_path
    is_kt18 = (api_id == "kt00018")
    for attempt in range(3 + (1 if is_kt18 else 0)):
        last = attempt >= (3 if is_kt18 else 2)
        if is_kt18:
            _kt18_wait()
        try:
            res = requests.post(url, headers=_headers(api_id), json=body, timeout=5)
            if res.status_code == 200:
                data = res.json()
                rc = data.get("return_code", 0)
                if rc == 3 and not last:
                    # 8005(Token 무효) — 동시 재발급 경합으로 폐기된 토큰이 파일에
                    # 남은 경우(2026-08-31). 토큰 복구 후 재시도.
                    print(f"   🔄 [{api_id}] 인증실패(8005) → 토큰 복구 후 재시도")
                    kiwoom_auth.refresh_after_auth_fail()
                    continue
                if rc != 0:
                    print(f"   ❌ [{api_id}] return_code={rc} msg={data.get('return_msg', '')}")
                return data
            if res.status_code == 429 and not last:
                if not is_kt18:              # kt00018 은 다음 _kt18_wait 가 1초 간격 보장
                    time.sleep(0.35)         # 유량 윈도(1초) 회복 대기 후 재시도
                continue
            print(f"   ❌ API HTTP 실패 [{api_id}]: {res.status_code} → {res.text[:200]}")
        except Exception as e:
            print(f"   ❌ API 오류 [{api_id}]: {e}")
        return None
    return None


# ====================================================
# 💼 잔고 조회 (kt00018 qry_tp=2 개별)
#    같은 종목이 현금/신용/담보로 나뉘어 있으면 각각 반환
# ====================================================
_CRD_TYPE_NAME = {"00": "현금", "01": "신용", "03": "신용", "08": "담보"}

def fetch_stock_holdings(code):
    """
    반환: list of {
        "qty"              : 보유수량,
        "sell_possible_qty": 매매가능수량,
        "avg_buy_price"    : 매입가(float),
        "purchase_amount"  : 매입금액(int),
        "loan_dt"          : 대출일자 str ("" = 현금, "YYYYMMDD" = 신용/담보),
        "crd_type"         : 신용구분 ("00"=현금, "01"=신용, "08"=담보),
        "loan_amt"         : 0 (미제공),
        "order_type"       : "현금" | "신용" | "담보",
    }
    조회 성공 & 보유 없으면 [] · 조회 실패면 None (호출부는 빈잔고/실패를 구분 가능.
    기존 'if hs:' 패턴 호출부는 [] 도 falsy 라 동작 동일)
    ※ 연속조회(cont-yn/next-key)로 전 페이지 수집 — 잔고가 현금/신용/담보 트랜치로
      쪼개져 목록이 2페이지 이상이면 1페이지만 봐선 트랜치가 누락돼 '전량청산 완료'
      오판→일부만 매도되는 사고가 남(2026-08-05 저스템 담보 600주 2페이지 누락 사례).
      한 페이지라도 실패하면 부분목록 오판 방지 위해 None.
    """
    # qry_tp=2(개별): 담보(crd_tp=08)·신용(crd_tp=01) 구분 및 대출일자 정확히 반환
    items = _kt18_items("kt00018/개별")   # 간격 제한·429 재시도·전 페이지(2026-11-27)
    if items is None:
        return None
    holdings = []
    for item in items:
        raw_cd = item.get("stk_cd", "")
        # stk_cd: "A005930" (접두어 1자리 + 6자리)
        item_code = raw_cd[1:] if (len(raw_cd) == 7 and raw_cd[0].isalpha()) else raw_cd
        if item_code != code:
            continue
        qty = _pint(item.get("rmnd_qty"))
        if qty <= 0:
            continue
        loan_dt  = item.get("crd_loan_dt", "").strip()
        crd_type = item.get("crd_tp", "00").strip()
        holdings.append({
            "qty":               qty,
            "sell_possible_qty": _pint(item.get("trde_able_qty")),
            "avg_buy_price":     float(_pint(item.get("pur_pric"))),
            "purchase_amount":   _pint(item.get("pur_amt")),
            "loan_dt":           loan_dt,
            "crd_type":          crd_type,
            "loan_amt":          0,
            "order_type":        _CRD_TYPE_NAME.get(crd_type, "현금"),
        })
    return holdings


def fetch_holdings_tranche_map():
    """전 보유종목의 트랜치(현금/신용/담보 분할) 맵: {code6: [fetch_stock_holdings 와
       동일 스키마 dict, ...]}. 조회 실패 시 None.
       매도 틱처럼 여러 종목 잔고가 동시에 필요할 때 종목당 개별조회(kt00018 × 종목수
       × 페이지수) 대신 전 페이지 1세트로 끝내 유량(5req/s) 429 를 피한다."""
    items = _kt18_items("kt00018/맵")   # 간격 제한·429 재시도·전 페이지(2026-11-27)
    if items is None:
        return None
    tranche_map = {}
    for item in items:
        raw_cd = item.get("stk_cd", "")
        item_code = raw_cd[1:] if (len(raw_cd) == 7 and raw_cd[0].isalpha()) else raw_cd
        qty = _pint(item.get("rmnd_qty"))
        if not item_code or qty <= 0:
            continue
        crd_type = item.get("crd_tp", "00").strip()
        tranche_map.setdefault(item_code, []).append({
            "name":              str(item.get("stk_nm", "")).strip().lstrip("#*").strip(),   # (2026-11-23) 잔고 응답의 종목명
            "qty":               qty,
            "sell_possible_qty": _pint(item.get("trde_able_qty")),
            "avg_buy_price":     float(_pint(item.get("pur_pric"))),
            "purchase_amount":   _pint(item.get("pur_amt")),
            "cur_price":         float(_pabs(item.get("cur_prc"))),   # 현재가(없으면 0 → 호출부 폴백)
            "loan_dt":           item.get("crd_loan_dt", "").strip(),
            "crd_type":          crd_type,
            "loan_amt":          0,
            "order_type":        _CRD_TYPE_NAME.get(crd_type, "현금"),
        })
    return tranche_map


# ====================================================
# 📦 전 보유종목 조회 (kt00018 qry_tp=2)
#    동일 종목이 현금/신용/담보로 나뉘면 수량 합산해 종목당 1건으로 반환
# ====================================================
def fetch_all_holdings():
    """
    반환: list of {"code": 6자리, "name": 종목명, "qty": 총보유수량}
          조회 실패 시 None (빈 계좌의 [] 와 구분 — 호출부 오삭제 방지용)
    연속조회(cont-yn/next-key)로 전 페이지를 모두 수집한다. 한 페이지라도 실패하면
    부분목록으로 인한 오삭제를 막기 위해 None 을 반환한다.
    """
    items = _kt18_items("kt00018")   # 간격 제한·429 재시도·전 페이지(2026-11-27)
    if items is None:
        return None
    agg = {}  # code -> {"code", "name", "qty"}
    for item in items:
        raw_cd = item.get("stk_cd", "")
        code = raw_cd[1:] if (len(raw_cd) == 7 and raw_cd[0].isalpha()) else raw_cd
        qty = _pint(item.get("rmnd_qty"))
        if not code or qty <= 0:
            continue
        if code not in agg:
            agg[code] = {"code": code, "name": item.get("stk_nm", "").strip(), "qty": 0}
        agg[code]["qty"] += qty
    return list(agg.values())


# ====================================================
# 📉 지정가 매도 주문
#    loan_dt 있으면 kt10007(담보=crd_deal_tp:88 / 신용=33), 없으면 kt10001 현금 매도
# ====================================================
def krx_tick_size(price):
    """KRX 호가단위(2023-01 개편, KOSPI/KOSDAQ 공통)."""
    if price < 2000:    return 1
    if price < 5000:    return 5
    if price < 20000:   return 10
    if price < 50000:   return 50
    if price < 200000:  return 100
    if price < 500000:  return 500
    return 1000


def normalize_krx_price(price):
    """주문가를 KRX 호가단위로 내림 정규화. promising 현재가에 NXT 체결가(더 잘게
       쪼개진 호가단위)가 섞이면 KRX 지정가 주문이 '주문단가 오류'로 거부됨
       (예: NAVER 230,750 — 500원 단위 위반, 2026-08-05 kt10007 반복 거부 사례).
       내림이라 매도는 더 공격적(체결 유리), 매수도 지정가 이하 sweep 이라 안전."""
    price = int(price)
    if price <= 0:
        return price
    return price - (price % krx_tick_size(price))


def place_sell_order(code, qty, price, loan_dt="", crd_type="00", market=False, stex="KRX"):
    """매도 주문. market=True 면 시장가(trde_tp=3, 호가 0) — 장마감 동시호가(15:20~)
       raw<0 즉시청산 등 '반드시 체결' 이 필요할 때 사용. 기본은 지정가(trde_tp=0).
       stex="SOR": 정규장 sweep 전용 — KRX/NXT 중 유리한 곳으로 라우팅(2026-08-25).
       SOR 거부 시 KRX 로 1회 자동 폴백(신용/담보 미지원 등 대비 — 매도 정지 방지)."""
    if qty <= 0:
        return None
    if not market:
        price = normalize_krx_price(price)     # NXT 가격 섞임 → 호가단위 거부 방지
    trde_tp = "3" if market else "0"          # 3=시장가, 0=지정가
    ord_uv  = "0" if market else str(price)    # 시장가는 호가 0
    # (2026-11-09) 대출일이 비어 있는 신용융자 트랜치(당일 신용매수분 등)는 crd_deal_tp=99(융자합, 대출일 불필요)로
    #   신용 매도 — 현금 매도(kt10001)로 내면 거부돼 청산이 멈춘다.
    credit_nodt = (not loan_dt) and str(crd_type or "").strip() not in ("", "00", "08")
    for st in ([stex, "KRX"] if stex != "KRX" else ["KRX"]):
        if loan_dt or credit_nodt:
            # 담보(crd_type=08): crd_deal_tp="88", 신용융자(crd_type=01/03): crd_deal_tp="33"(대출일 없으면 99)
            crd_deal_tp = "88" if crd_type == "08" else ("99" if credit_nodt else "33")
            body = {
                "dmst_stex_tp": st,
                "stk_cd":       code,
                "ord_qty":      str(qty),
                "ord_uv":       ord_uv,
                "trde_tp":      trde_tp,   # 0=지정가 / 3=시장가
                "crd_deal_tp":  crd_deal_tp,
                "crd_loan_dt":  loan_dt,
            }
            res = _post("kt10007", "/api/dostk/crdordr", body)
        else:
            body = {
                "dmst_stex_tp": st,
                "stk_cd":       code,
                "ord_qty":      str(qty),
                "ord_uv":       ord_uv,
                "trde_tp":      trde_tp,   # 0=지정가 / 3=시장가
                "cond_uv":      "",
            }
            res = _post("kt10001", "/api/dostk/ordr", body)
        if res and res.get("return_code") == 0:
            return res
        if st != "KRX":
            print(f"   ⚠️ 매도 SOR 거부 → KRX 폴백: {(res or {}).get('return_msg', '응답 없음')}")
    return res


# ====================================================
# 📈 지정가 매수 주문 (현금, kt10000)
# ====================================================
def place_buy_order(code, qty, price, stex="KRX"):
    """현금 지정가 매수. 반환: API dict (return_code=0 성공) or None.
       stex="SOR": 정규장 sweep 전용 — KRX/NXT 중 유리한 곳으로 라우팅(2026-08-25).
       SOR 거부 시 KRX 로 1회 자동 폴백(기존 동작 보장)."""
    if qty <= 0 or price <= 0:
        return None
    price = normalize_krx_price(price)   # NXT 가격 섞임 → 호가단위 거부 방지
    for st in ([stex, "KRX"] if stex != "KRX" else ["KRX"]):
        body = {
            "dmst_stex_tp": st,
            "stk_cd":       code,
            "ord_qty":      str(qty),
            "ord_uv":       str(price),
            "trde_tp":      "0",     # 지정가
            "cond_uv":      "",
        }
        res = _post("kt10000", "/api/dostk/ordr", body)
        if res and res.get("return_code") == 0:
            return res
        if st != "KRX":
            print(f"   ⚠️ 매수 SOR 거부 → KRX 폴백: {(res or {}).get('return_msg', '응답 없음')}")
    return res


# ====================================================
# 💳 신용(융자) 매수 (2026-11-09) — kt10006 신용 매수주문 · kt20016 신용가능 · kt00012 신용주문가능금액
# ====================================================
CREDIT_ASSR_BUCKETS = (30, 40, 50, 60)   # kt00012 보증금율 구간(%) — 종목 보증금율 이상 중 가장 낮은 구간 사용(보수적)


def place_credit_buy_order(code, qty, price, stex="KRX"):
    """신용(융자) 지정가 매수(kt10006). 반환: API dict (return_code=0 성공) or None(통신 실패).
       본문은 현금 매수(kt10000)와 동일하고 경로만 /crdordr. SOR 거부 시 KRX 로 1회 자동 폴백.
       stex="NXT"(장후 NXT 애프터)는 폴백 없음 — 장 마감 후 KRX 로 넘기면 안 됨.
       ※ 신용 약정이 없는 계좌·신용불가 종목·신용한도 초과면 거래소/증권사가 거부(return_code≠0)."""
    if qty <= 0 or price <= 0:
        return None
    price = normalize_krx_price(price)
    res = None
    for st in ([stex, "KRX"] if stex == "SOR" else [stex]):
        body = {
            "dmst_stex_tp": st,
            "stk_cd":       code,
            "ord_qty":      str(qty),
            "ord_uv":       str(price),
            "trde_tp":      "0",     # 지정가
            "cond_uv":      "",
        }
        res = _post("kt10006", "/api/dostk/crdordr", body)
        if res and res.get("return_code") == 0:
            return res
        if st != "KRX":
            print(f"   ⚠️ 신용매수 SOR 거부 → KRX 폴백: {(res or {}).get('return_msg', '응답 없음')}")
    return res


def _pct(v):
    """'45%' / '45' / '45.00%' → 45.0. 실패 시 None."""
    try:
        s = str(v or "").replace("%", "").replace(",", "").strip()
        return float(s) if s else None
    except (ValueError, TypeError):
        return None


def fetch_credit_info(code):
    """종목 신용융자 가능 여부(kt20016, 키움 회사 기준). 조회 실패 시 None.
       반환 {"able": bool, "rate": 보증금율(0.45)|None, "over": 회사한도 초과 bool, "txt": 원문}.
       ※ 응답 목록은 stk_cd '부터' 이어지는 가능종목 목록이라 코드가 정확히 일치하는 행만 인정한다.
         불가 종목: crd_loan_able='< 신용융자 불가능 >'('가능' 부분문자열 포함 주의) + 일치 행 없음(실측 2026-11-09)."""
    d = _post("kt20016", "/api/dostk/stkinfo", {"crd_stk_grde_tp": "%", "mrkt_deal_tp": "%", "stk_cd": code})
    if not d or d.get("return_code") != 0:
        return None
    txt = str(d.get("crd_loan_able") or "").strip()
    row = next((r for r in (d.get("crd_loan_pos_stk") or []) if _code6(r.get("stk_cd")) == code), None)
    rate = _pct((row or {}).get("crd_assr_rt"))
    over = bool(row) and str(row.get("crd_limit_over_yn") or "").strip().upper() == "Y"
    able = bool(row) and "불가" not in txt and not over
    return {"able": able, "rate": (rate / 100.0) if rate else None, "over": over, "txt": txt}


def fetch_credit_room(code, rate=None):
    """신용매수 주문가능금액(kt00012 신용보증금율별주문가능수량). 반환 (room, info).
       room: 주문가능금액(원, 매수총액 기준) · None = 조회 불가(info 에 사유: '조회 실패'=통신, 그 외=증권사 거부 메시지,
             예 '신용계좌만 조회가능합니다' = 신용 약정 없는 계좌).
       보증금율 구간은 종목 보증금율(응답 stk_assr_rt_nm, 없으면 rate, 둘 다 없으면 60%) 이상 중 가장 낮은 구간."""
    d = _post("kt00012", "/api/dostk/acnt", {"stk_cd": code, "uv": ""})
    if d is None:
        return None, "조회 실패"
    if d.get("return_code") != 0:
        return None, str(d.get("return_msg") or f"return_code={d.get('return_code')}")
    r = _pct(d.get("stk_assr_rt_nm")) or (rate * 100.0 if rate else None) or 60.0
    b = next((x for x in CREDIT_ASSR_BUCKETS if x >= r - 1e-9), None)
    if b is None:
        return 0, f"보증금율 {r:.0f}% — 조회 구간 없음"
    return max(0, _pint(d.get(f"assr_{b}ord_alow_amt"))), f"보증금율 {r:.0f}%(→{b}% 구간)"


# ====================================================
# 💰 총자산 / 주문가능현금 조회
# ====================================================
def fetch_total_assets():
    """추정예탁자산(예수금+주식평가) = 총자산. 실패 시 None"""
    d = _post("kt00018", "/api/dostk/acnt", {"qry_tp": "2", "dmst_stex_tp": "KRX"})
    if not d or d.get("return_code") != 0:
        return None
    return _pint(d.get("prsm_dpst_aset_amt"))


def fetch_stock_totals():
    """kt00018 계좌 합계 {pur: 총매입금액, evlt: 총평가금액}. 실패·합계 필드 누락 시 None.
       보유 목록이 통째로 비어 왔을 때 '진짜 빈 계좌'(둘 다 0)인지 '일시 오류'인지 교차확인용(2026-10-29)."""
    d = _post("kt00018", "/api/dostk/acnt", {"qry_tp": "1", "dmst_stex_tp": "KRX"})
    if not d or d.get("return_code") != 0 or "tot_pur_amt" not in d or "tot_evlt_amt" not in d:
        return None
    return {"pur": _pint(d.get("tot_pur_amt")), "evlt": _pint(d.get("tot_evlt_amt"))}


def fetch_order_cash():
    """미수 없이 현금으로 매수 가능한 금액 = D+2 추정예수금(d2_entra). 실패 시 None.
    HTS '주문가능금액 · 미수불가 100%' 값과 일치한다(실측: HTS 1,501,029 ≈ d2_entra 1,501,079).

    ※ qry_tp 는 반드시 '3'(추정조회)이어야 한다. '2'(일반조회)는 추정예수금을
      계산하지 않아 d1_entra/d2_entra 가 0으로 나온다(이게 값이 안 맞던 원인).
    ⚠️ Nstk_ord_alow_amt(20/40/50/100%종목주문가능금액)는 보유주식 대용(담보)을
       포함한 '증거금 기반 매수여력'이라 현금을 크게 초과한다(예: 56,265,387원).
       이걸로 주문하면 예수금 초과분이 전부 미수가 되므로 절대 매수 한도로 쓰지 않는다.
    d2_entra = 당일 매도대금까지 정산된 뒤의 추정 현금. 이 범위 내 매수는 미수 없음."""
    d = _post("kt00001", "/api/dostk/acnt", {"qry_tp": "3"})
    if not d or d.get("return_code") != 0:
        return None
    return max(0, _pint(d.get("d2_entra")))


def fetch_cash_state():
    """매도대금이 실제 매수 현금으로 잡히는지 판단용 현금·미수·대출 상태(부호 유지). 실패 시 None.
      d1, d2   : D+1/D+2 추정예수금 — 음수면 미정산 매수대금(미수)이 커서 매도대금이 그 상환에 먼저 쓰임
      unpaid   : 현금미수금합계 + D+1/D+2 미수변제소요금
      loan     : 예탁담보대출 + 매도담보대출 + 융자금 + 미상환융자 + 기타대여금 잔고
      d2_buy   : 오늘 매수체결분(D+2 결제) — 매수 지출을 빼고 매도대금 반영 여부를 볼 때 사용"""
    d = _post("kt00001", "/api/dostk/acnt", {"qry_tp": "3"})
    if not d or d.get("return_code") != 0:
        return None
    g = lambda k: _pint(d.get(k))
    return {
        "d1": g("d1_entra"), "d2": g("d2_entra"),
        "unpaid": g("ch_uncla_tot") + g("d1_out_rep_mor") + g("d2_out_rep_mor"),
        "uncla": g("ch_uncla_tot"),     # 실제 발생한 현금미수금(연체 포함)
        "loan": (g("dpst_grntl_remn") + g("sell_grntl_remn") + g("loan_sum")
                 + g("nrpy_loan") + g("etc_loan_tot")),
        "d2_buy": g("d2_buy_exct_amt"),
    }


# ====================================================
# 📊 매도호가 10단계 조회 (ka10004 주식호가요청)
#    실시간 sweep 매수 판단용. 최우선(가장 싼)부터 깊은 순으로 반환.
# ====================================================
def _pabs(v):
    """부호 접두('+70000'/'-2800') 포함 숫자 → 절대값 int (호가/가격용)"""
    try:
        return abs(int(str(v).replace(",", "").replace("+", "").split(".")[0]))
    except (ValueError, TypeError):
        return 0


def _book_levels(data, side):
    """ka10004 응답에서 한쪽 호가 10단계 [(price:int, qty:int), ...] (best→deep).
       side: "sel"(매도, 가격 오름차순) / "buy"(매수, 가격 내림차순). price<=0 단계는 제외."""
    levels = []
    p = _pabs(data.get(f"{side}_fpr_bid"))  # 최우선호가
    q = _pint(data.get(f"{side}_fpr_req"))  # 최우선잔량
    if p > 0:
        levels.append((p, q))
    for n in range(2, 11):                  # 2~10차선
        p = _pabs(data.get(f"{side}_{n}th_pre_bid"))
        q = _pint(data.get(f"{side}_{n}th_pre_req"))
        if p > 0:
            levels.append((p, q))
    return levels


def fetch_ask_book(code):
    """매도호가 10단계를 [(price:int, qty:int), ...] 로 반환 (best→deep, price 오름차순).
       price<=0 단계는 제외. 조회 실패 시 []."""
    data = _post("ka10004", "/api/dostk/mrkcond", {"stk_cd": code})
    if not data or data.get("return_code") != 0:
        return []
    return _book_levels(data, "sel")


def ask_qty_at_or_below(code, limit_price, venue="AL"):
    """매도호가 중 limit_price 이하(포함)에 쌓인 총 잔량과 최우선호가를 반환.
       반환: (avail_qty:int, best_ask:int). 호가 없으면 (0, 0).
       KRX+NXT 통합호가(_AL) 기준 — SOR 주문이 두 거래소를 모두 잡으므로
       감시도 통합으로 본다(2026-08-25. NXT 에만 선 더 싼 매도 누락 방지).
       venue="NX"(2026-11-09): NXT 단독 호가(_NX)만 — 장후 NXT 애프터마켓 주문용(KRX 폴백 없음)."""
    if venue == "NX":
        levels = fetch_ask_book(code + "_NX")
    else:
        levels = fetch_ask_book(code + "_AL")
        if not levels:                      # 통합 조회 실패 → KRX 단독 폴백
            levels = fetch_ask_book(code)
    if not levels:
        return 0, 0
    best_ask = levels[0][0]
    avail = 0
    for price, qty in levels:        # price 오름차순 → limit 초과 시 중단
        if price > limit_price:
            break
        avail += qty
    return avail, best_ask


def fetch_bid_book(code):
    """매수호가 10단계를 [(price:int, qty:int), ...] 로 반환 (best→deep, price 내림차순).
       price<=0 단계는 제외. 조회 실패 시 []. (실시간 sweep 매도 판단용)"""
    data = _post("ka10004", "/api/dostk/mrkcond", {"stk_cd": code})
    if not data or data.get("return_code") != 0:
        return []
    return _book_levels(data, "buy")


def bid_qty_at_or_above(code, limit_price):
    """매수호가 중 limit_price 이상(포함)에 쌓인 총 잔량과 최우선호가를 반환.
       = limit_price 로 지정가 매도 시 '즉시 체결될' 수량.
       반환: (avail_qty:int, best_bid:int). 호가 없으면 (0, 0).
       KRX+NXT 통합호가(_AL) 기준 — SOR 매도가 두 거래소를 모두 잡으므로
       감시도 통합으로 본다(2026-08-25. NXT 에만 선 더 비싼 매수 누락 방지)."""
    levels = fetch_bid_book(code + "_AL")
    if not levels:                      # 통합 조회 실패 → KRX 단독 폴백
        levels = fetch_bid_book(code)
    if not levels:
        return 0, 0
    best_bid = levels[0][0]
    avail = 0
    for price, qty in levels:        # price 내림차순 → limit 미만 시 중단
        if price < limit_price:
            break
        avail += qty
    return avail, best_bid


def fetch_book(code):
    """매수·매도 호가 10단계를 1회 조회로 → (bids, asks). 조회 실패 시 None.
       KRX+NXT 통합(_AL) 우선, 실패 시 KRX 단독 폴백.
       '호가 없음([])' 과 '조회 실패(None)' 를 구분 — 상한가 잠김(매도호가 0) 판정용."""
    for stk in (code + "_AL", code):
        data = _post("ka10004", "/api/dostk/mrkcond", {"stk_cd": stk})
        if data and data.get("return_code") == 0:
            return _book_levels(data, "buy"), _book_levels(data, "sel")
    return None


def fetch_krx_close(code, today=None):
    """오늘 KRX 정규장 종가(15:30 종가 단일가) = ka10080 1분봉 중 {오늘}153000 봉의 종가. 실패 시 0.
       ※ 장후엔 ka10001·ka10081·ka10086·KIS 현재가가 모두 KRX 애프터마켓(16:00~20:00) 체결가로 바뀌어
         정규장 종가가 아니다(2026-11-09 실측: 프로텍 15:30 봉 48,700 vs 17시 현재가 47,900 — 15:30 봉은
         11-06 기준가와도 일치 확인). 15:30 봉이 없으면(종가 체결 없음) 오늘 09:00~15:30 마지막 봉 종가.
       (NXT 애프터 신용매수 '오늘 종가 대비 -2%' 기준 · 장후 알림 '오늘 종가 대비 등락률', 2026-11-09)"""
    today = today or datetime.datetime.now().strftime("%Y%m%d")
    close_hms = krx_close_time(today).strftime("%H%M%S")      # 평소 153000, 수능일 163000
    open_hms = krx_open_time(today).strftime("%H%M%S")        # 평소 090000, 수능일 100000(장전 시간외 09:30 봉 제외)
    data = _post("ka10080", "/api/dostk/chart", {"stk_cd": code, "tic_scope": "1", "upd_stkpc_tp": "1"})
    if not data or data.get("return_code") != 0:
        return 0
    last = None
    for r in data.get("stk_min_pole_chart_qry") or []:
        tm = str(r.get("cntr_tm") or "")
        if not tm.startswith(today):
            continue
        hms = tm[8:14]
        if hms == close_hms:
            return _pabs(r.get("cur_prc"))
        if open_hms <= hms < close_hms and (last is None or hms > last[0]):
            last = (hms, _pabs(r.get("cur_prc")))
    return last[1] if last else 0


_close_cache = {"date": "", "px": {}}


def krx_close_cached(code, today=None):
    """fetch_krx_close 를 종목당 하루 1회만 조회(프로세스 내 캐시). 그날 KRX 마감(+30초) 전엔 조회하지 않고 0."""
    now = datetime.datetime.now()
    today = today or now.strftime("%Y%m%d")
    ct = krx_close_time(today)
    if now.strftime("%Y%m%d") == today and now.time() < datetime.time(ct.hour, ct.minute, 30):
        return 0
    if _close_cache["date"] != today:
        _close_cache.update(date=today, px={})
    px = _close_cache["px"].get(code)
    if not px:
        px = fetch_krx_close(code, today)
        if px > 0:
            _close_cache["px"][code] = px
    return px or 0


def close_change_text(cur, close):
    """장후 알림용 '오늘 종가 대비' 문구. close 없으면 빈 문자열."""
    if not close or close <= 0 or not cur:
        return ""
    return f"오늘 종가 {close:,}원 대비 {(cur - close) / close * 100:+.2f}%"


def fetch_quotes_multi(codes, suffix="_NX", chunk=100):
    """여러 종목 현재가 묶음 조회(ka10095 관심종목정보, '|' 구분 최대 chunk 개). (2026-11-11)
       반환 {code6: {"cur": 현재가, "base": 기준가(전일종가), "qty": 거래량}} — 실패한 묶음은 빠짐."""
    out = {}
    codes = [c for c in codes if c]
    for i in range(0, len(codes), chunk):
        d = _post("ka10095", "/api/dostk/stkinfo", {"stk_cd": "|".join(c + suffix for c in codes[i:i + chunk])})
        for r in (d or {}).get("atn_stk_infr") or []:
            c = _code6(str(r.get("stk_cd", "")).replace(suffix, ""))
            if c:
                out[c] = {"cur": _pabs(r.get("cur_prc")), "base": _pabs(r.get("base_pric")),
                          "qty": _pint(str(r.get("trde_qty", "0")).replace("+", "").replace("-", "")),
                          "tm": str(r.get("cntr_tm") or "").strip()}    # 마지막 체결 시각 HHMMSS
        time.sleep(0.25)
    return out


def fetch_upper_limit(code):
    """당일 상한가(ka10001 upl_pric, KRX 기준, 원). 조회 실패/미제공 시 0."""
    data = _post("ka10001", "/api/dostk/stkinfo", {"stk_cd": code})
    if not data or data.get("return_code") != 0:
        return 0
    return _pabs(data.get("upl_pric"))


# ====================================================
# 📋 미체결 매수 주문 조회 (ka10075, trde_tp=2 매수)
# ====================================================
def fetch_open_buy_orders(code, strict=False):
    """반환: list of {order_no, qty, remaining_qty, price}. 조회 실패 시 [] — strict=True 면 None(2026-11-20:
       일시 매수정지 취소가 '조회 실패'를 '미체결 없음'으로 오판해 주문 추적을 지우지 않도록)."""
    body = {
        "all_stk_tp": "1",   # 종목 지정
        "trde_tp":    "2",   # 매수
        "stk_cd":     code,
        "stex_tp":    "0",
    }
    data = _post("ka10075", "/api/dostk/acnt", body)
    if not data or data.get("return_code") != 0:
        return None if strict else []
    orders = []
    for item in data.get("oso", []):
        remaining = _pint(item.get("oso_qty"))
        if remaining <= 0:
            continue
        if "매수" not in item.get("io_tp_nm", ""):
            continue
        orders.append({
            "order_no":      item.get("ord_no", ""),
            "qty":           _pint(item.get("ord_qty")),
            "remaining_qty": remaining,
            "price":         _pint(item.get("ord_pric")),
        })
    return orders


# ====================================================
# ❌ 주문 취소
#    loan_dt 있으면 신용/담보 취소(kt10009), 없으면 현금 취소(kt10003)
# ====================================================
def cancel_order(order_no, code, qty, loan_dt="", credit=False, stex=None):
    """반환: True(성공) / False(실패).
       원주문이 KRX/SOR 어느 쪽이든 취소되도록 KRX → SOR 순으로 시도한다
       (정규장 sweep 이 SOR 주문을 내므로, 2026-08-25). 첫 시도 성공 시 종료.
       credit=True(신용매수 주문, 2026-11-09) 또는 loan_dt 있음 → 신용 취소(kt10009) 먼저.
       (2026-11-09) 첫 경로가 모두 실패하면 반대 경로(현금↔신용)로도 시도 — 대출일 없는 신용 트랜치 매도주문 등
       주문 종류를 잘못 기억해도 취소가 막히지 않게.
       stex="NXT"(2026-11-09, NXT 애프터 주문) → 그 거래소를 먼저 시도."""
    apis = [("kt10003", "/api/dostk/ordr"), ("kt10009", "/api/dostk/crdordr")]
    if loan_dt or credit:
        apis.reverse()
    sts = [stex] + [x for x in ("KRX", "SOR") if x != stex] if stex else ["KRX", "SOR"]
    for api_id, path in apis:
        for st in sts:
            body = {
                "dmst_stex_tp": st,
                "orig_ord_no":  order_no,
                "stk_cd":       code,
                "cncl_qty":     "0",     # 전량취소
            }
            data = _post(api_id, path, body)
            if data is not None and data.get("return_code") == 0:
                return True
    return False


# ====================================================
# ✏️ 주문 가격 정정
#    loan_dt 있으면 신용/담보 정정(kt10008), 없으면 현금 정정(kt10002)
# ====================================================
def amend_sell_order(order_no, code, new_price, loan_dt=""):
    """반환: True(성공) / False(실패)"""
    body = {
        "dmst_stex_tp": "KRX",
        "orig_ord_no":  order_no,
        "stk_cd":       code,
        "mdfy_qty":     "0",           # 잔량 전부 정정
        "mdfy_uv":      str(new_price),
        "mdfy_cond_uv": "",
    }
    if loan_dt:
        data = _post("kt10008", "/api/dostk/crdordr", body)
    else:
        data = _post("kt10002", "/api/dostk/ordr", body)
    return data is not None and data.get("return_code") == 0


# ====================================================
# 📋 미체결 매도 주문 조회 (ka10075)
# ====================================================
def fetch_open_sell_orders(code, strict=False):
    """
    반환: list of {
        "order_no", "qty", "remaining_qty", "price", "loan_dt"
    }
    """
    body = {
        "all_stk_tp": "1",   # 종목 지정
        "trde_tp":    "1",   # 매도
        "stk_cd":     code,  # 6자리 (접두어 없음)
        "stex_tp":    "0",   # 통합
    }
    data = _post("ka10075", "/api/dostk/acnt", body)
    if not data or data.get("return_code") != 0:
        return None if strict else []        # (2026-11-23) strict: 조회 실패를 '미체결 없음'으로 오판하지 않게

    orders = []
    for item in data.get("oso", []):
        remaining = _pint(item.get("oso_qty"))
        if remaining <= 0:
            continue
        io_tp = item.get("io_tp_nm", "")
        if "매도" not in io_tp:
            continue
        orders.append({
            "order_no":      item.get("ord_no", ""),
            "qty":           _pint(item.get("ord_qty")),
            "remaining_qty": remaining,
            "price":         _pint(item.get("ord_pric")),
            "loan_dt":       "",   # ka10075 응답에 대출일 미포함 → 저장된 값 사용
        })
    return orders


def _post_pages(api_id, body, list_key):
    """계좌 조회 연속조회(cont-yn/next-key) 전 페이지의 list_key 배열을 이어 붙여 반환.
       8005(토큰 무효) 1회 복구·429(유량) 2회 재시도. 한 페이지라도 실패하면 None
       (부분 목록으로 판정을 틀리게 하지 않도록 — 호출부는 fail-closed)."""
    rows = []
    cont_yn, next_key = "N", ""
    auth_retried, rl_retry = False, 0
    while True:
        headers = _headers(api_id)
        headers["cont-yn"]  = cont_yn
        headers["next-key"] = next_key
        try:
            res = requests.post(KIWOOM_URL_BASE + "/api/dostk/acnt", headers=headers,
                                json=body, timeout=5)
        except Exception as e:
            print(f"   ❌ API 오류 [{api_id}]: {e}")
            return None
        if res.status_code == 429 and rl_retry < 2:
            rl_retry += 1
            time.sleep(0.35)             # 유량 윈도(1초) 회복 대기 후 같은 페이지 재시도
            continue
        if res.status_code != 200:
            print(f"   ❌ API HTTP 실패 [{api_id}]: {res.status_code} → {res.text[:200]}")
            return None
        try:
            data = res.json()
        except ValueError:               # 200 인데 빈/비JSON 본문(게이트웨이 오류 등) → 실패로 처리
            print(f"   ❌ [{api_id}] 응답 파싱 실패 → {res.text[:200]}")
            return None
        if data.get("return_code", 0) != 0:
            if data.get("return_code") == 3 and not auth_retried:
                auth_retried = True
                print(f"   🔄 [{api_id}] 인증실패(8005) → 토큰 복구 후 재시도")
                kiwoom_auth.refresh_after_auth_fail()
                continue
            print(f"   ❌ [{api_id}] return_code={data.get('return_code')} msg={data.get('return_msg','')}")
            return None
        rows.extend(data.get(list_key, []) or [])
        rl_retry = 0
        if res.headers.get("cont-yn") == "Y" and res.headers.get("next-key"):
            cont_yn, next_key = "Y", res.headers.get("next-key")
            time.sleep(0.25)   # 페이지 간 간격 — 유량(5req/s) 보호
            continue
        return rows


def _code6(raw_cd):
    """'A005930' 처럼 접두어 1자리 붙은 7자리 코드 → 6자리."""
    raw_cd = str(raw_cd or "").strip()
    return raw_cd[1:] if (len(raw_cd) == 7 and raw_cd[0].isalpha()) else raw_cd


# ====================================================
# 📜 당일 매도 체결 집계 (ka10076 체결요청, 통합=KRX+NXT·SOR 포함)
# ====================================================
def fetch_today_sell_fills():
    """당일 매도 체결을 종목별로 합산: {code6: {"qty": 체결수량, "amt": Σ체결가×수량,
       "cost": Σ(당일매매수수료+당일매매세금)}}. 자동(손절·청산·교체매도)·수기 매도 모두 포함.
       ※ cntr_pric 는 주문별 평균 체결가. 연속조회로 전 페이지 수집,
         한 페이지라도 실패하면 None(부분 집계로 매도평균을 틀리게 잡지 않도록)."""
    rows = _post_pages("ka10076", {"stk_cd": "", "qry_tp": "0", "sell_tp": "1",
                                   "ord_no": "", "stex_tp": "0"}, "cntr")
    if rows is None:
        return None
    fills = {}
    for item in rows:
        if "매도" not in item.get("io_tp_nm", ""):
            continue
        code = _code6(item.get("stk_cd"))
        qty, px = _pint(item.get("cntr_qty")), _pabs(item.get("cntr_pric"))
        if not code or qty <= 0 or px <= 0:
            continue
        f = fills.setdefault(code, {"qty": 0, "amt": 0, "cost": 0})
        f["qty"]  += qty
        f["amt"]  += qty * px
        f["cost"] += _pint(item.get("tdy_trde_cmsn")) + _pint(item.get("tdy_trde_tax"))
    return fills


# ====================================================
# 🗓️ 일자별 매수 체결 종목 (kt00007 계좌별주문체결내역상세, KRX+NXT+SOR 전체)
# ====================================================
def recent_trading_days(n, today=None):
    """today(YYYYMMDD, 기본 오늘)부터 거슬러 올라간 최근 n 거래일 [오늘, D-1, D-2, …] — 주말·KRX_HOLIDAYS 제외.
       today 가 휴장일이면 그 날은 빠지고 직전 거래일부터 센다."""
    d = datetime.datetime.strptime(today, "%Y%m%d") if today else datetime.datetime.now()
    out = []
    while len(out) < n:
        if is_trading_day(d):
            out.append(d.strftime("%Y%m%d"))
        d -= datetime.timedelta(days=1)
    return out


def fetch_buy_codes_on(ord_dt):
    """주문일자 ord_dt(YYYYMMDD)에 매수 체결이 1주라도 있었던 종목코드(6자리) 집합.
       자동·수기·현금·신용 매수 모두 포함(kt00007 체결내역만·매수·주식).
       ※ kt00015 위탁종합거래내역의 거래일자는 결제일(D+2)이라 어제·오늘 매수가 빠지므로 쓰지 않는다.
       조회 실패 시 None."""
    rows = _post_pages("kt00007", {"ord_dt": ord_dt, "qry_tp": "4", "stk_bond_tp": "1", "sell_tp": "2",
                                   "stk_cd": "", "fr_ord_no": "", "dmst_stex_tp": "%"},
                       "acnt_ord_cntr_prps_dtl")
    if rows is None:
        return None
    return {_code6(it.get("stk_cd")) for it in rows
            if "매수" in it.get("io_tp_nm", "") and _pint(it.get("cntr_qty")) > 0
            and _code6(it.get("stk_cd"))}


# ====================================================
# 🧮 점수 → 목표 보유 금액
# ====================================================
SELL_KEEP_TABLE = [
    (0.25,  0),           # score < 0.25 → 전량매도
    (0.30,  5_000_000),   # score < 0.30 → 500만원 보유
    (0.35,  10_000_000),  # score < 0.35 → 1000만원 보유
    (0.40,  20_000_000),  # score < 0.40 → 2000만원 보유
]


def get_keep_amount(total_score):
    """총점 → 매입금액 기준 남길 목표 금액 (None = 매도 불필요)"""
    for threshold, keep in SELL_KEEP_TABLE:
        if total_score < threshold:
            return keep
    return None


# ====================================================
# 🚀 자동 매도 실행
#    현금/담보 포지션을 분리해 각각 별도 주문
#    담보 포지션을 우선 매도 (이자 절감)
# ====================================================
def auto_sell(code, stock_name, total_score, curr_price, prev_open_orders=None, keep_override=None):
    """
    반환 dict:
      status        : "ordered" | "already_pending" | "skipped" | "failed"
      msg           : 텔레그램/로그용 메시지 (already_pending 시 None)
      placed_orders : [{"order_no", "qty", "price", "order_type", "loan_dt"}, ...]
      keep_label    : "전량매도" | "N만원 보유"

    prev_open_orders: 레벨 변경 시 취소할 이전 주문 목록 (last_scores에서 전달)
    """
    # keep_override 가 주어지면(B 전략 등) 티어 재계산 대신 그 값을 사용 (0=전량)
    keep_amount = keep_override if keep_override is not None else get_keep_amount(total_score)
    if keep_amount is None:
        return None  # 매도 불필요

    # ── 정규장 시간(평일 09:00~15:30, 수능일 10:00~16:30) 외에는 본주문/취소 없이 체크만 ──────
    #    sell_level을 진행시키지 않고 대기 → 정규장 개장 후 사이클에서 실제 주문
    if not is_market_open():
        keep_label = "전량매도" if keep_amount == 0 else f"{keep_amount // 10_000:,}만원 보유"
        return {
            "status": "market_closed",
            "code":   code,
            "name":   stock_name,
            "msg":    (f"⏸️ 정규장 시간 외 — 매도 대기\n{stock_name}({code})  [{keep_label}]\n"
                       f"{krx_hours_text()} 정규장에 주문 실행"),
        }

    # ── 레벨 변경 시 이전 주문 취소 ───────────────────────────────────────
    cancelled_by_loan = {}
    cancel_lines = []
    for o in (prev_open_orders or []):
        ok = cancel_order(o["order_no"], code, o["qty"], o.get("loan_dt", ""))
        icon = "✅" if ok else "❌"
        cancel_lines.append(
            f"  {icon} 기존주문취소 {o['qty']}주×{o['price']:,}원"
        )
        if ok:
            loan = o.get("loan_dt", "")
            cancelled_by_loan[loan] = cancelled_by_loan.get(loan, 0) + o["qty"]

    all_holdings = fetch_stock_holdings(code)
    if not all_holdings:
        msg = f"📭 자동매도 건너뜀\n{stock_name}({code})\n보유 잔고 없음"
        if cancel_lines:
            msg += "\n" + "\n".join(cancel_lines)
        return {"status": "skipped", "code": code, "name": stock_name, "msg": msg}

    total_purchase_amt = sum(h["purchase_amount"] for h in all_holdings)
    if keep_amount > 0 and total_purchase_amt <= keep_amount:
        msg = (f"📭 자동매도 건너뜀\n{stock_name}({code})\n"
               f"이미 목표 이하 보유 ({total_purchase_amt:,.0f}원)")
        if cancel_lines:
            msg += "\n" + "\n".join(cancel_lines)
        return {"status": "skipped", "code": code, "name": stock_name, "msg": msg}

    keep_label = "전량매도" if keep_amount == 0 else f"{keep_amount // 10_000:,}만원 보유"

    # 담보(신용) 포지션 먼저, 이후 현금 순으로 매도
    sorted_holdings = sorted(all_holdings, key=lambda h: (not bool(h["loan_dt"]), h["loan_dt"]))

    remaining_to_sell = total_purchase_amt - keep_amount
    placed_orders = []
    failed_msgs   = []

    for h in sorted_holdings:
        if remaining_to_sell <= 0:
            break

        avg_p = h["avg_buy_price"]
        avail = h["sell_possible_qty"] + cancelled_by_loan.get(h["loan_dt"], 0)
        if avg_p <= 0 or avail <= 0:
            continue

        sell_qty = avail if keep_amount == 0 else min(math.ceil(remaining_to_sell / avg_p), avail)
        if sell_qty <= 0:
            continue

        result = place_sell_order(code, sell_qty, curr_price, h["loan_dt"], h.get("crd_type", "00"))
        if result and result.get("return_code") == 0:
            order_no = result.get("ord_no", "?")
            placed_orders.append({
                "order_no":   order_no,
                "qty":        sell_qty,
                "price":      curr_price,
                "order_type": h["order_type"],
                "loan_dt":    h["loan_dt"],
                "crd_type":   h.get("crd_type", "00"),
            })
            remaining_to_sell -= sell_qty * avg_p
        else:
            err = result.get("return_msg", "응답 없음") if result else "응답 없음"
            # 800033: 담보설정 종목 매도 불가 — REST API 미지원
            if result and "800033" in str(err):
                failed_msgs.append(f"[담보설정] HTS 대출매도상환 화면에서 직접 매도 필요")
            else:
                failed_msgs.append(f"[{h['order_type']}] {err}")

    cancel_block = ("\n" + "\n".join(cancel_lines)) if cancel_lines else ""

    # 담보설정 에러 여부 확인
    is_collateral_blocked = any("담보설정" in m for m in failed_msgs)

    if not placed_orders:
        total_locked = sum(h["qty"] - h["sell_possible_qty"] for h in all_holdings)
        if total_locked > 0 and not failed_msgs:
            return {"status": "already_pending", "code": code, "name": stock_name,
                    "msg": None, "placed_orders": []}

        err_detail = " / ".join(failed_msgs) if failed_msgs else "응답 없음"
        if is_collateral_blocked:
            return {
                "status": "collateral_blocked",
                "code":   code,
                "name":   stock_name,
                "msg":    (f"⚠️ 담보대출 종목 자동매도 불가\n{stock_name}({code})\n"
                           f"키움 HTS > 대출매도상환 화면에서 직접 매도하세요{cancel_block}"),
            }
        return {"status": "failed", "code": code, "name": stock_name,
                "msg": f"❌ 자동매도 실패\n{stock_name}({code})\n{err_detail}{cancel_block}"}

    order_lines = "\n".join(
        f"  [{o['order_type']}] {o['qty']}주 × {o['price']:,}원  주문번호: {o['order_no']}"
        for o in placed_orders
    )
    msg = f"📤 매도 주문 접수\n{stock_name}({code})  [{keep_label}]\n{order_lines}{cancel_block}"
    if failed_msgs:
        msg += "\n⚠️ 일부 실패: " + " / ".join(failed_msgs)

    return {
        "status":        "ordered",
        "code":          code,
        "name":          stock_name,
        "msg":           msg,
        "placed_orders": placed_orders,
        "keep_label":    keep_label,
    }