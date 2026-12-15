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


def fetch_body(M, uid):
    typ, data = M.uid("FETCH", str(uid), "(BODY.PEEK[])")
    return next((p[1] for p in data if isinstance(p, tuple)), b"")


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


def send_one_mail(tg, chat_id, idx, raw, img_dir, tess, lang):
    """按 v7 的格式发送一封邮件及其图片。返回 (是否成功发送了邮件正文, 发出的图片数, 验证结果)。"""
    msg = email.message_from_bytes(raw)
    frm = fr.fmt_from(msg.get("From")).replace("\n", " ")
    subj = (fr.dec(msg.get("Subject")) or "(无主题)").replace("\n", " ").replace("\r", " ")
    date = fr.fmt_date(msg.get("Date"))
    try:
        verdict, vdetail = fr.judge_sender(msg, raw)
    except Exception as e:
        verdict, vdetail = "未验证", "说明：验证过程出错：" + type(e).__name__
    reason = fr.short_reason(verdict, vdetail)
    text = ("📧 第 %d 封\n寄件人：%s\n主题：%s\n时间（东京）：%s\n验证：%s %s%s"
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
            if tg_send_text(tg, SECRETS["TG_CHAT_ID"],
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


def main():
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

    state = load_state()
    M, err = connect_and_login()
    if err:
        return handle_login_failure(state, err)

    img_dir = tempfile.mkdtemp(prefix="mail163_")
    try:
        typ, _ = M.select("INBOX", readonly=True)
        if typ != "OK":
            log("错误：无法打开收件箱")
            return 4
        uv = uidvalidity(M)
        all_uids = uid_search_all(M)
        max_uid = all_uids[-1] if all_uids else 0

        # OCR 准备
        tess = fr.find_tesseract()
        lang = "chi_sim+eng"
        if tess:
            langs = fr.tesseract_langs(tess)
            keep = [l for l in lang.split("+") if not langs or l in langs]
            lang = "+".join(keep) or "eng"

        first_test = (os.environ.get("FIRST_RUN_SEND_LATEST") or "").strip().lower() in ("1", "true", "yes")
        sent_prev = set(int(x) for x in (state or {}).get("sent", []))
        to_send = []
        new_state = dict(state) if state else {}

        if state is not None and str(state.get("uidvalidity", "")) == uv:
            mode = "正常"
            last_uid = int(state.get("last_uid", 0) or 0)
            to_send = [u for u in all_uids if u > last_uid and u not in sent_prev]
        elif state is None and previous_runs() == 0:
            mode = "首次运行"
            if first_test and all_uids:
                to_send = [all_uids[-1]]
        else:
            # 缓存丢失，或 UIDVALIDITY 变化：只发最近 N 分钟内到达的邮件
            mode = "缓存丢失"
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes())
            for u in uid_search_since(M):
                dt = fetch_meta(M, u)
                if dt is None or dt < cutoff:
                    continue
                if state is not None and str(state.get("uidvalidity", "")) == uv and u in sent_prev:
                    continue
                to_send.append(u)
            sent_prev = set() if (state is None or str(state.get("uidvalidity", "")) != uv) else sent_prev

        tg = tg_client()
        ok_count = 0
        photos = 0
        failed = 0
        sent_now = set()
        verdicts_sent = []
        img_total_sent = 0
        for i, uid in enumerate(sorted(to_send), 1):
            raw = fetch_body(M, uid)
            if not raw:
                failed += 1
                continue
            ok, ph, _v = send_one_mail(tg, chat_id, i, raw, img_dir, tess, lang)
            photos += ph
            img_total_sent += count_images(raw)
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
                progress = max_uid  # 首次运行的测试发送失败不补发旧邮件
        if ok_count:
            counts = {"官方": 0, "可疑": 0, "未验证": 0}
            for v in verdicts_sent:
                counts[v] = counts.get(v, 0) + 1
            tg_send_text(tg, chat_id, "📊 汇总：共 %d 封新邮件；✅ 官方 %d，⚠️ 可疑 %d，❔ 未验证 %d；图片 %d 张，已发送 %d 张。"
                         % (ok_count, counts.get("官方", 0), counts.get("可疑", 0), counts.get("未验证", 0),
                            img_total_sent, photos))
        new_state["last_uid"] = progress
        new_state["sent"] = sorted(sent_prev | sent_now)[-KEEP_SENT:]
        new_state["uidvalidity"] = uv
        save_state(new_state)

        if mode == "首次运行":
            log("首次运行：已记录当前进度，不发送旧邮件。" + ("已发送最新 1 封作为测试。" if to_send and ok_count else ""))
        elif mode != "正常":
            log("没有找到上次的进度记录（缓存丢失或 UIDVALIDITY 变化）：只检查最近 %d 分钟内的邮件。" % lookback_minutes())
        log("新邮件 %d 封，已发送 %d 条，图片 %d 张%s" % (len(to_send), ok_count, photos,
                                                    ("，发送失败 %d 封（下次重试）" % failed) if failed else ""))
        return 0 if failed == 0 else 3
    except Exception as e:
        log("错误：处理邮件时出错（%s）" % type(e).__name__)
        return 5
    finally:
        shutil.rmtree(img_dir, ignore_errors=True)
        try:
            M.logout()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
