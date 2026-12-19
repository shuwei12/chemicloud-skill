# -*- coding: utf-8 -*-
"""
chemicloud_card.py
==================
化學雲／快報整合的圖卡（Pillow，PNG）。字型順序：環境變數 CHEMICLOUD_FONT（／CHEMICLOUD_FONT_BOLD）
→ Windows 微軟正黑體（WSL 掛在 /mnt/c）→ 同包 fonts/NotoSansTC-VF.ttf → 系統 Noto CJK。
字型載入失敗回 None，呼叫端改送純文字。
"""

import io
import logging
import os
import re
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

log = logging.getLogger("chemicloud_card")

_HERE = os.path.dirname(os.path.abspath(__file__))
_WIN_FONTS = ["/mnt/c/Windows/Fonts", "C:/Windows/Fonts"]
_NOTO_VF = [os.path.join(_HERE, "fonts", "NotoSansTC-VF.ttf"), os.path.join(_HERE, "..", "fonts", "NotoSansTC-VF.ttf"),
            "/mnt/c/Windows/Fonts/NotoSansTC-VF.ttf", "C:/Windows/Fonts/NotoSansTC-VF.ttf"]
# (路徑, ttc 裡的第幾個字型)；Noto Sans CJK 的 ttc 第 3 個是繁中（TC）
_CJK_REG = [("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 3),
            ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", 3),
            ("/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc", 3)]
_CJK_BOLD = [(p.replace("Regular", "Bold"), i) for p, i in _CJK_REG]


def _font_paths(bold: bool) -> List[Tuple[str, int]]:
    out = []
    env = (os.environ.get("CHEMICLOUD_FONT_BOLD") if bold else None) or os.environ.get("CHEMICLOUD_FONT")
    if env:
        out.append((env, 0))
    for w in _WIN_FONTS:
        out += [(f"{w}/msjhbd.ttc", 0), (f"{w}/msjh.ttc", 0)] if bold else [(f"{w}/msjh.ttc", 0)]
    out += [(p, 0) for p in _NOTO_VF]
    out += (_CJK_BOLD + _CJK_REG) if bold else _CJK_REG
    return out


FONT_REG = [p for p, _ in _font_paths(False)]          # 舊名稱保留（給外部參考）
FONT_BOLD = [p for p, _ in _font_paths(True)]
TZ_TW = ZoneInfo("Asia/Taipei")

RED = (192, 32, 38)
ORANGE = (214, 110, 20)
BLUE = (30, 90, 160)
TEAL = (0, 110, 120)
INK = (33, 33, 33)
GREY = (110, 110, 110)
LINE = (215, 215, 215)
HEAD_BG = (238, 240, 243)
ZEBRA = (249, 250, 251)
WHITE = (255, 255, 255)
FOOTER = "僅供勤務參考，勿外傳"

_font_cache: Dict[tuple, object] = {}


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    key = (size, bold)
    if key in _font_cache:
        return _font_cache[key]
    for path, idx in _font_paths(bold):
        if not os.path.exists(path):
            continue
        try:
            f = ImageFont.truetype(path, size, index=idx)
        except Exception:
            continue
        if "-VF" in os.path.basename(path):
            try:                                   # 可變字型（Noto Sans TC VF）預設是 Thin：內文 400、粗體 700
                f.set_variation_by_axes([700 if bold else 400])
            except Exception:
                pass
        _font_cache[key] = f
        return f
    raise RuntimeError("找不到中文字型（可設環境變數 CHEMICLOUD_FONT 指定 .ttf/.ttc）")


def font_path() -> Optional[str]:
    """目前會用到的內文字型檔（doctor 用）。"""
    for path, _ in _font_paths(False):
        if os.path.exists(path):
            return path
    return None


_NO_START = set("，。、；：）」』〕】,.;:)!?！？%")       # 不放在行首的標點（允許凸出一點）


def _wrap(text: str, font, width: int, max_lines: int = 6) -> List[str]:
    lines, cut = [], False
    paras = str(text or "").split("\n")
    for pi, para in enumerate(paras):
        cur = ""
        for ci, ch in enumerate(para):
            if font.getlength(cur + ch) > width and not (ch in _NO_START and cur):
                lines.append(cur)
                cur = ch
                if len(lines) >= max_lines:
                    cut = True
                    break
            else:
                cur += ch
        if len(lines) >= max_lines:
            cut = cut or pi < len(paras) - 1
            break
        lines.append(cur)
    if len(lines) > max_lines:
        lines, cut = lines[:max_lines], True
    if cut and lines:
        last = lines[-1]
        while last and font.getlength(last + "…") > width:
            last = last[:-1]
        lines[-1] = last + "…"
    return lines or [""]


class _Canvas:
    """先量高度再畫：記錄繪圖指令，最後一次輸出。"""

    def __init__(self, width: int, pad: int = 36):
        self.W, self.pad, self.y, self.ops = width, pad, 0, []

    def band(self, color, title: str, subtitle: str = "", badges: Sequence[Tuple[str, tuple]] = ()):
        ft, fs = _font(44, True), _font(26)
        tl = _wrap(title, ft, self.W - 2 * self.pad, 2)
        h = 28 + len(tl) * 56 + (40 if subtitle else 0) + (52 if badges else 0) + 18
        y0 = self.y
        self.ops.append(("rect", (0, y0, self.W, y0 + h), color))
        yy = y0 + 24
        for ln in tl:
            self.ops.append(("text", (self.pad, yy), ln, ft, WHITE))
            yy += 56
        if subtitle:
            self.ops.append(("text", (self.pad, yy + 2), subtitle, fs, (235, 235, 235)))
            yy += 40
        if badges:
            x = self.pad
            fb = _font(24, True)
            for txt, bg in badges:
                w = int(fb.getlength(txt)) + 28
                self.ops.append(("rrect", (x, yy + 6, x + w, yy + 46), bg))
                self.ops.append(("text", (x + 14, yy + 11), txt, fb, WHITE))
                x += w + 12
        self.y = y0 + h + 16

    def kv(self, rows: Sequence[Tuple[str, str]], key_w: int = 150, max_lines: int = 4):
        fk, fv = _font(26, True), _font(26)
        for k, v in rows:
            if not v:
                continue
            lines = _wrap(v, fv, self.W - 2 * self.pad - key_w, max_lines)
            self.ops.append(("text", (self.pad, self.y), k, fk, GREY))
            for i, ln in enumerate(lines):
                self.ops.append(("text", (self.pad + key_w, self.y + i * 36), ln, fv, INK))
            self.y += 36 * len(lines) + 8
        self.y += 6

    def heading(self, text: str, color=INK):
        f = _font(30, True)
        self.y += 8
        self.ops.append(("text", (self.pad, self.y), text, f, color))
        self.y += 46

    def lines(self, items: Sequence[str], size: int = 25, color=INK, max_lines: int = 3):
        f = _font(size)
        for it in items:
            ls = _wrap(it, f, self.W - 2 * self.pad - 20, max_lines)
            for i, ln in enumerate(ls):
                self.ops.append(("text", (self.pad + (0 if i == 0 else 20), self.y), ln, f, color))
                self.y += size + 10
        self.y += 6

    def table(self, cols: Sequence[Tuple[str, int]], rows: Sequence[Sequence], size: int = 24,
              colors: Optional[List[Optional[tuple]]] = None, max_lines: int = 5):
        """cols: (標題, 寬度)；rows 的格子可以是字串或 {'icons': [PIL.Image]}。"""
        fh, fc = _font(size, True), _font(size)
        lh = size + 9
        x0 = self.pad
        # 表頭
        hh = lh + 16
        self.ops.append(("rect", (x0, self.y, self.W - self.pad, self.y + hh), HEAD_BG))
        x = x0
        for title, w in cols:
            self.ops.append(("text", (x + 8, self.y + 8), title, fh, GREY))
            x += w
        self.y += hh
        for ri, row in enumerate(rows):
            wrapped, rh = [], lh
            for (title, w), cell in zip(cols, row):
                if isinstance(cell, dict):
                    icons = cell.get("icons") or []
                    wrapped.append(cell)
                    rh = max(rh, (64 if icons else lh))
                else:
                    ls = _wrap(cell, fc, w - 16, max_lines)
                    wrapped.append(ls)
                    rh = max(rh, len(ls) * lh)
            rh += 16
            if ri % 2:
                self.ops.append(("rect", (x0, self.y, self.W - self.pad, self.y + rh), ZEBRA))
            x = x0
            color = (colors[ri] if colors and ri < len(colors) else None) or INK
            for ci, ((title, w), cell) in enumerate(zip(cols, wrapped)):
                if isinstance(cell, dict):
                    ix = x + 6
                    for im in (cell.get("icons") or [])[:3]:
                        self.ops.append(("img", (ix, self.y + 8), im))
                        ix += im.width + 4
                    if not cell.get("icons") and cell.get("text"):
                        self.ops.append(("text", (x + 8, self.y + 8), cell["text"], fc, GREY))
                else:
                    for i, ln in enumerate(cell):
                        self.ops.append(("text", (x + 8, self.y + 8 + i * lh), ln, fc,
                                         color if ci in (0, 1) else INK))
                x += w
            self.y += rh
            self.ops.append(("line", (x0, self.y, self.W - self.pad, self.y), LINE))
        self.y += 10

    def section(self, title: str, color):
        """色條小標（重點卡分段用）。"""
        f = _font(29, True)
        tint = tuple(int(c + (255 - c) * 0.88) for c in color)
        self.y += 6
        self.ops.append(("rect", (self.pad, self.y, self.W - self.pad, self.y + 48), tint))
        self.ops.append(("rect", (self.pad, self.y, self.pad + 10, self.y + 48), color))
        self.ops.append(("text", (self.pad + 24, self.y + 6), title, f, color))
        self.y += 60

    def bullets(self, items: Sequence[str], max_items: int, max_lines: int = 2, size: int = 25,
                label: str = "", key_w: int = 150, more: str = "…另 {n} 項見原始 PDF"):
        """條列（懸掛縮排）；label 有值時放左欄，像 kv。"""
        items = [x for x in items if x]
        if not items:
            return
        f, fk = _font(size), _font(26, True)
        x0 = self.pad + (key_w if label else 0)
        if label:
            self.ops.append(("text", (self.pad, self.y), label, fk, GREY))
        bw = f.getlength("• ")
        for it in items[:max_items]:
            ls = _wrap(it, f, self.W - self.pad - x0 - bw, max_lines)
            self.ops.append(("text", (x0, self.y), "•", f, INK))
            for ln in ls:
                self.ops.append(("text", (x0 + bw, self.y), ln, f, INK))
                self.y += size + 11
        if len(items) > max_items:
            self.ops.append(("text", (x0 + bw, self.y), more.format(n=len(items) - max_items), _font(22), GREY))
            self.y += 32
        self.y += 6

    def bullets2(self, items: Sequence[str], max_items: int, size: int = 24):
        """短條目排兩欄（H 句）；放不進半欄的長句獨佔一列、最多兩行。"""
        items = [x for x in items if x][:max_items]
        f = _font(size)
        colw = (self.W - 2 * self.pad) // 2
        bw = f.getlength("• ")
        lh = size + 12
        pending = []                       # 等配對的短句

        def flush():
            for j, it in enumerate(pending):
                x = self.pad + j * colw
                self.ops.append(("text", (x, self.y), "•", f, INK))
                self.ops.append(("text", (x + bw, self.y), it, f, INK))
            if pending:
                self.y += lh
            pending.clear()

        for it in items:
            if f.getlength(it) <= colw - bw - 14:
                pending.append(it)
                if len(pending) == 2:
                    flush()
            else:
                flush()
                ls = _wrap(it, f, self.W - 2 * self.pad - bw, 2)
                self.ops.append(("text", (self.pad, self.y), "•", f, INK))
                for ln in ls:
                    self.ops.append(("text", (self.pad + bw, self.y), ln, f, INK))
                    self.y += lh
        flush()
        self.y += 6

    def kv2(self, pairs: Sequence[Tuple[str, str]], size: int = 24):
        """兩欄的短欄位（理化性質）。"""
        pairs = [(k, v) for k, v in pairs if v]
        f, fk = _font(size), _font(size, True)
        colw = (self.W - 2 * self.pad) // 2
        for i in range(0, len(pairs), 2):
            h = 1
            for j, (k, v) in enumerate(pairs[i:i + 2]):
                x = self.pad + j * colw
                kw = fk.getlength(k + "：")
                self.ops.append(("text", (x, self.y), k + "：", fk, GREY))
                ls = _wrap(v, f, colw - kw - 16, 2)
                for li, ln in enumerate(ls):
                    self.ops.append(("text", (x + kw, self.y + li * (size + 10)), ln, f, INK))
                h = max(h, len(ls))
            self.y += h * (size + 10) + 6
        self.y += 6

    def icon_row(self, images: Sequence, text: str = ""):
        x = self.pad
        for im in images:
            self.ops.append(("img", (x, self.y), im))
            x += im.width + 10
        if text:
            f = _font(24)
            ls = _wrap(text, f, self.W - self.pad - x - 10, 3)
            ty = self.y + max(0, (images[0].height if images else 0) - len(ls) * 34) // 2
            for i, ln in enumerate(ls):
                self.ops.append(("text", (x + 6, ty + i * 34), ln, f, INK))
            self.y += max(images[0].height if images else 0, len(ls) * 34) + 12
        elif images:
            self.y += images[0].height + 12

    def note(self, text: str, color=GREY, size: int = 22):
        f = _font(size)
        for ln in _wrap(text, f, self.W - 2 * self.pad, 4):
            self.ops.append(("text", (self.pad, self.y), ln, f, color))
            self.y += size + 8

    def footer(self, source: str):
        self.y += 10
        f = _font(21)
        now = datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M")
        self.ops.append(("line", (self.pad, self.y, self.W - self.pad, self.y), LINE))
        self.y += 12
        self.ops.append(("text", (self.pad, self.y), f"資料來源：{source}｜查詢時間 {now}｜{FOOTER}", f, GREY))
        self.y += 40

    def render(self) -> bytes:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (self.W, self.y + 8), WHITE)
        d = ImageDraw.Draw(img)
        for op in self.ops:
            kind = op[0]
            if kind == "rect":
                d.rectangle(op[1], fill=op[2])
            elif kind == "rrect":
                d.rounded_rectangle(op[1], radius=10, fill=op[2])
            elif kind == "text":
                d.text(op[1], op[2], font=op[3], fill=op[4])
            elif kind == "line":
                d.line(op[1], fill=op[2], width=1)
            elif kind == "img":
                im = op[2]
                img.paste(im, op[1], im if im.mode == "RGBA" else None)
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        return buf.getvalue()


def _amt_text(a: Optional[dict]) -> str:
    if not a:
        return "—"
    parts = []
    if a.get("storage") is not None:
        parts.append(f"結餘 {a['storage']:g}")
    if a.get("use") is not None:
        parts.append(f"使用 {a['use']:g}")
    unit = a.get("unit") or ""
    q = (a.get("quarter") or "").replace("年第", "Q").replace("季", "")
    return (" / ".join(parts) + f" {unit}" + (f"（{q}）" if q else "")) if parts else "—"


def _safe(fn):
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:
            log.warning("圖卡產生失敗（改送文字）：%s: %s", type(e).__name__, e)
            return None
    return wrapper


@_safe
def chem_card(info: dict, companies: List[dict], amounts: Dict, scope: str, total: int) -> Optional[bytes]:
    c = _Canvas(1080)
    badges = []
    if info.get("toxic"):
        badges.append(("毒性化學物質", (120, 0, 0)))
    if info.get("inhibited"):
        badges.append(("禁用", (90, 90, 90)))
    if info.get("sds"):
        badges.append(("SDS", (60, 60, 60)))
    if info.get("car"):
        badges.append(("應變卡", (60, 60, 60)))
    sub = " ｜ ".join(x for x in (info.get("en"), f"CAS {info['cas']}" if info.get("cas") else "",
                                   f"UN {info['un']}" if info.get("un") else "") if x)
    c.band(RED if info.get("toxic") else ORANGE, info.get("name") or "化學物質", sub, badges)
    c.kv([("別名", "、".join(info.get("aliases_zh", [])[:6])), ("用途", info.get("industry", "")),
          ("最大運作", info.get("max_behavior", ""))])
    c.heading(f"{scope}運作廠商（{total} 家）", BLUE)
    if companies:
        import chemicloud_config as cfg
        scope_city = cfg.get("default_city") or "嘉義縣"      # 預設縣市省略不寫，別縣市照列
        rows = []
        for co in companies[:20]:
            addr = co.get("addr", "")
            short = addr.replace(scope_city, "")[:14]
            rows.append([co.get("name", ""), short, _amt_text(amounts.get((co.get("pk"), info.get("sn"))))])
        c.table([("廠商", 430), ("地點", 280), ("最近一季運作量", 298)], rows, size=23, max_lines=2)
        if total > 20:
            c.note(f"…另有 {total - 20} 家")
    else:
        c.note("此範圍查無運作廠商")
    c.footer("環境部化學雲")
    return c.render()


@_safe
def company_card(ci: dict, chems: List[dict], amounts: Dict, total: int) -> Optional[bytes]:
    c = _Canvas(1080)
    sub = " ｜ ".join(x for x in (ci.get("type_name"), f"工廠登記 {ci['reg_no']}" if ci.get("reg_no") else "",
                                   f"統編 {ci['ban']}" if ci.get("ban") else "",
                                   f"管編 {ci['ems_no']}" if ci.get("ems_no") else "") if x)
    badges = []
    if any(x.get("toxic") for x in chems):
        badges.append(("運作毒化物", (120, 0, 0)))
    if ci.get("has_report"):
        badges.append(("可產快報", (40, 40, 40)))
    c.band(BLUE, ci.get("name", "廠商"), sub, badges)
    c.kv([("地址", ci.get("addr", "")), ("電話", ci.get("tel", "")), ("負責人", ci.get("responsible", "")),
          ("運作行為", ci.get("behavior", "")), ("區域", ci.get("land", ""))])
    c.heading(f"運作化學物質（{total} 項）", RED if badges else INK)
    if chems:
        rows, colors = [], []
        for x in chems[:20]:
            name = x.get("name", "") + ("（毒）" if x.get("toxic") else "")
            rows.append([name, x.get("cas", "") or "—", _amt_text(amounts.get((ci.get("pk"), x.get("sn"))))])
            colors.append(RED if x.get("toxic") else None)
        c.table([("化學物質", 420), ("CAS", 220), ("最近一季運作量", 368)], rows, size=23, colors=colors,
                max_lines=2)
        if total > 20:
            c.note(f"…另有 {total - 20} 項")
    else:
        c.note("化學雲沒有此廠商的化學物質申報資料")
    c.footer("環境部化學雲")
    return c.render()


@_safe
def report_card(res: dict, icon_loader=None) -> Optional[bytes]:
    """快報整合總表。icon_loader(url) → bytes（GHS 運輸圖式 GIF）。"""
    from PIL import Image
    c = _Canvas(1400, pad=30)
    n_found = sum(1 for r in res["ghs"] if r["found"])
    c.band(RED, f"{res.get('company') or '廠商'}　危害物質總表",
           f"{res.get('address') or ''}　｜　{len(res['ghs'])} 項物質，GHS 查到 {n_found} 項")
    sm = res.get("summary") or {}
    if sm.get("key_points"):
        c.heading("現場應變重點", RED)
        c.lines([f"• {x}" for x in sm["key_points"][:6]], size=24, max_lines=2)
    rank = {(s.get("code") or ""): s.get("rank") or 99 for s in sm.get("substances") or []}
    ghs = sorted(res["ghs"], key=lambda r: rank.get(r["chem"].get("code") or "", 99))
    rows, colors = [], []
    icon_cache: Dict[str, object] = {}
    for r in ghs:
        ch, info, f = r["chem"], r.get("info") or {}, r.get("facts") or {}
        name = ch.get("name", "")
        gname = (info.get("name") or "").split(";")[0]
        if gname and gname not in name:
            name += f"\n（{gname}）"
        ids = " ".join(x for x in (f"CAS {info['cas']}" if info.get("cas") else "",
                                   f"UN {info['un']}" if info.get("un") else "") if x)
        if ids:
            name += f"\n{ids}"
        icons = []
        for u in (info.get("icons") or [])[:2]:
            if u not in icon_cache and icon_loader:
                try:
                    b = icon_loader(u)
                    icon_cache[u] = Image.open(io.BytesIO(b)).convert("RGBA").resize((60, 60)) if b else None
                except Exception:
                    icon_cache[u] = None
            if icon_cache.get(u):
                icons.append(icon_cache[u])
        if not f:
            hazard, ext = ("GHS 未查到（連線失敗）" if r.get("net_fail") else "GHS 查無"), ""
        else:
            hz = [f.get("signal") or ""] if f.get("signal") else []
            hz += (f.get("h") or [])[:4]
            if f.get("flash"):
                hz.append(f"閃火點 {f['flash']}")
            hazard = "、".join(hz) or f.get("pictograms", "")
            if r.get("sds_source") == "化學雲":
                hazard += "\n（化學雲 SDS）"
            if info.get("guide") and info["guide"] not in ("－", "-"):
                hazard += f"\nERG 指南 {info['guide']}"
            ext = re.sub(r"^1\.", "", f.get("extinguish", "")).split("2.")[0].strip("。 ")
        code = ch.get("code", "")
        rows.append([code if code and code not in name else "", name, ch.get("quantity", ""), ch.get("location", ""),
                     {"icons": icons, "text": "—"}, hazard, ext])
        colors.append(RED if f.get("signal") == "危險" else (ORANGE if f.get("signal") == "警告" else None))
    c.heading("物質一覽（依危險程度）", INK)
    c.table([("編號", 80), ("物質", 300), ("數量", 120), ("位置", 220), ("運輸圖式", 140),
             ("危害（GHS）", 250), ("適用滅火劑（SDS）", 230)], rows, size=21, colors=colors, max_lines=6)
    issues = (sm.get("data_issues") or res.get("issues") or [])[:6]
    if issues:
        c.heading("資料疑義", ORANGE)
        c.lines([f"• {x}" for x in issues], size=22, color=ORANGE, max_lines=2)
    c.footer("化學雲廠商快報＋職安署 GHS")
    return c.render()


# ============== SDS 重點卡 ==============
GREEN = (30, 130, 60)
PURPLE = (120, 50, 140)
SDS_MAX_H = 2900                     # Telegram 相片長邊上限約 2560，超過會等比縮小；2900 只縮約 12%
_SDS_LIMITS = [
    dict(h=10, hz=4, proc=8, person=3, clean=5, react=4, kv=4, aid=3, il=2),
    dict(h=8, hz=3, proc=4, person=2, clean=4, react=2, kv=3, aid=2, il=2),
    dict(h=6, hz=2, proc=3, person=1, clean=3, react=1, kv=2, aid=2, il=1),
]


def _load_icons(urls: Sequence[str], icon_loader, size: int = 72) -> list:
    from PIL import Image
    out = []
    for u in urls or []:
        try:
            b = icon_loader(u) if icon_loader else None
            if b:
                out.append(Image.open(io.BytesIO(b)).convert("RGBA").resize((size, size)))
        except Exception:
            continue
    return out


def _sds_canvas(pt: dict, head: dict, source: str, extra: Sequence[Tuple[str, str]], icons: list,
                lim: dict) -> _Canvas:
    c = _Canvas(1080)
    sig = pt.get("signal") or ""
    color = RED if sig == "危險" else (ORANGE if sig == "警告" else TEAL)
    badges = []
    if head.get("code"):
        badges.append((head["code"], (60, 60, 60)))
    if sig:
        badges.append((sig, (120, 0, 0) if sig == "危險" else (140, 70, 0)))
    badges.append(("SDS 重點", (60, 60, 60)))
    c.band(color, head.get("name") or "（未知物質）", _short_line(head.get("en") or "", 60), badges)
    ids = "｜".join(x for x in (f"CAS {head['cas']}" if head.get("cas") else "",
                                f"UN {head['un']}" if head.get("un") else "",
                                f"ERG 指南 {head['guide']}" if head.get("guide") else "",
                                f"EAC {head['eac']}" if head.get("eac") else "") if x)
    c.kv([("識別", ids)] + list(extra), max_lines=2)
    if icons or pt.get("pictograms"):
        c.icon_row(icons, f"GHS 圖式：{pt['pictograms']}" if pt.get("pictograms") else "")

    c.section("危害", RED)
    c.bullets2(pt.get("h") or [], lim["h"])
    if not pt.get("h") and pt.get("classes"):
        c.kv([("分類", pt["classes"])], max_lines=lim["kv"])
    phys = [(k, v) for k, v in pt.get("phys") or [] if v]
    if phys:
        c.section("理化性質", GREY)
        c.kv2(phys)

    c.section("滅火", ORANGE)
    c.kv([("適用滅火劑", pt.get("extinguish", ""))], key_w=170, max_lines=lim["kv"])
    c.bullets(pt.get("fire_hazard") or [], lim["hz"], lim["il"], label="特殊危害", key_w=170)
    c.bullets(pt.get("fire_proc") or [], lim["proc"], lim["il"], label="滅火程序", key_w=170)
    c.kv([("消防防護", pt.get("fire_ppe", ""))], key_w=170, max_lines=lim["kv"])

    if pt.get("avoid") or pt.get("avoid_cond") or pt.get("reactions") or pt.get("decomp"):
        c.section("禁忌與反應", PURPLE)
        c.kv([("避免物質", pt.get("avoid", "")), ("避免狀況", pt.get("avoid_cond", ""))],
             key_w=170, max_lines=lim["kv"])
        c.bullets(pt.get("reactions") or [], lim["react"], lim["il"], label="危害反應", key_w=170)
        c.kv([("分解產物", pt.get("decomp", ""))], key_w=170, max_lines=2)

    c.section("洩漏", BLUE)
    c.bullets(pt.get("spill_person") or [], lim["person"], lim["il"], label="人員", key_w=170)
    c.bullets(pt.get("spill_clean") or [], lim["clean"], lim["il"], label="清理", key_w=170)

    c.section("個人防護", TEAL)
    c.kv([("呼吸", pt.get("resp", "")), ("手部", pt.get("hand", "")), ("眼睛", pt.get("eye", "")),
          ("皮膚身體", pt.get("skin", ""))], key_w=170, max_lines=lim["kv"])

    c.section("急救", GREEN)
    c.kv([(k, v) for k, v in pt.get("aid") or []] + [("症狀", pt.get("symptoms", ""))],
         key_w=170, max_lines=lim["aid"])

    c.note("內容取自 SDS 原文，未列完的項目請看原始 SDS PDF 全文。")
    c.footer(source)
    return c


def _short_line(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


@_safe
def sds_card(pt: dict, head: dict, source: str, extra: Sequence[Tuple[str, str]] = (),
             icon_urls: Sequence[str] = (), icon_loader=None) -> Optional[bytes]:
    """單一物質 SDS 重點卡（1080 寬）。pt＝report_integrate.sds_points()；head：name/en/cas/un/guide/eac/code。
    內容太長時逐級縮減條目，盡量讓長邊不超過 2560。"""
    icons = _load_icons(icon_urls, icon_loader)
    c = None
    for lim in _SDS_LIMITS:
        c = _sds_canvas(pt, head, source, extra, icons, lim)
        if c.y <= SDS_MAX_H:
            break
    return c.render()
