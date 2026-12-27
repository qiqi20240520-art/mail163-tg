#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""163 邮箱 → Telegram（GitHub Actions 版）
每 5 分钟由 GitHub Actions 运行：只读检查 163 收件箱，把新邮件（含图片和识别文字）发到你的 Telegram 机器人私聊。
只读：EXAMINE（readonly SELECT）+ BODY.PEEK[]，不修改、不删除、不标记已读。
公开日志里只输出数量和通用错误类别，不输出寄件人、主题、识别文字、邮箱地址、Token 或 Chat ID。
所有配置来自环境变量（仓库 Secrets / Variables），没有任何交互输入。
v13：多人使用——管理员（TG_CHAT_ID）审核同意后，其他人才能使用；未授权的人收不到任何邮件内容。
v15：官方验证只认准 service@mail.alipay.com。
v17：/find 全信箱扫描，可跨轮接续，/stopfind 可停止。
v19：付款方实名提醒同时检查主题、正文、附件名、PDF 和 ZIP；命中只加提醒，照常转发。
v33：回单流水号查重与回单内容一致性提醒（只加提醒，照常转发）。
v34：版本更新后给管理员发一次「🆕 机器人已更新」提示，点「查看更新版本」弹出该版本的更新内容，提示消息保留，可随时再点开查看。
v14：互不干扰、同步发送——每个人一条独立线路同时处理；每个邮箱保持一条常驻 IMAP 连接（断线自动重连）。"""
import email
import imaplib
import json
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import collections
import gc
import io
import queue
from datetime import datetime, timedelta, timezone
from concurrent.futures import Future, ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import html as _html_mod

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_recent as fr  # noqa: E402  复用 v7 的解码、官方验证、OCR、Telegram 发送代码

STATE_DIR = os.environ.get("STATE_DIR", ".state")

# ---------------- v34：版本更新弹窗提醒（只发给管理员，每个版本只提醒一次） ----------------
# 以后更新版本时：改 APP_VERSION，并在 VERSION_CHANGELOGS 里加一条该版本的更新内容。
# 旧版本的条目要保留：以前发出的提示消息会一直留在聊天里，点开时按按钮上的版本号显示对应内容。
# 弹窗文字（answerCallbackQuery 的 text）最多 200 个字符，超出会被 Telegram 拒绝，所以会自动截断。
APP_VERSION = "v35"
VERSION_CHANGELOGS = {
    "v34": (
        "已更新到 v34\n\n"
        "本次更新内容：\n"
        "• 新增版本更新弹窗提醒（仅管理员可见，消息保留可随时再点开看）\n"
        "• 包含 v33 电子回单重复与内容一致性核对"
    ),
    "v35": (
        "已更新到 v35\n\n"
        "本次更新内容：\n"
        "• 优化重复回单等提醒排版（短标题 + 缩进明细，不再断句折行）\n"
        "• 包含 v34 版本更新弹窗与 v33 回单核对"
    ),
}
APP_CHANGELOG = VERSION_CHANGELOGS[APP_VERSION]
UPDATE_POPUP_LIMIT = 200          # Telegram answerCallbackQuery.text 上限
UPDATE_NOTICE_TEXT = "🆕 机器人已更新（%s）" % APP_VERSION
UPDATE_NOTICE_BUTTON = "查看更新版本"
UPDATE_CALLBACK_PREFIX = "ver_ack:"


def _u16_units(t):
    return len(str(t).encode("utf-16-le")) // 2


def update_popup_text(changelog=None):
    """生成弹窗文字；超过 200 个字符（按字符数和 UTF-16 长度都算）时截成前 195 个字符左右再加「…」。"""
    text = APP_CHANGELOG if changelog is None else str(changelog)
    if len(text) <= UPDATE_POPUP_LIMIT and _u16_units(text) <= UPDATE_POPUP_LIMIT:
        return text
    keep = UPDATE_POPUP_LIMIT - 5
    out = text[:keep]
    while out and (len(out) > keep or _u16_units(out) > keep):
        out = out[:-1]
    return out.rstrip() + "…"


# ---------------- v15：官方验证只认准 service@mail.alipay.com ----------------
# fetch_recent.py 不改；这里在它的判断结果上收紧：
# 「官方」必须是唯一一个 From 地址，且去掉首尾空白、不分大小写后正好等于 service@mail.alipay.com，
# 并且 DKIM 验证通过、签名域名与发件域名一致（沿用 fetch_recent 的 DKIM 判断）。
OFFICIAL_SENDER_ADDR = "service@mail.alipay.com"
_FR_JUDGE_SENDER = fr.judge_sender
_FR_SHORT_REASON = fr.short_reason


def _v15_from_addresses(msg):
    """返回所有 From 头里解析出的地址（原样，未转小写）。"""
    from email.utils import getaddresses
    vals = [str(v) for v in (msg.get_all("From") or [])]
    return [a for _n, a in getaddresses(vals)], len(vals)


def _v15_is_exact_official(msg):
    try:
        addrs, n_headers = _v15_from_addresses(msg)
        if n_headers != 1 or len(addrs) != 1:
            return False
        return addrs[0].strip().lower() == OFFICIAL_SENDER_ADDR
    except Exception:
        return False


def _v15_alipay_related(msg):
    """发件地址里有 alipay 字样的域名（含仿冒域名），或显示名/主题自称支付宝。"""
    try:
        addrs, _n = _v15_from_addresses(msg)
        for a in addrs:
            dom = a.rsplit("@", 1)[1].strip().strip(">").lower() if "@" in a else ""
            if "alipay" in dom:
                return True
        name, _addr, _dom = fr.from_parts(msg)
        subj = fr.dec(msg.get("Subject"))
        return any(w in (name or "").lower() or w in (subj or "").lower() for w in fr.ALIPAY_CLAIM_WORDS)
    except Exception:
        return False


def judge_sender(msg, raw, dnsfunc=None):
    verdict, detail = _FR_JUDGE_SENDER(msg, raw, dnsfunc=dnsfunc)
    if _v15_is_exact_official(msg):
        return verdict, detail
    if verdict == "官方" or (verdict == "未验证" and _v15_alipay_related(msg)
                            and not detail.startswith("说明：验证过程出错")):
        try:
            addrs, n_headers = _v15_from_addresses(msg)
            multi = n_headers > 1 or len(addrs) > 1
        except Exception:
            multi = False
        if multi:
            why = "发件人不止一个地址，不是唯一的官方邮箱 " + OFFICIAL_SENDER_ADDR
        else:
            why = "发件人不是官方邮箱 " + OFFICIAL_SENDER_ADDR
        if "说明：" in detail:
            old = detail.split("说明：", 1)[1].strip()
            if old and old != "非支付宝相关发件人":
                why += "；" + old
            detail = detail.split("说明：", 1)[0].rstrip(" |") + " | 说明：" + why
        else:
            detail = detail + " | 说明：" + why
        verdict = "可疑"
    elif verdict == "可疑":
        try:
            addrs, n_headers = _v15_from_addresses(msg)
            multi = n_headers > 1 or len(addrs) > 1
        except Exception:
            multi = False
        extra = ("发件人不止一个地址，不是唯一的官方邮箱 " if multi else "发件人不是官方邮箱 ") + OFFICIAL_SENDER_ADDR
        if "说明：" in detail:
            head, old = detail.split("说明：", 1)
            detail = head + "说明：" + extra + "；" + old.strip()
        else:
            detail = detail + " | 说明：" + extra
    return verdict, detail


def short_reason(verdict, vdetail):
    if verdict == "官方" and "说明：" not in vdetail:
        return "发件人 " + OFFICIAL_SENDER_ADDR + " 为官方邮箱，DKIM 验证通过"
    return _FR_SHORT_REASON(verdict, vdetail)


fr.judge_sender = judge_sender
fr.short_reason = short_reason
STATE_FILE = os.path.join(STATE_DIR, "state.json")
ALERT_INTERVAL = 6 * 3600
KEEP_SENT = 500
IMAP_HOST = os.environ.get("MAIL163_IMAP_HOST", "imap.163.com")
IMAP_PORT = int(os.environ.get("MAIL163_IMAP_PORT", "993"))

SECRETS = {}


def mask_secrets():
    """在 GitHub Actions 日志中再次遮蔽敏感值（纵深防御）。"""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    vals = []
    for k in ("MAIL163_EMAIL", "MAIL163_AUTHCODE", "TG_BOT_TOKEN", "TG_CHAT_ID", "PAYER_NAME", "MAIL_ACCOUNTS"):
        v = os.environ.get(k, "").strip()
        if v:
            vals.append(v)
    for e, c in parse_mail_accounts(include_legacy=True, quiet=True):
        vals.extend([e, c])
    seen = set()
    for v in vals:
        if v in seen:
            continue
        seen.add(v)
        print("::add-mask::" + v.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"))


def log(msg):
    print(msg, flush=True)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else None
    except Exception:
        return None


STATE_LOCK = threading.RLock()


def save_state(st):
    """原子写入状态文件；所有线程共用一把锁，临时文件名按线程区分，避免互相覆盖。"""
    with STATE_LOCK:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = "%s.%d.tmp" % (STATE_FILE, threading.get_ident())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)


def update_state(fn):
    """在锁内「读取最新状态 → 修改 → 保存」，保证多个线程同时改状态时互不覆盖。"""
    with STATE_LOCK:
        st = load_state() or {}
        fn(st)
        save_state(st)
        return st


LEGACY_KEYS = ("uidvalidity", "last_uid", "sent", "last_alert")


def save_checker_state(state):
    """邮件检查线程保存进度：只写入它自己负责的 accounts（及旧版迁移），
    其他内容（offset、授权名单、各人选择的邮箱）一律以磁盘上最新的为准。"""
    with STATE_LOCK:
        disk = load_state() or {}
        disk["accounts"] = state.get("accounts", {})
        for k in LEGACY_KEYS:
            if k not in state:
                disk.pop(k, None)
        save_state(disk)


class _TLDict:
    """每个线程各有一份的 dict（用来替代原来的全局变量，多个线程同时处理邮件时互不干扰）。"""

    def __init__(self, defaults=None):
        self._defaults = dict(defaults or {})
        self._local = threading.local()

    @property
    def _m(self):
        m = getattr(self._local, "m", None)
        if m is None:
            m = dict(self._defaults)
            self._local.m = m
        return m

    def get(self, k, d=None):
        return self._m.get(k, d)

    def __getitem__(self, k):
        return self._m[k]

    def __setitem__(self, k, v):
        self._m[k] = v

    def __contains__(self, k):
        return k in self._m

    def __iter__(self):
        return iter(list(self._m))

    def pop(self, k, *d):
        return self._m.pop(k, *d)

    def clear(self):
        self._m.clear()

    def items(self):
        return list(self._m.items())


def lookback_minutes():
    raw = (os.environ.get("POLL_LOOKBACK") or "").strip()
    try:
        v = int(raw)
        return v if v > 0 else 15
    except ValueError:
        return 15


def tg_client():
    token = SECRETS["TG_BOT_TOKEN"]
    fr._TG_TOKEN = token
    return fr.Telegram(token, os.environ.get("TG_API_BASE", "").strip() or "https://api.telegram.org")


def tg_send_text(tg, chat_id, text):
    ok = True
    for part in fr.split_text(text, fr.TG_MSG_LIMIT):
        try:
            tg.call("sendMessage", {"chat_id": chat_id, "text": part})
        except fr.TGError:
            ok = False
            break
    return ok


def previous_runs():
    """查询本工作流以前的运行次数（不含本次）。无法查询时返回 None（按缓存丢失处理，只发最近的邮件）。"""
    override = os.environ.get("MAIL163_PREVIOUS_RUNS", "").strip()  # 仅本地测试用
    if override:
        return int(override)
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    wf = os.environ.get("GITHUB_WORKFLOW_REF", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not (repo and token):
        return None
    # GITHUB_WORKFLOW_REF: owner/repo/.github/workflows/mail163-tg.yml@refs/heads/main
    m = re.search(r"(\.github/workflows/[^@]+)", wf)
    wf_id = m.group(1).split("/")[-1] if m else "mail163-tg.yml"
    try:
        import requests
        r = requests.get(
            "https://api.github.com/repos/%s/actions/workflows/%s/runs" % (repo, wf_id),
            params={"per_page": 5},
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
            timeout=20)
        if r.status_code != 200:
            return None
        runs = r.json().get("workflow_runs", [])
        cur = str(os.environ.get("GITHUB_RUN_ID", ""))
        return len([x for x in runs if str(x.get("id")) != cur])
    except Exception:
        return None


def connect_and_login(account=None):
    """返回 (M, None) 或 (None, 错误类别)。account = (邮箱, 授权码)；默认第一个邮箱。"""
    if account is None:
        account = ACCOUNTS[0] if ACCOUNTS else (SECRETS.get("MAIL163_EMAIL", ""), SECRETS.get("MAIL163_AUTHCODE", ""))
    acc_email, acc_code = account
    try:
        M = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
    except (socket.timeout, TimeoutError):
        return None, "连接邮箱超时"
    except ssl.SSLError:
        return None, "邮箱加密连接失败"
    except OSError:
        return None, "无法连接邮箱服务器"
    except imaplib.IMAP4.error:
        return None, "邮箱服务器响应异常"
    try:
        M.login(acc_email, acc_code)
    except imaplib.IMAP4.error:
        try:
            M.logout()
        except Exception:
            pass
        return None, "邮箱登录失败"
    # 163 要求登录后、SELECT 前发送 IMAP ID
    imaplib.Commands["ID"] = ("AUTH", "SELECTED")
    ident = '("name" "myclient" "version" "1.0.0" "vendor" "myclient" "support-email" "%s")' % acc_email
    try:
        M.xatom("ID", ident)
    except Exception:
        pass
    return M, None


def uidvalidity(M):
    typ, data = M.status("INBOX", "(UIDVALIDITY)")
    m = re.search(rb"UIDVALIDITY (\d+)", b" ".join(x for x in data if isinstance(x, bytes)))
    return m.group(1).decode() if m else ""


def uid_search_all(M):
    typ, data = M.uid("SEARCH", None, "ALL")
    return sorted(int(x) for x in (data[0] or b"").split()) if typ == "OK" else []


def uid_search_since(M, days=2):
    d = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
    typ, data = M.uid("SEARCH", None, "SINCE", d)
    return sorted(int(x) for x in (data[0] or b"").split()) if typ == "OK" else []


def fetch_meta(M, uid):
    typ, data = M.uid("FETCH", str(uid), "(UID INTERNALDATE)")
    blob = b" ".join((x if isinstance(x, bytes) else x[0]) for x in data if x)
    m = re.search(rb'INTERNALDATE "([^"]+)"', blob)
    dt = None
    if m:
        try:
            dt = parsedate_to_datetime(m.group(1).decode().replace("-", " ", 2))
        except Exception:
            try:
                dt = datetime.strptime(m.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
            except Exception:
                dt = None
    return dt


INTERNALDATES = _TLDict()
SEEN = _TLDict()  # uid -> 是否已读（有 \Seen 标记）


def fetch_body(M, uid):
    """只读读取邮件原文（BODY.PEEK[]），同时记录 INTERNALDATE 和 FLAGS（是否已读）。"""
    typ, data = M.uid("FETCH", str(uid), "(FLAGS INTERNALDATE BODY.PEEK[])")
    raw = b""
    flags_blob = b""
    for p in data:
        if isinstance(p, tuple):
            flags_blob += b" " + (p[0] or b"")
            m = re.search(rb'INTERNALDATE "([^"]+)"', p[0] or b"")
            if m:
                try:
                    INTERNALDATES[int(uid)] = datetime.strptime(m.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
                except Exception:
                    pass
            if isinstance(p[1], bytes) and len(p[1]) > len(raw):
                raw = p[1]
        elif isinstance(p, bytes):
            flags_blob += b" " + p
    fm = re.search(rb"FLAGS \(([^)]*)\)", flags_blob)
    if fm:
        SEEN[int(uid)] = b"\\seen" in fm.group(1).lower()
    else:
        SEEN.pop(int(uid), None)
    return raw


def extract_images(msg, idx, img_dir):
    imgs = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        fn = fr.dec(part.get_filename())
        if ctype.startswith("image/") or (fn and re.search(r"\.(png|jpe?g|gif|bmp|webp|tiff?)$", fn, re.I)):
            payload = part.get_payload(decode=True) or b""
            if not payload:
                continue
            ext = (fn.rsplit(".", 1)[-1] if fn and "." in fn else ctype.split("/")[-1]).lower()
            k = len(imgs) + 1
            path = os.path.join(img_dir, "邮件%d_图%d_%s" % (idx, k, fr.safe_name(fn or ("内嵌图片." + ext))))
            if "." not in os.path.basename(path):
                path += "." + ext
            with open(path, "wb") as f:
                f.write(payload)
            imgs.append((path, ctype, fn, len(payload), part))
    return imgs


def count_images(raw):
    msg = email.message_from_bytes(raw)
    n = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        fn = fr.dec(part.get_filename())
        if part.get_content_type().startswith("image/") or (fn and re.search(r"\.(png|jpe?g|gif|bmp|webp|tiff?)$", fn, re.I)):
            if part.get_payload(decode=True):
                n += 1
    return n


def send_one_mail(tg, chat_id, idx, raw, img_dir, tess, lang, uid=None):
    """按 v7 的格式发送一封邮件及其图片。返回 (是否成功发送了邮件正文, 发出的图片数, 验证结果)。"""
    msg = email.message_from_bytes(raw)
    frm = fr.fmt_from(msg.get("From")).replace("\n", " ")
    subj = (fr.dec(msg.get("Subject")) or "(无主题)").replace("\n", " ").replace("\r", " ")
    date = fr.fmt_date(msg.get("Date"), INTERNALDATES.get(uid))
    try:
        verdict, vdetail = fr.judge_sender(msg, raw)
    except Exception as e:
        verdict, vdetail = "未验证", "说明：验证过程出错：" + type(e).__name__
    reason = fr.short_reason(verdict, vdetail)
    text = ("📧 第 %d 封\n寄件人：%s\n主题：%s\n时间（北京）：%s\n验证：%s %s%s"
            % (idx, frm, subj, date, fr.VERDICT_EMOJI.get(verdict, ""), verdict,
               ("（%s）" % reason) if reason else ""))
    if not tg_send_text(tg, chat_id, text):
        return False, 0, verdict
    photos = 0
    imgs = extract_images(msg, idx, img_dir)
    for j, (path, ctype, fn, size, _part) in enumerate(imgs, 1):
        ocr = ""
        if tess:
            t = fr.ocr(tess, path, lang)
            if t and not t.startswith("[识别失败"):
                ocr = t
        head = "🖼 来自第 %d 封邮件的图片 %d：%s" % (idx, j, fn or "(内嵌图片)")
        caption = head + (("\n识别文字：\n" + ocr) if ocr else "")
        extra = ""
        if len(caption) > fr.TG_CAPTION_LIMIT:
            caption = head
            extra = ("第 %d 封 图片 %d 的识别文字：\n" % (idx, j)) + ocr if ocr else ""
        try:
            with open(path, "rb") as f:
                tg.call("sendPhoto", {"chat_id": chat_id, "caption": caption},
                        files={"photo": (os.path.basename(path), f)}, timeout=120)
            photos += 1
        except fr.TGError:
            pass
        if extra:
            tg_send_text(tg, chat_id, extra)
    return True, photos, verdict


def handle_login_failure(state, category):
    log("错误：" + category)
    now = time.time()
    st = state or {}
    last = float(st.get("last_alert", 0) or 0)
    if now - last >= ALERT_INTERVAL:
        try:
            tg = tg_client()
            hint = "请检查 163 授权码是否正确、IMAP 是否已开启；如果 163 提示异地登录，请到网页版邮箱确认。" \
                if category == "邮箱登录失败" else "可能是网络或服务器暂时不可用，稍后会自动重试。"
            if tg_send_text_kb(tg, SECRETS["TG_CHAT_ID"],
                            "⚠️ 163邮箱转TG（GitHub 版）出错：" + category + "。\n" + hint +
                            "\n同类提醒 6 小时内只发一次。"):
                st["last_alert"] = now
                log("已发送一次错误提醒到 Telegram")
            else:
                log("错误提醒发送失败（Telegram）")
        except Exception:
            log("错误提醒发送失败（Telegram）")
    else:
        log("错误提醒在 6 小时内已发送过，本次不再发送")
    save_state(st)
    return 2



# ---------------- v2：在线循环 + 「📬 最近5封」按钮 ----------------

BUTTON_TEXT = "📬 最近5封"
SWITCH_TEXT = "🔀 切换邮箱"
KEYBOARD = {"keyboard": [[{"text": BUTTON_TEXT}, {"text": SWITCH_TEXT}]], "resize_keyboard": True, "is_persistent": True}
USERS_BUTTON_TEXT = "👥 用户管理"
# v29：管理员的底部键盘多一个「👥 用户管理」；普通用户仍只有两个按钮
OWNER_KEYBOARD = {"keyboard": [[{"text": BUTTON_TEXT}, {"text": SWITCH_TEXT}, {"text": USERS_BUTTON_TEXT}]],
                  "resize_keyboard": True, "is_persistent": True}


def keyboard_for(chat_id):
    """按接收者返回底部键盘：管理员 3 个按钮，其他人 2 个按钮。"""
    try:
        if str(chat_id) == owner_id():
            return OWNER_KEYBOARD
    except Exception:
        pass
    return KEYBOARD
STALE_SECONDS = 600


def env_int(name, default, minimum=0):
    try:
        v = int((os.environ.get(name) or "").strip())
        return v if v >= minimum else default
    except ValueError:
        return default


def with_keyboard(data):
    data = dict(data)
    data["reply_markup"] = json.dumps(keyboard_for(data.get("chat_id")), ensure_ascii=False)
    return data


def u16len(t):
    return len(t.encode("utf-16-le")) // 2


def bold_payer_entities(text):
    """找出付款方行里的实名，返回 bold 实体（UTF-16 偏移，相对于这段 text）。"""
    name = PAYER.get("name") or ""
    if not name or not text:
        return []
    marker = "🚫 黑名单付款方："  # v25：黑名单提醒新措辞
    ents = []
    pos = 0
    while True:
        i = text.find(marker, pos)
        if i < 0:
            break
        start = i + len(marker)
        if text.startswith(name, start):
            ents.append({"type": "bold", "offset": u16len(text[:start]), "length": u16len(name)})
        pos = start
    return ents


def tg_send_text_kb(tg, chat_id, text):
    """发送文字（自动拆分），每条都带上按钮键盘。返回是否全部成功。"""
    ok = True
    for part in fr.split_text(text, fr.TG_MSG_LIMIT):
        try:
            data = with_keyboard({"chat_id": chat_id, "text": part})
            ents = bold_payer_entities(part)
            if ents:
                data["entities"] = json.dumps(ents, ensure_ascii=False)
            tg.call("sendMessage", data)
        except fr.TGError:
            ok = False
            break
    return ok


DOC_LIMIT = 50 * 1024 * 1024


def _is_image_part(part, fn):
    return part.get_content_type().startswith("image/") or bool(fn and re.search(r"\.(png|jpe?g|gif|bmp|webp|tiff?)$", fn, re.I))


def extract_attachments(msg):
    """非图片附件：(文件名, 字节)。只取字节，不打开、不执行。"""
    out = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fn = fr.dec(part.get_filename())
        disp = (part.get_content_disposition() or "").lower()
        ctype = part.get_content_type()
        if _is_image_part(part, fn):
            continue  # 图片已作为照片发送
        if ctype in ("text/plain", "text/html") and disp != "attachment" and not fn:
            continue  # 正文
        if not (disp == "attachment" or fn or ctype == "message/rfc822"):
            continue
        payload = part.get_payload(decode=True)
        if ctype == "message/rfc822" and payload is None:
            sub = part.get_payload()
            try:
                payload = b"".join(x.as_bytes() for x in sub) if isinstance(sub, list) else b""
            except Exception:
                payload = b""
        payload = payload or b""
        if not fn:
            ext = {"application/pdf": "pdf", "message/rfc822": "eml"}.get(ctype, "bin")
            fn = "附件.%s" % ext
        fn = re.sub(r"[\r\n]+", " ", fn).replace("/", "_").replace("\\", "_").strip() or "附件.bin"
        out.append((fn, payload))
    return out


def count_attachments(raw):
    try:
        return len(extract_attachments(email.message_from_bytes(raw)))
    except Exception:
        return 0


def _human_size(n):
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / 1024 / 1024)
    if n >= 1024:
        return "%.1f KB" % (n / 1024)
    return "%d B" % n


def send_attachments(tg, chat_id, idx, msg, payer_res=None, merge=None):
    """把非图片附件作为文件发送。返回成功发送的附件数。
    v20：merge 不为空时，把方案 B 的邮件信息作为第 1 个附件的说明（caption）一起发出（一封一气泡）。
    merge = {"caption": 文字, "entities": [...], "fallback": 可调用对象（附件发送失败时改用文字消息补发邮件信息）}。
    v20：付款方提醒只出现在邮件信息里（一次），附件说明不再重复。"""
    import io
    sent = 0
    first = True
    for fn, payload in extract_attachments(msg):
        if len(payload) > DOC_LIMIT:
            tg_send_text_kb(tg, chat_id, "📎 附件：%s（%s）超过 Telegram 机器人 50 MB 的上传限制，未发送。"
                            % (fn, _human_size(len(payload))))
            continue
        if not payload:
            tg_send_text_kb(tg, chat_id, "📎 附件：%s 内容为空，未发送。" % fn)
            continue
        caption = "📎 附件"
        ents = []
        carry = None
        if first and merge:
            caption = merge["caption"]
            ents = list(merge.get("entities") or [])
            carry = merge.get("fallback")
        first = False
        try:
            ddata = with_keyboard({"chat_id": chat_id, "caption": caption})
            if ents:
                ddata["caption_entities"] = json.dumps(ents, ensure_ascii=False)
            if carry is not None:
                _v20_call_carrier(tg, "sendDocument", ddata, {"document": (fn, io.BytesIO(payload))}, 180, carry)
            else:
                tg.call("sendDocument", ddata,
                        files={"document": (fn, io.BytesIO(payload))}, timeout=180)
            sent += 1
        except fr.TGError:
            tg_send_text_kb(tg, chat_id, "📎 附件发送失败。")
    return sent


def _v20_call_carrier(tg, method, data, files, timeout, fallback):
    """发送承载邮件信息的第 1 个附件。录制时把补发信息记在这一步上，真正发送失败时由 play_ops 补发；
    直接发送时（非录制）失败就当场补发文字。"""
    if isinstance(tg, RecordingTG):
        tg.call(method, data, files=files, timeout=timeout)
        if tg.ops:
            tg.ops[-1]["fallback"] = fallback
        return
    try:
        tg.call(method, data, files=files, timeout=timeout)
    except fr.TGError:
        if not _v20_send_text(tg, data.get("chat_id"), fallback["text"], fallback["entities"]):
            raise
        if method == "sendDocument":
            tg_send_text_kb(tg, data.get("chat_id"), "📎 附件发送失败。")


def _v20_sender_addr(from_raw):
    """寄件：只写邮箱地址；解析不出地址时退回解码后的 From。"""
    try:
        for _name, addr in getaddresses_safe(from_raw):
            addr = (addr or "").strip()
            if "@" in addr:
                return addr
    except Exception:
        pass
    return (fr.dec(from_raw) or "(未知)").replace("\n", " ").replace("\r", " ").strip() or "(未知)"


BODY_MAX_CHARS = 500


def _decode_part_text(part):
    try:
        payload = part.get_payload(decode=True) or b""
    except Exception:
        return ""
    cs = (part.get_content_charset() or "").strip().lower()
    cands = []
    if cs:
        cands.append(cs)
    cands += ["utf-8", "gb18030", "latin1"]
    for c in cands:
        try:
            return payload.decode(c)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", "replace")


def _html_to_text(h):
    h = re.sub(r"(?is)<(style|script|head)\b[^>]*>.*?</\1\s*>", " ", h)
    h = re.sub(r"(?is)<!--.*?-->", " ", h)
    h = re.sub(r"(?is)<br\b[^>]*>", "\n", h)
    h = re.sub(r"(?is)</(p|div|li|tr|h[1-6])\s*>", "\n", h)
    h = re.sub(r"(?s)<[^>]*>", "", h)
    return _html_mod.unescape(h)


def _clean_body(t):
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    t = "\n".join(ln.rstrip() for ln in t.split("\n"))
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def extract_plain_body(msg, max_chars=BODY_MAX_CHARS):
    """v32：无附件邮件的正文纯文字。先取 text/plain，没有再把 text/html 转成文字。"""
    plain, htm = [], []
    try:
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            if ctype not in ("text/plain", "text/html"):
                continue
            disp = (part.get_content_disposition() or "").lower()
            if disp == "attachment" or part.get_filename():
                continue
            (plain if ctype == "text/plain" else htm).append(_decode_part_text(part))
    except Exception:
        return ""
    body = _clean_body("\n".join(plain))
    if not body and htm:
        body = _clean_body("\n".join(_html_to_text(h) for h in htm))
    if not body:
        return ""
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "…"
    return body


def plan_b_text(msg, raw, uid, verdict, reason):
    """v22 做法一精简版：返回 (文字, 主题行, 折叠块起始字符位置)。
    折叠块之外（默认可见）：只有第 1 行 主题（加粗）；
    （命中付款方实名时再加一行提醒，由调用方追加，仍在折叠块之外）。
    v22：折叠块外不再重复显示「验证 · 时间」和「邮箱：」，这两项只在折叠块里。
    折叠块（Telegram 原生 expandable_blockquote）：📮 邮箱 / 寄件人：完整 From / 时间 / 验证：完整说明。"""
    subj = (fr.dec(msg.get("Subject")) or "").replace("\n", " ").replace("\r", " ").strip() or "(无主题)"
    date = fr.fmt_date(msg.get("Date"), INTERNALDATES.get(uid))
    dt_bj = mail_datetime_bj(msg.get("Date"), INTERNALDATES.get(uid))
    tm = dt_bj.strftime("%m-%d %H:%M") if dt_bj else (date or "")
    label = CURRENT.get("label") or ""
    top = subj
    frm = (fr.dec(msg.get("From")) or "").replace("\n", " ").replace("\r", " ").strip() or "(未知)"
    icon = fr.VERDICT_EMOJI.get(verdict, "")
    vfull = "%s %s" % (icon, verdict) + (("（%s）" % reason) if reason else "")
    quote = "\n".join(["📮 " + label, "寄件人：" + frm, "时间：" + tm, "验证：" + vfull.strip()])
    return top, subj, quote


def plan_b_entities(text, subj, quote_start=None):
    """v22 做法一的实体（UTF-16 偏移，按 offset 排序、互不重叠）：
    主题行加粗 + 付款方实名加粗 + 从折叠块第一行到文字末尾的 expandable_blockquote。"""
    ents = []
    if subj and text.startswith(subj):
        ents.append({"type": "bold", "offset": 0, "length": u16len(subj)})
    ents.extend(bold_payer_entities(text))
    if quote_start is not None and 0 <= quote_start < len(text):
        off = u16len(text[:quote_start])
        ents.append({"type": "expandable_blockquote", "offset": off, "length": u16len(text) - off})
    ents.sort(key=lambda e: e["offset"])
    return ents


def _v20_send_text(tg, chat_id, text, ents):
    """按方案 B 发送文字消息（自动拆分，每段重新计算实体偏移）。返回是否全部成功。"""
    ok = True
    parts = fr.split_text(text, fr.TG_MSG_LIMIT)
    offset_chars = 0
    for part in parts:
        try:
            data = with_keyboard({"chat_id": chat_id, "text": part})
            if len(parts) == 1:
                pe = ents
            else:
                i = text.find(part, offset_chars)
                i = max(i, 0)
                base = u16len(text[:i])
                plen = u16len(part)
                pe = []
                for e in ents:
                    o, l = e["offset"] - base, e["length"]
                    if o >= 0 and o + l <= plen:
                        pe.append(dict(e, offset=o))
                offset_chars = i + len(part)
            if pe:
                data["entities"] = json.dumps(pe, ensure_ascii=False)
            tg.call("sendMessage", data)
        except fr.TGError:
            ok = False
            break
    return ok


# ---------------- v24/v25：交易流水证明（非电子回单）提醒 ----------------
# v26：非官方发件人提醒（可疑 / 未验证）
SPOOF_LINE = "🚨 非支付宝官方邮箱"  # v26：非官方发件人提醒
STATEMENT_LINE = "⚠️ 交易流水证明，非电子回单"  # v25：新措辞
_STMT_FILE_WORDS = ("支付宝交易明细", "交易流水证明")
_STMT_TEXT_WORD = "交易流水证明"


def _stmt_norm(t):
    """去掉空白，便于匹配 PDF 文字层里被拆开的词。"""
    return re.sub(r"\s+", "", t or "")


def is_statement_mail(msg):
    """v24：邮件是否为支付宝交易流水证明（非电子回单）。
    a) 任一附件解码文件名含「支付宝交易明细」或「交易流水证明」（加密 ZIP 也适用）；
    b) 主题或正文（纯文本 / HTML）含「交易流水证明」；
    c) 任一可读取、未加密的 PDF 附件文字层含「交易流水证明」且不含「电子回单」。
    只读文件名和文字，不执行附件；出错时当作不是。"""
    try:
        for n in _all_attachment_names(msg):
            nn = _stmt_norm(n)
            if any(w in nn for w in _STMT_FILE_WORDS):
                return True
    except Exception:
        pass
    try:
        if _STMT_TEXT_WORD in _stmt_norm(fr.dec(msg.get("Subject")) or ""):
            return True
    except Exception:
        pass
    try:
        for t in _find_body_texts(msg):
            if _STMT_TEXT_WORD in _stmt_norm(t):
                return True
    except Exception:
        pass
    try:
        for t in _find_pdf_texts(msg):
            nt = _stmt_norm(t)
            if _STMT_TEXT_WORD in nt and "电子回单" not in nt:
                return True
    except Exception:
        pass
    return False



# ---------------- v33：回单重复与内容一致性提醒 ----------------
# 只加提醒，照常转发邮件和附件。state.json 里只保存流水号、邮件、金额、付款方、收款方的哈希和时间，
# 不保存原始流水号或姓名。

RECEIPT_HIST_KEY = "receipt_hist"
RECEIPT_MAX_SERIALS = 3000      # 最多记住多少个流水号
RECEIPT_MAX_OCC = 20           # 每个流水号最多记住多少次出现
RECEIPT_DUP_LINE = "⚠️ 疑似重复回单"  # v35：短标题，明细另起一行缩进
RECEIPT_INDENT = "\u3000"  # v35：明细行前的全角空格
RECEIPT_DUP_DIFF_LINE = "⚠️ 同一流水号内容不一致"
RECEIPT_INCONS_LINE = "⚠️ 回单内容不一致"
RECEIPT_NO_SERIAL_LINE = "❔ 未能读取交易流水号\n\u3000无法核对是否重复"  # v35：短标题 + 缩进明细
RECEIPT_UNSURE_LINE = "❔ 回单内容未能确认"

_CN_DIGITS = {"零": 0, "〇": 0, "壹": 1, "贰": 2, "貳": 2, "叁": 3, "參": 3, "肆": 4, "伍": 5,
              "陆": 6, "陸": 6, "柒": 7, "捌": 8, "玖": 9}
_CN_UNITS = {"拾": 10, "佰": 100, "仟": 1000, "十": 10, "百": 100, "千": 1000}
_CN_AMOUNT_CHARS = "".join(_CN_DIGITS) + "".join(_CN_UNITS) + "万萬亿億圆元角分整正"
_CN_AMOUNT_RE = "[%s]+" % _CN_AMOUNT_CHARS

_RC_SERIAL_LABELS = (("交易流水号", 0), ("支付宝流水号", 1), ("流水号", 2), ("商家订单号", 4), ("订单号", 3))
_RC_SERIAL_RE = re.compile(r"(交易流水号|支付宝流水号|商家订单号|流水号|订单号)\s*[:：]?\s*([0-9A-Za-z][0-9A-Za-z\-]{5,63})(?![0-9A-Za-z\-])")
_RC_SERIAL_NEXT_RE = re.compile(r"^\s*([0-9A-Za-z][0-9A-Za-z\-]{5,63})\s*$")
_RC_AMT_LOW_LABEL_RE = re.compile(
    r"(?:小写金额|金额\s*[（(]\s*小写\s*[）)]|小写)\s*[:：]?\s*(?:人民币|RMB|CNY)?\s*[¥￥]?\s*([0-9][0-9,，]*(?:\.[0-9]{1,2})?)")
_RC_AMT_PLAIN_RE = re.compile(
    r"(?<![小大写])金\s*额\s*[:：]?\s*(?:人民币|RMB|CNY)?\s*[¥￥]?\s*([0-9][0-9,，]*(?:\.[0-9]{1,2})?)(?![0-9])")
_RC_AMT_UP_LABEL_RE = re.compile(
    r"(?:大写金额|金额\s*[（(]\s*大写\s*[）)]|大写)\s*[:：]?\s*(?:人民币)?\s*(" + _CN_AMOUNT_RE + ")")
_RC_AMT_PLAIN_UP_RE = re.compile(r"(?<![小大写])金\s*额\s*[:：]?\s*(?:人民币)?\s*(" + _CN_AMOUNT_RE + ")")
_RC_TIME_RE = re.compile(
    r"(付款时间|交易时间|支付时间|转账时间|创建时间|交易日期)\s*[:：]?\s*"
    r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})\s*日?"
    r"(?:\s*(\d{1,2})\s*[:：]\s*(\d{2})(?:\s*[:：]\s*(\d{2}))?)?")
_RC_NAME_STOP_RE = re.compile(r"账\s*号|账户类型|开户机构|开户行|金\s*额|付款方|收款方|流水号|订单号|时间|大写|小写")


def _rc_norm(t):
    import unicodedata
    return unicodedata.normalize("NFKC", t or "").replace("\u3000", " ")


def _rc_hash(s):
    return hashlib.sha256(("v33|" + s).encode("utf-8")).hexdigest()[:24]


def cn_amount_to_cents(s):
    """中文大写金额 → 分（整数）。无法确定时返回 None。"""
    s = re.sub(r"\s+", "", _rc_norm(s))
    s = s.replace("人民币", "")
    if s.endswith(("整", "正")):
        s = s[:-1]
    if not s or not any(c in _CN_DIGITS or c in _CN_UNITS for c in s):
        return None
    m = re.match(r"^([^圆元]*)(?:[圆元](.*))?$", s)
    if not m:
        return None
    ip, fp = m.group(1), m.group(2)
    if m.group(2) is None and ("角" in s or "分" in s):
        # 没有「元」：例如「伍角」
        if re.match(r"^[零〇]?[角分]", s) or re.match(r"^[" + "".join(_CN_DIGITS) + "][角分]", s):
            ip, fp = "", s
        else:
            return None
    fp = fp or ""

    def sect(t):
        total, num, seen = 0, None, False
        for ch in t:
            if ch in _CN_DIGITS:
                if num not in (None, 0) and _CN_DIGITS[ch] != 0:
                    return None  # 两个数字相连，无法确定
                num = _CN_DIGITS[ch]
                seen = True
            elif ch in _CN_UNITS:
                if num is None:
                    if _CN_UNITS[ch] == 10 and not seen:
                        num = 1  # 「拾元」
                    else:
                        return None
                total += num * _CN_UNITS[ch]
                num = None
                seen = True
            else:
                return None
        return total + (num or 0)

    total = 0
    if ip:
        parts = re.split(r"[亿億]", ip)
        if len(parts) > 2:
            return None
        if len(parts) == 2:
            hi = parts[0]
            v = 0
            wp = re.split(r"[万萬]", hi)
            if len(wp) > 2:
                return None
            for i, p in enumerate(wp):
                x = sect(p) if p else 0
                if x is None:
                    return None
                v = v * 10000 + x if len(wp) == 2 else x
            if len(wp) == 1 and not wp[0]:
                return None
            total += v * 100000000
            ip = parts[1]
        wp = re.split(r"[万萬]", ip)
        if len(wp) > 2:
            return None
        if len(wp) == 2:
            a = sect(wp[0]) if wp[0] else None
            b = sect(wp[1]) if wp[1] else 0
            if a is None or b is None:
                return None
            total += a * 10000 + b
        elif ip:
            x = sect(ip)
            if x is None:
                return None
            total += x
    cents = total * 100
    if fp:
        fm = re.fullmatch(r"(?:([" + "".join(_CN_DIGITS) + r"])角)?(?:零)?(?:([" + "".join(_CN_DIGITS) + r"])分)?", fp)
        if not fm or (fm.group(1) is None and fm.group(2) is None):
            return None
        if fm.group(1):
            cents += _CN_DIGITS[fm.group(1)] * 10
        if fm.group(2):
            cents += _CN_DIGITS[fm.group(2)]
    return cents


def _rc_digit_cents(s):
    s = (s or "").replace(",", "").replace("，", "")
    m = re.fullmatch(r"(\d+)(?:\.(\d{1,2}))?", s)
    if not m:
        return None
    frac = (m.group(2) or "").ljust(2, "0")
    return int(m.group(1)) * 100 + int(frac)


def _rc_money(cents):
    return "%d.%02d" % (cents // 100, cents % 100)


def _rc_amounts(text):
    """返回 (小写金额分列表, 大写金额原文列表)。"""
    low, up = [], []
    spans = []
    for mm in _RC_AMT_LOW_LABEL_RE.finditer(text):
        c = _rc_digit_cents(mm.group(1))
        if c is not None:
            low.append(c)
        spans.append(mm.span())
    for mm in _RC_AMT_PLAIN_RE.finditer(text):
        if any(a <= mm.start() < b for a, b in spans):
            continue
        c = _rc_digit_cents(mm.group(1))
        if c is not None:
            low.append(c)
    for mm in _RC_AMT_UP_LABEL_RE.finditer(text):
        up.append(mm.group(1))
        spans.append(mm.span())
    for mm in _RC_AMT_PLAIN_UP_RE.finditer(text):
        if any(a <= mm.start() < b for a, b in spans):
            continue
        up.append(mm.group(1))
    return low, up


def _rc_serials(text):
    """返回 [(优先级, 流水号)]。"""
    out = []
    lines = text.splitlines()
    pri = dict(_RC_SERIAL_LABELS)
    for i, line in enumerate(lines):
        hits = list(_RC_SERIAL_RE.finditer(line))
        for mm in hits:
            out.append((pri[mm.group(1)], mm.group(2).upper()))
        if not hits:
            mm = re.search(r"(交易流水号|支付宝流水号|商家订单号|流水号|订单号)\s*[:：]?\s*$", line)
            if mm and i + 1 < len(lines):
                nx = _RC_SERIAL_NEXT_RE.match(lines[i + 1])
                if nx and re.search(r"\d", nx.group(1)):
                    out.append((pri[mm.group(1)], nx.group(1).upper()))
    return out


def _rc_pick_serial(serials):
    """选最优先的一类流水号。返回 (流水号或 None, 同类是否出现多个不同值)。"""
    if not serials:
        return None, False
    best = min(p for p, _v in serials)
    vals = []
    for p, v in serials:
        if p == best and v not in vals:
            vals.append(v)
    return vals[0], len(vals) > 1


def _rc_names(text):
    """返回 (付款方列表, 收款方列表)。
    支付宝真实回单里「付款方 / 收款方」标签印在该区块中间一行（区块的账户名在标签上方）；
    也兼容标签在账户名上方（标签在前）或与账户名同一行的排版。"""
    lines = text.splitlines()
    names = []   # [line_index, name, side or None]
    labels = []  # (line_index, side)
    for i, line in enumerate(lines):
        for mm in re.finditer(r"付\s*款\s*方", line):
            labels.append((i, "p"))
        for mm in re.finditer(r"收\s*款\s*方", line):
            labels.append((i, "r"))
        for mm in re.finditer(r"账\s*户\s*名|户\s*名", line):
            if mm.group(0).replace(" ", "") == "户名" and mm.start() > 0 and line[mm.start() - 1] == "账":
                continue
            rest = re.sub(r"^\s*[:：]?\s*", "", line[mm.end():])
            name = re.split(r"\s{2,}", rest.strip())[0].strip() if rest.strip() else ""
            if not name:
                for j in range(i + 1, min(i + 3, len(lines))):
                    cand = lines[j].strip()
                    if cand and not re.search(r"账|付\s*款|收\s*款", cand):
                        name = re.split(r"\s{2,}", cand)[0].strip()
                        break
            name = _RC_NAME_STOP_RE.split(name)[0].strip() if name else ""
            side = None
            pre = line[:mm.start()]
            if re.search(r"付\s*款\s*方", pre):
                side = "p"
            elif re.search(r"收\s*款\s*方", pre):
                side = "r"
            names.append([i, name, side])
    # 排版判断：第一个「付款方/收款方」标签出现在第一个账户名之前 → 标签在前；否则 → 标签在区块中间
    label_first = True
    if names and labels:
        label_first = min(l for l, _s in labels) < names[0][0]
    elif names and not labels:
        label_first = True
    n = len(names)
    for k, ent in enumerate(names):
        if ent[2] is not None:
            continue
        li = ent[0]
        nxt = names[k + 1][0] if k + 1 < n else len(lines)
        prv = names[k - 1][0] if k > 0 else -1
        if not label_first:
            # 标签在本账户名之后、下一个账户名之前（支付宝真实排版）
            after = [sd for (lj, sd) in labels if li < lj < nxt]
            if after:
                ent[2] = after[0]
                continue
        # 标签在上一个账户名之后、本账户名之前或同一行
        before = [sd for (lj, sd) in labels if prv < lj <= li]
        if before:
            ent[2] = before[-1]
            continue
        if label_first and k > 0 and names[k - 1][2]:
            # 没有自己的标签时，按出现顺序推断另一方
            ent[2] = "r" if names[k - 1][2] == "p" else "p"
    payers, payees = [], []
    for _li, name, side in names:
        if not name or side is None or not re.search(r"[\u4e00-\u9fffA-Za-z*＊]", name):
            continue
        lst = payers if side == "p" else payees
        if name not in lst:
            lst.append(name)
    return payers, payees


def _rc_times(text):
    out = []
    for mm in _RC_TIME_RE.finditer(text):
        y, mo, d = int(mm.group(2)), int(mm.group(3)), int(mm.group(4))
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            continue
        if mm.group(5) is not None:
            hh, mi = int(mm.group(5)), int(mm.group(6))
            ss = int(mm.group(7)) if mm.group(7) is not None else None
            if hh > 23 or mi > 59 or (ss is not None and ss > 59):
                continue
            out.append((y, mo, d, hh, mi, ss))
        else:
            out.append((y, mo, d, None, None, None))
    return out


def _rc_time_str(t):
    s = "%04d-%02d-%02d" % t[:3]
    if t[3] is not None:
        s += " %02d:%02d" % (t[3], t[4])
        if t[5] is not None:
            s += ":%02d" % t[5]
    return s


def _rc_time_eq(a, b):
    if a[:3] != b[:3]:
        return False
    if a[3] is None or b[3] is None:
        return True
    if a[3:5] != b[3:5]:
        return False
    if a[5] is None or b[5] is None:
        return True
    return a[5] == b[5]


def _rc_name_key(n):
    return _norm_name(n).casefold()


def _rc_pdf_read(payload):
    """返回 (文字, 是否来自 OCR, 是否读到文字)。"""
    tess, lang = ocr_conf()
    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="rcpt_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        rc, out, err = _run(["pdftotext", "-layout", path, "-"])
        t1 = out.decode("utf-8", "replace") if rc == 0 else ""
        if len(re.sub(r"\s+", "", t1)) >= 20:
            return _rc_norm(t1), False, True
        rc2, out2, _ = _run(["pdftotext", path, "-"])
        t2 = out2.decode("utf-8", "replace") if rc2 == 0 else ""
        if len(re.sub(r"\s+", "", t2)) >= 20:
            return _rc_norm(t2), False, True
        texts, _err = pdf_texts(path, tess, lang, allow_ocr=True)
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    ocr = [t for t in texts[2:]] if len(texts) > 2 else []
    if ocr and re.sub(r"\s+", "", "".join(ocr)):
        return _rc_norm("\n".join(ocr)), True, True
    base = "\n".join(texts) if texts else (t1 or t2)
    return _rc_norm(base), False, bool(re.sub(r"\s+", "", base))


def _rc_zip_pdfs(data, depth=0):
    import zipfile
    out = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return out
    total = 0
    try:
        for k, info in enumerate(zf.infolist()):
            if k >= ZIP_MAX_ENTRIES:
                break
            if info.is_dir() or info.file_size > ZIP_MAX_MEMBER_BYTES:
                continue
            total += info.file_size
            if total > ZIP_MAX_TOTAL_BYTES:
                break
            try:
                blob = zf.read(info)
            except Exception:
                continue
            nm = info.filename or ""
            if blob[:5] == b"%PDF-" or nm.lower().endswith(".pdf"):
                out.append((nm, blob))
            elif depth < 1 and blob[:2] == b"PK":
                out.extend(_rc_zip_pdfs(blob, depth + 1))
    finally:
        zf.close()
    return out


def _rc_mail_pdfs(msg):
    out = []
    for fn, payload in extract_attachments(msg):
        if not payload:
            if (fn or "").lower().endswith(".pdf"):
                out.append((fn, b""))
            continue
        if len(payload) > DOC_LIMIT:
            continue
        if is_pdf(fn, payload):
            out.append((fn, payload))
        elif _is_zip(fn, "", payload) or payload[:2] == b"PK":
            out.extend(_rc_zip_pdfs(payload))
    return out


def _rc_mail_texts(msg):
    subj = fr.dec(msg.get("Subject")) or ""
    try:
        body = "\n".join(_find_body_texts(msg))
    except Exception:
        body = ""
    return _rc_norm(subj), _rc_norm(body)


def _rc_fields(text):
    low, up = _rc_amounts(text)
    payers, payees = _rc_names(text)
    serial, serial_multi = _rc_pick_serial(_rc_serials(text))
    return {"low": low, "up": up, "payers": payers, "payees": payees,
            "times": _rc_times(text), "serial": serial, "serial_multi": serial_multi,
            "all_serials": [v for _p, v in _rc_serials(text)]}


def _rc_is_receipt_text(t):
    c = re.sub(r"\s+", "", t or "")
    return "电子回单" in c or ("回单" in c and ("付款方" in c or "收款方" in c or "流水号" in c))


class _Receipt:
    def __init__(self):
        self.serial = None
        self.amount = None
        self.payer = None
        self.payee = None
        self.lines = []
        self.ocr = False


def _rc_analyze_pdf(text, ocr):
    """分析一份回单 PDF。返回 (_Receipt, 一致性提醒列表)。"""
    r = _Receipt()
    r.ocr = ocr
    f = _rc_fields(text)
    notes = []
    unsure = []
    masked = lambda n: any(ch in n for ch in "*＊×")

    # 流水号
    if f["serial_multi"]:
        vals = []
        best = min(p for p, _v in _rc_serials(text))
        for p, v in _rc_serials(text):
            if p == best and v not in vals:
                vals.append(v)
        notes.append(_rc_incons("流水号：" + " / ".join(vals[:3])))
    r.serial = f["serial"]

    # 金额：小写之间、大写与小写
    lows = []
    for c in f["low"]:
        if c not in lows:
            lows.append(c)
    ups = []
    for u in f["up"]:
        if u not in ups:
            ups.append(u)
    up_vals = []
    up_bad = False
    for u in ups:
        c = cn_amount_to_cents(u)
        if c is None:
            up_bad = True
        elif c not in up_vals:
            up_vals.append(c)
    if len(lows) > 1:
        notes.append(_rc_incons("金额：" + " / ".join(_rc_money(c) for c in lows[:3])))
    if len(up_vals) > 1:
        notes.append(_rc_incons("大写金额：" + " / ".join(ups[:3])))
    if lows and up_vals:
        if any(u != lows[0] for u in up_vals) or len(lows) > 1 and any(l != up_vals[0] for l in lows):
            notes.append(_rc_incons("大小写金额不符（大写 %s / 小写 %s）" % (
                "、".join(u for u in ups if cn_amount_to_cents(u) is not None)[:60],
                " / ".join(_rc_money(c) for c in lows[:3]))))
    if up_bad:
        unsure.append("大写金额")
    if lows:
        r.amount = lows[0] if len(lows) == 1 else None
    elif len(up_vals) == 1 and not up_bad:
        r.amount = up_vals[0]

    # 付款方 / 收款方
    for key, vals, label in (("payer", f["payers"], "付款方"), ("payee", f["payees"], "收款方")):
        good = [v for v in vals if not masked(v)]
        if len(good) > 1:
            if ocr:
                unsure.append(label)
            else:
                notes.append(_rc_incons("%s：%s" % (label, " / ".join(good[:3]))))
        if len(good) == 1 and len(vals) == 1:
            setattr(r, key, _rc_name_key(good[0]))
        elif len(vals) > len(good):
            unsure.append(label) if ocr else None

    # 时间
    ts = []
    for t in f["times"]:
        if t not in ts:
            ts.append(t)
    if len(ts) > 1 and any(not _rc_time_eq(ts[0], t) for t in ts[1:]):
        if ocr:
            unsure.append("时间")
        else:
            notes.append(_rc_incons("时间：" + " / ".join(_rc_time_str(t) for t in ts[:3])))
    r.fields = f
    r.notes = notes
    r.unsure = unsure
    return r


def _rc_compare_mail(r, mtext, multi):
    """PDF 与邮件主题/正文比对。"""
    notes, unsure = [], []
    if multi:
        return notes, unsure
    mf = _rc_fields(mtext)
    pf = r.fields
    # 金额
    m_low = list(dict.fromkeys(mf["low"]))
    m_up = [cn_amount_to_cents(u) for u in dict.fromkeys(mf["up"])]
    m_up_ok = [c for c in m_up if c is not None]
    p_amt = []
    if pf["low"]:
        p_amt = list(dict.fromkeys(pf["low"]))
    else:
        p_amt = list(dict.fromkeys(c for c in (cn_amount_to_cents(u) for u in pf["up"]) if c is not None))
    m_amt = m_low or m_up_ok
    if p_amt and m_amt and len(p_amt) == 1:
        if any(x != p_amt[0] for x in m_amt):
            if m_low or not mf["up"]:
                notes.append(_rc_incons("金额：邮件 %s / PDF %s" % (
                             " / ".join(_rc_money(x) for x in m_amt[:3]), _rc_money(p_amt[0]))))
            else:
                notes.append(_rc_incons("大小写金额不符（邮件大写 %s / PDF %s）" % ("、".join(mf["up"])[:40], _rc_money(p_amt[0]))))
        if not m_low and any(c is None for c in m_up):
            unsure.append("金额")
    # 流水号
    if pf["serial"] and mf["all_serials"]:
        ms = mf["serial"]
        if ms and ms != pf["serial"] and pf["serial"] not in mf["all_serials"]:
            notes.append(_rc_incons("流水号：邮件 %s / PDF %s" % (ms, pf["serial"])))
    # 姓名
    for key, label in (("payers", "付款方"), ("payees", "收款方")):
        pv = [v for v in pf[key] if not any(ch in v for ch in "*＊×")]
        mv = [v for v in mf[key] if not any(ch in v for ch in "*＊×")]
        if len(pv) == 1 and mv:
            if all(_rc_name_key(x) != _rc_name_key(pv[0]) for x in mv):
                notes.append(_rc_incons("%s：邮件 %s / PDF %s" % (label, " / ".join(mv[:2]), pv[0])))
    # 时间
    pt = list(dict.fromkeys(pf["times"]))
    mt = list(dict.fromkeys(mf["times"]))
    if len(pt) == 1 and mt:
        if all(not _rc_time_eq(pt[0], x) for x in mt):
            notes.append(_rc_incons("时间：邮件 %s / PDF %s" % (" / ".join(_rc_time_str(x) for x in mt[:2]), _rc_time_str(pt[0]))))
    return notes, unsure


def _rc_incons(detail):
    """v35：回单内容不一致提醒，短标题 + 缩进明细。"""
    return "%s\n%s%s" % (RECEIPT_INCONS_LINE, RECEIPT_INDENT, detail)


def _rc_dup_line(prev_t, mail_ts):
    """v35：疑似重复回单提醒。上次出现时间按北京时间显示；
    与当前邮件同一年（当前邮件年份未知时与当前北京时间年份比）只显示 MM-DD HH:MM，跨年显示 YYYY-MM-DD HH:MM。"""
    if not isinstance(prev_t, (int, float)):
        return "%s\n%s同流水号之前已出现过" % (RECEIPT_DUP_LINE, RECEIPT_INDENT)
    prev_dt = datetime.fromtimestamp(prev_t, fr.BEIJING)
    if isinstance(mail_ts, (int, float)):
        cur_year = datetime.fromtimestamp(mail_ts, fr.BEIJING).year
    else:
        cur_year = datetime.now(fr.BEIJING).year
    fmt = "%m-%d %H:%M" if prev_dt.year == cur_year else "%Y-%m-%d %H:%M"
    return "%s\n%s上次出现：%s（同流水号）" % (RECEIPT_DUP_LINE, RECEIPT_INDENT, prev_dt.strftime(fmt))


def _rc_merge_titles(lines):
    """v35：相邻的同类提醒（如多条「回单内容不一致」）合并为一个短标题，下面每条明细各占一行并缩进。"""
    out = []
    for ln in lines:
        if out and "\n" in ln and "\n" in out[-1]:
            t_prev, d_prev = out[-1].split("\n", 1)
            t_cur, d_cur = ln.split("\n", 1)
            if t_prev == t_cur == RECEIPT_INCONS_LINE:
                have = d_prev.split("\n")
                add = [d for d in d_cur.split("\n") if d not in have]
                if add:
                    out[-1] = out[-1] + "\n" + "\n".join(add)
                continue
        if ln not in out:
            out.append(ln)
    return out


def _rc_history_check(serial, email_id, mail_ts, amount, payer, payee, record=True):
    """查重并记录。返回提醒行列表。只保存哈希。"""
    sh = _rc_hash("serial|" + serial)
    eh = _rc_hash("mail|" + email_id)
    fh = {"a": _rc_hash("amt|%d" % amount) if amount is not None else "",
          "p": _rc_hash("payer|" + payer) if payer else "",
          "r": _rc_hash("payee|" + payee) if payee else ""}
    result = {"lines": []}

    def upd(st):
        hist = st.get(RECEIPT_HIST_KEY)
        if not isinstance(hist, dict):
            hist = {}
        occ = hist.get(sh)
        if not isinstance(occ, list):
            occ = []
        occ = [o for o in occ if isinstance(o, dict) and o.get("e")]
        mine = [o for o in occ if o.get("e") == eh]
        others = [o for o in occ if o.get("e") != eh]
        # 「之前」：邮件时间更早；时间相同或缺失时按记录先后
        earlier = []
        for o in others:
            ot = o.get("t")
            if mail_ts is not None and isinstance(ot, (int, float)):
                if ot < mail_ts or (ot == mail_ts and not mine):
                    earlier.append(o)
                elif ot == mail_ts and mine and o.get("s", 0) < mine[0].get("s", 0):
                    earlier.append(o)
            elif not mine:
                earlier.append(o)
            elif o.get("s", 0) < mine[0].get("s", 0):
                earlier.append(o)
        if earlier:
            prev = max(earlier, key=lambda o: (o.get("t") or 0, o.get("s", 0)))
            pt = prev.get("t")
            result["lines"].append(_rc_dup_line(pt, mail_ts))
            diffs = []
            for k, label in (("a", "金额"), ("p", "付款方"), ("r", "收款方")):
                if fh[k] and prev.get(k) and fh[k] != prev.get(k):
                    diffs.append(label)
            if diffs:
                result["lines"].append("%s\n%s%s与上次不同" % (RECEIPT_DUP_DIFF_LINE, RECEIPT_INDENT, "、".join(diffs)))
        if record and not mine:
            seq = 1 + max([int(o.get("s", 0) or 0) for o in occ] + [int(hist.get("_seq", 0) or 0)])
            hist["_seq"] = seq
            ent = {"e": eh, "t": mail_ts, "s": seq}
            ent.update(fh)
            occ.append(ent)
            hist[sh] = occ[-RECEIPT_MAX_OCC:]
            keys = [k for k in hist if k != "_seq"]
            if len(keys) > RECEIPT_MAX_SERIALS:
                keys.sort(key=lambda k: max([o.get("s", 0) for o in hist[k] if isinstance(o, dict)] or [0]))
                for k in keys[:len(keys) - RECEIPT_MAX_SERIALS]:
                    hist.pop(k, None)
            st[RECEIPT_HIST_KEY] = hist
        elif record and sh not in hist:
            pass

    try:
        update_state(upd)
    except Exception as e:
        log("提示：回单查重记录出错（%s）" % type(e).__name__)
    return result["lines"]


def receipt_reminders(msg, raw, uid=None):
    """v33：返回这封邮件要显示的回单提醒行（没有则空列表）。"""
    try:
        return _receipt_reminders(msg, raw, uid)
    except Exception as e:
        log("提示：回单检查出错（%s）" % type(e).__name__)
        return []


def _receipt_reminders(msg, raw, uid=None):
    subj, body = _rc_mail_texts(msg)
    try:
        names = _all_attachment_names(msg)
    except Exception:
        names = []
    pdfs = _rc_mail_pdfs(msg)
    reads = []
    for fn, payload in pdfs:
        if not payload:
            reads.append((fn, "", False, False))
            continue
        try:
            t, ocr, got = _rc_pdf_read(payload)
        except Exception:
            t, ocr, got = "", False, False
        reads.append((fn, t, ocr, got))
    try:
        stmt = is_statement_mail(msg)
    except Exception:
        stmt = False
    hint_blob = subj + "\n" + body + "\n" + "\n".join(names or []) + "\n" + "\n".join(fn or "" for fn, _p in pdfs)
    hint_receipt = _rc_is_receipt_text(hint_blob) or "回单" in re.sub(r"\s+", "", hint_blob)
    receipt_pdfs = [x for x in reads if _rc_is_receipt_text(x[1])]
    if stmt and not receipt_pdfs and "电子回单" not in re.sub(r"\s+", "", hint_blob):
        return []
    if not receipt_pdfs and not hint_receipt:
        return []
    lines = []
    if not receipt_pdfs:
        return [RECEIPT_NO_SERIAL_LINE]
    dt = mail_datetime_bj(msg.get("Date"), INTERNALDATES.get(uid) if uid is not None else None)
    mail_ts = int(dt.timestamp()) if dt else None
    email_id = hashlib.sha256(raw or b"").hexdigest()
    mtext = subj + "\n" + body
    multi = len(receipt_pdfs) > 1
    any_serial = False
    for fn, text, ocr, got in receipt_pdfs:
        r = _rc_analyze_pdf(text, ocr)
        prefix = ""
        lines_r = list(r.notes)
        n2, u2 = _rc_compare_mail(r, mtext, multi)
        lines_r += n2
        uns = list(r.unsure) + u2
        if r.serial:
            any_serial = True
            lines_r += _rc_history_check(r.serial, email_id + ("|" + r.serial if multi else ""), mail_ts,
                                         r.amount, r.payer, r.payee)
        elif ocr:
            lines_r.append("❔ 未能确认交易流水号\n\u3000无法核对是否重复")
        else:
            lines_r.append(RECEIPT_NO_SERIAL_LINE)
        if uns:
            lines_r.append("%s\n%s%s识别不清" % (RECEIPT_UNSURE_LINE, RECEIPT_INDENT, "、".join(dict.fromkeys(uns))))
        for ln in lines_r:
            if ln not in lines:
                lines.append(ln)
    return _rc_merge_titles(lines)


def send_recent_mail(tg, chat_id, idx, raw, img_dir, tess, lang, uid=None):
    """v20 方案 B：一封邮件尽量只占一个气泡——有可发送的附件（或图片）时，把邮件信息放进第 1 个附件/图片的说明里；
    否则（没有附件、第 1 个附件过大/为空、说明超过 1024）先发文字消息，再照常发附件。
    返回 (邮件信息是否发送成功, 发出的图片数, 验证结果)。"""
    msg = email.message_from_bytes(raw)
    try:
        verdict, vdetail = fr.judge_sender(msg, raw)
    except Exception as e:
        verdict, vdetail = "未验证", "说明：验证过程出错：" + type(e).__name__
    reason = fr.short_reason(verdict, vdetail)
    top, subj, quote = plan_b_text(msg, raw, uid, verdict, reason)
    text = top
    payer_res = payer_results_for_mail(msg, tess, lang)
    matched = [k for k, st, ln in payer_res if st == "相符"]
    other_hit = False
    if not matched:
        try:
            other_hit = payer_found_elsewhere(msg)
        except Exception:
            other_hit = False
        if other_hit:
            # v19：主题/正文/附件名/ZIP 命中，按一封「相符」计入汇总（不记录名字或内容）
            PAYER_COUNTS["相符"] = PAYER_COUNTS.get("相符", 0) + 1
    # v26：验证结果不是「官方」（可疑 / 未验证）时，在折叠块之外、紧跟主题显示一行提醒
    if verdict != "官方":
        text += "\n" + SPOOF_LINE
    # v24：交易流水证明（非电子回单）提醒，紧跟主题，位于折叠块之外
    try:
        stmt = is_statement_mail(msg)
    except Exception:
        stmt = False
    if stmt:
        text += "\n" + STATEMENT_LINE
    if matched or other_hit:
        pl = payer_match_line()
        if pl not in text:
            text += "\n" + pl
    # v33：回单重复 / 内容一致性提醒，紧跟主题，位于折叠块之外
    for _rl in receipt_reminders(msg, raw, uid):
        text += "\n" + _rl
    # v22：折叠详情放在最后，付款方提醒（如有）留在折叠块之外
    text += "\n" + quote
    quote_start = len(text) - len(quote)

    # 预先判断第 1 个会被发出的媒体：图片在前，非图片附件在后（与 v19 顺序一致）
    imgs = extract_images(msg, idx, img_dir)
    atts = extract_attachments(msg)
    first_kind = None
    if imgs:
        first_kind = "photo"
    else:
        for fn, payload in atts:
            if payload and len(payload) <= DOC_LIMIT:
                first_kind = "doc"
                break
            first_kind = "skip"  # 第 1 个附件过大或为空：退回文字消息
            break
    # v32：完全没有图片、也没有任何附件的邮件，把正文放进折叠块（4 行信息之后，空一行）
    if not imgs and not atts:
        try:
            body = extract_plain_body(msg)
        except Exception:
            body = ""
        if body:
            cand = text + "\n\n" + body
            if u16len(cand) <= fr.TG_MSG_LIMIT:
                text = cand
    ents = plan_b_entities(text, subj, quote_start)
    merge = first_kind in ("photo", "doc") and u16len(text) <= fr.TG_CAPTION_LIMIT

    fb_info = {"text": text, "entities": ents}

    if not merge:
        if not _v20_send_text(tg, chat_id, text, ents):
            return False, 0, verdict
    _mark = getattr(tg, "mark_head_done", None)  # v14：录制时标记「正文」已结束（之后的失败不影响整封邮件的成败）
    if _mark and not merge:
        _mark()
    inline_ids = set()
    photos = 0
    photo_carried = False
    for j, (path, ctype, fn, size, part) in enumerate(imgs, 1):
        ocr = ""
        if tess:
            t = fr.ocr(tess, path, lang)
            if t and not t.startswith("[识别失败"):
                ocr = t
        if id(part) in inline_ids:
            if ocr:
                tg_send_text_kb(tg, chat_id, "🔎 第 %d 封内嵌图片 %d 的识别文字：\n%s" % (idx, j, ocr))
            continue
        head = "🖼 来自第 %d 封邮件的图片 %d：%s" % (idx, j, fn or "(内嵌图片)")
        caption = head + (("\n识别文字：\n" + ocr) if ocr else "")
        extra = ""
        if len(caption) > fr.TG_CAPTION_LIMIT:
            caption = head
            extra = ("第 %d 封 图片 %d 的识别文字：\n" % (idx, j)) + ocr if ocr else ""
        carry = merge and first_kind == "photo" and not photo_carried
        if carry:
            caption = text
            photo_carried = True
            if ocr:
                extra = ("第 %d 封 图片 %d 的识别文字：\n" % (idx, j)) + ocr
        try:
            pdata = with_keyboard({"chat_id": chat_id, "caption": caption})
            if carry:
                pdata["caption_entities"] = json.dumps(ents, ensure_ascii=False)
            with open(path, "rb") as f:
                if carry:
                    _v20_call_carrier(tg, "sendPhoto", pdata, {"photo": (os.path.basename(path), f)}, 120, fb_info)
                else:
                    tg.call("sendPhoto", pdata, files={"photo": (os.path.basename(path), f)}, timeout=120)
            photos += 1
        except fr.TGError:
            pass
        if extra:
            tg_send_text_kb(tg, chat_id, extra)
    if _mark and merge and first_kind == "photo":
        _mark()
    send_attachments(tg, chat_id, idx, msg, payer_res,
                     merge={"caption": text, "entities": ents, "fallback": fb_info}
                     if (merge and first_kind == "doc") else None)
    if _mark and merge and first_kind == "doc":
        _mark()
    return True, photos, verdict


def classify_command(text):
    t = (text or "").strip()
    if t == BUTTON_TEXT or t == "最近5封":
        return "recent"
    if t == SWITCH_TEXT or t == "切换邮箱" or t.split("@", 1)[0].lower() == "/switch":
        return "switch"
    first = t.split()[0] if t.split() else ""
    cmd = first.split("@", 1)[0].lower()
    if cmd == "/recent":
        return "recent"
    if cmd == "/start":
        return "start"
    if cmd == "/users":
        return "users"
    if t == USERS_BUTTON_TEXT or t == "用户管理":
        return "users"
    if cmd == "/find":
        return "find"
    if cmd == "/stopfind":
        return "stopfind"
    return None


# ---------------- v16/v17：/find 关键词 ----------------
FIND_USAGE = "用法：/find 关键词（例如：/find 支付宝）"


def find_keyword(text):
    """从「/find 关键词」或「/find@机器人名 关键词」中取出关键词（去掉首尾空白）。"""
    t = (text or "").strip()
    parts = t.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def _find_body_texts(msg):
    """邮件正文（纯文本和 HTML 转成的文字）。"""
    import html as htmlmod
    out = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        if ctype not in ("text/plain", "text/html") or disp == "attachment" or part.get_filename():
            continue
        try:
            t = _decode_part(part)
        except Exception:
            continue
        if ctype == "text/html":
            t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", t)
            t = re.sub(r"(?s)<[^>]+>", " ", t)
            t = htmlmod.unescape(t)
        out.append(t)
    return out


def _find_pdf_texts(msg):
    """PDF 附件里的文字（只用 pdftotext 取文字层；v18：扫描时不做 OCR、不渲染页面）。"""
    out = []
    tess = lang = None
    for fn, payload in extract_attachments(msg):
        if not is_pdf(fn, payload) or not payload or len(payload) > DOC_LIMIT:
            continue
        if tess is None and lang is None:
            tess, lang = ocr_conf()
        fd, path = tempfile.mkstemp(suffix=".pdf", prefix="find_")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
            texts, _err = pdf_texts(path, None, None, allow_ocr=False)
            out.extend(texts)
        except Exception:
            pass
        finally:
            try:
                os.remove(path)
            except Exception:
                pass
    return out


def mail_contains_keyword(raw, keyword):
    """关键词（不分大小写）是否出现在主题、寄件人、正文或 PDF 附件文字里。"""
    kw = keyword.casefold()
    try:
        msg = email.message_from_bytes(raw)
    except Exception:
        return False
    try:
        fields = [fr.dec(msg.get("Subject")) or "", fr.fmt_from(msg.get("From")) or ""]
    except Exception:
        fields = []
    for t in fields:
        if kw in t.casefold():
            return True
    try:
        for t in _find_body_texts(msg):
            if kw in t.casefold():
                return True
    except Exception:
        pass
    try:
        for t in _find_pdf_texts(msg):
            if kw in t.casefold():
                return True
    except Exception:
        pass
    return False



# ---------------- v17：/find 全信箱扫描（可跨轮接续）+ /stopfind ----------------
# /find 关键词：从最新往最旧扫描当前邮箱收件箱里的全部邮件，不限 50 封、不限 5 封；找到一封立刻发给该用户。
# 快速筛选（全程只读：EXAMINE + BODY.PEEK，不使用 STORE）：
#   每批 50 个 UID，只取 BODYSTRUCTURE、RFC822.SIZE 和主题/寄件人（BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)]）。
#   1) 主题或寄件人含关键词            -> 取全文发送；
#   2) BODYSTRUCTURE 显示有 PDF 附件    -> 取全文，检查正文和 PDF 文字（含 OCR）；
#   3) 邮箱服务器支持 UID SEARCH TEXT   -> 只对服务器命中的 UID 取全文核对；没命中、没 PDF、标题不含关键词的直接跳过；
#   4) 服务器不支持全文搜索时          -> 没 PDF 的邮件，按 BODYSTRUCTURE 只取正文部分（text/plain、text/html、
#      message/rfc822 内嵌邮件）的内容来检查，跳过视频、压缩包、图片等非 PDF 附件；没有正文部分时取全文。
#      BODYSTRUCTURE 无法解析时，保守地取全文检查。
# 进度按用户保存在状态文件 find_jobs 里：只记邮箱编号、UIDVALIDITY、关键词、cursor_uid（目前查到的最小 UID）、
# 总数、已查数、找到数、任务编号。本轮结束前暂停并保存，下一轮启动时自动接着往下查。

FIND_BATCH = 20            # v18：小批量，单次回应大小有上限
FIND_PAUSE_MARGIN = 25.0   # v18：本轮结束前至少留 25 秒给保存进度和接力
FIND_PROGRESS_EVERY = 50   # v18：每查 50 封
FIND_PROGRESS_SECONDS = 20.0  # 或每 20 秒，更新一次进度消息
RUN_DEADLINE = {"t": None}  # 本轮结束时刻（time.monotonic）
FIND_JOBS_LOCK = threading.RLock()
FIND_ACTIVE = {}        # chat -> {"token", "cancel": Event, "gen", "checked", "found", "total"}
FIND_THREADS = {}       # chat -> Thread
FIND_STOP = threading.Event()
_FIND_GEN = {"n": 0}


def _find_send_progress(tg, chat, text):
    """发送开始扫描的消息，返回 message_id（失败返回 None）。"""
    try:
        data = with_keyboard({"chat_id": chat, "text": text})
        res = tg.call("sendMessage", data)
        if isinstance(res, dict) and res.get("message_id") is not None:
            return res.get("message_id")
    except Exception:
        pass
    return None


def _find_time_up():
    """v18：本轮该收尾了（主循环结束，或距离结束不足 FIND_PAUSE_MARGIN 秒）。"""
    if FIND_STOP.is_set():
        return True
    d = RUN_DEADLINE.get("t")
    return d is not None and (d - time.monotonic()) <= _find_margin()


def _find_margin():
    rs = RUN_DEADLINE.get("secs") or 270
    return FIND_PAUSE_MARGIN if rs >= 120 else max(2.0, rs * 0.2)


def _find_wait(wait):
    """v18：查找任务等待邮箱的时间不超过距离暂停点的剩余时间，避免拖过本轮结束。"""
    d = RUN_DEADLINE.get("t")
    if d is None:
        return wait
    left = d - time.monotonic() - _find_margin()
    return max(1.0, min(float(wait), left))


def _find_jobs(st):
    j = (st or {}).get("find_jobs")
    return j if isinstance(j, dict) else {}


def _save_find_job(chat, token, job):
    """保存进度；只有状态里仍是同一个任务（token 相同）时才写，避免覆盖新任务或复活已停止的任务。"""
    ok = {"v": False}

    def _f(st):
        jobs = dict(_find_jobs(st))
        cur = jobs.get(str(chat))
        if isinstance(cur, dict) and cur.get("token") == token:
            jobs[str(chat)] = job
            st["find_jobs"] = jobs
            ok["v"] = True
    update_state(_f)
    return ok["v"]


def _remove_find_job(chat, token=None):
    def _f(st):
        jobs = dict(_find_jobs(st))
        cur = jobs.get(str(chat))
        if cur is not None and (token is None or (isinstance(cur, dict) and cur.get("token") == token)):
            jobs.pop(str(chat), None)
            st["find_jobs"] = jobs
    update_state(_f)


def _is_authorized_chat(chat):
    s = str(chat)
    return s == owner_id() or s in authorized_ids(load_state())


def _account_by_key(key):
    for e, c in ACCOUNTS:
        if account_key(e) == key:
            return (e, c)
    return None


# ----- BODYSTRUCTURE 解析 -----
def _bs_parse(s):
    """把 BODYSTRUCTURE 的 S 表达式解析成嵌套列表（字符串保留为 str，NIL 为 None）。失败返回 None。"""
    i = s.find("(")
    if i < 0:
        return None
    pos = [i]

    def val():
        while pos[0] < len(s) and s[pos[0]] == " ":
            pos[0] += 1
        if pos[0] >= len(s):
            raise ValueError
        ch = s[pos[0]]
        if ch == "(":
            pos[0] += 1
            out = []
            guard = 0
            while True:
                guard += 1
                if guard > len(s) + 2:
                    raise ValueError
                while pos[0] < len(s) and s[pos[0]] == " ":
                    pos[0] += 1
                if pos[0] >= len(s):
                    raise ValueError
                if s[pos[0]] == ")":
                    pos[0] += 1
                    return out
                out.append(val())
        if ch == '"':
            pos[0] += 1
            buf = []
            while pos[0] < len(s) and s[pos[0]] != '"':
                if s[pos[0]] == "\\" and pos[0] + 1 < len(s):
                    pos[0] += 1
                buf.append(s[pos[0]])
                pos[0] += 1
            pos[0] += 1
            return "".join(buf)
        if ch == "{":  # 字面量形式的字符串
            j = s.find("}", pos[0])
            n = int(s[pos[0] + 1:j])
            nl = s.find("\n", j)
            if nl < 0 or n < 0:
                raise ValueError  # v18：字面量被截断（内容在另一个片段里），不能跳转，否则可能倒退造成死循环
            k = nl + 1
            if k + n > len(s):
                raise ValueError
            pos[0] = k + n
            return s[k:k + n]
        j = pos[0]
        while j < len(s) and s[j] not in " ()":
            j += 1
        tok = s[pos[0]:j]
        pos[0] = j
        return None if tok.upper() == "NIL" else tok

    try:
        v = val()
        return v if isinstance(v, list) else None
    except Exception:
        return None


def _bs_params(lst):
    d = {}
    if isinstance(lst, list):
        for k in range(0, len(lst) - 1, 2):
            if isinstance(lst[k], str) and isinstance(lst[k + 1], str):
                d[lst[k].upper()] = lst[k + 1]
    return d


def _bs_dec(v):
    if not isinstance(v, str):
        return ""
    try:
        return fr.dec(v) or v
    except Exception:
        return v


def _bs_walk(node, section, top_single, out):
    """遍历结构，out 收集 (section, 类型, 子类型, 是否附件, 文件名, 编码)。"""
    if not isinstance(node, list) or not node:
        return
    if isinstance(node[0], list):  # multipart
        n = 0
        for child in node:
            if not isinstance(child, list):
                break
            n += 1
            sec = str(n) if section is None else "%s.%d" % (section, n)
            _bs_walk(child, sec, False, out)
        return
    typ = (node[0] or "").upper() if isinstance(node[0], str) else ""
    sub = (node[1] or "").upper() if len(node) > 1 and isinstance(node[1], str) else ""
    params = _bs_params(node[2]) if len(node) > 2 else {}
    enc = (node[5] or "").upper() if len(node) > 5 and isinstance(node[5], str) else ""
    names = [params.get("NAME", ""), params.get("NAME*", "")]
    disp_att = False
    idx = 8 if typ == "TEXT" else 7
    if typ == "MESSAGE" and sub == "RFC822":
        idx = 10
    if len(node) > idx and isinstance(node[idx], list) and node[idx]:
        d = node[idx]
        disp_att = isinstance(d[0], str) and d[0].upper() == "ATTACHMENT"
        dp = _bs_params(d[1]) if len(d) > 1 else {}
        names += [dp.get("FILENAME", ""), dp.get("FILENAME*", "")]
    elif len(node) > idx and isinstance(node[idx], str):
        disp_att = node[idx].upper() == "ATTACHMENT"
    fn = " ".join(_bs_dec(x) for x in names if x)
    sec = "1" if (section is None and top_single) else (section or "1")
    out.append((sec, typ, sub, disp_att, fn, enc))
    if typ == "MESSAGE" and sub == "RFC822" and len(node) > 8 and isinstance(node[8], list):
        _bs_walk(node[8], sec, True, out)


def bs_analyze(bs_text):
    """返回 (能否解析, 是否有 PDF, [(正文部分 section, 编码)])。"""
    node = _bs_parse(bs_text or "")
    if node is None:
        return False, False, []
    parts = []
    _bs_walk(node, None, True, parts)
    has_pdf = any(sub == "PDF" or re.search(r"\.pdf\b", fn, re.I) for _s, _t, sub, _a, fn, _e in parts)
    if not has_pdf and re.search(r"\.pdf\b", _bs_dec(bs_text or ""), re.I):
        has_pdf = True
    body = []
    for sec, typ, sub, att, fn, enc in parts:
        if typ == "TEXT" and sub in ("PLAIN", "HTML") and not att and not fn:
            body.append((sec, enc))
    return True, has_pdf, body


def _decode_transfer(data, enc):
    try:
        if enc == "BASE64":
            import base64
            return base64.b64decode(re.sub(rb"\s+", b"", data), validate=False)
        if enc == "QUOTED-PRINTABLE":
            import quopri
            return quopri.decodestring(data)
    except Exception:
        pass
    return data


def _fetch_items(data):
    """把 UID FETCH 的返回整理成 [(描述字节, 字面量字节或 None)]。"""
    out = []
    for p in data or []:
        if isinstance(p, tuple):
            out.append((p[0] or b"", p[1] if isinstance(p[1], bytes) else None))
        elif isinstance(p, bytes):
            out.append((p, None))
    return out


def _bs_quote_literal(lit):
    """把 BODYSTRUCTURE 里以字面量形式返回的字符串还原成带引号的字符串。"""
    t = lit.decode("utf-8", "replace").replace("\r", " ").replace("\n", " ")
    t = t.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + t + '"'


def _assemble_screening(data):
    """v18：imaplib 遇到字面量会把一封邮件的 FETCH 回应拆成多个片段：
        (描述…{n}, 字面量内容), (后续描述, 字面量), …, b')'
    163 对中文附件名可能使用字面量。v17 只取了第一个片段，BODYSTRUCTURE 被截断在 {n}，
    解析时可能倒退并陷入死循环、内存不断增长直到进程被系统杀掉。
    这里把同一封邮件的所有片段拼回完整的 BODYSTRUCTURE，并区分 BODYSTRUCTURE 里的字面量
    和最后的主题/寄件人字面量。返回 {uid: {"bs": str, "size": int, "hdr": bytes}}。"""
    groups = []
    cur = None
    for p in data or []:
        if isinstance(p, tuple):
            desc = p[0] or b""
            lit = p[1] if isinstance(p[1], bytes) else b""
        elif isinstance(p, bytes):
            desc, lit = p, None
        else:
            continue
        starts_new = re.match(rb"\s*\*?\s*\d+\s+(\(|FETCH)", desc) is not None
        if cur is None or (starts_new and cur and any(True for _ in cur)):
            # 新的一封邮件：描述以序号开头，且当前组已经结束（上一段以 ) 结尾或刚开始）
            if cur is None or _group_closed(cur):
                cur = []
                groups.append(cur)
        cur.append((desc, lit))
    res = {}
    for g in groups:
        pieces = []
        hdr = b""
        for desc, lit in g:
            d = desc.decode("latin-1")
            pieces.append(d)
            if lit is None:
                continue
            tail = d.rstrip()
            is_header = re.search(r"HEADER(\.FIELDS[^\]]*)?\]\s*\{\d+\+?\}$", tail, re.I) is not None
            if is_header:
                hdr = lit
                continue
            m = re.search(r"\{\d+\+?\}\s*$", pieces[-1])
            if m:
                pieces[-1] = pieces[-1][:m.start()]
            pieces.append(_bs_quote_literal(lit))
        text = "".join(pieces)
        m = re.search(r"UID (\d+)", text)
        if not m:
            continue
        uid = int(m.group(1))
        ent = res.setdefault(uid, {"bs": "", "size": 0, "hdr": b""})
        sm = re.search(r"RFC822\.SIZE (\d+)", text)
        if sm:
            ent["size"] = int(sm.group(1))
        k = text.upper().find("BODYSTRUCTURE ")
        if k >= 0:
            bs = text[k + len("BODYSTRUCTURE "):]
            hm = re.search(r"\sBODY\[(HEADER|HEADER\.FIELDS)", bs, re.I)
            if hm:
                bs = bs[:hm.start()]
            ent["bs"] = bs.strip()
        if hdr:
            ent["hdr"] = hdr
    return res


def _group_closed(cur):
    desc, lit = cur[-1]
    return lit is None and desc.strip() in (b")", b"")


def find_fetch_screening(M, uids):
    """一批 UID 的筛选信息：{uid: {"bs": str, "size": int, "hdr": bytes}}。只读。"""
    uidset = ",".join(str(u) for u in uids)
    typ, data = M.uid("FETCH", uidset, "(UID RFC822.SIZE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])")
    if typ != "OK":
        raise imaplib.IMAP4.error("fetch screening")
    try:
        return _assemble_screening(data)
    finally:
        del data


def find_fetch_sections(M, uid, sections):
    """只取指定正文部分（BODY.PEEK[section]），返回拼接的原始字节。"""
    items = " ".join("BODY.PEEK[%s]" % s for s, _e in sections)
    typ, data = M.uid("FETCH", str(uid), "(%s)" % items)
    if typ != "OK":
        raise imaplib.IMAP4.error("fetch sections")
    blobs = []
    lits = [lit for _d, lit in _fetch_items(data) if lit is not None]
    for (sec, enc), lit in zip(sections, lits):
        blobs.append(_decode_transfer(lit, enc))
    return b"\n".join(blobs)


def find_server_search(M, keyword):
    """尝试服务器全文搜索 UID SEARCH CHARSET UTF-8 TEXT <关键词>。返回 UID 集合；不支持或出错返回 None。"""
    try:
        kw = keyword.encode("utf-8")
        if b'"' in kw or b"\\" in kw or b"\r" in kw or b"\n" in kw:
            quoted = None
        else:
            quoted = b'"' + kw + b'"'
        if quoted is not None and kw.isascii():
            typ, data = M.uid("SEARCH", "CHARSET", "UTF-8", "TEXT", quoted.decode("ascii"))
        else:
            M.literal = kw
            typ, data = M.uid("SEARCH", "CHARSET", "UTF-8", "TEXT", None)
        if typ != "OK":
            return None
        blob = b" ".join(x for x in (data or []) if isinstance(x, bytes))
        return set(int(x) for x in blob.split() if x.isdigit())
    except _CONN_ERRORS:
        raise
    except Exception:
        return None


def _text_contains(blob, keyword):
    kw = keyword.casefold()
    import html as htmlmod
    cands = []
    raw_txt = None
    for cs in ("utf-8", "gb18030", "latin-1"):
        try:
            raw_txt = blob.decode(cs)
            break
        except Exception:
            continue
    if raw_txt:
        t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw_txt)
        t = re.sub(r"(?s)<[^>]+>", " ", t)
        cands.append(htmlmod.unescape(t))
        cands.append(raw_txt)
    for cs in ("utf-8", "gb18030", "latin-1"):
        try:
            cands.append(blob.decode(cs))
            break
        except Exception:
            continue
    return any(kw in (t or "").casefold() for t in cands)


def _header_contains(hdr, keyword):
    kw = keyword.casefold()
    try:
        msg = email.message_from_bytes(hdr)
        fields = [fr.dec(msg.get("Subject")) or "", fr.fmt_from(msg.get("From")) or "", str(msg.get("From") or "")]
    except Exception:
        fields = [hdr.decode("utf-8", "replace")]
    return any(kw in t.casefold() for t in fields)


class _FindCtl:
    """一个查找任务的运行控制。"""

    def __init__(self, chat, token):
        self.chat = str(chat)
        self.token = token
        self.cancel = threading.Event()
        self.dead = False   # 任务被替换或状态里已被删除

    def cancelled(self):
        return self.cancel.is_set() or self.dead


def _find_worker(bot, chat, ctl, announce):
    try:
        _find_worker_inner(bot, chat, ctl, announce)
    except Exception as e:  # noqa: BLE001
        log("错误：查找任务出错（%s）" % type(e).__name__)
    finally:
        with FIND_JOBS_LOCK:
            a = FIND_ACTIVE.get(str(chat))
            if a is not None and a.get("token") == ctl.token:
                FIND_ACTIVE.pop(str(chat), None)
            if FIND_THREADS.get(str(chat)) is threading.current_thread():
                FIND_THREADS.pop(str(chat), None)


def bs_deep_info(bs_text):
    """v19 第二阶段用：返回 [能否解析, [[PDF 部分 section, 编码]], [[ZIP 部分 section, 编码]], [[正文部分 section, 编码]]]。"""
    node = _bs_parse(bs_text or "")
    if node is None:
        return [False, [], [], []]
    parts = []
    try:
        _bs_walk(node, None, True, parts)
    except Exception:
        return [False, [], [], []]
    pdfs, zips, body = [], [], []
    for sec, typ, sub, att, fn, enc in parts:
        is_pdf = sub == "PDF" or bool(re.search(r"\.pdf\b", fn or "", re.I))
        is_zip = (typ == "APPLICATION" and sub in ("ZIP", "X-ZIP-COMPRESSED", "X-ZIP")) or bool(re.search(r"\.zip\b", fn or "", re.I))
        if is_pdf:
            pdfs.append([sec, enc])
        elif is_zip:
            zips.append([sec, enc])
        elif typ == "TEXT" and sub in ("PLAIN", "HTML") and not att and not fn:
            body.append([sec, enc])
    if not pdfs and re.search(r"\.pdf\b", _bs_dec(bs_text or ""), re.I):
        return [False, [], [], body]  # 看得到 PDF 但定位不到部分：保守地取全文
    return [True, pdfs, zips, body]


def find_fetch_parts(M, uid, sections):
    """v19：只取指定部分（BODY.PEEK[section]），返回 [(section, 解码传输编码后的字节)]。只读。"""
    if not sections:
        return []
    items = " ".join("BODY.PEEK[%s]" % s for s, _e in sections)
    typ, data = M.uid("FETCH", str(uid), "(%s)" % items)
    if typ != "OK":
        raise imaplib.IMAP4.error("fetch parts")
    lits = [lit for _d, lit in _fetch_items(data) if lit is not None]
    out = []
    for (sec, enc), lit in zip(sections, lits):
        out.append((sec, _decode_transfer(lit, enc)))
    return out


def _pdf_blob_contains_keyword(blob, keyword):
    """PDF 字节里的文字层是否含关键词（不做 OCR）。"""
    if not blob or blob[:5] != b"%PDF-" and b"%PDF-" not in blob[:1024]:
        if not blob:
            return False
    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="findpdf_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        texts, _err = pdf_texts(path, None, None, allow_ocr=False)
    except Exception:
        return False
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    kw = keyword.casefold()
    return any(kw in (t or "").casefold() for t in texts)


def _bs_collect_names(node, out, depth=0):
    if not isinstance(node, list) or depth > 50:
        return
    if node and isinstance(node[0], list):  # multipart：各子部分 + 自身参数
        for child in node:
            if isinstance(child, list):
                _bs_collect_names(child, out, depth + 1)
            else:
                break
        return
    if len(node) > 2 and isinstance(node[2], list):
        p = _bs_params(node[2])
        for k in ("NAME", "NAME*"):
            if p.get(k):
                out.append(_bs_dec(p[k]))
    for el in node[3:]:
        if isinstance(el, list) and el and isinstance(el[0], str) and el[0].upper() in ("ATTACHMENT", "INLINE"):
            if len(el) > 1:
                p = _bs_params(el[1])
                for k in ("FILENAME", "FILENAME*"):
                    if p.get(k):
                        out.append(_bs_dec(p[k]))
        elif isinstance(el, list) and el and isinstance(el[0], list):
            _bs_collect_names(el, out, depth + 1)  # message/rfc822 内嵌邮件


def bs_attachment_names(bs_text):
    """v19：BODYSTRUCTURE 里的附件文件名（解码后，含 NAME / FILENAME）。解析失败返回空列表。"""
    node = _bs_parse(bs_text or "")
    if node is None:
        return []
    out = []
    try:
        _bs_collect_names(node, out)
    except Exception:
        return out
    return [n for n in out if n]


def _stage1_contains(ent, keyword):
    """v19 第一阶段：只看主题、寄件人和附件文件名。"""
    if _header_contains(ent.get("hdr") or b"", keyword):
        return True
    kw = keyword.casefold()
    try:
        return any(kw in (n or "").casefold() for n in bs_attachment_names(ent.get("bs") or ""))
    except Exception:
        return False


def _zip_blob_contains(data, keyword, depth=0):
    """v19：ZIP 里的文件名或可读内容（文本类、PDF 文字层、内层 ZIP）是否含关键词。损坏、加密、超大都安全跳过。"""
    import zipfile
    if not data or len(data) > DOC_LIMIT:
        return False
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return False
    kw = keyword.casefold()
    try:
        infos = zf.infolist()
        budget = ZIP_MAX_TOTAL_BYTES
        checked = 0
        for info in infos:
            try:
                names = _zip_member_names(info)
                if any(kw in (n or "").casefold() for n in names):
                    return True
            except Exception:
                continue
            if checked >= ZIP_MAX_ENTRIES or budget <= 0:
                continue
            try:
                if info.is_dir() or (info.flag_bits & 0x1):
                    continue
                names_low = [n.lower() for n in names]
                is_text = any(n.endswith(_ZIP_TEXT_EXT) for n in names_low)
                is_pdfm = any(n.endswith(".pdf") for n in names_low)
                is_zipm = any(n.endswith(".zip") for n in names_low) and depth < ZIP_MAX_NESTED
                if not (is_text or is_pdfm or is_zipm):
                    continue
                if info.file_size > ZIP_MAX_MEMBER_BYTES or info.file_size > budget:
                    continue
                checked += 1
                with zf.open(info) as fh:
                    blob = fh.read(min(ZIP_MAX_MEMBER_BYTES, budget) + 1)
                if len(blob) > min(ZIP_MAX_MEMBER_BYTES, budget):
                    continue
                budget -= len(blob)
                if is_zipm and blob[:2] == b"PK":
                    if _zip_blob_contains(blob, keyword, depth + 1):
                        return True
                elif is_pdfm or blob[:5] == b"%PDF-":
                    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="findzip_")
                    try:
                        with os.fdopen(fd, "wb") as f:
                            f.write(blob)
                        texts, _err = pdf_texts(path, None, None, allow_ocr=False)
                    finally:
                        try:
                            os.remove(path)
                        except Exception:
                            pass
                    if any(kw in (t or "").casefold() for t in texts):
                        return True
                elif is_text:
                    t = _decode_zip_text(blob)
                    if kw in t.casefold() or _text_contains(blob, keyword):
                        return True
            except Exception:
                continue
        return False
    except Exception:
        return False
    finally:
        try:
            zf.close()
        except Exception:
            pass


def mail_zip_contains_keyword(raw, keyword):
    """v19：邮件里的 ZIP 附件（文件名或内容）是否含关键词。"""
    try:
        msg = email.message_from_bytes(raw)
        for _fn, payload in _zip_attachments(msg):
            if _zip_blob_contains(payload, keyword):
                return True
    except Exception:
        pass
    return False


def _bs_has_zip(bs_text):
    try:
        if any(re.search(r"\.zip\b", n or "", re.I) for n in bs_attachment_names(bs_text)):
            return True
        return bool(re.search(r'"(?:APPLICATION|application)"\s+"(?:ZIP|X-ZIP-COMPRESSED)"', bs_text or "", re.I))
    except Exception:
        return False


def _find_worker_inner(bot, chat, ctl, announce):
    """v19：两阶段查找。
    第一阶段（快扫）：只用 BODYSTRUCTURE + 主题/寄件人筛选，按主题、寄件人、附件文件名匹配，不下载不匹配邮件的正文和附件；
    第二阶段（静默深入）：对第一阶段没匹配的邮件检查正文和 PDF/ZIP 附件内容，跳过已发送的 UID；
    第二阶段跨轮暂停时不另发提示，只保存进度。"""
    chat = str(chat)
    tg = bot.tg
    job = _find_jobs(load_state()).get(chat)
    if not isinstance(job, dict) or job.get("token") != ctl.token:
        return
    if not _is_authorized_chat(chat):
        _remove_find_job(chat, ctl.token)
        log("查找：使用者已无权限，已清除查找任务")
        return
    account = _account_by_key(job.get("mailbox_key"))
    keyword = str(job.get("keyword") or "")
    if account is None or not keyword:
        _remove_find_job(chat, ctl.token)
        tg_send_text_kb(tg, chat, "⚠️ 查找的邮箱已不在列表中，查找已停止。")
        return
    addr = account[0]
    key = account_key(addr)
    sess = session_for(account)
    wait = env_int("REQUEST_WAIT_SECONDS", 45, 1)

    def _notice():
        tg_send_text_kb(tg, chat, "⏳ 正在重新连接邮箱（📮 %s），连上后会自动继续查找。" % addr)

    def _list(M):
        return uidvalidity(M), uid_search_all(M)

    ok, res = sess.run(_list, _find_wait(wait), _notice)
    job = dict(job)
    if not ok:
        if _find_time_up():
            return
        tg_send_text_kb(tg, chat, "⚠️ 暂时无法读取邮箱（📮 %s），查找会在下一轮接力时自动重试。" % addr)
        log("查找：读取邮箱失败，留待下一轮")
        return
    uv, all_uids = res
    restarted = False
    if str(job.get("uidvalidity") or "") != str(uv):
        if job.get("cursor_uid") is not None or int(job.get("checked") or 0) > 0 or job.get("phase") == "deep":
            restarted = True
        job.update({"uidvalidity": str(uv), "cursor_uid": None, "checked": 0, "found": 0, "total": len(all_uids),
                    "phase": "fast", "matched_uids": [], "deep_cursor_uid": None, "deep_checked": 0, "deep_meta": {}})
        if not _save_find_job(chat, ctl.token, job):
            return
    if restarted:
        tg_send_text_kb(tg, chat, "⚠️ 邮箱内容有变动，之前的查找进度已失效，将从头重新扫描全部邮件。")
    # 兼容旧版（v17/v18）保存的任务：没有 phase / matched_uids 时按第一阶段继续
    phase = "deep" if job.get("phase") == "deep" else "fast"
    legacy_above = None
    if "phase" not in job and job.get("cursor_uid") is not None:
        # 旧版（v17/v18）任务：cursor_uid 以上（更新）的邮件已经完整检查并发送过，第二阶段不再碰它们
        try:
            legacy_above = int(job.get("cursor_uid"))
        except Exception:
            legacy_above = None
    elif job.get("legacy_above") is not None:
        try:
            legacy_above = int(job.get("legacy_above"))
        except Exception:
            legacy_above = None
    try:
        matched_uids = set(int(x) for x in (job.get("matched_uids") or []))
    except Exception:
        matched_uids = set()
    cursor = job.get("cursor_uid")
    deep_cursor = job.get("deep_cursor_uid")
    checked = int(job.get("checked") or 0)
    deep_checked = int(job.get("deep_checked") or 0)
    found = int(job.get("found") or 0)
    total = int(job.get("total") or 0) or len(all_uids)
    with FIND_JOBS_LOCK:
        a = FIND_ACTIVE.get(chat)
        if a is not None and a.get("token") == ctl.token:
            a.update({"checked": checked, "found": found, "total": total})
    deep_meta = job.get("deep_meta")
    if not isinstance(deep_meta, dict):
        deep_meta = {}
    progress_mid = job.get("progress_mid")
    if announce and not ctl.cancelled():
        progress_mid = _find_send_progress(tg, chat, "🔍 开始扫描当前邮箱（%s）全部 %d 封邮件，查找「%s」…（中途可发 /stopfind 停止）"
                                           % (addr, total, keyword))
        if progress_mid is not None:
            job["progress_mid"] = progress_mid
            _save_find_job(chat, ctl.token, job)
    prog = {"checked": checked, "t": time.monotonic()}

    def _edit_progress(text):
        if progress_mid is None or ctl.cancelled():
            return
        try:
            tg.call("editMessageText", with_keyboard({"chat_id": chat, "message_id": progress_mid, "text": text}))
        except Exception:
            pass

    def _progress(force=False):
        """v18：定期更新开始扫描那条消息，显示实时进度（第一阶段）。"""
        if progress_mid is None or ctl.cancelled():
            return
        if not force and checked - prog["checked"] < FIND_PROGRESS_EVERY and time.monotonic() - prog["t"] < FIND_PROGRESS_SECONDS:
            return
        if not force and checked == prog["checked"]:
            return
        prog["checked"] = checked
        prog["t"] = time.monotonic()
        _edit_progress("🔍 查找「%s」：已查 %d / %d 封，找到 %d 封…（中途可发 /stopfind 停止）" % (keyword, checked, total, found))

    def _state_alive():
        cur = _find_jobs(load_state()).get(chat)
        return isinstance(cur, dict) and cur.get("token") == ctl.token

    def _save_progress():
        j = dict(job)
        j.update({"cursor_uid": cursor, "checked": checked, "found": found, "total": total, "phase": phase,
                  "matched_uids": sorted(matched_uids), "deep_cursor_uid": deep_cursor, "deep_checked": deep_checked,
                  "deep_meta": deep_meta, "legacy_above": legacy_above})
        job.update(j)
        return _save_find_job(chat, ctl.token, j)

    def _send_match(uid, raw, idx):
        rend = render_mail(addr, idx, raw, uid)  # v18：只对命中的邮件做完整渲染，且不放进渲染缓存
        try:
            play_ops(tg, chat, rend)
        finally:
            del rend

    paused = False
    stop_all = False  # 取消 / 任务被替换

    def _check_stop():
        nonlocal stop_all
        if ctl.cancelled():
            stop_all = True
            return True
        if not _state_alive():
            ctl.dead = True
            stop_all = True
            return True
        return False

    # ---------------- 第一阶段：主题 / 寄件人 / 附件文件名 快扫 ----------------
    if phase == "fast":
        todo = [u for u in all_uids if cursor is None or u < int(cursor)][::-1]  # 最新在前
        pos = 0
        while pos < len(todo):
            if _check_stop():
                break
            if _find_time_up():
                paused = True
                break
            batch = todo[pos:pos + FIND_BATCH]
            ok_b, scr = sess.run(lambda M, b=batch: find_fetch_screening(M, b), _find_wait(wait), _notice)
            if not ok_b:
                paused = True
                if not FIND_STOP.is_set():
                    log("查找：读取邮箱失败，留待下一轮")
                break
            batch_paused = False
            for uid in batch:
                if _check_stop():
                    break
                if _find_time_up():
                    batch_paused = True
                    break
                ent = scr.get(uid)
                if ent is not None:
                    try:
                        deep_meta[str(uid)] = bs_deep_info(ent.get("bs") or "")
                    except Exception:
                        pass
                if ent is not None and uid not in matched_uids and _stage1_contains(ent, keyword):
                    ok_f, raw = sess.run(lambda M, u=uid: fetch_body(M, u), _find_wait(wait), _notice)
                    if not ok_f:
                        batch_paused = True
                        break
                    if raw:
                        if _check_stop():
                            break
                        _send_match(uid, raw, found + 1)
                        matched_uids.add(uid)
                        found += 1
                    raw = None
                checked += 1
                cursor = uid
                with FIND_JOBS_LOCK:
                    a = FIND_ACTIVE.get(chat)
                    if a is not None and a.get("token") == ctl.token:
                        a.update({"checked": checked, "found": found, "total": total})
                pos += 1
                ent = None
                _progress()
            scr = None
            gc.collect()
            if stop_all:
                break
            if batch_paused:
                paused = True
                _save_progress()
                break
            _save_progress()
        if ctl.cancel.is_set() or ctl.dead:
            return
        if not _state_alive():
            return
        if paused or pos < len(todo):
            _save_progress()
            tg_send_text_kb(tg, chat, "⏳ 查找进行中：本轮已查 %d / %d 封（已找到 %d 封），下一轮接力会自动继续。"
                            % (checked, total, found))
            log("查找：本轮暂停，已查 %d/%d 封，匹配 %d 封" % (checked, total, found))
            return
        # 第一阶段完成：进入第二阶段
        phase = "deep"
        deep_cursor = None
        deep_checked = 0
        if not _save_progress():
            return
        _edit_progress("🔍 档名/主题快扫完成（共 %d 封，先找到 %d 封），正在后台静默深入检查正文与附件内容…" % (total, found))
        log("查找：档名/主题快扫完成，已查 %d 封，匹配 %d 封，开始深入检查" % (checked, found))

    # ---------------- 第二阶段：静默深入检查正文与 PDF/ZIP 附件内容 ----------------
    hits = None
    searched = False
    todo2 = [u for u in all_uids if deep_cursor is None or u < int(deep_cursor)][::-1]
    pos = 0
    paused = False
    while pos < len(todo2):
        if _check_stop():
            break
        if _find_time_up():
            paused = True
            break
        batch = todo2[pos:pos + FIND_BATCH]
        batch_paused = False
        scr = None
        for uid in batch:
            if _check_stop():
                break
            if _find_time_up():
                batch_paused = True
                break
            if uid in matched_uids or (legacy_above is not None and uid > legacy_above):
                deep_checked += 1
                deep_cursor = uid
                pos += 1
                continue
            raw = None
            match = False
            info = deep_meta.get(str(uid))
            if scr is None and not (isinstance(info, list) and len(info) == 4):
                # 只有第一阶段没记下结构信息的邮件（旧版任务）才重新读取 BODYSTRUCTURE
                ok_b, scr = sess.run(lambda M, b=batch: find_fetch_screening(M, b), _find_wait(wait), _notice)
                if not ok_b:
                    scr = None
                    batch_paused = True
                    if not FIND_STOP.is_set():
                        log("查找：读取邮箱失败，留待下一轮")
                    break
            if not (isinstance(info, list) and len(info) == 4):
                if scr is None:
                    if not searched:
                        ok_s, hs = sess.run(lambda M: find_server_search(M, keyword), _find_wait(wait), _notice)
                        searched = True
                        hits = hs if ok_s else None
                        log("查找：服务器全文搜索%s" % ("可用" if hits is not None else "不可用，改用本地检查"))
                    ok_b, scr = sess.run(lambda M, b=batch: find_fetch_screening(M, b), _find_wait(wait), _notice)
                    if not ok_b:
                        scr = None
                        batch_paused = True
                        if not FIND_STOP.is_set():
                            log("查找：读取邮箱失败，留待下一轮")
                        break
                ent = scr.get(uid)
                if ent is None:
                    info = "deleted"
                else:
                    info = bs_deep_info(ent.get("bs") or "")
                    if not searched:
                        ok_s, hs = sess.run(lambda M: find_server_search(M, keyword), _find_wait(wait), _notice)
                        searched = True
                        hits = hs if ok_s else None
                        log("查找：服务器全文搜索%s" % ("可用" if hits is not None else "不可用，改用本地检查"))
            if info != "deleted":
                parsed, pdfs, zips, body_secs = info
                need_full = False
                if not parsed:
                    need_full = True
                else:
                    # PDF / ZIP 附件：只取该附件部分检查，不下载整封
                    att_secs = [tuple(x) for x in pdfs] + [tuple(x) for x in zips]
                    if att_secs:
                        ok_p, parts_data = sess.run(lambda M, u=uid, s_=att_secs: find_fetch_parts(M, u, s_), _find_wait(wait), _notice)
                        if not ok_p:
                            batch_paused = True
                            break
                        pdf_set = set(x[0] for x in pdfs)
                        for sec, blob in parts_data or []:
                            if not blob:
                                continue
                            if sec in pdf_set:
                                if _pdf_blob_contains_keyword(blob, keyword):
                                    match = True
                                    break
                            elif _zip_blob_contains(blob, keyword):
                                match = True
                                break
                        parts_data = None
                    if not match:
                        if hits is None and not searched:
                            ok_s, hs = sess.run(lambda M: find_server_search(M, keyword), _find_wait(wait), _notice)
                            searched = True
                            hits = hs if ok_s else None
                            log("查找：服务器全文搜索%s" % ("可用" if hits is not None else "不可用，改用本地检查"))
                        if hits is not None:
                            if uid in hits:
                                need_full = True  # 服务器认为整封（含正文）有关键词，取全文核对
                        elif body_secs:
                            secs_t = [tuple(x) for x in body_secs]
                            ok_t, blob = sess.run(lambda M, u=uid, s_=secs_t: find_fetch_sections(M, u, s_), _find_wait(wait), _notice)
                            if not ok_t:
                                batch_paused = True
                                break
                            if blob and _text_contains(blob, keyword):
                                need_full = True
                            blob = None
                        elif not att_secs:
                            need_full = True
                if need_full and not match:
                    ok_f, raw = sess.run(lambda M, u=uid: fetch_body(M, u), _find_wait(wait), _notice)
                    if not ok_f:
                        batch_paused = True
                        break
                    if raw and (mail_contains_keyword(raw, keyword) or mail_zip_contains_keyword(raw, keyword)):
                        match = True
                if match:
                    if raw is None:
                        ok_f, raw = sess.run(lambda M, u=uid: fetch_body(M, u), _find_wait(wait), _notice)
                        if not ok_f:
                            batch_paused = True
                            break
                    if raw:
                        if _check_stop():
                            break
                        _send_match(uid, raw, found + 1)
                        matched_uids.add(uid)
                        found += 1
            deep_checked += 1
            deep_cursor = uid
            with FIND_JOBS_LOCK:
                a = FIND_ACTIVE.get(chat)
                if a is not None and a.get("token") == ctl.token:
                    a.update({"checked": checked, "found": found, "total": total})
            pos += 1
            raw = None
            ent = None
        scr = None
        gc.collect()
        if stop_all:
            break
        if batch_paused:
            paused = True
            _save_progress()
            break
        _save_progress()
    if ctl.cancel.is_set():
        return  # /stopfind 已回复并清除任务
    if ctl.dead:
        return
    if not _state_alive():
        return
    if paused or pos < len(todo2):
        _save_progress()
        # v19：第二阶段静默暂停，不另发提示，下一轮接力自动继续
        log("查找：深入检查本轮暂停，已深入检查 %d/%d 封，匹配 %d 封" % (deep_checked, total, found))
        return
    _remove_find_job(chat, ctl.token)
    if found:
        text = "🔍 全信箱查找完成：共查 %d 封，找到 %d 封包含「%s」的邮件。" % (checked, found, keyword)
    else:
        text = "🔍 全信箱查找完成：共查 %d 封，没有找到包含「%s」的邮件。" % (checked, keyword)
    tg_send_text_kb(tg, chat, text)
    _edit_progress("🔍 全信箱深入确认完成：共查 %d 封，总计找到 %d 封包含「%s」的邮件。" % (checked, found, keyword))
    log("查找：全信箱查找完成，已查 %d 封，匹配 %d 封" % (checked, found))


def _start_find_thread(bot, chat, token, announce):
    chat = str(chat)
    ctl = _FindCtl(chat, token)
    with FIND_JOBS_LOCK:
        old = FIND_ACTIVE.get(chat)
        if old is not None:
            old["ctl"].cancel.set()
        FIND_ACTIVE[chat] = {"token": token, "ctl": ctl, "checked": None, "found": None, "total": None}
        t = threading.Thread(target=_find_worker, args=(bot, chat, ctl, announce), name="find", daemon=True)
        FIND_THREADS[chat] = t
    t.start()
    return ctl


def resume_find_jobs(bot):
    jobs = _find_jobs(load_state())
    n = 0
    for chat, job in list(jobs.items()):
        if not isinstance(job, dict) or not re.fullmatch(r"\d{1,20}", str(chat)):
            _remove_find_job(chat)
            continue
        if not _is_authorized_chat(chat):
            _remove_find_job(chat, job.get("token"))
            continue
        _start_find_thread(bot, chat, job.get("token"), False)
        n += 1
    if n:
        log("查找：继续上一轮未完成的查找任务 %d 个" % n)


def finish_find_jobs(timeout):
    """本轮结束：通知查找线程暂停，等它们保存进度。"""
    FIND_STOP.set()
    end = time.monotonic() + max(0.0, timeout)
    with FIND_JOBS_LOCK:
        ts = list(FIND_THREADS.values())
    for t in ts:
        t.join(max(0.0, end - time.monotonic()))


def _cancel_active(chat):
    with FIND_JOBS_LOCK:
        a = FIND_ACTIVE.get(str(chat))
        if a is not None:
            a["ctl"].cancel.set()
        return a

def authorized(upd, chat_id):
    msg = upd.get("message") if isinstance(upd, dict) else None
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat") or {}
    if str(chat.get("id")) != str(chat_id) or chat.get("type") != "private":
        return None
    return msg


# ---------------- v13：多人使用（管理员审核） ----------------
# 管理员 = Secrets 里的 TG_CHAT_ID，永远有权限。其他人第一次找机器人说话（或按按钮）会通知管理员，
# 管理员点「同意 / 拒绝」。已授权名单只保存数字 ID 和时间（不保存姓名、用户名），放在 .state/state.json；
# 状态丢失时名单为空，只有管理员能用（失败时关闭，不会误给陌生人权限）。

PENDING_TTL = 7 * 24 * 3600        # 待审核申请 7 天后失效，对方可再次申请
REJECT_COOLDOWN = 24 * 3600        # 旧版本的冷却时间（v31 起不再使用：被拒绝、被踢除的人都可以马上再次申请）
MAX_PENDING = 30                   # 同时待审核的申请上限，防止被刷屏
MAX_USERS_LISTED = 40
USERS_PER_PAGE = 8                 # v30：用户管理列表每页人数
USER_STATE_KEYS = ("authorized", "pending", "rejected", "user_selected")
REQUEST_PREFIXES = ("有人申请使用：", "✅ 已同意：", "❌ 已拒绝：", "🚫 已踢除：", "⚠️ 申请已失效：", "👤 ")


def owner_id():
    return str(SECRETS.get("TG_CHAT_ID", "")).strip()


def _id_dict(state, key):
    v = (state or {}).get(key)
    return v if isinstance(v, dict) else {}


def authorized_ids(state):
    """已授权的普通用户 ID（不含管理员），按授权时间排序。"""
    d = _id_dict(state, "authorized")
    own = owner_id()
    ids = [k for k in d if re.fullmatch(r"\d{1,20}", str(k)) and str(k) != own]
    def _since(k):
        v = d.get(k)
        try:
            return float(v.get("since", 0)) if isinstance(v, dict) else 0.0
        except (TypeError, ValueError):
            return 0.0
    return sorted(ids, key=lambda k: (_since(k), k))


def recipient_ids(state):
    """新邮件推送对象：管理员在最前面，然后是所有已授权用户。"""
    return [owner_id()] + authorized_ids(state)


def selected_account_for(state, chat):
    """某个用户当前选择的邮箱：管理员沿用原来的 selected，其他人存在 user_selected 里。"""
    if str(chat) == owner_id():
        sel = (state or {}).get("selected")
    else:
        sel = _id_dict(state, "user_selected").get(str(chat))
    for e, c in ACCOUNTS:
        if account_key(e) == sel:
            return (e, c)
    return ACCOUNTS[0]


# v31：用户显示名缓存，只放在内存里，绝不写入 state.json
USER_LABEL_CACHE = {}              # uid -> (name, uname, expires_at)
USER_LABEL_LOCK = threading.Lock()
USER_LABEL_TTL = 1800              # 30 分钟
USER_LABEL_FAIL_TTL = 60           # getChat 失败时短暂缓存，避免每次点击都等待


def _label_cache_get(uid):
    with USER_LABEL_LOCK:
        v = USER_LABEL_CACHE.get(str(uid))
    if v and time.time() < v[2]:
        return (v[0] or "", v[1] or "")
    return None


def _label_cache_put(uid, name, uname, ttl):
    with USER_LABEL_LOCK:
        USER_LABEL_CACHE[str(uid)] = (name, uname, time.time() + ttl)


def remember_user_from(frm):
    """v31：把收到的消息 / 按钮里的发送者名字记入内存缓存，用户管理列表就不必再查 getChat。"""
    try:
        if not isinstance(frm, dict) or frm.get("is_bot"):
            return
        fid = frm.get("id")
        if not isinstance(fid, int):
            return
        n = display_name_of(frm)
        name = "" if n == "(无名称)" else n
        uname = str(frm.get("username") or "").strip()
        if not name and not uname:
            return
        _label_cache_put(str(fid), name, uname, USER_LABEL_TTL)
    except Exception:
        pass


def _clip_btn(label, limit=42):
    """按钮文字过长时截断（按字符数），末尾加 …。"""
    label = str(label)
    return label if len(label) <= limit else label[:limit - 1] + "…"


def display_name_of(frm):
    name = " ".join(x for x in ((frm.get("first_name") or ""), (frm.get("last_name") or "")) if x).strip()
    name = re.sub(r"[\x00-\x1f\x7f]", " ", name).strip()[:40]
    return name or "(无名称)"


# ---------------- v14：互不干扰、同步发送、在线保持 ----------------
# 1) 每个用户一条「车道」（单独线程 + 队列）：同一个人的消息、按钮请求按顺序处理，不同的人同时进行，谁也不等谁。
# 2) 新邮件只渲染一次（OCR、验证、PDF 付款方只做一次），然后同时发给所有人，每个人内部顺序不变。
# 3) 每个邮箱只保持一条已登录的 IMAP 连接（只读 EXAMINE / BODY.PEEK），所有检查和请求共用，用锁保护；
#    定时 NOOP 保活，断线立即重连并持续重试（2、5、10、20、30 秒递增）。
# 4) 邮件内容按（邮箱、UIDVALIDITY、UID）缓存，多人同时点「最近5封」只读取一次。
# 5) Telegram 全局限速（默认每秒 28 条）；遇到 429 只让当事人那条线等待 retry_after，其他人不受影响。

TG_RATE = 28.0
MAX_429_WAIT = 30          # 单次 429 要求等待超过这个秒数就不等了，按发送失败处理
MAX_429_RETRIES = 4
RECONNECT_BACKOFF = (2, 5, 10, 20, 30)
AUTH_RETRY_SECONDS = 60    # 授权码错误不要频繁重试，避免被 163 锁定
_CONN_ERRORS = (imaplib.IMAP4.abort, OSError, EOFError)


def _env_float(name, default):
    try:
        v = float((os.environ.get(name) or "").strip())
        return v if v > 0 else default
    except ValueError:
        return default


class LimitedTG:
    """最底层的 Telegram 调用：全局限速 + 429 处理（只让当事线程等待）。getUpdates 不受限。"""

    PASS = ("getUpdates",)

    def __init__(self, tg, rate=None):
        self.tg = tg
        self.interval = 1.0 / max(1.0, rate or _env_float("TG_RATE_PER_SEC", TG_RATE))
        self._lock = threading.Lock()
        self._next = 0.0
        self.retries_429 = 0

    def __getattr__(self, name):
        return getattr(self.tg, name)

    def _slot(self):
        with self._lock:
            now = time.monotonic()
            t = max(now, self._next)
            self._next = t + self.interval
        if t > now:
            time.sleep(t - now)

    @staticmethod
    def _rewind(files):
        for v in (files or {}).values():
            fobj = v[1] if isinstance(v, (tuple, list)) and len(v) > 1 else v
            try:
                fobj.seek(0)
            except Exception:
                pass

    @staticmethod
    def _retry_after(e):
        m = re.search(r"retry after (\d+)", str(e), re.I)
        return int(m.group(1)) if m else 1

    def call(self, method, data=None, files=None, timeout=60):
        if method in self.PASS:
            return self.tg.call(method, data, files=files, timeout=timeout)
        attempt = 0
        while True:
            self._slot()
            self._rewind(files)
            try:
                return self.tg.call(method, data, files=files, timeout=timeout)
            except fr.TGError as e:
                if e.code != 429 or attempt >= MAX_429_RETRIES:
                    raise
                wait = self._retry_after(e)
                if wait > MAX_429_WAIT:
                    raise
                attempt += 1
                with self._lock:
                    self.retries_429 += 1
                time.sleep(wait + 0.2)  # 只有当前这条线在等，其他人照常发送


class GuardTG:
    """出站保险：只允许发给管理员和已授权用户（读取磁盘上最新名单）；
    给申请人的状态消息要用 allow() 临时放行。"""

    def __init__(self, tg):
        self.tg = tg
        self._extra = {}
        self._extra_lock = threading.Lock()
        self.blocked = 0

    def __getattr__(self, name):
        return getattr(self.tg, name)

    def allow(self, uid):
        guard = self
        uid = str(uid)

        class _Ctx:
            def __enter__(self_inner):
                with guard._extra_lock:
                    guard._extra[uid] = guard._extra.get(uid, 0) + 1

            def __exit__(self_inner, *a):
                with guard._extra_lock:
                    n = guard._extra.get(uid, 0) - 1
                    if n <= 0:
                        guard._extra.pop(uid, None)
                    else:
                        guard._extra[uid] = n
                return False
        return _Ctx()

    def allowed(self):
        ids = set([owner_id()])
        ids.update(authorized_ids(load_state()))
        with self._extra_lock:
            ids.update(self._extra)
        return ids

    def call(self, method, data=None, files=None, timeout=60):
        if isinstance(data, dict) and "chat_id" in data:
            if str(data["chat_id"]) not in self.allowed():
                self.blocked += 1
                raise fr.TGError("发送对象未授权")
        return self.tg.call(method, data, files=files, timeout=timeout)


class RecordingTG:
    """把一封邮件要发出的所有消息（文字、图片、附件）先录下来，之后可以同时发给很多人。"""

    METHODS = ("sendMessage", "sendPhoto", "sendDocument")

    def __init__(self):
        self.ops = []
        self._head_open = True

    def mark_head_done(self):
        self._head_open = False

    def call(self, method, data=None, files=None, timeout=60):
        if method not in self.METHODS or not isinstance(data, dict):
            raise fr.TGError("录制只支持发送类调用")
        fl = {}
        for k, v in (files or {}).items():
            name, fobj = v[0], v[1]
            try:
                fobj.seek(0)
            except Exception:
                pass
            fl[k] = (name, fobj.read())
        d = {k: v for k, v in data.items() if k != "chat_id"}
        self.ops.append({"method": method, "data": d, "files": fl, "timeout": timeout, "head": self._head_open})
        return {}


class Rendered:
    def __init__(self, ops, verdict, img_count, att_count, payer):
        self.ops = ops
        self.verdict = verdict
        self.img_count = img_count
        self.att_count = att_count
        self.payer = payer
        self.size = sum(len(b) for op in ops for (_n, b) in op["files"].values()) + 1024


def play_ops(tg, chat, rend):
    """把录好的一封邮件按原顺序发给一个人。返回 (邮件正文是否发送成功, 成功发出的图片数)。
    正文发送失败就停止（和 v13 一样）；图片/附件失败不影响后面的。"""
    photos = 0
    for op in rend.ops:
        d = {"chat_id": chat}
        d.update(op["data"])
        # v32：录制时用的是占位 chat_id，底部键盘被固定成普通用户的 2 个按钮；
        # 重放时按真正的接收者重新选择键盘（管理员 3 个按钮），内联按钮不受影响。
        if "reply_markup" in d and "inline_keyboard" not in str(d["reply_markup"]):
            d["reply_markup"] = json.dumps(keyboard_for(chat), ensure_ascii=False)
        files = {k: (n, io.BytesIO(b)) for k, (n, b) in op["files"].items()} or None
        try:
            tg.call(op["method"], d, files=files, timeout=op["timeout"])
        except fr.TGError:
            if op.get("fallback"):
                # v20：承载邮件信息的第 1 个附件发送失败，改用文字消息补发邮件信息，信息不丢失
                fb = op["fallback"]
                try:
                    fb_ok = bool(_v20_send_text(tg, chat, fb["text"], fb["entities"]))
                except fr.TGError:
                    fb_ok = False
                if not fb_ok:
                    return False, photos
                if op["method"] == "sendDocument":
                    tg_send_text_kb(tg, chat, "📎 附件发送失败。")
                continue
            if op["head"]:
                return False, photos
            if op["method"] == "sendDocument":
                tg_send_text_kb(tg, chat, "📎 附件发送失败。")
            continue
        if op["method"] == "sendPhoto":
            photos += 1
    return True, photos


# ----- 缓存 -----
RENDER_CACHE = collections.OrderedDict()
RENDER_LOCK = threading.Lock()
_KEY_LOCKS = {}
RENDER_MAX_BYTES = 150 * 1024 * 1024
RENDER_MAX_ENTRIES = 80
MAIL_CACHE = collections.OrderedDict()
MAIL_LOCK = threading.Lock()
MAIL_MAX_BYTES = 150 * 1024 * 1024
MAIL_MAX_ENTRIES = 100
STATS = {"others_failed": 0, "renders": 0, "fetches": 0}
STATS_LOCK = threading.Lock()


def stat_add(k, n=1):
    with STATS_LOCK:
        STATS[k] = STATS.get(k, 0) + n


def _evict(cache, max_entries, max_bytes, size_of):
    total = sum(size_of(v) for v in cache.values())
    while cache and (len(cache) > max_entries or total > max_bytes):
        _k, v = cache.popitem(last=False)
        total -= size_of(v)


def get_rendered(ckey, make):
    """同一封邮件（同样的序号）只渲染一次，其他人直接用。"""
    with RENDER_LOCK:
        r = RENDER_CACHE.get(ckey)
        if r is not None:
            RENDER_CACHE.move_to_end(ckey)
            return r
        kl = _KEY_LOCKS.setdefault(ckey, threading.Lock())
    with kl:
        with RENDER_LOCK:
            r = RENDER_CACHE.get(ckey)
        if r is not None:
            return r
        r = make()
        with RENDER_LOCK:
            RENDER_CACHE[ckey] = r
            _evict(RENDER_CACHE, RENDER_MAX_ENTRIES, RENDER_MAX_BYTES, lambda x: x.size)
            _KEY_LOCKS.pop(ckey, None)
        stat_add("renders")
        return r


def fetch_cached(M, key, uv, uid):
    """读取一封邮件原文（BODY.PEEK[]）；同一封邮件在本次运行里只向 163 读取一次。"""
    ck = (key, uv, int(uid))
    with MAIL_LOCK:
        hit = MAIL_CACHE.get(ck)
        if hit is not None:
            MAIL_CACHE.move_to_end(ck)
    if hit is not None:
        raw, idate, seen = hit
        if idate is not None:
            INTERNALDATES[int(uid)] = idate
        if seen is not None:
            SEEN[int(uid)] = seen
        return raw
    raw = fetch_body(M, uid)
    stat_add("fetches")
    if raw:
        with MAIL_LOCK:
            MAIL_CACHE[ck] = (raw, INTERNALDATES.get(int(uid)), SEEN.get(int(uid)))
            _evict(MAIL_CACHE, MAIL_MAX_ENTRIES, MAIL_MAX_BYTES, lambda v: len(v[0]))
    return raw


_OCR = {}
_OCR_LOCK = threading.Lock()


def ocr_conf():
    with _OCR_LOCK:
        if "v" not in _OCR:
            tess = fr.find_tesseract()
            lang = "chi_sim+eng"
            if tess:
                langs = fr.tesseract_langs(tess)
                keep = [l for l in lang.split("+") if not langs or l in langs]
                lang = "+".join(keep) or "eng"
            _OCR["v"] = (tess, lang)
        return _OCR["v"]


def render_mail(label, idx, raw, uid):
    """渲染一封邮件：返回 Rendered（要发的所有消息 + 统计）。只在需要时执行一次。"""
    tess, lang = ocr_conf()
    CURRENT["label"] = label
    for _k in PAYER_COUNTS:
        PAYER_COUNTS[_k] = 0
    img_dir = tempfile.mkdtemp(prefix="mail163_")
    rec = RecordingTG()
    try:
        _ok, _ph, verdict = send_recent_mail(rec, "0", idx, raw, img_dir, tess, lang, uid)
    finally:
        CURRENT["label"] = None
        shutil.rmtree(img_dir, ignore_errors=True)
    return Rendered(rec.ops, verdict, count_images(raw), count_attachments(raw),
                    {k: PAYER_COUNTS.get(k, 0) for k in ("相符", "不符", "未读取")})


# ----- 每个用户一条车道 -----
class _Lane:
    def __init__(self, n):
        self.q = queue.Queue()
        self.busy = False
        self.t = threading.Thread(target=self._loop, name="lane%d" % n, daemon=True)
        self.t.start()

    def _loop(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            fut, fn = item
            self.busy = True
            try:
                fut.set_result(fn())
            except BaseException as e:  # noqa: BLE001
                fut.set_exception(e)
            finally:
                self.busy = False

    def pending(self):
        return self.q.qsize() + (1 if self.busy else 0)


class Lanes:
    def __init__(self):
        self._lock = threading.Lock()
        self._lanes = {}
        self.closed = False

    def submit(self, key, fn):
        fut = Future()
        with self._lock:
            if self.closed:
                fut.set_exception(RuntimeError("closed"))
                return fut
            lane = self._lanes.get(key)
            if lane is None:
                lane = _Lane(len(self._lanes))
                self._lanes[key] = lane
        lane.q.put((fut, fn))
        return fut

    def count(self):
        with self._lock:
            return len(self._lanes)

    def drain(self, timeout):
        """等所有车道把已排队的事情做完（最多 timeout 秒）。返回没做完的数量。"""
        with self._lock:
            self.closed = True
            lanes = list(self._lanes.values())
        for ln in lanes:
            ln.q.put(None)
        end = time.monotonic() + timeout
        left = 0
        for ln in lanes:
            ln.t.join(max(0.0, end - time.monotonic()))
            if ln.t.is_alive():
                left += max(1, ln.pending())
        return left


LANES = Lanes()


# ----- 每个邮箱一条常驻连接 -----
class MailSession:
    def __init__(self, account):
        self.account = account
        self.key = account_key(account[0])
        self.lock = threading.RLock()
        self.M = None
        self.fail_n = 0
        self.next_attempt = 0.0
        self.last_err = None
        self.last_use = 0.0
        self.logins = 0
        self.drops = 0

    def _drop_locked(self):
        M, self.M = self.M, None
        if M is not None:
            try:
                M.shutdown()
            except Exception:
                pass
            self.drops += 1
            log("提示：邮箱连接中断，正在自动重连")
        self.fail_n = 0
        self.next_attempt = 0.0

    def _connect_locked(self):
        """调用者必须持有 self.lock。返回 (M, 错误类别)。失败后按 2、5、10、20、30 秒递增退避。"""
        if self.M is not None:
            return self.M, None
        if time.monotonic() < self.next_attempt:
            return None, self.last_err or "无法连接邮箱服务器"
        M, err = connect_and_login(self.account)
        if M is not None:
            try:
                typ, _ = M.select("INBOX", readonly=True)
            except Exception:
                typ = "NO"
            if typ != "OK":
                try:
                    M.logout()
                except Exception:
                    pass
                M, err = None, "无法打开收件箱"
        if M is None:
            self.fail_n += 1
            self.last_err = err
            delay = AUTH_RETRY_SECONDS if err == "邮箱登录失败" else RECONNECT_BACKOFF[min(self.fail_n - 1, len(RECONNECT_BACKOFF) - 1)]
            self.next_attempt = time.monotonic() + delay
            return None, err
        self.M = M
        self.fail_n = 0
        self.last_err = None
        self.logins += 1
        self.last_use = time.monotonic()
        if self.logins > 1:
            log("提示：邮箱已重新连接")
        return M, None

    def run(self, fn, wait, notice_cb=None, notice_after=8.0):
        """在锁内执行 fn(M)（先 EXAMINE 收件箱，只读）。连接类错误：丢掉连接、立即重连并重试，直到 wait 秒用完。
        返回 (True, 结果) 或 (False, 错误类别)。其他类型的错误照常抛出。"""
        t0 = time.monotonic()
        deadline = t0 + wait
        err = "无法连接邮箱服务器"
        noticed = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, err
            if not self.lock.acquire(timeout=remaining):
                return False, "邮箱连接正忙"
            try:
                M, cerr = self._connect_locked()
                if M is not None:
                    try:
                        typ, _ = M.select("INBOX", readonly=True)
                        if typ != "OK":
                            return False, "无法打开收件箱"
                        res = fn(M)
                        self.last_use = time.monotonic()
                        return True, res
                    except _CONN_ERRORS:
                        self._drop_locked()
                        err = "邮箱连接中断"
                        continue
                err = cerr or err
                if err in ("邮箱登录失败", "无法打开收件箱"):
                    return False, err
            finally:
                self.lock.release()
            if not noticed and notice_cb is not None and time.monotonic() - t0 >= notice_after:
                noticed = True
                try:
                    notice_cb()
                except Exception:
                    pass
            time.sleep(min(1.0, max(0.2, self.next_attempt - time.monotonic()), max(0.0, deadline - time.monotonic())))

    def maintain(self, keepalive):
        """后台保活：断线就重连，空闲超过 keepalive 秒就发 NOOP。不阻塞正在使用连接的人。"""
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.M is None:
                self._connect_locked()
                return
            if time.monotonic() - self.last_use >= keepalive:
                try:
                    typ, _ = self.M.noop()
                    if typ != "OK":
                        raise imaplib.IMAP4.abort("noop")
                    self.last_use = time.monotonic()
                except (imaplib.IMAP4.error,) + _CONN_ERRORS:
                    self._drop_locked()
                    self._connect_locked()
        finally:
            self.lock.release()

    def close(self):
        got = self.lock.acquire(timeout=10)
        try:
            M, self.M = self.M, None
            if M is not None:
                try:
                    if got:
                        M.logout()
                    else:
                        M.shutdown()
                except Exception:
                    try:
                        M.shutdown()
                    except Exception:
                        pass
        finally:
            if got:
                self.lock.release()


SESSIONS = {}
_SESS_LOCK = threading.Lock()


def session_for(account):
    k = account_key(account[0])
    with _SESS_LOCK:
        s = SESSIONS.get(k)
        if s is None:
            s = MailSession(account)
            SESSIONS[k] = s
        return s


def keeper_loop(stop, keepalive):
    while True:
        with _SESS_LOCK:
            sess = list(SESSIONS.values())
        for s in sess:
            try:
                s.maintain(keepalive)
            except Exception as e:  # noqa: BLE001
                log("提示：邮箱保活出错（%s）" % type(e).__name__)
        if stop.wait(1.0):
            return


def _strip_prefix(text):
    t = text or ""
    for p in REQUEST_PREFIXES:
        if t.startswith(p):
            return t[len(p):]
    return t


class Bot:
    def __init__(self, tg, chat_id):
        self.tg = tg
        self.chat_id = chat_id          # 管理员（TG_CHAT_ID）
        self.conflict = False
        self.replies = 0
        self.recent_requests = 0

    def get_updates(self, offset, timeout):
        data = {"timeout": int(timeout), "allowed_updates": json.dumps(["message", "callback_query"])}
        if offset is not None:
            data["offset"] = int(offset)
        try:
            res = self.tg.call("getUpdates", data, timeout=int(timeout) + 15)
            return res if isinstance(res, list) else []
        except fr.TGError as e:
            if e.code == 409:
                if not self.conflict:
                    log("提示：Telegram 消息正被其他程序接收（409），本次不再等待按钮")
                self.conflict = True
            else:
                log("提示：读取 Telegram 消息失败（%s）" % ("HTTP %s" % e.code if e.code else "网络"))
            return None

    def show_keyboard(self, chat=None):
        chat = chat or self.chat_id
        ok = tg_send_text_kb(self.tg, chat,
                             "👋 已就绪。点下方「%s」按钮，或发送 /recent，可查看收件箱最近 5 封邮件；「%s」可选择查看哪个邮箱。"
                             % (BUTTON_TEXT, SWITCH_TEXT))
        if ok:
            self.replies += 1
        return ok

    def reply_recent5(self, chat=None):
        chat = chat or self.chat_id
        with STATS_LOCK:
            self.recent_requests += 1
        account = selected_account_for(prepare_accounts_state(load_state()), chat)
        addr = account[0]
        key = account_key(addr)
        sess = session_for(account)
        wait = env_int("REQUEST_WAIT_SECONDS", 45, 1)

        def _notice():
            tg_send_text_kb(self.tg, chat, "⏳ 正在重新连接邮箱（📮 %s），连上后会自动回复你。" % addr)

        def _list(M):
            return uidvalidity(M), uid_search_all(M)[-5:][::-1]  # 最新在前

        try:
            ok, res = sess.run(_list, wait, _notice)
            if not ok:
                if res == "无法打开收件箱":
                    tg_send_text_kb(self.tg, chat, "⚠️ 暂时无法打开收件箱，请稍后再试。")
                else:
                    tg_send_text_kb(self.tg, chat, "⚠️ 暂时无法读取邮箱（📮 %s）：%s。请稍后再试。" % (addr, res))
                return
            uv, uids = res
            if not uids:
                tg_send_text_kb(self.tg, chat, "📭 暂无邮件")  # v23：空邮箱仍给一条简短提示
                return
            # v23：不再先发「📬 最近 5 封 · 📮 邮箱：…」标题，直接发邮件卡片
            counts = {"官方": 0, "可疑": 0, "未验证": 0}
            img_total = 0
            att_total = 0
            payer_sum = 0
            for i, uid in enumerate(uids, 1):
                ok2, raw = sess.run(lambda M, u=uid: fetch_cached(M, key, uv, u), wait, _notice)
                if not ok2:
                    tg_send_text_kb(self.tg, chat, "⚠️ 读取最近邮件时出错，请稍后再试。")
                    return
                if not raw:
                    continue
                rend = get_rendered((key, uv, uid, i), lambda: render_mail(addr, i, raw, uid))
                sent_ok, _ph = play_ops(self.tg, chat, rend)
                if not sent_ok:
                    break
                img_total += rend.img_count
                att_total += rend.att_count
                payer_sum += rend.payer.get("相符", 0)
                counts[rend.verdict] = counts.get(rend.verdict, 0) + 1
            for _k in PAYER_COUNTS:
                PAYER_COUNTS[_k] = 0
            PAYER_COUNTS["相符"] = payer_sum
            tg_send_text_kb(self.tg, chat,
                            summary_text("📊 最近5封汇总", addr, counts, img_total, att_total))
            self.replies += 1
        except Exception as e:
            log("错误：回复最近邮件时出错（%s）" % type(e).__name__)
            tg_send_text_kb(self.tg, chat, "⚠️ 读取最近邮件时出错，请稍后再试。")

    def reply_find(self, chat, keyword):
        """v17：全信箱查找。建立（或替换）该用户的查找任务，在后台线程里扫描，
        这样同一个用户随后发的 /stopfind 不会被扫描挡住。日志只记录数量。"""
        chat = str(chat)
        if not keyword:
            tg_send_text_kb(self.tg, chat, FIND_USAGE)
            return
        if len(keyword) > 100:
            tg_send_text_kb(self.tg, chat, "关键词太长了，请缩短后再试。\n" + FIND_USAGE)
            return
        account = selected_account_for(prepare_accounts_state(load_state()), chat)
        key = account_key(account[0])
        with FIND_JOBS_LOCK:
            _FIND_GEN["n"] += 1
            token = "%d-%d" % (time.time_ns(), _FIND_GEN["n"])
            job = {"mailbox_key": key, "uidvalidity": "", "keyword": keyword, "cursor_uid": None,
                   "total": 0, "checked": 0, "found": 0, "started_at": time.time(), "token": token}

            def _put(st):
                jobs = dict(_find_jobs(st))
                jobs[chat] = job
                st["find_jobs"] = jobs
            update_state(_put)
            _start_find_thread(self, chat, token, True)
        log("查找：开始新的全信箱查找任务")

    def reply_stopfind(self, chat):
        """v17：停止该用户正在进行的查找。"""
        chat = str(chat)
        with FIND_JOBS_LOCK:
            job = _find_jobs(load_state()).get(chat)
            a = FIND_ACTIVE.get(chat)
            if not isinstance(job, dict):
                if a is not None:
                    a["ctl"].cancel.set()
                tg_send_text_kb(self.tg, chat, "当前没有正在进行的查找。")
                return
            checked = int(job.get("checked") or 0)
            found = int(job.get("found") or 0)
            total = int(job.get("total") or 0)
            if a is not None and a.get("token") == job.get("token"):
                a["ctl"].cancel.set()
                if a.get("checked") is not None:
                    checked, found, total = a["checked"], a["found"], a["total"]
            _remove_find_job(chat, job.get("token"))
        tg_send_text_kb(self.tg, chat, "🛑 已停止查找（已查 %d / %d 封，找到 %d 封）。" % (checked, total, found))
        self.replies += 1
        log("查找：已停止，已查 %d 封，匹配 %d 封" % (checked, found))

    def show_switch(self, chat=None):
        chat = chat or self.chat_id
        text, rows = self.switch_menu_content(chat)
        try:
            self.tg.call("sendMessage", {"chat_id": chat, "text": text,
                                         "reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False)})
            self.replies += 1
        except fr.TGError:
            pass

    def switch_menu_content(self, chat):
        """「🔀 切换邮箱」菜单的文字和按钮（按该用户当前选择的邮箱标 ✅）。"""
        st = prepare_accounts_state(load_state())
        cur = selected_account_for(st, chat)[0]
        rows = []
        for e, _c in ACCOUNTS:
            # v20：按钮只显示邮箱地址，不再带「1. 」「2. 」编号；当前选中的邮箱前标 ✅
            mark = "✅ " if e == cur else ""
            rows.append([{"text": "%s%s" % (mark, e), "callback_data": "mb:" + account_key(e)}])
        return "📮 选择邮箱", rows  # v23：菜单文字只写「📮 选择邮箱」，当前邮箱由按钮上的 ✅ 表示

    def refresh_switch_menu(self, chat, msg):
        """v23：就地更新原菜单消息的按钮（✅ 跟着移动），文字保持「📮 选择邮箱」。
        点的就是当前邮箱、内容没变时，Telegram 返回「message is not modified」，直接忽略。"""
        mid = (msg or {}).get("message_id")
        if not isinstance(mid, int):
            return
        text, rows = self.switch_menu_content(chat)
        try:
            self.tg.call("editMessageText", {"chat_id": chat, "message_id": mid, "text": text,
                                             "reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False)})
        except fr.TGError as e:
            if "not modified" not in str(e).lower():
                log("提示：更新切换邮箱菜单未成功（%s）" % type(e).__name__)

    # ---------- v13：权限 ----------

    def _answer(self, cqid, text=None, show_alert=False, limit=190):
        data = {"callback_query_id": cqid}
        if text:
            data["text"] = text[:limit]
        if show_alert:
            data["show_alert"] = "true"
        try:
            self.tg.call("answerCallbackQuery", data)
        except fr.TGError:
            pass

    def _edit_owner_msg(self, msg, text, buttons=None):
        data = {"chat_id": self.chat_id, "message_id": msg.get("message_id"), "text": text}
        if buttons:
            data["reply_markup"] = json.dumps({"inline_keyboard": buttons}, ensure_ascii=False)
        try:
            self.tg.call("editMessageText", data)
        except fr.TGError:
            pass

    def _unpin_owner_msg(self, msg):
        """v29：取消置顶这一条审核消息。必须带 message_id，否则 Telegram 会取消最近置顶的那条，
        可能误取消其他仍在等待审核的申请。失败时忽略。"""
        mid = (msg or {}).get("message_id")
        if not isinstance(mid, int):
            return
        try:
            self.tg.call("unpinChatMessage", {"chat_id": self.chat_id, "message_id": mid})
        except fr.TGError:
            pass

    def _notify_user(self, uid, text, keyboard=False, remove_keyboard=False):
        """给某个用户发状态消息（申请已收到、通过、拒绝、被移除）。"""
        data = {"chat_id": uid, "text": text}
        if keyboard:
            data = with_keyboard(data)
        elif remove_keyboard:
            data["reply_markup"] = json.dumps({"remove_keyboard": True})
        try:
            with self.tg.allow(uid):
                self.tg.call("sendMessage", data)
            return True
        except fr.TGError:
            return False

    def request_access(self, uid, frm):
        """陌生人第一次说话 / 按按钮：通知管理员审核（每人同时只有一条待审核申请）。"""
        remember_user_from(frm)
        now = time.time()
        with STATE_LOCK:
            st = load_state() or {}
            pend = st.get("pending") if isinstance(st.get("pending"), dict) else {}
            rej = st.get("rejected") if isinstance(st.get("rejected"), dict) else {}
            try:
                if now - float(pend.get(uid, 0) or 0) < PENDING_TTL and uid in pend:
                    return  # 已在待审核，忽略重复
                # v31：被拒绝、被踢除的人都可以马上再次申请，不再有冷却
            except (TypeError, ValueError):
                pass
            live = [k for k, v in pend.items() if isinstance(v, (int, float)) and now - float(v) < PENDING_TTL]
            if len(live) >= MAX_PENDING:
                log("提示：待审核申请已达上限，忽略新的申请")
                return
        uname = frm.get("username")
        text = "有人申请使用：%s (%s) ID %s" % (display_name_of(frm), ("@" + str(uname)) if uname else "无用户名", uid)
        buttons = [[{"text": "✅ 同意", "callback_data": "ap:" + uid}, {"text": "❌ 拒绝", "callback_data": "rj:" + uid}]]
        try:
            res = self.tg.call("sendMessage", {"chat_id": self.chat_id, "text": text,
                                              "reply_markup": json.dumps({"inline_keyboard": buttons}, ensure_ascii=False)})
        except fr.TGError:
            log("提示：向管理员发送审核申请失败")
            return
        # v29：自动置顶这条审核申请（静默置顶）；置顶失败不影响申请流程
        mid = res.get("message_id") if isinstance(res, dict) else None
        if isinstance(mid, int):
            try:
                self.tg.call("pinChatMessage", {"chat_id": self.chat_id, "message_id": mid, "disable_notification": True})
            except fr.TGError:
                log("提示：置顶审核申请失败（不影响审核）")

        def _mark(st):
            pend2 = st.get("pending") if isinstance(st.get("pending"), dict) else {}
            rej2 = st.get("rejected") if isinstance(st.get("rejected"), dict) else {}
            for k in [k for k, v in pend2.items() if not isinstance(v, (int, float)) or now - float(v) >= PENDING_TTL]:
                pend2.pop(k, None)
            pend2[uid] = now
            rej2.pop(uid, None)
            st["pending"] = pend2
            st["rejected"] = rej2
        update_state(_mark)
        self._notify_user(uid, "已向管理员申请使用，请等待审核。")
        log("收到 1 个新的使用申请")

    def _user_label(self, uid):
        """v30：按需通过 getChat 获取显示名和用户名（不写入 state.json）。失败时返回空。"""
        hit = _label_cache_get(uid)
        if hit is not None:
            return hit
        name, uname = "", ""
        try:
            info = self.tg.call("getChat", {"chat_id": uid})
            if isinstance(info, dict):
                n = display_name_of(info)
                name = "" if n == "(无名称)" else n
                uname = str(info.get("username") or "").strip()
        except fr.TGError:
            _label_cache_put(uid, None, None, USER_LABEL_FAIL_TTL)
            return "", ""
        _label_cache_put(uid, name, uname, USER_LABEL_TTL)
        return name, uname

    def _prefetch_user_labels(self, uids):
        """v31：当前页里没有缓存的用户，同时并行查询 getChat（最多 8 个），冷启动一页只需一次往返时间。"""
        misses = [u for u in uids if _label_cache_get(u) is None]
        if len(misses) == 1:
            self._user_label(misses[0])
        elif len(misses) >= 2:
            with ThreadPoolExecutor(max_workers=min(8, len(misses))) as ex:
                list(ex.map(self._user_label, misses))

    def build_users_page(self, page=1):
        """v30：单条消息的用户管理列表，每页 USERS_PER_PAGE 人，返回 (文字, 按钮行)。"""
        ids = authorized_ids(load_state() or {})
        if not ids:
            return "👥 目前没有其他已授权用户（管理员始终可用）。", []
        total = len(ids)
        pages = (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE
        try:
            page = int(page)
        except (TypeError, ValueError):
            page = 1
        page = max(1, min(page, pages))
        page_ids = ids[(page - 1) * USERS_PER_PAGE: page * USERS_PER_PAGE]
        self._prefetch_user_labels(page_ids)
        rows = []
        for uid in page_ids:
            # 只查询当前页的用户，用户多时也不会大量请求 Telegram
            name, uname = self._user_label(uid)
            if name and uname:
                label = "👤 %s (@%s)" % (name, uname)
            elif name:
                label = "👤 %s · ID %s" % (name, uid)
            else:
                label = "👤 ID %s" % uid
            rows.append([{"text": _clip_btn(label), "callback_data": "uk:%s:%d" % (uid, page)}])
        if pages > 1:
            rows.append([
                {"text": "⬅️ 上一页", "callback_data": "up:%d" % (page - 1)} if page > 1
                else {"text": "·", "callback_data": "up:noop"},
                {"text": "%d / %d" % (page, pages), "callback_data": "up:noop"},
                {"text": "下一页 ➡️", "callback_data": "up:%d" % (page + 1)} if page < pages
                else {"text": "·", "callback_data": "up:noop"},
            ])
        rows.append([{"text": "✖️ 关闭", "callback_data": "up:close"}])  # v31
        return "👥 已授权用户（共 %d 人）\n点击下方用户可移除使用权限：" % total, rows

    def show_users(self):
        """v30：只发 1 条消息；有用户时附带用户按钮（每页 8 人）。"""
        text, rows = self.build_users_page(1)
        if not rows:
            tg_send_text_kb(self.tg, self.chat_id, text)
            self.replies += 1
            return
        try:
            self.tg.call("sendMessage", {"chat_id": self.chat_id, "text": text,
                                         "reply_markup": json.dumps({"inline_keyboard": rows}, ensure_ascii=False)})
        except fr.TGError:
            pass
        self.replies += 1

    def users_page_action(self, cq, data):
        """v30：用户列表翻页（up:）和点某个用户进入确认页（uk:）。调用前已确认是管理员本人。"""
        cqid = cq.get("id")
        msg = cq.get("message") or {}
        act, _, rest = data.partition(":")
        if act == "up":
            if rest == "close":
                # v31：删除这条用户管理消息；删不掉（例如超过 48 小时）就改成「已关闭」并去掉按钮
                self._answer(cqid, "")
                mid = msg.get("message_id")
                try:
                    self.tg.call("deleteMessage", {"chat_id": self.chat_id, "message_id": mid})
                except fr.TGError:
                    self._edit_owner_msg(msg, "已关闭")
                return
            if rest == "noop":
                self._answer(cqid, "")
                return
            try:
                page = int(rest)
            except ValueError:
                page = 1
            text, rows = self.build_users_page(page)
            self._edit_owner_msg(msg, text, rows or None)
            self._answer(cqid, "")
            return
        uid, _, ptxt = rest.partition(":")
        try:
            page = int(ptxt)
        except ValueError:
            page = 1
        if not re.fullmatch(r"\d{1,20}", uid) or uid == owner_id():
            self._answer(cqid, "无效操作。")
            return
        if uid not in authorized_ids(load_state() or {}):
            self._answer(cqid, "该用户已不在授权名单中。")
            text, rows = self.build_users_page(page)
            self._edit_owner_msg(msg, text, rows or None)
            return
        name, uname = self._user_label(uid)
        if name and uname:
            who = "%s (@%s)" % (name, uname)
        else:
            who = name
        if who:
            text = "确认移除该用户的使用权限？\n👤 %s\nID %s" % (who, uid)
        else:
            text = "确认移除该用户的使用权限？\n👤 ID %s" % uid
        rows = [[{"text": "🚫 确认移除", "callback_data": "kk:%s:%d" % (uid, page)},
                 {"text": "↩️ 返回列表", "callback_data": "up:%d" % page}]]
        self._edit_owner_msg(msg, text, rows)
        self._answer(cqid, "")

    def admin_action(self, cq, data):
        """管理员按「同意 / 拒绝 / 踢除」。调用前已确认按键的人就是管理员本人。
        改名单的部分在锁内完成，发消息（通知对方、回复管理员）在锁外进行。"""
        cqid = cq.get("id")
        msg = cq.get("message") or {}
        act, _, target = data.partition(":")
        page = None
        if act == "kk" and ":" in target:
            # v30：新列表里的「🚫 确认移除」带页码 kk:<uid>:<page>；旧消息的 kk:<uid> 仍兼容
            target, _, ptxt = target.partition(":")
            try:
                page = int(ptxt)
            except ValueError:
                page = 1
        if not re.fullmatch(r"\d{1,20}", target) or target == owner_id():
            self._answer(cqid, "无效操作。")
            return
        base = _strip_prefix(msg.get("text") or "")
        now = time.time()
        outcome = "invalid"
        n_auth = 0
        with STATE_LOCK:
            st = load_state() or {}
            auth = st.get("authorized") if isinstance(st.get("authorized"), dict) else {}
            pend = st.get("pending") if isinstance(st.get("pending"), dict) else {}
            rej = st.get("rejected") if isinstance(st.get("rejected"), dict) else {}
            usel = st.get("user_selected") if isinstance(st.get("user_selected"), dict) else {}
            if act == "ap":
                if target in auth:
                    outcome = "ap_already"
                elif target in pend and _pending_live(pend.get(target), now):
                    # v29：只能同意当前仍在等待审核的申请（被拒绝后需对方重新申请）
                    auth[target] = {"since": int(now)}
                    pend.pop(target, None)
                    rej.pop(target, None)
                    st.update({"authorized": auth, "pending": pend, "rejected": rej})
                    save_state(st)
                    outcome, n_auth = "ap_ok", len(auth)
                else:
                    outcome = "ap_gone"
            elif act == "rj":
                if target in auth:
                    outcome = "rj_isauth"
                elif target in pend:
                    pend.pop(target, None)
                    rej.pop(target, None)  # v29：拒绝后不设冷却，对方可以马上再次申请
                    st.update({"pending": pend, "rejected": rej})
                    save_state(st)
                    outcome = "rj_ok"
                else:
                    outcome = "rj_gone"
            elif act == "kk":
                if target in auth:
                    auth.pop(target, None)
                    usel.pop(target, None)
                    rej.pop(target, None)  # v31：被踢除的人也可以马上再次申请，不设冷却
                    st.update({"authorized": auth, "user_selected": usel, "rejected": rej})
                    save_state(st)
                    outcome, n_auth = "kk_ok", len(auth)
                else:
                    outcome = "kk_gone"
        if act in ("ap", "rj"):
            # v29：审核申请已处理或已失效，取消置顶这一条（踢除按钮在 /users 列表上，不处理）
            self._unpin_owner_msg(msg)
        if outcome == "ap_already":
            self._answer(cqid, "该用户已经是授权用户。")
            self._edit_owner_msg(msg, "✅ 已同意：" + base)
        elif outcome == "ap_ok":
            ok = self._notify_user(target, "已通过审核，可以使用了。\n点下方「%s」查看最近 5 封邮件，「%s」选择邮箱；新邮件会自动推送给你。"
                                   % (BUTTON_TEXT, SWITCH_TEXT), keyboard=True)
            self._answer(cqid, "已同意")
            self._edit_owner_msg(msg, "✅ 已同意：" + base + ("" if ok else "\n⚠️ 通知对方失败（对方可能还没打开和机器人的对话）"))
            log("已同意 1 个使用申请，当前授权用户 %d 人" % n_auth)
        elif outcome == "ap_gone":
            self._answer(cqid, "这个申请已失效，请让对方重新发消息申请。")
            self._edit_owner_msg(msg, "⚠️ 申请已失效：" + base)
        elif outcome == "rj_isauth":
            self._answer(cqid, "该用户已经是授权用户，要移除请用 /users。")
        elif outcome == "rj_ok":
            self._notify_user(target, "申请未通过。")
            self._answer(cqid, "已拒绝")
            self._edit_owner_msg(msg, "❌ 已拒绝：" + base)  # v29：不再保留「改为同意」按钮
            log("已拒绝 1 个使用申请")
        elif outcome == "rj_gone":
            self._answer(cqid, "这个申请已失效。")
            self._edit_owner_msg(msg, "⚠️ 申请已失效：" + base)
        elif outcome == "kk_ok" and page is not None:
            self._notify_user(target, "你的使用权限已被移除。", remove_keyboard=True)
            self._answer(cqid, "已移除")
            text, rows = self.build_users_page(page)  # 页码超出时自动回到最后一页；无人时显示空状态
            self._edit_owner_msg(msg, text, rows or None)
            log("已移除 1 个用户，当前授权用户 %d 人" % n_auth)
        elif outcome == "kk_gone" and page is not None:
            self._answer(cqid, "该用户已不在授权名单中。")
            text, rows = self.build_users_page(page)
            self._edit_owner_msg(msg, text, rows or None)
        elif outcome == "kk_ok":
            self._notify_user(target, "你的使用权限已被移除。", remove_keyboard=True)
            self._answer(cqid, "已踢除")
            self._edit_owner_msg(msg, "🚫 已踢除：" + base)
            log("已踢除 1 个用户，当前授权用户 %d 人" % n_auth)
        elif outcome == "kk_gone":
            self._answer(cqid, "该用户已不在授权列表中。")
            self._edit_owner_msg(msg, "🚫 已踢除：" + base)
        else:
            self._answer(cqid, "无效操作。")

    def handle_message(self, upd):
        msg = upd.get("message") if isinstance(upd, dict) else None
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") or {}
        frm = msg.get("from") or {}
        if chat.get("type") == "private":
            remember_user_from(frm)
        cid = chat.get("id")
        # 只处理私聊；群组、频道一律忽略
        if chat.get("type") != "private" or not isinstance(cid, int) or frm.get("id") != cid or frm.get("is_bot"):
            return
        uid = str(cid)
        if uid == owner_id():
            role = "owner"
        elif uid in authorized_ids(load_state()):
            role = "user"
        else:
            self.request_access(uid, frm)
            return
        kind = classify_command(msg.get("text"))
        if kind is None:
            return
        if time.time() - float(msg.get("date", 0) or 0) > STALE_SECONDS:
            return
        if kind == "find":
            self.reply_find(uid, find_keyword(msg.get("text")))
        elif kind == "stopfind":
            self.reply_stopfind(uid)
        elif kind == "users":
            if role == "owner":
                self.show_users()
            else:
                tg_send_text_kb(self.tg, uid, "此命令仅管理员可用。")
        elif kind == "start":
            self.show_keyboard(uid)
        elif kind == "switch":
            self.show_switch(uid)
        else:
            self.reply_recent5(uid)

    def handle_version_ack(self, cq, data=""):
        """v34：管理员点「查看更新版本」：弹出该版本的更新内容（弹窗）。
        提示消息保留不删，之后可以随时再点开查看。
        只看 callback_data（ver_ack:<版本>），重启后的运行里点旧提示也能正常处理。"""
        cqid = cq.get("id")
        frm = cq.get("from") or {}
        msg = cq.get("message") if isinstance(cq.get("message"), dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        fid = frm.get("id")
        owner = owner_id()
        is_owner = (isinstance(fid, int) and bool(owner) and str(fid) == owner
                    and not frm.get("is_bot")
                    and (not chat or (chat.get("type") == "private" and str(chat.get("id")) == owner)))
        if not is_owner:
            self._answer(cqid)  # 非管理员：静默应答，不弹窗
            return
        ver = str(data).split(":", 1)[1].strip() if ":" in str(data) else ""
        text = VERSION_CHANGELOGS.get(ver) or APP_CHANGELOG
        self._answer(cqid, update_popup_text(text), show_alert=True, limit=UPDATE_POPUP_LIMIT)
        # 提示消息保留，方便之后再点开查看

    def handle_callback(self, cq):
        data = str(cq.get("data") or "")
        if data.startswith(UPDATE_CALLBACK_PREFIX):
            self.handle_version_ack(cq, data)
            return
        frm = cq.get("from") or {}
        if ((cq.get("message") or {}).get("chat") or {}).get("type") == "private":
            remember_user_from(frm)
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        fid = frm.get("id")
        cqid = cq.get("id")
        # 只处理私聊里的按键；群组一律忽略
        if chat.get("type") != "private" or not isinstance(fid, int) or chat.get("id") != fid or frm.get("is_bot"):
            return
        uid = str(fid)
        if uid == owner_id():
            role = "owner"
        elif uid in authorized_ids(load_state()):
            role = "user"
        else:
            self._answer(cqid)
            self.request_access(uid, frm)
            return
        if data[:3] in ("ap:", "rj:", "kk:", "up:", "uk:"):
            if role != "owner":
                self._answer(cqid, "只有管理员可以操作。")
                return
            if data[:3] in ("up:", "uk:"):
                self.users_page_action(cq, data)
                return
            self.admin_action(cq, data)
            return
        text = None
        if data.startswith("mb:"):
            key = data[3:]
            target = None
            for e, _c in ACCOUNTS:
                if account_key(e) == key:
                    target = e
                    break
            if target is None:
                # 邮箱已不在列表中：仍提示用户重新选择
                text = "⚠️ 该邮箱已不在列表中，请重新点「%s」。" % SWITCH_TEXT
                self._answer(cqid, text)
                tg_send_text_kb(self.tg, uid, text)
                self.replies += 1
                return
            # v23：先看该用户当前选的是不是这个邮箱
            try:
                already = account_key(selected_account_for(prepare_accounts_state(load_state()), uid)[0]) == key
            except Exception:
                already = False

            def _sel(st, key=key, role=role, uid=uid):
                if role == "owner":
                    st["selected"] = key
                else:
                    us = st.get("user_selected") if isinstance(st.get("user_selected"), dict) else {}
                    us[uid] = key
                    st["user_selected"] = us
            if not already:
                update_state(_sel)
            # v23：只弹一个简短提示，并就地更新菜单按钮；不再另发「✅ 已切换到：…」消息
            self._answer(cqid, "已是当前邮箱" if already else "已切换")
            self.refresh_switch_menu(uid, msg)
            return
        self._answer(cqid, text)
        if text:
            tg_send_text_kb(self.tg, uid, text)
            self.replies += 1



def advance(state, updates):
    ids = [u.get("update_id") for u in updates if isinstance(u, dict) and isinstance(u.get("update_id"), int)]
    if ids:
        state["tg_offset"] = max(ids) + 1


def initial_updates(bot, state):
    """本功能第一次启动（没有保存过 offset）：清掉以前积压的消息，最多回复一次，只显示按钮。"""
    ups = bot.get_updates(None, 0)
    if ups is None:
        return  # 读取失败，下次再初始化
    now = time.time()
    fresh = 0
    for u in ups:
        msg = authorized(u, bot.chat_id)
        if msg is None:
            continue
        if classify_command(msg.get("text")) is None:
            continue
        if now - float(msg.get("date", 0) or 0) <= STALE_SECONDS:
            fresh += 1

    def _init(st):
        advance(st, ups)
        st["tg_offset_init"] = True
        if "tg_offset" not in st:
            st["tg_offset"] = None  # 没有积压消息；标记已初始化
    new = update_state(_init)
    state.clear()
    state.update(new)
    if fresh:
        bot.show_keyboard()
    log("按钮功能已初始化：清理了 %d 条以前的消息，其中最近 10 分钟内的有效消息 %d 条%s"
        % (len(ups), fresh, "，已显示按钮一次" if fresh else ""))


def lane_key_for(u):
    """每个已授权用户（和管理员）一条车道；陌生人共用一条，避免被刷出一堆线程。"""
    try:
        node = u.get("callback_query") if isinstance(u.get("callback_query"), dict) else u.get("message")
        fid = (node or {}).get("from", {}).get("id")
        if isinstance(fid, int):
            s = str(fid)
            if s == owner_id() or s in authorized_ids(load_state()):
                return s
    except Exception:
        pass
    return "_stranger"


def _process_update(bot, u):
    try:
        cq = u.get("callback_query") if isinstance(u, dict) else None
        if isinstance(cq, dict):
            bot.handle_callback(cq)
        else:
            bot.handle_message(u)
    except SystemExit:
        raise
    except Exception as e:
        log("错误：处理一条 Telegram 消息时出错（%s）" % type(e).__name__)


def handle_updates(bot, state, updates):
    """逐条确认（先保存 offset，再交给对应用户的车道处理，保证同一次按键不会被回复两次）。
    不同用户的请求同时处理；同一个用户的请求按顺序处理。"""
    for u in updates:
        uid = u.get("update_id") if isinstance(u, dict) else None
        if isinstance(uid, int):
            def _ack(st, uid=uid):
                st["tg_offset"] = uid + 1
            new = update_state(_ack)
            state.clear()
            state.update(new)
        if isinstance(u, dict):
            LANES.submit(lane_key_for(u), lambda u=u: _process_update(bot, u))


def check_mail_once(state, tg, chat_id, first_check):
    """检查一次新邮件。返回 (state, 致命错误码或 None, 是否登录/连接失败)。"""
    M, err = connect_and_login()
    if err:
        handle_login_failure(state, err)
        return load_state() or state, 2, True
    img_dir = tempfile.mkdtemp(prefix="mail163_")
    try:
        typ, _ = M.select("INBOX", readonly=True)
        if typ != "OK":
            log("错误：无法打开收件箱")
            return state, 4, False
        uv = uidvalidity(M)
        all_uids = uid_search_all(M)
        max_uid = all_uids[-1] if all_uids else 0
        tess = fr.find_tesseract()
        lang = "chi_sim+eng"
        if tess:
            langs = fr.tesseract_langs(tess)
            keep = [l for l in lang.split("+") if not langs or l in langs]
            lang = "+".join(keep) or "eng"

        first_test = first_check and (os.environ.get("FIRST_RUN_SEND_LATEST") or "").strip().lower() in ("1", "true", "yes")
        # 只有带邮箱进度的状态才算“有上次记录”；只有 offset 的状态视为没有邮箱进度
        mail_state = state if (state is not None and "uidvalidity" in state) else None
        sent_prev = set(int(x) for x in (mail_state or {}).get("sent", []))
        to_send = []
        new_state = dict(state) if state else {}

        if mail_state is not None and str(mail_state.get("uidvalidity", "")) == uv:
            mode = "正常"
            last_uid = int(mail_state.get("last_uid", 0) or 0)
            to_send = [u for u in all_uids if u > last_uid and u not in sent_prev]
        elif mail_state is None and first_check and previous_runs() == 0:
            mode = "首次运行"
            if first_test and all_uids:
                to_send = [all_uids[-1]]
        else:
            mode = "缓存丢失"
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes())
            for u in uid_search_since(M):
                dt = fetch_meta(M, u)
                if dt is None or dt < cutoff:
                    continue
                to_send.append(u)
            sent_prev = set() if (mail_state is None or str(mail_state.get("uidvalidity", "")) != uv) else sent_prev

        ok_count = 0
        photos = 0
        failed = 0
        sent_now = set()
        verdicts_sent = []
        img_total_sent = 0
        att_total_sent = 0
        for _k in PAYER_COUNTS:
            PAYER_COUNTS[_k] = 0
        for i, uid in enumerate(sorted(to_send), 1):
            raw = fetch_body(M, uid)
            if not raw:
                failed += 1
                continue
            ok, ph, _v = send_one_mail_kb(tg, chat_id, i, raw, img_dir, tess, lang, uid)
            photos += ph
            img_total_sent += count_images(raw)
            att_total_sent += count_attachments(raw)
            if ok:
                ok_count += 1
                sent_now.add(uid)
                verdicts_sent.append(_v)
            else:
                failed += 1

        if failed == 0:
            progress = max(max_uid, int(new_state.get("last_uid", 0) or 0)) if mode == "正常" else max_uid
        else:
            first_failed = min(u for u in to_send if u not in sent_now)
            progress = first_failed - 1
            if mode == "首次运行":
                progress = max_uid
        if ok_count:
            counts = {"官方": 0, "可疑": 0, "未验证": 0}
            for v in verdicts_sent:
                counts[v] = counts.get(v, 0) + 1
            tg_send_text_kb(tg, chat_id, "📊 汇总：共 %d 封新邮件；✅ 官方 %d，⚠️ 可疑 %d，❔ 未验证 %d；图片 %d 张，已发送 %d 张；附件 %d 个%s。"
                            % (ok_count, counts.get("官方", 0), counts.get("可疑", 0), counts.get("未验证", 0),
                               img_total_sent, photos, att_total_sent, payer_summary_text()))
        new_state["last_uid"] = progress
        new_state["sent"] = sorted(sent_prev | sent_now)[-KEEP_SENT:]
        new_state["uidvalidity"] = uv
        save_state(new_state)

        if mode == "首次运行":
            log("首次运行：已记录当前进度，不发送旧邮件。" + ("已发送最新 1 封作为测试。" if to_send and ok_count else ""))
        elif mode != "正常":
            log("没有找到上次的进度记录（缓存丢失或 UIDVALIDITY 变化）：只检查最近 %d 分钟内的邮件。" % lookback_minutes())
        if to_send or mode != "正常" or failed:
            log("新邮件 %d 封，已发送 %d 条，图片 %d 张%s" % (len(to_send), ok_count, photos,
                                                        ("，发送失败 %d 封（下次重试）" % failed) if failed else ""))
        return new_state, (None if failed == 0 else 3), False
    except Exception as e:
        log("错误：处理邮件时出错（%s）" % type(e).__name__)
        return load_state() or state, None, False
    finally:
        shutil.rmtree(img_dir, ignore_errors=True)
        try:
            M.logout()
        except Exception:
            pass


def send_one_mail_kb(tg, chat_id, idx, raw, img_dir, tess, lang, uid=None):
    return send_recent_mail(tg, chat_id, idx, raw, img_dir, tess, lang, uid)


def maybe_send_update_notice(tg, chat_id):
    """v34：版本号和 state.json 里记录的 notified_version 不同时，只给管理员发一条
    「🆕 机器人已更新（版本）」提示（带一个内联按钮）。发送成功才记录版本号，
    失败则不记录，下次运行再试。以前版本的提示消息一直保留，不删除。返回是否本次发送了提示。"""
    owner = owner_id()
    if not owner or str(chat_id) != owner:
        return False
    with STATE_LOCK:
        st = load_state() or {}
        if st.get("notified_version") == APP_VERSION:
            return False
    data = {
        "chat_id": owner,
        "text": UPDATE_NOTICE_TEXT,
        "reply_markup": json.dumps({"inline_keyboard": [[{"text": UPDATE_NOTICE_BUTTON,
                                                          "callback_data": UPDATE_CALLBACK_PREFIX + APP_VERSION}]]},
                                   ensure_ascii=False),
    }
    try:
        tg.call("sendMessage", data)
    except Exception as e:  # noqa: BLE001
        log("提示：版本更新提示发送失败（%s），下次运行重试" % type(e).__name__)
        return False

    def _mark(st):
        st["notified_version"] = APP_VERSION
    update_state(_mark)
    log("已向管理员发送一次版本更新提示（%s）" % APP_VERSION)
    return True


def main_loop():
    import signal
    fr.setup_stdout()
    mask_secrets()
    for k in ("MAIL163_EMAIL", "MAIL163_AUTHCODE", "TG_BOT_TOKEN", "TG_CHAT_ID"):
        SECRETS[k] = os.environ.get(k, "").strip()
    missing = [k for k in ("TG_BOT_TOKEN", "TG_CHAT_ID") if not SECRETS[k]]
    ACCOUNTS[:] = parse_mail_accounts()
    if not ACCOUNTS:
        missing.append("MAIL_ACCOUNTS（或 MAIL163_EMAIL + MAIL163_AUTHCODE）")
    if missing:
        log("错误：缺少必需的 Secrets：" + "、".join(missing))
        return 1
    log("邮箱 %d 个" % len(ACCOUNTS))
    fr._SECRET = ACCOUNTS[0][1]
    _install_multi_scrub([c for _e, c in ACCOUNTS] + [e for e, _c in ACCOUNTS])
    PAYER["name"] = os.environ.get("PAYER_NAME", "").strip()
    for k in PAYER_COUNTS:
        PAYER_COUNTS[k] = 0
    chat_id = SECRETS["TG_CHAT_ID"]
    if not re.fullmatch(r"-?\d+", chat_id):
        log("错误：TG_CHAT_ID 格式不正确（应为数字）")
        return 1

    def _term(signum, frame):
        raise SystemExit(0)
    try:
        signal.signal(signal.SIGTERM, _term)
    except Exception:
        pass

    run_seconds = env_int("RUN_SECONDS", 270, 1)
    mail_interval = env_int("MAIL_CHECK_SECONDS", 60, 5)
    poll_timeout = env_int("TG_POLL_TIMEOUT", 25, 0)
    keepalive = _env_float("IMAP_KEEPALIVE_SECONDS", 30.0)
    drain_seconds = env_int("DRAIN_SECONDS", 90, 1)
    start = time.monotonic()
    deadline = start + run_seconds
    RUN_DEADLINE["t"] = deadline
    RUN_DEADLINE["secs"] = run_seconds

    state = load_state()
    limited = LimitedTG(tg_client())
    tg = GuardTG(limited)
    bot = Bot(tg, chat_id)
    try:
        maybe_send_update_notice(tg, chat_id)
    except Exception as e:  # noqa: BLE001
        log("提示：版本更新提示处理出错（%s）" % type(e).__name__)
    stop = threading.Event()
    box = {"rc": 0, "checks": 0}
    for acct in ACCOUNTS:
        session_for(acct)
    keeper = threading.Thread(target=keeper_loop, args=(stop, keepalive), name="keeper", daemon=True)
    keeper.start()
    try:
        resume_find_jobs(bot)
    except Exception as e:  # noqa: BLE001
        log("提示：恢复查找任务出错（%s）" % type(e).__name__)

    def checker():
        st = state
        first = True
        while not stop.is_set():
            try:
                st, code = check_all_accounts(st, tg, chat_id, first)
                box["checks"] += 1
                box["rc"] = code or 0  # 以最近一次检查为准：中途断线但已自动恢复的，本次运行不算失败
            except Exception as e:  # noqa: BLE001
                log("错误：检查邮件线程出错（%s）" % type(e).__name__)
            first = False
            if stop.wait(mail_interval):
                break

    chk = threading.Thread(target=checker, name="checker", daemon=True)
    chk.start()
    try:
        cur = load_state() or {}
        if not cur.get("tg_offset_init"):
            initial_updates(bot, cur)

        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            remaining = deadline - now
            cur = load_state() or {}
            if bot.conflict or not cur.get("tg_offset_init"):
                time.sleep(max(0.0, min(remaining, 5)))
                if not cur.get("tg_offset_init") and not bot.conflict:
                    initial_updates(bot, cur)
                continue
            t = int(min(poll_timeout, remaining))
            if t <= 0:
                if remaining < 1:
                    break
                time.sleep(min(0.5, max(0.0, remaining)))
                continue
            ups = bot.get_updates(cur.get("tg_offset"), t)
            if ups is None:
                time.sleep(min(5, max(0.0, deadline - time.monotonic())))
                continue
            if ups:
                handle_updates(bot, cur, ups)
    except SystemExit:
        pass
    finally:
        stop.set()
        end = time.monotonic() + drain_seconds
        chk.join(max(0.0, end - time.monotonic()))
        left = LANES.drain(max(0.0, end - time.monotonic()))
        finish_find_jobs(max(0.0, end - time.monotonic()))
        if left or chk.is_alive():
            log("提示：收尾时还有 %d 项没做完（超过 %d 秒），已放弃" % (left + (1 if chk.is_alive() else 0), drain_seconds))
        for s in list(SESSIONS.values()):
            s.close()
        keeper.join(2)
        st = load_state()
        if st is not None:
            save_state(st)
    logins = sum(s.logins for s in SESSIONS.values())
    drops = sum(s.drops for s in SESSIONS.values())
    log("本次在线 %d 秒，检查邮件 %d 次，回复按钮请求 %d 次" % (int(time.monotonic() - start), box["checks"], bot.recent_requests))
    log("邮箱登录 %d 次（断线重连 %d 次），同时处理的用户线 %d 条，Telegram 限流重试 %d 次"
        % (logins, drops, LANES.count(), limited.retries_429))
    if STATS.get("others_failed"):
        log("提示：有 %d 封邮件发送给其他授权用户失败（不影响管理员和其他人）" % STATS["others_failed"])
    return box["rc"]



# ---------------- v4：标题栏截图 ----------------

HEADER_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]
_FONT_CACHE = {}
_HEADER_WARNED = {"done": False}


def find_cjk_font(bold=False):
    key = "bold" if bold else "regular"
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    cands = list(HEADER_FONT_CANDIDATES)
    if bold:
        cands = ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"] + cands
    env = os.environ.get("HEADER_FONT", "").strip()
    if env:
        cands.insert(0, env)
    found = None
    for p in cands:
        if os.path.isfile(p):
            found = p
            break
    if not found:
        try:
            import subprocess
            out = subprocess.run(["fc-list", ":lang=zh", "file"], capture_output=True, text=True, timeout=10).stdout
            files = [l.split(":")[0].strip() for l in out.splitlines() if l.strip()]
            files.sort(key=lambda f: (0 if ("Bold" in f) == bold else 1, 0 if f.endswith((".ttc", ".otf", ".ttf")) else 1))
            found = files[0] if files else None
        except Exception:
            found = None
    _FONT_CACHE[key] = found
    return found


def _load_font(path, size):
    from PIL import ImageFont
    # Noto CJK ttc: index 0 is JP; SC is usually index 2. Try SC first, fall back to 0.
    if path.lower().endswith(".ttc") and "noto" in os.path.basename(path).lower():
        for idx in (2, 0):
            try:
                return ImageFont.truetype(path, size, index=idx)
            except Exception:
                continue
    return ImageFont.truetype(path, size)


def _wrap(draw, text, font, max_w, max_lines=4):
    lines, cur = [], ""
    for ch in text:
        if draw.textlength(cur + ch, font=font) <= max_w:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if len(lines) < max_lines and cur:
        lines.append(cur)
    elif len(lines) >= max_lines:
        # truncated
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_w:
            last = last[:-1]
        lines[-1] = last + "…"
    return lines or [""]


VERDICT_STYLE = {
    "官方": {"bg": (22, 150, 80), "label": "官方", "icon": "check"},
    "可疑": {"bg": (230, 126, 20), "label": "可疑", "icon": "warn"},
    "未验证": {"bg": (120, 128, 140), "label": "未验证", "icon": "question"},
}


def render_header_card(idx, frm, subj, date, verdict, reason, out_path, payer_lines=None):
    """生成标题栏截图 PNG。成功返回路径，失败返回 None（调用方退回纯文字）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        if not _HEADER_WARNED["done"]:
            log("提示：未安装 Pillow，标题栏截图改为纯文字发送")
            _HEADER_WARNED["done"] = True
        return None
    reg = find_cjk_font(False)
    bold = find_cjk_font(True) or reg
    if not reg:
        if not _HEADER_WARNED["done"]:
            log("提示：没有找到中文字体，标题栏截图改为纯文字发送")
            _HEADER_WARNED["done"] = True
        return None
    try:
        S = 2  # 2x 清晰度
        W = 900 * S
        pad = 32 * S
        label_w = 175 * S
        f_title = _load_font(bold, 24 * S)
        f_label = _load_font(reg, 24 * S)
        f_value = _load_font(reg, 26 * S)
        f_value_b = _load_font(bold, 27 * S)
        f_badge = _load_font(bold, 34 * S)
        f_small = _load_font(reg, 21 * S)

        probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
        value_w = W - pad * 2 - label_w
        rows = [
            ("寄件人", frm or "(未知)", f_value_b),
            ("主题", subj or "(无主题)", f_value),
            ("时间（北京）", date or "", f_value),
        ]
        wrapped = [_wrap(probe, v, fnt, value_w, 4 if lab == "主题" else 3) for lab, v, fnt in rows]
        line_h = 38 * S
        row_gap = 16 * S
        style = VERDICT_STYLE.get(verdict, VERDICT_STYLE["未验证"])
        reason_lines = _wrap(probe, reason, f_small, W - pad * 2 - 20 * S, 3) if reason else []
        payer_draw = []
        for pl in (payer_lines or []):
            # 字体可能没有 emoji 字形，图片里去掉 emoji，用颜色区分结果
            pl = pl.replace("✅", "").replace("❌", "").replace("❔", "").strip()
            payer_draw += _wrap(probe, pl, f_label, W - pad * 2 - 16 * S, 2)

        header_h = 76 * S
        rows_h = sum(len(w) * line_h + row_gap for w in wrapped)
        badge_h = 76 * S
        reason_h = (len(reason_lines) * 30 * S + 10 * S) if reason_lines else 0
        H = header_h + 22 * S + rows_h + 8 * S + badge_h + reason_h + 26 * S + len(payer_draw) * 34 * S + (8 * S if payer_draw else 0)

        img = Image.new("RGB", (W, H), (236, 240, 245))
        d = ImageDraw.Draw(img)
        # 卡片
        m = 12 * S
        d.rounded_rectangle((m, m, W - m, H - m), radius=22 * S, fill=(255, 255, 255), outline=(214, 220, 228), width=2)
        # 顶部色条
        d.rounded_rectangle((m, m, W - m, m + header_h), radius=22 * S, fill=(38, 70, 120))
        d.rectangle((m, m + header_h - 22 * S, W - m, m + header_h), fill=(38, 70, 120))
        d.text((pad + 6 * S, m + header_h // 2), "邮件标题栏", font=f_title, fill=(255, 255, 255), anchor="lm")
        tag = "第 %d 封" % idx
        tw = d.textlength(tag, font=f_title)
        d.rounded_rectangle((W - pad - tw - 28 * S, m + 18 * S, W - pad + 4 * S, m + header_h - 18 * S),
                            radius=20 * S, fill=(255, 255, 255))
        d.text((W - pad - tw / 2 - 12 * S, m + header_h // 2), tag, font=f_title, fill=(38, 70, 120), anchor="mm")

        y = m + header_h + 22 * S
        for (lab, _v, fnt), lines in zip(rows, wrapped):
            d.text((pad + 6 * S, y + line_h // 2), lab, font=f_label, fill=(110, 118, 130), anchor="lm")
            for ln in lines:
                d.text((pad + label_w, y + line_h // 2), ln, font=fnt, fill=(28, 32, 40), anchor="lm")
                y += line_h
            y += row_gap
            d.line((pad, y - row_gap // 2, W - pad, y - row_gap // 2), fill=(236, 239, 243), width=2)

        # 验证徽章
        y += 8 * S
        label = style["label"]
        icon_d = 40 * S
        text_w = d.textlength(label, font=f_badge)
        bw = 26 * S + icon_d + 14 * S + text_w + 30 * S
        bx0 = pad
        by0 = y
        d.rounded_rectangle((bx0, by0, bx0 + bw, by0 + badge_h), radius=badge_h // 2, fill=style["bg"])
        cx = bx0 + 26 * S + icon_d // 2
        cy = by0 + badge_h // 2
        r = icon_d // 2
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(255, 255, 255))
        col = style["bg"]
        lw = 5 * S
        if style["icon"] == "check":
            d.line((cx - 17 * S // 2 * 2, cy + 1 * S, cx - 5 * S, cy + 12 * S), fill=col, width=lw)
            d.line((cx - 5 * S, cy + 12 * S, cx + 18 * S, cy - 12 * S), fill=col, width=lw)
        elif style["icon"] == "warn":
            d.line((cx, cy - 17 * S, cx, cy + 5 * S), fill=col, width=lw + S)
            d.ellipse((cx - 4 * S, cy + 11 * S, cx + 4 * S, cy + 19 * S), fill=col)
        else:
            qf = _load_font(bold, 32 * S)
            d.text((cx, cy), "?", font=qf, fill=col, anchor="mm")
        d.text((bx0 + 26 * S + icon_d + 14 * S, cy), label, font=f_badge, fill=(255, 255, 255), anchor="lm")
        y = by0 + badge_h

        if reason_lines:
            y += 10 * S
            for ln in reason_lines:
                d.text((pad + 8 * S, y), ln, font=f_small, fill=(90, 96, 106))
                y += 30 * S
        if payer_draw:
            y += 8 * S
            for ln in payer_draw:
                col = (22, 130, 70) if "相符）" in ln else ((200, 40, 40) if "不是指定实名" in ln else (100, 106, 116))
                d.text((pad + 8 * S, y), ln, font=f_label, fill=col)
                y += 34 * S
        img.save(out_path, "PNG", optimize=True)
        return out_path
    except Exception as e:
        if not _HEADER_WARNED["done"]:
            log("提示：生成标题栏截图失败（%s），改为纯文字发送" % type(e).__name__)
            _HEADER_WARNED["done"] = True
        return None



# ---------------- v5：PDF 付款方实名核对 ----------------

PAYER = {"name": ""}
PAYER_COUNTS = _TLDict({"相符": 0, "不符": 0, "未读取": 0})


def payer_enabled():
    return bool(PAYER["name"])


def _norm_name(s):
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"\s+", "", s)


def _clean_text(t):
    import unicodedata
    t = unicodedata.normalize("NFKC", t or "")
    t = t.replace("\u3000", " ")
    return t


def _run(cmd, timeout=60):
    import subprocess
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return -1, b"", type(e).__name__.encode()


def _ocr_psm(tess, path, lang):
    import subprocess
    try:
        p = subprocess.run([tess, path, "-", "-l", lang, "--psm", "6"], capture_output=True, timeout=120)
        return p.stdout.decode("utf-8", "replace")
    except Exception:
        return ""


def pdf_texts(path, tess, lang, allow_ocr=True):
    """返回 (文本列表, 错误原因或 None)。文本列表按优先级：pdftotext -layout、pdftotext 原始、OCR。"""
    texts = []
    rc, out, err = _run(["pdftotext", "-layout", path, "-"])
    if rc != 0 and (b"password" in err.lower() or b"encrypted" in err.lower()):
        return [], "PDF 已加密"
    if rc != 0 and b"pdftotext" not in err and rc == -1:
        pass
    if rc != 0 and not shutil.which("pdftotext"):
        return [], "未安装 pdftotext"
    if rc == 0:
        texts.append(out.decode("utf-8", "replace"))
    rc2, out2, _ = _run(["pdftotext", path, "-"])
    if rc2 == 0:
        texts.append(out2.decode("utf-8", "replace"))
    if any(len(re.sub(r"\s+", "", t)) >= 20 for t in texts):
        return texts, None
    # 没有文字：可能是扫描件，渲染前两页后 OCR
    if not allow_ocr:
        return texts, None  # v18：/find 扫描时不做 OCR
    if not tess:
        return texts, "PDF 没有文字且无法识别（未安装 OCR）"
    import tempfile
    d = tempfile.mkdtemp(prefix="pdfocr_")
    try:
        rc3, _, err3 = _run(["pdftoppm", "-r", "200", "-png", "-f", "1", "-l", "2", path, os.path.join(d, "p")], timeout=120)
        if rc3 != 0:
            return texts, "PDF 无法读取"
        ocr_all = []
        for fn in sorted(os.listdir(d)):
            if fn.endswith(".png"):
                t = _ocr_psm(tess, os.path.join(d, fn), "chi_sim" if "chi_sim" in (lang or "") else lang)
                if t and not t.startswith("[识别失败"):
                    ocr_all.append(t)
        if ocr_all:
            texts.append("\n".join(ocr_all))
            return texts, None
        return texts, "PDF 没有可识别的文字"
    finally:
        shutil.rmtree(d, ignore_errors=True)


_NAME_RE = re.compile(r"账\s*户\s*名\s*[:：]?\s*(.*)")


def parse_payer_name(text):
    """从回单文字中取付款方账户名。返回 (名字或 None, 原因或 None)。"""
    t = _clean_text(text)
    lines = [l for l in t.splitlines()]
    joined = "\n".join(lines)
    compact = re.sub(r"\s+", "", joined)
    # OCR 可能把“付款方”认错一两个字：有“回单”且有“账户名”也视为回单
    if "付款方" not in compact and not ("回单" in compact and "账户名" in compact):
        return None, "不是可识别的转账电子回单"
    # 收款方位置
    recv_pos = None
    m = re.search(r"收\s*款\s*方", joined)
    if not m:
        # OCR 认错“收款方”时，用第二个“账户名”的位置作为收款方区域的开始
        occ = [x.start() for x in re.finditer(r"账\s*户\s*名", joined)]
        if len(occ) >= 2:
            class _M:
                def __init__(self, p): self.p = p
                def start(self): return self.p
            m = _M(occ[1])
    if m:
        recv_pos = m.start()
    # 找出所有 账户名
    found = []
    offset = 0
    for i, line in enumerate(lines):
        for mm in re.finditer(r"账\s*户\s*名", line):
            rest = line[mm.end():]
            rest = re.sub(r"^\s*[:：]?\s*", "", rest)
            # 名字截止到 2 个以上空格（layout 模式下旁边的列）或行尾
            name = re.split(r"\s{2,}", rest.strip())[0].strip() if rest.strip() else ""
            if not name:
                # 名字可能在下一行
                for j in range(i + 1, min(i + 3, len(lines))):
                    cand = lines[j].strip()
                    if cand and "账" not in cand and "付" not in cand and "收" not in cand:
                        name = re.split(r"\s{2,}", cand)[0].strip()
                        break
            found.append((offset + mm.start(), name))
        offset += len(line) + 1
    if not found:
        return None, "未找到账户名"
    before = [f for f in found if recv_pos is None or f[0] < recv_pos]
    if not before:
        return None, "付款方区域没有账户名"
    # 第一个出现在收款方之前的账户名即付款方账户名（即使“付款方”标签在其后的行）
    name = before[0][1]
    if not name:
        return None, "账户名为空"
    # 去掉可能粘连的后续字段
    name = re.split(r"账\s*号|账户类型|开户机构", name)[0].strip()
    if not _norm_name(name):
        return None, "账户名为空"
    return name, None


def check_pdf_payer(payload, tess, lang):
    """返回 (状态, 说明行)。状态：相符 / 不符 / 未读取。"""
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="payer_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        texts, err = pdf_texts(path, tess, lang)
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    if err:
        return "未读取", "❔ 未能读取付款方（%s）" % err
    reason = None
    names = []
    for t in texts:
        name, why = parse_payer_name(t)
        if name:
            names.append(name)
        elif reason is None:
            reason = why
    if not names:
        return "未读取", "❔ 未能读取付款方（%s）" % (reason or "未找到付款方账户名")
    expected = _norm_name(PAYER["name"])
    # 任一提取方式读到的名字相符即相符（layout 与原始模式结果应一致）
    for n in names:
        nn = _norm_name(n)
        if nn == expected:
            return "相符", "✅ 付款方是指定实名：%s" % nn
    n = names[0]
    nn = _norm_name(n)
    if any(ch in nn for ch in "*＊×#"):
        return "未读取", "❔ 未能读取付款方（账户名被部分隐藏：%s）" % nn
    if len(set(_norm_name(x) for x in names)) > 1:
        return "未读取", "❔ 未能读取付款方（不同方式读到的名字不一致）"
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", nn) or (re.search(r"[\u4e00-\u9fff]", expected) and not re.search(r"[\u4e00-\u9fff]", nn)):
        return "未读取", "❔ 未能读取付款方（识别结果不像姓名）"
    return "不符", "❌ 付款方不是指定实名：%s" % nn


def is_pdf(fn, payload):
    return payload[:5] == b"%PDF-" or (fn or "").lower().endswith(".pdf")


def payer_results_for_mail(msg, tess, lang):
    """返回 [(附件序号, 状态, 说明行)]，仅 PDF 附件。未设置 PAYER_NAME 时返回空。"""
    if not payer_enabled():
        return []
    res = []
    k = 0
    for fn, payload in extract_attachments(msg):
        if not is_pdf(fn, payload):
            continue
        k += 1
        if not payload:
            st, line = "未读取", "❔ 未能读取付款方（附件为空）"
        elif len(payload) > DOC_LIMIT:
            st, line = "未读取", "❔ 未能读取付款方（PDF 过大）"
        else:
            try:
                st, line = check_pdf_payer(payload, tess, lang)
            except Exception as e:
                st, line = "未读取", "❔ 未能读取付款方（检查出错：%s）" % type(e).__name__
        PAYER_COUNTS[st] = PAYER_COUNTS.get(st, 0) + 1
        res.append((k, st, line))
    return res


# ---------------- v19：付款方实名提醒扩展到主题、正文、附件名、PDF 和 ZIP ----------------
# 只在设置了 PAYER_NAME 时生效。PDF 附件仍沿用原来的回单付款方核对；
# 另外只要主题、正文、任一附件名、ZIP 里的文件名或 ZIP 里可读文件的内容中出现 PAYER_NAME，也显示同一行提醒。
# 命中后照常转发邮件和全部附件，只多显示提醒，不拦截。

ZIP_MAX_ENTRIES = 100                     # 每个 ZIP 最多检查的条目数
ZIP_MAX_TOTAL_BYTES = 10 * 1024 * 1024    # 每个 ZIP 最多解压的总字节数
ZIP_MAX_MEMBER_BYTES = 10 * 1024 * 1024   # 单个条目解压后的上限
ZIP_MAX_NESTED = 2                        # ZIP 里再套 ZIP 的层数上限
_ZIP_TEXT_EXT = (".txt", ".csv", ".html", ".htm", ".xml", ".json", ".log")
_ZIP_TYPES = ("application/zip", "application/x-zip-compressed", "application/x-zip", "multipart/x-zip")


def _payer_contains(text):
    """文字里是否出现 PAYER_NAME（NFKC 统一全半角、忽略空白和大小写）。"""
    name = _norm_name(PAYER.get("name") or "")
    if not name or not text:
        return False
    return name.casefold() in _norm_name(text).casefold()


def _all_attachment_names(msg):
    """所有附件（含图片附件）的解码文件名。"""
    out = []
    try:
        parts = list(msg.walk())
    except Exception:
        return out
    for part in parts:
        try:
            if part.is_multipart():
                continue
            raw_fn = part.get_filename()
            if raw_fn:
                out.append(fr.dec(raw_fn) or "")
        except Exception:
            continue
    return out


def _is_zip(fn, ctype, payload):
    if (fn or "").lower().endswith(".zip") or (ctype or "").lower() in _ZIP_TYPES:
        return True
    return bool(payload) and payload[:4] in (b"PK\x03\x04", b"PK\x05\x06") and (ctype or "").lower() in (
        "application/octet-stream", "binary/octet-stream", "")


def _zip_attachments(msg):
    """ZIP 附件：(文件名, 字节)。"""
    out = []
    try:
        parts = list(msg.walk())
    except Exception:
        return out
    for part in parts:
        try:
            if part.is_multipart():
                continue
            fn = fr.dec(part.get_filename()) or ""
            disp = (part.get_content_disposition() or "").lower()
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html") and disp != "attachment" and not fn:
                continue
            if not (disp == "attachment" or fn):
                continue
            payload = part.get_payload(decode=True) or b""
            if _is_zip(fn, ctype, payload):
                out.append((fn, payload))
        except Exception:
            continue
    return out


def _zip_member_names(info):
    """ZIP 条目名的可能写法：UTF-8 标志位按 UTF-8；否则 zipfile 按 cp437 解码，中文 ZIP 常是 GBK/CP936，需还原。"""
    names = [info.filename or ""]
    if not (info.flag_bits & 0x800):
        try:
            raw = (info.filename or "").encode("cp437")
        except Exception:
            raw = None
        if raw is not None:
            for enc in ("utf-8", "gb18030"):
                try:
                    names.append(raw.decode(enc))
                except Exception:
                    pass
    return names


def _decode_zip_text(data):
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", "replace")


def _zip_pdf_contains(data):
    """ZIP 里的 PDF：只取文字层，不做 OCR。"""
    fd, path = tempfile.mkstemp(suffix=".pdf", prefix="payerzip_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        texts, _err = pdf_texts(path, None, None, allow_ocr=False)
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    return any(_payer_contains(t) for t in texts)


def _zip_contains_payer(data, depth=0):
    """ZIP 字节里（条目名或可读内容）是否出现 PAYER_NAME。损坏、加密、超大都安全跳过。"""
    import zipfile
    if not data or len(data) > DOC_LIMIT:
        return False
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return False
    try:
        try:
            infos = zf.infolist()
        except Exception:
            return False
        budget = ZIP_MAX_TOTAL_BYTES
        checked = 0
        for info in infos:
            try:
                for nm in _zip_member_names(info):
                    if _payer_contains(nm):
                        return True
            except Exception:
                continue
            if checked >= ZIP_MAX_ENTRIES or budget <= 0:
                continue  # 超出上限：不再读内容，但仍检查后面条目的文件名
            try:
                if info.is_dir() or (info.flag_bits & 0x1):
                    continue  # 目录或加密条目
                names_low = [n.lower() for n in _zip_member_names(info)]
                is_text = any(n.endswith(_ZIP_TEXT_EXT) for n in names_low)
                is_pdfm = any(n.endswith(".pdf") for n in names_low)
                is_zipm = any(n.endswith(".zip") for n in names_low) and depth < ZIP_MAX_NESTED
                if not (is_text or is_pdfm or is_zipm):
                    continue
                if info.file_size > ZIP_MAX_MEMBER_BYTES or info.file_size > budget:
                    continue
                checked += 1
                with zf.open(info) as fh:
                    blob = fh.read(min(ZIP_MAX_MEMBER_BYTES, budget) + 1)
                if len(blob) > min(ZIP_MAX_MEMBER_BYTES, budget):
                    continue
                budget -= len(blob)
                if is_zipm and blob[:2] == b"PK":
                    if _zip_contains_payer(blob, depth + 1):
                        return True
                elif is_pdfm or blob[:5] == b"%PDF-":
                    if _zip_pdf_contains(blob):
                        return True
                elif is_text:
                    if _payer_contains(_decode_zip_text(blob)):
                        return True
            except Exception:
                continue  # 密码错误、CRC 错误、不支持的压缩方式等
        return False
    except Exception:
        return False
    finally:
        try:
            zf.close()
        except Exception:
            pass


def payer_found_elsewhere(msg):
    """v19：主题、正文、附件名或 ZIP 内容里是否出现 PAYER_NAME。未设置 PAYER_NAME 时返回 False。"""
    if not payer_enabled():
        return False
    try:
        if _payer_contains(fr.dec(msg.get("Subject")) or ""):
            return True
    except Exception:
        pass
    try:
        for t in _find_body_texts(msg):
            if _payer_contains(t):
                return True
    except Exception:
        pass
    try:
        for n in _all_attachment_names(msg):
            if _payer_contains(n):
                return True
    except Exception:
        pass
    try:
        for _fn, payload in _zip_attachments(msg):
            if _zip_contains_payer(payload):
                return True
    except Exception:
        pass
    return False


def payer_summary_text():
    if not payer_enabled():
        return ""
    n = PAYER_COUNTS.get("相符", 0)
    return ("；付款方相符 %d" % n) if n > 0 else ""


# ---------------- v6：邮件正文截图（无头 Chrome + CDP） ----------------

SHOT_JS = r"""
const [port, url, outPrefix, widthS, scaleS, maxS, maxPartsS] = process.argv.slice(2);
const width = +widthS, scale = +scaleS, maxH = +maxS, maxParts = +maxPartsS;
const fs = require('fs');
async function main() {
  const list = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  const page = list.find(t => t.type === 'page');
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0; const pending = new Map(); const events = [];
  const send = (method, params = {}) => new Promise((res, rej) => {
    const i = ++id; pending.set(i, { res, rej });
    ws.send(JSON.stringify({ id: i, method, params }));
  });
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id && pending.has(d.id)) { const p = pending.get(d.id); pending.delete(d.id); d.error ? p.rej(new Error(d.error.message)) : p.res(d.result); }
    else if (d.method) events.push(d.method);
  };
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  await send('Page.enable');
  await send('Emulation.setScriptExecutionDisabled', { value: true });
  await send('Emulation.setDeviceMetricsOverride', { width, height: 100, deviceScaleFactor: scale, mobile: false });
  await send('Page.navigate', { url });
  const t0 = Date.now();
  while (!events.includes('Page.loadEventFired') && Date.now() - t0 < 15000) await new Promise(r => setTimeout(r, 100));
  const t1 = Date.now();
  while (Date.now() - t1 < 10000) {
    const r = await send('Runtime.evaluate', { expression: 'Array.from(document.images).every(i => i.complete)', returnByValue: true });
    if (r.result && r.result.value === true) break;
    await new Promise(r => setTimeout(r, 200));
  }
  await new Promise(r => setTimeout(r, 300));
  const m = await send('Page.getLayoutMetrics');
  const cs = m.cssContentSize || m.contentSize;
  const fullH = Math.max(1, Math.ceil(cs.height));
  const w = Math.ceil(Math.max(width, cs.width));
  const files = [];
  let y = 0, n = 0;
  while (y < fullH && n < maxParts) {
    const h = Math.min(maxH, fullH - y);
    const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true,
      clip: { x: 0, y, width: w, height: h, scale: 1 } });
    const fn = outPrefix + '_' + (n + 1) + '.png';
    fs.writeFileSync(fn, Buffer.from(shot.data, 'base64'));
    files.push(fn);
    y += h; n++;
  }
  console.log(JSON.stringify({ fullH, files, truncated: y < fullH }));
  ws.close();
}
main().then(() => process.exit(0), e => { console.error(String(e)); process.exit(1); });
"""

SHOT_WIDTH = 800
SHOT_SCALE = 2
SHOT_MAX_CSS_HEIGHT = 6000
SHOT_MAX_PARTS = 4
_BROWSER = {"proc": None, "port": None, "dir": None, "failed": False}
_RENDER_WARNED = {"done": False}


def _find_chrome():
    env = os.environ.get("CHROME_BIN", "").strip()
    cands = [env] if env else []
    cands += ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
    for c in cands:
        p = shutil.which(c)
        if p:
            return p
    return None


def _stop_browser():
    p = _BROWSER.get("proc")
    if p is not None:
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    if _BROWSER.get("dir"):
        shutil.rmtree(_BROWSER["dir"], ignore_errors=True)
    _BROWSER.update({"proc": None, "port": None, "dir": None})


def _start_browser():
    import socket as _socket
    import subprocess
    import urllib.request
    if _BROWSER["proc"] is not None and _BROWSER["proc"].poll() is None:
        return _BROWSER["port"]
    if _BROWSER["failed"]:
        return None
    chrome = _find_chrome()
    node = shutil.which("node")
    if not chrome or not node:
        _BROWSER["failed"] = True
        return None
    s = _socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    d = tempfile.mkdtemp(prefix="mail163_chrome_")
    try:
        proc = subprocess.Popen(
            [chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
             "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
             "--hide-scrollbars", "--user-data-dir=" + d, "--remote-debugging-port=%d" % port, "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        _BROWSER["failed"] = True
        return None
    _BROWSER.update({"proc": proc, "port": port, "dir": d})
    import atexit
    atexit.register(_stop_browser)
    t0 = time.time()
    while time.time() - t0 < 20:
        if proc.poll() is not None:
            break
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=1).read()
            return port
        except Exception:
            time.sleep(0.2)
    _stop_browser()
    _BROWSER["failed"] = True
    return None


def _decode_part(part):
    payload = part.get_payload(decode=True) or b""
    cs = (part.get_content_charset() or "").lower()
    order = []
    if cs:
        order.append("gb18030" if cs in ("gb2312", "gbk", "gb18030", "x-gbk") else cs)
    order += ["utf-8", "gb18030"]
    for c in order:
        try:
            return payload.decode(c)
        except Exception:
            continue
    return payload.decode("utf-8", "replace")


def build_mail_html(msg, work_dir):
    """返回 (html 文本, 已内嵌显示的 cid 图片 part 列表)。"""
    import base64
    import html as htmlmod
    html_part = None
    text_part = None
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = (part.get_content_disposition() or "").lower()
        if disp == "attachment":
            continue
        ct = part.get_content_type()
        if ct == "text/html" and html_part is None:
            html_part = part
        elif ct == "text/plain" and text_part is None:
            text_part = part
    style = ("<style>html,body{margin:0;padding:12px;background:#fff;}"
             "body{font-family:'WenQuanYi Zen Hei','Noto Sans CJK SC','Microsoft YaHei',sans-serif;font-size:14px;color:#222;}"
             "pre{white-space:pre-wrap;word-wrap:break-word;font-family:inherit;font-size:14px;margin:0;}"
             "img{max-width:100%;}</style>")
    inline_parts = []
    if html_part is not None:
        body = _decode_part(html_part)
        # cid: 图片替换为 data URI
        cid_map = {}
        for part in msg.walk():
            if part.is_multipart():
                continue
            cid = (part.get("Content-ID") or "").strip().strip("<>")
            if cid and part.get_content_maintype() == "image":
                data = part.get_payload(decode=True) or b""
                if data:
                    cid_map[cid] = (part, "data:%s;base64,%s" % (part.get_content_type(), base64.b64encode(data).decode()))
        used = set()

        def repl(m):
            cid = m.group(2)
            if cid in cid_map:
                used.add(cid)
                return m.group(1) + cid_map[cid][1] + m.group(3)
            return m.group(0)
        body = re.sub(r"""(["'(=\s])cid:([^"')\s>]+)(["')\s])""", lambda m: repl(m) if True else m.group(0), body)
        inline_parts = [cid_map[c][0] for c in used]
        # 去掉原有 meta charset，统一写成 UTF-8
        body = re.sub(r"<meta[^>]+charset[^>]*>", "", body, flags=re.I)
        if re.search(r"<head[^>]*>", body, flags=re.I):
            body = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + '<meta charset="utf-8">' + style, body, count=1, flags=re.I)
        elif re.search(r"<html[^>]*>", body, flags=re.I):
            body = re.sub(r"(<html[^>]*>)", lambda m: m.group(1) + "<head><meta charset=\"utf-8\">" + style + "</head>", body, count=1, flags=re.I)
        else:
            body = '<html><head><meta charset="utf-8">' + style + "</head><body>" + body + "</body></html>"
        # CSP 禁止脚本（双保险）
        body = body.replace('<meta charset="utf-8">', '<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="script-src \'none\'">', 1)
        return body, inline_parts
    if text_part is not None:
        txt = _decode_part(text_part)
    else:
        txt = ""
    doc = ('<html><head><meta charset="utf-8">' + style + "</head><body><pre>" + htmlmod.escape(txt) + "</pre></body></html>")
    return doc, []


def render_mail_screenshot(msg, img_dir, idx):
    """渲染邮件正文并截图。返回 (图片路径列表, 是否被截断, 内嵌显示的图片 part 列表)。失败返回 ([], False, [])。"""
    import subprocess
    try:
        port = _start_browser()
        if not port:
            if not _RENDER_WARNED["done"]:
                log("提示：无法启动浏览器，邮件截图改为纯文字发送")
                _RENDER_WARNED["done"] = True
            return [], False, []
        html_text, inline_parts = build_mail_html(msg, img_dir)
        html_path = os.path.join(img_dir, "mail_%d.html" % idx)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_text)
        js_path = os.path.join(img_dir, "shot.js")
        if True:
            with open(js_path, "w", encoding="utf-8") as f:
                f.write(SHOT_JS)
        prefix = os.path.join(img_dir, "mail_%d_shot" % idx)
        url = "file://" + urllib_pathname(html_path)
        p = subprocess.run(["node", js_path, str(port), url, prefix, str(SHOT_WIDTH), str(SHOT_SCALE),
                            str(SHOT_MAX_CSS_HEIGHT), str(SHOT_MAX_PARTS)],
                           capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            return [], False, []
        info = json.loads(p.stdout.strip().splitlines()[-1])
        files = [f for f in info.get("files", []) if os.path.exists(f) and os.path.getsize(f) > 0]
        return files, bool(info.get("truncated")), inline_parts
    except Exception:
        return [], False, []


def urllib_pathname(path):
    import urllib.parse
    return urllib.parse.quote(os.path.abspath(path))


# ---------------- v6：多个 163 邮箱 ----------------
import hashlib

ACCOUNTS = []          # [(邮箱, 授权码)]，顺序：MAIL_ACCOUNTS 各行，然后旧的 MAIL163_EMAIL
CURRENT = _TLDict({"label": None, "key": None})


def parse_mail_accounts(include_legacy=True, quiet=False):
    """解析 MAIL_ACCOUNTS（每行一个邮箱：email authcode / email:authcode / email<TAB>authcode），
    再合并旧的 MAIL163_EMAIL + MAIL163_AUTHCODE，按邮箱去重。"""
    out = []
    seen = set()
    bad = 0

    def add(e, c):
        e = (e or "").strip()
        c = (c or "").strip()
        if not e or not c:
            return False
        if e.lower() in seen:
            return True
        seen.add(e.lower())
        out.append((e, c))
        return True

    for line in (os.environ.get("MAIL_ACCOUNTS") or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            parts = [x for x in line.split("\t") if x.strip()]
        elif re.search(r"\s", line):
            parts = line.split(None, 1)
        elif ":" in line:
            parts = line.split(":", 1)
        else:
            parts = [line]
        if len(parts) != 2 or not add(parts[0], parts[1]):
            bad += 1
    if include_legacy:
        add(os.environ.get("MAIL163_EMAIL"), os.environ.get("MAIL163_AUTHCODE"))
    if bad and not quiet:
        log("提示：MAIL_ACCOUNTS 中有 %d 行格式不正确，已忽略" % bad)
    return out


def account_key(addr):
    return hashlib.sha256((addr or "").strip().lower().encode("utf-8")).hexdigest()[:16]


def prepare_accounts_state(state):
    """把旧版单邮箱进度迁移到对应邮箱；返回 state（dict）。
    以磁盘上最新保存的状态为准，避免内存中的旧状态覆盖「切换邮箱」保存的选择。"""
    disk = load_state()
    if isinstance(disk, dict):
        state = disk
    st = dict(state) if state else {}
    accts = st.get("accounts")
    if not isinstance(accts, dict):
        accts = {}
    if "uidvalidity" in st:
        legacy = {k: st.pop(k) for k in ("uidvalidity", "last_uid", "sent") if k in st}
        if "last_alert" in st:
            legacy["last_alert"] = st.pop("last_alert")
        target = None
        legacy_email = (os.environ.get("MAIL163_EMAIL") or "").strip()
        keys = [account_key(e) for e, _c in ACCOUNTS]
        if legacy_email and account_key(legacy_email) in keys:
            target = account_key(legacy_email)
        elif len(keys) == 1:
            target = keys[0]
        if target and target not in accts:
            accts[target] = legacy
            log("已把旧版单邮箱进度迁移到对应邮箱")
        elif target is None:
            log("提示：旧版进度无法对应到当前邮箱，已忽略")
    st["accounts"] = accts
    return st


def _pending_live(v, now):
    """待审核申请是否仍在有效期内。"""
    try:
        return isinstance(v, (int, float)) and now - float(v) < PENDING_TTL
    except (TypeError, ValueError):
        return False


def selected_account(state):
    sel = (state or {}).get("selected")
    for e, c in ACCOUNTS:
        if account_key(e) == sel:
            return (e, c)
    return ACCOUNTS[0]


def keep_latest_selected(state):
    """保存前读取磁盘上最新的 selected，防止检查邮件期间用户切换的邮箱被覆盖。"""
    disk = load_state()
    if isinstance(disk, dict) and "selected" in disk:
        state["selected"] = disk["selected"]
    if isinstance(disk, dict):  # v13：授权名单 / 申请 / 各人选择的邮箱以磁盘上最新的为准
        for k in USER_STATE_KEYS:
            if k in disk:
                state[k] = disk[k]
            else:
                state.pop(k, None)
    return state


TRANSIENT_ALERT_THRESHOLD = 3  # v28：连接类（非登录失败）错误连续达到这么多次才提醒


def _acct_no(key):
    keys = [account_key(e) for e, _c in ACCOUNTS]
    return keys.index(key) + 1 if key in keys else 0


def format_outage_duration(secs):
    """v28：中断时长的中文写法：不到 1 分钟 / 约 N 分钟 / 约 N 小时 / 约 N 小时 M 分钟。"""
    try:
        secs = max(0.0, float(secs or 0))
    except Exception:
        secs = 0.0
    if secs < 60:
        return "不到 1 分钟"
    if secs < 3600:
        return "约 %d 分钟" % max(1, int(round(secs / 60.0)))
    hours = int(secs // 3600)
    mins = int(round((secs - hours * 3600) / 60.0))
    if mins >= 60:
        hours += 1
        mins = 0
    if mins == 0:
        return "约 %d 小时" % hours
    return "约 %d 小时 %d 分钟" % (hours, mins)


def _has_fail_state(ast):
    if not isinstance(ast, dict):
        return False
    try:
        if int(ast.get("fail_count", 0) or 0) > 0:
            return True
    except Exception:
        pass
    return bool(ast.get("alert_active")) or bool(ast.get("down_since"))


def handle_account_login_failure(state, key, addr, category):
    """v28：记录该邮箱的连续失败；登录失败第 1 次就提醒，连接类错误连续 3 次才提醒。
    提醒只发给管理员，同一轮故障期间仍按 ALERT_INTERVAL（6 小时）最多提醒一次。"""
    n = _acct_no(key)
    log("错误：第 %d 个邮箱 %s" % (n, category))
    accts = state.setdefault("accounts", {})
    ast = accts.get(key)
    if not isinstance(ast, dict):
        ast = {}
        accts[key] = ast
    now = time.time()
    try:
        cnt = int(ast.get("fail_count", 0) or 0)
    except Exception:
        cnt = 0
    ast["fail_count"] = cnt + 1
    if not ast.get("down_since"):
        ast["down_since"] = now
    login_fail = category == "邮箱登录失败"
    if not login_fail and ast["fail_count"] < TRANSIENT_ALERT_THRESHOLD:
        log("第 %d 个邮箱暂时连接失败（连续第 %d 次），正在自动重试，暂不提醒" % (n, ast["fail_count"]))
        save_checker_state(state)
        return
    last = float(ast.get("last_alert", 0) or 0)
    if now - last >= ALERT_INTERVAL:
        try:
            tg = tg_client()
            if login_fail:
                text = ("⚠️ 邮箱登录失败\n📮 %s\n"
                        "请检查该邮箱的 163 授权码是否正确、IMAP 是否已开启；如果 163 提示异地登录，请到网页版邮箱确认。" % addr)
            else:
                text = "⚠️ %s\n📮 %s\n网络或服务器暂时不可用，正在自动重试，恢复后会通知你。" % (category, addr)
            if tg_send_text_kb(tg, SECRETS["TG_CHAT_ID"], text):
                ast["last_alert"] = now
                ast["alert_active"] = True
                log("已发送一次错误提醒到 Telegram")
            else:
                log("错误提醒发送失败（Telegram）")
        except Exception:
            log("错误提醒发送失败（Telegram）")
    else:
        log("错误提醒在 6 小时内已发送过，本次不再发送")
    save_checker_state(state)


def handle_account_recovered(state, key, addr):
    """v28：该邮箱本次检查成功。之前已发过故障提醒的，给管理员发恢复通知（发送成功才清除故障状态，
    失败则保留 alert_active，下次检查成功时重试）；之前只是短暂失败、没提醒过的，静默清除。"""
    accts = state.setdefault("accounts", {})
    ast = accts.get(key)
    if not _has_fail_state(ast):
        return
    n = _acct_no(key)
    if ast.get("alert_active"):
        now = time.time()
        start = ast.get("down_since") or ast.get("last_alert") or now
        try:
            secs = now - float(start)
        except Exception:
            secs = 0
        text = "✅ 邮箱已恢复连接\n📮 %s\n中断%s，已恢复正常监控（期间新邮件会自动补发）。" % (
            addr, format_outage_duration(secs))
        sent = False
        try:
            sent = bool(tg_send_text_kb(tg_client(), SECRETS["TG_CHAT_ID"], text))
        except Exception:
            sent = False
        ast["fail_count"] = 0
        if sent:
            for k in ("alert_active", "down_since", "fail_count", "last_alert"):
                ast.pop(k, None)
            log("第 %d 个邮箱已恢复连接，已发送恢复通知" % n)
        else:
            log("第 %d 个邮箱已恢复连接，但恢复通知发送失败，下次检查成功时重试" % n)
    else:
        for k in ("fail_count", "down_since"):
            ast.pop(k, None)
        log("第 %d 个邮箱连接已恢复（之前未发送提醒）" % n)
    save_checker_state(state)


def check_account_once(state, tg, chat_id, first_check, account, had_accounts, recipients=None):
    """检查一个邮箱。state 为整体状态（含 accounts）。返回错误码或 None。
    v14：用该邮箱的常驻连接读取（锁内很短），渲染一次后同时发给所有人（锁外、各人各自的车道）。"""
    addr, _code = account
    key = account_key(addr)
    accts = state.setdefault("accounts", {})
    sess = session_for(account)
    ast = accts.get(key)
    mail_state = ast if (isinstance(ast, dict) and "uidvalidity" in ast) else None
    sent_prev0 = set(int(x) for x in (mail_state or {}).get("sent", []))
    first_test = first_check and (os.environ.get("FIRST_RUN_SEND_LATEST") or "").strip().lower() in ("1", "true", "yes")
    pr = previous_runs() if (mail_state is None and not had_accounts and first_check) else None
    acct_no = ACCOUNTS.index(account) + 1

    def gather(M):
        try:
            probe_headers_once(M, state, key, acct_no)
        except Exception:
            pass
        uv = uidvalidity(M)
        all_uids = uid_search_all(M)
        max_uid = all_uids[-1] if all_uids else 0
        sent_prev = set(sent_prev0)
        to_send = []
        if mail_state is not None and str(mail_state.get("uidvalidity", "")) == uv:
            mode = "正常"
            last_uid = int(mail_state.get("last_uid", 0) or 0)
            to_send = [u for u in all_uids if u > last_uid and u not in sent_prev]
        elif mail_state is None and had_accounts:
            mode = "新邮箱"
        elif mail_state is None and first_check and pr == 0:
            mode = "首次运行"
            if first_test and all_uids:
                to_send = [all_uids[-1]]
        else:
            mode = "缓存丢失"
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes())
            for u in uid_search_since(M):
                dt = fetch_meta(M, u)
                if dt is None or dt < cutoff:
                    continue
                to_send.append(u)
            sent_prev = set() if (mail_state is None or str(mail_state.get("uidvalidity", "")) != uv) else sent_prev
        return {"uv": uv, "max_uid": max_uid, "mode": mode, "to_send": to_send, "sent_prev": sent_prev}

    wait = env_int("CHECK_WAIT_SECONDS", 25, 1)
    try:
        okg, plan = sess.run(gather, wait)
        if not okg:
            if plan == "无法打开收件箱":
                log("错误：无法打开收件箱")
                handle_account_login_failure(state, key, addr, plan)  # v28：按连接类错误计入连续失败
                return 4
            handle_account_login_failure(state, key, addr, plan)
            return 2
        # v28：本次连接成功，处理之前的故障状态（恢复通知或静默清除）
        try:
            handle_account_recovered(state, key, addr)
        except Exception as e:
            log("提示：处理邮箱恢复状态出错（%s）" % type(e).__name__)
        uv, max_uid, mode = plan["uv"], plan["max_uid"], plan["mode"]
        to_send, sent_prev = plan["to_send"], plan["sent_prev"]

        recips = [str(x) for x in (recipients or [chat_id])]
        owner = str(chat_id)
        if owner not in recips:
            recips.insert(0, owner)
        ok_count = 0
        photos = 0
        failed = 0
        sent_now = set()
        verdicts_sent = []
        img_total_sent = 0
        att_total_sent = 0
        payer_sum = 0
        for i, uid in enumerate(sorted(to_send), 1):
            okf, raw = sess.run(lambda M, u=uid: fetch_cached(M, key, uv, u), wait)
            if not okf:
                # v28：读取邮件时连接失败，也计入该邮箱的连续失败
                try:
                    handle_account_login_failure(state, key, addr, raw if isinstance(raw, str) and raw else "邮箱连接中断")
                except Exception:
                    pass
                raise RuntimeError("fetch")
            if not raw:
                failed += 1
                continue
            rend = get_rendered((key, uv, uid, i), lambda: render_mail(addr, i, raw, uid))
            img_total_sent += rend.img_count
            att_total_sent += rend.att_count
            payer_sum += rend.payer.get("相符", 0)
            futs = {}
            for r in recips:
                futs[r] = LANES.submit(r, lambda r=r: play_ops(tg, r, rend))
            for r, fut in futs.items():
                if r != owner:
                    def _cb(f):
                        try:
                            ok_, _p = f.result()
                        except Exception:
                            ok_ = False
                        if not ok_:
                            stat_add("others_failed")
                    fut.add_done_callback(_cb)
            try:
                ok, ph = futs[owner].result(timeout=600)
            except Exception:
                ok, ph = False, 0
            photos += ph
            if ok:
                ok_count += 1
                sent_now.add(uid)
                verdicts_sent.append(rend.verdict)
            else:
                failed += 1

        if mode == "新邮箱":
            progress = max_uid
        elif failed == 0:
            progress = max(max_uid, int((mail_state or {}).get("last_uid", 0) or 0)) if mode == "正常" else max_uid
        else:
            first_failed = min(u for u in to_send if u not in sent_now)
            progress = first_failed - 1
            if mode == "首次运行":
                progress = max_uid
        if ok_count >= 2:  # 只推送 1 封时不发汇总
            counts = {"官方": 0, "可疑": 0, "未验证": 0}
            for v in verdicts_sent:
                counts[v] = counts.get(v, 0) + 1
            for _k in PAYER_COUNTS:
                PAYER_COUNTS[_k] = 0
            PAYER_COUNTS["相符"] = payer_sum
            stext = summary_text("📊 新邮件汇总", addr, counts, img_total_sent, att_total_sent)
            for r in recips:
                LANES.submit(r, lambda r=r: tg_send_text_kb(tg, r, stext))
        cur_ast = accts.get(key)  # 可能已被标头探测写入标记
        new_ast = dict(cur_ast) if isinstance(cur_ast, dict) else (dict(ast) if isinstance(ast, dict) else {})
        new_ast["last_uid"] = progress
        new_ast["sent"] = sorted(sent_prev | sent_now)[-KEEP_SENT:]
        new_ast["uidvalidity"] = uv
        accts[key] = new_ast
        save_checker_state(state)

        if mode == "新邮箱":
            log("新加入的邮箱：已记录当前进度，不发送旧邮件。")
        elif mode == "首次运行":
            log("首次运行：已记录当前进度，不发送旧邮件。" + ("已发送最新 1 封作为测试。" if to_send and ok_count else ""))
        elif mode != "正常":
            log("没有找到上次的进度记录（缓存丢失或 UIDVALIDITY 变化）：只检查最近 %d 分钟内的邮件。" % lookback_minutes())
        if to_send or mode != "正常" or failed:
            log("新邮件 %d 封，已发送 %d 条，图片 %d 张%s" % (len(to_send), ok_count, photos,
                                                        ("，发送失败 %d 封（下次重试）" % failed) if failed else ""))
        return None if failed == 0 else 3
    except Exception as e:
        log("错误：处理邮件时出错（%s）" % type(e).__name__)
        return None


def check_all_accounts(state, tg, chat_id, first_check):
    """依次检查所有邮箱。返回 (state, 错误码或 None)。一个邮箱失败不影响其他邮箱。"""
    state = prepare_accounts_state(load_state() or state)
    ids = recipient_ids(state)  # 管理员在最前面，然后是所有已授权用户
    had_accounts = any(isinstance(v, dict) and "uidvalidity" in v for v in state["accounts"].values())
    rc = None
    for n, account in enumerate(ACCOUNTS, 1):
        try:
            code = check_account_once(state, tg, chat_id, first_check, account, had_accounts, recipients=ids)
        except Exception as e:
            log("错误：第 %d 个邮箱检查出错（%s）" % (n, type(e).__name__))
            code = None
        if code and not rc:
            rc = code
        state = prepare_accounts_state(load_state() or state)
    return state, rc


def _install_multi_scrub(values):
    """让错误信息清理函数隐藏所有邮箱的授权码和邮箱地址。"""
    vals = [v for v in values if v and len(v) >= 4]
    for fname in ("scrub", "tg_scrub"):
        orig = getattr(fr, fname, None)
        if orig is None:
            continue
        def make(o):
            def scrubbed(msg, *a, **k):
                text = o(msg, *a, **k)
                for v in vals:
                    text = str(text).replace(v, "[已隐藏]")
                return text
            return scrubbed
        setattr(fr, fname, make(orig))



# ---------------- v8：163 收件箱列表样式的一行图片 + 文字格式 ----------------

def sender_display_name(raw):
    """寄件人显示名（没有显示名时用邮箱地址）。"""
    try:
        pairs = getaddresses_safe(raw)
        if pairs:
            name, addr = pairs[0]
            name = (fr.dec(name) or "").strip().strip('"').strip()
            return name or addr or "(未知)"
    except Exception:
        pass
    return (fr.dec(raw) or "(未知)").replace("\n", " ").strip()


def sender_with_address(raw):
    """寄件人：显示名 + 空格 + <地址>；没有显示名只写 <地址>；没有地址只写显示名。"""
    try:
        pairs = getaddresses_safe(raw)
        if pairs:
            name, addr = pairs[0]
            name = (fr.dec(name) or "").replace("\n", " ").strip().strip('"').strip()
            addr = (addr or "").strip()
            # 显示名本身是编码形式且无法解码时，退回地址
            if name and addr and name.lower() == addr.lower():
                name = ""
            if name and addr:
                return "%s <%s>" % (name, addr)
            if addr:
                return "<%s>" % addr
            if name:
                return name
    except Exception:
        pass
    return (fr.dec(raw) or "(未知)").replace("\n", " ").strip()


def getaddresses_safe(raw):
    from email.utils import getaddresses
    return getaddresses([raw or ""])


def mail_datetime_bj(raw, fallback=None):
    d = None
    if raw:
        try:
            d = parsedate_to_datetime(raw)
        except Exception:
            d = None
    if d is None and fallback is not None:
        d = fallback
    if d is None:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=fr.BEIJING)
    return d.astimezone(fr.BEIJING)


def inbox_time_text(dt_bj):
    if dt_bj is None:
        return ""
    today = datetime.now(fr.BEIJING).date()
    if dt_bj.date() == today:
        return dt_bj.strftime("%H:%M")
    return dt_bj.strftime("%m-%d %H:%M")


def payer_match_line():
    return "🚫 黑名单付款方：%s" % PAYER["name"]  # v25：新措辞


def summary_text(title, addr, counts, img_total, att_total):
    out = [title]
    for key, emo in (("官方", "✅"), ("可疑", "⚠️"), ("未验证", "❔")):
        n = counts.get(key, 0)
        if n > 0:
            out.append("%s %s %d 封" % (emo, key, n))
    if img_total > 0:
        out.append("🖼 图片 %d 张" % img_total)
    if att_total > 0:
        out.append("📎 附件 %d 个" % att_total)
    n = PAYER_COUNTS.get("相符", 0) if payer_enabled() else 0
    if n > 0:
        out.append("🚫 付款方实名相符 %d 封" % n)
    return "\n".join(out)


ROW_COLORS = {
    "官方": (34, 170, 90),
    "可疑": (245, 140, 20),
    "未验证": (170, 176, 186),
}


def _ellipsize(draw, text, font, max_w):
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def render_inbox_row(idx, sender, subj, dt_bj, verdict, out_path, unread=False):
    """画出 163 收件箱列表中的一行（未点开的样子）。失败返回 None（退回纯文字）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        if not _HEADER_WARNED["done"]:
            log("提示：未安装 Pillow，列表行图片改为纯文字发送")
            _HEADER_WARNED["done"] = True
        return None
    reg = find_cjk_font(False)
    if not reg:
        if not _HEADER_WARNED["done"]:
            log("提示：没有找到中文字体，列表行图片改为纯文字发送")
            _HEADER_WARNED["done"] = True
        return None
    try:
        S = 2
        W, H = 1000 * S, 64 * S
        img = Image.new("RGB", (W, H), (255, 255, 255))
        d = ImageDraw.Draw(img)
        cy = H // 2
        grey = (190, 194, 200)
        dark = (51, 51, 51)
        mid = (102, 102, 102)
        # 复选框
        bs = 16 * S
        bx = 22 * S
        d.rounded_rectangle((bx, cy - bs // 2, bx + bs, cy + bs // 2), radius=2 * S, outline=(200, 200, 200), width=S)
        # 图标列留空（保持原来的间距；不自行添加 163 的 ¥/盾牌图标）
        # 发件人
        f_sender = _load_font(reg, 15 * S)
        f_subj = _load_font(reg, 15 * S)
        f_time = _load_font(reg, 14 * S)
        sx = 98 * S
        sender_w = 170 * S
        sw = S if unread else 0  # 未读：发件人和主题加粗（描边模拟粗体）
        d.text((sx, cy), _ellipsize(d, sender or "(未知)", f_sender, sender_w), font=f_sender, fill=dark, anchor="lm",
               stroke_width=sw, stroke_fill=dark)
        # 旗帜轮廓
        fx = sx + sender_w + 22 * S
        fw, fh = 13 * S, 16 * S
        top = cy - fh // 2
        d.line([(fx, top), (fx, top + fh)], fill=grey, width=S)
        d.line([(fx, top), (fx + fw, top), (fx + fw - 4 * S, top + 4 * S), (fx + fw, top + 8 * S), (fx, top + 8 * S)], fill=grey, width=S, joint="curve")
        # 时间（右侧）
        ttxt = inbox_time_text(dt_bj)
        tw = d.textlength(ttxt, font=f_time) if ttxt else 0
        right = W - 24 * S
        if ttxt:
            d.text((right, cy), ttxt, font=f_time, fill=(153, 153, 153), anchor="rm")
        # 主题
        subx = fx + fw + 18 * S
        avail = right - tw - 30 * S - subx
        subj_col = dark if unread else mid
        d.text((subx, cy), _ellipsize(d, subj or "(无主题)", f_subj, avail), font=f_subj, fill=subj_col, anchor="lm",
               stroke_width=sw, stroke_fill=subj_col)
        # 底部浅灰分隔线
        d.line([(0, H - S), (W, H - S)], fill=(238, 238, 238), width=S)
        img.save(out_path, "PNG")
        return out_path
    except Exception:
        return None



# ---------------- v10：标头字段名探测（只输出字段名和 FLAGS，不输出任何值） ----------------

def _annotation_escape(t):
    return t.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _from_is_alipay(msg):
    try:
        from email.utils import getaddresses
        for _n, addr in getaddresses([str(msg.get("From") or "")]):
            dom = addr.rsplit("@", 1)[-1].strip().lower().rstrip(".") if "@" in addr else ""
            if dom == "alipay.com" or dom.endswith(".alipay.com"):
                return True
    except Exception:
        pass
    return False


def probe_headers_once(M, state, key, acct_no):
    """每个邮箱只做一次：对收件箱最新最多 8 封，输出标头字段名（去重、按出现顺序）和 IMAP FLAGS。"""
    accts = state.setdefault("accounts", {})
    ast = accts.get(key)
    if isinstance(ast, dict) and ast.get("header_probe_done"):
        return
    try:
        uids = uid_search_all(M)[-8:][::-1]  # 最新在前
        lines = []
        for i, uid in enumerate(uids, 1):
            typ, data = M.uid("FETCH", str(uid), "(FLAGS BODY.PEEK[HEADER])")
            hdr = b""
            blob = b""
            for p in data or []:
                if isinstance(p, tuple):
                    blob += b" " + (p[0] or b"")
                    if isinstance(p[1], bytes) and len(p[1]) > len(hdr):
                        hdr = p[1]
                elif isinstance(p, bytes):
                    blob += b" " + p
            fm = re.search(rb"FLAGS \(([^)]*)\)", blob)
            flags = fm.group(1).decode("ascii", "replace").split() if fm else []
            flags = [f for f in flags if re.fullmatch(r"[\\$A-Za-z0-9_.\-]{1,40}", f)]
            names = []
            for line in hdr.replace(b"\r\n", b"\n").split(b"\n"):
                if not line or line[:1] in (b" ", b"\t"):
                    continue
                if b":" not in line:
                    continue
                nm = line.split(b":", 1)[0].decode("ascii", "replace").strip()
                if not re.fullmatch(r"[!-9;-~]{1,60}", nm):
                    nm = "?"
                if nm not in names:
                    names.append(nm)
            try:
                ali = _from_is_alipay(email.message_from_bytes(hdr))
            except Exception:
                ali = False
            lines.append("#%d alipay=%s flags=[%s] headers: %s" % (i, "yes" if ali else "no", " ".join(flags), ", ".join(names)))
        # 每条注释保持简短：按长度分组
        chunks, cur = [], ""
        for ln in lines:
            if cur and len(cur) + len(ln) + 3 > 700:
                chunks.append(cur)
                cur = ln
            else:
                cur = (cur + " | " + ln) if cur else ln
        if cur:
            chunks.append(cur)
        if not chunks:
            chunks = ["收件箱为空"]
        for n, c in enumerate(chunks, 1):
            print("::notice title=163标头::" + _annotation_escape("邮箱%d (%d/%d) %s" % (acct_no, n, len(chunks), c)), flush=True)
        ast = accts.get(key)
        if not isinstance(ast, dict):
            ast = {}
            accts[key] = ast
        ast["header_probe_done"] = True
        save_checker_state(state)
    except Exception as e:
        log("提示：标头字段名探测未完成（%s）" % type(e).__name__)


if __name__ == "__main__":
    sys.exit(main_loop())
