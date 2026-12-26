"""황소티비 도메인 자동점검.

한국 IP(NordVPN 한국 서버, 깃허브 Actions에서 매번 다른 서버로 연결)로
아래 곳에 걸린 주소를 모아서 실제로 열리는지 확인하고 텔레그램 채널로 보고한다.

  1) 구글애즈 광고랜딩페이지 (config.json landings, 2개 이상이면 -1, -2 …)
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
    "sheet": "제휴사정보 시트",
    "main": "메인화면·팝업",
    "banner": "메인 배너",
    "partners": "스폰서 제휴사",
    "telegram": "텔레그램 채널",
}
LAND_NAME = "구글애즈 광고랜딩페이지"
LANDS = []  # [(키, 이름, 짧은 이름, 주소)] — load_config 가 채운다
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
        cfg = json.load(f)
    set_landings(cfg.get("landings", []))
    return cfg


def set_landings(urls):
    """광고랜딩페이지 이름 붙이기: 1개면 번호 없이, 2개 이상이면 적힌 순서대로 -1, -2 …"""
    for k, *_ in LANDS:
        SOURCES.pop(k, None)
    LANDS.clear()
    for i, url in enumerate(urls, 1):
        no = f"-{i}" if len(urls) > 1 else ""
        LANDS.append((f"land{i}", LAND_NAME + no, "광고랜딩" + no, url))
        SOURCES[f"land{i}"] = LAND_NAME + no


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

    def __init__(self, ignore=()):
        self.ignore = set(ignore)  # 보고에서 뺄 업체 (config.json ignore_companies)
        self.items = {}  # url -> {"sources": set, "company": str, "posts": set}
        self.notes = {k: [] for k in SOURCES}  # 출처별 안내 문구
        self.go = {}  # 사이트 경유 주소(/go/…) -> 실제 업체 주소
        self.popups = []  # 켜진 팝업 [(제목, 주소)]

    def add(self, url, source, company="", post=""):
        url = url.strip()
        if company in self.ignore:
            return
        it = self.items.setdefault(url, {"sources": set(), "company": "", "posts": set()})
        it["sources"].add(source)
        if company and not it["company"]:
            it["company"] = company
        if post:
            it["posts"].add(post)

    def count(self, source):
        return sum(1 for it in self.items.values() if source in it["sources"])


def real_url(url, t, src):
    """사이트가 업체 링크를 bulltv24.com/go/… 경유 주소로 걸어 두므로(2026-12-19~) 실제로 넘어가는 주소를 알아낸다"""
    if not re.match(r"https?://[^/]+/go/[^/?#]+", url):
        return url
    if url not in t.go:
        t.go[url] = ""
        for i in range(3):
            try:
                r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False)
                t.go[url] = urljoin(url, r.headers.get("Location", "")) if r.is_redirect else ""
                break
            except requests.RequestException:
                time.sleep(2)
    if not t.go[url]:
        note = f"{SOURCES[src]} 경유 주소가 업체로 연결 안 됨: {url}"
        if note not in t.notes[src]:
            t.notes[src].append(note)
    return t.go[url] or url


def external_links(page, cfg, t, src, selector="a[href]"):
    """렌더링된 페이지에서 바깥으로 나가는 링크(제외 목록 빼고) [(주소, 글자)]"""
    links = page.eval_on_selector_all(
        selector,
        "els => els.map(e => [e.href, (e.getAttribute('aria-label') || e.innerText || e.title || '').trim()])")
    links = [(real_url(h, t, src), re.sub(r"\s+", " ", txt)) for h, txt in links]
    return [(h, txt) for h, txt in links if not excluded(h, cfg)]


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

        # 1) 구글애즈 광고랜딩페이지
        for src, _, _, url in LANDS:
            t.add(url, src, SOURCES[src])
            if not goto(page, url):
                t.notes[src].append(f"{SOURCES[src]} 화면을 못 불러와 배너 주소를 못 모음")
                continue
            for href, text in external_links(page, cfg, t, src):
                if not same_site(host_of(href), host_of(url)):
                    t.add(href, src, company_from(text))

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
                    href = real_url(href, t, "main") if href else ""
                    if href and not excluded(href, cfg):
                        t.add(href, "main", company_from(p.get("title", "")) or "팝업")
            # 화면에 실제로 떠 있는 팝업/모달 안의 링크도 함께 (설정값과 겹치면 한 번만)
            for href in page.eval_on_selector_all(
                    "[class*=popup i] a[href], [id*=popup i] a[href], [class*=modal i] a[href], dialog a[href]",
                    "els => els.filter(e => e.offsetParent).map(e => e.href)"):
                href = real_url(href, t, "main")
                if not excluded(href, cfg):
                    t.add(href, "main", "팝업")
            # 메인 화면에 노출되는 업체 배너(이미지 링크) — 업체 이름은 그림 설명(alt)에서
            for href, alt in page.eval_on_selector_all(
                    "a[href]",
                    "els => els.filter(e => e.querySelector('img')).map(e => [e.href, (e.querySelector('img').alt || e.getAttribute('aria-label') || e.innerText || '').trim()])"):
                href = real_url(href, t, "banner")
                if href.startswith("http") and not same_site(host_of(href), host_of(main)) \
                        and not excluded(href, cfg) and host_of(href) not in ("t.me", "telegram.me"):
                    t.add(href, "banner", company_from(alt) or (alt if 0 < len(alt) <= 12 else ""))
            if not t.count("banner"):
                t.notes["banner"].append("메인 화면에서 업체 배너를 못 찾음(화면 구조 변경?)")
        else:
            t.notes["main"].append("메인 화면을 못 불러와 팝업·배너 주소를 못 모음")

        # 3) 스폰서 제휴사 (목록 화면 + 각 업체 상세 화면)
        purl = cfg["partners_url"]
        if goto(page, purl):
            details = set()

            def grab():  # 본문만 본다(화면 가장자리의 광고 배너는 '메인 배너'와 같은 것이라 뺌)
                for href, text in external_links(page, cfg, t, "partners", "main a[href]"):
                    t.add(href, "partners", company_from(text))
                for href in page.eval_on_selector_all("main a[href]", "els => els.map(e => e.href)"):
                    if re.search(r"/partners/events/ce-[\w-]+/?$", href) and same_site(host_of(href), host_of(purl)):
                        details.add(href.split("#")[0])
            grab()
            # 업체 고르기 버튼을 하나씩 눌러 업체별 화면의 주소를 모은다
            picks = page.locator("main button.cb-pick")
            for i in range(picks.count()):
                try:
                    picks.nth(i).click(timeout=5000)
                    page.wait_for_timeout(700)
                    grab()
                except Exception as ex:
                    log("스폰서 업체 버튼 누르기 실패:", i, type(ex).__name__)
            for d in sorted(details):
                if goto(page, d):
                    for href, text in external_links(page, cfg, t, "partners", "main a[href]"):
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
        return "응답 없음(너무 느림)"
    if re.search(r"NameResolution|Name or service not known|nodename nor servname|getaddrinfo", s):
        return "도메인이 서버에 연결 안 됨"
    if isinstance(e, requests.exceptions.SSLError) or re.search(r"SSL|certificate", s, re.I):
        return "보안인증서(https) 오류"
    if re.search(r"refused", s, re.I):
        return "서버가 접속을 거부함"
    if re.search(r"reset|aborted|RemoteDisconnected", s, re.I):
        return "접속 중 끊김"
    if isinstance(e, requests.TooManyRedirects):
        return "주소가 계속 돌기만 함"
    return "안 열림(" + type(e).__name__ + ")"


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


def post_no(p):
    try:
        return int(str(p).rsplit("/", 1)[-1])
    except ValueError:
        return 0


def show(url):
    """보여주기용 주소: https://www. 와 레퍼럴 코드까지 원래 주소 그대로"""
    return url.strip()


def next_run(now):
    """다음 회차 시각. 깃허브가 몇 분 일찍/늦게 돌려도(08:57 등) 지금 회차를 '다음'으로 적지 않게 1시간 여유"""
    m = now.hour * 60 + now.minute + 60
    for h in SCHEDULE_HOURS:
        if h * 60 > m:
            return f"{h}시"
    return f"내일 {SCHEDULE_HOURS[0]}시"


def build_summary(cfg, ipinfo, t, results):
    """카드와 설명글이 함께 쓰는 정리본"""
    by_url = {r["url"]: r for r in results}
    now = datetime.now(KST)
    cnt = {k: sum(1 for r in results if r["status"] == k) for k in ICON}

    # 업체별: 사이트(스폰서·랜딩·팝업)에 걸린 주소 / 채널에 걸린 주소
    lands = [k for k, *_ in LANDS]
    keys = ("ref", "site", "banner", *lands, "channel")
    companies = {}
    for url, it in t.items.items():
        if it["sources"] == {"main"} and url == cfg["main_url"]:
            continue
        if url in [u for *_, u in LANDS] and it["sources"] <= set(lands):
            continue
        name = it["company"] or dom(url)
        c = companies.setdefault(name, {k: {} for k in keys})
        if "sheet" in it["sources"]:
            c["ref"][show(url)] = by_url[url]
        if it["sources"] & {"partners", "main"}:
            c["site"][show(url)] = by_url[url]
        if "banner" in it["sources"]:
            c["banner"][show(url)] = by_url[url]
        for k in lands:
            if k in it["sources"]:
                c[k][show(url)] = by_url[url]
        if "telegram" in it["sources"]:
            c["channel"][show(url)] = by_url[url]
            c.setdefault("_post", {})[show(url)] = max(post_no(p) for p in it["posts"]) if it["posts"] else 0
    # 이름을 못 찾은 항목(이름이 도메인)은 같은 도메인을 쓰는 업체로 합친다
    for name in [n for n in companies if "." in n]:
        for other, c in companies.items():
            if other != name and "." not in other and any(
                    bare_host(host_of("https://" + re.sub(r"^https?://", "", u))) == name
                    for k in keys for u in c[k]):
                for k in keys:
                    c[k].update(companies[name][k])
                c.setdefault("_post", {}).update(companies[name].get("_post", {}))
                companies[name] = None
                break
    companies = {k: v for k, v in companies.items() if v}
    # 채널은 업체별 가장 최근 글의 주소만 본다(예전 글에 남은 옛 주소는 이미 바뀐 것으로 봄)
    for c in companies.values():
        posts = c.pop("_post", {})
        if posts:
            last = max(posts.values())
            c["channel"] = {u: r for u, r in c["channel"].items() if posts.get(u, 0) == last}

    def doms(urls):
        return {bare_host(host_of("https://" + re.sub(r"^https?://", "", u))) for u in urls}

    where_keys = [("스폰서", "site"), ("메인 배너", "banner"), *[(short, k) for k, _, short, _ in LANDS], ("채널", "channel")]
    mismatch = []  # (업체, 종류, 설명) 종류: sheet_diff / no_sheet / not_posted
    for name, c in companies.items():
        r = doms(c["ref"])
        posted = any(c[k] for k in keys[1:])
        if r:
            wrong = [w for w, k in where_keys if c[k] and doms(c[k]) != r]
            refq = {re.split(r"[?#]", u, 1)[1] for u in c["ref"] if "?" in u}
            noref = [w for w, k in where_keys
                     if refq and any(not any(q in u for q in refq) for u in c[k])]
            if wrong:
                mismatch.append((name, "sheet_diff", "/".join(wrong) + " 주소가 시트와 다름"))
            elif noref:
                mismatch.append((name, "no_ref", "/".join(noref) + " 주소에 레퍼럴 코드 빠짐"))
            elif not posted:
                mismatch.append((name, "not_posted", "스폰서 화면·랜딩·채널 어디에도 없음"))
        elif posted:
            mismatch.append((name, "no_sheet", "시트에 없는 업체"))

    # 곳마다 시트 업체가 다 보이는지. 하나라도 못 읽었으면 '모두 같음'이라고 하지 않는다
    official = [n for n, c in companies.items() if c["ref"]]
    same, missing = ["시트"], []
    for w, k in where_keys:
        w = {"스폰서": "스폰서 화면"}.get(w, w)
        none = [n for n in official if not companies[n][k]]
        if len(none) < len(official):
            same.append(w)
        if none and official:
            missing.append((w, none if len(none) < len(official) else []))

    order = lambda kv: (0 if kv[1]["ref"] else 1, 0 if kv[1]["site"] else 1, kv[0])
    problems = []
    for r in results:
        if r["status"] in ("down", "warn", "redir"):
            it = t.items[r["url"]]
            name = it["company"] or ""
            where = " · ".join(SOURCES[s] for s in SOURCES if s in it["sources"])
            problems.append({**r, "name": name, "where": where, "dom": show(r["url"])})
    problems.sort(key=lambda p: {"down": 0, "warn": 1, "redir": 2}[p["status"]])

    server = os.getenv("VPN_SERVER", "").replace(".nordvpn.com", "")
    return {
        "title": cfg["title"], "now": now, "next": next_run(now),
        "ip": ipinfo.get("ip", ""), "city": ipinfo.get("city", ""), "server": server,
        "cnt": cnt, "total": len(results),
        "main": by_url.get(cfg["main_url"]), "main_dom": cfg["main_url"],
        "popups": t.popups,
        "landings": [(name, u, by_url.get(u)) for _, name, _, u in LANDS],
        "landkeys": [(k, name, short) for k, name, short, _ in LANDS],
        "same": same, "missing": missing,
        "companies": sorted(companies.items(), key=order),
        "mismatch": mismatch, "problems": problems,
        "notes": [n for k in SOURCES for n in t.notes[k]],
    }


def esc(s):
    return html.escape(str(s), quote=False)


WEEK = "월화수목금토일"

# 텔레그램 프리미엄(커스텀) 이모지 — 황소 봇들이 쓰는 것과 같은 id. 안 되는 곳에서는 뒤의 기본 이모지로 보인다.
PE = {
    "bull": ("6086996246537445169", "🐂"),   # 움직이는 황소 (공식 로고)
    "ok": ("5386623540260781985", "✅"),
    "down": ("5413385292503623006", "🔴"),
    "warn": ("5271655271565904662", "⚡"),
    "redir": ("5375338737028841420", "🔄"),
    "chart": ("5231200819986047254", "📊"),
    "time": ("5373236586760651455", "⏱"),
    "target": ("5310278924616356636", "🎯"),
    "notice": ("5424818078833715060", "📣"),
    "tg": ("5330237710655306682", "✈️"),
    "star": ("5395462686035168121", "⭐"),
}
SLAND_NAME = "구글애즈 광고랜딩페이지"
LANDS = []  # [(키, 이름, 짧은 이름, 주소)] — load_config 가 채운다
ICON = {"up": "ok", "warn": "warn", "down": "down", "redir": "redir"}
TAGNAME = {"sheet_diff": "시트와 다름", "no_sheet": "시트에 없음", "not_posted": "미게시", "no_ref": "레퍼럴 빠짐"}


def e(key):
    eid, alt = PE[key]
    return f'<tg-emoji emoji-id="{eid}">{alt}</tg-emoji>'


def plain_emoji(text):
    """커스텀 이모지를 못 쓰는 경우를 위한 기본 이모지 버전"""
    return re.sub(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', r"\1", text)


def visible_len(text):
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def build_caption(S):
    """(사진 설명글, 이어서 보낼 상세글 또는 '') — 설명글은 텔레그램 한도(1024자) 안으로"""
    now, c = S["now"], S["cnt"]
    head = [f"{e('bull')} <b>{esc(S['title'])}</b>",
            f"{e('time')} {now:%m/%d}({WEEK[now.weekday()]}) {now:%H:%M} 점검 · 다음 점검 {esc(S['next'])}",
            f"{e('target')} 한국 IP <code>{esc(S['ip'])}</code>" + (f" ({esc(S['server'])})" if S["server"] else "")]

    summary = f"주소 {S['total']}개 중 <b>정상 {c['up']}</b>"
    if c["down"]:
        summary += f" · <b>안 열림 {c['down']}</b>"
    if c["warn"]:
        summary += f" · <b>제한 {c['warn']}</b>"
    if c["redir"]:
        summary += f" · <b>주소 바뀜 {c['redir']}</b>"
    body = ["", f"{e('chart')} {summary}"]

    bad = [p for p in S["problems"] if p["status"] in ("down", "warn")]
    if bad:
        body += ["", f"{e('down')} <b>안 열리는 주소 {len(bad)}개</b>"]
        for p in bad:
            who = esc(p["name"]) if p["name"] else "주소"
            body.append(f"• <b>{who}</b> — {esc(p['note'])}\n   <code>{esc(p['dom'])}</code>")
    for p in [p for p in S["problems"] if p["status"] == "redir"]:
        body.append(f"{e('redir')} <b>{esc(p['name'])}</b> 다른 주소로 넘어감\n"
                    f"   <code>{esc(p['dom'])}</code> → <code>{esc(show(p['final']))}</code>")

    # 정상인 것 한눈에
    ok = []
    m = S.get("main")
    if m and m["status"] == "up":
        ok.append(f"• 메인화면 <code>{esc(S['main_dom'])}</code>")
    for label, url, r in S.get("landings", []):
        if r and r["status"] == "up":
            ok.append(f"• {esc(label)} <code>{esc(url)}</code>")
    comps = S["companies"]
    good = [n for n, cc in comps if all(r["status"] == "up" for k in cc for r in cc[k].values())]
    if comps:
        if len(good) == len(comps):
            ok.append(f"• 제휴업체 {len(comps)}곳 주소 전부 ({', '.join(esc(n) for n in good)})")
        elif good:
            ok.append(f"• 제휴업체 {len(comps)}곳 중 {len(good)}곳 ({', '.join(esc(n) for n in good)})")
    if ok:
        body += ["", f"{e('ok')} <b>정상</b>"] + ok

    detail = []
    if not S["mismatch"] and len(S["same"]) > 1:
        body += ["", f"{e('target')} <b>주소 비교</b> — {esc(' · '.join(S['same']))} 모두 같음"]
    if S["missing"]:
        body += ["", f"{e('warn')} <b>업체 주소를 못 찾은 곳</b>"]
        body += [f"• {esc(w)} — {esc(', '.join(names)) if names else '업체 전부 (직접 확인 필요)'}" for w, names in S["missing"]]
    if S["mismatch"]:
        comps = dict(S["companies"])
        rows = []
        for n, kind, _ in S["mismatch"]:
            cc = comps[n]
            rows.append(f"<b>{esc(n)}</b> · {TAGNAME[kind]}")
            if cc["ref"]:
                rows.append("시트    " + "  ".join(f"<code>{esc(u)}</code>" for u in sorted(cc["ref"])))
            if cc["site"]:
                rows.append("스폰서  " + "  ".join(f"<code>{esc(u)}</code>" for u in sorted(cc["site"])))
            if cc["banner"]:
                rows.append("메인배너 " + "  ".join(f"<code>{esc(u)}</code>" for u in sorted(cc["banner"])))
            for k, _, short in S["landkeys"]:
                if cc[k]:
                    rows.append(short + " " + "  ".join(f"<code>{esc(u)}</code>" for u in sorted(cc[k])))
            if cc["channel"]:
                rows.append("채널    " + "  ".join(f"<code>{esc(u)}</code>" for u in sorted(cc["channel"])))
        detail = ["", f"{e('notice')} <b>시트 기준 주소 확인 필요 {len(S['mismatch'])}곳</b>",
                  "<blockquote expandable>" + "\n".join(rows) + "</blockquote>"]

    caption = "\n".join(head + body + detail)
    if visible_len(caption) <= 1000:
        return caption, ""
    caption = "\n".join(head + body)
    if visible_len(caption) > 1000:  # 문제가 아주 많을 때: 숫자만 사진에, 목록은 글로
        return "\n".join(head), "\n".join(body + detail).strip()
    return caption, "\n".join(detail).strip()


POST_FILE = os.path.join(HERE, "premium_post.json")


def remember(chat, mid, text):
    """채널에서는 봇 글의 프리미엄 이모지가 빠진다 → 황소 프리미엄 편집기(주인 계정)가 이 파일을 읽어 글을 고쳐 입힌다"""
    try:
        posts = json.load(open(POST_FILE, encoding="utf-8"))
    except Exception:
        posts = []
    now = time.time()
    posts = [p for p in posts if now - p.get("t", 0) < 86400][-20:]
    posts.append({"chat": int(chat), "id": int(mid), "text": text, "t": int(now)})
    json.dump(posts, open(POST_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def tg(token, method, data, files=None):
    """VPN 위에서 가끔 연결이 끊겨서 몇 번 다시 시도"""
    for i in range(4):
        try:
            for f in (files or {}).values():
                fh = f[1] if isinstance(f, tuple) else f
                if hasattr(fh, "seek"):
                    fh.seek(0)
            return requests.post(f"https://api.telegram.org/bot{token}/{method}", timeout=60, data=data, files=files)
        except requests.exceptions.RequestException as ex:
            if i == 3:
                raise
            print(f"텔레그램 전송 재시도 {i + 1}: {type(ex).__name__}")
            time.sleep(5 * (i + 1))


def send_text(token, chat, text):
    base = {"chat_id": chat, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    r = tg(token, "sendMessage", {**base, "text": plain_emoji(text)})
    if r.ok:
        remember(chat, r.json()["result"]["message_id"], text)
        return
    log("글 발송 실패:", r.status_code, r.text[:200])
    tg(token, "sendMessage", {"chat_id": chat, "text": html.unescape(re.sub(r"<[^>]+>", "", plain_emoji(text)))})


def send_report(caption, extra="", png=None):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
    if os.getenv("DRY_RUN") or not token or not chat:
        log("── 보고 미리보기 (텔레그램 미발송) ──\n" + html.unescape(re.sub(r"<[^>]+>", "", caption + "\n" + extra)))
        return
    if png:
        with open(png, "rb") as f:
            r = tg(token, "sendPhoto", {"chat_id": chat, "caption": plain_emoji(caption), "parse_mode": "HTML"},
                   files={"photo": ("card.png", f, "image/png")})
        if r.ok:
            remember(chat, r.json()["result"]["message_id"], caption)
            if extra:
                send_text(token, chat, extra)
            return
        log("카드 발송 실패, 글로 보냄:", r.status_code, r.text[:200])
    send_text(token, chat, caption + ("\n" + extra if extra else ""))


def main():
    cfg = load_config()
    expect = os.getenv("EXPECT_COUNTRY", "KR")
    ipinfo = exit_ip()
    log(f"출구 국가: {ipinfo['country'] or '확인불가'}")
    if expect and ipinfo["country"] != expect:
        send_report(f"⚠️ <b>{esc(cfg['title'])} · 이번 회차 건너뜀</b>\n한국 IP 연결에 실패해서 점검하지 않았습니다 "
                    f"(현재 출구 국가: {esc(ipinfo['country'] or '확인불가')}).\n다음 회차에 다른 한국 서버로 다시 시도합니다.")
        return 0

    t = Targets(cfg.get("ignore_companies", []))
    for name, url in cfg.get("official", {}).items():  # 시트 기준 주소도 같이 점검
        t.add(url, "sheet", name)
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
    caption, extra = build_caption(S)
    send_report(caption, extra, png)
    return 0


if __name__ == "__main__":
    sys.exit(main())
