#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""163 邮箱 → Telegram（GitHub Actions 版）
每 5 分钟由 GitHub Actions 运行：只读检查 163 收件箱，把新邮件（含图片和识别文字）发到你的 Telegram 机器人私聊。
只读：EXAMINE（readonly SELECT）+ BODY.PEEK[]，不修改、不删除、不标记已读。
公开日志里只输出数量和通用错误类别，不输出寄件人、主题、识别文字、邮箱地址、Token 或 Chat ID。
所有配置来自环境变量（仓库 Secrets / Variables），没有任何交互输入。"""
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
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_recent as fr  # noqa: E402  复用 v7 的解码、官方验证、OCR、Telegram 发送代码

STATE_DIR = os.environ.get("STATE_DIR", ".state")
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
    for k in ("MAIL163_EMAIL", "MAIL163_AUTHCODE", "TG_BOT_TOKEN", "TG_CHAT_ID"):
        v = os.environ.get(k, "").strip()
        if v:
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


def save_state(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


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


def connect_and_login():
    """返回 (M, None) 或 (None, 错误类别)。"""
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
        M.login(SECRETS["MAIL163_EMAIL"], SECRETS["MAIL163_AUTHCODE"])
    except imaplib.IMAP4.error:
        try:
            M.logout()
        except Exception:
            pass
        return None, "邮箱登录失败"
    # 163 要求登录后、SELECT 前发送 IMAP ID
    imaplib.Commands["ID"] = ("AUTH", "SELECTED")
    ident = '("name" "myclient" "version" "1.0.0" "vendor" "myclient" "support-email" "%s")' % SECRETS["MAIL163_EMAIL"]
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


INTERNALDATES = {}


def fetch_body(M, uid):
    """只读读取邮件原文（BODY.PEEK[]），同时记录 INTERNALDATE 供 Date 头缺失时使用。"""
    typ, data = M.uid("FETCH", str(uid), "(INTERNALDATE BODY.PEEK[])")
    raw = b""
    for p in data:
        if isinstance(p, tuple):
            m = re.search(rb'INTERNALDATE "([^"]+)"', p[0] or b"")
            if m:
                try:
                    INTERNALDATES[int(uid)] = datetime.strptime(m.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
                except Exception:
                    pass
            if isinstance(p[1], bytes) and len(p[1]) > len(raw):
                raw = p[1]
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
            imgs.append((path, ctype, fn, len(payload)))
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
    for j, (path, ctype, fn, size) in enumerate(imgs, 1):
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
KEYBOARD = {"keyboard": [[{"text": BUTTON_TEXT}]], "resize_keyboard": True, "is_persistent": True}
STALE_SECONDS = 600


def env_int(name, default, minimum=0):
    try:
        v = int((os.environ.get(name) or "").strip())
        return v if v >= minimum else default
    except ValueError:
        return default


def with_keyboard(data):
    data = dict(data)
    data["reply_markup"] = json.dumps(KEYBOARD, ensure_ascii=False)
    return data


def tg_send_text_kb(tg, chat_id, text):
    """发送文字（自动拆分），每条都带上按钮键盘。返回是否全部成功。"""
    ok = True
    for part in fr.split_text(text, fr.TG_MSG_LIMIT):
        try:
            tg.call("sendMessage", with_keyboard({"chat_id": chat_id, "text": part}))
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


def send_attachments(tg, chat_id, idx, msg):
    """把非图片附件作为文件发送。返回成功发送的附件数。"""
    import io
    sent = 0
    for fn, payload in extract_attachments(msg):
        if len(payload) > DOC_LIMIT:
            tg_send_text_kb(tg, chat_id, "📎 第 %d 封的附件：%s（%s）超过 Telegram 机器人 50 MB 的上传限制，未发送。"
                            % (idx, fn, _human_size(len(payload))))
            continue
        if not payload:
            tg_send_text_kb(tg, chat_id, "📎 第 %d 封的附件：%s 内容为空，未发送。" % (idx, fn))
            continue
        try:
            tg.call("sendDocument", with_keyboard({"chat_id": chat_id, "caption": "📎 第 %d 封的附件" % idx}),
                    files={"document": (fn, io.BytesIO(payload))}, timeout=180)
            sent += 1
        except fr.TGError:
            tg_send_text_kb(tg, chat_id, "📎 第 %d 封的附件发送失败。" % idx)
    return sent




def send_recent_mail(tg, chat_id, idx, raw, img_dir, tess, lang, uid=None):
    """按新邮件相同的格式发送一封邮件及其图片，并附上按钮键盘。返回 (正文是否发送成功, 发出的图片数, 验证结果)。"""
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
    # 标题栏截图：作为这封邮件的第一条消息发送
    card = None
    try:
        card = render_header_card(idx, frm, subj, date, verdict, reason,
                                  os.path.join(img_dir, "header_%d.png" % idx))
    except Exception:
        card = None
    if card:
        short = "📧 第 %d 封 · 标题栏" % idx
        caption = text if len(text) <= fr.TG_CAPTION_LIMIT else short
        sent_card = False
        try:
            with open(card, "rb") as f:
                tg.call("sendPhoto", with_keyboard({"chat_id": chat_id, "caption": caption}),
                        files={"photo": (os.path.basename(card), f)}, timeout=120)
            sent_card = True
        except fr.TGError:
            sent_card = False
        if sent_card:
            if caption is not text and not tg_send_text_kb(tg, chat_id, text):
                return False, 0, verdict
        elif not tg_send_text_kb(tg, chat_id, text):
            return False, 0, verdict
    elif not tg_send_text_kb(tg, chat_id, text):
        return False, 0, verdict
    photos = 0
    for j, (path, ctype, fn, size) in enumerate(extract_images(msg, idx, img_dir), 1):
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
                tg.call("sendPhoto", with_keyboard({"chat_id": chat_id, "caption": caption}),
                        files={"photo": (os.path.basename(path), f)}, timeout=120)
            photos += 1
        except fr.TGError:
            pass
        if extra:
            tg_send_text_kb(tg, chat_id, extra)
    send_attachments(tg, chat_id, idx, msg)
    return True, photos, verdict


def classify_command(text):
    t = (text or "").strip()
    if t == BUTTON_TEXT or t == "最近5封":
        return "recent"
    first = t.split()[0] if t.split() else ""
    cmd = first.split("@", 1)[0].lower()
    if cmd == "/recent":
        return "recent"
    if cmd == "/start":
        return "start"
    return None


def authorized(upd, chat_id):
    msg = upd.get("message") if isinstance(upd, dict) else None
    if not isinstance(msg, dict):
        return None
    chat = msg.get("chat") or {}
    if str(chat.get("id")) != str(chat_id) or chat.get("type") != "private":
        return None
    return msg


class Bot:
    def __init__(self, tg, chat_id):
        self.tg = tg
        self.chat_id = chat_id
        self.conflict = False
        self.replies = 0
        self.recent_requests = 0

    def get_updates(self, offset, timeout):
        data = {"timeout": int(timeout), "allowed_updates": json.dumps(["message"])}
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

    def show_keyboard(self):
        ok = tg_send_text_kb(self.tg, self.chat_id,
                             "👋 已就绪。点下方「%s」按钮，或发送 /recent，可查看收件箱最近 5 封邮件。" % BUTTON_TEXT)
        if ok:
            self.replies += 1
        return ok

    def reply_recent5(self):
        self.recent_requests += 1
        M, err = connect_and_login()
        if err:
            tg_send_text_kb(self.tg, self.chat_id, "⚠️ 暂时无法读取邮箱：" + err + "。请稍后再试。")
            return
        img_dir = tempfile.mkdtemp(prefix="mail163_recent_")
        try:
            typ, _ = M.select("INBOX", readonly=True)
            if typ != "OK":
                tg_send_text_kb(self.tg, self.chat_id, "⚠️ 暂时无法打开收件箱，请稍后再试。")
                return
            uids = uid_search_all(M)[-5:][::-1]  # 最新在前
            if not uids:
                tg_send_text_kb(self.tg, self.chat_id, "📭 收件箱里没有邮件。")
                return
            tess = fr.find_tesseract()
            lang = "chi_sim+eng"
            if tess:
                langs = fr.tesseract_langs(tess)
                keep = [l for l in lang.split("+") if not langs or l in langs]
                lang = "+".join(keep) or "eng"
            counts = {"官方": 0, "可疑": 0, "未验证": 0}
            photos = 0
            img_total = 0
            att_total = 0
            shown = 0
            for i, uid in enumerate(uids, 1):
                raw = fetch_body(M, uid)
                if not raw:
                    continue
                ok, ph, v = send_recent_mail(self.tg, self.chat_id, i, raw, img_dir, tess, lang, uid)
                if not ok:
                    break
                shown += 1
                photos += ph
                img_total += count_images(raw)
                att_total += count_attachments(raw)
                counts[v] = counts.get(v, 0) + 1
            tg_send_text_kb(self.tg, self.chat_id,
                            "📊 最近 %d 封（最新在前）：✅ 官方 %d，⚠️ 可疑 %d，❔ 未验证 %d；图片 %d 张，已发送 %d 张；附件 %d 个。"
                            % (shown, counts["官方"], counts["可疑"], counts["未验证"], img_total, photos, att_total))
            self.replies += 1
        except Exception as e:
            log("错误：回复最近邮件时出错（%s）" % type(e).__name__)
            tg_send_text_kb(self.tg, self.chat_id, "⚠️ 读取最近邮件时出错，请稍后再试。")
        finally:
            shutil.rmtree(img_dir, ignore_errors=True)
            try:
                M.logout()
            except Exception:
                pass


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
    advance(state, ups)
    state["tg_offset_init"] = True
    if "tg_offset" not in state:
        state["tg_offset"] = None  # 没有积压消息；标记已初始化
    save_state(state)
    if fresh:
        bot.show_keyboard()
    log("按钮功能已初始化：清理了 %d 条以前的消息，其中最近 10 分钟内的有效消息 %d 条%s"
        % (len(ups), fresh, "，已显示按钮一次" if fresh else ""))


def handle_updates(bot, state, updates):
    """逐条处理并确认（先保存 offset，再回复，保证同一次按键不会被回复两次）。"""
    for u in updates:
        uid = u.get("update_id") if isinstance(u, dict) else None
        if isinstance(uid, int):
            state["tg_offset"] = uid + 1
            save_state(state)
        msg = authorized(u, bot.chat_id)
        if msg is None:
            continue
        kind = classify_command(msg.get("text"))
        if kind is None:
            continue
        if time.time() - float(msg.get("date", 0) or 0) > STALE_SECONDS:
            continue
        if kind == "start":
            bot.show_keyboard()
        else:
            bot.reply_recent5()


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
            tg_send_text_kb(tg, chat_id, "📊 汇总：共 %d 封新邮件；✅ 官方 %d，⚠️ 可疑 %d，❔ 未验证 %d；图片 %d 张，已发送 %d 张；附件 %d 个。"
                            % (ok_count, counts.get("官方", 0), counts.get("可疑", 0), counts.get("未验证", 0),
                               img_total_sent, photos, att_total_sent))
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


def main_loop():
    import signal
    fr.setup_stdout()
    mask_secrets()
    for k in ("MAIL163_EMAIL", "MAIL163_AUTHCODE", "TG_BOT_TOKEN", "TG_CHAT_ID"):
        SECRETS[k] = os.environ.get(k, "").strip()
    missing = [k for k, v in SECRETS.items() if not v]
    if missing:
        log("错误：缺少必需的 Secrets：" + "、".join(missing))
        return 1
    fr._SECRET = SECRETS["MAIL163_AUTHCODE"]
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
    start = time.monotonic()
    deadline = start + run_seconds

    state = load_state()
    tg = tg_client()
    bot = Bot(tg, chat_id)
    rc = 0
    checks = 0
    try:
        state, code, fatal_login = check_mail_once(state, tg, chat_id, True)
        checks += 1
        if fatal_login:
            return 2
        if code:
            rc = code
        state = load_state() or state or {}
        last_check = time.monotonic()

        if not state.get("tg_offset_init"):
            initial_updates(bot, state)

        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if now - last_check >= mail_interval:
                state, code, fatal_login = check_mail_once(state, tg, chat_id, False)
                checks += 1
                last_check = time.monotonic()
                if fatal_login:
                    return 2
                if code:
                    rc = code
                state = load_state() or state
                continue
            remaining = deadline - time.monotonic()
            until_mail = mail_interval - (time.monotonic() - last_check)
            if bot.conflict or not state.get("tg_offset_init"):
                time.sleep(max(0.0, min(remaining, until_mail, 5)))
                if not state.get("tg_offset_init") and not bot.conflict:
                    initial_updates(bot, state)
                continue
            t = int(min(poll_timeout, remaining, max(0.0, until_mail)))
            if t <= 0:
                if remaining < 1:
                    break
                time.sleep(min(0.5, max(0.0, remaining)))
                continue
            ups = bot.get_updates(state.get("tg_offset"), t)
            if ups is None:
                time.sleep(min(5, max(0.0, deadline - time.monotonic())))
                continue
            if ups:
                handle_updates(bot, state, ups)
    except SystemExit:
        pass
    finally:
        st = load_state()
        if st is not None:
            save_state(st)
    log("本次在线 %d 秒，检查邮件 %d 次，回复按钮请求 %d 次" % (int(time.monotonic() - start), checks, bot.recent_requests))
    return rc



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


def render_header_card(idx, frm, subj, date, verdict, reason, out_path):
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

        header_h = 76 * S
        rows_h = sum(len(w) * line_h + row_gap for w in wrapped)
        badge_h = 76 * S
        reason_h = (len(reason_lines) * 30 * S + 10 * S) if reason_lines else 0
        H = header_h + 22 * S + rows_h + 8 * S + badge_h + reason_h + 26 * S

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
        img.save(out_path, "PNG", optimize=True)
        return out_path
    except Exception as e:
        if not _HEADER_WARNED["done"]:
            log("提示：生成标题栏截图失败（%s），改为纯文字发送" % type(e).__name__)
            _HEADER_WARNED["done"] = True
        return None


if __name__ == "__main__":
    sys.exit(main_loop())
