# -*- coding: utf-8 -*-
"""
ghs_client.py
=============
勞動部職安署「GHS 化學品全球調和制度」網站（https://ghs.osha.gov.tw/）查詢＋SDS 下載。

2026-12-10 實測：
- 危害物質查詢（CHT/intro/search.aspx）不用登入；每次查詢要一張 5 位數字驗證碼
  （common/NewCheckCode.aspx?c=<hdnC>）。同一個 c 每次抓都會重畫同一組數字（雜訊不同），
  所以抓多張讓 ddddocr 兩個模型投票，正確率很高。
- 結果：一筆 → 直接轉到 MSDS.aspx?casno=<加密>；多筆 → SearchList.aspx（表格：UN、CAS、中文、英文）；
  查無 → alert「目前本資料庫並未有相關資料」。
- GHS 標示 PDF / GHS SDS PDF 要登入才能下載（MSDS.aspx 的 btnDownloadMark / btnDownloadSds postback）。
- 登入用首頁的「一般帳號登入」（txtAccount/txtPassword/txtCheckCode），不是 one4all 單一帳號。
  帳密在 ghs_cred.json（600；位置見 chemicloud_config）。登入成功頁面會有伺服器端 alert('登入成功')。
- 已登入頁面沒有 ctl00_hypLogin「登入」連結。

防鎖：帳密錯 → 冷卻 30 分鐘；一次登入最多送 3 次（驗證碼錯也算一次），3 次都失敗 → 冷卻 5 分鐘。
快取：ghs_cache/<CAS>/（位置見 chemicloud_config.ghs_cache_dir）（basic.json、sds.pdf、mark.pdf、sections.json）30 天；查詢對應 ghs_cache/_queries.json。

本檔 import 時不做任何網路 I/O，ddddocr 用到才載入。
"""

import difflib
import html as htmlmod
import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import Counter
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin

import requests

import chemicloud_config as cfg

log = logging.getLogger("ghs")

BASE_DIR = cfg.HOME
CRED_FILE = cfg.find_file("ghs_cred.json")
STATE_FILE = os.path.expanduser("~/.cache/ghs_session.json")
CACHE_DIR = cfg.ghs_cache_dir()
QUERY_CACHE = os.path.join(CACHE_DIR, "_queries.json")
G = "https://ghs.osha.gov.tw/"
INDEX = G + "CHT/masterpage/index_CHT.aspx"
SEARCH = G + "CHT/intro/search.aspx"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
P = "ctl00$ContentPlaceHolder1$"

REQ_TIMEOUT = 30
CACHE_TTL = 30 * 86400
NEG_TTL = 86400                # 查無的結果只記 1 天
CRED_COOLDOWN = 1800
SOFT_COOLDOWN = 300
MAX_LOGIN_POSTS = 3
MAX_SEARCH_TRIES = 3
MIN_GAP = 1.0                  # 兩次請求最少間隔（秒）；連續太快 GHS 的防火牆會封鎖本機 IP 一段時間
CAPTCHA_GAP = 0.4              # 驗證碼圖之間的間隔
DOWN_HOLD = 300                # 連線被拒（重試後仍失敗）後暫停查詢的秒數（CLI/bot 共用）

NOT_FOUND_MSG = "未有相關資料"


class GhsError(Exception):
    pass


class GhsLoginError(GhsError):
    pass


# ============== 共用小工具 ==============
_PUA = re.compile(r"[-​-‍﻿]")


def nfkc(s: str) -> str:
    """PDF 常用康熙部首/相容字（看起來一樣、編碼不同），一律正規化；
    再拿掉私用區字元（SDS 字距排版會在字中間塞 U+F8F8，「警示語」變「警\\uf8f8示\\uf8f8語」）與零寬字元。"""
    return _PUA.sub("", unicodedata.normalize("NFKC", s or ""))


def cas_ok(cas: str) -> bool:
    """CAS 檢查碼：除最後一位外，從右往左第 i 位乘 i 加總，mod 10 = 最後一位。"""
    m = re.fullmatch(r"(\d{2,7})-(\d{2})-(\d)", cas or "")
    if not m:
        return False
    digits = (m.group(1) + m.group(2))[::-1]
    return sum((i + 1) * int(d) for i, d in enumerate(digits)) % 10 == int(m.group(3))


def normalize_cas(s: str) -> str:
    """'00101-68-8' → '101-68-8'；全形/空白/各種破折號都處理。不像 CAS 回空字串。"""
    s = nfkc(s).strip()
    s = re.sub(r"[‐‑‒–—―－]", "-", s)
    s = re.sub(r"\s+", "", s)
    m = re.fullmatch(r"0*(\d{2,7})-(\d{2})-(\d)", s)
    if not m:
        return ""
    head = m.group(1).lstrip("0") or "0"
    if len(head) < 2:
        head = head.zfill(2)
    return f"{head}-{m.group(2)}-{m.group(3)}"


def split_cas(s: str) -> List[str]:
    out = []
    for part in re.split(r"[;；,，、/\s]+", nfkc(s or "")):
        c = normalize_cas(part)
        if c and c not in out:
            out.append(c)
    return out


def normalize_un(s: str) -> str:
    m = re.search(r"(?<!\d)(\d{4})(?!\d)", nfkc(s or ""))
    return m.group(1) if m else ""


def _attrs(tag: str) -> Dict[str, str]:
    return {k.lower(): htmlmod.unescape(v) for k, v in re.findall(r'([\w:$-]+)="([^"]*)"', tag)}


def _form(page: str, base_url: str) -> Tuple[str, Dict[str, str]]:
    """ASP.NET 表單：回傳 (action 絕對網址, hidden/text/radio 欄位)。"""
    m = re.search(r'<form[^>]*action="([^"]*)"', page)
    action = urljoin(base_url, htmlmod.unescape(m.group(1))) if m else base_url
    fields = {}
    for tag in re.findall(r"<input[^>]*>", page):
        a = _attrs(tag)
        ty = a.get("type", "text").lower()
        name = a.get("name")
        if not name:
            continue
        if ty in ("hidden", "text", "password"):
            fields[name] = a.get("value", "")
        elif ty == "radio" and re.search(r"\bchecked\b", tag):
            fields[name] = a.get("value", "")
    return action, fields


def _server_alerts(page: str) -> List[str]:
    """伺服器端產生的 alert（<form> 之後的 script；<head> 裡的 alert 是網站固定 JS）。"""
    i = page.find("<form")
    tail = page[i:] if i >= 0 else page
    return [m.group(1) for m in re.finditer(r"alert\(\s*['\"]([^'\"]{1,200})['\"]\s*\)", tail)]


def _is_logged_in(page: str) -> bool:
    return 'id="ctl00_hypLogin"' not in page


def _text(fragment: str) -> str:
    t = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", htmlmod.unescape(t)).strip()


# ============== 驗證碼 ==============
class _Solver:
    _inst = None
    _lock = threading.Lock()

    def __init__(self):
        import ddddocr
        self.models = (ddddocr.DdddOcr(show_ad=False), ddddocr.DdddOcr(show_ad=False, beta=True))
        self.lock = threading.Lock()

    @classmethod
    def get(cls) -> "_Solver":
        with cls._lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    def read(self, png: bytes) -> List[str]:
        out = []
        with self.lock:
            for m in self.models:
                try:
                    t = m.classification(png)
                except Exception:
                    continue
                t = re.sub(r"\D", "", t.replace("o", "0").replace("O", "0"))
                if len(t) == 5:
                    out.append(t)
        return out


def solve_captcha(s: requests.Session, c: str, referer: str, renders: int = 10) -> Optional[str]:
    """同一個 c 抓多次（每次重畫），兩個模型投票。至少 3 票且領先第二名 2 票才回答，否則 None。"""
    solver = _Solver.get()
    votes: Counter = Counter()
    for i in range(renders):
        if i:
            time.sleep(CAPTCHA_GAP)
        try:
            img = s.get(G + "common/NewCheckCode.aspx?c=" + c, timeout=REQ_TIMEOUT,
                        headers={"Referer": referer}).content
        except requests.RequestException:
            continue
        votes.update(solver.read(img))
        top = votes.most_common(2)
        if top and top[0][1] >= 4 and (len(top) == 1 or top[0][1] >= top[1][1] + 3):
            break
    top = votes.most_common(2)
    if top and top[0][1] >= 3 and (len(top) == 1 or top[0][1] >= top[1][1] + 2):
        return top[0][0]
    log.info("GHS 驗證碼沒有共識：%s", top)
    return None


# ============== SDS 解析 ==============
SECTION_NAMES = {1: "化學品與廠商資料", 2: "危害辨識資料", 3: "成分辨識資料", 4: "急救措施", 5: "滅火措施",
                 6: "洩漏處理方法", 7: "安全處置與儲存方法", 8: "暴露預防措施", 9: "物理及化學性質",
                 10: "安定性及反應性", 11: "毒性資料", 12: "生態資料", 13: "廢棄處置方法", 14: "運送資料",
                 15: "法規資料", 16: "其他資料"}
_ZH_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
           "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15, "十六": 16}


def sds_sections(pdf_bytes: bytes) -> Dict[int, str]:
    """GHS SDS PDF → {段號: 內文}。去掉每頁頁首（安全資料表／序號／第 n 頁）。"""
    import io
    import pdfplumber
    lines = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for pg in pdf.pages:
            for ln in nfkc(pg.extract_text() or "").splitlines():
                if re.fullmatch(r"\s*安\s*全\s*資\s*料\s*表\s*", ln) or re.match(r"\s*序\s*號\s*:", ln):
                    continue
                # 化學雲（環境部毒化物）SDS 的頁首/頁碼
                ln = re.sub(r"環境部毒性化學物質列管編號\s*:\s*\S+?\s*第\s*\d+\s*頁\s*,\s*共\s*\d+\s*頁", "", ln)
                ln = re.sub(r"^\s*第\s*\d+\s*頁\s*[,，/]\s*共?\s*\d+\s*頁\s*$", "", ln)
                if ln.strip():
                    lines.append(ln)
    text = "\n".join(lines)
    heads = list(re.finditer(r"(?m)^\s*(十[一二三四五六]|[一二三四五六七八九十])\s*、\s*(\S[^\n]*)$", text))
    out: Dict[int, str] = {}
    for i, m in enumerate(heads):
        n = _ZH_NUM.get(m.group(1))
        if not n or n in out:
            continue
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        out[n] = text[m.end():end].strip()
    return out


def sds_brief(sections: Dict[int, str], keep=(2, 4, 5, 6, 8, 9, 10, 14), limit: int = 1800) -> Dict[str, str]:
    """給 AI/摘要用：挑應變相關的段落，每段截到 limit 字。"""
    out = {}
    for n in keep:
        t = sections.get(n) or sections.get(str(n))
        if t:
            t = re.sub(r"[ \t]+", " ", t)
            out[f"{n}.{SECTION_NAMES[n]}"] = t[:limit] + ("…" if len(t) > limit else "")
    return out


# ============== client ==============
class GhsClient:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA})
        self._lock = threading.Lock()          # 一次只做一個查詢/登入（驗證碼與 ViewState 是 session 狀態）
        self._load_cookies()
        os.makedirs(CACHE_DIR, exist_ok=True)

    # ---------- 狀態 ----------
    def _read_state(self) -> dict:
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _write_state(self, **upd) -> None:
        st = self._read_state()
        st.update(upd)
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)

    def _load_cookies(self) -> None:
        for k, v in (self._read_state().get("cookies") or {}).items():
            self.s.cookies.set(k, v, domain="ghs.osha.gov.tw", path="/")

    def _save_cookies(self) -> None:
        self._write_state(cookies={c.name: c.value for c in self.s.cookies if "osha" in (c.domain or "")})

    def cooldown_left(self) -> int:
        return max(0, int(self._read_state().get("cooldown_until", 0) - time.time()))

    def _pace(self) -> None:
        """連續查很多筆時 GHS 會拒絕連線：兩次請求間至少隔 MIN_GAP 秒。"""
        gap = time.time() - getattr(self, "_last_req", 0)
        if gap < MIN_GAP:
            time.sleep(MIN_GAP - gap)
        self._last_req = time.time()

    def down_left(self) -> int:
        return max(0, int(self._read_state().get("down_until", 0) - time.time()))

    def _request(self, method: str, url: str, **kw) -> requests.Response:
        """連線錯誤時退避重試（2、6、15 秒）；仍失敗就讓所有查詢暫停 DOWN_HOLD 秒，不再敲門。"""
        left = self.down_left()
        if left:
            raise GhsError(f"GHS 網站暫時拒絕連線（約 {left // 60 + 1} 分鐘後再試）")
        last = None
        for wait_s in (0, 2, 6, 15):
            if wait_s:
                time.sleep(wait_s)
            self._pace()
            try:
                r = self.s.request(method, url, **kw)
                if r.status_code in (502, 503, 504):
                    last = f"HTTP {r.status_code}"
                    continue
                return r
            except (requests.ConnectionError, requests.Timeout) as e:
                last = type(e).__name__
                log.info("GHS 連線失敗（%s），%s 秒後重試", last, wait_s or 2)
            except requests.RequestException as e:
                raise GhsError(f"連不上 GHS 網站（{type(e).__name__}）")
        self._write_state(down_until=time.time() + DOWN_HOLD)
        log.warning("GHS 連續連線失敗（%s），暫停查詢 %s 秒", last, DOWN_HOLD)
        raise GhsError(f"連不上 GHS 網站（{last}），暫停查詢 {DOWN_HOLD // 60} 分鐘")

    def _get(self, url: str, **kw) -> requests.Response:
        return self._request("GET", url, timeout=REQ_TIMEOUT, **kw)

    def _post(self, url: str, data: dict) -> requests.Response:
        return self._request("POST", url, data=data, timeout=60,
                             headers={"Referer": url, "Origin": G.rstrip("/")})

    # ---------- 登入 ----------
    def logged_in(self) -> bool:
        return _is_logged_in(self._get(SEARCH).text)

    def _login(self) -> None:
        """呼叫端要握 self._lock。"""
        left = self.cooldown_left()
        if left:
            raise GhsLoginError(f"GHS 登入冷卻中（約 {left // 60 + 1} 分鐘），先不下載 SDS")
        try:
            cred = cfg.load_cred("ghs", CRED_FILE)[0]
        except cfg.CredError as e:
            raise GhsLoginError(f"{e}，先不下載 SDS")
        posts = 0
        for _round in range(MAX_LOGIN_POSTS + 3):      # 辨識不出來就換一張（換圖不算登入）
            if posts >= MAX_LOGIN_POSTS:
                break
            r = self._get(INDEX)
            if _is_logged_in(r.text):
                self._save_cookies()
                return
            action, fields = _form(r.text, r.url)
            c = fields.get(P + "UcCheckCode$hdnC")
            if not c:
                raise GhsError("GHS 登入頁格式改了（找不到驗證碼）")
            code = solve_captcha(self.s, c, r.url)
            if not code:
                continue
            fields.update({P + "txtAccount": cred["account"], P + "txtPassword": cred["password"],
                           P + "txtCheckCode": code, P + "btnSubmit": "登入"})
            posts += 1
            r = self._post(action, fields)
            alerts = _server_alerts(r.text)
            if any("登入成功" in a for a in alerts) or (_is_logged_in(r.text) and not alerts):
                self._save_cookies()
                self._write_state(cooldown_until=0, last_login=time.time())
                log.info("GHS 登入成功")
                return
            msg = "；".join(alerts) or f"HTTP {r.status_code}"
            if any("驗證碼" in a for a in alerts):
                log.info("GHS 登入驗證碼錯誤（第 %s 次）", posts)
                continue
            # 帳號/密碼錯或不明原因 → 長冷卻，不再試
            self._write_state(cooldown_until=time.time() + CRED_COOLDOWN, last_error=msg)
            raise GhsLoginError(f"GHS 登入失敗：{msg}")
        self._write_state(cooldown_until=time.time() + SOFT_COOLDOWN, last_error="驗證碼連錯")
        raise GhsLoginError("GHS 登入驗證碼一直辨識失敗，5 分鐘後再試")

    # ---------- 查詢 ----------
    def _search(self, cas: str = "", un: str = "", cn: str = "", en: str = "", mode: str = "eq") -> dict:
        """一次查詢（呼叫端握鎖）。回傳 {"kind": detail|list|none, "url", "page", "rows"}。"""
        last_err = "GHS 驗證碼連續辨識失敗"
        for attempt in range(MAX_SEARCH_TRIES):
            r = self._get(SEARCH)
            action, fields = _form(r.text, r.url)
            c = fields.get(P + "UcCheckCode$hdnC")
            if not c:
                raise GhsError("GHS 查詢頁格式改了（找不到驗證碼）")
            code = solve_captcha(self.s, c, r.url)
            if not code:
                continue
            fields.update({P + "txtCName": cn, P + "txtEName": en, P + "txtCASNO": cas, P + "txtUNNO": un,
                           P + "rdoSearchType": mode, P + "txtCheckCode": code, P + "btnSearch": "查詢"})
            r = self._post(action, fields)
            alerts = _server_alerts(r.text)
            if any("驗證碼" in a for a in alerts):
                log.info("GHS 查詢驗證碼錯（%s）", code)
                continue
            if any(NOT_FOUND_MSG in a for a in alerts):
                return {"kind": "none"}
            if "MSDS.aspx" in r.url:
                return {"kind": "detail", "url": r.url, "page": r.text}
            if "SearchList.aspx" in r.url:
                return {"kind": "list", "url": r.url, "rows": self._parse_list(r.text, r.url)}
            last_err = f"GHS 查詢結果看不懂（{'；'.join(alerts) or r.url.rsplit('/', 1)[-1]}）"
            log.warning("%s HTTP %s", last_err, r.status_code)
            time.sleep(3)
        raise GhsError(last_err)

    @staticmethod
    def _parse_list(page: str, url: str) -> List[dict]:
        rows = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
            href = re.search(r'href="([^"]*MSDS\.aspx[^"]*)"', tr)
            if not href:
                continue
            cells = [_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if len(cells) < 4:
                continue
            rows.append({"un": normalize_un(cells[0]), "cas": normalize_cas(cells[1]) or cells[1],
                         "name": nfkc(cells[2]).strip("; "), "en": cells[3].strip("; "),
                         "url": urljoin(url, htmlmod.unescape(href.group(1)))})
        return rows

    @staticmethod
    def parse_detail(page: str, url: str) -> dict:
        def lbl(k):
            m = re.search(r'id="ctl00_ContentPlaceHolder1_%s"[^>]*>(.*?)</span>' % k, page, re.S)
            return _text(m.group(1)) if m else ""
        icons = [urljoin(url, u) for u in re.findall(r"<img src='([^']*HazardIcon/[^']+)'", page)]
        icons += [urljoin(url, u) for u in re.findall(r'<img src="([^"]*HazardIcon/[^"]+)"', page)]
        btn = {}
        for k in ("btnDownloadSds", "btnDownloadMark"):
            m = re.search(r'<input[^>]*name="ctl00\$ContentPlaceHolder1\$%s"[^>]*>' % k, page)
            if m:
                a = _attrs(m.group(0))
                btn[k] = {"value": a.get("value", ""), "disabled": "disabled" in m.group(0)}
        return {"name": nfkc(lbl("lblC1_NameCh")).strip("; "), "en": lbl("lblC1_NameEn").strip("; "),
                "cas": normalize_cas(lbl("lblCASNO")) or lbl("lblCASNO"), "un": normalize_un(lbl("lblC14_UNNO")),
                "guide": lbl("lblC8_Principles"), "eac": lbl("lblC8_EAC_Code"),
                "note": lbl("lblControl_Note"), "icons": icons, "url": url, "buttons": btn}

    def _download(self, url: str, kind: str = "sds") -> bytes:
        """呼叫端握鎖。kind: sds | mark。沒登入就先登入。"""
        key = "btnDownloadSds" if kind == "sds" else "btnDownloadMark"
        for attempt in (1, 2):
            r = self._get(url)
            page = r.text
            if not _is_logged_in(page) or "請登入後再下載" in page:
                if attempt == 2:
                    break
                self._login()
                continue
            info = self.parse_detail(page, r.url)
            b = info["buttons"].get(key)
            if not b:
                raise GhsError("GHS 沒有提供這份 PDF")
            action, fields = _form(page, r.url)
            fields[P + key] = b["value"]
            rr = self._post(action, fields)
            if rr.content[:4] == b"%PDF":
                return rr.content
            if attempt == 1:
                self.s.cookies.clear()
                self._login()
                continue
        raise GhsError("GHS PDF 下載失敗")

    # ---------- 快取 ----------
    def _qcache(self) -> dict:
        try:
            with open(QUERY_CACHE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _qcache_put(self, key: str, value) -> None:
        d = self._qcache()
        d[key] = {"t": time.time(), "v": value}
        tmp = QUERY_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, QUERY_CACHE)

    def _qcache_get(self, key: str):
        e = self._qcache().get(key)
        if not e:
            return None
        ttl = NEG_TTL if e["v"] in (None, [], "none") else CACHE_TTL
        return e["v"] if time.time() - e["t"] < ttl else None

    @staticmethod
    def _cdir(cas: str) -> str:
        return os.path.join(CACHE_DIR, re.sub(r"[^\w.-]", "_", cas))

    def _basic_cached(self, cas: str) -> Optional[dict]:
        p = os.path.join(self._cdir(cas), "basic.json")
        try:
            if time.time() - os.path.getmtime(p) < CACHE_TTL:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
        except OSError:
            pass
        return None

    def _basic_store(self, info: dict) -> None:
        d = self._cdir(info["cas"])
        os.makedirs(d, exist_ok=True)
        keep = {k: v for k, v in info.items() if k != "buttons"}
        with open(os.path.join(d, "basic.json"), "w", encoding="utf-8") as f:
            json.dump(keep, f, ensure_ascii=False, indent=1)

    # ---------- 對外 ----------
    def by_cas(self, cas: str) -> Optional[dict]:
        """CAS 精確查詢 → 基本資料（含 url）。查無 → None。"""
        cas = normalize_cas(cas)
        if not cas:
            return None
        hit = self._basic_cached(cas)
        if hit:
            return hit
        if self._qcache_get("cas:" + cas) == "none":
            return None
        with self._lock:
            res = self._search(cas=cas, mode="eq")
        if res["kind"] == "none":
            self._qcache_put("cas:" + cas, "none")
            return None
        if res["kind"] == "list":
            row = next((x for x in res["rows"] if x["cas"] == cas), res["rows"][0] if res["rows"] else None)
            if not row:
                return None
            with self._lock:
                r = self._get(row["url"])
            info = self.parse_detail(r.text, r.url)
        else:
            info = self.parse_detail(res["page"], res["url"])
        if not info.get("cas"):
            return None
        self._basic_store(info)
        self._qcache_put("cas:" + cas, info["cas"])
        return info

    def by_un(self, un: str) -> List[dict]:
        """UN 號 → [{un, cas, name, en, url}]（GHS 收錄的物質）。"""
        un = normalize_un(un)
        if not un:
            return []
        hit = self._qcache_get("un:" + un)
        if hit is not None:
            return [] if hit == "none" else hit
        with self._lock:
            res = self._search(un=un, mode="eq")
        if res["kind"] == "none":
            rows = []
        elif res["kind"] == "list":
            rows = res["rows"]
        else:
            info = self.parse_detail(res["page"], res["url"])
            self._basic_store(info)
            rows = [{"un": info["un"], "cas": info["cas"], "name": info["name"], "en": info["en"],
                     "url": info["url"]}]
        self._qcache_put("un:" + un, rows or "none")
        return rows

    def by_name(self, name: str) -> List[dict]:
        name = nfkc(name).strip()
        if len(name) < 2:
            return []
        hit = self._qcache_get("cn:" + name)
        if hit is not None:
            return [] if hit == "none" else hit
        with self._lock:
            res = self._search(cn=name, mode="like")
        if res["kind"] == "none":
            rows = []
        elif res["kind"] == "list":
            rows = res["rows"]
        else:
            info = self.parse_detail(res["page"], res["url"])
            self._basic_store(info)
            rows = [{"un": info["un"], "cas": info["cas"], "name": info["name"], "en": info["en"],
                     "url": info["url"]}]
        self._qcache_put("cn:" + name, rows or "none")
        return rows

    def basic_from_row(self, row: dict) -> dict:
        hit = self._basic_cached(row["cas"]) if row.get("cas") else None
        if hit:
            return hit
        with self._lock:
            r = self._get(row["url"])
        info = self.parse_detail(r.text, r.url)
        if info.get("cas"):
            self._basic_store(info)
        return info

    def sds(self, info: dict, kind: str = "sds") -> Tuple[bytes, Dict[int, str]]:
        """下載（或讀快取）GHS SDS/標示 PDF。kind=sds 時一併回傳段落。"""
        d = self._cdir(info["cas"])
        os.makedirs(d, exist_ok=True)
        pdf_path = os.path.join(d, f"{kind}.pdf")
        sec_path = os.path.join(d, "sections.json")
        pdf = None
        if os.path.exists(pdf_path) and time.time() - os.path.getmtime(pdf_path) < CACHE_TTL:
            with open(pdf_path, "rb") as f:
                pdf = f.read()
        if pdf is None:
            with self._lock:
                try:
                    pdf = self._download(info["url"], kind)
                except GhsError:
                    # 加密網址可能換了：重查一次拿新網址
                    fresh = None
                    res = self._search(cas=info["cas"], mode="eq")
                    if res["kind"] == "detail":
                        fresh = res["url"]
                    if not fresh:
                        raise
                    info["url"] = fresh
                    self._basic_store(info)
                    pdf = self._download(fresh, kind)
            with open(pdf_path, "wb") as f:
                f.write(pdf)
        if kind != "sds":
            return pdf, {}
        try:
            if os.path.exists(sec_path) and os.path.getmtime(sec_path) >= os.path.getmtime(pdf_path):
                with open(sec_path, encoding="utf-8") as f:
                    return pdf, {int(k): v for k, v in json.load(f).items()}
        except Exception:
            pass
        secs = sds_sections(pdf)
        with open(sec_path, "w", encoding="utf-8") as f:
            json.dump(secs, f, ensure_ascii=False)
        return pdf, secs

    def cached_sds(self, cas: str) -> Tuple[Optional[bytes], Optional[dict]]:
        """只讀快取（不連網）：(SDS PDF, 基本資料)，沒有就 None。"""
        d = self._cdir(cas)
        pdf = None
        try:
            with open(os.path.join(d, "sds.pdf"), "rb") as f:
                pdf = f.read()
        except OSError:
            pass
        return pdf, self._basic_cached(cas)

    def icon(self, url: str) -> Optional[bytes]:
        """運輸圖式小圖（GIF），快取到 ghs_cache/_icons/。"""
        name = re.sub(r"[^\w.-]", "_", url.rsplit("/", 1)[-1])
        p = os.path.join(CACHE_DIR, "_icons", name)
        if os.path.exists(p):
            with open(p, "rb") as f:
                return f.read()
        if self.down_left():
            return None
        try:
            self._pace()
            r = self.s.get(url, timeout=15)
            if r.status_code == 200 and r.content[:3] in (b"GIF", b"\x89PN"):
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as f:
                    f.write(r.content)
                return r.content
        except requests.RequestException:
            pass
        return None

    # ---------- 快報整合用：一列表格 → GHS ----------
    def resolve(self, name: str = "", cas_text: str = "", un: str = "") -> dict:
        """依 CAS（檢查碼正確者優先）→ UN → 中文名 找 GHS 物質。
        回傳 {"found": bool, "info": 基本資料|None, "matched_by", "notes": [...], "candidates": [...]}。"""
        name_n = nfkc(name).strip()
        cas_list = split_cas(cas_text)
        un = normalize_un(un)
        notes = []
        bad = [c for c in cas_list if not cas_ok(c)]
        for c in bad:
            notes.append(f"表列 CAS {c} 檢查碼不正確（可能抄錯）")
        good = [c for c in cas_list if cas_ok(c)]
        for c in good:
            info = self.by_cas(c)
            if info:
                return {"found": True, "info": info, "matched_by": f"CAS {c}", "notes": notes, "candidates": []}
        if good:
            notes.append(f"GHS 資料庫沒有 CAS {'、'.join(good)}")

        def pick(rows: List[dict], how: str) -> Optional[dict]:
            if not rows:
                return None
            for r in rows:
                if r["cas"] in cas_list:
                    return {"row": r, "why": f"{how}（CAS 相符）"}
            if name_n:
                def score(r):
                    n = re.sub(r"\(.*?\)|（.*?）", "", r["name"])
                    names = [x for x in re.split(r"[;；]", n) if x]
                    best = 0.0
                    for x in names:
                        if name_n == x:
                            return 2.0
                        if name_n in x or x in name_n:
                            best = max(best, 1.5)
                        best = max(best, difflib.SequenceMatcher(None, name_n, x).ratio())
                    return best
                scored = sorted(rows, key=score, reverse=True)
                if score(scored[0]) >= 0.6:
                    return {"row": scored[0], "why": f"{how}（名稱相近）"}
            if len(rows) == 1:
                return {"row": rows[0], "why": how}
            return None

        cands = []
        if un:
            rows = self.by_un(un)
            p = pick(rows, f"UN {un}")
            if p:
                info = self.basic_from_row(p["row"])
                if cas_list and info.get("cas") not in cas_list:
                    notes.append(f"表列 CAS {'、'.join(cas_list)}，GHS 查得 {info.get('name')} 為 {info.get('cas')}")
                return {"found": True, "info": info, "matched_by": p["why"], "notes": notes, "candidates": rows}
            cands += rows
        if name_n and not re.fullmatch(r"[\w\s-]*", name_n, re.ASCII):
            rows = self.by_name(name_n)
            p = pick(rows, "中文名稱")
            if p:
                info = self.basic_from_row(p["row"])
                if cas_list and info.get("cas") not in cas_list:
                    notes.append(f"表列 CAS {'、'.join(cas_list)}，GHS 查得 {info.get('name')} 為 {info.get('cas')}")
                return {"found": True, "info": info, "matched_by": p["why"], "notes": notes, "candidates": rows}
            cands += rows
        return {"found": False, "info": None, "matched_by": "", "notes": notes, "candidates": cands[:8]}


_client: Optional[GhsClient] = None
_client_lock = threading.Lock()


def get_client() -> GhsClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = GhsClient()
        return _client
