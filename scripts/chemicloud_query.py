#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chemicloud_query.py — 化學雲（環境部跨部會化學物質資訊平台）＋ 職安署 GHS 查詢 CLI。
Claude Code skill「chemicloud」用這支；Telegram bot 用同一套模組（chemicloud_bot.py）。

  chem  <名稱|CAS|UN>                 找化學物質（容錯；多筆列候選＋SN，exit 2）
  info  <名稱|CAS|UN|SN>              化學物質明細（別名、用途、毒化物/SDS/應變卡）
  where <物質> [--city 嘉義縣|全國] [--district 鄉鎮] [--amount]   哪些廠商運作此物質
  com   <廠商名|PK> [--city] [--district]                         找廠商
  near  <案發地點>                     用地址找廠商（字串比對）
  uses  <廠商名|PK> [--amount]         廠商運作哪些化學物質
  amount <廠商PK> <物質>              最近一季運作量（結餘/使用/買入）
  sds   <物質> [--car] --out 檔.pdf    下載化學雲 SDS／毒化物應變卡
  card  chem|com <查詢> --out 圖.png   產圖卡
  report <廠商名|PK> --out 快報.pdf [--wait 600]                  產/下載廠商快報（簡要版）
  integrate <快報.pdf|廠商名|PK> --out-dir 目錄 [--api]           快報整合一次跑完（需要內建 AI：ai_json）
  沒有內建 AI（由呼叫的 AI 代理自己擷取／統整）時分三步：
    integrate-prepare <快報.pdf|廠商名|PK> --out-dir 目錄   → 各頁圖片＋文字層＋EXTRACT.md；代理寫 extraction.json
    integrate-lookup --out-dir 目錄                          → GHS／化學雲 SDS、重點卡、配置圖、facts.json＋SUMMARIZE.md；代理寫 summary.json
      （沒有帳密時：把自己下載的 SDS PDF 放進 目錄/sds/，檔名用代號如 A-01.pdf，再跑一次 integrate-lookup）
    integrate-finish --out-dir 目錄 [--via 名稱]             → summary.md＋總表.png
  ghs   <CAS|UN|名稱> [--sds 檔.pdf]   職安署 GHS 查物質
  setup [--tag 名稱] < key=value     建帳密／設定檔（~/.config/chemicloud，600）；值從標準輸入或環境變數來
  doctor                               自我檢查：套件、字型、帳密、化學雲／GHS 連線（不登入）
帳密也可以直接用環境變數（密鑰設定）：CHEMICLOUD_ACCOUNT、CHEMICLOUD_PASSWORD、[CHEMICLOUD_ID_NO]、
GHS_ACCOUNT、GHS_PASSWORD。化學雲身分證字號可接在帳號後面（中間空一格）。
共通：--json、--limit N（預設 20）、--no-ai
資料僅供勤務參考，勿外傳。
"""

import argparse
import json
import logging
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import chemicloud_client as cc  # noqa: E402
import chemicloud_config as cfg  # noqa: E402
import chemicloud_match as cm  # noqa: E402

EXIT_CHOICES = 2
EXIT_NOTFOUND = 3
EXIT_NEED_AGENT = 4
NO_AI_HINT = ("→ 這個環境沒有內建 AI 推測：請你（AI 代理）自己推測標準中文名、英文名或 CAS，"
              "再用 chem 查一次；回覆時標明是推測")


def out(args, data, text_lines):
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=1, default=str))
    else:
        print("\n".join(text_lines))


def scope(args):
    city = args.city or cc.DEFAULT_CITY
    if city in ("全國", "全部", "All", "all"):
        city = "All"
    return city, args.district or "All"


def amt_text(a):
    if not a:
        return "—"
    parts = [f"{k} {a[key]:g}" for k, key in (("結餘", "storage"), ("使用", "use"), ("買入", "buy"))
             if a.get(key) is not None]
    return f"{' / '.join(parts)} {a.get('unit', '')}（{a.get('quarter', '')}）" if parts else "—"


def resolve_chem(args, q):
    r = cm.match_chemical(q, allow_ai=not args.no_ai)
    if r["exact"]:
        if r["note"]:
            print(f"# {r['note']}", file=sys.stderr)
        return r["exact"]
    if r["choices"]:
        lines = [r["note"]] + [f"  SN {c['sn']:>7}  {cm.display_name(c)}  CAS {c.get('cas') or '-'}"
                               + ("  ☠毒化物" if c.get("toxic") else "") + ("  🤖AI推測" if c.get("ai") else "")
                               for c in r["choices"]]
        if r["more"]:
            lines.append(f"  …另有 {r['more']} 筆")
        lines.append("→ 用 SN 再查一次（例如 info <SN>）")
        if r["via"] == "weak" and not cm.ai_available():
            lines.append(NO_AI_HINT)
        out(args, r, lines)
        sys.exit(EXIT_CHOICES)
    out(args, r, [r["note"]] + ([NO_AI_HINT] if not cm.ai_available() else []))
    sys.exit(EXIT_NOTFOUND)


def resolve_com(args, q, city=None, district="All"):
    city = city or cc.DEFAULT_CITY
    r = cm.match_company(q, city=city, district=district)
    if r["exact"]:
        return r["exact"]["pk"]
    if r["choices"]:
        lines = [r["note"]] + [f"  {c['pk']:<14} {c['name']}  {c.get('addr', '')}" for c in r["choices"]]
        if r["more"]:
            lines.append(f"  …另有 {r['more']} 家")
        lines.append("→ 用 PK 再查一次（例如 uses 1+99655958）")
        out(args, r, lines)
        sys.exit(EXIT_CHOICES)
    out(args, r, [r["note"]])
    sys.exit(EXIT_NOTFOUND)


def info_lines(info):
    flags = [x for x, ok in (("☠毒性化學物質", info.get("toxic")), ("禁用", info.get("inhibited")),
                             ("有SDS", info.get("sds")), ("有應變卡", info.get("car"))) if ok]
    L = [f"{info['name']}（{info.get('en') or '-'}）  SN {info['sn']}",
         f"CAS {info.get('cas') or '-'}  UN {info.get('un') or '-'}  {' '.join(flags)}"]
    if info.get("aliases_zh"):
        L.append("別名：" + "、".join(info["aliases_zh"]))
    if info.get("industry"):
        L.append("用途：" + info["industry"][:200])
    if info.get("max_behavior"):
        L.append("最大運作：" + info["max_behavior"])
    return L


# ============== 子指令 ==============
def cmd_chem(args, c):
    item = resolve_chem(args, args.query)
    out(args, item, [f"SN {item['sn']}  {cm.display_name(item)}  CAS {item.get('cas') or '-'}"
                     + ("  ☠毒化物" if item.get("toxic") else "")])


def cmd_info(args, c):
    item = resolve_chem(args, args.query)
    info = c.chemical_info(item["sn"])
    out(args, info, info_lines(info))


def cmd_where(args, c):
    item = resolve_chem(args, args.query)
    city, district = scope(args)
    total, cos = c.chemical_companies(item["sn"], city, district)
    n0 = len(cos)
    cos = cc.prefer_sites(cos)
    total -= n0 - len(cos)
    am = c.amounts_for([(x["pk"], item["sn"]) for x in cos]) if args.amount else {}
    for x in cos:
        x["amount"] = am.get((x["pk"], item["sn"]))
    where = "全國" if city == "All" else city + ("" if district == "All" else district)
    L = [f"{where}運作「{cm.display_name(item)}」的廠商：{total} 家"]
    for x in cos[:args.limit]:
        L.append(f"  {x['pk']:<14} {x['name']}  {x['addr']}"
                 + (f"  負責人 {x['responsible']}" if x.get("responsible") else "")
                 + (f"  ({x['lat']:.5f},{x['lng']:.5f})" if x.get("lat") else "")
                 + (f"  運作量 {amt_text(x['amount'])}" if args.amount else ""))
    out(args, {"chemical": item, "total": total, "companies": cos[:args.limit]}, L)


def cmd_com(args, c):
    city, district = scope(args)
    pk = resolve_com(args, args.query, city, district)
    ci = c.company_info(pk)
    L = [f"{ci['name']}  PK {pk}（{ci['type_name']}）", f"地址：{ci['addr']}"]
    for k, lab in (("tel", "電話"), ("responsible", "負責人"), ("reg_no", "工廠登記"), ("ban", "統編"),
                   ("ems_no", "管制編號"), ("behavior", "運作行為"), ("status", "狀態")):
        if ci.get(k):
            L.append(f"{lab}：{ci[k]}")
    L.append(f"可產快報：{'是' if ci.get('has_report') else '否/未知'}")
    out(args, ci, L)


def cmd_near(args, c):
    note, items = c.companies_near_address(args.query)
    L = [note] + [f"  {x['pk']:<14} {x['name']}  {x['addr']}" for x in items[:args.limit]]
    out(args, {"note": note, "companies": items[:args.limit]}, L)


def cmd_uses(args, c):
    pk = resolve_com(args, args.query)
    ci = c.company_info(pk)
    total, chems = c.company_chemicals(pk)
    am = c.amounts_for([(pk, x["sn"]) for x in chems]) if args.amount else {}
    L = [f"{ci['name']}（{pk}）運作化學物質 {total} 項："]
    for x in chems[:args.limit]:
        x["amount"] = am.get((pk, x["sn"]))
        L.append(f"  SN {x['sn']:>7}  {cm.display_name(x)}  CAS {x.get('cas') or '-'}"
                 + ("  ☠毒化物" if x.get("toxic") else "") + (f"  {amt_text(x['amount'])}" if args.amount else ""))
    out(args, {"company": ci, "total": total, "chemicals": chems[:args.limit]}, L)


def cmd_amount(args, c):
    pk = resolve_com(args, args.company)
    item = resolve_chem(args, args.chem)
    a = c.latest_amount(pk, item["sn"])
    out(args, a, [f"{pk} × {cm.display_name(item)}：{amt_text(a)}"])


def cmd_sds(args, c):
    item = resolve_chem(args, args.query)
    pdf, name = c.download_pdf(item, "car" if args.car else "sds")
    path = args.out or name
    with open(path, "wb") as f:
        f.write(pdf)
    out(args, {"file": path, "bytes": len(pdf)}, [f"已存 {path}（{len(pdf) // 1024} KB）"])


def cmd_card(args, c):
    import chemicloud_card as card
    if args.kind == "chem":
        item = resolve_chem(args, args.query)
        info = c.chemical_info(item["sn"])
        city, district = scope(args)
        total, cos = c.chemical_companies(item["sn"], city, district)
        n0 = len(cos)
        cos = cc.prefer_sites(cos)
        total -= n0 - len(cos)
        am = c.amounts_for([(x["pk"], item["sn"]) for x in cos])
        where = "全國" if city == "All" else city + ("" if district == "All" else district)
        png = card.chem_card(info, cos, am, where, total)
    else:
        pk = resolve_com(args, args.query)
        ci = c.company_info(pk)
        total, chems = c.company_chemicals(pk)
        am = c.amounts_for([(pk, x["sn"]) for x in chems])
        png = card.company_card(ci, chems, am, total)
    if not png:
        sys.exit("圖卡產生失敗（字型或 Pillow 問題）")
    with open(args.out, "wb") as f:
        f.write(png)
    out(args, {"file": args.out}, [f"已存 {args.out}"])


def _report_pdf(args, c, q):
    pk = q if re.fullmatch(r"[0-3]\+\w+", q) else resolve_com(args, q)
    ci = c.company_info(pk)
    if not c.report_eligible(pk, ci["name"]):
        sys.exit(f"化學雲只允許產製本轄有運作量申報的廠商快報（{ci['name']} 不在清單內）")
    pdf, rep = c.make_brief_report(pk, ci["name"], on_progress=lambda s: print("…", s, file=sys.stderr),
                                   timeout=args.wait)
    return pdf, rep, ci


def cmd_report(args, c):
    pdf, rep, ci = _report_pdf(args, c, args.query)
    path = args.out or f"{ci['name']}_快報簡要版.pdf"
    with open(path, "wb") as f:
        f.write(pdf)
    out(args, {"file": path, "report": rep}, [f"已存 {path}（快報 SN {rep['sn']}，{len(pdf) // 1024} KB）"])


def _write(path: str, data) -> str:
    mode = "wb" if isinstance(data, (bytes, bytearray)) else "w"
    with open(path, mode, **({} if mode == "wb" else {"encoding": "utf-8"})) as f:
        f.write(data)
    return path


def _report_input(args, c) -> bytes:
    if os.path.isfile(args.query):
        with open(args.query, "rb") as f:
            return f.read()
    pdf, _, _ = _report_pdf(args, c, args.query)
    return pdf


def _write_lookup_outputs(d: str, res: dict, pdf: bytes) -> list:
    """配置圖、座標連結、SDS PDF、SDS 重點卡（不含摘要與總表）。"""
    import ghs_client
    import report_integrate as ri
    files = []
    for no in res["layout_pages"]:
        files.append(_write(os.path.join(d, f"配置圖_p{no}.jpg"), ri.render_page(pdf, no)))
    if res["coords"]:
        files.append(_write(os.path.join(d, "座標連結.txt"), ri.layout_caption(res, limit=100000) + "\n"))
    for name, data in ri.sds_files(res):
        files.append(_write(os.path.join(d, name), data))
    for cd in ri.sds_cards(res, ghs_client.get_client().icon):
        if cd["png"]:
            files.append(_write(os.path.join(d, cd["pdf_name"].replace("_SDS.pdf", "_SDS重點卡.png")), cd["png"]))
    return files


def _write_summary_outputs(d: str, res: dict, md_name: str = "summary.md") -> list:
    import chemicloud_card as card
    import ghs_client
    import report_integrate as ri
    files = [_write(os.path.join(d, md_name), ri.summary_text(res))]
    png = card.report_card(res, ghs_client.get_client().icon)
    if png:
        files.append(_write(os.path.join(d, "總表.png"), png))
    return files


def _dump_state(d: str, res: dict) -> str:
    import report_integrate as ri
    p = os.path.join(d, "result.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(ri.state_dump(res), f, ensure_ascii=False, indent=1, default=str)
    return p


def _progress(s):
    print("…", s, file=sys.stderr)


def cmd_integrate(args, c):
    import report_integrate as ri
    if ri.ai_json is None:
        print(ri.NO_AI_MSG, file=sys.stderr)
        sys.exit(EXIT_NEED_AGENT)
    pdf = _report_input(args, c)
    os.makedirs(args.out_dir, exist_ok=True)
    res = ri.integrate(pdf, on_progress=_progress, cli_first=not args.api)
    files = _write_summary_outputs(args.out_dir, res) + _write_lookup_outputs(args.out_dir, res, pdf)
    _dump_state(args.out_dir, res)
    out(args, {"files": files, "meta": res["meta"]},
        [ri.summary_text(res), "", "輸出檔案："] + [f"  {x}" for x in files])


def cmd_integrate_prepare(args, c):
    import report_integrate as ri
    pdf = _report_input(args, c)
    d = args.out_dir
    os.makedirs(os.path.join(d, "pages"), exist_ok=True)
    os.makedirs(os.path.join(d, "sds"), exist_ok=True)       # 自備 SDS 放這裡（integrate-lookup 會讀）
    _write(os.path.join(d, "report.pdf"), pdf)
    pr = ri.prepare(pdf)
    texts = []
    for p in pr["pages"]:
        _write(os.path.join(d, "pages", f"p{p['no']:02d}.png"), p["png"])
        texts.append(f"===== 第 {p['no']} 頁 文字層 =====\n{p['text'].strip() or '（本頁沒有文字層，請看圖片）'}")
    _write(os.path.join(d, "pages.txt"), "\n\n".join(texts) + "\n")
    with open(os.path.join(d, "extraction.draft.json"), "w", encoding="utf-8") as f:
        json.dump(pr["draft"], f, ensure_ascii=False, indent=1)
    _write(os.path.join(d, "EXTRACT.md"), ri.extract_instructions())
    n = len(pr["pages"])
    out(args, {"dir": d, "pages": n, "next": "extraction.json"},
        [f"快報共 {n} 頁，已輸出到 {d}/：pages/p01.png…、pages.txt、extraction.draft.json、EXTRACT.md",
         f"→ 下一步：照 {d}/EXTRACT.md 看各頁圖片，寫出 {d}/extraction.json，"
         f"再執行 integrate-lookup --out-dir {d}"])


def _need(d: str, name: str, hint: str) -> dict:
    p = os.path.join(d, name)
    if not os.path.isfile(p):
        print(f"找不到 {p}：{hint}", file=sys.stderr)
        sys.exit(EXIT_NEED_AGENT)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except ValueError as e:
        print(f"{p} 不是正確的 JSON：{e}", file=sys.stderr)
        sys.exit(EXIT_NEED_AGENT)


def cmd_integrate_lookup(args, c):
    import report_integrate as ri
    d = args.out_dir
    with open(os.path.join(d, "report.pdf"), "rb") as f:
        pdf = f.read()
    ex = _need(d, "extraction.json", "先照 EXTRACT.md 寫出 extraction.json")
    sds_dir = os.path.join(d, "sds")
    os.makedirs(sds_dir, exist_ok=True)
    res = ri.lookup_from_extraction(pdf, ex, on_progress=_progress, sds_dir=sds_dir)
    with open(os.path.join(d, "facts.json"), "w", encoding="utf-8") as f:
        json.dump(ri._payload(res["extraction"], res["ghs"], res["issues"]), f, ensure_ascii=False, indent=1)
    _write(os.path.join(d, "SUMMARIZE.md"), ri.summary_instructions())
    files = _write_lookup_outputs(d, res, pdf) + [_write(os.path.join(d, "summary_draft.md"), ri.summary_text(res))]
    _dump_state(d, res)
    n_found = sum(1 for r in res["ghs"] if r.get("found"))
    n_sds = sum(1 for r in res["ghs"] if r.get("sds_pdf"))
    n_local = sum(1 for r in res["ghs"] if r.get("sds_source") == ri.LOCAL_SDS)
    miss = ri.missing_sds(res["ghs"])
    need_p = os.path.join(d, "需要的SDS.txt")
    if miss:
        rows = ["還沒有 SDS 的物質。用瀏覽器下載 SDS PDF，存進 " + sds_dir + "/，"
                "檔名用代號（例如 A-01.pdf；同一份給多個代號可用 A-05_E-01.pdf），再跑一次 integrate-lookup。",
                "GHS 有這個物質的，網址就是 GHS 的物質頁（登入後按「下載 SDS」）；GHS 查無的，請向廠商索取。", ""]
        rows += [f"{m['code'] or '-'}\t{m['name']}\tCAS {m['cas'] or '-'}\tUN {m['un'] or '-'}\t"
                 f"{m['ghs_url'] or 'GHS 查無'}" for m in miss]
        files.append(_write(need_p, "\n".join(rows) + "\n"))
    elif os.path.exists(need_p):
        os.remove(need_p)
    L = [f"物質 {len(res['ghs'])} 項：GHS 查到 {n_found}、有 SDS {n_sds}"
         + (f"（其中自備 {n_local}）" if n_local else "")]
    L += [f"⚠️ {x}" for x in res["issues"][:12]]
    if miss:
        L.append(f"📄 還缺 SDS {len(miss)} 項：" + "、".join(f"{m['code']} {m['name']}".strip() for m in miss[:15])
                 + f"｜清單與 GHS 網址見 {need_p}；下載後放進 {sds_dir}/ 再跑一次 integrate-lookup（可略過）")
    L += ["輸出檔案："] + [f"  {x}" for x in files]
    L.append(f"→ 下一步：照 {d}/SUMMARIZE.md 讀 facts.json，寫出 {d}/summary.json，"
             f"再執行 integrate-finish --out-dir {d}")
    out(args, {"files": files, "issues": res["issues"], "missing_sds": miss, "next": "summary.json"}, L)


def cmd_integrate_finish(args, c):
    import report_integrate as ri
    d = args.out_dir
    res = _need(d, "result.json", "先執行 integrate-lookup")
    sm = _need(d, "summary.json", "先照 SUMMARIZE.md 寫出 summary.json")
    ri.apply_summary(res, sm, via=args.via or "AI 代理")
    files = _write_summary_outputs(d, res)
    _dump_state(d, res)
    out(args, {"files": files}, [ri.summary_text(res), "", "輸出檔案："] + [f"  {x}" for x in files])


def cmd_doctor(args, c):
    """不登入、不查物質：檢查套件、字型、帳密檔、兩個網站連不連得上。"""
    import importlib
    import stat
    import requests
    import chemicloud_card as card
    import chemicloud_config as cfg
    import ghs_client
    L, bad = [], 0

    def item(ok, text):
        nonlocal bad
        bad += 0 if ok else 1
        L.append(("✅ " if ok else "❌ ") + text)

    L.append(f"Python {sys.version.split()[0]}｜程式 {cfg.CODE_DIR}")
    for mod, pip in (("requests", "requests"), ("PIL", "pillow"), ("pdfplumber", "pdfplumber"),
                     ("pypdfium2", "pypdfium2"), ("pyproj", "pyproj"), ("ddddocr", "ddddocr")):
        try:
            importlib.import_module(mod)
            item(True, f"套件 {pip}")
        except Exception as e:
            item(False, f"套件 {pip} 載入失敗（pip install {pip}）：{type(e).__name__}")
    try:
        importlib.import_module("opencc")
        L.append("✅ 套件 opencc-python-reimplemented（簡轉繁）")
    except Exception:
        L.append("⚠️ 沒有 opencc-python-reimplemented：簡體字查詢比較差（可不裝）")
    fp = card.font_path()
    item(bool(fp), f"中文字型 {fp}" if fp else "找不到中文字型（設 CHEMICLOUD_FONT 或放 fonts/NotoSansTC-VF.ttf）")
    for kind in ("chemicloud", "ghs"):
        label = cfg.CRED_LABEL[kind]
        try:
            _, src = cfg.load_cred(kind)
            item(True, f"{label}帳密 已填（來源：{src}）")
        except cfg.CredError as e:
            item(False, f"{e}")
            src = ""
        p = cfg.find_file(cfg.CRED_FILES[kind])
        if os.name == "posix" and os.path.isfile(p):
            mode = stat.S_IMODE(os.stat(p).st_mode)
            if mode & 0o077:
                L.append(f"⚠️ {p} 權限是 {oct(mode)}，請 chmod 600")
    L.append(f"設定：預設縣市 {cc.DEFAULT_CITY}｜GHS 快取 {ghs_client.CACHE_DIR}")
    ua = {"User-Agent": cc.UA}
    for label, url in (("化學雲", cc.BASE + "index.html"), ("職安署 GHS", ghs_client.SEARCH)):
        try:
            r = requests.get(url, headers=ua, timeout=20)
            item(r.status_code == 200, f"{label} 連線 HTTP {r.status_code}")
        except requests.exceptions.ConnectionError as e:
            msg = str(e)
            if "RemoteDisconnected" in msg or "Connection aborted" in msg or "reset" in msg.lower():
                item(False, f"{label} 連上後被斷線：這個 IP 可能被網站暫時封鎖（GHS 約 2～4 小時解除），"
                            f"請換手機網路或稍後再試，不要連續重試")
            else:
                item(False, f"{label} 連不上（{type(e).__name__}）：可能這個網路（例如境外雲端主機）被擋，"
                            f"請改用台灣的網路（手機網路）再試")
        except requests.exceptions.Timeout:
            item(False, f"{label} 逾時：可能這個網路（例如境外雲端主機）被擋，請改用台灣的網路（手機網路）再試")
        except Exception as e:
            item(False, f"{label} 連線失敗：{type(e).__name__}")
    down = ghs_client.get_client().down_left()
    if down:
        L.append(f"⚠️ GHS 暫停中（剛被拒絕連線），約 {down} 秒後才會再查")
    cd = cc.get_client().cooldown_left()
    if cd:
        L.append(f"⚠️ 化學雲登入冷卻中，約 {cd // 60 + 1} 分鐘（不要重試）")
    L.append("全部正常" if not bad else f"有 {bad} 項要處理")
    out(args, {"ok": not bad, "lines": L}, L)
    if bad:
        sys.exit(1)


# ---------- setup：建帳密／設定檔 ----------
_SETUP_ALIASES = {
    ("chemicloud", "account"): ("化學雲帳號", "化學雲帳戶", "chemicloud_account", "cc_account"),
    ("chemicloud", "password"): ("化學雲密碼", "chemicloud_password", "cc_password"),
    ("chemicloud", "id_no"): ("化學雲身分證字號", "化學雲身分證", "身分證字號", "身分證", "身份證字號", "身份證",
                              "chemicloud_id_no", "cc_id_no", "id_no"),
    ("ghs", "account"): ("ghs帳號", "ghs帳戶", "職安署帳號", "ghs_account"),
    ("ghs", "password"): ("ghs密碼", "職安署密碼", "ghs_password"),
    ("config", "default_city"): ("預設縣市", "縣市", "default_city"),
}


def _nkey(k):
    import unicodedata
    k = unicodedata.normalize("NFKC", k).strip().lower()
    return re.sub(r"[\s_\-]", "", k)


_SETUP_KEYMAP = {_nkey(a): ck for ck, al in _SETUP_ALIASES.items() for a in al}
_SETUP_KEYMAP.update({_nkey(env): (k, f) for k, d in cfg.CRED_ENV.items() for f, env in d.items()})


def _read_stdin_ready(timeout=1.5):
    """有資料（heredoc／管線）才讀；終端機或沒有輸入時回空字串，不會卡住。"""
    if sys.stdin is None or sys.stdin.closed:
        return ""
    try:
        if sys.stdin.isatty():
            return ""
    except Exception:
        return ""
    if os.name == "posix":
        import select
        try:
            r, _, _ = select.select([sys.stdin], [], [], timeout)
        except Exception:
            r = [sys.stdin]
        if not r:
            return ""
    return sys.stdin.read()


def _parse_setup(text):
    vals, unknown = {}, []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([^=＝:：]+)[=＝:：](.*)$", line)
        if not m:
            unknown.append("（看不懂的一行）")
            continue
        ck = _SETUP_KEYMAP.get(_nkey(m.group(1)))
        if not ck:
            unknown.append(m.group(1).strip()[:20])
            continue
        v = m.group(2).strip()
        if v:
            vals[ck] = v
    return vals, unknown


def _mask(v):
    v = v or ""
    if len(v) <= 3:
        return v[:1] + "**"
    return v[:2] + "***" + v[-1:]


def cmd_setup(args, c):
    """把帳密寫成 600 的設定檔（之後不用再給）。值從標準輸入（key=value）或環境變數來；回覆不顯示帳密。"""
    import chemicloud_config as cfg
    vals = {}
    for kind, d in cfg.CRED_ENV.items():          # 環境變數（密鑰設定）
        for f, env in d.items():
            if os.environ.get(env, "").strip():
                vals[(kind, f)] = os.environ[env].strip()
    got, unknown = _parse_setup(_read_stdin_ready())
    vals.update(got)                               # 標準輸入優先
    target = cfg.config_dirs()[0]
    L, bad = [], 0
    if unknown:
        L.append(f"⚠️ 不認得的欄位（沒用到）：{'、'.join(unknown)}")
    for kind in ("chemicloud", "ghs"):
        label = cfg.CRED_LABEL[kind]
        new = {f: v for (k, f), v in vals.items() if k == kind}
        path = os.path.join(target, cfg.CRED_FILES[kind])
        if new:
            base_p = path if os.path.isfile(path) else cfg.find_file(cfg.CRED_FILES[kind])
            base = {}
            if os.path.isfile(base_p):
                try:
                    with open(base_p, encoding="utf-8") as f:
                        base = json.load(f) or {}
                except Exception:
                    base = {}
            data = {f: str(base.get(f) or "") for f in cfg.CRED_KEYS[kind]}
            data.update(new)
            split = False
            if kind == "chemicloud" and "id_no" not in new:
                for f in ("account", "password"):
                    if f in new:
                        rest, idn = cfg.split_id(data[f])
                        if idn:
                            data[f], data["id_no"], split = rest, idn, True
                            break
            if kind == "chemicloud" and data.get("id_no"):
                data["id_no"] = data["id_no"].strip().upper()
            cfg.write_private_json(path, data)
            miss = [cfg.KEY_LABEL[f] for f in cfg.CRED_KEYS[kind] if not data[f].strip()]
            parts = [f"帳號 {_mask(data['account'])}" if data["account"] else "帳號 （空）",
                     f"密碼 已填（{len(data['password'])} 字）" if data["password"] else "密碼 （空）"]
            if kind == "chemicloud":
                parts.append(("身分證字號 已填" + ("（從帳號欄拆出）" if split else ""))
                             if data["id_no"] else "身分證字號 （空）")
            bad += 1 if miss else 0
            L.append(("❌ " if miss else "✅ ") + f"{label}帳密 → {path}（權限 600）：" + "、".join(parts)
                     + (f"｜還缺 {'、'.join(miss)}" if miss else ""))
            if kind == "chemicloud" and data["id_no"] and not cfg.id_checksum_ok(data["id_no"]):
                L.append("⚠️ 身分證字號檢查碼不對，可能打錯了，請使用者在密鑰設定再確認（照樣存了）")
        else:
            try:
                _, src = cfg.load_cred(kind)
                L.append(f"✅ {label}帳密 沿用現有的（來源：{src}）")
            except cfg.CredError:
                bad += 1
                hint = "帳號欄填「帳號 空格 身分證字號」、密碼欄填密碼" if kind == "chemicloud" else "帳號、密碼"
                L.append(f"❌ {label}帳密 還沒給：請使用者在密鑰設定新增 {label}（{hint}）")
    # config.json：沒有就建一份；有給縣市就更新
    cpath = os.path.join(target, "config.json")
    found = cfg.find_file("config.json")
    city = vals.get(("config", "default_city"))
    if city or not os.path.isfile(found):
        conf = {}
        if os.path.isfile(found):
            try:
                with open(found, encoding="utf-8") as f:
                    conf = json.load(f) or {}
            except Exception:
                conf = {}
        else:
            conf = {"default_city": cfg.DEFAULTS["default_city"], "report_tag": args.tag,
                    "report_prefix": args.tag}
        if city:
            conf["default_city"] = city
        cfg.write_private_json(cpath, conf)
        L.append(f"✅ 設定 → {cpath}：預設縣市 {conf.get('default_city')}、快報標記 {conf.get('report_tag')}")
    else:
        L.append(f"✅ 設定 沿用 {found}")
    L.append("下一步：doctor" if not bad else f"有 {bad} 項帳密還沒好；補齊後再跑一次 setup")
    out(args, {"ok": not bad, "lines": L}, L)
    if bad:
        sys.exit(1)


def cmd_ghs(args, c):
    import ghs_client
    g = ghs_client.get_client()
    q = cm.normalize(args.query)
    if ghs_client.cas_ok(q):
        r = g.resolve(cas_text=q)
    elif re.fullmatch(r"(?i)(UN)?\s*\d{4}", q):
        r = g.resolve(un=re.sub(r"\D", "", q))
    else:
        r = g.resolve(name=q)
    if not r["found"]:
        L = ["GHS 查無：" + q] + [f"  候選：{x.get('name')} CAS {x.get('cas')} UN {x.get('un')}"
                                  for x in r["candidates"]] + r["notes"]
        out(args, r, L)
        sys.exit(EXIT_NOTFOUND)
    info = r["info"]
    L = [f"{info.get('name')}（{info.get('en', '')}）", f"CAS {info.get('cas')}  UN {info.get('un') or '-'}  "
         f"ERG 指南 {info.get('guide') or '-'}  EAC {info.get('eac') or '-'}  比對：{r['matched_by']}"] + r["notes"]
    if args.sds:
        pdf, _ = g.sds(info)
        with open(args.sds, "wb") as f:
            f.write(pdf)
        L.append(f"SDS 已存 {args.sds}")
    out(args, r, L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--no-ai", action="store_true", help="查不到時不用 AI 推測名稱")
    ap.add_argument("-v", "--verbose", action="store_true")
    sp = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, *pos, **extra):
        p = sp.add_parser(name)
        for a in pos:
            p.add_argument(a)
        p.add_argument("--city")
        p.add_argument("--district")
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        p.add_argument("--limit", type=int, default=argparse.SUPPRESS)
        p.add_argument("--no-ai", action="store_true", default=argparse.SUPPRESS)
        for k, kw in extra.items():
            p.add_argument("--" + k.replace("_", "-"), **kw)
        p.set_defaults(fn=fn)
        return p

    add("chem", cmd_chem, "query")
    add("info", cmd_info, "query")
    add("where", cmd_where, "query", amount={"action": "store_true"})
    add("com", cmd_com, "query")
    add("near", cmd_near, "query")
    add("uses", cmd_uses, "query", amount={"action": "store_true"})
    add("amount", cmd_amount, "company", "chem")
    add("sds", cmd_sds, "query", car={"action": "store_true"}, out={})
    add("card", cmd_card, "kind", "query", out={"required": True})
    add("report", cmd_report, "query", out={}, wait={"type": int, "default": 600})
    add("integrate", cmd_integrate, "query", out_dir={"required": True}, wait={"type": int, "default": 600},
        api={"action": "store_true", "help": "AI 直接用 API（不先試 claude -p）"})
    add("integrate-prepare", cmd_integrate_prepare, "query", out_dir={"required": True},
        wait={"type": int, "default": 600})
    add("integrate-lookup", cmd_integrate_lookup, out_dir={"required": True})
    add("integrate-finish", cmd_integrate_finish, out_dir={"required": True},
        via={"help": "摘要頁尾「整理：」顯示的名稱（預設 AI 代理）"})
    add("ghs", cmd_ghs, "query", sds={})
    add("doctor", cmd_doctor)
    add("setup", cmd_setup, tag={"default": "Muse", "help": "沒有 config.json 時，快報在化學雲網站上的分類／名稱前綴"})
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(name)s %(levelname)s %(message)s")
    if getattr(args, "kind", None) and args.kind not in ("chem", "com"):
        ap.error("card 的種類只能是 chem 或 com")
    try:
        args.fn(args, cc.get_client())
    except cc.LoginCooldown as e:
        sys.exit(f"化學雲登入冷卻中：{e}（不要重試）")
    except cc.PasswordExpired as e:
        sys.exit(f"化學雲密碼需要更新：{e}")
    except cc.LoginError as e:
        sys.exit(f"化學雲登入失敗：{e}（不要重試）")
    except cc.ChemiCloudError as e:
        sys.exit(f"化學雲錯誤：{e}")


if __name__ == "__main__":
    main()
