"""
메루카리 신규 매물 → ntfy 푸시 알림

사용법
  python mercari_alert.py          # 1회 실행 (GitHub Actions용)
  python mercari_alert.py --loop   # 계속 감시 (PC용, 기본 90초 간격)

환경변수
  NTFY_TOPIC      (필수) ntfy 토픽 이름. 남이 못 맞히게 길고 랜덤하게!
  CHECK_INTERVAL  (선택) --loop 간격(초), 기본 90
"""
import json
import os
import random
import re
import sys
import time
import urllib.parse

import requests

# ================= 설정 =================
# (검색어, 알림에 붙일 이름, 제목에 꼭 있어야 하는 패턴 또는 None)
# 메루카리 검색은 느슨해서(MA-1, 'AB10' 같은 품번도 섞임) B-10/B-15는 제목으로 한 번 더 거름
B10 = r"(?<![A-Za-z0-9])B[-‐－ー\s]?10(?!\d)"
B15 = r"(?<![A-Za-z0-9])B[-‐－ー\s]?15(?!\d)"
N1 = r"(?<![A-Za-z0-9])N[-‐－ー\s]?1(?![\dA-Za-z])"
# 알파 다운 MA-1: 제목에 알파 + MA-1 + 다운이 모두 있거나, 다운 모델 품번(TA1686/TA1727)이 있는 것만
ALPHA_DOWN = (r"(?=.*(?:ALPHA|アルファ))(?=.*MA[-‐－ー\s]?1(?!\d))(?=.*(?:ダウン|DOWN))"
              r"|TA[-‐－ー\s]?(?:1686|1727)")
# 슈탐바움: 제목에 브랜드가 있고 L-2 계열이 아닌 것 → MA-1(GUM-A1)인지는 상세페이지에서 확인
STAMM = r"(?!.*L[-‐－ー\s]?2)(?=.*(?:STAMM?BAUM|シュタンバ[ウー]ム|スタンバ[ウー]ム))"
STAMM_MA1 = r"MA[-‐－ー\s]?1(?!\d)|GUM[-‐－ー\s]*A[-‐－ー\s]?1(?!\d)|ボンバー|フライト"
# 알파×문로이드 별주 다운 MA-1(TA0510-9059, 덕다운 240g)
MOON = r"MOONLOID|ムーンロイド|TA[-‐－ー\s]?0510|ALPHA|アルファ"
SEARCHES = [
    ("タンカースジャケット", "탱커스", None),
    ("b10フライトジャケット", "B-10", B10),
    ("B-10 フライトジャケット", "B-10", B10),
    ("b15フライトジャケット", "B-15", B15),
    ("B-15 フライトジャケット", "B-15", B15),
    ("N-1 デッキジャケット", "N-1", N1),
    ("N1デッキジャケット", "N-1", N1),
    ("TA1727", "알파 TA1727", None),
    ("ALPHA MA-1 ダウンジャケット", "알파 다운 MA-1", ALPHA_DOWN),
    ("STAMMBAUM MA-1", "슈탐바움 MA-1", STAMM),
    ("STAMMBAUM ダウンジャケット", "슈탐바움 MA-1", STAMM),
    ("シュタンバーム MA-1", "슈탐바움 MA-1", STAMM),
    ("シュタンバーム ダウンジャケット", "슈탐바움 MA-1", STAMM),
    ("シュタンバウム MA-1", "슈탐바움 MA-1", STAMM),
    ("シュタンバウム ダウンジャケット", "슈탐바움 MA-1", STAMM),
    ("TA0510-9059", "알파×문로이드 다운 MA-1", MOON),
    ("MOONLOID ALPHA MA-1", "알파×문로이드 다운 MA-1", MOON),
    ("ムーンロイド アルファ MA-1", "알파×문로이드 다운 MA-1", MOON),
]
# 상세페이지까지 열어서 확인하는 검색어
#   must         : 제목+설명+카테고리에 꼭 있어야 하는 패턴
#   bad_size     : 이 사이즈면 알림 안 함 (사이즈가 안 적혀 있으면 어깨 실측으로 판단)
#   min_shoulder : 사이즈가 없거나 여성용일 때 필요한 최소 어깨(cm)
# 슈탐바움 GUM-A1 실측(어깨/가슴/총장/소매): M 43/55/61.5/60.5, L 45.5/58/62/64 → L 이상만
STAMM_RULE = {"must": STAMM_MA1, "bad_size": r"(?:XXS|XS|SS|S|M|FREE)(?![A-Za-z])",
              "min_shoulder": 45}
DETAIL = {
    "TA1727": {"must": r"TA\s?[-‐－ー]?\s?1727", "bad_size": None},
}
DETAIL.update({q: STAMM_RULE for q, label, _ in SEARCHES if label == "슈탐바움 MA-1"})
# 문로이드 별주: 브랜드 둘 다(또는 품번) + MA-1, M·L만 (사이즈 안 적힌 건 알림)
MOON_RULE = {"must": (r"TA\s?[-‐－ー]?\s?0510"
                      r"|^(?=[\s\S]*(?:MOONLOID|ムーンロイド))(?=[\s\S]*(?:ALPHA|アルファ))"
                      r"(?=[\s\S]*MA[-‐－ー\s]?1(?!\d))"),
             "bad_size": r"(?:XXS|XS|SS|S|XXL|XL|LL|[2-5]L|[34]XL)(?![A-Za-z])"}
DETAIL.update({q: MOON_RULE for q, label, _ in SEARCHES if label == "알파×문로이드 다운 MA-1"})
MAX_PRICE_JPY = 15000               # 13만 원 ≈ 15,000엔 (100엔≈860원 기준, 환율 따라 조정)
PRICE_CAPS = {"ALPHA MA-1 ダウンジャケット": 24000, "TA1727": 20000,
              **{q: 24000 for q, label, _ in SEARCHES if label == "슈탐바움 MA-1"},
              **{q: 33000 for q, label, _ in SEARCHES if label == "알파×문로이드 다운 MA-1"}}   # 검색어별 상한 (없으면 MAX_PRICE_JPY)
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
NTFY_SERVER = "https://ntfy.sh"
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_items.json")
SEEN_LIMIT = 3000
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "90"))
KRW_PER_JPY = 8.6                   # 원화 환산용 (대략)
MAX_ALERTS_PER_RUN = 5              # 한 번에 개별 알림 최대 개수 (넘으면 요약 1개)
# ========================================


def price_cap(keyword):
    return PRICE_CAPS.get(keyword, MAX_PRICE_JPY)


def search_url(keyword):
    return (
        "https://jp.mercari.com/search"
        f"?keyword={urllib.parse.quote(keyword)}"
        f"&price_max={price_cap(keyword)}"
        "&status=on_sale&sort=created_time&order=desc"
    )


def send_ntfy(title, message, click_url=None, image_url=None, priority=4):
    if not NTFY_TOPIC:
        print("[오류] NTFY_TOPIC 환경변수가 없습니다.")
        return False
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message,
               "priority": priority, "tags": ["shopping_cart"]}
    if click_url:
        payload["click"] = click_url
    if image_url:
        payload["attach"] = image_url
        payload["filename"] = "item.jpg"
    try:
        res = requests.post(NTFY_SERVER, json=payload, timeout=15)
        res.raise_for_status()
        return True
    except Exception as e:
        print(f"[ntfy 전송 실패] {e}")
        return False


# ---------- 본 매물 기록 ----------
# 파일 형식: {"ids": [...순서대로...], "inited": [처음 기록을 마친 검색어들]}
def load_seen():
    if not os.path.exists(SEEN_FILE):
        return None
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if isinstance(data, list):  # 예전 형식 (탱커스만 쓰던 때)
        return {"ids": data, "inited": ["タンカースジャケット"]}
    if isinstance(data, dict):
        return {"ids": list(data.get("ids", [])), "inited": list(data.get("inited", []))}
    return None


def save_seen(state):
    state["ids"] = state["ids"][-SEEN_LIMIT:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)


# ---------- 가격 파싱 ----------
def parse_jpy(text):
    m = re.search(r"[¥￥]\s?([\d,]+)", text or "")
    if m:
        return int(m.group(1).replace(",", ""))
    m = re.search(r"([\d,]+)\s?円", text or "")
    if m:
        return int(m.group(1).replace(",", ""))
    m = re.search(r"KRW\s?([\d,]+)", text or "")   # 한국어로 표시될 때 대비
    if m:
        return round(int(m.group(1).replace(",", "")) / KRW_PER_JPY)
    return None


EXTRACT_JS = r"""
() => {
  const links = Array.from(document.querySelectorAll('a[href^="/item/m"], a[href^="/shops/product/"]'));
  const out = []; const added = new Set();
  for (const a of links) {
    const href = (a.getAttribute('href') || '').split('?')[0];
    if (!href || added.has(href)) continue;
    added.add(href);
    const id = href.split('/').pop();
    const img = a.querySelector('img');
    const alt = img ? (img.getAttribute('alt') || '') : '';
    const text = (a.innerText || '').replace(/\s+/g, ' ').trim();
    let thumb = img ? (img.currentSrc || img.src || '') : '';
    if (href.startsWith('/item/m')) {
      thumb = 'https://static.mercdn.net/item/detail/orig/photos/' + id + '_1.jpg';
    }
    out.push({ id, url: 'https://jp.mercari.com' + href,
               title: alt.replace(/のサムネイル$/, '').trim() || text || '(제목 없음)',
               info: text, thumb: thumb.startsWith('http') ? thumb : '' });
  }
  return out.slice(0, 40);
}
"""


def fetch_items(page, keyword):
    page.goto(search_url(keyword), wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector('a[href^="/item/m"], a[href^="/shops/product/"], '
                               '[data-testid="item-grid-empty-state"]', timeout=20000)
        if page.query_selector('[data-testid="item-grid-empty-state"]'):
            return []   # 매물이 0개인 것 (불러오기 실패와 구분해야 첫 매물을 놓치지 않음)
    except Exception:
        print(f"[{keyword}] 상품 목록을 불러오지 못했습니다 (지연 또는 차단).")
        return None
    time.sleep(2)
    # 아래로 몇 번 내려서 매번 같은 개수(최대 40개)가 로딩되게 함
    for _ in range(4):
        page.mouse.wheel(0, 2500)
        time.sleep(0.8)
    items = page.evaluate(EXTRACT_JS)
    for it in items:
        it["price"] = parse_jpy(it["info"])
        it["keyword"] = keyword
    return items


def parse_detail(title, text):
    """상세페이지 글에서 사이즈와 다운 여부를 뽑는다."""
    # 추천 상품·연관 검색어 글이 섞이지 않게 앞부분만 사용
    text = re.split(r"他の人はこちらも検索|この商品を見ている人におすすめ|ショップ情報", text)[0]
    m = re.search(r"サイズ\s*[:：]\s*([^\n]{1,20})", text)
    size = m.group(1).strip() if m else ""
    if not size:
        m = re.search(r"(?<![A-Za-z])(XXL|XL|XXS|XS|S|M|L)\s?サイズ", title)
        size = m.group(1) if m else ""
    body = title + "\n" + text.split("商品の説明", 1)[-1]
    # 카테고리 이름 'ダウンジャケット'은 빼고 판단
    body = body.split("商品の情報", 1)[0]
    down = bool(re.search(r"ダウン(?!ロード)|グース|羽毛|羽根|(?<![A-Za-z])DOWN(?![A-Za-z])", body, re.I))
    m = re.search(r"肩(?:幅|巾|はば)[^\d\n]{0,8}\n?\s*(\d{2}(?:\.\d)?)", body)
    shoulder = float(m.group(1)) if m else None
    return {"size": size, "down": down, "all": title + "\n" + text,
            "shoulder": shoulder, "ladies": "レディース" in text.split("商品の説明", 1)[0]}


def check_detail(page, it, rule):
    """(알림 보낼지, 덧붙일 말). 상세페이지를 못 열면 놓치지 않게 알림은 보낸다."""
    try:
        page.goto(it["url"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_function(
            "() => (document.querySelector('main')||document.body).innerText.includes('商品の説明')",
            timeout=20000)
        time.sleep(1)
        text = page.evaluate("() => (document.querySelector('main')||document.body).innerText")
    except Exception as e:
        print(f"[상세 확인 실패] {it['id']} {str(e)[:80]}")
        return True, "상세 확인 실패 — 직접 확인하세요"
    d = parse_detail(it["title"], text)
    if rule["must"] and not re.search(rule["must"], d["all"], re.I):
        return False, "찾는 모델 아님"
    if rule["bad_size"] and re.match(rule["bad_size"], d["size"], re.I):
        return False, f"작은 사이즈({d['size']})"
    low = rule.get("min_shoulder")
    if low and d["shoulder"] and d["shoulder"] < low and (d["ladies"] or not d["size"]):
        return False, f"어깨 {d['shoulder']:g}cm로 작음"
    if low and d["ladies"] and not d["shoulder"]:
        return False, "여성용"
    note = f"사이즈 {d['size'] or '표기 없음'} · 다운 {'표기 있음' if d['down'] else '표기 없음'}"
    if d["shoulder"]:
        note += f" · 어깨 {d['shoulder']:g}cm"
    return True, note


def run_once(page):
    state = load_seen()
    first_run = state is None
    state = state or {"ids": [], "inited": []}
    seen_set = set(state["ids"])
    inited = set(state["inited"])

    new_items, new_ids, newly_inited, ok = [], set(), [], False
    for query, label, must in SEARCHES:
        items = fetch_items(page, query)
        if items is None:
            continue
        ok = True
        if must:
            items = [it for it in items if re.search(must, it["title"], re.I)]
        for it in items:
            it["label"] = label
        if query not in inited:
            # 처음 보는 검색어: 지금 있는 매물은 알림 없이 기록만
            for it in items:
                if it["id"] not in seen_set:
                    state["ids"].append(it["id"])
                    seen_set.add(it["id"])
            newly_inited.append((query, label, len(items)))
            inited.add(query)
            continue
        # 최신순 정렬이라, 이미 본 매물 중 가장 위에 있는 것보다 '위'에 있는 것만 진짜 새 매물.
        # 그 아래에 있는데 기록에 없는 건 예전에 로딩이 덜 돼서 못 본 옛날 매물 → 조용히 기록만.
        first_seen = next((i for i, it in enumerate(items) if it["id"] in seen_set), None)
        for idx, it in enumerate(items):
            if it["id"] in seen_set or it["id"] in new_ids:
                continue
            # 상세 확인 검색어는 드문 매물이라, 순서와 상관없이 확인 (가격 내려서 새로 걸린 매물도 잡힘)
            if first_seen is not None and idx > first_seen and query not in DETAIL:
                state["ids"].append(it["id"])
                seen_set.add(it["id"])
                continue
            new_ids.add(it["id"])
            new_items.append(it)
    if not ok:
        return
    state["inited"] = sorted(inited)

    if newly_inited:
        caps = {}
        for q, lb, _ in newly_inited:
            caps[lb] = max(caps.get(lb, 0), price_cap(q))
        print("새 검색어 기록:", ", ".join(f"{q}({n}개)" for q, _, n in newly_inited))
        send_ntfy("메루카리 감시 시작" if first_run else "메루카리 감시 추가",
                  "\n".join(f"{lb}: {c:,}엔 이하 감시 중" for lb, c in caps.items()),
                  click_url=search_url(newly_inited[0][0]), priority=3)

    if not new_items:
        print(time.strftime("%H:%M:%S"), "신규 매물 없음")
        save_seen(state)
        return

    print(time.strftime("%H:%M:%S"), f"신규 매물 {len(new_items)}건")
    # URL 필터에 더해 한 번 더 가격 확인 (광고/샵 상품 대비)
    alerts = []
    for it in new_items:
        if it["price"] is not None and it["price"] > price_cap(it["keyword"]):
            state["ids"].append(it["id"])
            continue
        rule = DETAIL.get(it["keyword"])
        if rule:
            good, note = check_detail(page, it, rule)
            print(f"  상세 확인 {it['id']}: {'알림' if good else '제외'} ({note})")
            if not good:
                state["ids"].append(it["id"])
                continue
            it["note"] = note
        alerts.append(it)
    # 한꺼번에 너무 많으면 최신 몇 개만 개별 알림, 나머지는 요약 1개
    extra = alerts[MAX_ALERTS_PER_RUN:]
    alerts = alerts[:MAX_ALERTS_PER_RUN]
    if extra:
        labels = sorted({it["label"] for it in extra})
        if send_ntfy(f"📦 신매물 {len(extra)}건 더", f"{', '.join(labels)} — 메루카리에서 확인하세요",
                     click_url=search_url(extra[0]["keyword"]), priority=3):
            for it in extra:
                state["ids"].append(it["id"])
    for it in reversed(alerts):
        price = f"¥{it['price']:,} (약 {it['price'] * KRW_PER_JPY:,.0f}원)" if it["price"] else "가격 확인 필요"
        sent = send_ntfy(
            title=f"🔥 [{it['label']}] {price}",
            message=it["title"] + (f"\n{it['note']}" if it.get("note") else ""),
            click_url=it["url"],
            image_url=it["thumb"] or None,
        )
        if sent:
            state["ids"].append(it["id"])
    save_seen(state)


def main():
    from playwright.sync_api import sync_playwright

    loop = "--loop" in sys.argv
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="ja-JP",
            timezone_id="Asia/Tokyo",
        )
        # 가격을 엔화로 보이게 (서버 위치에 따라 KRW/USD로 바뀌는 것 방지)
        context.add_cookies([
            {"name": "country_code", "value": "JP", "domain": ".mercari.com", "path": "/"},
            {"name": "country_code", "value": "JP", "domain": "jp.mercari.com", "path": "/"},
        ])
        page = context.new_page()
        while True:
            try:
                run_once(page)
            except Exception as e:
                print(f"[에러] {e}")
                try:
                    page.close()
                except Exception:
                    pass
                page = context.new_page()
            if not loop:
                break
            time.sleep(CHECK_INTERVAL + random.randint(0, 30))
        browser.close()


if __name__ == "__main__":
    main()
