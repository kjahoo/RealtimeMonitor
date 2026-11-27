import os
import sys
import gc
import time
import json
import pickle
import warnings
import pandas as pd
import numpy as np
import tensorflow as tf
import shutil  # 파일 백업용
from datetime import datetime
from tensorflow.keras.models import load_model

# ====== [환경설정] ======
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'
warnings.filterwarnings("ignore")

# GPU 설정 (기존 코드 유지)
gpus = tf.config.experimental.list_physical_devices('GPU')
if gpus:
    try:
        for gpu in gpus: tf.config.experimental.set_memory_growth(gpu, True)
        print(f"✅ GPU 가속 활성화됨: {len(gpus)}개")
    except RuntimeError as e:
        print(e)

# 모듈 불러오기
from config import secrets
from kis_api import auth, inquiry, indicators, kiwoom_trading as kt
from kis_api import kiwoom_inquiry  # 장후 알림 현재가: 통합(SOR) 시세

# ====== 설정 변수 (사용자 수정 영역) ======
# [변경 전]
# DATA_DIR = r"G:\내 드라이브\ST Project\Data"

# [변경 후] 로컬 경로로 수정
DATA_DIR = r"C:\Projects\RealtimeMonitor\Data\Stock"
MODEL_DIR = secrets.V3_MODEL_DIR  # secrets.py에 설정된 모델 경로

# V3 모델 설정 (기존 값 유지)
MODEL_SETTINGS = {
    "target1": {"lb": 65, "thr": 0.5256, "weight": 0.1775},
    "target5": {"lb": 55, "thr": 0.6484, "weight": 0.3639},
    "target20": {"lb": 95, "thr": 0.9197, "weight": 0.4586},
    "drop1": {"lb": 80, "thr": 0.4018, "weight": 0.2544},
    "drop5": {"lb": 85, "thr": 0.5041, "weight": 0.3376},
    "drop20": {"lb": 85, "thr": 0.5723, "weight": 0.4079}
}

V3_FEATURES = [
    'change_pct', 'volume_ratio', 'vol_power',
    'prog_net_ratio', 'prog_ratio_vol',
    'disparity_5', 'disparity_20',
    'rsi', 'bb_p', 'bb_w', 'adx',
    'kospi_change', 'kosdaq_change'
]


# 점수 구간(tier) 반환 — None이면 진입선(0.60) 미만 (알림 재발송 트리거용)
# 0.6 이상부터 매수권장 알림, 0.9=고확신. 0.60 미만은 알림 없음
def get_score_tier(score):
    if score >= 0.9: return 0.9
    elif score >= 0.8: return 0.8
    elif score >= 0.7: return 0.7
    elif score >= 0.6: return 0.6
    return None


# 매수 추천 라벨 — 1안(현재): 진입 0.60, 구간별 5%씩, 상한 25%
#   0.6~0.7→5% · 0.7~0.8→10% · 0.8~0.9→15% · 0.9~1.0→20% · ≥1.0→25%
def get_buy_label(score, kind="당일신규"):
    """kind: 당일신규 | 직전비중증가 | 직전비중감소 | 재진입 — 알림 사유 구분(2026-08-25)."""
    if score >= 1.00:   alloc = 25
    elif score >= 0.90: alloc = 20
    elif score >= 0.80: alloc = 15
    elif score >= 0.70: alloc = 10
    else:               alloc = 5    # 0.60~0.70
    return f"[{kind}-{alloc}%매수추천]"


# 텔레그램 알림
def send_telegram(msg):
    if not secrets.TELEGRAM_BOT_TOKEN: return
    try:
        import requests
        url = f"https://api.telegram.org/bot{secrets.TELEGRAM_BOT_TOKEN}/sendMessage"
        for chat_id in secrets.TELEGRAM_NOTIFY_IDS:
            requests.post(url, data={"chat_id": chat_id, "text": msg}, timeout=3)
    except Exception as e:
        print(f"⚠️ 텔레그램 전송 실패: {e}")


# ====== 모델 로드 함수 ======
def load_v3_models():
    models = {}
    print(f"\n📂 모델 로드 중... ({MODEL_DIR})")

    if not os.path.exists(MODEL_DIR):
        print(f"❌ 모델 경로가 없습니다. secrets.py를 확인하세요.")
        return {}, 0

    max_lb = 0
    for name, settings in MODEL_SETTINGS.items():
        model_path = os.path.join(MODEL_DIR, f"{name}_lstm_v3.h5")
        scaler_path = os.path.join(MODEL_DIR, f"{name}_lstm_v3.scaler")

        if os.path.exists(model_path) and os.path.exists(scaler_path):
            try:
                model = load_model(model_path)
                # 추론 속도 향상을 위한 컴파일
                model.make_predict_function()

                with open(scaler_path, 'rb') as f:
                    scaler = pickle.load(f)

                models[name] = {
                    "model": model, "scaler": scaler,
                    "lookback": settings['lb'], "threshold": settings['thr'],
                    "weight": settings['weight'],
                    "type": "surge" if "target" in name else "drop"
                }
                if settings['lb'] > max_lb: max_lb = settings['lb']
                print(f"   ✅ {name} 로드 완료 (LB:{settings['lb']})")
            except Exception as e:
                print(f"   ⚠️ {name} 로드 실패: {e}")
        else:
            print(f"   ℹ️ {name} 파일 없음")

    return models, max_lb


# [수정] main_stock.py 및 main_etf.py의 process_stock 함수

# 저장할 30개 컬럼 순서 (Reset 도구와 동일하게 맞춤)
FINAL_COLUMNS = [
    'date', 'code', 'name', 'open', 'high', 'low', 'close', 'volume',
    'change_pct', 'kospi_change', 'kosdaq_change',
    'prog_net_qty', 'prog_ratio_vol',
    'ma5', 'ma20', 'ma60',
    'disparity_5', 'disparity_20', 'disparity_60',
    'volume_ratio', 'vol_power',
    'bb_w', 'bb_p', 'rsi', 'adx',
    'target1', 'target5', 'target20',
    'prog_net_ratio', 'bb_pos'
]


def process_stock(file_path, code, target_date, k_val, kq_val, models, max_lb, persist=True):
    """persist=False(장후): 일봉 CSV 는 정규장 기준 보존 — 오늘 행은 메모리에서만 계산하고 저장하지 않는다."""
    # 저장 지점 이중 가드(2026-11-09): 메인 루프 휴장 가드와 별개로, 비거래일(주말·KRX_HOLIDAYS) 날짜의
    #   오늘 행은 일봉 CSV 에 절대 저장하지 않는다(휴장일 시세 = 직전 거래일 값 복제 → 일봉 오염).
    if not kt.is_daily_row_date(target_date):
        return None
    try:
        # 1. 파일 읽기
        df = pd.read_csv(file_path, encoding='utf-8-sig', dtype={'code': str, 'name': str})
        df['date'] = pd.to_datetime(df['date'], errors='coerce').dt.normalize()
        df = df.dropna(subset=['date'])
        stock_name = df['name'].iloc[0] if 'name' in df.columns else ""

        # 2. 실시간 데이터 수집
        rt = inquiry.fetch_realtime_price(code)
        if not rt: return None
        curr = inquiry.safe_int(rt.get("stck_prpr"))
        oprc = inquiry.safe_int(rt.get("stck_oprc"))
        if oprc == 0: oprc = curr
        vol = inquiry.safe_int(rt.get("acml_vol"))
        if vol == 0: return None  # 거래량 0이면 패스

        # 3. 프로그램 매매 정보
        prog = inquiry.fetch_program_today(code, target_date.strftime('%Y%m%d'))
        p_net, p_ratio = 0, 0.0
        if prog:
            p_net = inquiry.safe_int(prog.get("whol_smtn_ntby_qty"))
            p_tot = inquiry.safe_int(prog.get("acml_vol"))
            if p_tot > 0:
                p_ratio = round((inquiry.safe_int(prog.get("whol_smtn_shnu_vol")) + inquiry.safe_int(
                    prog.get("whol_smtn_seln_vol"))) / p_tot, 4)

        # 4. 오늘 데이터 행 생성 (30개 컬럼 요소 포함)
        today_row = {
            "date": target_date, "code": code, "name": stock_name,
            "open": oprc, "high": inquiry.safe_int(rt.get("stck_hgpr")), "low": inquiry.safe_int(rt.get("stck_lwpr")),
            "close": curr, "volume": vol,
            "change_pct": indicators.today_change_pct(rt, curr, df, target_date),  # 전일종가 대비(학습과 동일)
            "kospi_change": k_val, "kosdaq_change": kq_val,
            "prog_net_qty": p_net, "prog_ratio_vol": p_ratio
        }

        # 5. 합치기
        df = pd.concat([df[df['date'] != target_date], pd.DataFrame([today_row])]).sort_values('date').reset_index(
            drop=True)

        # 6. 기술적 지표 계산 (V3 기본)
        df = indicators.calculate_indicators_v3_save(df)

        # 7. [추가] V3 함수에 없는 나머지 컬럼 수동 계산 (Reset 파일과 동기화)
        if 'ma60' not in df.columns: df['ma60'] = df['close'].rolling(window=60).mean()
        if 'disparity_60' not in df.columns: df['disparity_60'] = (df['close'] / df['ma60'] - 1).fillna(0)
        if 'bb_pos' not in df.columns: df['bb_pos'] = 0.0  # 일단 0으로 처리
        df = indicators.fill_prog_net_ratio(df)   # 오늘 행 포함(기존: 열 존재 시 건너뛰어 오늘 행 0)

        # Target (실시간 봇에서는 미래를 알 수 없으므로 0으로 둠)
        for t in ['target1', 'target5', 'target20']:
            if t not in df.columns: df[t] = 0.0

        # 결측치 채우기 (date 컬럼 제외)
        _non_date = [c for c in df.columns if c != 'date']
        df[_non_date] = df[_non_date].fillna(0)

        # 8. [핵심] 컬럼 순서 강제 적용 (30개)
        for col in FINAL_COLUMNS:
            if col not in df.columns: df[col] = 0
        df = df[FINAL_COLUMNS]  # 순서 재배열

        # 저장 전 date: YYYY-MM-DD, code: 6자리 문자열 통일
        df['date'] = pd.to_datetime(df['date'], errors='coerce').dt.strftime('%Y-%m-%d')
        df['code'] = df['code'].astype(str).apply(lambda x: x.split('.')[0].zfill(6))
        df = df.dropna(subset=['date'])

        # 9. [수정] 안전한 저장 (Atomic Write) — 장후(persist=False)는 저장 생략
        temp_file_path = file_path + ".tmp"

        if persist:
            try:
                # 1) 임시 파일에 먼저 저장
                df.to_csv(temp_file_path, index=False, encoding='utf-8-sig')

                # 2) 임시 파일이 정상적으로 생성되었는지 확인 후 원본과 교체
                if os.path.exists(temp_file_path):
                    os.replace(temp_file_path, file_path)
            except Exception as save_err:
                print(f"   ❌ 파일 저장 중 오류 발생 ({code}): {save_err}")
                # 저장 실패 시 임시 파일 삭제 시도 (청소)
                if os.path.exists(temp_file_path):
                    os.remove(temp_file_path)
                return None  # 저장 실패 시 None 반환하여 진행 막음

        # 10. 예측 진행
        if len(df) < max_lb: return None

        # 최근 20일 일평균 거래대금 10억 미만 제외
        avg_trade_val = (df['close'] * df['volume']).tail(20).mean()
        if avg_trade_val < 1_000_000_000:
            return None

        s_sum, d_sum = 0.0, 0.0
        s_hits, d_hits = 0, 0
        results = {}

        for model_name, info in models.items():
            lb = info['lookback']
            # 학습 때 썼던 Feature만 뽑아서 예측에 사용
            window = df.iloc[-lb:][V3_FEATURES].values
            win_scaled = info['scaler'].transform(window).reshape(1, lb, len(V3_FEATURES))
            tensor_input = tf.convert_to_tensor(win_scaled, dtype=tf.float32)
            prob = float(info['model'](tensor_input, training=False)[0, 0])

            results[model_name] = round(prob, 4)
            if prob > info['threshold']:
                if info['type'] == "surge":
                    s_sum += prob * info['weight'];
                    s_hits += 1
                else:
                    d_sum += prob * info['weight'];
                    d_hits += 1

        return {
            "code": code, "name": stock_name,
            "close_price": curr, "market_cap": inquiry.fetch_market_cap(code),
            "score_total": round(s_sum - d_sum, 4),
            "net_hits": s_hits - d_hits, "surge_hits": s_hits, "drop_hits": d_hits,
            **results
        }
    except Exception as e:
        # print(f"Error {code}: {e}") # 디버깅용
        return None


# ====== 결과 저장 및 백업 ======
def results_file_name(date_str, is_stock=True, after=False):
    """장후(after=True) 점수는 정규장 Stock_V3 를 덮어쓰지 않도록 별도 파일에 기록.
       (*_Stock_V3.csv 글롭·정규식에 걸리지 않는 이름 — sell_strategy_b backfill 등 정규장 기준 유지)"""
    type_str = "Stock" if is_stock else "ETF"
    return f"{date_str}_{type_str}_V3_AfterMkt.csv" if after else f"{date_str}_{type_str}_V3.csv"


def save_and_backup_results(results, date_str, is_stock=True, after=False):
    if not results: return

    df = pd.DataFrame(results)

    # 컬럼 순서 지정 (보내주신 파일 기준)
    columns_order = [
        'code', 'name', 'close_price', 'market_cap', 'score_total',
        'net_hits', 'surge_hits', 'drop_hits', 'time',
        'target1', 'target5', 'target20', 'drop1', 'drop5', 'drop20'
    ]

    # 파일명 결정
    file_name = results_file_name(date_str, is_stock, after)

    local_path = os.path.join(secrets.LOCAL_DATA_PATH, file_name)
    backup_path = os.path.join(secrets.BACKUP_PATH, file_name)

    # 디스크 파일과 병합 — Search_Stock_V3/Update_Promising이 쓴 행을 지우지 않도록
    # code별로 'time'(HH:MM:SS)이 더 늦은 행을 채택 (외부 갱신이 더 최신이면 그쪽 유지)
    df = df.astype(str)
    try:
        if os.path.exists(local_path):
            df_disk = pd.read_csv(local_path, encoding='utf-8-sig', dtype=str, on_bad_lines='skip')
            df = pd.concat([df_disk, df], ignore_index=True)
    except Exception as e:
        print(f"⚠️ 기존 결과 병합 실패 (메모리 결과만 저장): {e}")

    df['code'] = df['code'].astype(str).str.split('.').str[0].str.zfill(6)
    if 'time' not in df.columns: df['time'] = ''
    df['time'] = df['time'].fillna('')
    # HH:MM:SS 문자열은 사전순 정렬 = 시간순 정렬
    df = df.sort_values('time', kind='stable').drop_duplicates(subset='code', keep='last')

    # 정렬: Total Score(score_total) 높은 순
    if 'score_total' in df.columns:
        df['_score'] = pd.to_numeric(df['score_total'], errors='coerce').fillna(0)
        df = df.sort_values(by='_score', ascending=False).drop(columns='_score')

    # 없는 컬럼은 0이나 공백으로 채움 (안전장치)
    for col in columns_order:
        if col not in df.columns:
            df[col] = 0

    # 최종 데이터프레임 완성
    df_final = df[columns_order]

    try:
        # 원자적 저장 (temp + os.replace) — 다른 프로세스가 읽는 중 깨진 파일 방지
        tmp_path = local_path + ".tmp"
        df_final.to_csv(tmp_path, index=False, encoding='utf-8-sig')
        os.replace(tmp_path, local_path)
    except Exception as e:
        print(f"⚠️ 저장 실패: {e}")
        return

    try:
        os.makedirs(secrets.BACKUP_PATH, exist_ok=True)
        shutil.copy2(local_path, backup_path)
    except Exception as e:
        print(f"⚠️ 백업 복사 실패 (로컬 저장은 완료): {e}")


# [추가] 기존 결과 파일 불러오기 (재시작 시 데이터 보존용)
def load_existing_results(date_str, is_stock=True, after=False):
    file_name = results_file_name(date_str, is_stock, after)
    local_path = os.path.join(secrets.LOCAL_DATA_PATH, file_name)

    results = {}
    if os.path.exists(local_path):
        try:
            print(f"📂 [복구] 기존 결과 파일 읽기: {local_path}")
            df = pd.read_csv(local_path, encoding='utf-8-sig')

            # 코드 컬럼 문자열 변환 및 자릿수 맞춤
            if 'code' in df.columns:
                df['code'] = df['code'].astype(str).str.zfill(6)

            # DataFrame을 딕셔너리로 변환 {종목코드: 정보}
            results = {row['code']: row for row in df.to_dict('records')}
            print(f"   ✅ {len(results)}개 종목 기록 복구 완료!")
        except Exception as e:
            print(f"   ⚠️ 복구 실패 (파일 새로 생성됨): {e}")

    return results


# [추가] 원본 데이터 안전 백업 함수
def backup_source_data(source_dir, date_str, subdir_name):
    """프로그램 시작 전 원본 데이터를 Backup 폴더로 복사합니다."""
    backup_root = os.path.join(secrets.LOCAL_DATA_PATH, "Backup", date_str, subdir_name)

    if not os.path.exists(backup_root):
        os.makedirs(backup_root)

    print(f"📂 [안전장치] 원본 데이터 백업 시작... -> {backup_root}")

    cnt = 0
    try:
        for f in os.listdir(source_dir):
            if f.endswith(".csv"):
                src = os.path.join(source_dir, f)
                dst = os.path.join(backup_root, f)
                # 백업 폴더에 파일이 없을 때만 복사 (중복 복사 방지)
                if not os.path.exists(dst):
                    shutil.copy2(src, dst)
                    cnt += 1
        print(f"   ✅ {cnt}개 파일 백업 완료.")
    except Exception as e:
        print(f"   ⚠️ 백업 중 오류 발생: {e}")

    prune_old_backups()


# [추가 2026-11-26] Backup 보관 기간 관리: 최근 N개 날짜 폴더만 남기고 삭제
BACKUP_KEEP_DAYS = 3


def prune_old_backups(keep_days=BACKUP_KEEP_DAYS):
    """Backup 폴더에서 최근 keep_days개 날짜(YYYYMMDD) 폴더만 남기고 나머지를 삭제합니다."""
    backup_base = os.path.join(secrets.LOCAL_DATA_PATH, "Backup")
    if not os.path.isdir(backup_base):
        return
    try:
        dated = sorted(
            d for d in os.listdir(backup_base)
            if len(d) == 8 and d.isdigit() and os.path.isdir(os.path.join(backup_base, d))
        )
        old = dated[:-keep_days] if len(dated) > keep_days else []
        for d in old:
            shutil.rmtree(os.path.join(backup_base, d), ignore_errors=True)
        if old:
            print(f"   🧹 오래된 백업 {len(old)}개 폴더 삭제 (최근 {keep_days}일치 유지)")
    except Exception as e:
        print(f"   ⚠️ 오래된 백업 정리 중 오류: {e}")


def _search_history_codes(date_str):
    """오늘 Search_History.csv 에 등록된(내가/친구가 수동 추가한) 종목코드 집합."""
    codes = set()
    path = os.path.join(secrets.LOCAL_DATA_PATH, f"{date_str}_Search_History.csv")
    if not os.path.exists(path):
        return codes
    try:
        df = pd.read_csv(path, encoding="utf-8-sig", dtype=str, on_bad_lines="skip")
        if "code" in df.columns:
            for c in df["code"].dropna():
                c = str(c).split(".")[0].strip().zfill(6)
                if c:
                    codes.add(c)
    except Exception as e:
        print(f"⚠️ Search_History 코드 로드 실패: {e}")
    return codes


# ====== AI(Claude CLI) 평가 점수 — 매수추천 알림에 병기 (2026-10-14) ======
def _load_ai_day(date_str):
    """{code: 평가항목} — 누적 평가풀(claude_results_all) + 신규 큐(claude_results), 같은 code 는 큐가 우선
       (auto_buy plan 병합 순서와 동일). 파일이 없거나 쓰는 도중이라 깨졌으면 그 파일만 건너뛴다."""
    out = {}
    for fn in (f"{date_str}_claude_results_all.json", f"{date_str}_claude_results.json"):
        path = os.path.join(secrets.LOCAL_DATA_PATH, fn)
        if not os.path.exists(path):
            continue
        try:
            # 읽고 바로 닫은 뒤 파싱 — 열어둔 동안엔 promote 의 os.replace 가 Windows 에서 실패한다
            with open(path, encoding="utf-8-sig") as f:
                raw = f.read()
            data = json.loads(raw)
            if isinstance(data, dict):
                data = data.get("results", [])
            for r in data:
                if not isinstance(r, dict) or r.get("claude_score") in (None, ""):
                    continue
                c = str(r.get("code", "")).split(".")[0].strip().zfill(6)
                if c:
                    out[c] = r
        except Exception as e:
            print(f"⚠️ AI 평가 결과 로드 실패({fn}): {e}")
    return out


_AI_PRIOR = {"date": None, "map": {}}


def _ai_prior_map(date_str, days=10):
    """오늘 이전 최근 {days}개 평가일의 종목별 마지막 AI 평가 {code: (YYYYMMDD, 항목)} — 날짜당 1회만 로드."""
    if _AI_PRIOR["date"] != date_str:
        m = {}
        try:
            dates = sorted({f[:8] for f in os.listdir(secrets.LOCAL_DATA_PATH)
                            if f[:8].isdigit() and f[:8] < date_str
                            and f[8:] in ("_claude_results_all.json", "_claude_results.json")})[-days:]
            for d in dates:     # 오래된 날 → 최근 날 순으로 덮어써 가장 최근 평가가 남는다
                for c, r in _load_ai_day(d).items():
                    m[c] = (d, r)
        except Exception as e:
            print(f"⚠️ 과거 AI 평가 로드 실패: {e}")
        _AI_PRIOR.update(date=date_str, map=m)
    return _AI_PRIOR["map"]


_REC_KR = {"BUY": "✅매수", "HOLD": "⚪관망", "AVOID": "🔴회피"}


def _fmt_ai(r):
    """'79/100 · ✅매수' — AI 평가 알림(claude_eval_pipeline)과 같은 표기. 강력매수만 등급으로 표시."""
    try:
        sc = f"{float(r.get('claude_score')):.0f}/100"
    except (TypeError, ValueError):
        sc = str(r.get("claude_score"))
    rec = str(r.get("recommendation", "")).upper()
    op = ("✅강력매수" if rec == "BUY" and r.get("grade") == "강력매수"
          else _REC_KR.get(rec, r.get("grade") or rec))
    return f"{sc} · {op}" if op else sc


def ai_eval_line(date_str, code):
    """매수추천 알림용 '기본적 분석(AI)' 줄 — 당일 평가가 아직 없으면 '대기' + 최근 평가일 점수(참고)."""
    try:
        r = _load_ai_day(date_str).get(code)
        if r:
            return f"기본적 분석(AI): {_fmt_ai(r)}"
        prior = _ai_prior_map(date_str).get(code)
        if prior:
            d, r = prior
            return f"기본적 분석(AI): 대기 (직전 {d[4:6]}/{d[6:]} {_fmt_ai(r)})"
        return "기본적 분석(AI): 대기"
    except Exception as e:
        print(f"⚠️ AI 평가 표시 실패({code}): {e}")
        return "기본적 분석(AI): -"


def load_scan_targets(date_str, verbose=True, after=False):
    """
    장중 스캔 대상 파일 목록을 반환.
    우선순위: logs/{today}_buylist.json → logs/buylist_latest.json → 전체 CSV(폴백).
    after=True(장후 모니터링): 전일 필터링된 buylist 종목만 — Search_History 병합·전체 폴백 없음
    (buylist 가 없으면 빈 목록).
    buylist 의 코드 중 실제 A{code}.csv 가 존재하는 것만 대상으로 하되,
    **Search_History(수동 추가/친구 추가) 종목은 buylist 조건 미달이어도 항상 포함**한다
    (매수추천 티어 알림을 받도록). 전체 폴백 시에는 이미 포함되므로 생략.
    verbose=False 면 로그를 억제(매 사이클 새로고침용).
    """
    def _all_files():
        return sorted([f for f in os.listdir(DATA_DIR)
                       if f.startswith("A") and f.endswith(".csv")])

    for label, path in (("당일", os.path.join(secrets.LOCAL_DATA_PATH, f"{date_str}_buylist.json")),
                        ("최신", os.path.join(secrets.LOCAL_DATA_PATH, "buylist_latest.json"))):
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                codes = json.load(f).get("codes", [])
            files = {f"A{c}.csv" for c in codes
                     if os.path.exists(os.path.join(DATA_DIR, f"A{c}.csv"))}
            if files and after:
                if verbose:
                    print(f"🧺 [장후] 매수리스트({label}) 종목만 모니터링: {os.path.basename(path)} → {len(files)}개")
                return sorted(files), False
            if files:
                # 수동 추가(Search_History) 종목 병합 — 조건 미달이어도 스캔 대상에 포함
                extra = 0
                for c in _search_history_codes(date_str):
                    fn = f"A{c}.csv"
                    if fn not in files and os.path.exists(os.path.join(DATA_DIR, fn)):
                        files.add(fn); extra += 1
                if verbose:
                    msg = f"🧺 매수리스트({label}) 사용: {os.path.basename(path)} → {len(files)}개 종목"
                    if extra:
                        msg += f" (수동 추가 {extra}개 포함)"
                    print(msg)
                return sorted(files), False   # (파일목록, is_fallback)
            if verbose:
                print(f"⚠️ 매수리스트({label}) {os.path.basename(path)} 가 비어 있음 — 다음 후보로")
        except Exception as e:
            if verbose:
                print(f"⚠️ 매수리스트 로드 실패({os.path.basename(path)}): {e} — 다음 후보로")

    if after:
        if verbose:
            print("⚠️ [장후] 매수리스트 없음 — 장후 모니터링 대상 없음(전체 폴백 안 함)")
        return [], False
    files = _all_files()
    if verbose:
        print(f"🧺 매수리스트 없음 — 전체 {len(files)}개 종목 폴백")
    return files, True


# ====== 장후(NXT·KRX 애프터마켓) 모니터링 — 알림만, 자동매매 미적용 ======
def session_label():
    return kt.post_close_label()


def _after_tiers_path(date_str):
    return os.path.join(secrets.LOCAL_DATA_PATH, f"{date_str}_aftermkt_alert_tiers.json")


def init_after_tiers(date_str):
    """장후 알림 기준 tier: 정규장(09:00~15:30, 수능일 10:00~16:30) 마지막 점수 tier 에, 오늘 장후에 이미 알린 tier 를 덮어씀.
       → 정규장 마감 대비 '변화'만 알리고, 15:30/16:00 봇 재시작 때 같은 알림을 반복하지 않는다."""
    tiers = {}
    path = os.path.join(secrets.LOCAL_DATA_PATH, f"{date_str}_Stock_V3.csv")
    try:
        df = pd.read_csv(path, encoding='utf-8-sig', dtype=str, on_bad_lines='skip')
        df = df[df['time'].fillna('').between(kt.krx_open_time(date_str).strftime("%H:%M:%S"),
                                              kt.krx_close_time(date_str).strftime("%H:%M") + ":59")]
        for c, s in zip(df['code'], pd.to_numeric(df['score_total'], errors='coerce').fillna(0)):
            t = get_score_tier(s)
            if t is not None:
                tiers[str(c).split('.')[0].zfill(6)] = t
    except Exception as e:
        print(f"⚠️ 정규장 tier 로드 실패(빈 기준으로 시작): {e}")
    try:
        with open(_after_tiers_path(date_str), encoding='utf-8') as f:
            tiers.update(json.load(f))
    except Exception:
        pass
    return tiers


def save_after_tiers(date_str, tiers):
    try:
        tmp = _after_tiers_path(date_str) + ".tmp"
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(tiers, f)
        os.replace(tmp, _after_tiers_path(date_str))
    except Exception as e:
        print(f"⚠️ 장후 tier 저장 실패: {e}")


# ====== 메인 루프 ======
if __name__ == "__main__":
    print("\n🚀 [Realtime Monitor V3] 시스템 시작 (개선된 구조 C:)")

    # 폴더 생성 확인
    if not os.path.exists(secrets.LOCAL_DATA_PATH):
        os.makedirs(secrets.LOCAL_DATA_PATH)
        print(f"📂 로컬 데이터 폴더 생성: {secrets.LOCAL_DATA_PATH}")

    # ==========================================
    # ✅ [추가] 시작 전 원본 데이터 백업 실행
    # ==========================================
    today_str = datetime.now().strftime("%Y%m%d")

    # 현재 파일이 Stock인지 ETF인지 경로를 보고 판단하여 백업 폴더명 지정
    data_type_name = "Stock" if "Stock" in DATA_DIR else "ETF"
    backup_source_data(DATA_DIR, today_str, data_type_name)
    # ==========================================

    # 1. 토큰 발급
    token = auth.get_access_token()
    if not token:
        print("❌ 토큰 발급 실패. 프로그램을 종료합니다.")
        sys.exit(1)

    # 2. 모델 로드
    models, max_lb = load_v3_models()
    if not models:
        print("❌ 로드된 모델이 없습니다.")
        sys.exit(1)

    # 3. 대상 파일 목록 (G드라이브에서 읽어서 로컬로 복사 후 시작 권장)
    # 여기서는 원본(G:)을 읽고 저장만 C:와 G:에 하는 방식으로 함
    files, is_fallback = load_scan_targets(today_str, after=kt.is_post_close())
    print(f"📂 분석 대상: {len(files)}개 종목")

    today_str = datetime.now().strftime("%Y%m%d")
    target_date = pd.to_datetime(today_str).normalize()

    # 장후(15:30~20:00, NXT·KRX 애프터마켓): 모니터링·알림만. 일봉 CSV 미저장, 점수는 *_V3_AfterMkt.csv 에 기록
    after_mode = kt.is_post_close()
    today_results = load_existing_results(today_str, is_stock=True, after=after_mode)
    # {code: last_alerted_tier} — 정규장은 세션 시작 시 초기화, 장후는 정규장 마감 tier 기준(init_after_tiers)
    sent_tiers = init_after_tiers(today_str) if after_mode else {}
    if after_mode:
        print(f"🌙 [{session_label()}] 장후 모니터링 모드 — 알림만, 자동매매 미적용 · 일봉 CSV/Stock_V3 정규장 기준 보존")

    STOCK_KIND_CACHE = {}

    try:
        while True:
            # ── 휴장일(주말/공휴일) 가드: 스캔·데이터 기록 안 함(휴일 날짜 stale 기록→다운스트림 오류 방지).
            _now = datetime.now()
            if not kt.is_trading_day(_now):
                print(f"📴 [{_now:%H:%M:%S}] 휴장(주말/공휴일) — 스캔·기록 스킵(10분 후 재확인)")
                time.sleep(600)
                continue

            # ── NXT 모드 프로세스는 KRX 정규장(09:00~15:30, 수능일 10:00~16:30)에 절대 점수를 쓰지 않는다(2026-09-29).
            #    정상이면 scheduler 가 09:00 에 KRX 모드로 재기동하지만, scheduler 비정상 종료로 남은
            #    고아 NXT 봇이 NX 시세로 계산한 점수를 09시 이후 시각으로 Stock_V3 에 쓰면
            #    '정규장 재평가' 게이트를 통과해 버린다 → 스스로 종료.
            if (os.environ.get("MARKET_MODE", "KRX").upper() == "NXT"
                    and kt.in_krx_hours(_now)):
                print(f"🛑 [{_now:%H:%M:%S}] NXT 모드인데 정규장 시간 — 종료(KRX 봇이 정규장 점수 담당)")
                sys.exit(0)

            # ── 수능일 등 KRX 지연 개장일(kt.KRX_LATE_DAYS) 2중 가드(2026-11-09): KRX 모드인데 개장(10:00) 전이면
            #    스캔·기록 없이 대기 — scheduler 가 재기동 전(구 코드)이라 09:00 에 KRX 모드로 띄워도 장전 KRX 시세
            #    점수가 Stock_V3·일봉 CSV 에 쓰이지 않게. 평소엔 krx_shift_min=0 이라 무동작.
            if (kt.krx_shift_min(_now) and os.environ.get("MARKET_MODE", "KRX").upper() == "KRX"
                    and _now.time() < kt.krx_open_time(_now)):
                print(f"⏳ [{_now:%H:%M:%S}] KRX 지연 개장일 — 정규장 {kt.krx_hours_text(_now)}, 개장 전 대기(30초 후 재확인)")
                time.sleep(30)
                continue

            # 정규장 ↔ 장후 경계를 넘긴 채 계속 도는 경우(보통은 scheduler 가 모드 전환 시 재시작) 기준 전환
            if kt.is_post_close(_now) != after_mode:
                after_mode = not after_mode
                today_results = load_existing_results(today_str, is_stock=True, after=after_mode)
                sent_tiers = init_after_tiers(today_str) if after_mode else {}
                print(f"🔁 {'장후 모니터링' if after_mode else '정규장'} 모드로 전환")

            # [이전 위치] 여기서 지수를 한 번만 가져오던 것을 아래 for 루프 안으로 이동합니다.

            # 매 사이클 스캔 대상 새로고침 — 장중 수동 추가(Search_History) 종목 즉시 반영
            refreshed, is_fallback = load_scan_targets(today_str, verbose=False, after=after_mode)
            if len(refreshed) != len(files):
                print(f"🔄 스캔 대상 갱신: {len(files)} → {len(refreshed)}개")
            files = refreshed
            if not files:
                print(f"⏳ [{_now:%H:%M:%S}] 스캔 대상 없음 — 60초 후 재확인")
                time.sleep(60)
                continue
            # 수동 추가 종목은 시총 필터를 우회 — 조건 미달이어도 분석·알림
            history_codes = _search_history_codes(today_str)

            for idx, filename in enumerate(files, 1):
                # 사이클(~8분) 도중 09:00 을 넘긴 NXT 모드 프로세스도 즉시 종료(미저장 결과는 버림)
                if (os.environ.get("MARKET_MODE", "KRX").upper() == "NXT"
                        and kt.in_krx_hours()):
                    print("🛑 NXT 모드인데 정규장 시간 — 사이클 중단·종료")
                    sys.exit(0)
                # ✅ [수정] 1번 종목(시작) 및 50개 종목마다 지수 데이터 갱신
                if (idx - 1) % 50 == 0:
                    k_val = inquiry.fetch_index_change("0001")  # 코스피
                    kq_val = inquiry.fetch_index_change("1001")  # 코스닥
                    print(f"\n📊 [지수 갱신] {idx}번 종목 블록 - KOSPI: {k_val * 100:.2f}%, KOSDAQ: {kq_val * 100:.2f}%")

                code = filename[1:7]
                file_path = os.path.join(DATA_DIR, filename)

                # 분석 수행
                res = process_stock(file_path, code, target_date, k_val, kq_val, models, max_lb,
                                    persist=not after_mode)

                if res:
                    # 1. 시가총액 필터 (1000억 이상)
                    #    buylist 모드에서는 build_buylist가 이미 시총·강제포함을 결정했으므로
                    #    여기서 다시 드롭하지 않는다(강제 포함된 보유/promising 보호).
                    #    전체 폴백 모드에서만 소형주 제외(수동 추가 종목은 예외).
                    if is_fallback and code not in history_codes and res['market_cap'] < 1000:
                        continue

                    # 장후: 점수는 KRX 시세로 계산(학습 기준 유지), 현재가 표시는 통합(SOR) 마지막 체결가
                    if after_mode:
                        _sor = kiwoom_inquiry.fetch_sor_price(code)
                        if _sor > 0:
                            res['close_price'] = _sor

                    # 2. 분석 시간 기록 및 결과 업데이트
                    res['time'] = datetime.now().strftime("%H:%M:%S")
                    today_results[code] = res

                    # 3. 알림 조건 체크 — 점수 구간(tier)이 바뀔 때마다 재알림.
                    #    사유 라벨: 당일신규(오늘 첫 60+) / 직전비중증가·감소(구간 이동) /
                    #    재진입(제외 후 60+ 복귀) / 제외(60 미만 이탈, 1회 알림)
                    score = res['score_total']
                    tier = get_score_tier(score)
                    prev = sent_tiers.get(code)
                    if after_mode:
                        # 장후: 정규장 마감(또는 직전 장후 알림) tier 대비 변화만 '참고' 알림 — 매수추천/비중 문구 없음
                        _msg = None
                        if tier is not None and prev != tier:
                            _kind = ("60+ 진입" if prev is None else
                                     "점수구간 상승" if tier > prev else "점수구간 하락")
                            _base = f"{prev * 100:.0f}점대" if prev is not None else "60 미만"
                            _msg = (f"🌙 [{session_label()}·참고] {_kind} {res['name']} ({code})\n"
                                    f"점수: {score * 100:.1f} (직전 {_base})\n현재가: {res['close_price']:,}")
                        elif tier is None and prev is not None:
                            _msg = (f"🌙 [{session_label()}·참고] 60 미만 이탈 {res['name']} ({code})\n"
                                    f"점수: {score * 100:.1f} (직전 {prev * 100:.0f}점대)\n현재가: {res['close_price']:,}")
                        if _msg:
                            # (2026-11-09) 오늘 KRX 종가(15:30 종가 단일가) 대비 현재가(통합) 등락률
                            _cc = kt.close_change_text(res['close_price'], kt.krx_close_cached(code, today_str))
                            if _cc:
                                _msg += f"\n{_cc}"
                            _msg += "\n※ 점수 KRX·현재가 통합 기준 참고 · 장후 자동매도 없음"
                            print(f"   🔔 {_msg.replace(chr(10), ' ')}")
                            send_telegram(_msg)
                            sent_tiers[code] = tier
                            save_after_tiers(today_str, sent_tiers)
                    elif tier is not None and prev != tier:
                        if code not in sent_tiers:
                            kind = "당일신규"
                        elif prev is None:
                            kind = "재진입"          # 제외됐다가 60+ 복귀
                        elif tier > prev:
                            kind = "직전비중증가"
                        else:
                            kind = "직전비중감소"
                        label = get_buy_label(score, kind)
                        msg = (f"🚀 {label} {res['name']} ({code})\n기술적 분석(V3): {score * 100:.1f}\n"
                               f"{ai_eval_line(today_str, code)}\n현재가: {res['close_price']:,}")
                        print(f"   🔔 {msg.replace(chr(10), ' ')}")
                        send_telegram(msg)
                        sent_tiers[code] = tier
                        # 60+ 진입(당일신규·재진입) 시 50종목 중간저장을 기다리지 않고 즉시 저장
                        # → scheduler 즉시 트리거가 Stock_V3 변경을 10초 내 감지해 Claude 평가 기동
                        if kind in ("당일신규", "재진입"):
                            save_and_backup_results(list(today_results.values()), today_str)
                    elif tier is None and prev is not None:
                        # 60점 미만 이탈 — 제외 알림(이후 복귀 시 위 분기에서 '재진입')
                        msg = (f"🚪 [제외] {res['name']} ({code})\n"
                               f"점수: {score * 100:.1f} (60 미만 이탈)\n현재가: {res['close_price']:,}")
                        print(f"   🔔 {msg.replace(chr(10), ' ')}")
                        send_telegram(msg)
                        sent_tiers[code] = None

                # 4. 진행상황 출력 및 중간 저장 (50종목마다)
                if idx % 50 == 0:
                    print(f"   ⏳ {idx}/{len(files)} 완료 및 데이터 백업 중...")
                    save_and_backup_results(list(today_results.values()), today_str, after=after_mode)
                    gc.collect()

            # 모든 종목(한 사이클) 완료 후 최종 저장
            save_and_backup_results(list(today_results.values()), today_str, after=after_mode)
            # 참고: 60점+ Claude AI 평가는 main_stock 과 분리되어 30분 스케줄
            #       (run_ai_eval.ps1)로 별도 실행된다. 여기서는 호출하지 않는다.
            print(f"✅ {datetime.now().strftime('%H:%M:%S')} 전 종목 분석 완료. 5초 후 다음 사이클.")
            time.sleep(5)   # 사이클이 수 분 이상이라 idle 은 낭비 — 숨고르기 최소화(60→5초)

    except KeyboardInterrupt:
        print("\n🛑 사용자 종료")