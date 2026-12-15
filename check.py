"""황소티비 도메인 자동점검.

한국 IP(NordVPN 한국 서버, 깃허브 Actions에서 매번 다른 서버로 연결)로
아래 곳에 걸린 주소를 모아서 실제로 열리는지 확인하고 텔레그램 채널로 보고한다.

  1) 워드프레스 랜딩페이지 (config.json landing_urls — 지금은 없음)
  2) 황소티비 메인화면 (사이트 자체 + 켜져 있는 팝업의 연결 주소)
  3) 스폰서 제휴사 화면 (각 제휴업체 방문 주소 전부)
  4) 텔레그램 채널에 올라간 제휴업체 주소 (최근 N시간 글의 본문 링크 + 버튼 링크)

보고는 이미지 카드 1장(업체별 사이트·채널 주소와 상태) + 짧은 설명글.
사이트와 채널의 업체 주소가 서로 다르면 따로 알려준다.

환경변수
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  보고를 보낼 봇·채널 (없으면 화면에만 출력)
  EXPECT_COUNTRY=KR                     출구 IP가 이 나라가 아니면 점검하지 않고 경고만 보냄
  VPN_SERVER                            워크플로가 연결한 NordVPN 서버 이름(보고에 표시)
  DRY_RUN=1                             텔레그램으로 보내지 않고 화면 출력 + card.png 저장
"""
import concurrent.futures as cf
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import requests

KST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
}
TIMEOUT = 15
SOURCES = {
    "landing": "워드프레스 랜딩",
    "main": "메인화면·팝업",
    "partners": "스폰서 제휴사",
    "telegram": "텔레그램 채널",
}
ICON = {"up": "✅", "warn": "⚠️", "down": "❌", "redir": "🔀"}
SCHEDULE_HOURS = (9, 13, 18, 22)  # check.yml 의 cron 과 맞출 것 (한국시간)

KOREA_BLOCK_HOST = re.compile(r"(^|\.)warning\.or\.kr$", re.I)
KOREA_BLOCK_TEXT = re.compile(r"warning\.or\.kr|불법[·・ ]?유해정보|방송통신심의위원회", re.I)
BOT_BLOCK_TEXT = re.compile(r"attention required|just a moment|checking your browser|cf-error|"
                            r"cloudflare|access denied|incapsula|datadome", re.I)


def log(*a):
    print(*a, flush=True)


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def host_of(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def bare_host(h):
    return re.sub(r"^(www|m)\.", "", (h or "").lower())


def same_site(a, b):
    return bare_host(a) == bare_host(b)


def excluded(url, cfg):
    h = host_of(url)
    if not h or not url.lower().startswith(("http://", "https://")):
        return True
    for ex in cfg["exclude_hosts"]:
        if h == ex or h.endswith("." + ex):
            return True
    return False


def company_from(text):
    """링크 글자에서 업체 이름만 꺼낸다: '광고 · 호빵맨 업체 정보' → 호빵맨, '레고 방문하기' → 레고"""
    s = re.sub(r"\s+", " ", (text or "")).strip()
    for pat in (r"·\s*(.+?)\s*업체\s*정보", r"^(.+?)\s*(?:바로가기|방문하기|가입하기|사이트)",
                r'보증업체\s*["“]\s*(.+?)\s*["”]'):
        m = re.search(pat, s)
        if m and 0 < len(m.group(1)) <= 12:
            return m.group(1).strip()
    return ""


# ───────────────────────── 주소 모으기 ─────────────────────────

class Targets:
    """점검할 주소 → 어디서 발견했는지(출처), 어느 업체인지"""

    def __init__(self):
        self.items = {}  # url -> {"sources": set, "company": str, "posts": set}
        self.notes = {k: [] for k in SOURCES}  # 출처별 안내 문구
        self.popups = []  # 켜진 팝업 [(제목, 주소)]

    def add(self, url, source, company="", post=""):
        url = url.strip()
        it = self.items.setdefault(url, {"sources": set(), "company": "", "posts": set()})
        it["sources"].add(source)
        if company and not it["company"]:
            it["company"] = company
        if post:
            it["posts"].add(post)

    def count(self, source):
        return sum(1 for it in self.items.values() if source in it["sources"])


def external_links(page, cfg):
    """렌더링된 페이지에서 바깥으로 나가는 링크(제외 목록 빼고) [(주소, 글자)]"""
    links = page.eval_on_selector_all(
        "a[href]",
        "els => els.map(e => [e.href, (e.getAttribute('aria-label') || e.innerText || e.title || '').trim()])")
    return [(h, re.sub(r"\s+", " ", t)) for h, t in links if not excluded(h, cfg)]


def parse_popups(page_html):
    """메인 페이지에 박혀 있는 설정값에서 팝업 목록을 꺼낸다 (켜진 것만)"""
    text = page_html.replace('\\"', '"').replace("\\/", "/")
    i = text.find('"popups":[')
    if i < 0:
        return None
    try:
        arr, _ = json.JSONDecoder().raw_decode(text[i + len('"popups":'):])
    except ValueError:
        return None
    return [p for p in arr if isinstance(p, dict) and p.get("active") and not p.get("deleted")]


def goto(page, url):
    try:
        page.goto(url, wait_until="networkidle", timeout=45000)
    except Exception:
        # networkidle 이 안 와도(광고 스크립트 등) 화면은 떠 있을 수 있다
        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            return False
    page.wait_for_timeout(2500)
    return True


def collect_web(cfg, t):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="ko-KR", user_agent=UA, viewport={"width": 1366, "height": 900})
        page = ctx.new_page()

        # 1) 워드프레스 랜딩
        for url in cfg.get("landing_urls", []):
            t.add(url, "landing", "랜딩 페이지")
            if not goto(page, url):
                t.notes["landing"].append(f"{host_of(url)} 화면을 못 불러와 배너 주소를 못 모음")
                continue
            for href, text in external_links(page, cfg):
                if not same_site(host_of(href), host_of(url)):
                    t.add(href, "landing", company_from(text))

        # 2) 메인화면 + 팝업
        main = cfg["main_url"]
        t.add(main, "main", "황소티비 메인")
        if goto(page, main):
            pops = parse_popups(page.content())
            if pops is None:
                t.notes["main"].append("팝업 설정을 읽지 못함(사이트 구조 변경?)")
            else:
                for p in pops:
                    href = urljoin(main, (p.get("href") or "").strip()) if (p.get("href") or "").strip() else ""
                    t.popups.append((p.get("title") or "제목 없음", href))
                    if href and not excluded(href, cfg):
                        t.add(href, "main", company_from(p.get("title", "")) or "팝업")
            # 화면에 실제로 떠 있는 팝업/모달 안의 링크도 함께 (설정값과 겹치면 한 번만)
            for href in page.eval_on_selector_all(
                    "[class*=popup i] a[href], [id*=popup i] a[href], [class*=modal i] a[href], dialog a[href]",
                    "els => els.filter(e => e.offsetParent).map(e => e.href)"):
                if not excluded(href, cfg):
                    t.add(href, "main", "팝업")
        else:
            t.notes["main"].append("메인 화면을 못 불러와 팝업 주소를 못 모음")

        # 3) 스폰서 제휴사 (목록 화면 + 각 업체 상세 화면)
        purl = cfg["partners_url"]
        if goto(page, purl):
            details = set()
            for href, text in external_links(page, cfg):
                t.add(href, "partners", company_from(text))
            for href in page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)"):
                if re.search(r"/partners/events/ce-[\w-]+/?$", href) and same_site(host_of(href), host_of(purl)):
                    details.add(href.split("#")[0])
            for d in sorted(details):
                if goto(page, d):
                    for href, text in external_links(page, cfg):
                        t.add(href, "partners", company_from(text))
            if not t.count("partners"):
                t.notes["partners"].append("제휴업체 주소를 하나도 못 찾음(화면 구조 변경?)")
        else:
            t.notes["partners"].append("스폰서 제휴사 화면을 못 불러옴")

        browser.close()


TG_MSG = re.compile(r'<div class="tgme_widget_message_wrap.*?(?=<div class="tgme_widget_message_wrap|$)', re.S)
TG_LINK = re.compile(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', re.S)


def collect_telegram(cfg, t):
    since = datetime.now(timezone.utc) - timedelta(hours=cfg["telegram_lookback_hours"])
    for ch in cfg["telegram_channels"]:
        before, posts, pages = None, 0, 0
        while pages < cfg["telegram_max_pages"]:
            url = f"https://t.me/s/{ch}" + (f"?before={before}" if before else "")
            try:
                r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
                r.raise_for_status()
            except requests.RequestException as e:
                t.notes["telegram"].append(f"@{ch} 글 목록을 못 읽음 ({type(e).__name__})")
                break
            pages += 1
            blocks = TG_MSG.findall(r.text)
            if not blocks:
                break
            ids, old = [], False
            for b in blocks:
                m = re.search(r'data-post="[^/"]+/(\d+)"', b)
                tm = re.search(r'<time datetime="([^"]+)"', b)
                if not m:
                    continue
                pid = int(m.group(1))
                ids.append(pid)
                if tm and datetime.fromisoformat(tm.group(1)) < since:
                    old = True
                    continue
                posts += 1
                body = html.unescape(re.sub(r"<[^>]+>", " ", b))
                post_company = company_from(body)
                for href, inner in TG_LINK.findall(b):
                    href = html.unescape(href)
                    if not excluded(href, cfg):
                        name = company_from(html.unescape(re.sub(r"<[^>]+>", " ", inner))) or post_company
                        t.add(href, "telegram", name, f"{ch}/{pid}")
            if old or not ids:
                break
            before = min(ids)
        t.notes["telegram"].append(f"@{ch} 최근 {cfg['telegram_lookback_hours']}시간 글 {posts}개 확인")


# ───────────────────────── 접속 점검 ─────────────────────────

def judge_status(code):
    if code in (403, 429, 503):
        return "warn", f"제한응답({code})"
    if code == 451:
        return "down", "차단(451)"
    if code == 404:
        return "down", "접속실패(404 없는 페이지)"
    if code >= 500:
        return "down", f"접속실패(서버오류 {code})"
    if code >= 400:
        return "down", f"접속실패(HTTP {code})"
    return "up", "정상"


def describe_error(e):
    s = f"{type(e).__name__} {e}"
    if isinstance(e, requests.Timeout) or re.search(r"timed? ?out", s, re.I):
        return "접속실패(타임아웃)"
    if re.search(r"NameResolution|Name or service not known|nodename nor servname|getaddrinfo", s):
        return "접속실패(주소를 찾을 수 없음)"
    if isinstance(e, requests.exceptions.SSLError) or re.search(r"SSL|certificate", s, re.I):
        return "접속실패(보안인증서 오류)"
    if re.search(r"refused", s, re.I):
        return "접속실패(연결 거부)"
    if re.search(r"reset|aborted|RemoteDisconnected", s, re.I):
        return "접속실패(연결 끊김)"
    if isinstance(e, requests.TooManyRedirects):
        return "접속실패(리다이렉트 반복)"
    return "접속실패(" + type(e).__name__ + ")"


def check_one(url):
    started = time.time()
    last = None
    for attempt in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True, stream=True)
            ms = int((time.time() - started) * 1000)
            peek = ""
            if r.status_code in (403, 429, 503):
                try:
                    peek = r.raw.read(4000, decode_content=True).decode("utf-8", "ignore")
                except Exception:
                    peek = ""
            r.close()
            final = r.url
            res = {"url": url, "http": r.status_code, "final": final, "ms": ms, "redirect": ""}
            if KOREA_BLOCK_HOST.search(host_of(final)) or KOREA_BLOCK_TEXT.search(peek):
                return {**res, "status": "down", "note": "한국에서 차단됨(심의 차단 안내 페이지)"}
            if r.status_code in (403, 429, 503) and (
                    r.headers.get("cf-ray") or "cloudflare" in r.headers.get("server", "").lower()
                    or BOT_BLOCK_TEXT.search(peek)):
                # 사이트 방화벽(사람 확인 화면) = 한국에서 서버까지는 잘 닿았다는 뜻 → 정상
                return {**res, "status": "up", "note": "정상"}
            status, note = judge_status(r.status_code)
            if status == "up" and not same_site(host_of(final), host_of(url)):
                return {**res, "status": "redir", "note": "다른 주소로 넘어감", "redirect": bare_host(host_of(final))}
            return {**res, "status": status, "note": note}
        except requests.RequestException as e:
            last = e
            if attempt == 0:
                time.sleep(2)
    return {"url": url, "http": 0, "final": "", "ms": int((time.time() - started) * 1000),
            "status": "down", "note": describe_error(last), "redirect": ""}


def browser_recheck(results):
    """1차에서 '이상/제한'으로 나온 주소만 진짜 크롬으로 다시 열어본다 (오탐 줄이기)"""
    targets = [r for r in results if r["status"] in ("down", "warn") and "심의 차단" not in r["note"]]
    if not targets:
        return
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="ko-KR", user_agent=UA)
        for r in targets:
            page = ctx.new_page()
            try:
                resp = page.goto(r["url"], wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(3000)
                final = page.url
                code = resp.status if resp else 0
                body = page.content()[:20000]
                if KOREA_BLOCK_HOST.search(host_of(final)) or KOREA_BLOCK_TEXT.search(body):
                    r.update(status="down", note="한국에서 차단됨(심의 차단 안내 페이지)", final=final)
                elif code and (code < 400 or BOT_BLOCK_TEXT.search(body)):
                    if same_site(host_of(final), host_of(r["url"])):
                        r.update(status="up", note="정상(브라우저 확인)", final=final, http=code)
                    else:
                        r.update(status="redir", note="다른 주소로 넘어감(브라우저 확인)",
                                 redirect=bare_host(host_of(final)), final=final, http=code)
            except Exception:
                pass  # 브라우저로도 안 열리면 1차 판정 유지
            finally:
                page.close()
        browser.close()


# ───────────────────────── 한국 IP 확인 ─────────────────────────

def exit_ip():
    for u in ("https://ipinfo.io/json", "https://ipapi.co/json/"):
        try:
            d = requests.get(u, timeout=10, headers={"User-Agent": UA}).json()
            return {"ip": d.get("ip", ""), "country": d.get("country") or d.get("country_code", ""),
                    "city": d.get("city", ""), "org": d.get("org", "")}
        except Exception:
            continue
    return {"ip": "", "country": "", "city": "", "org": ""}


# ───────────────────────── 보고 정리 ─────────────────────────

def dom(url):
    """보기 좋은 도메인 표기: https://www.a.com/?code=x → a.com"""
    return bare_host(host_of(url))


def next_run(now):
    for h in SCHEDULE_HOURS:
        if now.hour < h:
            return f"{h:02d}:00"
    return f"내일 {SCHEDULE_HOURS[0]:02d}:00"


def build_summary(cfg, ipinfo, t, results):
    """카드와 설명글이 함께 쓰는 정리본"""
    by_url = {r["url"]: r for r in results}
    now = datetime.now(KST)
    cnt = {k: sum(1 for r in results if r["status"] == k) for k in ICON}

    # 업체별: 사이트(스폰서·랜딩·팝업)에 걸린 주소 / 채널에 걸린 주소
    companies = {}
    for url, it in t.items.items():
        if it["sources"] == {"main"} and url == cfg["main_url"]:
            continue
        name = it["company"] or dom(url)
        c = companies.setdefault(name, {"site": {}, "channel": {}})
        if it["sources"] & {"partners", "landing", "main"}:
            c["site"][dom(url)] = by_url[url]
        if "telegram" in it["sources"]:
            c["channel"][dom(url)] = by_url[url]
    # 같은 도메인을 가진 이름 없는 항목은 이름 있는 업체로 합친다
    for name in [n for n in companies if "." in n]:
        for other, c in companies.items():
            if other != name and "." not in other and (name in c["site"] or name in c["channel"]):
                for k in ("site", "channel"):
                    c[k].update(companies[name][k])
                companies[name] = None
                break
    companies = {k: v for k, v in companies.items() if v}

    mismatch = []
    for name, c in companies.items():
        s, ch = set(c["site"]), set(c["channel"])
        if s and ch and s != ch:
            mismatch.append((name, "사이트 " + ", ".join(sorted(s)) + " / 채널 " + ", ".join(sorted(ch))))
        elif ch and not s:
            mismatch.append((name, "채널에만 있음(사이트 스폰서 목록에 없음)"))

    order = lambda kv: (0 if kv[1]["site"] else 1, kv[0])
    problems = []
    for r in results:
        if r["status"] in ("down", "warn", "redir"):
            it = t.items[r["url"]]
            name = it["company"] or ""
            where = " · ".join(SOURCES[s] for s in SOURCES if s in it["sources"])
            problems.append({**r, "name": name, "where": where, "dom": dom(r["url"])})
    problems.sort(key=lambda p: {"down": 0, "warn": 1, "redir": 2}[p["status"]])

    server = os.getenv("VPN_SERVER", "").replace(".nordvpn.com", "")
    return {
        "title": cfg["title"], "now": now, "next": next_run(now),
        "ip": ipinfo.get("ip", ""), "city": ipinfo.get("city", ""), "server": server,
        "cnt": cnt, "total": len(results),
        "main": by_url.get(cfg["main_url"]), "main_dom": dom(cfg["main_url"]),
        "popups": t.popups,
        "companies": sorted(companies.items(), key=order),
        "mismatch": mismatch, "problems": problems,
        "notes": [n for k in SOURCES for n in t.notes[k]],
    }


def esc(s):
    return html.escape(str(s), quote=False)


WEEK = "월화수목금토일"


def build_caption(S):
    now = S["now"]
    c = S["cnt"]
    ip = f"🇰🇷 {esc(S['ip'])}" + (f" ({esc(S['server'])})" if S["server"] else "")
    lines = [f"<b>🐂 {esc(S['title'])}</b> · {now:%m/%d}({WEEK[now.weekday()]}) {now:%H:%M}",
             f"{ip} · 주소 {S['total']}개 · ✅{c['up']} ⚠️{c['warn']} ❌{c['down']} 🔀{c['redir']}"]
    bad = [p for p in S["problems"] if p["status"] in ("down", "warn")]
    if bad:
        lines.append("")
        for p in bad:
            who = f"{esc(p['name'])} " if p["name"] else ""
            lines.append(f"{ICON[p['status']]} {who}<code>{esc(p['dom'])}</code> — {esc(p['note'])} ({esc(p['where'])})")
    else:
        lines += ["", "✅ 모든 주소 한국에서 정상 접속"]
    redir = [p for p in S["problems"] if p["status"] == "redir"]
    for p in redir:
        lines.append(f"🔀 {esc(p['name'])} <code>{esc(p['dom'])}</code> → <code>{esc(p['redirect'])}</code>")
    if S["mismatch"]:
        lines += ["", "<b>🔗 사이트·채널 주소 확인 필요</b>"]
        lines += [f"• {esc(n)}: {esc(m)}" for n, m in S["mismatch"]]
    return "\n".join(lines)


def send_text(token, chat, text):
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20, json={
        "chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True})
    if not r.ok:  # 서식 문제면 글자만이라도 보낸다
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20, json={
            "chat_id": chat, "text": re.sub(r"<[^>]+>", "", text), "disable_web_page_preview": True})
        log("텔레그램 서식 오류로 글자만 보냄:", r.status_code)


def send_report(text, png=None):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
    if os.getenv("DRY_RUN") or not token or not chat:
        log("── 보고 미리보기 (텔레그램 미발송) ──\n" + re.sub(r"<[^>]+>", "", text))
        return
    if png:
        cap = text if len(text) <= 1000 else text[:text.rfind("\n", 0, 1000)]
        with open(png, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendPhoto", timeout=60,
                              data={"chat_id": chat, "caption": cap, "parse_mode": "HTML"},
                              files={"photo": ("card.png", f, "image/png")})
        if r.ok:
            if len(cap) < len(text):  # 설명글이 길면 나머지는 이어서 글로
                send_text(token, chat, text[len(cap):].strip())
            return
        log("카드 발송 실패, 글로 보냄:", r.status_code)
    send_text(token, chat, text)


def main():
    cfg = load_config()
    expect = os.getenv("EXPECT_COUNTRY", "KR")
    ipinfo = exit_ip()
    log(f"출구 국가: {ipinfo['country'] or '확인불가'}")
    if expect and ipinfo["country"] != expect:
        send_report(f"⚠️ <b>{esc(cfg['title'])}</b> 건너뜀\n한국 IP 연결에 실패해서 이번 회차는 점검하지 않았습니다 "
                    f"(현재 출구 국가: {esc(ipinfo['country'] or '확인불가')}). 다음 회차에 다른 한국 서버로 다시 시도합니다.")
        return 0

    t = Targets()
    collect_web(cfg, t)
    collect_telegram(cfg, t)
    log("모은 주소:", {SOURCES[k]: t.count(k) for k in SOURCES}, "중복 제외", len(t.items))

    with cf.ThreadPoolExecutor(10) as ex:
        results = list(ex.map(check_one, list(t.items)))
    browser_recheck(results)
    log("결과:", {k: sum(1 for r in results if r["status"] == k) for k in ICON})

    S = build_summary(cfg, ipinfo, t, results)
    png = None
    try:
        import card
        png = card.render(S, os.path.join(HERE, "card.png"))
    except Exception as e:  # 카드가 안 만들어져도 글 보고는 나간다
        log("카드 생성 실패:", type(e).__name__, e)
    send_report(build_caption(S), png)
    return 0


if __name__ == "__main__":
    sys.exit(main())
