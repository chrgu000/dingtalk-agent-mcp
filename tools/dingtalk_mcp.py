#!/usr/bin/env python3
"""DingTalk personal-agent MCP server (stdio JSON-RPC).

Exposes the isolated DingTalk automation (send, watch, export, analyze, files,
download) as MCP tools for opencode / codex / other MCP clients.
Diagnostics go to stderr; stdout is reserved for MCP protocol lines.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import dtagent as dt  # noqa: E402

CFG_PATH = os.path.join(ROOT, "agent", "config.json")
PLIST = os.path.join(ROOT, "agent", "com.ding.agent.plist")
EVENTS = os.path.join(ROOT, "agent", "events.jsonl")
REPLIES = os.path.join(ROOT, "agent", "replies.jsonl")
WATCH_LOG = os.path.join(ROOT, "agent", "watch.log")


def log(*a):
    print("[dingtalk-mcp]", *a, file=sys.stderr, flush=True)


def load_cfg():
    return dt.load_config(CFG_PATH)


def save_cfg(cfg):
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def watcher_info():
    uid = os.getuid()
    out = subprocess.run(["launchctl", "print", f"gui/{uid}/com.ding.agent"],
                         capture_output=True, text=True).stdout
    running = "state = running" in out
    pid = None
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("pid = "):
            pid = s.split("=", 1)[1].strip()
    return {"running": running, "pid": pid}


def read_tail_jsonl(path, limit):
    if not os.path.exists(path):
        return []
    lines = open(path, encoding="utf-8").read().splitlines()[-limit:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def watch_start(cids, enabled=True, context_messages=20, interval=1.0):
    cfg = load_cfg()
    ar = cfg.setdefault("auto_reply", {})
    ar["enabled"] = bool(enabled)
    ar["cids"] = cids
    ar["context_messages"] = int(context_messages)
    save_cfg(cfg)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/com.ding.agent"], capture_output=True)
    time.sleep(0.5)
    p = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", PLIST], capture_output=True, text=True)
    time.sleep(1.5)
    info = watcher_info()
    info["bootstrap_rc"] = p.returncode
    info["bootstrap_err"] = (p.stderr or "").strip()
    info["cids"] = cids
    info["auto_reply"] = bool(enabled)
    return info


def watch_stop():
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/com.ding.agent"], capture_output=True)
    return watcher_info()


def conversation_title(con, cid, me):
    row = con.execute("SELECT title,type,memberCount FROM tbconversation WHERE cid=?", (cid,)).fetchone()
    if not row:
        return cid, (1 if ":" in cid else 2), 2
    title, ctype, mc = row
    if ctype == 1 and ":" in cid:
        others = [x for x in cid.split(":") if x != str(me)]
        if others:
            try:
                title = dt.lookup_name(con, int(others[0]))
            except Exception:
                pass
    return title, ctype, mc


def tool_status():
    cfg = load_cfg()
    store = dt.Store(cfg)
    sock = dt.find_socket(cfg)
    procs = subprocess.run(["pgrep", "-fl", "DingTalk.app/Contents/MacOS/DingTalk"],
                           capture_output=True, text=True).stdout.strip().splitlines()
    info = {
        "dingtalk_processes": procs,
        "agent_socket": sock,
        "watcher": watcher_info(),
        "auto_reply": cfg.get("auto_reply"),
        "recent_replies": read_tail_jsonl(REPLIES, 3),
    }
    return json.dumps(info, ensure_ascii=False, indent=2)


def tool_list_conversations(limit=30):
    cfg = load_cfg()
    store = dt.Store(cfg)
    store.refresh()
    con = store.connect()
    me = int(cfg["self_uid"])
    rows = con.execute(
        "SELECT cid,type,title,lastMid,unreadCount,memberCount FROM tbconversation ORDER BY lastMid DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    out = []
    for cid, ctype, title, last_mid, unread, mc in rows:
        if ctype == 1 and ":" in cid:
            others = [x for x in cid.split(":") if x != str(me)]
            if others:
                try:
                    title = dt.lookup_name(con, int(others[0]))
                except Exception:
                    pass
        out.append(f"{cid}\t{'单聊' if ctype == 1 else ('群聊' if ctype == 2 else ctype)}\t成员={mc}\t未读={unread}\t{title}")
    con.close()
    return "\n".join(out) or "没有会话"


def tool_list_messages(cid, limit=30, from_time=None, to_time=None):
    cfg = load_cfg()
    store = dt.Store(cfg)
    if from_time or to_time:
        start = dt.parse_time_ms(from_time) if from_time else None
        end = dt.parse_time_ms(to_time) if to_time else None
        msgs = dt.fetch_messages_range(store, cid, start, end)
    else:
        msgs = dt.fetch_messages(store, cid, limit=int(limit))
    return dt.transcript(msgs) or "没有消息"


def tool_export_messages(cid, from_time=None, to_time=None, fmt="md", save=True):
    cfg = load_cfg()
    store = dt.Store(cfg)
    info = dt.conversation_info(store, cid)
    start = dt.parse_time_ms(from_time) if from_time else None
    end = dt.parse_time_ms(to_time) if to_time else None
    msgs = dt.fetch_messages_range(store, cid, start, end)
    if not msgs:
        return "该时间范围内没有消息"
    if fmt == "json":
        text = json.dumps({"conversation": info, "range": {"from": from_time, "to": to_time},
                           "count": len(msgs), "messages": msgs}, ensure_ascii=False, indent=2)
    elif fmt == "md":
        lines = [f"# {info['title']}（{info['kind']}，{cid}）", "",
                 f"- 时间范围：{from_time or '最早'} ~ {to_time or '最新'}",
                 f"- 消息数量：{len(msgs)}", ""]
        for m in msgs:
            lines.append(f"- **{m['time']}** {m['sender']}：{m['text']}".replace("\n", "\n  "))
        text = "\n".join(lines)
    else:
        text = dt.transcript(msgs)
    if save:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = os.path.join(ROOT, "agent", "exports")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{cid.replace(':', '_')}_{ts}.{fmt}")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        preview = text if len(text) <= 6000 else text[:6000] + f"\n...（共 {len(msgs)} 条，完整内容见文件）"
        return f"已保存到 {path}\n\n{preview}"
    return text


def tool_analyze_conversation(cid, from_time=None, to_time=None, question=None):
    cfg = load_cfg()
    store = dt.Store(cfg)
    info = dt.conversation_info(store, cid)
    start = dt.parse_time_ms(from_time) if from_time else None
    end = dt.parse_time_ms(to_time) if to_time else None
    msgs = dt.fetch_messages_range(store, cid, start, end)
    if not msgs:
        return "该时间范围内没有消息"
    if question:
        sys_prompt = ("你是严谨的中文分析助理。请只依据给定的钉钉聊天记录回答用户的问题；"
                      "信息不足时明确说明，不要编造。")
        user = f"会话：{info['title']}（{info['kind']}，{cid}）\n消息数：{len(msgs)}\n\n{dt.transcript(msgs)}\n\n用户问题：{question}"
    else:
        sys_prompt = cfg.get("analysis_prompt") or (
            "你是严谨的中文分析助理。请基于给定的钉钉聊天记录完成分析：梳理主题与时间线、关键结论/决定、"
            "待办事项与负责人、风险与未决问题。不要编造记录中没有的信息。")
        user = f"会话：{info['title']}（{info['kind']}，{cid}）\n消息数：{len(msgs)}\n\n{dt.transcript(msgs)}"
    return dt.llm_complete(cfg, sys_prompt, user)


def tool_list_files(cid):
    cfg = load_cfg()
    store = dt.Store(cfg)
    info = dt.conversation_info(store, cid)
    store.refresh()
    con = store.connect()
    tables = store.message_tables(con)
    name_cache = {}
    entries = []
    for t in tables:
        q = f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type FROM {t} WHERE cid=?"
        for r in con.execute(q, (cid,)).fetchall():
            m = dt.decode_row(con, r, name_cache)
            for att in dt.extract_file_attachments(r[8], r[4]):
                entries.append((m, att))
    con.close()
    entries.sort(key=lambda x: (x[0]["createdAt"] or 0, x[0]["mid"] or 0))
    if not entries:
        return f"{info['title']} 没有文件附件"
    lines = [f"{info['title']}（{info['kind']}，{cid}）共 {len(entries)} 个文件："]
    for i, (m, a) in enumerate(entries, 1):
        lines.append(f"{i}. [{m['time']}] {m['sender']} 上传 {a['name']} ({a['size']} bytes) "
                     f"fileId={a['fileId']} spaceId={a['spaceId']} expire={a['expireTime']}")
    return "\n".join(lines)


def tool_download_files(cid, name_contains=None, dest="agent/downloads"):
    cfg = load_cfg()
    store = dt.Store(cfg)
    store.refresh()
    con = store.connect()
    tables = store.message_tables(con)
    name_cache = {}
    entries = []
    for t in tables:
        q = f"SELECT primaryKey,cid,mid,senderId,contentType,createdAt,messageStatus,recallStatus,content,type FROM {t} WHERE cid=?"
        for r in con.execute(q, (cid,)).fetchall():
            m = dt.decode_row(con, r, name_cache)
            for att in dt.extract_file_attachments(r[8], r[4]):
                entries.append((m, att))
    con.close()
    if name_contains:
        entries = [(m, a) for m, a in entries if name_contains in a["name"]]
    if not entries:
        return "没有匹配的文件"
    dest_dir = dest if os.path.isabs(dest) else os.path.join(ROOT, dest)
    lines = []
    for m, att in entries:
        ok, path = dt.download_attachment(cfg, cid, att, dest_dir)
        lines.append(f"{att['name']} ({att['size']} bytes): {'下载成功' if ok else '下载失败'} -> {path}")
    return "\n".join(lines)


def tool_send_message(cid, text):
    cfg = load_cfg()
    ok, desc = dt.send_message(cfg, cid, text)
    return ("OK: " if ok else "ERR: ") + desc


def tool_get_events(limit=20):
    ev = read_tail_jsonl(EVENTS, int(limit))
    return json.dumps(ev, ensure_ascii=False, indent=2)


def tool_get_replies(limit=20):
    rep = read_tail_jsonl(REPLIES, int(limit))
    return json.dumps(rep, ensure_ascii=False, indent=2)


TOOLS = [
    {"name": "dingtalk_status", "description": "查看隔离钉钉进程、控制 socket、监听器与自动回复配置状态",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_conversations", "description": "列出最近会话（单聊/群聊）",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 30}}}},
    {"name": "list_messages", "description": "读取一个会话的消息，可按时间范围过滤",
     "inputSchema": {"type": "object", "properties": {
         "cid": {"type": "string"}, "limit": {"type": "integer", "default": 30},
         "from": {"type": "string"}, "to": {"type": "string"}}, "required": ["cid"]}},
    {"name": "export_messages", "description": "导出一个会话在指定时间跨度的聊天记录（md/json/txt 文件），可供另存或分析",
     "inputSchema": {"type": "object", "properties": {
         "cid": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"},
         "format": {"type": "string", "enum": ["md", "json", "txt"], "default": "md"},
         "save": {"type": "boolean", "default": True}}, "required": ["cid"]}},
    {"name": "analyze_conversation", "description": "用 LLM 分析一个会话（单聊/群聊）指定时间跨度的聊天记录",
     "inputSchema": {"type": "object", "properties": {
         "cid": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"},
         "question": {"type": "string"}}, "required": ["cid"]}},
    {"name": "list_files", "description": "列出一个会话中上传的文件附件",
     "inputSchema": {"type": "object", "properties": {"cid": {"type": "string"}}, "required": ["cid"]}},
    {"name": "download_files", "description": "下载一个会话中的文件附件（可指定文件名子串）",
     "inputSchema": {"type": "object", "properties": {
         "cid": {"type": "string"}, "name_contains": {"type": "string"},
         "dest": {"type": "string", "default": "agent/downloads"}}, "required": ["cid"]}},
    {"name": "send_message", "description": "以当前登录账号向指定会话发送一条文本消息",
     "inputSchema": {"type": "object", "properties": {
         "cid": {"type": "string"}, "text": {"type": "string"}}, "required": ["cid", "text"]}},
    {"name": "create_todo", "description": "在钉钉“我的待办”创建待办并设置提醒（默认到期前 15 分钟提醒）",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string"}, "note": {"type": "string", "default": ""},
         "due_time": {"type": "string", "description": "到期时间，例如 '2026-12-29 18:40'"},
         "remind_minutes_before": {"type": "integer", "default": 15},
         "remind_time": {"type": "string", "description": "绝对提醒时间（可选，覆盖 remind_minutes_before）"},
         "priority": {"type": "integer", "default": 20}},
         "required": ["title"]}},
    {"name": "watch_start", "description": "启动/重启消息监听与自动回复（默认 20 秒轮询，设置 stat 无变化时不重复解密）。默认不监听任何会话，必须显式传入 cids：[\"*\"] 表示所有单聊，或指定 cid 列表。只回复单聊，回复前会读取上下文交给 LLM 并自动加 AI 标记",
     "inputSchema": {"type": "object", "properties": {
         "cids": {"type": "array", "items": {"type": "string"}, "description": "必填：[\"*\"] 或具体会话 cid 列表"},
         "auto_reply": {"type": "boolean", "default": True},
         "context_messages": {"type": "integer", "default": 20}}, "required": ["cids"]}},
    {"name": "watch_stop", "description": "停止消息监听与自动回复",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_events", "description": "获取最近监听到的新消息事件",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 20}}}},
    {"name": "get_replies", "description": "获取最近的自动回复记录",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 20}}}},
]


def call_tool(name, args):
    args = args or {}
    if name == "dingtalk_status":
        return tool_status()
    if name == "list_conversations":
        return tool_list_conversations(args.get("limit", 30))
    if name == "list_messages":
        return tool_list_messages(args["cid"], args.get("limit", 30), args.get("from"), args.get("to"))
    if name == "export_messages":
        return tool_export_messages(args["cid"], args.get("from"), args.get("to"),
                                    args.get("format", "md"), args.get("save", True))
    if name == "analyze_conversation":
        return tool_analyze_conversation(args["cid"], args.get("from"), args.get("to"), args.get("question"))
    if name == "list_files":
        return tool_list_files(args["cid"])
    if name == "download_files":
        return tool_download_files(args["cid"], args.get("name_contains"), args.get("dest", "agent/downloads"))
    if name == "send_message":
        return tool_send_message(args["cid"], args["text"])
    if name == "create_todo":
        cfg = load_cfg()
        res = dt.create_todo(
            cfg, args["title"], note=args.get("note", ""),
            due_time=args.get("due_time"),
            remind_minutes_before=None if args.get("remind_time") else args.get("remind_minutes_before", 15),
            priority=args.get("priority", 20), custom_remind_time=args.get("remind_time"),
        )
        if res.get("ok"):
            d = res["result"]
            return json.dumps({"ok": True, "id": d.get("id"), "content": d.get("content"),
                               "dueDate": d.get("dueDate"), "reminder": res["payload"].get("reminder")},
                              ensure_ascii=False, indent=2)
        return "ERROR: " + json.dumps(res.get("raw", res), ensure_ascii=False)[:1000]
    if name == "watch_start":
        cids = args.get("cids")
        if not cids:
            raise ValueError("必须显式指定 cids（例如 [\"*\"] 或具体会话 cid 列表）")
        info = watch_start(cids, args.get("auto_reply", True), args.get("context_messages", 20))
        return json.dumps(info, ensure_ascii=False)
    if name == "watch_stop":
        return json.dumps(watch_stop(), ensure_ascii=False)
    if name == "get_events":
        return tool_get_events(args.get("limit", 20))
    if name == "get_replies":
        return tool_get_replies(args.get("limit", 20))
    raise ValueError("unknown tool: " + name)


def send_resp(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    log("server starting")
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except Exception as e:
            log("bad json", e)
            continue
        rid = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        if method == "initialize":
            send_resp({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "dingtalk-personal-agent", "version": "0.1.0"},
            }})
        elif method in ("notifications/initialized", "initialized"):
            continue
        elif method == "tools/list":
            send_resp({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                text = call_tool(name, args)
                send_resp({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)}],
                    "isError": False,
                }})
            except Exception as e:
                log("tool error", name, repr(e))
                send_resp({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": f"ERROR: {e}"}],
                    "isError": True,
                }})
        elif method == "ping":
            send_resp({"jsonrpc": "2.0", "id": rid, "result": {}})
        else:
            if rid is not None:
                send_resp({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found: " + method}})


if __name__ == "__main__":
    main()
