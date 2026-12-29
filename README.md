# 钉钉个人助理 MCP（DingTalk Personal Agent MCP）

一个运行在 macOS 上的个人钉钉自动化与 AI 助理项目：

- 把钉钉客户端能力封装成 **MCP Server**，可接入 opencode / codex 等 Agent
- 后台守护进程定时监听新消息，读取最近上下文，用 LLM 生成回复并自动发送
- 支持指定会话监听或 `cids=["*"]` 监听全部单聊；**只自动回复单聊，不自动回复群聊**
- **默认不监听、不自动回复任何会话**；必须在配置或 `watch_start` 工具中显式指定 `cids` 后才开始监听/回复
- 支持导出一个会话（单聊/群聊）指定时间跨度的聊天记录，并交给 LLM 分析
- 支持列出并下载会话中上传的文件附件
- 支持在钉钉「我的待办」创建待办，并设置到期提醒（如到期前 15 分钟）
- 支持两种运行目标：
  - `work`：隔离副本模式，复制/重签钉钉、重定向 HOME，用于安全测试
  - `installed`：直接向上游注入原始 `/Applications/DingTalk.app`，不复制、不重签、不改 HOME

> 仅用于本人账号和已授权的环境。项目不会上传或提交任何个人聊天数据、登录态、密钥。

---

## 1. 架构

```
┌──────────────┐   MCP stdio(JSON-RPC)   ┌─────────────────────────────┐
│ opencode /   │ <─────────────────────> │ tools/dingtalk_mcp.py       │
│ codex 等     │                         │  (MCP Server: 工具/控制面)   │
└──────────────┘                         └──────────────┬──────────────┘
                                                         │ 读写 config / 调 CLI / launchctl
                                                         │
┌──────────────────────────────┐      Unix Socket        │
│ tools/dtagent.py watch       │ <──────────────────────> │
│ (launchd com.ding.agent)     │  PING/SEND/GETURL/       │
│ 20s 轮询 → 解密 DB → 新消息  │  DOWNLOAD/EVALJS          │
│ → 上下文 → LLM → 回复        │                          │
└─────────────┬────────────────┘                          │
              │ AES-128-ECB + WAL 重放                    │
              ▼                                            ▼
┌──────────────────────────────┐      DYLD 注入   ┌──────────────────────────┐
│ 钉钉数据目录                  │ <─────────────── │ 钉钉进程（原始或 work）   │
│ dingtalk.db / calendar_v2.db │                  │ agent/bin/dinghook.dylib │
│ ImageFiles / 附件缓存         │                  │  - DTMojoMessageService  │
└──────────────────────────────┘                  │  - DTMojoDownloadService │
                                                  │  - WKWebView JS Bridge   │
                                                  └──────────────────────────┘
```

核心分工：

- **MCP Server** 只是控制面，负责工具调用；不依赖 MCP 客户端保持运行
- **后台监听器 `dtagent.py watch`** 是真正实时自动回复的执行者（由 `launchd` 托管，`KeepAlive=true`）
- **注入库 `dinghook.dylib`** 在钉钉进程内暴露本地 Unix Socket，复用钉钉自身登录态发送消息、下载文件、调用待办 H5 JS Bridge
- **数据库解密** 在 Python 侧完成：直接用 `uid` / `user_config.salt` 推导 AES-128-ECB 密钥，读取主库和 WAL

---

## 2. 开发过程记录

### 2.1 目标与环境确认

- 目标：个人账号、实时收发、上下文理解、会话导出/分析、文件下载、待办提醒
- 环境：macOS（Apple Silicon），钉钉 Mac **8.0.2 (48936485)**，安装路径 `/Applications/DingTalk.app`
- 钉钉结构：主二进制 289MB，包含 Qt、Flutter、GaeaMac(LWP)、safechat、libdtnest 等；本地数据在
  `~/Library/Application Support/DingTalkMac/<uid>_v2` 或 `<md5前缀>_v3`

### 2.2 隔离测试方案

为了不干扰原始安装的钉钉，测试阶段：

1. 用 `ditto --noacl --norsrc` 复制 `/Applications/DingTalk.app` 到 `work/DingTalk.app`
2. 删除嵌套副本并 ad-hoc 重签：
   ```bash
   codesign --force --deep --sign - work/DingTalk.app
   ```
3. `homehook.dylib` 拦截 `getpwuid/getpwuid_r/getpwnam/getpwnam_r`，把当前用户 `NSHomeDirectory()` 重定向到项目 `home/`，避免钉钉写真实数据目录
4. 通过 `launchd` 以项目环境变量启动：
   - `HOME=<project>/home`
   - `DING_FAKE_HOME=<project>/home`
   - `DING_AGENT_DIR=<project>/agent`
   - `DYLD_INSERT_LIBRARIES=homehook.dylib:dinghook.dylib`

> 期间排查过二维码显示“网络问题”：实际不是网络故障，而是 Clash 的 **fake-IP DNS** 返回 `198.18.x.x` 导致直连失败。切换规则模式/关闭 fake-ip 或使用真实 DNS 后二维码正常。

### 2.3 数据库加密逆向

测试账号（uid `<UID>`）的数据目录在 v3 下为 `<md5前缀><uid前4位>_v3`，其中包含 `user_config`：

```json
{"salt": "随机 32 位 hex", "salt_md5": "MD5(salt)"}
```

通过分析 `db_encrypt_util.cpp` 相关函数（`GenUserDBKeyUpgrade`、`ReadAndCheckSaltFromFile` 等）确认：

- 加密算法：**AES-128-ECB**，按 16 字节块；每页 SQLite page（默认 4096 字节）独立加密，无 IV
- 解密后页面直接得到 `SQLite format 3\0`，说明不是 SQLCipher 标准格式，而是自定义全页 ECB
- v3 密钥：
  ```
  kb  = PBKDF2-HMAC-SHA1(password = uid + salt,
                          salt = "666DingT"（即 "666DingTalk888" 前 8 字节）,
                          iterations = 1000, dkLen = 32)
  key = MD5(kb).hexdigest()[:16] 的 ASCII 字节（16 字节 AES-128 key）
  ```
- v2 旧数据目录（没有 `user_config`）密钥：
  ```
  key = MD5(uid).hexdigest()[:16] 的 ASCII 字节
  ```
- WAL 文件格式：32 字节 header + 每帧 24 字节 frame header + 4096 字节加密页；只应用 salt 匹配且到最近一次 commit 的帧
- 主 DB + WAL 重放后 `PRAGMA integrity_check = ok`

主要表：
- `tbconversation`：会话列表、类型（1 单聊 / 2 群聊）、标题、成员数
- `tbmsg_000..127`：分表消息；字段含 `cid`、`mid`、`senderId`、`contentType`、`content`（JSON 文本）、`createdAt`、`readStatus`、`unreadCount`、`totalCount` 等
- `tbuser_profile_v2`：用户昵称/姓名
- `calendar_v2.db`：待办/日程数据（`calendar_event`、`calendar`、`calendar_folder` 等）

### 2.4 消息发送与文件下载

通过 Objective-C runtime 分析找到：

- 发送文本：`DTMojoMessageService +sharedService`
  `-[DTMojoMessageService sendTextMessage:withCid:completionHandler:]`
  实现内部调用 IM 服务，使用应用当前登录态；完成回调返回 `NSError` 或 `nil`（成功）
- 下载文件：`DTMojoDownloadService +sharedService`
  - `+getSpaceURLWithSpaceId:fid:path:` 得到带钉钉鉴权的下载 URL
  - `-[DTMojoDownloadService createTaskWithUrl:option:fileName:destPath:createTaskHandler:downloadCompletionHandler:]`
  - 关键经验：`destPath` 必须是目录，最终文件名为 `destPath/fileName`；两个 block 参数必须不接收/不 retain 对象（改为 `void (^)(void)`），否则下载完成后回调参数类型不匹配会崩溃
- 文件元数据在 `contentType=501` 消息的 `attachments[].extension` JSON 中：`f_id / s_id / f_name / f_size / f_type / path / sp_expireTime` 等
- 已失效/无权限的文件服务端返回 `文件不存在或已删除` 或 401

`dinghook.dylib` 暴露本地 Unix Socket（`agent/agent.<pid>.sock`），协议为按行文本：

| 命令 | 说明 |
|---|---|
| `PING` | 返回 `PONG` |
| `SEND\t<b64 cid>\t<b64 text>` | 调用 Mojo 服务发文本，返回 `OK\t<b64 desc>` 或 `ERR\t...` |
| `GETURL\t<b64 spaceId>\t<b64 fileId>\t<b64 path>` | 取钉钉空间下载 URL |
| `DOWNLOAD\t<b64 sid>\t<b64 fid>\t<b64 path>\t<b64 fileName>\t<b64 destDir>\t<b64 cid>` | 创建下载任务 |
| `LISTWEBVIEWS` | 枚举应用内 WKWebView 及其 URL |
| `EVALJS\t<b64 js>\t<b64 urlFilter>` | 在匹配 URL 的 WKWebView 中执行 JS 并返回结果 |

### 2.5 待办提醒（重点）

1. 观察到新建待办保存在 `calendar_v2.db`：
   - `calendar_folder.folder_name = 我的待办`（`folder_id = <uid>_task`）
   - `calendar_event.subject = 标题`，`start_time/end_time` 为时间块
   - 本地 `n_alarm_list` 为空，提醒规则实际通过创建请求上传并在服务端保存
2. 从钉钉缓存的 `EAppFiles/unziped/.../992024032813422459.tar` 中提取 `dd-todo` H5 包（版本 0.251.1）
3. 找到 H5 JS 的创建接口（封装在 `/cloud/source_code/src/utils/request.ts`）：
   - 原生 JS Bridge 名称：`internal.request.lwp`
   - 对 PC：`window.dingtalk.platform.invokeAPI(msgId, 'internal.request.lwp', { url, body, headers })`
   - 响应通过 `window` 的 `message` 事件返回（`data.type==='response' && data.msgId===msgId`）
   - RPC URL：`/r/Adaptor/VpcTbGroup/forwardUserTask`
   - RPC body：`[{ method: "/task/create", body: { ... } }]`
4. `/task/create` payload 关键字段（来自 `dd-todo/todo/todo.js`）：
   ```json
   {
     "content": "待办标题",
     "note": "备注",
     "dueDate": "2026-12-29T12:30:00.000Z",
     "involveMembers": ["<UID>"],
     "receivers": [{"userId": "<UID>", "role": "executor"}],
     "isMultiExecutor": true,
     "cal_can_verify_identity": 1,
     "support_security_guard": "1",
     "priority": 20,
     "reminder": {
       "memberRoles": ["executor"],
       "role": "EXECUTOR",
       "channel": 1,
       "receiverIds": ["<UID>"],
       "rules": [
         {"date": null, "type": "beforeDueDate",
          "relative": {"value": 15, "unit": "minute"}}
       ]
     }
   }
   ```
5. 提醒规则来自 `chunk/DuetimeReminderSelect.js`：
   - 默认提前 15 分钟：`{date:null, type:"beforeDueDate", relative:{value:15, unit:"minute"}}`
   - 提前单位还支持 `hour` / `day`
   - 自定义绝对时间：`{type:"customize", date:"<ISO>"}`
   - `channel: 1` 表示应用内通知 InApp
6. 创建流程（`dtagent.create_todo`）：
   - 用 `open -a <target_app_path> "dingtalk://dingtalkclient/page/link?...dd-todo#/create"` 打开待办 H5 页
   - 等 `LISTWEBVIEWS` 出现 `dd-todo` 的 WKWebView
   - `EVALJS` 注入 `window.dingtalk.platform.invokeAPI(...)`，监听 message 事件拿结果
   - 创建后用 `/task/detail/enrich` 验证 `reminder` 字段与预期一致

### 2.6 监听与自动回复

- `tools/dtagent.py watch`：
  - 默认每 **20 秒**轮询一次；大多数轮询只 `stat` DB/WAL，只有文件 size/mtime 变化才重新解密
  - 解密采用流式 AES-ECB（1 MiB 块），433MB 主库约 0.13s；常驻内存约几十 MB
  - 启动时记录全部已有 `mid` 作为基线；之后发现新 `mid` 且属于新消息时触发处理
  - 对同一会话一次轮询内的多条消息只回一次；`settle_seconds=1.5` 给对方发完连续消息的时间
  - **单聊过滤**：`tbconversation.type == 1` 才允许自动回复（`cids=["*"]` 也只匹配单聊）
  - 回复前读取最近 `context_messages` 条消息（默认 20）拼成 transcript，交给配置的 LLM provider，自动附加 `（这是AI自动回复的）` 标记
  - 回复写入 `agent/replies.jsonl`，事件写入 `agent/events.jsonl`
- LLM provider 支持：
  - `type: "command"`：通过外部命令（例如 `opencode run ... --format json`）调用
  - `type: "openai"`：OpenAI 兼容 `/chat/completions` 接口
- MCP 客户端（opencode/codex）不适合作为实时唤醒机制，所以自动回复放在 launchd 常驻 daemon；MCP 用于控制与查询

### 2.7 原始已安装钉钉直接注入

检查 `/Applications/DingTalk.app` 的签名与 entitlements：

- Hardened Runtime：开启（`flags=0x10000(runtime)`）
- 但包含：
  - `com.apple.security.cs.allow-dyld-environment-variables = true`
  - `com.apple.security.cs.disable-library-validation = true`
  - `com.apple.security.cs.debugger = true`

因此**无需复制、无需重签**，直接用：

```bash
DYLD_INSERT_LIBRARIES=/path/to/agent/bin/dinghook.dylib \
  /Applications/DingTalk.app/Contents/MacOS/DingTalk
```

即可注入原始 app。`installed` 模式不加载 `homehook`，钉钉直接使用真实数据目录；`dtagent.py` 同时支持 v2 和 v3 目录的解密。

---

## 3. 目录结构

```
.
├── README.md                      本文件
├── requirements.txt               Python 依赖（cryptography）
├── tools/
│   ├── dtagent.py                 核心 CLI：list/dump/export/summary/files/unread/send/todo/watch
│   ├── dingtalk_mcp.py            MCP Server（stdio JSON-RPC）
│   ├── decrypt_dingtalk_db.py     数据库解密（v3/v2 + WAL）
│   └── bootstrap.py               自动编译/部署/启动脚本（work / installed）
├── agent/
│   ├── dinghook.m                 注入 dylib 源码（发送/下载/文件 URL/WebView JS/todo）
│   ├── homehook.c                 测试模式 fake HOME 注入源码
│   ├── config.example.json        配置模板
│   └── bin/                       bootstrap 编译产物（本地生成，git 忽略）
```

运行时生成（`.gitignore` 已忽略）：

- `agent/config.json`：本机实际配置（uid、data_dir、provider、自动回复等）
- `agent/com.ding.once.plist` / `agent/com.ding.agent.plist`：launchd 任务
- `agent/agent.<pid>.sock`、`agent/send.log`、`agent/watch.log`、`agent/events.jsonl`、`agent/replies.jsonl`
- `captures/`：截图、导出的解密库、日志等测试产物
- `work/`、`home/`、`original/`：测试副本与隔离数据目录

---

## 4. 新系统安装指南（macOS）

### 4.1 前置要求

- macOS，Apple Silicon（M 系列）；Intel 机器需要修改 `bootstrap.py` 编译参数增加 `-arch x86_64`
- 已安装钉钉 Mac（当前逆向版本 **8.0.2 (48936485)**；版本差异较大时需重新核对加密与 schema）
- Xcode Command Line Tools（`clang`）
- Python 3 与 `cryptography`（推荐 Homebrew Python：`/opt/homebrew/bin/python3`）
- `git`
- 可选：opencode / codex
- 网络：若本机使用 Clash 等代理，确保钉钉能拿到真实 DNS（关闭 fake-ip 或使用真实 DNS），否则登录二维码可能显示网络错误

### 4.2 安装依赖

```bash
cd /path/to/dingding
/opt/homebrew/bin/python3 -m pip install --user -r requirements.txt
```

如使用虚拟环境，请修改 `agent/com.ding.agent.plist` 中的 Python 可执行文件路径，或确保 `python3` 能找到 `cryptography`。

### 4.3 第一步：隔离测试模式（推荐先跑通）

```bash
python3 tools/bootstrap.py --target work
```

脚本会自动：

1. 编译 `agent/bin/dinghook.dylib` 和 `agent/bin/homehook.dylib`
2. 复制 `/Applications/DingTalk.app` 到 `work/DingTalk.app`、删除嵌套副本、ad-hoc 重签
3. 创建隔离 `home/` 目录
4. 写入项目级 `com.ding.once`、`com.ding.agent` plist 并通过 launchd 启动
5. 打印数据目录与 MCP 启动命令

首次启动若出现登录二维码，用**第二账号或测试账号**扫码一次；登录成功后：

```bash
python3 tools/dtagent.py list --limit 5
python3 tools/dtagent.py dump <cid> --limit 5
```

测试完成后可停止并清理 work 测试环境（或保留用于回归）：

```bash
launchctl bootout gui/$(id -u)/com.ding.agent
launchctl bootout gui/$(id -u)/com.ding.once
rm -rf work home original captures/*
```

### 4.4 第二步：直接注入原始安装钉钉（最终模式）

```bash
python3 tools/bootstrap.py --target installed
```

特点：

- 不复制、不重签 `/Applications/DingTalk.app`
- 只注入 `DYLD_INSERT_LIBRARIES=<project>/agent/bin/dinghook.dylib`
- HOME 使用真实用户目录，读取真实钉钉数据
- 自动探测 `~/Library/Application Support/DingTalkMac` 下最新的 `*_v3` 或 `*_v2` 目录与 uid
- 自动写入 `agent/config.json` 的 `target=installed`、`target_app_path`、`data_dir`
- 若尚未登录/还没有可解密数据目录，则只启动钉钉不启动 watcher；扫码登录后再次运行该命令即可

> 若本机有钉钉自带的登录启动项，建议在「系统设置 → 通用 → 登录项」中关闭，避免与 `com.ding.once` 竞争启动（本项目 LaunchAgent 会带注入启动钉钉）。

### 4.5 安装 LaunchAgent 常驻启动

`bootstrap.py` 在 `agent/` 下生成两个 plist；把它们复制到用户 LaunchAgents 目录即可登录自启：

```bash
cp -f agent/com.ding.once.plist  ~/Library/LaunchAgents/
cp -f agent/com.ding.agent.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) agent/com.ding.once.plist
launchctl bootstrap gui/$(id -u) agent/com.ding.agent.plist
```

- `com.ding.once.plist`：启动 `/Applications/DingTalk.app`（带 `DYLD_INSERT_LIBRARIES=.../dinghook.dylib` 与 `DING_AGENT_DIR`）；`KeepAlive=false`，手动退出钉钉不会自动拉起
- `com.ding.agent.plist`：启动 `dtagent.py watch --interval 20.0`；`KeepAlive=true`
- 两个 plist 中的路径由 `bootstrap.py` 按当前项目路径与 Python 路径生成；换目录后请重新运行 `bootstrap.py` 并重新复制

停止常驻：

```bash
launchctl bootout gui/$(id -u)/com.ding.agent
launchctl bootout gui/$(id -u)/com.ding.once
rm -f ~/Library/LaunchAgents/com.ding.agent.plist ~/Library/LaunchAgents/com.ding.once.plist
```

### 4.6 配置 opencode MCP

```bash
opencode mcp add --global dingtalk -- \
  /opt/homebrew/bin/python3 "$PWD/tools/dingtalk_mcp.py"
opencode mcp list
```

看到 `✓ dingtalk connected` 即成功。

### 4.7 配置 codex MCP

在 `~/.codex/config.toml` 中增加：

```toml
[mcp_servers.dingtalk]
command = "/opt/homebrew/bin/python3"
args = ["/path/to/dingding/tools/dingtalk_mcp.py"]
```

### 4.8 首次使用验证

```bash
# 1) 查看状态与监听器
python3 tools/dtagent.py list --limit 3

# 2) 发消息给自己（文件传输助手/自身会话）
python3 tools/dtagent.py send "<YOUR_UID>:<YOUR_UID>" "自测消息"

# 3) 导出并分析会话
python3 tools/dtagent.py export --help

# 4) 创建带提醒的待办
python3 tools/dtagent.py todo "测试待办" --due "2026-12-30 18:00" --remind-minutes 15
```

MCP 工具中 `dingtalk_status` 能看到 `dingtalk_processes`、`agent_socket`、`watcher`、`auto_reply` 配置与最近回复。

---

## 5. 配置说明（`agent/config.json`）

可从 `agent/config.example.json` 复制修改；`bootstrap.py` 也会自动生成。

| 字段 | 说明 |
|---|---|
| `uid` / `self_uid` | 当前钉钉账号数字 uid |
| `data_dir` | 钉钉数据目录绝对路径（v2 或 v3），或 `auto` 由 bootstrap 探测 |
| `decrypted_db` | 解密后的临时 SQLite 文件路径（默认 `/tmp/dingtalk_agent_live.db`，不写入项目目录） |
| `provider.type` | `command` 或 `openai` |
| `provider.command` | command 类型时的外部命令数组，`{prompt}` 会替换为完整提示词 |
| `provider.base_url` / `model` / `api_key_env` | openai 兼容接口配置 |
| `auto_reply.enabled` | 是否开启自动回复（默认 `false`，不会自动监听/回复任何会话） |
| `auto_reply.cids` | 默认 `[]`；需显式设置 `["*"]`（所有单聊）或指定 cid 列表；群聊永远忽略（除非 `allow_groups=true`，不建议） |
| `auto_reply.context_messages` | 回复前读取的最近消息条数（默认 20） |
| `auto_reply.settle_seconds` | 收到消息后等待合并连续消息的秒数（默认 1.5） |
| `auto_reply.marker` | 自动附加的 AI 标记（默认 `（这是AI自动回复的）`） |
| `auto_reply.system_prompt` | 回复系统提示词 |
| `target` / `target_app_path` | `work` 或 `installed`，以及对应钉钉 app 路径 |
| `summary_prompt` | 会话总结/分析的系统提示词 |

> 监听轮询间隔在 `agent/com.ding.agent.plist` 的 `--interval`（默认 20 秒），修改后重启 `com.ding.agent` 生效。

---

## 6. MCP 工具列表

| 工具 | 说明 |
|---|---|
| `dingtalk_status` | 查看钉钉进程、控制 socket、监听器状态与自动回复配置 |
| `list_conversations` | 列出最近会话（单聊/群聊） |
| `list_messages` | 读取指定会话最近消息，支持 `from`/`to` 时间过滤 |
| `export_messages` | 导出指定会话 + 时间跨度的消息到 `agent/exports/`（md/json/txt） |
| `analyze_conversation` | 用 LLM 分析指定会话/时间范围，可带 `question` |
| `list_files` | 列出会话中上传的文件附件元数据 |
| `download_files` | 下载会话中的文件附件（可选 `name_contains` 过滤） |
| `send_message` | 向指定会话发送文本消息 |
| `create_todo` | 创建钉钉待办并设置提醒（`due_time`、`remind_minutes_before` / `remind_time`） |
| `watch_start` | 启动/重启监听与自动回复；**必须显式传入 `cids`**（`["*"]` 所有单聊，或指定 cid 列表），不会默认监听任何会话 |
| `watch_stop` | 停止监听与自动回复 |
| `get_events` | 获取最近监听到的新消息事件 |
| `get_replies` | 获取最近自动回复记录 |

示例（MCP 工具调用参数）：

```json
// create_todo
{
  "title": "提交周报",
  "note": "周报模板在共享盘",
  "due_time": "2026-12-30 18:00",
  "remind_minutes_before": 15
}
```

---

## 7. 命令行用法

```bash
# 列出会话
python3 tools/dtagent.py list --limit 20

# 查看最近消息
python3 tools/dtagent.py dump "<cid>" --limit 30

# 导出时间范围内聊天记录（三种格式）
python3 tools/dtagent.py export "<cid>" \
  --from "2026-12-29 00:00" --to "2026-12-29 23:59" \
  --format md --output agent/exports/chat.md

# 导出并让 LLM 分析
python3 tools/dtagent.py export "<cid>" --from "2026-12-29" --format txt --analyze

# LLM 总结会话
python3 tools/dtagent.py summary "<cid>" --limit 100

# 列出并下载文件
python3 tools/dtagent.py files "<cid>"
python3 tools/dtagent.py files "<cid>" --download --dest agent/downloads

# 发送消息
python3 tools/dtagent.py send "<cid>" "消息内容"

# 创建带提醒待办
python3 tools/dtagent.py todo "待办标题" --note "备注" \
  --due "2026-12-30 18:00" --remind-minutes 15

# 查看对方未读的已发送消息（单聊/群聊）
python3 tools/dtagent.py unread

# 手动启动监听（一般由 launchd 托管）
python3 tools/dtagent.py watch --interval 20
```

---

## 8. 常见问题与排查

| 现象 | 处理 |
|---|---|
| 登录二维码显示网络问题 | 检查 Clash fake-IP DNS / 系统代理；钉钉需拿到真实 DNS 或关闭 fake-ip |
| 没有控制 socket | 确认钉钉是经 `bootstrap.py` 带 `DYLD_INSERT_LIBRARIES` 启动；`lsof -p <pid> \| grep dinghook` |
| `no live agent socket` | 钉钉可能重启过；确认 `agent/agent.<pid>.sock` 存在且 `PING` 返回 `PONG` |
| 监听不工作 | `launchctl print gui/$(id -u)/com.ding.agent` 看是否 running；查看 `agent/watch.log` |
| 解密报 `user_config` 相关错误 | v3 需 `user_config`；v2 无该文件会自动用 `MD5(uid)` 旧密钥 |
| 待办创建失败 | 确认钉钉有可用的 `dd-todo` WKWebView（脚本会自动 `open -a` 打开待办页）；检查 `agent/send.log` |
| 下载失败提示 `CreateTempFile` | `destPath` 必须是目录，文件名单独传；代码已处理 |
| 退出钉钉后又自动弹窗 | 不要使用 `launchctl submit`；本项目 LaunchAgent 是 `KeepAlive=false`（钉钉）与 `KeepAlive=true`（监听器） |
| 换项目目录后失效 | 重新运行 `python3 tools/bootstrap.py --target installed`，重新复制 LaunchAgents plist；`dinghook` 的目录来自 `DING_AGENT_DIR` |

---

## 9. 已知限制与安全说明

- 逆向基于钉钉 Mac **8.0.2**；钉钉升级可能改变二进制结构、表结构或加密算法
- `installed` 模式会直接把 hook 注入原始钉钉进程，属于进程注入技术；仅在本人账号与授权环境使用
- `work` 模式需要测试账号，避免与主账号登录态冲突
- 自动回复目前**只针对单聊**；群聊支持读取、导出、分析，不自动回复
- 待办创建依赖钉钉内置 `dd-todo` H5 页面与 JS Bridge；需要钉钉窗口进程正常
- LLM 调用依赖本机 `opencode`（默认）或配置的 OpenAI 兼容服务；无 LLM 时仍可使用导出、读取、文件下载、待办等非生成类工具
- 项目不会提交任何个人数据：`home/`、`work/`、`original/`、`captures/`、`agent/config.json`、运行时日志与数据库快照均被 `.gitignore` 排除
