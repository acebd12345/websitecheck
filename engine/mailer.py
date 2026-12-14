# -*- coding: utf-8 -*-
"""深掃寄信模組：讀 full_overnight 報告目錄，按局處彙整異常，寄信通知。

設計要點：
  - 只寄「經 AI 複查後仍成立」的搶註(A/B) + 明確失效類(DEAD/BROKEN/REDIRECTED/WARN)
  - SUSPICIOUS 且 AI 判 C(誤報) → 不列入信
  - SUSPICIOUS 且 AI 判 ?(待人工) → 列在信末「待人工確認」區，不當警報
  - 一個局處若複查後 0 條真問題 → 不寄
  - 附件：異常明細 CSV ＋ 信件彙整 HTML 轉 PDF（playwright，未裝則只附 CSV）
  - 收件人：各局處在府內網站表「局處Email」欄的真值（per-局處）
    此欄可含多個承辦信箱（逗號/分號分隔）→ 全部都寄
  - --mail-to 為可選 override（給了才蓋全部收件人，測試用）
  - 查無 Email → fallback config mail_override_to → 兩者皆無跳過並警告

用法：
  # 搭配 full_overnight（階段4後自動呼叫，需 --mail）
  python -m engine.full_overnight --mail

  # 獨立對既有報告補寄
  python -m engine.mailer <報告目錄>
  python -m engine.mailer <報告目錄> --mail-to someone@example.com   # override 測試
  python -m engine.mailer <報告目錄> --dry-run   # 不寄，只印彙整結果
"""
import argparse, configparser, csv, datetime, html, json, os, re, sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
import config

CSV_LIST = os.path.join(config.PRIVATE_DIR, "TCGweb_466站對照清單_v2.csv")

FALLBACK_MAIL_TO = config.get("mail_override_to", "")

RISK_LABEL = {
    "SUSPICIOUS": "可疑內容(賭博/色情/停放頁)",
    "DEAD": "DNS失敗或連不上",
    "BROKEN": "HTTP錯誤(404/403等)",
    "REDIRECTED": "重導向到其他網域",
    "WARN": "SSL憑證錯誤",
}
RISK_COLOR = {
    "SUSPICIOUS": "#c00000", "DEAD": "#e36c0a",
    "BROKEN": "#bf9000", "REDIRECTED": "#7030a0", "WARN": "#808080",
}
RISK_ORDER = {"SUSPICIOUS": 0, "DEAD": 1, "BROKEN": 2, "REDIRECTED": 3, "WARN": 4}


# ── 讀取報告 ──

def load_org_email_map():
    """從 466 站 CSV 建 局處 → 局處Email 對照。"""
    m = {}
    if not os.path.exists(CSV_LIST):
        return m
    for row in csv.DictReader(open(CSV_LIST, encoding="utf-8-sig")):
        org = (row.get("主管機關") or row.get("局處") or "").strip()
        email = row.get("局處Email", "").strip()
        if org and email and "@" in email:
            m[org] = email
    return m


def load_report(outdir):
    """讀報告目錄，回傳 (all_problems, verified_map, progress)。
    verified_map: url → {ai_verdict, ...}  只有 SUSPICIOUS 才有。
    """
    combined = os.path.join(outdir, "all_problems.csv")
    sv_csv = os.path.join(outdir, "suspicious_verified.csv")
    progress_f = os.path.join(outdir, "progress.json")

    if not os.path.exists(combined):
        sys.exit(f"找不到 {combined}")

    allp = list(csv.DictReader(open(combined, encoding="utf-8-sig")))
    verified = {}
    if os.path.exists(sv_csv):
        for r in csv.DictReader(open(sv_csv, encoding="utf-8-sig")):
            verified[r.get("url", "")] = r
    progress = []
    if os.path.exists(progress_f):
        progress = json.load(open(progress_f, encoding="utf-8"))

    return allp, verified, progress


def group_by_org(allp, verified, progress):
    """按局處分組，過濾掉 AI 判 C 的 SUSPICIOUS，回傳 {局處: [problems]}。
    每條 problem 增加 _verdict / _pending_human 欄位供信件使用。
    """
    # 從 progress 建 url→org 備查（all_problems 裡有 org 欄）
    groups = {}
    for p in allp:
        org = p.get("org", "").strip() or "未知局處"
        risk = p.get("risk", "")
        url = p.get("url", "")

        if risk == "SUSPICIOUS":
            v = verified.get(url, {})
            verdict = v.get("ai_verdict", "?")
            if verdict == "C":
                continue  # 誤報，不列
            p = dict(p)  # 不改原物件
            p["_verdict"] = verdict
            p["_pending_human"] = (verdict == "?")
            p["_ai_reason"] = v.get("ai_reason", "")
        else:
            p = dict(p)
            p["_verdict"] = ""
            p["_pending_human"] = False
            p["_ai_reason"] = ""

        groups.setdefault(org, []).append(p)

    return groups


def load_org_bcc_map():
    """從 Sheet「局處聯絡人員表」的「密件副本人員」欄建 局處 → 密件副本(依表頭找欄,不靠欄位順序)。讀不到回 {}。"""
    try:
        import gspread
        gc = gspread.service_account(filename=config.GA_KEY_FILE)
        rows = gc.open_by_key(config.MASTER_SHEET_ID).worksheet("局處聯絡人員表").get_all_values()
        i = rows[0].index("密件副本人員")
        return {r[0].strip(): r[i].strip() for r in rows[1:] if len(r) > i and r[0].strip() and r[i].strip()}
    except Exception as e:
        print(f"  ⚠ 讀密件副本人員失敗({type(e).__name__}),本次不加密件副本")
        return {}


def load_org_pin_map():
    """從 Sheet「局處PIN」分頁建 局處 → PIN(放進信件按鈕網址)。讀不到回 {}(按鈕不帶 PIN,仍可手動登入)。"""
    try:
        import gspread
        gc = gspread.service_account(filename=config.GA_KEY_FILE)
        rows = gc.open_by_key(config.MASTER_SHEET_ID).worksheet("局處PIN").get_all_values()[1:]
        return {r[0].strip(): r[1].strip() for r in rows if len(r) > 1 and r[0].strip() and r[1].strip()}
    except Exception as e:
        print(f"  ⚠ 讀局處PIN失敗({type(e).__name__}),信件按鈕不帶 PIN")
        return {}


# ── 信件建構 ──

FEEDBACK_URL = config.get("feedback_url", "") or "(待建)"   # GAS 回饋頁 /exec，存 config(不進公開 repo)


def classify_cause(p):
    """回傳 (bucket, 狀態, 建議, 風險)。bucket ∈ act(建議優先處理)/update(建議更新)/check(請人工確認)。
    保留「系統偵測、人工確認」界線:可疑不直接斷定為惡意,不確定者請人工確認,不臆測誤報。"""
    risk = p.get("risk", ""); note = p.get("note", "")
    if risk == "SUSPICIOUS":
        # C(誤報)已於 group_by_org 濾除;剩者一律列為需優先處理,但措辭保留人工確認空間
        return ("act",
                "系統偵測到可疑內容特徵,需進一步人工確認",
                "請儘速檢視目前連結內容及網域狀態;如已非原預期網站或內容異常,請移除該連結",
                "該連結仍存在於市府頁面,若已遭導向不當內容,民眾可能因信任市府而誤點")
    if risk == "REDIRECTED":
        return ("update", "連結已跳轉至其他網址", "請將連結更新為跳轉後的正確網址", "")
    if risk == "DEAD":
        if "釋出" in note or "留意被搶註" in note:
            return ("act",
                    "外部網域已失效,原網域可能已釋出或遭重新註冊",
                    "請移除該連結",
                    "後續若由第三方取得該網域,原市府頁面連結可能直接導向與原用途無關、廣告、詐騙或不當內容")
        if "政府專屬" in note or "無搶註" in note:
            return ("check", "目標政府網站服務下線", "請確認是否仍需保留此連結", "")
        return ("check", "系統連線逾時,未取得回應",
                "請由一般瀏覽器實際確認連結是否仍可正常使用;正常無需處理,失效請移除或更新", "")
    if risk == "BROKEN":
        if "403" in note or "429" in note:
            return ("check", "對方網站回應 " + (note or "HTTP 403/429") + "(拒絕存取)",
                    "請由一般瀏覽器實際確認連結是否仍可正常使用;正常無需處理,失效請移除或更新", "")
        if "404" in note:
            return ("act", "目標頁面回應 HTTP 404(找不到頁面)", "請確認並移除或更正該連結", "")
        return ("check", "HTTP 狀態異常(" + (note or "") + ")",
                "請由一般瀏覽器實際確認連結是否仍可正常使用", "")
    if risk == "WARN":
        return ("check", "目標網站 SSL 憑證異常", "請由一般瀏覽器實際確認連結是否仍可正常使用", "")
    return ("check", note or "系統偵測項目", "請由一般瀏覽器實際確認連結是否仍可正常使用", "")


def _triage(problems):
    """回傳 (act, update, check) 三桶,每條附 _cause / _advice / _risk。"""
    act, update, check = [], [], []
    for p in problems:
        b, state, advice, risk = classify_cause(p)
        q = dict(p); q["_cause"] = state; q["_advice"] = advice; q["_risk"] = risk
        (act if b == "act" else update if b == "update" else check).append(q)
    for lst in (act, update, check):
        lst.sort(key=lambda r: (r.get("site_name", ""), r.get("url", "")))
    return act, update, check


def build_mail_html(org, problems, stamp, pin=None):
    """局處層級彙整信:外連治理／資安風險框架;需優先處理先行、人工確認分列、每條附狀態/風險/建議。"""
    today = stamp or datetime.date.today().strftime("%Y-%m-%d")
    act, update, check = _triage(problems)
    cn = "一二三四五六七八九"
    sec = [0]

    def h(title):
        sec[0] += 1
        return f"<p style='margin:16px 0 4px'><b>{cn[sec[0]-1]}、{title}</b></p>"

    def page_urls(p):
        """從 all_locations 取出「該問題連結出現的頁面」網址(去重)。"""
        out, seen = [], set()
        for ln in (p.get("all_locations", "") or "").splitlines():
            parts = ln.split(" | ")
            u = parts[1].strip() if len(parts) >= 2 else ""
            if u.startswith("http") and u not in seen:
                seen.add(u); out.append(u)
        if not out:
            fo = (p.get("found_on", "") or "").strip()
            if fo.startswith("http"):
                out = [fo]
        return out

    def _short_url(u, limit=240):
        s = str(u or "")
        return (s[:limit] + f"…（共 {len(s)} 字，完整見 CSV）") if len(s) > limit else s

    def item(p, idx=None):
        head = f"{idx}. " if idx else ""
        risk_line = (f"<div style='color:#a32d2d'>風險:{html.escape(p['_risk'])}</div>"
                     if p.get("_risk") else "")
        urls = page_urls(p)
        shown = urls[:8]
        links = "".join(
            (f"<div style='font-size:9pt'>· <a href='{html.escape(u)}'>{html.escape(_short_url(u))}</a></div>"
             if len(u) <= 500
             else f"<div style='font-size:9pt'>· {html.escape(_short_url(u))}</div>")
            for u in shown)
        more = (f"<div style='font-size:9pt;color:#888'>…等共 {len(urls)} 個頁面</div>"
                if len(urls) > 8 else "")
        return (f"<li style='margin-bottom:12px;list-style:none'>{head}"
                f"<span style='word-break:break-all'>{html.escape(_short_url(p['url']))}</span>"
                f"<div>狀態:{html.escape(p['_cause'])}</div>{risk_line}"
                f"<div style='color:#0f6e56'>建議:{html.escape(p['_advice'])}</div>"
                f"<div style='font-size:9pt;color:#888'>來源網站:{html.escape(p.get('site_name',''))}"
                f";出現頁面(共 {len(urls)},點擊可開啟):</div>{links}{more}</li>")

    # 按鈕網址帶該局處 PIN(#pin=,# 後不送伺服器)→ 回饋頁自動登入,承辦不用知道/保管 PIN(取代 PIN 專信)
    fb = html.escape(FEEDBACK_URL + (f"#pin={pin}" if pin else ""))
    fb_btn = (f"<a href='{fb}' style='display:inline-block;background:#1f6feb;color:#ffffff;"
              f"text-decoration:none;font-weight:bold;border-radius:5px;padding:3px 12px;margin:0 4px'>"
              f"前往回饋頁 →</a>" if FEEDBACK_URL.startswith("http") else f"(回饋頁:{fb})")

    P = []
    P.append("<p>您好:</p>")
    # 沒耐心的讀者只看第一屏:要不要做、要不要回,開頭就講完(信內 #錨點 在 Outlook 網頁版不可靠,按鈕直接放這)
    P.append("<div style='font-size:11pt;border:2px solid #2e7d32;background:#e8f5e9;border-radius:6px;"
             "padding:8px 12px;margin:8px 0'>"
             "📌 <b>處理完即可,不用回信、不用來電。</b>系統下次掃描(約一個月內)會自動確認。<br>"
             f"只有「您確認系統判斷錯誤」或「承辦人員異動」時,才需要填回饋頁:{fb_btn}"
             "<span style='font-size:9.5pt;color:#555'>(點按鈕即自動登入)</span></div>")
    P.append(f"<p>依數位發展部 115 年 6 月 8 日「委外案或活動結束後未移除網址」清查事項,本次針對 "
             f"<b>{html.escape(org)}</b> 所管網站進行自動化深度掃描,發現部分外部連結已失效或出現異常情形。</p>")
    P.append("<p>外部網站一旦停止營運或原網域遭釋出,後續可能由第三方重新註冊,並導向與原用途無關、廣告、"
             "詐騙或其他不當內容。由於該連結仍存在於市府網站頁面,民眾可能基於對市府網站的信任進一步點擊,"
             "因此建議儘速確認及處理,以降低網站內容與資安風險。</p>")
    P.append(f"<p style='color:#555'>掃描日期:{today}</p>")
    P.append("<p style='font-size:10pt;color:#a32d2d;border:1px solid #a32d2d;border-radius:6px;"
             "padding:8px 10px;background:#fcecec'>※ 本通知為臺北市政府網站對外連結稽核作業;"
             "本信回饋頁為本府自建之 Google Apps Script 服務,可安心使用。</p>")

    # 一、掃描摘要
    P.append(h("掃描摘要"))
    P.append("<ul style='font-size:10pt'>")
    P.append(f"<li><b style='color:#c00000'>建議優先處理:{len(act)} 筆</b></li>")
    if update:
        P.append(f"<li>建議更新連結(已跳轉):{len(update)} 筆</li>")
    P.append(f"<li>請人工確認:{len(check)} 筆</li></ul>")

    # 二、建議優先處理
    if act:
        P.append(h("建議優先處理"))
        P.append("<ul style='font-size:10pt;padding-left:0'>"
                 + "".join(item(p, i) for i, p in enumerate(act, 1)) + "</ul>")

    # 建議更新(跳轉)
    if update:
        P.append(h("建議更新連結(已跳轉)"))
        P.append("<ul style='font-size:10pt;padding-left:0'>")
        for p in update:
            fin = p.get("final_url", "") or ""
            P.append(f"<li style='margin-bottom:8px;list-style:none'>"
                     f"<span style='word-break:break-all'>{html.escape(_short_url(p['url']))}</span><br>"
                     f"→ 建議更新為:<b style='word-break:break-all'>{html.escape(_short_url(fin))}</b>"
                     f"<div style='font-size:9pt;color:#888'>來源網站:{html.escape(p.get('site_name',''))}</div></li>")
        P.append("</ul>")

    # 請協助人工確認
    if check:
        P.append(h("請協助人工確認"))
        P.append("<p style='font-size:9.5pt;color:#555'>下列連結由系統自動偵測到異常回應,但 HTTP 狀態異常"
                 "亦可能源於對方網站的存取限制、防爬蟲機制或暫時性連線問題,目前無法僅依自動掃描結果判定為"
                 "失效連結,請協助人工確認:<b>如網站正常,不用處理也不用回覆</b>;如已失效、改址或內容已非原用途,請移除或更新連結。</p>")
        P.append("<ul style='font-size:9.5pt;padding-left:0'>"
                 + "".join(item(p) for p in check[:30]) + "</ul>")
        if len(check) > 30:
            P.append(f"<p style='font-size:9pt;color:#888'>…另有 {len(check)-30} 筆,詳見附件明細。</p>")

    # 處理及回覆方式
    P.append(h("處理及回覆方式"))
    P.append("<ul style='font-size:10.5pt;list-style:none;padding-left:0;margin:4px 0'>"
             "<li style='margin-bottom:6px'>✅ <b>已移除或修正連結</b> → 不用回覆,下次掃描自動確認。</li>"
             "<li style='margin-bottom:6px'>✅ <b>「請協助人工確認」的連結開啟正常</b> → 不用處理,也不用回覆。</li></ul>")
    P.append("<div style='font-size:10.5pt;border:2px solid #1f6feb;background:#e8f0fe;border-radius:6px;"
             "padding:8px 12px'>📝 <b>只有兩種情況要填回饋頁:(1) 您確認某條連結應該保留(系統判斷錯誤)、(2) 承辦人員異動(更新聯絡人)。</b>"
             f"<div style='margin:8px 0 4px'>{fb_btn}</div>"
             "<div style='font-size:9.5pt;color:#555'>按鈕已帶入貴處專屬登入碼,點擊即自動登入;"
             "請勿轉寄本信予非相關人員。</div></div>")
    P.append("<p style='font-size:9pt;color:#808080'>本次掃描係透過自動化方式協助各機關提前發現既有網站中的"
             "外部連結風險,後續亦將持續定期檢測;完整明細見附件。感謝配合。</p>")
    return f"<div style='font-family:微軟正黑體,Segoe UI;font-size:11pt;line-height:1.6'>{''.join(P)}</div>"


def make_subject(org, problems, stamp):
    """產主旨:以「建議優先處理幾筆」為主軸。"""
    today = stamp or datetime.date.today().strftime("%Y-%m-%d")
    act, _u, _c = _triage(problems)
    if act:
        return f"【網站外連稽核】{org} 建議優先處理 {len(act)} 筆 - {today}"
    return f"【網站外連稽核】{org} 本次無需優先處理 - {today}"


def write_org_csv(problems, out_path):
    """為單一局處寫異常 CSV 附件。"""
    cols = ["risk", "url", "host", "note", "site_name", "found_on", "all_locations"]
    try:
        f = open(out_path, "w", newline="", encoding="utf-8-sig")
    except PermissionError:
        out_path = out_path.replace(".csv", "_new.csv")
        f = open(out_path, "w", newline="", encoding="utf-8-sig")
    with f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for p in problems:
            if not p.get("_pending_human"):
                w.writerow(p)
    return out_path


# ── 寄信 ──

def _load_mail_config():
    """從共用 config.json 取 mail/gmail/relay 設定。"""
    c = config._cfg
    cfg = configparser.ConfigParser()
    cfg["mail"] = {k: str(v) for k, v in c.get("mail", {}).items()}
    cfg["gmail"] = {k: str(v) for k, v in c.get("gmail", {}).items()}
    cfg["relay"] = {k: str(v) for k, v in c.get("relay", {}).items()}
    return cfg


def parse_recipients(to):
    """把可能含逗號/分號的收件字串拆成乾淨、去重的 email list（保序）。"""
    parts = to if isinstance(to, (list, tuple)) else re.split(r"[,;]", to or "")
    seen, out = set(), []
    for p in parts:
        e = (p or "").strip()
        if e and "@" in e and e.lower() not in seen:
            seen.add(e.lower())
            out.append(e)
    return out


def _attach_list(attachments):
    """把附件參數（單一路徑或路徑 list）正規化成「存在的檔案」list。"""
    if not attachments:
        return []
    if isinstance(attachments, (str, bytes)):
        attachments = [attachments]
    return [a for a in attachments if a and os.path.exists(a)]


def html_to_pdf(html, pdf_path):
    """用 playwright(chromium) 把 HTML 內文轉 PDF。
    未裝 playwright 或轉檔失敗 → 回 None（只警告、不阻斷寄信）。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  ⚠ 未裝 playwright,略過 PDF 附件（CSV 仍會附）")
        return None
    try:
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.set_content(html, wait_until="networkidle")
            pg.pdf(path=pdf_path, format="A4", print_background=True,
                   margin={"top": "12mm", "bottom": "12mm", "left": "10mm", "right": "10mm"})
            b.close()
        return pdf_path
    except Exception as e:
        print(f"  ⚠ PDF 轉檔失敗({type(e).__name__}),略過 PDF 附件（CSV 仍會附）")
        return None


def send_outlook(to, subject, html_body, attachments=None, cc=None, bcc=None):
    import win32com.client
    addrs = parse_recipients(to)
    if not addrs:
        raise ValueError(f"無有效收件人: {to!r}")
    to = "; ".join(addrs)  # Outlook 收件人以分號分隔
    outlook = win32com.client.Dispatch("Outlook.Application")
    mail = outlook.CreateItem(0)
    mail.To = to
    if parse_recipients(cc):
        mail.CC = "; ".join(parse_recipients(cc))
    if parse_recipients(bcc):
        mail.BCC = "; ".join(parse_recipients(bcc))
    mail.Subject = subject
    mail.HTMLBody = html_body
    for att in _attach_list(attachments):
        mail.Attachments.Add(os.path.abspath(att))
    try:
        mail.Send()
        print(f"  已寄出(outlook): {to}")
    except Exception:
        # Outlook 安全性阻擋 Send(),改開草稿讓使用者手動寄
        mail.Display()
        print(f"  已開草稿(outlook 安全性阻擋自動寄出): {to}")


def send_gmail(cfg, to, subject, html_body, attachments=None, cc=None, bcc=None):
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.application import MIMEApplication

    user = cfg.get("gmail", "user")
    pwd = cfg.get("gmail", "app_password")
    addrs = parse_recipients(to)
    if not addrs:
        raise ValueError(f"無有效收件人: {to!r}")
    msg = MIMEMultipart()
    msg["From"] = user
    msg["To"] = ", ".join(addrs)  # 郵件標頭以逗號分隔
    cc_l, bcc_l = parse_recipients(cc), parse_recipients(bcc)
    if cc_l:
        msg["Cc"] = ", ".join(cc_l)
    msg["Subject"] = subject
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    for att in _attach_list(attachments):
        name = os.path.basename(att)
        subtype = "pdf" if name.lower().endswith(".pdf") else "octet-stream"
        with open(att, "rb") as f:
            part = MIMEApplication(f.read(), _subtype=subtype, Name=name)
        part["Content-Disposition"] = f'attachment; filename="{name}"'
        msg.attach(part)
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls()
        s.login(user, pwd)
        s.send_message(msg, to_addrs=addrs + cc_l + bcc_l)  # 密件副本只進信封、不進標頭
    print(f"  已寄出(gmail): {', '.join(addrs)}")


def send_relay(cfg, to, subject, html_body, attachments=None, cc=None, bcc=None):
    """經府內寄信中繼(deploy/mailrelay/relay.py)寄出:HTTPS POST /send,由中繼以 SMTP 交府內 Mail Relay。
    寄件人由中繼端固定,這裡不能指定。"""
    import base64
    import requests

    url = cfg.get("relay", "url", fallback="").strip().rstrip("/")
    token = cfg.get("relay", "token", fallback="").strip()
    if not url or not token:
        raise ValueError("method=relay 需在 config 的 relay 區段填 url 與 token")
    # ca_file:中繼用自簽/府內 CA 憑證時指定該 CA 檔;留空 = 系統信任的 CA
    ca_file = cfg.get("relay", "ca_file", fallback="").strip()
    verify = config._abspath(ca_file) if ca_file else True
    addrs = parse_recipients(to)
    if not addrs:
        raise ValueError(f"無有效收件人: {to!r}")
    atts = []
    for att in _attach_list(attachments):
        with open(att, "rb") as f:
            atts.append({"name": os.path.basename(att),
                         "data": base64.b64encode(f.read()).decode("ascii")})
    cc_addrs = parse_recipients(cc)
    bcc_addrs = parse_recipients(bcc)
    for _ in range(6):
        payload = {"to": addrs, "subject": subject, "html": html_body, "attachments": atts}
        if cc_addrs:
            payload["cc"] = cc_addrs     # 中繼 2026-10-13 起支援 cc/bcc
        if bcc_addrs:
            payload["bcc"] = bcc_addrs
        r = requests.post(f"{url}/send", json=payload,
                          headers={"Authorization": f"Bearer {token}"},
                          timeout=120, verify=verify)
        try:
            res = r.json()
        except ValueError:
            res = {"error": r.text[:200]}
        if r.status_code == 200 and res.get("ok"):
            break
        err_msg = str(res.get("error") or "")
        # 若同局處混有單一未放行外部信箱(如 gmail.com)，剔除該網域後讓其餘公務信箱續寄
        m = re.search(r"收件網域不在允許清單:\s*([^\s,;]+)", err_msg) if r.status_code == 400 else None
        if m:
            bad_dom = m.group(1).strip().lower()
            dropped = [a for a in addrs + cc_addrs + bcc_addrs if a.lower().endswith("@" + bad_dom)]
            addrs = [a for a in addrs if not a.lower().endswith("@" + bad_dom)]
            cc_addrs = [a for a in cc_addrs if not a.lower().endswith("@" + bad_dom)]
            bcc_addrs = [a for a in bcc_addrs if not a.lower().endswith("@" + bad_dom)]
            if dropped and addrs:
                print(f"  ⚠ 略過中繼未放行網域({bad_dom}): {', '.join(dropped)}，其餘收件人續寄")
                continue
        raise RuntimeError(f"relay 寄信失敗 HTTP {r.status_code}: {err_msg}")
    else:
        raise RuntimeError(f"relay 寄信失敗 HTTP {r.status_code}: {res.get('error')}")
    refused = res.get("refused") or {}
    ok = [a for a in addrs if a not in refused]
    extra = "".join(f" {k}:{len(payload[k])}" for k in ("cc", "bcc") if k in payload)
    print(f"  已寄出(relay): {', '.join(ok)}{extra}")
    if refused:
        print(f"  ⚠ Mail Relay 拒收: {', '.join(refused)}")


def send_mail(to, subject, html_body, attachments=None, cc=None, bcc=None):
    cfg = _load_mail_config()
    method = cfg.get("mail", "method", fallback="outlook").strip().lower()
    if method == "gmail":
        send_gmail(cfg, to, subject, html_body, attachments, cc, bcc)
    elif method == "relay":
        send_relay(cfg, to, subject, html_body, attachments, cc, bcc)
    else:
        send_outlook(to, subject, html_body, attachments, cc, bcc)


MAX_RAW_ATTACH_BYTES = 12 * 1024 * 1024  # 中繼上限 20MB JSON(base64 約放大 1.33 倍)，原始附件安全上限 12MB


def _cap_attachments(csv_path, pdf_paths, max_bytes=MAX_RAW_ATTACH_BYTES, org=""):
    """限制原始附件總大小不超過中繼上限：永遠優先保留 CSV，再由小到大納入 PDF，超重者略過並警告。"""
    kept = []
    total = 0
    if csv_path and os.path.exists(csv_path):
        sz = os.path.getsize(csv_path)
        if sz <= max_bytes:
            kept.append(csv_path)
            total += sz
        else:
            print(f"  ⚠ [{org}] CSV 附件過大({sz/1024/1024:.1f} MB)，超過上限 {max_bytes/1024/1024:.0f} MB，略過")
    valid_pdfs = [(os.path.getsize(p), p) for p in (pdf_paths or []) if p and os.path.exists(p)]
    for sz, p in sorted(valid_pdfs, key=lambda x: x[0]):
        if total + sz <= max_bytes:
            kept.append(p)
            total += sz
        else:
            print(f"  ⚠ [{org}] 略過超重 PDF 附件 {os.path.basename(p)} ({sz/1024/1024:.1f} MB)，避免超過中繼上限(已保留 CSV 明細)")
    return kept


def _build_report_pdfs(org, problems, base):
    """用既有 report_html 產該局處(這次有問題的站)的正式報告 → 轉 PDF。
    回 PDF 路徑 list;任何失敗回 [](呼叫端會退回信件彙整 PDF)。"""
    try:
        from engine.report_html import generate_for_sites
        # 站名→網址(讀站清單 CSV);只挑本局處這次有問題的站
        names = {(p.get("site_name") or "").strip() for p in problems if (p.get("site_name") or "").strip()}
        url_by_name = {}
        if os.path.exists(CSV_LIST):
            for row in csv.DictReader(open(CSV_LIST, encoding="utf-8-sig")):
                nm = (row.get("網站名稱") or "").strip()
                u = (row.get("網址") or "").strip()
                if nm and u:
                    url_by_name[nm] = u
        urls = [url_by_name[n] for n in names if n in url_by_name]
        if not urls:
            return []
        pdfs = []
        for hp in generate_for_sites(urls):
            if not hp or not os.path.exists(hp):
                continue
            html_str = open(hp, encoding="utf-8").read()
            pdfp = os.path.splitext(hp)[0] + ".pdf"
            if html_to_pdf(html_str, pdfp):
                pdfs.append(pdfp)
        return pdfs
    except Exception as e:
        print(f"  ⚠ [{org}] 產正式報告附件失敗({type(e).__name__}: {e}),改附信件 PDF")
        return []


# ── 主流程 ──

def run(outdir, mail_to=None, dry_run=False):
    """對報告目錄執行寄信。回傳 (sent_count, skipped_orgs, details)。

    mail_to: 全部收件人 override（測試用）。None=走各局處Email真值。
    """
    sys.stdout.reconfigure(encoding="utf-8")
    override = mail_to   # 明確給了才蓋全部收件人
    fallback = FALLBACK_MAIL_TO

    allp, verified, progress = load_report(outdir)
    groups = group_by_org(allp, verified, progress)
    org_email = load_org_email_map()
    org_pin = load_org_pin_map()
    org_bcc = load_org_bcc_map()

    # 從目錄名取日期戳
    dirname = os.path.basename(outdir)
    stamp_match = dirname.replace("full_overnight_", "")[:8]
    try:
        stamp = f"{stamp_match[:4]}-{stamp_match[4:6]}-{stamp_match[6:8]}"
    except Exception:
        stamp = datetime.date.today().strftime("%Y-%m-%d")

    sent = 0
    skipped = []
    details = []
    for org, problems in sorted(groups.items()):
        # 過濾：只計確認問題(非待人工)
        confirmed = [p for p in problems if not p.get("_pending_human")]
        if not confirmed:
            skipped.append(org)
            print(f"  [{org}] 複查後 0 條真問題,不寄")
            continue

        # 收件人決定：override > 局處Email > fallback > 跳過
        if override:
            to = override
        else:
            to = org_email.get(org, "")
            if not to:
                if fallback:
                    to = fallback
                    print(f"  ⚠ [{org}] 查無局處Email, fallback → {to}")
                else:
                    print(f"  ⚠ [{org}] 查無局處Email 且無 fallback, 跳過(不得寄錯人)")
                    skipped.append(org)
                    continue

        subject = make_subject(org, problems, stamp)
        body = build_mail_html(org, problems, stamp, pin=org_pin.get(org))

        n_confirmed = len(confirmed)
        n_pending = sum(1 for p in problems if p.get("_pending_human"))
        n_susp = sum(1 for p in confirmed if p["risk"] == "SUSPICIOUS")

        info = {"org": org, "to": to,
                "confirmed": n_confirmed, "pending_human": n_pending,
                "suspicious": n_susp, "subject": subject}
        details.append(info)

        if dry_run:
            print(f"  [DRY-RUN] {org}: 確認 {n_confirmed} 筆 + 待人工 {n_pending} 筆 → 寄 {to}"
                  + (f" ｜密件副本 {org_bcc[org]}" if not override and org_bcc.get(org) else ""))
            print(f"            主旨: {subject}")
            for p in confirmed:
                v = p.get("_verdict", "")
                vtag = f" [AI:{v}]" if v else ""
                print(f"            - [{p['risk']}]{vtag} {p['url'][:60]}")
            continue

        # 附件:異常明細 CSV + 該局處「正式報告」(report_html 產,轉 PDF)，並控管總大小不踩中繼 20MB 上限
        base = os.path.join(outdir, f"mail_{org.replace(' ', '_')}")
        csv_path = write_org_csv(problems, base + ".csv")
        report_pdfs = _build_report_pdfs(org, problems, base)
        attachments = _cap_attachments(csv_path, report_pdfs, org=org)
        if not any(a.lower().endswith(".pdf") for a in attachments):  # 無任何正式報告 PDF 被納入(產失敗或全數超重)→改附輕量信件摘要 PDF
            fallback_pdf = html_to_pdf(body, base + ".pdf")
            if fallback_pdf:
                attachments = _cap_attachments(csv_path, [fallback_pdf], org=org)

        # 密件副本:override(測試)時不帶,免得測試信寄給別人
        bcc = None if override else org_bcc.get(org)
        try:
            send_mail(to, subject, body, attachments, bcc=bcc)
            sent += 1
            # 留存副本:relay 尚不支援 Cc,另寄一封給 config mail_copy_to(承辦看不到;override 測試時不重複寄)
            copy_to = (config.get("mail_copy_to", "") or "").strip()
            if copy_to and not override:
                try:
                    send_mail(copy_to, f"[副本→{to}] {subject}", body, attachments)
                except Exception as e:
                    print(f"  ⚠ [{org}] 副本寄送失敗: {e}")
        except Exception as e:
            print(f"  !! [{org}] 寄信失敗: {e}")

    return sent, skipped, details


def main():
    ap = argparse.ArgumentParser(description="對深掃報告目錄按局處寄信")
    ap.add_argument("outdir", help="報告目錄路徑(full_overnight_* 目錄)")
    ap.add_argument("--mail-to", default=None,
                    help="收件人 override(測試用;不給則走各局處Email真值)")
    ap.add_argument("--dry-run", action="store_true", help="不寄信,只印彙整結果")
    args = ap.parse_args()

    outdir = args.outdir
    if not os.path.isabs(outdir):
        outdir = os.path.join(config.PRIVATE_DIR, "reports", outdir)

    print(f"===== 深掃寄信 {os.path.basename(outdir)} =====")
    # 單獨補寄時也先更新站清單快照(局處Email 以 Sheet 為準;full_overnight 掃描前已會更新)
    try:
        from engine import page_budget
        print(f"站清單快照:已從 Sheet 更新({page_budget.refresh_csv(CSV_LIST)} 站)")
    except Exception as e:
        print(f"[警告] 站清單快照更新失敗({type(e).__name__}),沿用既有快照")
    rcpt_desc = args.mail_to or "各局處Email真值"
    print(f"收件人: {rcpt_desc}" + (" [DRY-RUN]" if args.dry_run else ""))
    sent, skipped, details = run(outdir, mail_to=args.mail_to or None, dry_run=args.dry_run)
    print(f"\n完成: 寄出 {sent} 封, 跳過 {len(skipped)} 局處(零真問題)")


if __name__ == "__main__":
    main()
