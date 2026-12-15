import re
"""점검 결과 이미지 카드 (1080px 폭, 황소TV 다크·레드 톤)"""
import os

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
W, P = 1080, 48

BG = (14, 15, 18)
PANEL = (23, 25, 31)
LINE = (38, 42, 51)
TEXT = (242, 243, 245)
SUB = (150, 156, 166)
MUTED = (96, 102, 112)
BRAND = (225, 29, 42)
COLOR = {"up": (34, 197, 94), "warn": (245, 158, 11), "down": (239, 68, 68), "redir": (59, 130, 246)}
LABEL = {"up": "정상", "warn": "제한", "down": "안 열림", "redir": "주소변경"}
WEEK = "월화수목금토일"

FONT_FILES = [  # (일반, 굵게) — 깃허브(우분투 fonts-noto-cjk) / 맥
    (("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 1),
     ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 1)),
    (("/System/Library/Fonts/AppleSDGothicNeo.ttc", 0),
     ("/System/Library/Fonts/AppleSDGothicNeo.ttc", 6)),
]
_cache = {}


def font(size, bold=False):
    key = (size, bold)
    if key not in _cache:
        for pair in FONT_FILES:
            path, idx = pair[1 if bold else 0]
            if os.path.exists(path):
                _cache[key] = ImageFont.truetype(path, size, index=idx)
                break
        else:
            raise RuntimeError("한글 글꼴을 찾지 못함 (fonts-noto-cjk 설치 필요)")
    return _cache[key]


def tw(d, text, f):
    return d.textlength(text, font=f)


def fit(d, text, f, width):
    """폭을 넘으면 …로 자른다"""
    if tw(d, text, f) <= width:
        return text
    while text and tw(d, text + "…", f) > width:
        text = text[:-1]
    return text + "…"


def dot(d, x, y, status, r=7):
    d.ellipse((x - r, y - r, x + r, y + r), fill=COLOR[status])


def pill(d, x, y, text, f, fg, bg, pad_x=16, h=40, anchor_right=False):
    w = tw(d, text, f) + pad_x * 2
    if anchor_right:
        x -= w
    d.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=bg)
    d.text((x + pad_x, y + h / 2), text, font=f, fill=fg, anchor="lm")
    return w


def mix(c, a, base=PANEL):
    return tuple(int(base[i] + (c[i] - base[i]) * a) for i in range(3))


def render(S, out_path):
    comps = S["companies"]
    mism = {n: kind for n, kind, _ in S["mismatch"]}
    LH = 40  # 주소 한 줄 높이
    ROWS = [(lab, key) for lab, key in (("시트", "ref"), ("스폰서", "site"), ("배너", "banner"), ("WP랜딩", "land"), ("애즈", "ads"), ("채널", "channel"))
            if key in ("ref", "site", "channel") or any(c[key] for _, c in comps)]
    row_h = []
    for name, c in comps:
        n = sum(max(len(c[k]), 1) for _, k in ROWS)
        row_h.append(max(22 + n * LH + 12, 112 if name in mism else 0))
    popup_lines = max(1, len(S["popups"]))
    H = (200 + 66 + 150 + 30 + (96 + popup_lines * 34) + 30 + ((60 + len(S.get("landings", [])) * 50 + 30) if S.get("landings") else 0)
         + 70 + 50 + sum(row_h) + 30 + (len(S["notes"]) * 34) + 90)

    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)

    # ── 머리: 로고 · 제목 · 종합 판정
    for i in range(200):  # 위쪽에 은은한 붉은 빛
        a = max(0, 1 - i / 200) * 0.22
        d.line((0, i, W, i), fill=mix(BRAND, a, BG))
    try:
        logo = Image.open(os.path.join(HERE, "assets", "logo.png")).convert("RGB").resize((112, 112))
        mask = Image.new("L", (112, 112), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, 111, 111), fill=255)
        im.paste(logo, (P, 44), mask)
        tx = P + 112 + 24
    except Exception:
        tx = P
    now = S["now"]
    d.text((tx, 58), "도메인 접속 점검", font=font(46, True), fill=TEXT)
    d.text((tx, 118), f"황소티비 · {now:%m/%d}({WEEK[now.weekday()]}) {now:%H:%M}",
           font=font(26), fill=SUB)
    bad = S["cnt"]["down"] + S["cnt"]["warn"]
    if S["cnt"]["down"]:
        txt, col = f"안 열림 {S['cnt']['down']}개", COLOR["down"]
    elif S["cnt"]["warn"]:
        txt, col = f"제한 {S['cnt']['warn']}건", COLOR["warn"]
    else:
        txt, col = "전부 정상", COLOR["up"]
    pill(d, W - P, 76, txt, font(28, True), (255, 255, 255), col, pad_x=22, h=56, anchor_right=True)

    # ── 점검 IP 줄
    y = 200
    d.rounded_rectangle((P, y, W - P, y + 50), radius=14, fill=PANEL)
    x = P + 16
    x += pill(d, x, y + 9, "KR", font(20, True), (255, 255, 255), BRAND, pad_x=10, h=32) + 14
    ip = f"한국 IP {S['ip']}" + (f" · {S['server']}" if S["server"] else "") + (f" · {S['city']}" if S["city"] else "")
    d.text((x, y + 25), ip, font=font(24), fill=TEXT, anchor="lm")
    d.text((W - P - 18, y + 25), f"다음 점검 {S['next']}", font=font(22), fill=SUB, anchor="rm")

    # ── 숫자 타일 4개
    y += 66
    gap = 16
    tile_w = (W - 2 * P - 3 * gap) / 4
    for i, k in enumerate(("up", "warn", "down", "redir")):
        x0 = P + i * (tile_w + gap)
        n = S["cnt"][k]
        d.rounded_rectangle((x0, y, x0 + tile_w, y + 130), radius=18,
                            fill=mix(COLOR[k], 0.16) if n and k != "up" else PANEL,
                            outline=COLOR[k] if n and k != "up" else LINE, width=2)
        dot(d, x0 + 30, y + 34, k, r=8)
        d.text((x0 + 48, y + 34), LABEL[k], font=font(24), fill=SUB, anchor="lm")
        d.text((x0 + 24, y + 112), str(n), font=font(58, True),
               fill=COLOR[k] if n else (MUTED if k != "up" else TEXT), anchor="ls")
    y += 130 + 30

    # ── 메인화면 · 팝업
    box_h = 96 + popup_lines * 34
    d.rounded_rectangle((P, y, W - P, y + box_h), radius=18, fill=PANEL)
    d.text((P + 24, y + 22), "메인화면", font=font(22, True), fill=SUB)
    m = S["main"]
    st = m["status"] if m else "down"
    dot(d, P + 32, y + 70, st)
    d.text((P + 50, y + 70), S["main_dom"], font=font(28, True), fill=TEXT, anchor="lm")
    d.text((W - P - 24, y + 70), (m or {}).get("note", "확인 불가"), font=font(24), fill=COLOR[st], anchor="rm")
    py = y + 70 + 40
    if S["popups"]:
        for title, href in S["popups"]:
            label = f"팝업 · {title}" + (f" → {href.split('//')[-1].strip('/')}" if href else " (연결 주소 없음)")
            d.text((P + 50, py), fit(d, label, font(22), W - 2 * P - 80), font=font(22), fill=SUB, anchor="lm")
            py += 34
    else:
        d.text((P + 50, py), "팝업 · 지금 켜진 팝업 없음", font=font(22), fill=MUTED, anchor="lm")
    y += box_h + 30

    # ── 랜딩페이지 자체 접속
    if S.get("landings"):
        lh = 60 + len(S["landings"]) * 50
        d.rounded_rectangle((P, y, W - P, y + lh), radius=18, fill=PANEL)
        d.text((P + 24, y + 22), "랜딩페이지", font=font(22, True), fill=SUB)
        ly = y + 76
        for label, url, r in S["landings"]:
            st = r["status"] if r else "down"
            dot(d, P + 32, ly, st)
            lx = P + 50 + pill(d, P + 50, ly - 14, label, font(17, True), SUB, mix(TEXT, 0.08), pad_x=9, h=28) + 12
            d.text((lx, ly), fit(d, url, font(26, True), W - P - 200 - lx), font=font(26, True), fill=TEXT, anchor="lm")
            d.text((W - P - 24, ly), (r or {}).get("note", "확인 불가"), font=font(24), fill=COLOR[st], anchor="rm")
            ly += 50
        y += lh + 30

    # ── 제휴업체 표
    d.text((P, y + 10), "제휴업체 주소", font=font(30, True), fill=TEXT)
    d.text((W - P, y + 26), f"{len(comps)}곳", font=font(24), fill=SUB, anchor="rm")
    y += 70
    c1, c2 = P + 24, P + 214  # 업체 이름 / 주소들
    tagname = {"sheet_diff": "시트와 다름", "no_sheet": "시트에 없음", "not_posted": "미게시", "no_ref": "레퍼럴 빠짐"}
    d.rounded_rectangle((P, y, W - P, y + 50 + sum(row_h)), radius=18, fill=PANEL)
    d.text((c1, y + 25), "업체", font=font(21, True), fill=MUTED, anchor="lm")
    d.text((c2, y + 25), "주소 (" + " · ".join({"시트": "시트 기준", "스폰서": "스폰서 화면", "배너": "메인 배너", "WP랜딩": "워드프레스 랜딩", "애즈": "애즈랜딩", "채널": "텔레그램 채널"}[l] for l, _ in ROWS) + ")", font=font(21, True), fill=MUTED, anchor="lm")
    y += 50
    uf = font(23)
    for (name, c), h in zip(comps, row_h):
        d.line((P + 16, y, W - P - 16, y), fill=LINE, width=1)
        d.text((c1, y + 22), fit(d, name, font(27, True), c2 - c1 - 16), font=font(27, True), fill=TEXT)
        if name in mism:
            pill(d, c1, y + 64, tagname[mism[name]], font(17, True), COLOR["warn"],
                 mix(COLOR["warn"], 0.18), pad_x=9, h=28)
        ry = y + 22 + LH / 2
        hostof = lambda x: re.sub(r"^https?://(www\.)?", "", x, flags=re.I).split("/")[0].split("?")[0].lower()
        ref = {hostof(x) for x in c["ref"]}
        refq = {x.split("?", 1)[1] for x in c["ref"] if "?" in x}
        for label, dct in [(lab, c[key]) for lab, key in ROWS]:
            pill(d, c2, ry - 14, label, font(17, True), SUB, mix(TEXT, 0.08), pad_x=9, h=28)
            ux = c2 + 96
            if not dct:
                d.text((ux, ry), "—", font=uf, fill=MUTED, anchor="lm")
                ry += LH
                continue
            for u, r in sorted(dct.items()):
                dot(d, ux + 7, ry, r["status"])
                text = u if r["status"] != "redir" else f"{u} → {r['redirect']}"
                off = ""
                if label != "시트" and ref and hostof(u) not in ref:
                    off = "시트와 다름"
                elif label != "시트" and refq and not any(q in u for q in refq):
                    off = "레퍼럴 빠짐"
                col = COLOR[r["status"]] if r["status"] != "up" else (COLOR["warn"] if off else TEXT)
                tx = d.text((ux + 24, ry), fit(d, text, uf, W - P - 20 - ux - 24 - (90 if off else 0)), font=uf, fill=col, anchor="lm")
                if off:
                    ex = ux + 24 + tw(d, fit(d, text, uf, W - P - 20 - ux - 24 - 90), uf) + 12
                    pill(d, ex, ry - 13, off, font(15, True), COLOR["warn"], mix(COLOR["warn"], 0.18), pad_x=8, h=26)
                ry += LH
        y += h
    y += 30

    # ── 아래 안내
    for n in S["notes"]:
        d.text((P, y), "· " + n, font=font(22), fill=SUB)
        y += 34
    y += 14
    x = P
    for k in ("up", "warn", "down", "redir"):
        dot(d, x + 7, y + 14, k, r=6)
        d.text((x + 20, y + 14), LABEL[k], font=font(20), fill=MUTED, anchor="lm")
        x += 20 + tw(d, LABEL[k], font(20)) + 26
    d.text((W - P, y + 14), "한국 IP 자동점검 · 하루 4회", font=font(20), fill=MUTED, anchor="rm")

    im = im.crop((0, 0, W, min(H, y + 60)))
    im.save(out_path, optimize=True)
    return out_path
