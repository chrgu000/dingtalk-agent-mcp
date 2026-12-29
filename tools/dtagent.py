#!/usr/bin/env python3
"""DingTalk Mac personal agent helper.

Reads the isolated experimental copy's encrypted DB (AES-128-ECB), watches for
new messages, sends messages through the injected dinghook.dylib control socket,
and can answer/summarize with an LLM provider.
"""
import argparse
import base64
import glob
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from decrypt_dingtalk_db import derive_key, decrypt_ecb  # noqa: E402

DEFAULT_CONFIG = os.path.join(ROOT, "agent", "config.json")


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.data_dir = os.path.join(ROOT, cfg["data_dir"])
        self.db_enc = os.path.join(self.data_dir, "DBFiles", "dingtalk.db")
        self.wal_enc = os.path.join(self.data_dir, "DBFiles", "dingtalk.db-wal")
        self.user_config = os.path.join(self.data_dir, "user_config")
        self.out_path = os.path.join(ROOT, cfg["decrypted_db"])
        self.uid = cfg["uid"]
        self.key, _ = derive_key(self.user_config, self.uid)
        self.sig = None
        self.refresh(force=True)

    def _signature(self):
        parts = []
        for p in (self.db_enc, self.wal_enc):
            try:
                st = os.stat(p)
                parts.append((st.st_size, st.st_mtime_ns))
            except FileNotFoundError:
                parts.append(None)
        return tuple(parts)

    def refresh(self, force=False):
        sig = self._signature()
        if not force and sig == self.sig and os.path.exists(self.out_path):
            return False
        # Stream-decrypt the main DB in 1 MiB chunks (AES-ECB is block-independent)
        tmp = self.out_path + ".tmp"
        page_size = 4096
        with open(self.db_enc, "rb") as fin:
            first = fin.read(4096)
            pt1 = decrypt_ecb(self.key, first)
            if pt1[:16] == b"SQLite format 3\x00":
                page_size = struct.unpack(">H", pt1[16:18])[0]
                if page_size == 1:
                    page_size = 65536
            fin.seek(0)
            dec = Cipher(algorithms.AES(self.key), modes.ECB()).decryptor()
            with open(tmp, "wb") as fout:
                while True:
                    chunk = fin.read(1 << 20)
                    if not chunk:
                        break
                    if len(chunk) % 16:
                        chunk += bytes(16 - len(chunk) % 16)
                    fout.write(dec.update(chunk))
                fout.write(dec.finalize())
        maxpg = (os.path.getsize(tmp) + page_size - 1) // page_size
        with open(tmp, "r+b") as fout:
            if os.path.exists(self.wal_enc):
                wal = open(self.wal_enc, "rb").read()
                if len(wal) >= 32:
                    wal_salt = wal[16:24]
                    frame_size = 24 + page_size
                    nframes = (len(wal) - 32) // frame_size
                    frames = []
                    last_commit = -1
                    for fi in range(nframes):
                        off = 32 + fi * frame_size
                        fh = wal[off:off + 24]
                        if fh[8:16] != wal_salt:
                            break
                        pgno = struct.unpack(">I", fh[0:4])[0]
                        dbsize = struct.unpack(">I", fh[4:8])[0]
                        enc = wal[off + 24:off + 24 + page_size]
                        frames.append((pgno, dbsize, decrypt_ecb(self.key, enc)))
                        if dbsize != 0:
                            last_commit = fi
                    for fi in range(last_commit + 1):
                        pgno, _, pt = frames[fi]
                        fout.seek((pgno - 1) * page_size)
                        fout.write(pt)
                        if pgno > maxpg:
                            maxpg = pgno
            size = maxpg * page_size
            fout.truncate(size)
        os.replace(tmp, self.out_path)
        self.sig = sig
        return True

    def connect(self):
        return sqlite3.connect(f"file:{self.out_path}?mode=ro", uri=True)

    def message_tables(self, con):
        rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'tbmsg_[0-9][0-9][0-9]' ORDER BY name"
        ).fetchall()
        return [r[0] for r in rows]


def lookup_name(con, uid):
    row = con.execute("SELECT nick, realName FROM tbuser_profile_v2 WHERE uid=?", (uid,)).fetchone()
    if row:
        return row[0] or row[1] or str(uid)
    return str(uid)


def message_text(content, content_type, recall_status=0):
    if recall_status:
        return "[已撤回]"
    if content is None:
        return ""
    s = content if isinstance(content, str) else str(content)
    try:
        obj = json.loads(s)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        for k in ("text", "content", "title"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v
    if content_type == 1:
        return (obj or {}).get("text", "") if isinstance(obj, dict) else s
    if content_type == 2:
        return "[图片]"
    if content_type == 3:
        return "[文件]"
    if content_type in (4, 6):
        return "[语音/视频]"
    if content_type == 5:
        return "[链接/卡片]"
    return f"[contentType={content_type}]"


def decode_row(con, row, name_cache):
    pk, cid, mid, sender, ctype, created, mstatus, recall, content, mtype = row
    if sender not in name_cache:
        name_cache[sender] = lookup_name(con, sender)
    text = message_text(content, ctype, recall or 0)
    ts = datetime.fromtimestamp((created or 0) / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    return {
        "cid": cid,
        "mid": mid,
        "primaryKey": pk,
        "senderId": sender,
        "sender": name_cache[sender],
        "contentType": ctype,
        "createdAt": created,
        "time": ts,
        "messageStatus": mstatus,
        "recallStatus": recall,
        "text": text,
    }


def fetch_messages(store, cid, limit=30, scan_ms=None):
    if store.refresh():
        pass
    con = store.connect()
    tables = store.message_tables(con)
    name_cache = {}
    rows = []
    for t in tables:
        if scan_ms is not None:
            q = f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type FROM {t} WHERE cid=? AND createdAt>=?"
            rows.extend(con.execute(q, (cid, scan_ms)).fetchall())
        else:
            q = f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type FROM {t} WHERE cid=? ORDER BY createdAt DESC LIMIT ?"
            rows.extend(con.execute(q, (cid, limit)).fetchall())
    msgs = [decode_row(con, r, name_cache) for r in rows]
    msgs.sort(key=lambda m: (m["createdAt"] or 0, m["mid"] or 0))
    con.close()
    if scan_ms is None and limit:
        msgs = msgs[-limit:]
    return msgs


def scan_new_messages(store, seen, since_ms, scan_until_ms):
    """Return rows with createdAt in [since_ms, scan_until_ms] whose mid is unseen."""
    changed = store.refresh()
    if not changed:
        return []
    con = store.connect()
    tables = store.message_tables(con)
    name_cache = {}
    out = []
    for t in tables:
        q = (f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type "
             f"FROM {t} WHERE createdAt>=? AND createdAt<=?")
        for r in con.execute(q, (since_ms, scan_until_ms)).fetchall():
            mid = r[2]
            if mid in seen:
                continue
            seen.add(mid)
            out.append(decode_row(con, r, name_cache))
    con.close()
    out.sort(key=lambda m: (m["createdAt"] or 0, m["mid"] or 0))
    return out


def find_socket(cfg):
    agent_dir = os.path.join(ROOT, cfg.get("agent_dir", "agent"))
    candidates = sorted(glob.glob(os.path.join(agent_dir, "agent.*.sock")), key=os.path.getmtime, reverse=True)
    for p in candidates:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.5)
            s.connect(p)
            s.sendall(b"PING\n")
            resp = s.recv(64)
            s.close()
            if b"PONG" in resp:
                return p
        except OSError:
            continue
    return None


def send_message(cfg, cid, text):
    path = find_socket(cfg)
    if not path:
        raise RuntimeError("no live agent socket (is the isolated DingTalk app running with dinghook?)")
    bcid = base64.b64encode(cid.encode()).decode()
    btext = base64.b64encode(text.encode()).decode()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(25)
    s.connect(path)
    s.sendall(("SEND\t" + bcid + "\t" + btext + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    line = data.decode(errors="replace").strip()
    parts = line.split("\t")
    desc = ""
    if len(parts) >= 2:
        try:
            desc = base64.b64decode(parts[1]).decode(errors="replace")
        except Exception:
            desc = parts[1]
    return parts[0] == "OK", desc


def llm_complete(cfg, system_prompt, user_prompt):
    prov = cfg.get("provider", {})
    ptype = prov.get("type", "command")
    if ptype == "command":
        prompt = system_prompt + "\n\n" + user_prompt
        cmd = [a.replace("{prompt}", prompt) for a in prov["command"]]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=prov.get("timeout", 180), cwd="/tmp")
        out = p.stdout or ""
        if "--format" in cmd and "json" in cmd:
            texts = []
            for line in out.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                part = ev.get("part") or {}
                if ev.get("type") == "text" and part.get("text"):
                    texts.append(part["text"])
            if texts:
                return "".join(texts)
        out = re.sub(r"\x1b\[[0-9;]*m", "", out)
        lines = [l for l in out.strip().splitlines() if l.strip()]
        return lines[-1].strip() if lines else ""
    if ptype == "openai":
        base = prov["base_url"].rstrip("/")
        key = os.environ.get(prov.get("api_key_env", "OPENAI_API_KEY"), "")
        payload = {
            "model": prov["model"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        req = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=prov.get("timeout", 120)) as r:
            data = json.loads(r.read().decode())
        return data["choices"][0]["message"]["content"]
    raise ValueError("unknown provider type: " + ptype)


def parse_time_ms(s):
    if s is None:
        return None
    s = s.strip()
    if s.isdigit():
        return int(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y/%m/%d"):
        try:
            return int(datetime.strptime(s, fmt).timestamp() * 1000)
        except ValueError:
            pass
    raise ValueError("无法解析时间: " + s)


def fetch_messages_range(store, cid, start_ms=None, end_ms=None):
    if store.refresh():
        pass
    con = store.connect()
    tables = store.message_tables(con)
    name_cache = {}
    rows = []
    for t in tables:
        q = f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type FROM {t} WHERE cid=?"
        params = [cid]
        if start_ms is not None:
            q += " AND createdAt>=?"
            params.append(start_ms)
        if end_ms is not None:
            q += " AND createdAt<=?"
            params.append(end_ms)
        rows.extend(con.execute(q, params).fetchall())
    msgs = [decode_row(con, r, name_cache) for r in rows]
    msgs.sort(key=lambda m: (m["createdAt"] or 0, m["mid"] or 0))
    con.close()
    return msgs


def conversation_info(store, cid):
    store.refresh()
    con = store.connect()
    conv = con.execute("SELECT cid,type,title,memberCount FROM tbconversation WHERE cid=?", (cid,)).fetchone()
    me = int(store.cfg["self_uid"])
    if conv:
        info = {"cid": conv[0], "type": conv[1], "title": conv[2], "memberCount": conv[3]}
    else:
        info = {"cid": cid, "type": 1 if ":" in cid else 2, "title": cid, "memberCount": 2}
    if info["type"] == 1 and ":" in cid:
        others = [x for x in cid.split(":") if x != str(me)]
        if others:
            info["title"] = lookup_name(con, int(others[0]))
    con.close()
    info["kind"] = "单聊" if info["type"] == 1 else ("群聊" if info["type"] == 2 else str(info["type"]))
    return info


def extract_file_attachments(content, content_type):
    """Return metadata for uploaded file attachments in a message."""
    if not content:
        return []
    try:
        obj = json.loads(content) if isinstance(content, str) else content
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    atts = obj.get("attachments") or []
    out = []
    for a in atts:
        if not isinstance(a, dict):
            continue
        ext_raw = a.get("extension")
        ext = {}
        if isinstance(ext_raw, str):
            try:
                ext = json.loads(ext_raw)
            except Exception:
                ext = {}
        elif isinstance(ext_raw, dict):
            ext = ext_raw
        fname = ext.get("f_name") or ext.get("fileName") or ext.get("name")
        fid = ext.get("f_id") or ext.get("fileId") or ext.get("mediaId")
        if not fname and not fid:
            continue
        size = ext.get("f_size") or ext.get("fileSize") or a.get("size")
        try:
            size = int(size)
        except Exception:
            size = 0
        out.append({
            "name": fname or str(fid),
            "size": size,
            "fileId": str(fid or ""),
            "spaceId": str(ext.get("s_id") or ""),
            "path": ext.get("path") or ("/" + (fname or str(fid))),
            "fileType": ext.get("f_type") or (os.path.splitext(fname or "")[1].lstrip(".")),
            "expireTime": ext.get("sp_expireTime"),
            "spaceType": ext.get("sp_dentrySpaceType"),
            "raw": ext,
        })
    return out


def import_export_helpers():
    pass


def transcript(messages):
    lines = []
    for m in messages:
        lines.append(f"[{m['time']}] {m['sender']}: {m['text']}")
    return "\n".join(lines)


def cmd_list(cfg, args):
    store = Store(cfg)
    con = store.connect()
    for r in con.execute("SELECT cid,type,title,lastMid,unreadCount,memberCount FROM tbconversation ORDER BY lastMid DESC LIMIT ?", (args.limit,)):
        kind = "单聊" if r[1] == 1 else ("群聊" if r[1] == 2 else f"type={r[1]}")
        print(f"{r[0]}\t{kind}\t成员={r[5]}\t未读={r[4]}\t{r[2]}")
    con.close()


def cmd_dump(cfg, args):
    store = Store(cfg)
    msgs = fetch_messages(store, args.cid, limit=args.limit)
    for m in msgs:
        print(f"[{m['time']}] ({m['senderId']}) {m['sender']}: {m['text']}")


def cmd_send(cfg, args):
    ok, desc = send_message(cfg, args.cid, args.text)
    print(("OK: " if ok else "ERR: ") + desc)
    sys.exit(0 if ok else 1)


def cmd_summary(cfg, args):
    store = Store(cfg)
    msgs = fetch_messages(store, args.cid, limit=args.limit)
    if not msgs:
        print("没有找到该会话的消息")
        return
    con = store.connect()
    conv = con.execute("SELECT title,type,memberCount FROM tbconversation WHERE cid=?", (args.cid,)).fetchone()
    con.close()
    title = conv[0] if conv else args.cid
    kind = "群聊" if conv and conv[1] == 2 else "单聊"
    text = transcript(msgs)
    if args.raw:
        print(f"# {title} ({kind}, {args.cid}) 最近 {len(msgs)} 条消息\n" + text)
        return
    sys_prompt = args.system_prompt or cfg.get("summary_prompt") or (
        "你是一个严谨的中文助理。请总结下面这段钉钉聊天记录：提炼讨论主题、关键结论/决定、待办事项与负责人、需要关注的风险和时间点。不要编造记录中没有的信息，使用简洁的 Markdown 列表。"
    )
    user = f"会话：{title}（{kind}，{len(msgs)} 条消息）\n\n{text}"
    summary = llm_complete(cfg, sys_prompt, user)
    print(f"# {title} ({kind}, {args.cid}) 最近 {len(msgs)} 条消息\n")
    print(summary)


def cmd_unread(cfg, args):
    """List messages sent by me that the recipient(s) have not read yet."""
    store = Store(cfg)
    store.refresh()
    con = store.connect()
    tables = store.message_tables(con)
    conv = {r[0]: (r[1], r[2], r[3]) for r in con.execute("SELECT cid,type,title,memberCount FROM tbconversation")}
    name_cache = {}
    rows = []
    me = int(cfg["self_uid"])
    for t in tables:
        q = (f"SELECT '{t}',cid,mid,senderId,contentType,createdAt,messageStatus,unreadCount,totalCount,"
             f"readStatus,recallStatus,content,type FROM {t} "
             f"WHERE senderId=? AND unreadCount>0 AND totalCount>1 AND type=1")
        for r in con.execute(q, (me,)).fetchall():
            rows.append(r)
    rows.sort(key=lambda r: r[5] or 0, reverse=True)
    out = []
    for r in rows:
        tbl, cid, mid, sender, ctype, created, mstatus, unread, total, rstatus, recall, content, mtype = r
        c = conv.get(cid, (0, "?", 0))
        ctype_conv = c[0]
        title = c[1]
        if ctype_conv == 1 and ":" in cid:
            other = [x for x in cid.split(":") if x != str(me)]
            other_uid = int(other[0]) if other else me
            title = lookup_name(con, other_uid)
        text = message_text(content, ctype, recall)
        ts = datetime.fromtimestamp((created or 0) / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
        item = {"time": ts, "cid": cid, "title": title, "type": "单聊" if ctype_conv == 1 else ("群聊" if ctype_conv == 2 else ctype_conv),
                "unread": unread, "total": total, "readStatus": rstatus, "mid": mid, "text": text}
        out.append(item)
        print(f"{ts} | {title} | {item['type']} | 未读 {unread}/{total} | {text}")
    if not out:
        print("没有对方未读的已发送消息")
    con.close()


def socket_call(cfg, line, timeout=25):
    path = find_socket(cfg)
    if not path:
        raise RuntimeError("no live agent socket (is the isolated DingTalk app running with dinghook?)")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(path)
    s.sendall((line + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    return data.decode(errors="replace").strip()


TODO_URL = ("dingtalk://dingtalkclient/page/link?width=860&height=635&web_wnd=general"
            "&url=https%3A%2F%2Fn.dingtalk.com%2Fdingding%2Fdd-todo%2Ftodo%2Findex.html%3Ffrom%3Dpc_home%23%2Fcreate")


def to_iso_utc(s):
    if not s:
        return None
    s = s.strip()
    if s.endswith("Z"):
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    else:
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M"):
            try:
                dt = datetime.strptime(s, fmt).astimezone()
                break
            except ValueError:
                pass
        if dt is None:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.astimezone()
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def list_webviews(cfg):
    resp = socket_call(cfg, "LISTWEBVIEWS", timeout=20)
    parts = resp.split("\t")
    if len(parts) >= 2:
        try:
            return base64.b64decode(parts[1]).decode(errors="replace")
        except Exception:
            return parts[1]
    return resp


def eval_js(cfg, js, url_filter):
    b64 = lambda s: base64.b64encode(s.encode()).decode()
    resp = socket_call(cfg, "EVALJS\t" + b64(js) + "\t" + b64(url_filter), timeout=25)
    parts = resp.split("\t")
    if len(parts) >= 2:
        try:
            return base64.b64decode(parts[1]).decode(errors="replace")
        except Exception:
            return parts[1]
    return resp


def ensure_todo_webview(cfg, timeout=12):
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = list_webviews(cfg)
        if "dd-todo" in info:
            return True
        if time.time() > deadline - timeout + 0.1:
            # open (or focus) the DingTalk dd-todo create page once
            target = cfg.get("target_app_path") or os.path.join(ROOT, "work", "DingTalk.app")
            try:
                subprocess.run(["open", "-a", target, TODO_URL], timeout=8,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        time.sleep(1.0)
    return False


def create_todo(cfg, title, note="", due_time=None, remind_minutes_before=15, priority=20,
                receivers=None, reminder_type="beforeDueDate", custom_remind_time=None):
    if not ensure_todo_webview(cfg):
        raise RuntimeError("无法打开钉钉待办 H5 页面（没有找到 dd-todo webview）")
    me = str(cfg["self_uid"])
    if receivers is None:
        receivers = [me]
    due_iso = to_iso_utc(due_time) if due_time else None
    payload = {
        "content": title,
        "note": note or "",
        "involveMembers": [str(u) for u in receivers],
        "receivers": [{"userId": str(u), "role": "executor"} for u in receivers],
        "isMultiExecutor": True,
        "cal_can_verify_identity": 1,
        "support_security_guard": "1",
        "priority": int(priority),
    }
    if due_iso:
        payload["dueDate"] = due_iso
    reminder = None
    if custom_remind_time:
        reminder = {
            "memberRoles": ["executor"],
            "role": "EXECUTOR",
            "channel": 1,
            "receiverIds": [str(u) for u in receivers],
            "rules": [{"type": "customize", "date": to_iso_utc(custom_remind_time)}],
        }
    elif remind_minutes_before is not None and int(remind_minutes_before) >= 0:
        reminder = {
            "memberRoles": ["executor"],
            "role": "EXECUTOR",
            "channel": 1,
            "receiverIds": [str(u) for u in receivers],
            "rules": [{"date": None, "type": reminder_type,
                       "relative": {"value": int(remind_minutes_before), "unit": "minute"}}],
        }
    if reminder:
        payload["reminder"] = reminder
    msgid = "mcpTodo_" + str(int(time.time() * 1000))
    js = ("window.__mcpTodoResult=null; (function(){ var payload=" + json.dumps(payload, ensure_ascii=False) +
          "; var msgid=" + json.dumps(msgid) + ";"
          " window.addEventListener('message', function h(ev){ var d=ev.data;"
          " if(d && d.type==='response' && d.msgId===msgid){ window.__mcpTodoResult={success:d.success, body:d.body}; } });"
          " window.dingtalk.platform.invokeAPI(msgid, 'internal.request.lwp',"
          " {url:'/r/Adaptor/VpcTbGroup/forwardUserTask', body:[{method:'/task/create', body:payload}], headers:{}});"
          " return 'sent'; })()")
    r = eval_js(cfg, js, "dd-todo")
    if r != "sent":
        # Some webviews may be matched too; check result anyway
        pass
    deadline = time.time() + 12
    res = None
    while time.time() < deadline:
        time.sleep(0.4)
        raw = eval_js(cfg, "JSON.stringify(window.__mcpTodoResult)", "dd-todo")
        if raw and raw not in ("null", "undefined"):
            try:
                res = json.loads(raw)
                break
            except Exception:
                pass
    if not res:
        raise RuntimeError("创建待办超时：没有收到钉钉响应")
    body = res.get("body") or {}
    outer = body.get("body") or {}
    data = outer.get("data")
    if res.get("success") and outer.get("code") == 200 and isinstance(data, dict):
        return {"ok": True, "payload": payload, "result": data}
    return {"ok": False, "payload": payload, "raw": res}


def download_attachment(cfg, cid, att, dest_dir, timeout=30):
    os.makedirs(dest_dir, exist_ok=True)
    b64 = lambda s: base64.b64encode((s or "").encode()).decode()
    final_path = os.path.join(dest_dir, os.path.basename(att["name"]))
    if os.path.exists(final_path):
        os.remove(final_path)
    line = "\t".join([
        "DOWNLOAD",
        b64(att.get("spaceId", "")),
        b64(att.get("fileId", "")),
        b64(att.get("path", "")),
        b64(att["name"]),
        b64(os.path.abspath(dest_dir)),
        b64(cid),
    ])
    socket_call(cfg, line, timeout=15)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(final_path) and os.path.getsize(final_path) > 0:
            return True, final_path
        time.sleep(0.4)
    return False, final_path


def cmd_export(cfg, args):
    store = Store(cfg)
    info = conversation_info(store, args.cid)
    start_ms = parse_time_ms(args.start) if args.start else None
    end_ms = parse_time_ms(args.end) if args.end else None
    msgs = fetch_messages_range(store, args.cid, start_ms, end_ms)
    if not msgs:
        print("该时间范围内没有消息")
        return
    rng = {"from": args.start, "to": args.end}
    if args.format == "json":
        data = {"conversation": info, "range": rng, "count": len(msgs), "messages": msgs}
        text = json.dumps(data, ensure_ascii=False, indent=2)
    elif args.format == "md":
        lines = [f"# {info['title']}（{info['kind']}，{args.cid}）", "",
                 f"- 时间范围：{args.start or '最早'} ~ {args.end or '最新'}",
                 f"- 消息数量：{len(msgs)}", ""]
        for m in msgs:
            lines.append(f"- **{m['time']}** {m['sender']}：{m['text']}".replace("\n", "\n  "))
        text = "\n".join(lines)
    else:
        text = transcript(msgs)
    if args.output:
        out = args.output if os.path.isabs(args.output) else os.path.join(ROOT, args.output)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"已导出 {len(msgs)} 条消息到 {out}")
    else:
        print(text)
    if args.analyze:
        system_prompt = args.system_prompt or cfg.get("analysis_prompt") or (
            "你是一个严谨的中文分析助理。请基于给定的钉钉聊天记录完成分析：梳理主题与时间线、关键结论/决定、待办事项与负责人、风险与未决问题。不要编造记录中没有的信息。"
        )
        user = f"会话：{info['title']}（{info['kind']}，{args.cid}）\n消息数：{len(msgs)}\n\n{transcript(msgs)}"
        analysis = llm_complete(cfg, system_prompt, user)
        print("\n--- LLM 分析 ---\n" + analysis)


def cmd_files(cfg, args):
    store = Store(cfg)
    info = conversation_info(store, args.cid)
    store.refresh()
    con = store.connect()
    tables = store.message_tables(con)
    name_cache = {}
    entries = []
    for t in tables:
        q = f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type FROM {t} WHERE cid=?"
        for r in con.execute(q, (args.cid,)).fetchall():
            m = decode_row(con, r, name_cache)
            for att in extract_file_attachments(r[8], r[4]):
                entries.append((m, att))
    con.close()
    entries.sort(key=lambda x: (x[0]["createdAt"] or 0, x[0]["mid"] or 0))
    dest = args.dest if os.path.isabs(args.dest) else os.path.join(ROOT, args.dest)
    print(f"# {info['title']}（{info['kind']}，{args.cid}）共 {len(entries)} 个文件附件")
    if not entries:
        return
    for i, (m, att) in enumerate(entries, 1):
        local = None
        p = os.path.join(dest, att["name"])
        if os.path.exists(p):
            local = p
        print(f"{i}. [{m['time']}] {m['sender']} 上传 {att['name']} ({att['size']} bytes)")
        print(f"   fileId={att['fileId']} spaceId={att['spaceId']} type={att['fileType']} expire={att['expireTime']}")
        if local:
            print(f"   本地已有: {local}")
        if args.download:
            ok, path = download_attachment(cfg, args.cid, att, dest)
            print(f"   下载{'成功' if ok else '失败'}: {path}")


def cmd_todo(cfg, args):
    res = create_todo(cfg, args.title, note=args.note, due_time=args.due,
                      remind_minutes_before=None if args.remind_time else args.remind_minutes,
                      priority=args.priority, custom_remind_time=args.remind_time)
    if res.get("ok"):
        d = res["result"]
        print(f"待办创建成功 id={d.get('id')} content={d.get('content')} dueDate={d.get('dueDate')}")
        print("reminder:", json.dumps(res["payload"].get("reminder"), ensure_ascii=False))
    else:
        print("创建失败:", json.dumps(res, ensure_ascii=False)[:1000])
        sys.exit(1)


def cmd_watch(cfg, args):
    store = Store(cfg)
    con = store.connect()
    tables = store.message_tables(con)
    seen = set()
    for t in tables:
        for (mid,) in con.execute(f"SELECT mid FROM {t}"):
            seen.add(mid)
    con.close()
    last_scan = int(time.time() * 1000)
    print(f"[watch] started, {len(seen)} existing messages, socket={find_socket(cfg)}", flush=True)
    events_path = os.path.join(ROOT, cfg.get("events_file", "agent/events.jsonl"))
    replies_path = os.path.join(ROOT, cfg.get("replies_file", "agent/replies.jsonl"))
    reply_cfg = cfg.get("auto_reply", {})
    recent_emit = {}
    while True:
        try:
            now_ms = int(time.time() * 1000)
            new_msgs = scan_new_messages(store, seen, last_scan - 3000, now_ms + 5000)
            last_scan = now_ms
            for m in new_msgs:
                dedupe_key = (m["cid"], m["senderId"], m["text"])
                if now_ms - recent_emit.get(dedupe_key, 0) < 5000:
                    continue
                recent_emit[dedupe_key] = now_ms
                line = json.dumps(m, ensure_ascii=False)
                print(line, flush=True)
                with open(events_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            if reply_cfg.get("enabled"):
                # if several messages of the same conversation arrived in one
                # poll, answer only the latest one (one reply per chat)
                last_by_cid = {}
                for m in new_msgs:
                    if m["senderId"] == int(cfg["self_uid"]):
                        continue
                    last_by_cid[m["cid"]] = m
                for m in last_by_cid.values():
                    maybe_autoreply(cfg, store, reply_cfg, m, replies_path)
        except Exception as e:
            print(f"[watch] error: {e}", file=sys.stderr, flush=True)
        time.sleep(args.interval)


def is_single_chat(store, cid):
    """Only single chats may be auto-replied (groups are ignored)."""
    store.refresh()
    con = store.connect()
    row = con.execute("SELECT type FROM tbconversation WHERE cid=?", (cid,)).fetchone()
    con.close()
    if row is not None:
        return row[0] == 1
    # fallback for a brand-new conversation not yet in tbconversation:
    # single chat cids look like "selfUid:otherUid" (or "otherUid:selfUid")
    parts = cid.split(":")
    me = str(store.cfg["self_uid"])
    return len(parts) == 2 and me in parts


def maybe_autoreply(cfg, store, reply_cfg, msg, replies_path):
    cids = reply_cfg.get("cids", [])
    if not cids:
        return
    if "*" not in cids and msg["cid"] not in cids:
        return
    if msg["senderId"] == int(cfg["self_uid"]):
        return
    if not reply_cfg.get("allow_groups", False) and not is_single_chat(store, msg["cid"]):
        return
    # skip malformed/empty or recalled/system
    if not msg["text"] or msg["text"].startswith("[contentType="):
        return
    if msg["recallStatus"]:
        return
    # give the other side a moment to finish a rapid burst of messages
    time.sleep(float(reply_cfg.get("settle_seconds", 1.5)))
    limit = int(reply_cfg.get("context_messages", 12))
    history = fetch_messages(store, msg["cid"], limit=limit)
    sys_prompt = reply_cfg.get("system_prompt", "你是我的钉钉私人助理，请用中文简洁、礼貌地回复对方。")
    user = "最近的聊天记录（最后一条是需要你回复的消息）：\n" + transcript(history)
    reply = ""
    try:
        reply = llm_complete(cfg, sys_prompt, user).strip()
        marker = reply_cfg.get("marker", "（这是AI自动回复的）")
        if marker and marker not in reply:
            reply = reply + "\n" + marker
        if reply:
            ok, desc = send_message(cfg, msg["cid"], reply)
            rec = {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "in_reply_to_mid": msg["mid"],
                "cid": msg["cid"],
                "text": reply,
                "ok": ok,
                "desc": desc,
            }
            print("[auto-reply] " + json.dumps(rec, ensure_ascii=False), flush=True)
            with open(replies_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"[auto-reply] error: {e}", file=sys.stderr, flush=True)


def main():
    ap = argparse.ArgumentParser(description="DingTalk Mac personal agent")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="list conversations")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("dump", help="print recent messages of a conversation")
    p.add_argument("cid")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_dump)

    p = sub.add_parser("send", help="send a message via the isolated app")
    p.add_argument("cid")
    p.add_argument("text")
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("summary", help="summarize recent messages of a conversation")
    p.add_argument("cid")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--raw", action="store_true")
    p.add_argument("--system-prompt", default=None)
    p.set_defaults(func=cmd_summary)

    p = sub.add_parser("unread", help="list messages I sent that recipients have not read")
    p.set_defaults(func=cmd_unread)

    p = sub.add_parser("export", help="export messages of a conversation in a time range")
    p.add_argument("cid")
    p.add_argument("--from", dest="start", default=None, help="start time, e.g. '2026-12-29 00:00'")
    p.add_argument("--to", dest="end", default=None, help="end time")
    p.add_argument("--format", choices=["txt", "md", "json"], default="txt")
    p.add_argument("--output", default=None)
    p.add_argument("--analyze", action="store_true", help="analyze exported messages with LLM")
    p.add_argument("--system-prompt", default=None)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("files", help="list and optionally download file attachments of a conversation")
    p.add_argument("cid")
    p.add_argument("--download", action="store_true")
    p.add_argument("--dest", default="agent/downloads")
    p.set_defaults(func=cmd_files)

    p = sub.add_parser("todo", help="create a DingTalk todo with reminder")
    p.add_argument("title")
    p.add_argument("--note", default="")
    p.add_argument("--due", default=None, help="due time e.g. '2026-12-29 18:40'")
    p.add_argument("--remind-minutes", type=int, default=15, help="remind N minutes before due (default 15)")
    p.add_argument("--remind-time", default=None, help="absolute reminder time (overrides --remind-minutes)")
    p.add_argument("--priority", type=int, default=20)
    p.set_defaults(func=cmd_todo)

    p = sub.add_parser("watch", help="watch DB for new messages / auto-reply")
    p.add_argument("--interval", type=float, default=20.0)
    p.set_defaults(func=cmd_watch)

    args = ap.parse_args()
    cfg = load_config(args.config)
    args.func(cfg, args)


if __name__ == "__main__":
    main()
