#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""163 邮箱读取工具（只读）
列出最近 N 封邮件的寄件人、主题、时间（北京时间），并把图片附件/内嵌图片保存到脚本旁边的「邮件图片」文件夹，
如已安装 Tesseract 则识别图片文字（中文优先）。
只读：SELECT readonly + BODY.PEEK[]，不修改、不删除、不标记已读。
授权码来源：环境变量 IMAP163_AUTHCODE；没有时在窗口里粘贴输入。授权码不保存到任何文件，也不会显示。"""
import argparse
import email
import getpass
import imaplib
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import unicodedata
from datetime import timedelta, timezone
from email.header import decode_header, make_header
from email.utils import getaddresses, parsedate_to_datetime

# ===== 官方支付宝发件域名白名单（可编辑）=====
# 发件人地址的域名等于下列某一项，或是它的子域名，即视为官方域名。
# 依据：
#  - mail.alipay.com：公开的邮件原文分析记录显示，支付宝发出的凭证类邮件发件人为
#    service@mail.alipay.com（mailer.su「垃圾邮件分析：案例 #1 - 支付宝发票管家」）；
#    该域名公开 DNS 有自己的 SPF（v=spf1 ... -all）、DKIM 公钥（default._domainkey.mail.alipay.com）和 DMARC 记录。
#  - alipay.com：支付宝主域名，公开 DNS 同样有 SPF、DKIM 公钥（default._domainkey.alipay.com）和 DMARC（p=quarantine）。
OFFICIAL_ALIPAY_DOMAINS = [
    "alipay.com",
    "mail.alipay.com",
]
# 显示名或主题里出现这些字样，视为「自称支付宝」
ALIPAY_CLAIM_WORDS = ["支付宝", "alipay"]
# ============================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE_DIR, "163_imap.conf")
IMG_DIR = os.path.join(BASE_DIR, "邮件图片")
try:
    from zoneinfo import ZoneInfo
    TOKYO = ZoneInfo("Asia/Tokyo")
except Exception:  # Windows 上可能缺少时区数据，东京没有夏令时，用固定 UTC+9
    TOKYO = timezone(timedelta(hours=9))

_SECRET = ""  # 仅在内存中保存，用于把报错信息里的授权码替换掉


def setup_stdout():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def scrub(msg):
    msg = str(msg)
    return msg.replace(_SECRET, "[已隐藏]") if _SECRET else msg


def load_config(path=CONFIG):
    cfg = {"EMAIL": "", "SERVER": "imap.163.com", "PORT": "993", "AUTHCODE_ENV": "IMAP163_AUTHCODE"}
    if not os.path.exists(path):
        return cfg
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().upper()
            if k == "AUTHCODE":
                continue  # 授权码不从文件读取
            cfg[k] = v.strip()
    return cfg


def get_authcode(cfg):
    global _SECRET
    env_name = cfg.get("AUTHCODE_ENV") or "IMAP163_AUTHCODE"
    pw = os.environ.get(env_name, "").strip()
    if pw:
        print(f"授权码：已从环境变量 {env_name} 读取。")
    else:
        print("请粘贴 163 邮箱的「客户端授权码」（不是登录密码），然后按回车。")
        print("粘贴方法：在本窗口点鼠标右键，或按 Ctrl+V。授权码只显示在你自己的屏幕上，不会保存。")
        try:
            pw = input("授权码: ")
        except (EOFError, KeyboardInterrupt):
            pw = ""
        # 去掉粘贴时可能带进来的空格、换行和控制字符
        pw = "".join(ch for ch in pw if ch.isprintable() and not ch.isspace())
        if pw:
            print(f"已收到授权码（{len(pw)} 位）。163 的授权码一般是 16 位。")
            print("\n" * 30)  # 把授权码推出屏幕
    _SECRET = pw
    return pw


def dec(s):
    if s is None:
        return ""
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        parts = []
        for frag, cs in decode_header(s):
            if isinstance(frag, bytes):
                for c in (cs, "utf-8", "gb18030", "latin1"):
                    if not c:
                        continue
                    c2 = "gb18030" if c.lower() in ("gb2312", "gbk", "gb18030") else c
                    try:
                        parts.append(frag.decode(c2, errors="replace"))
                        break
                    except Exception:
                        continue
            else:
                parts.append(frag)
        return "".join(parts)


def fmt_from(raw):
    out = []
    for name, addr in getaddresses([raw or ""]):
        name = dec(name)
        out.append(f"{name} <{addr}>" if name else addr)
    return ", ".join(out) or dec(raw)


try:
    BEIJING = ZoneInfo("Asia/Shanghai")
except Exception:  # 缺少时区数据时用固定 UTC+8（北京没有夏令时）
    BEIJING = timezone(timedelta(hours=8))


def fmt_date(raw, fallback=None):
    """邮件自身的时间（Date 头；缺失或无法解析时用 fallback，例如 INTERNALDATE），转换为北京时间。"""
    d = None
    if raw:
        try:
            d = parsedate_to_datetime(raw)
        except Exception:
            d = None
    if d is None and fallback is not None:
        d = fallback
    if d is None:
        return raw or ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=BEIJING)
    return d.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def find_tesseract():
    cands = [shutil.which("tesseract")]
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            cands.append(os.path.join(base, "Tesseract-OCR", "tesseract.exe"))
            cands.append(os.path.join(base, "Programs", "Tesseract-OCR", "tesseract.exe"))
    cands += [r"C:\Program Files\Tesseract-OCR\tesseract.exe",
              r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def tesseract_langs(exe):
    try:
        r = subprocess.run([exe, "--list-langs"], capture_output=True, text=True, timeout=30,
                           encoding="utf-8", errors="replace")
        return [l.strip() for l in (r.stdout + "\n" + r.stderr).splitlines()[1:] if l.strip()]
    except Exception:
        return []


def ocr(exe, path, lang):
    try:
        r = subprocess.run([exe, path, "stdout", "-l", lang], capture_output=True, text=True,
                           timeout=180, encoding="utf-8", errors="replace")
        if r.returncode == 0:
            return r.stdout.strip()
        return f"[识别失败: {r.stderr.strip()[:200]}]"
    except Exception as e:
        return f"[识别失败: {e}]"


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", s)
    return s[:80] or "image"


def from_parts(msg):
    raw = msg.get("From") or ""
    addrs = getaddresses([raw])
    name, addr = (addrs[0] if addrs else ("", ""))
    name = dec(name)
    addr = (addr or "").strip()
    domain = addr.rsplit("@", 1)[1].strip().strip(">").lower().rstrip(".") if "@" in addr else ""
    return name, addr, domain


def is_official_domain(domain):
    domain = (domain or "").lower().rstrip(".")
    if not domain:
        return False
    return any(domain == d or domain.endswith("." + d) for d in OFFICIAL_ALIPAY_DOMAINS)


def dkim_aligned(d, from_domain):
    """d= 等于发件域名或是它的上级域名，并且 d= 本身属于官方支付宝域名。"""
    d = (d or "").lower().rstrip(".")
    fd = (from_domain or "").lower().rstrip(".")
    if not d or not fd:
        return False
    if not (d == fd or fd.endswith("." + d)):
        return False
    return is_official_domain(d)


def parse_dkim_tags(value):
    tags = {}
    for part in value.replace("\r", "").replace("\n", "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            tags[k.strip().lower()] = re.sub(r"\s+", "", v)
    return tags


class _DNSProblem(Exception):
    pass


def _dns_name(name):
    """dkimpy 传入的查询名是 bytes（可能带结尾的点），dnspython 需要 str。"""
    if isinstance(name, (bytes, bytearray)):
        name = bytes(name).decode("ascii", "replace")
    return str(name).strip()


def _txt_strings(rdata):
    parts = getattr(rdata, "strings", None)
    if parts:
        return b"".join(p if isinstance(p, bytes) else str(p).encode() for p in parts)
    return rdata.to_text().replace('" "', "").strip('"').encode()


def _dns_lookup_system(name, timeout):
    """用系统 DNS 查询。返回 bytes（可能为空，表示没有记录）。"""
    import dns.resolver
    import dns.exception
    try:
        ans = dns.resolver.resolve(name, "TXT", lifetime=timeout)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return b""
    except (dns.resolver.NoNameservers, dns.exception.Timeout) as e:
        raise _DNSProblem(f"DNS 查询失败（{type(e).__name__}）")
    out = b""
    for r in ans:
        out += _txt_strings(r)
    return out


def _dns_lookup_doh(name, timeout):
    """系统 DNS 查不到时的备用：通过 HTTPS 查询公共 DNS（Google，失败再试 Cloudflare）。"""
    import json
    import urllib.request
    import urllib.parse
    q = urllib.parse.quote(name.rstrip("."))
    last = None
    for url, accept in (("https://dns.google/resolve?name=%s&type=TXT", "application/dns-json"),
                        ("https://cloudflare-dns.com/dns-query?name=%s&type=TXT", "application/dns-json")):
        try:
            req = urllib.request.Request(url % q, headers={"accept": accept})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                j = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last = e
            continue
        status = j.get("Status")
        if status == 3:  # NXDOMAIN
            return b""
        if status != 0:
            last = RuntimeError("DNS status %s" % status)
            continue
        out = b""
        for a in j.get("Answer", []) or []:
            if a.get("type") != 16:
                continue
            data = a.get("data", "")
            chunks = re.findall(r'"((?:[^"\\]|\\.)*)"', data)
            if chunks:
                out += b"".join(c.encode("utf-8") for c in chunks)
            else:
                out += data.encode("utf-8")
        return out
    raise _DNSProblem("备用 DNS 查询失败（%s）" % type(last).__name__)


def _dns_lookup(name, timeout=5):
    """查询 DKIM 公钥 TXT 记录。找不到记录返回 b''；DNS/网络故障抛出 _DNSProblem。"""
    name = _dns_name(name)
    sys_problem = None
    try:
        got = _dns_lookup_system(name, timeout)
        if got:
            return got
    except _DNSProblem as e:
        sys_problem = str(e)
    except Exception as e:
        sys_problem = "DNS 查询出错（%s）" % type(e).__name__
    # 系统 DNS 没有返回记录或出错：再用 HTTPS 公共 DNS 确认一次
    try:
        return _dns_lookup_doh(name, max(timeout, 8))
    except _DNSProblem as e:
        if sys_problem:
            raise _DNSProblem(sys_problem + "；" + str(e))
        return b""
    except Exception as e:
        raise _DNSProblem((sys_problem + "；" if sys_problem else "") + "备用 DNS 查询出错（%s）" % type(e).__name__)


def check_dkim(raw, from_domain, dnsfunc=None):
    """返回 dict: status = pass / fail / none / error，d 列表，说明。"""
    sigs = []
    msg = email.message_from_bytes(raw)
    for v in msg.get_all("DKIM-Signature") or []:
        sigs.append(parse_dkim_tags(str(v)))
    if not sigs:
        return {"status": "none", "d": [], "detail": "邮件没有 DKIM 签名"}
    try:
        import dkim
    except Exception:
        return {"status": "error", "d": [x.get("d", "?") for x in sigs],
                "detail": "未安装 dkimpy/dnspython，无法验证 DKIM"}
    if dnsfunc is None:
        try:
            import dns.resolver  # noqa: F401
        except Exception:
            return {"status": "error", "d": [x.get("d", "?") for x in sigs],
                    "detail": "未安装 dnspython，无法验证 DKIM"}
    lookup = dnsfunc or _dns_lookup
    problems = []

    results = []
    passed_aligned = False
    passed_any = False
    dns_error = False
    for idx, tags in enumerate(sigs):
        d = tags.get("d", "?")
        problems.clear()
        state = {"problem": None}

        def dns_probe(name, timeout=5, _st=state):
            try:
                return lookup(name, timeout=timeout)
            except _DNSProblem as e:
                _st["problem"] = str(e)
                return b""
            except Exception as e:
                _st["problem"] = f"DNS 查询出错（{type(e).__name__}）"
                return b""

        try:
            ok = dkim.DKIM(raw, timeout=8).verify(idx=idx, dnsfunc=dns_probe)
        except Exception:
            ok = False
        if state["problem"]:
            st = "error"
            dns_error = True
            problems.append(state["problem"])
        elif ok:
            st = "pass"
        else:
            st = "fail"
        aligned = dkim_aligned(d, from_domain)
        results.append((d, st, aligned))
        if st == "pass":
            passed_any = True
            if aligned:
                passed_aligned = True
    ds = [r[0] for r in results]
    desc = "；".join(
        f"d={d} {'通过' if st == 'pass' else '不通过' if st == 'fail' else '无法检查'}"
        + ("（与发件域名一致）" if al else "（与发件域名不一致或非官方域名）")
        for d, st, al in results)
    if passed_aligned:
        status = "pass"
    elif dns_error and not passed_aligned:
        status = "error"
        desc += "；" + (problems[0] if problems else "DNS/网络错误")
    elif passed_any:
        status = "fail"
    else:
        status = "fail"
    return {"status": status, "d": ds, "detail": desc, "aligned_pass": passed_aligned}


def parse_auth_headers(msg):
    """读取 163 添加的 Authentication-Results / X-* 头里的 spf/dkim/dmarc 结果（仅辅助参考）。"""
    found = {}
    srcs = []
    for k, v in msg.items():
        kl = k.lower()
        if kl == "authentication-results" or (kl.startswith("x-") and re.search(r"auth|spf|dkim|dmarc", kl + " " + str(v).lower())):
            text = str(v).replace("\r", " ").replace("\n", " ")
            hit = False
            for mech in ("spf", "dkim", "dmarc"):
                m = re.search(r"\b" + mech + r"\s*=\s*([a-z]+)", text, re.I)
                if m and mech not in found:
                    found[mech] = m.group(1).lower()
                    hit = True
            if hit:
                srcs.append(k)
    return found, srcs


def judge_sender(msg, raw, dnsfunc=None):
    name, addr, domain = from_parts(msg)
    subj = dec(msg.get("Subject"))
    a_ok = is_official_domain(domain)
    claims = any(w in (name or "").lower() or w in (subj or "").lower() for w in ALIPAY_CLAIM_WORDS)
    dk = check_dkim(raw, domain, dnsfunc=dnsfunc)
    auth, auth_srcs = parse_auth_headers(msg)
    b_ok = dk["status"] == "pass"
    if a_ok and b_ok:
        verdict, why = "官方", ""
    elif claims and not a_ok:
        verdict = "可疑"
        why = f"发件域名 {domain or '(无)'} 不是支付宝官方域名（疑似仿冒）"
        if dk["status"] == "none":
            why += "；DKIM 签名缺失"
    elif dk["status"] == "error" and a_ok:
        verdict, why = "未验证", "DKIM 无法检查：" + dk["detail"]
    elif claims or a_ok:
        verdict = "可疑"
        reasons = []
        if not a_ok:
            reasons.append(f"发件域名 {domain or '(无)'} 不是支付宝官方域名")
        if not b_ok:
            reasons.append("DKIM " + ("签名缺失" if dk["status"] == "none" else "验证未通过或签名域名不一致"))
        why = "；".join(reasons)
    else:
        verdict, why = "未验证", "非支付宝相关发件人"
    auth_txt = "，".join(f"{m}={auth[m]}" for m in ("spf", "dkim", "dmarc") if m in auth) or "无"
    if auth_srcs:
        auth_txt += f"（来自 {', '.join(sorted(set(auth_srcs)))}）"
    detail = (f"发件域名：{domain or '(无)'}（{'官方域名' if a_ok else '非官方域名'}） | "
              f"DKIM：{dk['detail']} | 163 验证头：{auth_txt}"
              + (f" | 说明：{why}" if why else ""))
    return verdict, detail



def _dkim_available():
    try:
        import dkim  # noqa: F401
        import dns.resolver  # noqa: F401
        return True
    except Exception:
        return False


def width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def pad(s, w):
    return s + " " * max(0, w - width(s))


def print_table(rows):
    heads = ["序号", "寄件人", "主题", "时间（北京时间）", "验证"]
    cols = list(zip(*([heads] + rows))) if rows else [[h] for h in heads]
    ws = [max(width(x) for x in col) for col in cols]
    line = "+" + "+".join("-" * (w + 2) for w in ws) + "+"
    print(line)
    print("| " + " | ".join(pad(h, w) for h, w in zip(heads, ws)) + " |")
    print(line)
    for r in rows:
        print("| " + " | ".join(pad(x, w) for x, w in zip(r, ws)) + " |")
    print(line)


def errtext(e):
    if isinstance(e, (list, tuple)):
        e = b" ".join(x for x in e if isinstance(x, bytes)) or str(e)
    if isinstance(e, bytes):
        e = e.decode("utf-8", errors="replace")
    s = str(e)
    m = re.fullmatch(r"\[?b(['\"])(.*)\1\]?", s.strip())
    if m:
        s = m.group(2)
    return s


def explain_login_error(msg):
    m = msg.lower()
    hints = []
    if "unsafe login" in m:
        hints.append("163 认为是不安全登录：通常是 IMAP ID 命令没发成功，或 163 风控限制。")
    if "authentication" in m or "login" in m or "password" in m or "invalid" in m or "failure" in m:
        hints.append("可能原因：授权码错误或已失效；163 邮箱没有开启 IMAP/SMTP 服务；填的是登录密码而不是授权码。")
        hints.append("请到 163 网页版邮箱「设置 → POP3/SMTP/IMAP」确认 IMAP 已开启，必要时重新生成授权码。")
    return hints


# ===================== Telegram 回传（v6）=====================
TG_MSG_LIMIT = 4096
TG_CAPTION_LIMIT = 1024
BOT_TOKEN_RE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")
VERDICT_EMOJI = {"官方": "✅", "可疑": "⚠️", "未验证": "❔"}
_TG_TOKEN = ""  # 仅内存，用于遮蔽输出


def mask_token(tok):
    tok = str(tok or "")
    if ":" not in tok:
        return "••••"
    left = tok.split(":", 1)[0]
    return left[:4] + ("…" if len(left) > 4 else "") + ":" + "•" * 8


def tg_scrub(text):
    text = str(text)
    if _TG_TOKEN:
        text = text.replace(_TG_TOKEN, mask_token(_TG_TOKEN))
    if _SECRET:
        text = text.replace(_SECRET, "[已隐藏]")
    return BOT_TOKEN_RE.sub(lambda m: mask_token(m.group(0)), text)


def _read_token_file(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if len(line) >= 2 and line[0] == line[-1] and line[0] in "\"'":
                    line = line[1:-1].strip()
                return line if BOT_TOKEN_RE.fullmatch(line) else ""
    except OSError:
        return ""
    return ""


def _inside_tool(path):
    try:
        return os.path.commonpath([os.path.abspath(path), BASE_DIR]) == os.path.abspath(BASE_DIR)
    except ValueError:
        return False


def find_token(cfg):
    """只读取本工具文件夹里的 Token 文件。返回 (token, 来源路径说明)。"""
    tf = (cfg.get("TG_TOKEN_FILE") or "").strip().strip('"') or "bot_token.txt"
    p = tf if os.path.isabs(tf) else os.path.join(BASE_DIR, tf)
    if not _inside_tool(p):
        p = os.path.join(BASE_DIR, "bot_token.txt")
    if os.path.isfile(p):
        tok = _read_token_file(p)
        if tok:
            return tok, p
    return "", p


def _read_first_line(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
    except OSError:
        pass
    return ""


def find_proxy(cfg):
    """返回 (代理地址, 来源)。只读本工具文件夹里的 proxy.txt。格式：socks5://127.0.0.1:1080 或 http://127.0.0.1:7890"""
    p = (cfg.get("TG_PROXY") or "").strip()
    if p and not p.lower().endswith(".txt"):
        return p, "配置 TG_PROXY"
    name = p or "proxy.txt"
    path = name if os.path.isabs(name) else os.path.join(BASE_DIR, name)
    if not _inside_tool(path):
        path = os.path.join(BASE_DIR, "proxy.txt")
    if os.path.isfile(path):
        line = _read_first_line(path)
        if line:
            return line, path
    return "", ""


def normalize_proxy(raw):
    from urllib.parse import urlparse, quote, unquote
    u = urlparse(raw if "://" in raw else "socks5://" + raw)
    scheme = {"socks5": "socks5h", "socks5h": "socks5h", "socks4": "socks4",
              "http": "http", "https": "http"}.get((u.scheme or "").lower())
    if not scheme or not u.hostname or not u.port:
        raise ValueError("代理格式应为 socks5://127.0.0.1:1080 或 http://127.0.0.1:7890")
    auth = ""
    if u.username:
        auth = quote(unquote(u.username), safe="")
        if u.password:
            auth += ":" + quote(unquote(u.password), safe="")
        auth += "@"
    return "%s://%s%s:%d" % (scheme, auth, u.hostname, u.port), "%s://%s:%d" % (scheme, u.hostname, u.port)


class TGError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


class Telegram:
    def __init__(self, token, api_base, proxy_url=None):
        self.token = token
        self.api_base = (api_base or "https://api.telegram.org").rstrip("/")
        self.proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

    def _url(self, method):
        return "%s/bot%s/%s" % (self.api_base, self.token, method)

    def call(self, method, data=None, files=None, timeout=60):
        import requests
        try:
            r = requests.post(self._url(method), data=data or {}, files=files, timeout=timeout,
                              proxies=self.proxies)
        except requests.exceptions.ProxyError as e:
            raise TGError("代理连接失败：" + tg_scrub(e))
        except requests.exceptions.SSLError as e:
            raise TGError("加密连接失败：" + tg_scrub(e))
        except requests.exceptions.ConnectionError as e:
            raise TGError("无法连接 Telegram（网络不通或需要代理）：" + tg_scrub(type(e).__name__))
        except requests.exceptions.Timeout:
            raise TGError("连接 Telegram 超时")
        except Exception as e:
            raise TGError("请求出错：" + tg_scrub(type(e).__name__))
        try:
            j = r.json()
        except Exception:
            raise TGError("Telegram 返回了无法识别的内容（HTTP %d）" % r.status_code, r.status_code)
        if not j.get("ok"):
            code = j.get("error_code", r.status_code)
            raise TGError(tg_scrub(j.get("description", "")), code)
        return j.get("result")


def save_chat_id(config_path, chat_id):
    lines = []
    if os.path.exists(config_path):
        with open(config_path, encoding="utf-8-sig", newline="") as f:
            lines = f.read().splitlines()
    done = False
    for i, line in enumerate(lines):
        if line.strip().upper().startswith("TG_CHAT_ID="):
            lines[i] = "TG_CHAT_ID=%s" % chat_id
            done = True
            break
    if not done:
        lines.append("TG_CHAT_ID=%s" % chat_id)
    with open(config_path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")


def setup_chat_id(tg, config_path):
    """一次性设置：读取 getUpdates（不带 offset，不确认任何更新），找私聊。返回 chat_id 或 ''。"""
    print()
    print("还没有设置接收结果的 Telegram 私聊。一次性设置方法：")
    print("  1. 在 Telegram 里打开你自己的机器人，给它发送 /start（或任意一句话）。")
    print("  2. 如果有其他程序正在用同一个机器人接收消息，请先关闭那个程序，否则会冲突。")
    try:
        ans = input("完成后按回车继续查找（输入 s 跳过，本次不发送）: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        ans = "s"
    if ans == "s":
        print("已跳过 Telegram 发送。")
        return ""
    try:
        # 不传 offset：不会把任何更新标记为已读，其他程序之后仍能收到这些消息
        updates = tg.call("getUpdates", {"timeout": 0}, timeout=30) or []
    except TGError as e:
        if e.code == 409:
            print("查找失败：Telegram 返回 409 Conflict。说明同一个机器人正被另一个程序使用，或机器人设置了 webhook。")
            print("  请关闭那个程序后重新运行，或者给本工具换一个单独的机器人；也可以在 163_imap.conf 里手动填写 TG_CHAT_ID=你的数字ID。")
        elif e.code == 401:
            print("查找失败：机器人 Token 无效（401）。请检查本文件夹里的 bot_token.txt。")
        else:
            print("查找失败：", tg_scrub(e))
        return ""
    found = {}
    for u in updates:
        m = u.get("message") or u.get("edited_message") or {}
        chat = m.get("chat") or {}
        if chat.get("type") == "private" and chat.get("id") is not None:
            name = " ".join(x for x in [chat.get("first_name"), chat.get("last_name")] if x)
            if chat.get("username"):
                name += " (@%s)" % chat["username"]
            found[str(chat["id"])] = name
    if not found:
        print("没有找到私聊消息。请先给机器人发送 /start，然后重新运行。")
        return ""
    ids = list(found)
    if len(ids) == 1:
        cid = ids[0]
    else:
        print("找到多个私聊：")
        for i, c in enumerate(ids, 1):
            print("  %d. %s  %s" % (i, c, found[c]))
        try:
            pick = input("请输入序号选择你自己的私聊（其他输入取消）: ").strip()
            cid = ids[int(pick) - 1]
        except Exception:
            print("未选择，本次不发送。")
            return ""
    print("找到私聊：ID %s  %s" % (cid, found[cid]))
    try:
        ok = input("这是你本人和机器人的私聊吗？确认后保存，以后只发到这里 (y/n): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        ok = "n"
    if ok != "y":
        print("未确认，不保存，本次不发送。")
        return ""
    try:
        save_chat_id(config_path, cid)
        print("已保存 TG_CHAT_ID=%s 到 %s" % (cid, config_path))
    except OSError as e:
        print("保存失败（本次仍会发送）：", e)
    return cid


def split_text(text, limit):
    parts = []
    text = text or ""
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


def short_reason(verdict, vdetail):
    if "说明：" in vdetail:
        return vdetail.split("说明：", 1)[1].strip()
    if verdict == "官方":
        m = re.search(r"发件域名：([^（|]+)", vdetail)
        return "发件域名 %s 为官方域名，DKIM 验证通过" % (m.group(1).strip() if m else "")
    return ""


def send_results_to_tg(cfg, config_path, rows, verdicts, details, ocr_texts, img_total):
    global _TG_TOKEN
    print()
    print("=" * 60)
    print("Telegram 回传")
    print("=" * 60)
    try:
        import requests  # noqa: F401
    except Exception:
        print("Telegram 发送失败：缺少 requests 组件。请运行：python -m pip install requests")
        return
    token, src = find_token(cfg)
    if not token:
        print("Telegram 发送失败：还没有填写机器人 Token。")
        print("  请用「记事本」打开本文件夹里的 bot_token.txt，把 Telegram 机器人的 Token 粘贴到第二行，保存后再运行。")
        print("  机器人可以在 Telegram 里找 @BotFather 新建一个。窗口上面的邮件结果不受影响。")
        return
    _TG_TOKEN = token
    print("机器人 Token：已读取（%s），来自 %s" % (mask_token(token), src))

    proxy_raw, psrc = find_proxy(cfg)
    proxy_url = None
    if proxy_raw:
        try:
            proxy_url, shown = normalize_proxy(proxy_raw)
            print("代理：%s（来自 %s）" % (shown, psrc))
            if proxy_url.startswith("socks"):
                try:
                    import socks  # noqa: F401
                except Exception:
                    print("Telegram 发送失败：使用 socks 代理需要 PySocks 组件。请运行：python -m pip install pysocks")
                    return
        except ValueError as e:
            print("代理设置无效，改为直连：", e)
    api_base = (cfg.get("TG_API_BASE") or "").strip() or "https://api.telegram.org"
    tg = Telegram(token, api_base, proxy_url)

    chat_id = (cfg.get("TG_CHAT_ID") or "").strip()
    if chat_id and not re.fullmatch(r"-?\d+", chat_id):
        print("Telegram 发送失败：配置里的 TG_CHAT_ID 不是数字。")
        return
    if not chat_id:
        chat_id = setup_chat_id(tg, config_path)
        if not chat_id:
            return
    target = str(chat_id)  # 只发到这一个私聊

    sent = 0
    failed = 0

    def send_text(text):
        nonlocal sent, failed
        for part in split_text(text, TG_MSG_LIMIT):
            try:
                tg.call("sendMessage", {"chat_id": target, "text": part})
                sent += 1
            except TGError as e:
                failed += 1
                print("Telegram 发送失败：", tg_scrub(e), ("（HTTP %s）" % e.code) if e.code else "")
                if e.code in (400, 401, 403) or e.code is None:
                    raise

    vmap = {idx: (v, d) for idx, v, d in verdicts}
    dmap = {idx: (imgs, others) for idx, imgs, others in details}
    counts = {"官方": 0, "可疑": 0, "未验证": 0}
    photos_sent = 0
    try:
        for row in rows:
            idx = int(row[0])
            verdict = row[4]
            counts[verdict] = counts.get(verdict, 0) + 1
            reason = short_reason(verdict, vmap.get(idx, ("", ""))[1])
            text = ("📧 第 %d 封\n寄件人：%s\n主题：%s\n时间（北京）：%s\n验证：%s %s%s"
                    % (idx, row[1], row[2], row[3], VERDICT_EMOJI.get(verdict, ""), verdict,
                       ("（%s）" % reason) if reason else ""))
            send_text(text)
            imgs = dmap.get(idx, ([], []))[0]
            for j, (path, ctype, fn, size) in enumerate(imgs, 1):
                head = "🖼 来自第 %d 封邮件的图片 %d：%s" % (idx, j, fn or "(内嵌图片)")
                ocr = ocr_texts.get(path)
                caption = head + (("\n识别文字：\n" + ocr) if ocr else "")
                extra = ""
                if len(caption) > TG_CAPTION_LIMIT:
                    caption = head
                    extra = ("第 %d 封 图片 %d 的识别文字：\n" % (idx, j)) + ocr if ocr else ""
                try:
                    with open(path, "rb") as f:
                        tg.call("sendPhoto", {"chat_id": target, "caption": caption},
                                files={"photo": (os.path.basename(path), f)}, timeout=120)
                    photos_sent += 1
                except TGError as e:
                    failed += 1
                    print("Telegram 图片发送失败（第 %d 封 图片 %d）：" % (idx, j), tg_scrub(e))
                    if e.code in (401, 403) or e.code is None:
                        raise
                if extra:
                    send_text(extra)
        summary = ("📊 汇总：共 %d 封邮件；✅ 官方 %d，⚠️ 可疑 %d，❔ 未验证 %d；图片 %d 张，已发送 %d 张。"
                   % (len(rows), counts.get("官方", 0), counts.get("可疑", 0), counts.get("未验证", 0),
                      img_total, photos_sent))
        send_text(summary)
    except TGError as e:
        if e.code == 403:
            print("  可能原因：你还没有给机器人发送过 /start，或已屏蔽机器人。")
        elif e.code == 401:
            print("  可能原因：机器人 Token 无效。")
        elif e.code == 400:
            print("  可能原因：TG_CHAT_ID 不正确。")
    print("Telegram 回传完成：发送 %d 条消息、%d 张图片，失败 %d 次。" % (sent, photos_sent, failed))
# =================== Telegram 回传结束 ===================


def main():
    setup_stdout()
    ap = argparse.ArgumentParser(description="只读列出 163 邮箱最近邮件，并识别图片文字")
    ap.add_argument("-n", "--count", type=int, default=5, help="最近邮件数量（默认 5）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ocr", dest="ocr", action="store_true", default=True, help="识别图片文字（默认）")
    g.add_argument("--no-ocr", dest="ocr", action="store_false", help="不识别图片文字")
    ap.add_argument("--lang", default="chi_sim+eng", help="Tesseract 语言（默认 chi_sim+eng）")
    ap.add_argument("--img-dir", default=IMG_DIR, help="图片保存文件夹（默认：脚本旁边的「邮件图片」）")
    ap.add_argument("--max-chars", type=int, default=1500, help="每张图片识别文字最多显示字符数")
    ap.add_argument("--folder", default="INBOX", help="邮箱文件夹（默认 INBOX 收件箱）")
    ap.add_argument("--config", default=CONFIG)
    ap.add_argument("--no-tg", dest="no_tg", action="store_true", help="不把结果发送到 Telegram")
    args = ap.parse_args()

    print("=" * 60)
    print("163 邮箱读取工具（只读，不会修改、删除邮件或标记已读）")
    print("=" * 60)

    cfg = load_config(args.config)
    if not cfg.get("EMAIL") or "xxx" in cfg.get("EMAIL", ""):
        print(f"配置文件里没有有效的邮箱地址，请在 {args.config} 中填写 EMAIL=你的163邮箱")
        return 1
    print(f"邮箱：{cfg['EMAIL']}    服务器：{cfg['SERVER']}:{cfg['PORT']} (SSL)")

    pw = get_authcode(cfg)
    if not pw:
        print("没有输入授权码，已退出。")
        return 1

    # 1) 连接
    try:
        M = imaplib.IMAP4_SSL(cfg["SERVER"], int(cfg["PORT"]), timeout=30)
    except (socket.gaierror,) as e:
        print("连接失败：找不到服务器地址。", scrub(e))
        print("可能原因：电脑没有联网，或 DNS 无法解析。")
        return 3
    except (socket.timeout, TimeoutError) as e:
        print("连接失败：连接超时。", scrub(e))
        print("可能原因：网络不通，或防火墙/公司网络拦截了 993 端口。")
        return 3
    except ssl.SSLError as e:
        print("连接失败：加密连接出错。", scrub(e))
        print("可能原因：网络或安全软件拦截了连接。")
        return 3
    except imaplib.IMAP4.error as e:
        print("连接失败：服务器返回了异常响应。", scrub(e))
        print("可能原因：网络、代理或安全软件拦截/改写了连接。")
        return 3
    except OSError as e:
        print("连接失败：无法连接服务器。", scrub(e))
        print("可能原因：网络不通，或防火墙拦截了 993 端口。")
        return 3

    # 2) 登录
    try:
        M.login(cfg["EMAIL"], pw)
    except imaplib.IMAP4.error as e:
        print("登录失败：", scrub(errtext(e)))
        for h in explain_login_error(errtext(e)):
            print("  " + h)
        try:
            M.logout()
        except Exception:
            pass
        return 2
    print("登录成功。")

    # 163 要求登录后、SELECT 前发送 IMAP ID，否则报 Unsafe Login
    imaplib.Commands["ID"] = ("AUTH", "SELECTED")
    ident = '("name" "myclient" "version" "1.0.0" "vendor" "myclient" "support-email" "%s")' % cfg["EMAIL"]
    try:
        M.xatom("ID", ident)
    except Exception as e:
        print("提示：ID 命令发送失败：", scrub(e))

    # 3) 读取
    try:
        typ, data = M.select(args.folder, readonly=True)
        if typ != "OK":
            print("打开文件夹失败：", scrub(errtext(data)))
            for h in explain_login_error(errtext(data)):
                print("  " + h)
            return 4
        total = int(data[0])
        print(f"文件夹 {args.folder}：共 {total} 封邮件，显示最近 {min(args.count, total)} 封（最新的在最上面）。")
        typ, data = M.search(None, "ALL")
        ids = data[0].split() if data and data[0] else []
        recent = list(reversed(ids[-args.count:])) if args.count > 0 else []

        # OCR 准备
        tess = None
        lang = args.lang
        if args.ocr:
            tess = find_tesseract()
            if tess:
                langs = tesseract_langs(tess)
                want = [l for l in lang.split("+") if l]
                missing = [l for l in want if langs and l not in langs]
                if missing:
                    print(f"提示：Tesseract 缺少语言包 {', '.join(missing)}，将只用已安装的语言识别。")
                    keep = [l for l in want if l in langs] or ["eng"]
                    lang = "+".join(keep)
            else:
                print("提示：没有找到 Tesseract，跳过图片文字识别。图片仍会保存到「邮件图片」文件夹。")
                print("      如需识别文字，请安装 Tesseract 并勾选 Chinese (Simplified) 语言包，见 使用说明.txt。")

        rows, details, verdicts = [], [], []
        ocr_texts = {}
        img_total = 0
        for idx, mid in enumerate(recent, 1):
            typ, md = M.fetch(mid, "(BODY.PEEK[])")
            raw = next((p[1] for p in md if isinstance(p, tuple)), b"")
            msg = email.message_from_bytes(raw)
            frm = fmt_from(msg.get("From"))
            subj = dec(msg.get("Subject")) or "(无主题)"
            date = fmt_date(msg.get("Date"))
            try:
                verdict, vdetail = judge_sender(msg, raw)
            except Exception as e:
                verdict, vdetail = "未验证", "验证过程出错：" + scrub(type(e).__name__)
            verdicts.append((idx, verdict, vdetail))
            rows.append([str(idx), frm.replace("\n", " "), subj.replace("\n", " ").replace("\r", " "), date, verdict])

            imgs = []
            for part in msg.walk():
                if part.is_multipart():
                    continue
                ctype = part.get_content_type()
                fn = dec(part.get_filename())
                if ctype.startswith("image/") or (fn and re.search(r"\.(png|jpe?g|gif|bmp|webp|tiff?)$", fn, re.I)):
                    payload = part.get_payload(decode=True) or b""
                    if not payload:
                        continue
                    ext = (fn.rsplit(".", 1)[-1] if fn and "." in fn else ctype.split("/")[-1]).lower()
                    k = len(imgs) + 1
                    os.makedirs(args.img_dir, exist_ok=True)
                    path = os.path.join(args.img_dir, f"邮件{idx}_图{k}_{safe_name(fn or ('内嵌图片.' + ext))}")
                    if "." not in os.path.basename(path):
                        path += "." + ext
                    with open(path, "wb") as f:
                        f.write(payload)
                    imgs.append((path, ctype, fn, len(payload)))
            others = [dec(p.get_filename()) for p in msg.walk()
                      if p.get_filename() and not p.get_content_type().startswith("image/")
                      and not re.search(r"\.(png|jpe?g|gif|bmp|webp|tiff?)$", dec(p.get_filename()), re.I)]
            details.append((idx, imgs, others))
            img_total += len(imgs)

        print()
        print_table(rows)

        print()
        print("发件人验证详情（「官方」需同时满足：发件域名为支付宝官方域名，且 DKIM 签名验证通过并与发件域名一致）：")
        for idx, verdict, vdetail in verdicts:
            print(f"第 {idx} 封 [{verdict}] {vdetail}")
        if verdicts and not _dkim_available():
            print("提示：未能加载 dkimpy/dnspython，DKIM 无法验证。可运行：python -m pip install dkimpy dnspython")

        print()
        print("图片与识别结果：")
        for idx, imgs, others in details:
            print(f"\n--- 第 {idx} 封 ---")
            if others:
                print("其他附件（未下载）：" + ", ".join(others))
            if not imgs:
                print("图片：无")
                continue
            for j, (path, ctype, fn, size) in enumerate(imgs, 1):
                print(f"图片 {j}：{fn or '(内嵌图片)'}  [{ctype}, {size} 字节]  已保存：{path}")
                if args.ocr and tess:
                    text = ocr(tess, path, lang)
                    if text and not text.startswith("[识别失败"):
                        ocr_texts[path] = text
                    if len(text) > args.max_chars:
                        text = text[:args.max_chars] + f"\n...（已截断，共 {len(text)} 字）"
                    print("  识别文字：")
                    print("  " + (text.replace("\n", "\n  ") if text else "(未识别出文字)"))
                elif args.ocr:
                    print("  识别文字：（未安装 Tesseract，已跳过）")
        print(f"\n图片总数：{img_total}" + (f"，保存在：{args.img_dir}" if img_total else ""))
        print("完成。")
        if not args.no_tg:
            try:
                send_results_to_tg(cfg, args.config, rows, verdicts, details, ocr_texts, img_total)
            except Exception as e:
                print("Telegram 发送失败：", tg_scrub(type(e).__name__ + ": " + str(e)))
    except imaplib.IMAP4.error as e:
        print("读取邮件时出错：", scrub(e))
        return 5
    except Exception as e:
        print("读取邮件时出错：", scrub(e))
        return 5
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except imaplib.IMAP4.error as e:
        print("出错：与邮箱服务器的通信中断。", scrub(e))
        sys.exit(5)
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
