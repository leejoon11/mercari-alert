"""
타오바오 재입고 → ntfy 푸시 알림 (로그인·쿠키 없이 공개 상품 페이지만 읽음)

- 품절 → 재고 있음으로 바뀔 때만 알림
- 페이지를 못 읽으면 "품절"로 치지 않고 실패로 기록, 연속 실패가 쌓이면 한 번 알림
- 인증 화면이 나오면 우회하지 않고 그대로 멈춤
"""
import json
import os
import sys
import time

import requests

# (이름, 상품 id, 색상 vid, 사이즈 vid)
TARGETS = [
    ("N-1D 铁灰色 基本款 XL", "544373468498", "1641214056", "476528134"),
    ("덱훅 灰黑色 U.S.NAVY XL", "584812427572", "2796238646", "28317"),
    ("덱훅 灰黑色 基本款 XL", "584812427572", "638112823", "28317"),
]
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "taobao_state.json")
FAIL_ALERT_AT = 6


class ReadError(Exception):
    pass


def item_url(item_id):
    return f"https://item.taobao.com/item.htm?id={item_id}"


def json_after(html, key):
    pos = html.find(f'"{key}":')
    if pos < 0:
        raise ReadError(f"{key} 없음 (차단/인증 화면이거나 구조 변경)")
    try:
        return json.JSONDecoder().raw_decode(html[pos + len(key) + 3:].lstrip())[0]
    except ValueError as e:
        raise ReadError(f"{key} 해석 실패") from e


def stock_of(html, color, size):
    skus = json_after(html, "skuBase").get("skus", [])
    info = json_after(html, "sku2info")
    for sku in skus:
        vids = {p.split(":")[-1] for p in sku.get("propPath", "").split(";")}
        if {color, size} <= vids:
            row = info.get(str(sku["skuId"]))
            if row is None or "quantity" not in row:
                raise ReadError("옵션 재고 값 없음")
            return int(row["quantity"])
    raise ReadError("옵션이 목록에 없음")


def fetch(item_id):
    try:
        res = requests.get(item_url(item_id), timeout=25)
        res.raise_for_status()
    except requests.RequestException as e:
        raise ReadError(f"접속 실패: {type(e).__name__}") from e
    res.encoding = "utf-8"
    return res.text


def send_ntfy(title, message, click=None, priority=5):
    if not NTFY_TOPIC:
        print("[오류] NTFY_TOPIC 없음")
        return False
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": priority}
    if click:
        payload["click"] = click
    try:
        requests.post("https://ntfy.sh", json=payload, timeout=15).raise_for_status()
        return True
    except requests.RequestException as e:
        print(f"[ntfy 전송 실패] {type(e).__name__}")
        return False


def run(state, fetcher=fetch, notify=send_ntfy):
    pages, errors = {}, []
    in_stock = state.setdefault("in_stock", {})
    for name, item_id, color, size in TARGETS:
        try:
            if item_id not in pages:
                if pages:
                    time.sleep(5)
                try:
                    pages[item_id] = fetcher(item_id)
                except ReadError as e:
                    pages[item_id] = e
            if isinstance(pages[item_id], ReadError):
                raise pages[item_id]
            qty = stock_of(pages[item_id], color, size)
        except ReadError as e:
            errors.append(name)
            print(f"[확인 못 함] {name}: {e}")
            continue
        print(f"[확인] {name}: 재고 {qty}")
        if qty <= 0:
            in_stock[name] = False
        elif not in_stock.get(name):
            # 전송에 실패하면 기록하지 않아 다음 실행 때 다시 보냄
            if notify(f"재입고! {name}", f"재고 {qty}개. 눌러서 바로 확인", item_url(item_id)):
                in_stock[name] = True

    fails = min(state.get("fails", 0) + 1, FAIL_ALERT_AT) if errors else 0
    if fails == FAIL_ALERT_AT and state.get("fails", 0) < FAIL_ALERT_AT:
        if not notify("타오바오 재고 확인이 막혔어요", "연속으로 못 읽음: " + ", ".join(errors), None, 3):
            fails -= 1
    state["fails"] = fails
    return errors


def main():
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    errors = run(state)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, sort_keys=True)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
