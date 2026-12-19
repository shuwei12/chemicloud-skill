# -*- coding: utf-8 -*-
"""
chemicloud_config.py — 化學雲／GHS 工具的檔案位置與設定（可攜）。

帳密與設定檔（chemicloud_cred.json、ghs_cred.json、config.json）依序找：
  1. 環境變數 CHEMICLOUD_CONFIG_DIR
  2. ~/.config/chemicloud/
  3. CHEMICLOUD_HOME（沒設就是本程式所在目錄）——原本的 nfa_bot 環境放在這裡
帳密也可以用環境變數給（例如 AI 代理平台的「密鑰設定」），環境變數優先於檔案：
  CHEMICLOUD_ACCOUNT、CHEMICLOUD_PASSWORD、CHEMICLOUD_ID_NO、GHS_ACCOUNT、GHS_PASSWORD
  密鑰設定每個網站只有兩欄時，化學雲的身分證字號可以接在帳號後面（中間空一格）：
  「帳號 A123456789」；沒有另外給身分證字號時會自動拆開。
GHS 快取：環境變數 CHEMICLOUD_GHS_CACHE → 程式目錄的 ghs_cache/（已存在才用）→ ~/.cache/chemicloud/ghs_cache
登入 session／冷卻狀態固定在 ~/.cache/（每台機器各自一份）。

本檔 import 時不做任何網路 I/O。
"""
import json
import os
import re
from typing import Any, Dict, List, Tuple

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("CHEMICLOUD_HOME") or CODE_DIR

DEFAULTS = {
    "default_city": "嘉義縣",     # /chem、where、com 沒指定縣市時的範圍
    "report_tag": "Telegram",     # 廠商快報在化學雲網站上的分類（看得出是誰產的）
    "report_prefix": "TG",        # 廠商快報名稱前綴
}


def config_dirs() -> List[str]:
    out = []
    if os.environ.get("CHEMICLOUD_CONFIG_DIR"):
        out.append(os.path.expanduser(os.environ["CHEMICLOUD_CONFIG_DIR"]))
    out.append(os.path.expanduser("~/.config/chemicloud"))
    out.append(HOME)
    return out


def find_file(name: str) -> str:
    """回傳第一個存在的位置；都不存在就回第一順位（錯誤訊息用來告訴使用者要放哪）。"""
    dirs = config_dirs()
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return os.path.join(dirs[0], name)


def ghs_cache_dir() -> str:
    if os.environ.get("CHEMICLOUD_GHS_CACHE"):
        return os.path.expanduser(os.environ["CHEMICLOUD_GHS_CACHE"])
    legacy = os.path.join(HOME, "ghs_cache")
    if os.path.isdir(legacy):
        return legacy
    return os.path.expanduser("~/.cache/chemicloud/ghs_cache")


_cfg = None


def get(key: str, default: Any = None) -> Any:
    global _cfg
    if _cfg is None:
        _cfg = dict(DEFAULTS)
        p = find_file("config.json")
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    _cfg.update({k: v for k, v in (json.load(f) or {}).items() if v not in (None, "")})
            except Exception:
                pass
    return _cfg.get(key, default)


# ============== 帳密 ==============
CRED_FILES = {"chemicloud": "chemicloud_cred.json", "ghs": "ghs_cred.json"}
CRED_KEYS = {"chemicloud": ("account", "password", "id_no"), "ghs": ("account", "password")}
CRED_ENV = {
    "chemicloud": {"account": "CHEMICLOUD_ACCOUNT", "password": "CHEMICLOUD_PASSWORD",
                   "id_no": "CHEMICLOUD_ID_NO"},
    "ghs": {"account": "GHS_ACCOUNT", "password": "GHS_PASSWORD"},
}
CRED_LABEL = {"chemicloud": "化學雲", "ghs": "GHS"}
KEY_LABEL = {"account": "帳號", "password": "密碼", "id_no": "身分證字號"}
# 身分證／居留證：1 英文字母＋1 英數＋8 數字；前面用空白或 / , | ; 跟帳號（或密碼）隔開
_ID_TAIL = re.compile(r"^(.*?\S)[\s/／,，|｜;；]+([A-Za-z][A-Za-z0-9]\d{8})\s*$", re.S)


class CredError(Exception):
    """帳密沒給或格式不對（不算登入失敗、不進冷卻）。"""


def split_id(value: str) -> Tuple[str, str]:
    """「帳號 A123456789」→（帳號, A123456789）；沒接身分證字號 →（原字串, ""）。"""
    m = _ID_TAIL.match(value or "")
    return (m.group(1), m.group(2).upper()) if m else (value, "")


def id_checksum_ok(idn: str) -> bool:
    """台灣身分證／新式居留證（第 2 碼 1、2、8、9）檢查碼；其他格式回 True（不檢查）。"""
    idn = (idn or "").upper()
    if not re.fullmatch(r"[A-Z][1289]\d{8}", idn):
        return True
    code = "ABCDEFGHJKLMNPQRSTUVXYWZIO".index(idn[0]) + 10
    n = [code // 10, code % 10] + [int(ch) for ch in idn[1:]]
    w = [1, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1]
    return sum(a * b for a, b in zip(n, w)) % 10 == 0


def load_cred(kind: str, path: str = None) -> Tuple[Dict[str, str], str]:
    """讀帳密：檔案為底、環境變數蓋上去；化學雲沒給身分證字號就從帳號（或密碼）尾端拆。
    回傳（cred, 來源說明）。缺東西 → CredError。"""
    label = CRED_LABEL[kind]
    path = path or find_file(CRED_FILES[kind])
    cred, src = {}, []
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                cred = {k: str(v) for k, v in (json.load(f) or {}).items() if v is not None}
            src.append(path)
        except (OSError, ValueError):
            raise CredError(f"{label}帳密檔 {path} 讀不了或不是正確的 JSON")
    env = {k: os.environ.get(v, "") for k, v in CRED_ENV[kind].items()}
    if any(v.strip() for v in env.values()):
        cred.update({k: v for k, v in env.items() if v.strip()})
        src.insert(0, "環境變數")
    if not src:
        raise CredError(f"找不到{label}帳密：沒有環境變數 {CRED_ENV[kind]['account']} 等，"
                        f"也沒有 {path}（用 setup 建立）")
    cred = {k: cred.get(k, "") for k in CRED_KEYS[kind]}
    if kind == "chemicloud" and not cred["id_no"].strip():
        for f in ("account", "password"):
            rest, idn = split_id(cred[f])
            if idn:
                cred[f], cred["id_no"] = rest, idn
                break
    miss = [KEY_LABEL[k] for k in CRED_KEYS[kind] if not cred[k].strip()]
    if miss:
        hint = ("（密鑰設定只有兩欄時，身分證字號接在帳號後面、中間空一格）"
                if kind == "chemicloud" and "身分證字號" in miss else "")
        raise CredError(f"{label}帳密不完整，缺 {'、'.join(miss)}{hint}｜來源：{'＋'.join(src)}")
    return cred, "＋".join(src)


def write_private_json(path: str, data: dict) -> None:
    """寫成只有自己能讀的檔（600），目錄 700。"""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
