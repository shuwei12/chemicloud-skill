# -*- coding: utf-8 -*-
"""
chemicloud_client.py
====================
環境部「跨部會化學物質資訊平台」化學雲（https://chemicloud.moenv.gov.tw/ChemiCloud/）資料層。
CLI（chemicloud_query.py）、Telegram（chemicloud_bot.py）、快報整合（report_integrate.py）共用。

登入：帳號＋密碼＋身分證字號（chemicloud_cred.json，600；位置見 chemicloud_config），沒有驗證碼。
- session＝cookie JSESSIONID，存在 ~/.cache/chemicloud_session.json（600），CLI 與 bot 共用。
- 帳密錯 → 寫入 10 分鐘冷卻（同一個 cache 檔），冷卻中不再送登入，避免帳號被鎖。
- 所有 API 都是 POST WS/<path>，body 是 JSON 並帶 SessionToken（多數也要 accountId）。

地雷（2026-12-10 實測）：
- ComFacBiz/FindAllByDetailSearch 帶 txtChemicalChnName 會 >90 秒 → 永不使用。
- Chemical/FindAll 每次 3～7 秒 → 結果快取 10 分鐘。
- Chemical/FindAll 一定要帶 txtSortKeyWord（少了會回錯誤頁）。

本檔 import 時不做任何網路 I/O。
"""

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import requests

import chemicloud_config as cfg

log = logging.getLogger("chemicloud")

BASE_DIR = cfg.HOME
CRED_FILE = cfg.find_file("chemicloud_cred.json")
STATE_FILE = os.path.expanduser("~/.cache/chemicloud_session.json")
BASE = "https://chemicloud.moenv.gov.tw/ChemiCloud/"
WS = BASE + "WS/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
JSON_HDR = {"Content-Type": "application/json; charset=utf-8"}
TZ_TW = ZoneInfo("Asia/Taipei")

LOGIN_COOLDOWN = 600          # 帳密錯後 10 分鐘內不再送登入
REQ_TIMEOUT = 30
FINDALL_TIMEOUT = 45
CACHE_TTL = 600
DEFAULT_CITY = cfg.get("default_city")
EPA_SYSTEM = "環境部化學物質管理署毒性及關注化學物質登記申報系統"

# 廠商快報（簡要版）：跟網站上手動產製的一樣（ReportType 3、欄位 01;02;07;08;09）
REPORT_TYPE_BRIEF = "3"
REPORT_FIELDS_BRIEF = "01;02;07;08;09"
REPORT_TEXT_TYPE = cfg.get("report_tag")
REPORT_STATUS = {"0": "待處理", "1": "處理中", "2": "完成", "3": "失敗"}
REPORT_REUSE_SEC = 3600
REPORT_TIMEOUT = 600
REPORT_POLL = 10


class ChemiCloudError(Exception):
    """化學雲回應異常（當機、格式不對）。"""


class LoginError(ChemiCloudError):
    pass


class PasswordExpired(LoginError):
    pass


class LoginCooldown(LoginError):
    pass


# ============== 小工具 ==============
def _fw2hw(s: str) -> str:
    """全形數字/英文/標點 → 半形（化學雲地址常是全形數字）。"""
    out = []
    for ch in s or "":
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        elif o == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def _tf(v) -> bool:
    return str(v or "").upper() == "T"


def _dash(v) -> str:
    v = (v or "").strip() if isinstance(v, str) else ("" if v is None else str(v))
    return "" if v in ("-", "無資料") else v


def split_pk(pk: str) -> Tuple[str, str]:
    """'1+99655958' → ('1', '99655958')。0=公司、1=工廠、2=商業、3=其他（管制編號）。"""
    t, _, no = (pk or "").partition("+")
    if not t.isdigit() or not no:
        raise ValueError(f"廠商代碼格式不對：{pk}")
    return t, no


PK_TYPE_NAME = {"0": "公司", "1": "工廠", "2": "商業", "3": "場所"}
_INFO_PATH = {"0": "ComFacBiz/FindCompanyInfo", "1": "ComFacBiz/FindFactoryInfo",
              "2": "ComFacBiz/FindBusinessInfo", "3": "ComFacBiz/FindComFacBizInfo"}


def prefer_sites(items: List[dict]) -> List[dict]:
    """同名的公司登記(0+)與工廠/場所(1+/3+)並存時，只留工廠/場所（運作量申報在那裡）。"""
    sites = {x["name"] for x in items if not x.get("pk", "").startswith("0+")}
    return [x for x in items if not (x.get("pk", "").startswith("0+") and x["name"] in sites)]


def normalize_city(city: Optional[str]) -> str:
    c = (city or "").strip().replace("台", "臺")
    if not c:
        return DEFAULT_CITY
    if c in ("全國", "全部", "all", "All", "ALL"):
        return "All"
    return c


def roc_quarter(dt: Optional[datetime] = None) -> str:
    """現在的民國年＋季，例如 2026-12 → '1154'。"""
    dt = dt or datetime.now(TZ_TW)
    return f"{dt.year - 1911}{(dt.month - 1) // 3 + 1}"


def _addr_from_detail(detail: str) -> str:
    m = re.search(r"地址：([^；;]+)", detail or "")
    return _fw2hw(m.group(1).strip()) if m else ""


def load_cred(path: str, keys=None, label: str = "化學雲") -> dict:
    """讀化學雲帳密（檔案＋環境變數，見 chemicloud_config.load_cred）；
    沒給或沒填 → ChemiCloudError（不算登入失敗、不進冷卻）。"""
    try:
        return cfg.load_cred("chemicloud", path)[0]
    except cfg.CredError as e:
        raise ChemiCloudError(str(e))


# ============== client ==============
class ChemiCloudClient:
    def __init__(self, cred_file: str = CRED_FILE, state_file: str = STATE_FILE):
        self.cred_file = cred_file
        self.state_file = state_file
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Referer": BASE + "main.html",
                               "Origin": "https://chemicloud.moenv.gov.tw"})
        self._login_lock = threading.Lock()
        self._token = ""
        self._acc = ""
        self._cache: Dict[tuple, Tuple[float, object]] = {}
        self._cache_lock = threading.Lock()
        self._report_locks: Dict[str, threading.Lock] = {}
        self._dist_cache: Dict[str, List[str]] = {}
        self._load_cookies()

    # ---------- 狀態檔（cookie＋冷卻）----------
    def _read_state(self) -> dict:
        try:
            with open(self.state_file, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _write_state(self, **upd) -> None:
        st = self._read_state()
        st.update(upd)
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        tmp = self.state_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, self.state_file)

    def _load_cookies(self) -> None:
        ck = self._read_state().get("cookies") or {}
        for k, v in ck.items():
            self.s.cookies.set(k, v, domain="chemicloud.moenv.gov.tw", path="/ChemiCloud")

    def _save_cookies(self) -> None:
        self._write_state(cookies={c.name: c.value for c in self.s.cookies
                                   if "chemicloud" in (c.domain or "")},
                          saved_at=time.time())

    def cooldown_left(self) -> int:
        return max(0, int(self._read_state().get("cooldown_until", 0) - time.time()))

    # ---------- 登入 ----------
    def _get_session_value(self, key: str) -> str:
        try:
            r = self.s.post(WS + "Session/GetSession", data=json.dumps({"strParam": key}),
                            headers=JSON_HDR, timeout=REQ_TIMEOUT)
        except requests.RequestException as e:
            raise ChemiCloudError(f"連不上化學雲（{type(e).__name__}）")
        try:
            return (r.json() or {}).get("strValue") or ""
        except ValueError:
            return ""

    def _refresh_token(self) -> bool:
        tok = self._get_session_value("SessionToken")
        if tok:
            self._token = tok
            self._acc = self._get_session_value("accountId") or self._acc
            return True
        return False

    def login(self, force: bool = False) -> None:
        with self._login_lock:
            # 別的執行緒/程序可能剛登入：先試現有 cookie（含 cache 檔裡最新的）
            if not force:
                self._load_cookies()
                if self._refresh_token():
                    return
            left = self.cooldown_left()
            if left:
                raise LoginCooldown(f"化學雲登入失敗冷卻中，約 {left // 60 + 1} 分鐘後再試")
            cred = load_cred(self.cred_file)
            self.s.cookies.clear()
            body = {"txtAccountId": quote(cred["account"]), "txtPassword": quote(cred["password"], safe=""),
                    "txtVerification": quote(cred["id_no"]), "b64SignedData": "", "pin": ""}
            try:   # 網路錯誤不算登入失敗（不進冷卻）
                self.s.get(BASE + "index.html", timeout=REQ_TIMEOUT)
                r = self.s.post(WS + "Login/ChkLoginInfo", data=json.dumps(body), headers=JSON_HDR,
                                timeout=REQ_TIMEOUT)
            except requests.RequestException as e:
                raise ChemiCloudError(f"連不上化學雲（{type(e).__name__}）")
            try:
                d = r.json()
            except ValueError:
                raise ChemiCloudError(f"化學雲登入頁異常（HTTP {r.status_code}）")
            ok = int(d.get("isSuccess") or 0)
            if ok == 1 and self._refresh_token():
                self._save_cookies()
                self._write_state(cooldown_until=0, last_login=time.time())
                log.info("化學雲登入成功")
                return
            msg = (d.get("errorMsg") or "").strip() or f"isSuccess={ok}"
            if ok < 0:
                self._write_state(cooldown_until=time.time() + LOGIN_COOLDOWN)
                raise PasswordExpired(f"化學雲密碼需要變更：{msg}")
            self._write_state(cooldown_until=time.time() + LOGIN_COOLDOWN)
            raise LoginError(f"化學雲登入失敗：{msg}")

    def _ensure_token(self) -> None:
        if not self._token:
            self.login()

    def _may_relogin(self) -> bool:
        now = time.time()
        if now - getattr(self, "_last_forced", 0) < 60:
            return False
        self._last_forced = now
        return True

    # ---------- 呼叫 ----------
    def _post(self, path: str, payload, timeout: float):
        data = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
        if isinstance(data, str):
            data = data.encode("utf-8")
        return self.s.post(WS + path, data=data, headers=JSON_HDR, timeout=timeout)

    def call(self, path: str, body: Optional[dict] = None, *, acc: bool = True,
             raw_body: Optional[str] = None, timeout: float = REQ_TIMEOUT):
        """body 會自動補 SessionToken（acc=True 再補 accountId）。raw_body＝整段當 body（DDList 類）。
        回應不是 JSON：先確認 session 還在；不在就重新登入再試一次，在就當成化學雲錯誤。"""
        self._ensure_token()
        for attempt in (1, 2):
            if raw_body is not None:
                payload = raw_body if raw_body != "@token" else self._token
            else:
                payload = dict(body or {})
                payload["SessionToken"] = self._token
                if acc:
                    payload["accountId"] = self._acc
            try:
                r = self._post(path, payload, timeout)
            except requests.Timeout:
                raise ChemiCloudError(f"化學雲回應逾時（{path}）")
            except requests.RequestException as e:
                raise ChemiCloudError(f"連不上化學雲（{type(e).__name__}）")
            try:
                return r.json()
            except ValueError:
                pass
            # 回錯誤頁：token 可能已過期（GetSession 仍會回舊 token，不能拿來判斷）→ 重新登入一次。
            # 60 秒內已經強制登入過就不再登入（避免格式錯的請求造成一直登入）。
            if attempt == 1 and self._may_relogin():
                log.info("化學雲回錯誤頁，重新登入後再試（%s）", path)
                self._token = ""
                self.login(force=True)
                continue
            raise ChemiCloudError(f"化學雲回應異常（{path}，HTTP {r.status_code}）")

    def _cached(self, key: tuple, fn: Callable, ttl: int = CACHE_TTL):
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self._cache_lock:
            self._cache[key] = (now, val)
            if len(self._cache) > 500:
                for k in sorted(self._cache, key=lambda k: self._cache[k][0])[:100]:
                    self._cache.pop(k, None)
        return val

    # ============== 化學物質 ==============
    @staticmethod
    def _chem_item(x: dict) -> dict:
        return {"sn": str(x.get("PK") or x.get("ChemicalSN") or ""),
                "name": (x.get("MainTitle") or x.get("ChemicalChnName") or "").strip(),
                "cas": _dash(x.get("MainDetail") if "MainDetail" in x else x.get("CASNo")),
                "en": _dash(x.get("SubDetail") if "SubDetail" in x else x.get("ChemicalEngName")),
                "un": _dash(x.get("UNNo")),
                "toxic": _tf(x.get("HasToxicData")), "sds": _tf(x.get("HasSDS")),
                "car": _tf(x.get("HasCar")), "sds_type": x.get("SDSType") or "",
                "declare": _dash(x.get("DeclareDate"))}

    def search_chemicals(self, keyword: str, page: int = 1, rows: int = 20) -> Tuple[int, List[dict]]:
        kw = (keyword or "").strip()
        if not kw:
            return 0, []

        def fetch():
            d = self.call("Chemical/FindAll", {"txtSearchKeyWord": kw, "txtSortKeyWord": "",
                                               "currentPage": page, "pageRowsCount": rows},
                          timeout=FINDALL_TIMEOUT)
            items = [self._chem_item(x) for x in (d.get("dataListSet") or [])]
            return int(d.get("dataTotalCount") or 0), items
        return self._cached(("findall", kw, page, rows), fetch)

    def chemical_info(self, sn: str) -> dict:
        def fetch():
            d = self.call("Chemical/FindChemicalInfo", {"PK": str(sn)})
            if not d.get("ChemicalChnName") and not d.get("CASNo"):
                raise ChemiCloudError(f"查無化學物質 {sn}")

            def aliases(s, n=8):
                parts = re.split(r"[;；｜|]", s or "")
                out = []
                for p in parts:
                    p = p.strip()
                    if p and p not in out and "#NAME" not in p and len(p) <= 30:
                        out.append(p)
                return out[:n]
            return {"sn": str(sn), "name": d.get("ChemicalChnName") or "", "en": _dash(d.get("ChemicalEngName")),
                    "cas": _dash(d.get("CASNo")), "un": _dash(d.get("UNNo")),
                    "formula": _dash(d.get("ChemicalFormula")),
                    "aliases_zh": aliases(d.get("ChemiChnAliases")), "aliases_en": aliases(d.get("ChemiEngAliases")),
                    "inhibited": d.get("IsInhibited") == "是", "industry": _dash(d.get("IndustryInfo")),
                    "max_behavior": _dash(d.get("MaxOptBehavior")),
                    "toxic": _tf(d.get("HasToxicData")), "sds": _tf(d.get("HasSDS")), "car": _tf(d.get("HasCar")),
                    "sds_type": d.get("SDSType") or ""}
        return self._cached(("cinfo", str(sn)), fetch)

    def chemical_companies(self, sn: str, city: str = DEFAULT_CITY, district: str = "All",
                           rows: int = 50) -> Tuple[int, List[dict]]:
        """運作此物質的廠商（化學雲『使用此化學物質的廠商』），再用災防主題補負責人/座標（查不到就略過）。"""
        city = normalize_city(city)
        district = district or "All"

        def fetch():
            d = self.call("Chemical/FindUseChemiComInfo",
                          {"PK": str(sn), "CityName": city, "District": district,
                           "currentPage": 1, "pageRowsCount": rows})
            out = []
            for x in d.get("dataListSet") or []:
                out.append({"pk": x.get("PK") or "", "name": (x.get("MainTitle") or "").strip(),
                            "addr": _addr_from_detail(x.get("MainDetail")),
                            "type": x.get("ComFacBizType") or "", "admin_no": x.get("AdminNo") or ""})
            total = int(d.get("dataTotalCount") or len(out))
            try:
                if city != "All":
                    dd = self.call("DisasterTheme/FindAll", {"ChemicalSN": str(sn), "ComFacBizName": "",
                                                             "Country": city, "District": district})
                    geo = {(y.get("ComFacBizType"), y.get("AdminNo")): y for y in dd.get("dataListSet1") or []}
                    for c in out:
                        g = geo.get((c["type"], c["admin_no"]))
                        if g:
                            c["responsible"] = _dash(g.get("ResponsibleName"))
                            try:
                                c["lat"], c["lng"] = float(g["Lat"]), float(g["Lng"])
                            except (TypeError, ValueError, KeyError):
                                pass
            except ChemiCloudError as e:
                log.info("災防主題補座標失敗（略過）：%s", e)
            return total, out
        return self._cached(("ccom", str(sn), city, district, rows), fetch)

    def download_pdf(self, item: dict, kind: str = "sds") -> Tuple[bytes, str]:
        """item 要有 sn、cas、sds_type。kind: sds | car（毒化物應變卡）。回傳 (pdf bytes, 檔名)。"""
        self._ensure_token()
        for attempt in (1, 2):
            q = {"SessionToken": self._token, "accountId": self._acc, "ChemicalSN": item["sn"]}
            if kind == "car":
                path, q["ToxicInfoType"] = "Chemical/GetToxicInfoFile", "Car"
            else:
                path = "Chemical/GetSDSFile"
                q.update({"CASNo": item.get("cas") or "", "SDSType": item.get("sds_type") or "MOL"})
            r = self.s.get(WS + path + "?" + urlencode(q), timeout=60)
            if r.content[:4] == b"%PDF":
                label = "應變卡" if kind == "car" else "SDS"
                return r.content, f"{item.get('name') or item['sn']}_{label}.pdf"
            if attempt == 1 and self._may_relogin():
                self.login(force=True)
                continue
            raise ChemiCloudError("化學雲沒有提供這份 PDF")
        raise ChemiCloudError("下載失敗")

    # ============== 廠商 ==============
    def search_companies(self, keyword: str = "", city: str = DEFAULT_CITY, district: str = "All",
                         address: str = "", rows: int = 30) -> Tuple[int, List[dict]]:
        city = normalize_city(city)

        def fetch():
            d = self.call("ComFacBiz/FindAllByDetailSearch",
                          {"txtSearchKeyWord_Fac": keyword or "", "txtBusinessItem": "", "sltCity": city,
                           "sltDistrict": district or "All", "txtAddress": address or "",
                           "txtChemicalChnName": "", "txtSortKeyWord": "",
                           "currentPage": 1, "pageRowsCount": rows})
            out = []
            for x in d.get("dataListSet") or []:
                sub = x.get("SubDetail") or ""
                out.append({"pk": x.get("PK") or "", "name": (x.get("MainTitle") or "").strip(),
                            "addr": _fw2hw((re.search(r"地址：([^、；;]+)", sub) or [None, ""])[1]).strip(),
                            "type": x.get("ComFacBizType") or "", "uses_chem": _tf(x.get("HasUseChemi")),
                            "status": (x.get("Status") or "").replace("公司狀況：", "")})
            return int(d.get("dataTotalCount") or len(out)), out
        return self._cached(("fsearch", keyword, city, district, address, rows), fetch)

    def company_info(self, pk: str) -> dict:
        t, no = split_pk(pk)

        def fetch():
            d = self.call(_INFO_PATH[t], {"ComFacBizType": t, "AdminNo": no})
            name = (d.get("FactoryName") or d.get("CompanyName") or d.get("ComFacBizName")
                    or d.get("BusinessName") or "").strip()
            if not name:
                raise ChemiCloudError(f"查無廠商 {pk}")
            addr = (d.get("FactoryAddressComb") or d.get("CompanyAddress") or d.get("ComFacBizAddr")
                    or d.get("BusinessAddress") or "")
            return {"pk": pk, "type": t, "type_name": PK_TYPE_NAME.get(t, ""), "name": name,
                    "addr": _fw2hw(_dash(addr)),
                    "tel": _dash(d.get("FactoryTel") or d.get("CompanyTel")),
                    "responsible": _dash(d.get("ResponsibleName")),
                    "reg_no": _dash(d.get("FactoryRegNo")) or (no if t == "1" else ""),
                    "ban": _dash(d.get("ComBizAdminNo") or d.get("BusinessAdminNo")) or (no if t == "0" else ""),
                    "ems_no": _dash(d.get("EmsNo")),
                    "status": _dash(d.get("CompanyStatusDesc")),
                    "land": _dash(d.get("LandAreaName")),
                    "behavior": _dash(d.get("OperationBehavior")),
                    "business": _dash(d.get("BusinessDesc")),
                    "has_report": _tf(d.get("HasComReport")), "uses_chem": _tf(d.get("UseChemi"))}
        return self._cached(("finfo", pk), fetch)

    def company_chemicals(self, pk: str, rows: int = 60) -> Tuple[int, List[dict]]:
        t, no = split_pk(pk)

        def fetch():
            d = self.call("ComFacBiz/FindUseChemiList", {"ComFacBizType": t, "AdminNo": no,
                                                         "currentPage": 1, "pageRowsCount": rows}, acc=False)
            items = [self._chem_item(x) for x in d.get("dataListSet") or []]
            return int(d.get("dataTotalCount") or len(items)), items
        return self._cached(("fchem", pk, rows), fetch)

    def latest_amount(self, pk: str, sn: str) -> Optional[dict]:
        """環境部毒化物申報系統最近一季的 結餘量/使用/買入（公噸等）。沒有申報 → None。"""
        t, no = split_pk(pk)

        def fetch():
            systems = self.call("DDList/DataSearchDetailSys",
                                {"ComFacBizType": t, "AdminNo": no, "ChemicalPK": str(sn), "Page": ""}, acc=False)
            names = [x.get("Value") for x in systems] if isinstance(systems, list) else []
            if EPA_SYSTEM not in names:
                return None
            d = self.call("DataSearchDetail/GetOpAmtList",
                          {"ComFacBizType": t, "AdminNo": no, "ChemicalSN": str(sn),
                           "txtStartDate": "1031", "txtEndDate": roc_quarter(),
                           "sltSourceSystem": EPA_SYSTEM, "Page": "1",
                           "chkPurchase": True, "chkSelling": True, "chkImport": True,
                           "chkProduction": True, "chkUseage": True, "chkStorage": True})
            rows = d.get("dataListSet") or []
            if not rows:
                return None

            def qkey(s):
                m = re.match(r"(\d+)年第(\d)季", s or "")
                return (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            latest = max((r.get("DeclareDate") for r in rows), key=qkey)
            out = {"quarter": latest, "unit": "", "storage": None, "use": None, "buy": None}
            for r in rows:
                if r.get("DeclareDate") != latest:
                    continue
                try:
                    amt = float(r.get("OperationAmt"))
                except (TypeError, ValueError):
                    continue
                key = {"結餘量": "storage", "使用": "use", "買入": "buy"}.get(r.get("Activity"))
                if key:
                    out[key] = (out[key] or 0) + amt
                out["unit"] = r.get("QuantityUnit") or out["unit"]
            return out
        return self._cached(("amt", pk, str(sn)), fetch, ttl=3600)

    def amounts_for(self, pairs: List[Tuple[str, str]], limit: int = 15, total_timeout: float = 25) -> Dict:
        """(pk, sn) 多筆並行查運作量；超過上限或逾時的不查（呼叫端顯示「—」）。"""
        out: Dict[Tuple[str, str], Optional[dict]] = {}
        pairs = pairs[:limit]
        if not pairs:
            return out
        ex = ThreadPoolExecutor(max_workers=4)
        futs = {ex.submit(self.latest_amount, pk, sn): (pk, sn) for pk, sn in pairs}
        done, _ = wait(futs, timeout=total_timeout)
        for f in done:
            try:
                out[futs[f]] = f.result()
            except Exception as e:
                log.info("運作量查詢失敗 %s：%s", futs[f], e)
        ex.shutdown(wait=False, cancel_futures=True)
        return out

    def districts(self, city: str = DEFAULT_CITY) -> List[str]:
        city = normalize_city(city)
        if city == "All":
            return []
        if city not in self._dist_cache:
            d = self.call("DDList/DistrictList", raw_body=city)
            self._dist_cache[city] = [x.get("Value") for x in d or [] if x.get("Value") not in (None, "All")]
        return self._dist_cache[city]

    def company_suggest(self, text: str) -> List[dict]:
        """化學雲廠商名稱自動完成（慢，約 10 秒；只在查無時才用）。"""
        try:
            d = self.call("CommUtil/GetComSearchAutoData", raw_body=text, timeout=30)
        except ChemiCloudError:
            return []
        out, seen = [], set()
        for x in d or []:
            pk, name = x.get("value"), (x.get("data") or "").strip()
            if pk and pk not in seen:
                seen.add(pk)
                out.append({"pk": pk, "name": name})
        return out

    # ============== 用案發地點找廠商 ==============
    def companies_near_address(self, location: str, city: str = DEFAULT_CITY) -> Tuple[str, List[dict]]:
        """回傳 (說明, 廠商清單)。地址比對是字串比對，不是距離。"""
        loc = _fw2hw(location or "").strip()
        loc = re.sub(r"\s+", "", loc)
        if re.search(r"\d+(?:\.\d+)?\s*[kK公里]", loc) and re.search(r"(台|臺|縣|嘉|線|道)", loc) \
                and not re.search(r"[路街巷號]", loc):
            return "案發地點是道路里程，沒有門牌可比對，請改用 /com 廠商名", []
        loc = loc.replace("台", "臺")
        loc = re.sub(r"^(臺灣省)?" + re.escape(normalize_city(city)), "", loc)
        district = ""
        for dname in self.districts(city):
            if loc.startswith(dname) or dname in loc[:6]:
                district = dname
                loc = loc[loc.find(dname) + len(dname):]
                break
        tries = []
        no_village = re.sub(r"^[^\d\s]{1,4}[村里](?:\d+鄰)?", "", loc)
        m = re.search(r"([^\d\s鄉鎮市村里]{1,8}?(?:路|街|大道)(?:[一二三四五六七八九十\d]+段)?)", no_village)
        if m:
            tries.append(m.group(1))
        m2 = re.search(r"([^\d\s]{1,4}[村里])(?:\d+鄰)?([^\d\s]{1,6})", loc)
        if m2:
            tries.append(m2.group(1) + m2.group(2))
            tries.append(m2.group(2))
        bare = re.sub(r"\d+.*$", "", loc)
        if bare and bare not in tries:
            tries.append(bare)
        for kw in [t for t in tries if len(t) >= 2]:
            total, items = self.search_companies("", city, district or "All", address=kw, rows=30)
            if items:
                where = f"{district}{kw}" if district else kw
                return f"地址含「{where}」的廠商（字串比對，非距離）", items
        return f"化學雲查無地址符合「{location}」的廠商（地址比對可能不準）", []

    # ============== 廠商快報 ==============
    def report_match(self, name_or_pk: str) -> List[dict]:
        """CompareCom：只回轄區內有運作量申報的廠商。"""
        d = self.call("ComReport/CompareCom", {"txtComFacBizName": name_or_pk}, acc=False)
        out = []
        for x in d.get("dataListSet") or []:
            out.append({"pk": x.get("PK") or "", "name": (x.get("ComFacBizName") or "").strip(),
                        "reg_no": _dash(x.get("ComFacBizFactoryRegNo")),
                        "ban": _dash(x.get("ComFacBizAdminNo")),
                        "addr": _fw2hw(_dash(x.get("RegularAddr")))})
        return out

    def report_eligible(self, pk: str, name: str) -> Optional[dict]:
        """這家能不能產快報（CompareCom 只回本轄有運作量申報的）；能 → 回該筆，不能 → None。"""
        _, no = split_pk(pk)
        for kw in dict.fromkeys([name, re.sub(r"(股份)?有限公司.*$", "", name)]):
            if not kw:
                continue
            for x in self.report_match(kw):
                if x["pk"] == pk or no in (x.get("reg_no"), x.get("ban")):
                    return x
        return None

    def report_list(self, rows: int = 30) -> List[dict]:
        d = self.call("ComReport/GetResultList", {"SearchKeyWord": "", "currentPage": 1, "pageRowsCount": rows})
        out = []
        for x in d.get("dataListSet") or []:
            m = re.match(r"(\d{4})/(\d{2})/(\d{2})/?\s*(\d{2}):(\d{2}):(\d{2})", x.get("CreateDate") or "")
            ts = (datetime(*map(int, m.groups()), tzinfo=TZ_TW).timestamp() if m else 0)
            out.append({"sn": x.get("ComReportSN") or "", "status": str(x.get("Status") or ""),
                        "progress": x.get("Progress") or "", "name": (x.get("ComFacBizName") or "").strip(),
                        "reg_no": _dash(x.get("ComFacBizFactoryRegNo")), "ban": _dash(x.get("ComFacBizAdminNo")),
                        "report_name": x.get("ComReportNM") or "", "type": x.get("ReportType") or "",
                        "created": ts})
        return out

    @staticmethod
    def _report_is_for(rep: dict, pk: str) -> bool:
        _, no = split_pk(pk)
        return no in (rep.get("reg_no"), rep.get("ban"))

    def report_find_recent(self, pk: str, within: int = REPORT_REUSE_SEC) -> Optional[dict]:
        """同廠商、簡要版、within 秒內建立、沒失敗的快報（完成或還在跑）。"""
        now = time.time()
        for rep in self.report_list():
            if rep["type"] == REPORT_TYPE_BRIEF and self._report_is_for(rep, pk) \
                    and rep["status"] != "3" and now - rep["created"] < within:
                return rep
        return None

    def report_create(self, pk: str, name: str) -> None:
        label = f"{cfg.get('report_prefix')}-{name}-{datetime.now(TZ_TW):%Y%m%d-%H%M}"[:60]
        last = None
        for text_type in (REPORT_TEXT_TYPE, ""):
            d = self.call("ComReport/AddComReport",
                          {"txtComReportNM": label, "OriPK": pk, "TextType": text_type,
                           "ReportType": REPORT_TYPE_BRIEF, "SelectField": REPORT_FIELDS_BRIEF})
            last = d
            if (isinstance(d, (int, str)) and str(d) == "1") or (isinstance(d, dict) and int(d.get("isSuccess") or 0) == 1):
                log.info("化學雲快報已送出產製：%s（%s）", name, pk)
                return
        raise ChemiCloudError(f"化學雲拒絕產製快報：{str(last)[:120]}")

    def report_status(self, sn: str) -> Optional[dict]:
        for rep in self.report_list():
            if rep["sn"] == str(sn):
                return rep
        return None

    def report_download(self, sn: str) -> bytes:
        self._ensure_token()
        for attempt in (1, 2):
            q = {"ComReportSN": str(sn), "SessionToken": self._token, "accountId": self._acc,
                 "Type": "PDF", "webSiteAddr": BASE}
            r = self.s.get(WS + "ComReport/GetPrintData?" + urlencode(q), timeout=180)
            if r.content[:4] == b"%PDF":
                return r.content
            if attempt == 1 and self._may_relogin():
                self.login(force=True)
                continue
            raise ChemiCloudError("快報 PDF 下載失敗")
        raise ChemiCloudError("快報 PDF 下載失敗")

    def make_brief_report(self, pk: str, name: str = "",
                          on_progress: Optional[Callable[[str], None]] = None,
                          timeout: int = REPORT_TIMEOUT) -> Tuple[bytes, dict]:
        """產（或重用 1 小時內的）簡要版快報並下載。同一 PK 同時只跑一個（後到的等前一個做完再重用）。
        回傳 (pdf bytes, 快報資訊)。"""
        lock = self._report_locks.setdefault(pk, threading.Lock())
        with lock:
            def say(s):
                if on_progress:
                    try:
                        on_progress(s)
                    except Exception:
                        pass
            rep = self.report_find_recent(pk)
            if not rep:
                if not name:
                    name = self.company_info(pk)["name"]
                self.report_create(pk, name)
                time.sleep(2)
                rep = self.report_find_recent(pk, within=600)
                if not rep:
                    raise ChemiCloudError("快報已送出，但在結果清單找不到（請到化學雲網站「廠商快報結果」查看）")
            else:
                say("♻️ 使用 1 小時內產製的快報")
            t0 = time.time()
            last = None
            while rep["status"] != "2":
                if rep["status"] == "3":
                    raise ChemiCloudError("化學雲快報產製失敗（請到化學雲網站「廠商快報結果」查看）")
                if time.time() - t0 > timeout:
                    raise ChemiCloudError(f"快報產製超過 {timeout // 60} 分鐘仍未完成，請稍後到化學雲網站「廠商快報結果」查看")
                st = REPORT_STATUS.get(rep["status"], rep["status"])
                msg = f"{st} {rep['progress']}%" if rep["status"] == "1" and rep["progress"] else st
                if msg != last:
                    say(msg)
                    last = msg
                time.sleep(REPORT_POLL)
                rep = self.report_status(rep["sn"]) or rep
            say("下載快報 PDF")
            return self.report_download(rep["sn"]), rep


# ============== 單例（bot 與 CLI 共用一個程序內的 client）==============
_client: Optional[ChemiCloudClient] = None
_client_lock = threading.Lock()


def get_client() -> ChemiCloudClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = ChemiCloudClient()
        return _client
