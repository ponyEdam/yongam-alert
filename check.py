"""
용아맥(CGV 용산아이파크몰 IMAX) 예매 오픈 감시 -> ntfy 푸시 알림

동작:
  1) CGV API에서 이 영화의 '용산 예매 가능 날짜 목록'을 가져온다.
  2) 처음 보는 날짜가 생기면, 그 날짜 회차 중 IMAX관(scnsNo=018)이 있는지 확인한다.
  3) 새로 열린 날짜를 ntfy로 보낸다. 이미 알린 날짜는 seen.json에 저장해 다시 보내지 않는다.

환경변수:
  NTFY_TOPIC     (필수) ntfy 토픽 이름
  MOVIE_NO       (필수) CGV 영화 코드
  SITE_NO        극장 코드, 기본 0013(용산아이파크몰)
  SCREEN_NO      IMAX관 번호, 기본 018
  POLL_SECONDS   한 번 실행될 때 감시하는 총 시간(초), 기본 270
  POLL_INTERVAL  확인 간격(초), 기본 30
  TEST_NOTIFY=1  테스트 알림만 보내고 종료
  DRY_RUN=1      알림 대신 화면에 출력
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from curl_cffi import requests  # CGV가 Cloudflare로 일반 HTTP 클라이언트를 막아서 크롬 흉내용

KST = timezone(timedelta(hours=9))
CO_CD = "A420"
API = "https://cgv.co.kr/api/v1/booking"  # www 없는 호스트여야 JSON이 온다
BOOK_URL = "https://cgv.co.kr/cnm/movieBook/cinema"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")

TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
MOVIE_NO = os.environ.get("MOVIE_NO", "").strip()
SITE_NO = os.environ.get("SITE_NO", "0013").strip()
SCREEN_NO = os.environ.get("SCREEN_NO", "018").strip()
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "270"))
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "30"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"


def now_kst():
    return datetime.now(KST)


def log(msg):
    print(f"[{now_kst():%H:%M:%S}] {msg}", flush=True)


# ---------- 알림 ----------
def notify(title, message, priority=4, tags=None):
    if DRY_RUN:
        log(f"(DRY_RUN) {title} / {message}")
        return
    body = {
        "topic": TOPIC,
        "title": title,
        "message": message,
        "priority": priority,
        "tags": tags or ["movie_camera"],
        "click": BOOK_URL,
    }
    # JSON 방식으로 보내야 한글 제목이 헤더 인코딩 문제 없이 간다
    r = requests.post("https://ntfy.sh/", data=json.dumps(body).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, timeout=15)
    r.raise_for_status()


# ---------- CGV 조회 ----------
def cgv_get(path, params):
    r = requests.get(f"{API}/{path}", params=params, impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"{path} HTTP {r.status_code}")
    return r.text


def open_dates():
    """예매 가능 날짜(YYYYMMDD) 집합. 응답 구조를 몰라도 되게 8자리 날짜만 뽑는다."""
    text = cgv_get("searchSiteScnscYmdListByMov",
                   {"coCd": CO_CD, "siteNo": SITE_NO, "movNo": MOVIE_NO})
    today = now_kst().strftime("%Y%m%d")
    return {d for d in re.findall(r"(20\d{6})", text) if d >= today}


def walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


def imax_info(ymd):
    """그 날짜에 IMAX관 회차가 있는지. (True/False, 시간목록) / 확인 실패 시 (None, [])"""
    try:
        text = cgv_get("searchSchByMov", {"coCd": CO_CD, "siteNo": SITE_NO,
                                           "movNo": MOVIE_NO, "scnYmd": ymd})
        data = json.loads(text)
    except Exception as e:
        log(f"회차 조회 실패({ymd}): {e}")
        return None, []
    rows = [d for d in walk(data) if str(d.get("scnsNo", "")).strip() == SCREEN_NO]
    times = []
    for row in rows:
        for k, v in row.items():
            if "tm" in k.lower() and isinstance(v, str) and re.fullmatch(r"\d{4}", v):
                times.append(f"{v[:2]}:{v[2:]}")
                break
    return (len(rows) > 0), sorted(set(times))


# ---------- 상태 ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def fmt(ymd):
    d = datetime.strptime(ymd, "%Y%m%d")
    return f"{d.month}/{d.day}({'월화수목금토일'[d.weekday()]})"


# ---------- 메인 ----------
def check_once(state):
    dates = open_dates()
    if not dates:
        raise RuntimeError("날짜를 하나도 못 읽음 (MOVIE_NO 확인 또는 API 변경)")

    if state["seen"] == [] and not state.get("initialized"):
        state["seen"] = sorted(dates)
        state["initialized"] = True
        notify("용아맥 감시 시작",
               f"지금 열려 있는 마지막 날짜: {fmt(max(dates))}\n이후 날짜가 열리면 알려드려요.",
               priority=3, tags=["eyes"])
        log(f"초기화: {len(dates)}개 날짜 기록, 마지막 {max(dates)}")
        return True

    new = sorted(dates - set(state["seen"]))
    if not new:
        return False

    lines = []
    for ymd in new:
        has_imax, times = imax_info(ymd)
        if has_imax is False:
            lines.append(f"{fmt(ymd)} 열림 (IMAX관 아님)")
        elif has_imax is None:
            lines.append(f"{fmt(ymd)} 열림 (IMAX 여부 확인 못 함)")
        else:
            lines.append(f"{fmt(ymd)} IMAX " + (", ".join(times) if times else "회차 열림"))
    imax_hit = any("IMAX " in l and "아님" not in l for l in lines)
    notify("🎬 용아맥 듄3 예매 오픈!" if imax_hit else "용산 새 날짜 열림",
           "\n".join(lines), priority=5 if imax_hit else 3)
    state["seen"] = sorted(set(state["seen"]) | set(new))
    log("알림: " + " / ".join(lines))
    return True


def main():
    if not TOPIC:
        sys.exit("NTFY_TOPIC이 비어 있어요")
    if os.environ.get("TEST_NOTIFY") == "1":
        notify("테스트 알림", "용아맥 알림 연결 성공!", priority=3, tags=["white_check_mark"])
        log("테스트 알림 보냄")
        return
    if not MOVIE_NO:
        sys.exit("MOVIE_NO가 비어 있어요")

    state = load_state() or {"seen": [], "initialized": False, "last_error_day": ""}
    changed = False
    deadline = time.time() + POLL_SECONDS
    errors = 0

    while True:
        try:
            changed |= check_once(state)
            errors = 0
        except Exception as e:
            errors += 1
            log(f"오류: {e}")
            today = now_kst().strftime("%Y%m%d")
            # 연속으로 실패하면 하루 한 번만 경고
            if errors >= 3 and state.get("last_error_day") != today:
                notify("⚠️ 용아맥 감시 점검 필요", f"CGV 조회가 계속 실패해요: {e}",
                       priority=3, tags=["warning"])
                state["last_error_day"] = today
                changed = True
        if changed:
            save_state(state)
        if time.time() + POLL_INTERVAL > deadline:
            break
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
