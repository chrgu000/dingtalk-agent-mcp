#!/usr/bin/env python3
"""Bootstrap the DingTalk personal-agent stack on a macOS machine.

Modes:
  --target work       compile hooks, make/refresh an isolated copy under work/,
                      launch it with fake HOME + DYLD_INSERT_LIBRARIES, start watcher
  --target installed  compile hooks, inject dinghook directly into the original
                      /Applications/DingTalk.app via DYLD_INSERT_LIBRARIES (no
                      copy, no re-sign, no HOME redirect), start watcher

Run with --compile-only / --no-restart for a dry check that doesn't relaunch.
After first launch in work/installed mode scan the QR code once; login state is
kept in the target app's own data directory.
"""
import argparse
import getpass
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_DIR = os.path.join(ROOT, "agent")
BIN_DIR = os.path.join(AGENT_DIR, "bin")
CAPTURES = os.path.join(ROOT, "captures")
CONFIG = os.path.join(AGENT_DIR, "config.json")


def run(cmd, check=False, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{p.stderr}")
    return p


def _launchd_path():
    parts = []
    npm = os.path.expanduser("~/.npm-global/bin")
    if os.path.isdir(npm):
        parts.append(npm)
    for p in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if p not in parts:
            parts.append(p)
    return ":".join(parts)


def compile_hooks(need_homehook):
    os.makedirs(BIN_DIR, exist_ok=True)
    run(["clang", "-dynamiclib", "-o", os.path.join(BIN_DIR, "dinghook.dylib"),
         os.path.join(AGENT_DIR, "dinghook.m"), "-framework", "Foundation", "-framework", "AppKit",
         "-fobjc-arc"], check=True)
    if need_homehook:
        run(["clang", "-dynamiclib", "-o", os.path.join(BIN_DIR, "homehook.dylib"),
             os.path.join(AGENT_DIR, "homehook.c")], check=True)
    print("[bootstrap] compiled hooks in", BIN_DIR)


def prepare_work_app(src_app):
    dst = os.path.join(ROOT, "work", "DingTalk.app")
    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        run(["ditto", "--noacl", "--norsrc", src_app, dst], check=True)
    nested = os.path.join(dst, "DingTalk.app")
    if os.path.exists(nested):
        shutil.rmtree(nested)
    run(["codesign", "--force", "--deep", "--sign", "-", dst], check=True)
    run(["codesign", "--verify", "--deep", "--strict", dst], check=True)
    print("[bootstrap] work app ready:", dst)
    return dst


def write_plist(path, data):
    with open(path, "wb") as f:
        plistlib.dump(data, f)


def detect_identity(app_support_dir, cfg):
    """Find newest v3 (or v2) user dir and uid from logs/dirs."""
    uid = cfg.get("uid", "")
    data_dir = None
    if os.path.isdir(app_support_dir):
        dirs = [os.path.join(app_support_dir, d) for d in os.listdir(app_support_dir)]
        v3 = [d for d in dirs if os.path.isdir(d) and d.endswith("_v3") and os.path.exists(os.path.join(d, "user_config"))]
        v2 = [d for d in dirs if os.path.isdir(d) and d.endswith("_v2")]
        if v3:
            data_dir = max(v3, key=os.path.getmtime)
        elif v2:
            # legacy v2 dirs have no user_config; their key is md5(uid).hex[:16]
            data_dir = max(v2, key=os.path.getmtime)
        # UID from logs
        log_dir = os.path.join(app_support_dir, "log")
        for name in sorted(os.listdir(log_dir), reverse=True) if os.path.isdir(log_dir) else []:
            if name.startswith("gaea.log"):
                try:
                    txt = open(os.path.join(log_dir, name), "rb").read().decode("utf-8", "ignore")
                except Exception:
                    continue
                m = re.findall(r"uid=(\d{4,})", txt)
                if m:
                    uid = m[-1]
                    break
        if uid == cfg.get("uid"):
            for d in v2:
                base = os.path.basename(d)
                mm = re.match(r"^(\d+)_v2$", base)
                if mm:
                    uid = mm.group(1)
                    break
    if data_dir:
        cfg["uid"] = str(uid)
        cfg["self_uid"] = int(uid)
        cfg["data_dir"] = data_dir
        # derive /full/path; if v2 has no user_config, use_v3 will appear after login
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=["work", "installed"], default="work")
    ap.add_argument("--source-app", default="/Applications/DingTalk.app")
    ap.add_argument("--interval", type=float, default=20.0)
    ap.add_argument("--compile-only", action="store_true")
    ap.add_argument("--no-restart", action="store_true")
    args = ap.parse_args()

    os.makedirs(AGENT_DIR, exist_ok=True)
    os.makedirs(CAPTURES, exist_ok=True)
    os.makedirs(os.path.join(AGENT_DIR, "exports"), exist_ok=True)
    os.makedirs(os.path.join(AGENT_DIR, "downloads"), exist_ok=True)

    compile_hooks(need_homehook=(args.target == "work"))
    if args.compile_only:
        return

    cfg = json.load(open(CONFIG, encoding="utf-8")) if os.path.exists(CONFIG) else {}
    cfg.setdefault("provider", {"type": "command", "command": [
        "opencode", "run", "-m", "openrouter/deepseek/deepseek-v4.1-flash-1214",
        "--format", "json", "{prompt}"], "timeout": 180})
    cfg.setdefault("auto_reply", {"enabled": False, "cids": [], "context_messages": 20,
                                  "settle_seconds": 1.5, "marker": "（这是AI自动回复的）",
                                  "system_prompt": "你是私人助理，请根据聊天记录用中文简洁礼貌地回复最后一条消息。只输出回复正文，不要加解释。回复末尾另起一行加上：（这是AI自动回复的）"})
    cfg.setdefault("decrypted_db", "/tmp/dingtalk_agent_live.db")
    cfg.setdefault("events_file", "agent/events.jsonl")
    cfg.setdefault("replies_file", "agent/replies.jsonl")
    cfg.setdefault("agent_dir", "agent")

    dinghook = os.path.join(BIN_DIR, "dinghook.dylib")
    if args.target == "work":
        app_path = prepare_work_app(args.source_app)
        fake_home = os.path.join(ROOT, "home")
        for sub in ("Library/Application Support", "Library/Preferences", "Library/Caches",
                    "Library/Containers", "Library/Keychains", "Library/Saved Application State"):
            os.makedirs(os.path.join(fake_home, sub), exist_ok=True)
        homehook = os.path.join(BIN_DIR, "homehook.dylib")
        env = {
            "HOME": fake_home,
            "DING_FAKE_HOME": fake_home,
            "DING_AGENT_DIR": AGENT_DIR,
            "USER": getpass.getuser(),
            "DYLD_INSERT_LIBRARIES": homehook + ":" + dinghook,
        }
        support_root = os.path.join(fake_home, "Library", "Application Support", "DingTalkMac")
    else:
        app_path = args.source_app
        env = {"DYLD_INSERT_LIBRARIES": dinghook, "DING_AGENT_DIR": AGENT_DIR}
        support_root = os.path.expanduser("~/Library/Application Support/DingTalkMac")
        cfg["target_app_path"] = app_path

    cfg["target"] = args.target
    cfg["target_app_path"] = app_path
    cfg = detect_identity(support_root, cfg)
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")

    app_plist = os.path.join(AGENT_DIR, "com.ding.once.plist")
    write_plist(app_plist, {
        "Label": "com.ding.once",
        "ProgramArguments": [os.path.join(app_path, "Contents", "MacOS", "DingTalk")],
        "EnvironmentVariables": env,
        "KeepAlive": False,
        "RunAtLoad": True,
        "StandardOutPath": os.path.join(CAPTURES, "once.log"),
        "StandardErrorPath": os.path.join(CAPTURES, "once.log"),
    })

    watcher_plist = os.path.join(AGENT_DIR, "com.ding.agent.plist")
    write_plist(watcher_plist, {
        "Label": "com.ding.agent",
        "ProgramArguments": [sys.executable, os.path.join(ROOT, "tools", "dtagent.py"),
                             "watch", "--interval", str(args.interval)],
        "WorkingDirectory": ROOT,
        "EnvironmentVariables": {
            "HOME": os.path.expanduser("~"),
            "PATH": _launchd_path(),
        },
        "KeepAlive": True,
        "RunAtLoad": True,
        "StandardOutPath": os.path.join(AGENT_DIR, "watch.log"),
        "StandardErrorPath": os.path.join(AGENT_DIR, "watch.log"),
    })

    if not args.no_restart:
        uid = os.getuid()
        run(["launchctl", "bootout", f"gui/{uid}/com.ding.agent"])
        run(["launchctl", "bootout", f"gui/{uid}/com.ding.once"])
        time.sleep(1)
        r = run(["launchctl", "bootstrap", f"gui/{uid}", app_plist])
        if r.returncode != 0:
            print("[bootstrap] app bootstrap failed:", r.stderr.strip())
        time.sleep(2)
        if cfg.get("data_dir") and os.path.isdir(cfg["data_dir"]):
            r = run(["launchctl", "bootstrap", f"gui/{uid}", watcher_plist])
            if r.returncode != 0:
                print("[bootstrap] watcher bootstrap failed:", r.stderr.strip())
        else:
            print("[bootstrap] no data dir yet; log in once, then re-run bootstrap to start watcher")
        print("[bootstrap] launched target:", app_path)
        print("[bootstrap] if the login window appears, scan the QR code once.")

    print("[bootstrap] target=%s data_dir=%s uid=%s" % (cfg.get("target"), cfg.get("data_dir"), cfg.get("uid")))
    print("[bootstrap] MCP server command:", sys.executable, os.path.join(ROOT, "tools", "dingtalk_mcp.py"))


if __name__ == "__main__":
    main()
