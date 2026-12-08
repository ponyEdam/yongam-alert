"""
용아맥(CGV 용산아이파크몰 IMAX) 예매 오픈 감시 -> ntfy 푸시 알림

기다리는 날짜(WATCH_DATES)가 예매 열리면 알려준다.
  소스 1) CGV 내부 API  - 날짜 목록 + IMAX관 회차 확인
  소스 2) 네이버 플레이스 CGV 용산 상영시간표 - CGV가 막힐 때 대신 확인
이미 알린 날짜는 seen.json에 저장해 다시 보내지 않는다.

환경변수:
  NTFY_TOPIC     (필수) ntfy 토픽 이름
  MOVIE_NO       CGV 영화 코드 (듄: 파트 3 = 30001790)
  MOVIE_KEYWORD  네이버에서 찾을 영화 이름 일부, 기본 "듄"
  WATCH_DATES    기다리는 날짜, 쉼표 구분 (예: 20261230,20261231)
  SITE_NO        CGV 극장 코드, 기본 0013(용산아이파크몰)
  SCREEN_NO      IMAX관 번호, 기본 018
  NAVER_PLACE_ID 네이버 플레이스 CGV 용산 ID, 기본 12298207
  POLL_SECONDS / POLL_INTERVAL  한 번 실행에서 감시 시간 / 간격(초)
  TEST_NOTIFY=1  테스트 알림만 / DRY_RUN=1 알림 대신 출력
"""

import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from curl_cffi import requests

KST = timezone(timedelta(hours=9))
CO_CD = "A420"
API = "https://cgv.co.kr/api/v1/booking"
BOOK_URL = "https://cgv.co.kr/cnm/movieBook/cinema"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")

TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
MOVIE_NO = os.environ.get("MOVIE_NO", "30001790").strip()
KEYWORD = os.environ.get("MOVIE_KEYWORD", "듄").strip()
WATCH_DATES = [d.strip() for d in os.environ.get("WATCH_DATES", "20261230,20261231").split(",") if d.strip()]
SITE_NO = os.environ.get("SITE_NO", "0013").strip()
SCREEN_NO = os.environ.get("SCREEN_NO", "018").strip()
NAVER_PLACE_ID = os.environ.get("NAVER_PLACE_ID", "12298207").strip()
KNOWN_OPEN = os.environ.get("KNOWN_OPEN", "20261229").strip()  # 이미 열린 걸 아는 날짜(판별 검증용)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "270"))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "30"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"

CGV_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": "https://cgv.co.kr/cnm/movieBook/movie",
    "Origin": "https://cgv.co.kr",
}
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")


def now_kst():
    return datetime.now(KST)


def log(msg):
    print(f"[{now_kst():%H:%M:%S}] {msg}", flush=True)


def fmt(ymd):
    d = datetime.strptime(ymd, "%Y%m%d")
    return f"{d.month}/{d.day}({'월화수목금토일'[d.weekday()]})"


# ---------- 알림 ----------
def notify(title, message, priority=4, tags=None):
    if DRY_RUN:
        log(f"(DRY_RUN) {title} / {message}")
        return
    body = {"topic": TOPIC, "title": title, "message": message,
            "priority": priority, "tags": tags or ["movie_camera"], "click": BOOK_URL}
    r = requests.post("https://ntfy.sh/", data=json.dumps(body).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, timeout=15)
    r.raise_for_status()


# ---------- 소스 1: CGV ----------
def cgv_get(path, params):
    r = requests.get(f"{API}/{path}", params=params, headers=CGV_HEADERS,
                     impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"CGV {path} HTTP {r.status_code}")
    return r.text


def cgv_open_dates():
    text = cgv_get("searchSiteScnscYmdListByMov",
                   {"coCd": CO_CD, "siteNo": SITE_NO, "movNo": MOVIE_NO})
    dates = set(re.findall(r"(20\d{6})", text))
    if not dates:
        raise RuntimeError("CGV 응답에 날짜가 없음")
    return dates


def walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


def cgv_imax(ymd):
    """(True/False/None, 시간목록)"""
    try:
        data = json.loads(cgv_get("searchSchByMov", {"coCd": CO_CD, "siteNo": SITE_NO,
                                                      "movNo": MOVIE_NO, "scnYmd": ymd}))
    except Exception as e:
        log(f"CGV 회차 조회 실패({ymd}): {e}")
        return None, []
    rows = [d for d in walk(data) if str(d.get("scnsNo", "")).strip() == SCREEN_NO]
    times = []
    for row in rows:
        for k, v in row.items():
            if "tm" in k.lower() and isinstance(v, str) and re.fullmatch(r"\d{4}", v):
                times.append(f"{v[:2]}:{v[2:]}")
                break
    return bool(rows), sorted(set(times))


# ---------- 소스 2: 네이버 플레이스 ----------
def naver_page(ymd):
    d = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
    url = f"https://m.place.naver.com/place/{NAVER_PLACE_ID}/movie?datefilter={d}"
    req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA,
                                               "Accept-Language": "ko-KR,ko;q=0.9"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def has_text(html, word):
    esc = "".join(f"\\u{ord(c):04x}" for c in word)
    return word in html or esc.lower() in html.lower()


def date_in(html, ymd):
    y, m, d = ymd[:4], ymd[4:6], ymd[6:]
    return any(p in html for p in (f"{y}-{m}-{d}", ymd, f"{y}.{m}.{d}", f"{y}/{m}/{d}"))


def date_like(html):
    found = re.findall(r"20\d{2}[-./]?[01]\d[-./]?[0-3]\d", html)
    return sorted(set(found))[:20]


def naver_open_dates(pending):
    """
    네이버 상영시간표 페이지의 '날짜 탭'에 그 날짜가 생기면 극장이 그날을 연 것.
    판별을 믿으려면: 이미 열린 날짜(KNOWN_OPEN)는 보이고, 60일 뒤 날짜는 안 보여야 한다.
    """
    today = now_kst().strftime("%Y%m%d")
    html = naver_page(today)
    far = (now_kst() + timedelta(days=60)).strftime("%Y%m%d")
    if not date_in(html, KNOWN_OPEN) or date_in(html, far):
        raise RuntimeError(f"네이버 날짜 판별 불가 (len={len(html)}, 날짜들={date_like(html)})")
    result = {}
    for ymd in pending:
        if not date_in(html, ymd):
            continue
        day = naver_page(ymd)
        dune = has_text(day, "파트 3") or has_text(day, "파트3")
        imax = has_text(day, "IMAX") or has_text(day, "아이맥스")
        if dune and imax:
            result[ymd] = (f"{fmt(ymd)} 열림 (듄3·IMAX 표시 있음, 네이버 기준)", True)
        elif dune:
            result[ymd] = (f"{fmt(ymd)} 열림 (듄3 있음, IMAX 표시 없음, 네이버 기준)", True)
        else:
            result[ymd] = (f"{fmt(ymd)} 극장 날짜 열림 (듄3 아직 안 보임, 네이버 기준)", False)
    return result


# ---------- 상태 ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"seen": [], "started": False, "last_error_day": ""}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------- 한 번 확인 ----------
def check_once(state, ctx):
    pending = [d for d in WATCH_DATES if d not in state["seen"]]
    if not pending:
        log("기다리는 날짜 모두 알림 완료")
        return False

    results = {}   # ymd -> 메시지 한 줄
    source = None
    errors = []

    # 소스 1: CGV
    try:
        opened = cgv_open_dates()
        source = "CGV"
        for ymd in pending:
            if ymd in opened:
                imax, times = cgv_imax(ymd)
                if imax is False:
                    results[ymd] = (f"{fmt(ymd)} 열림 (IMAX관 아님)", False)
                elif imax is None:
                    results[ymd] = (f"{fmt(ymd)} 열림 (IMAX 여부 확인 못 함)", True)
                else:
                    results[ymd] = (f"{fmt(ymd)} IMAX " + (", ".join(times) or "회차 열림"), True)
    except Exception as e:
        errors.append(str(e))

    # 소스 2: 네이버 (CGV 실패 시)
    if source is None:
        try:
            results = naver_open_dates(pending)
            source = "네이버"
        except Exception as e:
            errors.append(f"네이버 {e}")

    if source is None:
        raise RuntimeError(" / ".join(errors))

    if not state.get("started"):
        state["started"] = True
        waiting = ", ".join(fmt(d) for d in pending)
        notify("용아맥 감시 시작", f"확인 경로: {source}\n기다리는 날짜: {waiting}",
               priority=3, tags=["eyes"])
        log(f"감시 시작 ({source}), 대기: {pending}")
        if errors:
            log("참고: " + " / ".join(errors))

    if not results:
        log(f"[{source}] 아직 안 열림: {pending}")
        return False

    lines = [results[d][0] for d in sorted(results)]
    hot = any(results[d][1] for d in results)
    notify("🎬 용아맥 듄3 예매 오픈!" if hot else "용산 새 날짜 열림",
           "\n".join(lines), priority=5 if hot else 3)
    state["seen"] = sorted(set(state["seen"]) | set(results))
    log("알림: " + " / ".join(lines))
    return True


def main():
    if not TOPIC:
        sys.exit("NTFY_TOPIC이 비어 있어요")
    if os.environ.get("TEST_NOTIFY") == "1":
        notify("테스트 알림", "용아맥 알림 연결 성공!", priority=3, tags=["white_check_mark"])
        log("테스트 알림 보냄")
        return
    if not WATCH_DATES:
        sys.exit("WATCH_DATES가 비어 있어요")

    state = load_state()
    ctx = {}
    deadline = time.time() + POLL_SECONDS
    errors = 0
    while True:
        before = json.dumps(state, sort_keys=True)
        try:
            check_once(state, ctx)
            errors = 0
        except Exception as e:
            errors += 1
            log(f"오류: {e}")
            today = now_kst().strftime("%Y%m%d")
            key = today + str(e)[:40]
            if errors >= 3 and state.get("last_error_key") != key:
                notify("⚠️ 용아맥 감시 점검 필요", f"조회가 계속 실패해요: {e}",
                       priority=3, tags=["warning"])
                state["last_error_key"] = key
        if json.dumps(state, sort_keys=True) != before:
            save_state(state)
        if time.time() + POLL_INTERVAL > deadline:
            break
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
