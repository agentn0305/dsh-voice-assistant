#!/usr/bin/env python3
"""自动朗读监听器：盯住 DSH 会话日志，每轮结束时把助手回复送进 /speak。
   ——不改 DSH 内核，只读 session.v4.jsonl.zstd（zstd+JSONL）。"""
import glob, json, os, re, subprocess, sys, time, urllib.request

SESS_ROOT = os.environ.get("AR_SESSIONS", os.path.expanduser("~/.dsh/sessions"))
# 监听哪些工作区：逗号分隔的会话目录名；* 或 all = ~/.dsh/sessions 下全部工作区
RAW_WORKSPACE = os.environ.get("AR_WORKSPACE", "*").strip()
# 只轮询最近 ACTIVE_WINDOW 秒内被写过的会话，避免每次 --poll 都解压几十个旧会话
ACTIVE_WINDOW = float(os.environ.get("AR_ACTIVE_WINDOW", "600"))
TTS_URL = os.environ.get("AR_TTS", "http://127.0.0.1:8765/speak")
POLL = float(os.environ.get("AR_POLL", "1.5"))
MAX_CHARS = int(os.environ.get("AR_MAX_CHARS", "600"))
# 语音只播结论：回合结束先让模型把整段回复压成一句口语结论，失败/关闭则回退首句抽取
SUMMARY = os.environ.get("AR_SUMMARY", "on").strip().lower() not in ("0", "off", "false", "no")
SUMMARY_MAX = int(os.environ.get("AR_SUMMARY_MAX_CHARS", "45"))
SUMMARY_TIMEOUT = float(os.environ.get("AR_SUMMARY_TIMEOUT", "8"))
SUMMARY_MODEL = os.environ.get("AR_SUMMARY_MODEL", "deepseek-chat")
SUMMARY_BASE = os.environ.get("AR_SUMMARY_BASE", "https://api.deepseek.com").rstrip("/")
CRED_FILE = os.environ.get("AR_CRED_FILE", os.path.expanduser("~/.dsh/.credentials.yaml"))

# 每个会话各自一份游标：{path: {"lines": 已处理的日志行数, "size": 文件字节数, "buf": 本轮待播文本}}
state = {}


def workspace_dirs():
    if RAW_WORKSPACE in ("", "*", "all"):
        return sorted(d for d in glob.glob(os.path.join(SESS_ROOT, "*")) if os.path.isdir(d))
    return [os.path.join(SESS_ROOT, w.strip()) for w in RAW_WORKSPACE.split(",") if w.strip()]


def active_sessions(now=None):
    now = now or time.time()
    out = []
    for d in workspace_dirs():
        for path in glob.glob(os.path.join(d, "*/session.v4.jsonl.zstd")):
            try:
                if now - os.path.getmtime(path) <= ACTIVE_WINDOW:
                    out.append(path)
            except OSError:
                pass
    return out


def read_lines(path):
    try:
        out = subprocess.run(["zstd", "-dc", path], capture_output=True, timeout=30)
        return out.stdout.decode("utf-8", "replace").splitlines()
    except Exception as exc:
        print(f"read failed: {exc!r}", flush=True)
        return None


def text_of(message):
    parts = []
    for c in message.get("content") or []:
        if c.get("type") == "text" and c.get("text"):
            parts.append(c["text"])
    return "\n".join(parts).strip()


def api_key():
    try:
        with open(CRED_FILE) as f:
            for line in f:
                if line.strip().startswith("DEEPSEEK_API_KEY:"):
                    return line.split(":", 1)[1].strip().strip("'\"")
    except Exception:
        pass
    return os.environ.get("DEEPSEEK_API_KEY", "")


def plain(text):
    """去掉代码块、表格、列表符号、链接与行内代码，只留能读出口的自然语言。"""
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced or line.lstrip().startswith("|"):
            continue
        line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)          # [文字](链接) -> 文字
        line = re.sub(r"\bhttps?://\S+", "", line)
        line = re.sub(r"`[^`]*`", "", line)
        line = re.sub(r"^\s*[-*+>#\d.、]+\s*", "", line)
        line = re.sub(r"[*_~]{1,3}", "", line)
        if line.strip():
            out.append(line.strip())
    return " ".join(out)


def first_sentence(text, limit):
    text = re.sub(r"^(结论|要点|一句话|总结|回答)[:：]\s*", "", plain(text).strip())
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(ch) for ch in "。！？；，、") + 1     # 尽量停在标点上，不切半句
    return (head[:cut] if cut > limit // 2 else head).rstrip("，、, ")


def summarize(text):
    """模型压成一句结论；关掉/密钥缺失/超时/解析失败都回退到首句抽取。"""
    if len(text) <= SUMMARY_MAX:
        return text
    key = api_key() if SUMMARY else ""
    if key:
        prompt = (f"把下面这段助手回复压缩成一句中文口语结论，最多 {SUMMARY_MAX} 个字，"
                  "先说最重要的一件事（做了什么、结论是什么、或者卡在哪里），有取舍就带一句代价。"
                  "这是要念给人听的：不要分点、不要代码、不要文件路径或命令、不要网址、不要开场客套，"
                  "需要提到文件就说「那个脚本」。只输出这一句话。")
        body = json.dumps({"model": SUMMARY_MODEL, "temperature": 0.2, "max_tokens": 160,
                           "messages": [{"role": "system", "content": prompt},
                                        {"role": "user", "content": text[:4000]}]}).encode()
        req = urllib.request.Request(SUMMARY_BASE + "/chat/completions", data=body, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=SUMMARY_TIMEOUT) as r:
                msg = json.loads(r.read().decode()).get("choices", [{}])[0].get("message", {})
            said = first_sentence(msg.get("content") or "", SUMMARY_MAX)
            if said:
                print(f"summary {len(text)}->{len(said)} chars {round((time.time()-t0)*1000)}ms", flush=True)
                return said
        except Exception as exc:
            print(f"summary failed, falling back to first sentence: {exc!r}", flush=True)
    said = first_sentence(text, SUMMARY_MAX)
    print(f"summary off/local {len(text)}->{len(said)} chars", flush=True)
    return said


def speak(text):
    if not text:
        return
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
    body = json.dumps({"text": text}).encode()
    req = urllib.request.Request(TTS_URL, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            payload = json.loads(r.read().decode() or "{}")
        print(f"spoke {payload.get('chars', 0)} chars firstChunk={payload.get('firstChunkMs')}ms", flush=True)
    except Exception as exc:
        print(f"speak failed: {exc!r}", flush=True)


def handle(ev, st):
    t = ev.get("type")
    if t == "assistant/message":
        txt = text_of(ev.get("data", {}).get("message") or {})
        if txt:
            st["buf"].append(txt)
    elif t == "turn/end":
        if st["buf"]:
            speak(summarize("\n".join(st["buf"])))
        st["buf"] = []


def poll_once(seen, now=None):
    """轮询一次：新会话只记基线不朗读；有变化的会话处理新增行并在 turn/end 播报。"""
    now = now or time.time()
    for path in active_sessions(now):       # 多工作区并行跟踪，各留各的游标
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        st = seen.get(path)
        if st is None:                      # 首次见到：历史不朗读，只读之后的新内容
            lines = read_lines(path) or []
            seen[path] = {"lines": len(lines), "size": size, "buf": []}
            print(f"attached {os.path.basename(os.path.dirname(path))} baseline={len(lines)} lines (history muted)", flush=True)
            continue
        if size == st["size"]:              # 没变就不解压
            continue
        lines = read_lines(path)
        if lines is None:
            continue
        st["size"] = size
        if len(lines) < st["lines"]:        # 文件被截断/重建
            st["lines"] = 0
            st["buf"] = []
        for raw in lines[st["lines"]:]:
            try:
                handle(json.loads(raw), st)
            except Exception:
                pass
        st["lines"] = len(lines)
    for path in [p for p in seen if not os.path.exists(p)]:   # 会话被删除：清掉游标
        seen.pop(path, None)


def main():
    seen = {}
    dirs = workspace_dirs()
    if not dirs:
        print(f"no workspace session dir under {SESS_ROOT}", flush=True)
        sys.exit(1)
    print(f"watching {len(dirs)} workspace(s) {[os.path.basename(d) for d in dirs]} "
          f"window={int(ACTIVE_WINDOW)}s poll={POLL}s", flush=True)
    while True:
        poll_once(seen)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
