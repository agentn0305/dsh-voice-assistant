#!/usr/bin/env python3
"""多工作区监听的单测：不联网、不起线程、不碰真实 zstd。

跑法：.venv/bin/python tests/test_auto_read_multi.py

被测行为（src/auto_read.py）：
  1. AR_WORKSPACE=* 覆盖 ~/.dsh/sessions 下所有工作区；也接受逗号分隔的白名单
  2. 只轮询 ACTIVE_WINDOW 内被写过的会话，旧会话不进轮询集
  3. 新会话第一次出现只记基线，历史不朗读
  4. 同一轮里两个工作区各自 turn/end → 各播一次；文件没变时不重复播
  5. 会话文件被截断重建 → 游标归零，不崩、不补播
"""
import importlib.util
import json
import os
import tempfile
import time

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "auto_read.py")
spec = importlib.util.spec_from_file_location("auto_read", SRC)
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)

spoken = []


def evt(text):
    return json.dumps({"type": "assistant/message",
                       "data": {"message": {"content": [{"type": "text", "text": text}]}}},
                      ensure_ascii=False)


END = json.dumps({"type": "turn/end"})


def make_root(workspaces):
    """建一个假的 ~/.dsh/sessions：{工作区名: [会话名, ...]}"""
    root = tempfile.mkdtemp(prefix="ar-multi-")
    for ws, sessions in workspaces.items():
        for name in sessions:
            d = os.path.join(root, ws, name)
            os.makedirs(d)
            open(os.path.join(d, "session.v4.jsonl.zstd"), "w").close()
    return root


def session_path(root, ws, name):
    return os.path.join(root, ws, name, "session.v4.jsonl.zstd")


def append(path, *lines):
    with open(path, "a") as fh:
        fh.write("\n".join(lines) + "\n")


def wire(root, pattern="*", window=600.0):
    """把模块指向假目录；read_lines 直接读明文（真实现走 zstd），speak 记下来。"""
    spoken.clear()
    ar.SESS_ROOT, ar.RAW_WORKSPACE, ar.ACTIVE_WINDOW = root, pattern, window
    ar.read_lines = lambda path: [l for l in open(path).read().splitlines() if l.strip()]
    ar.speak = lambda t: spoken.append(t)
    ar.summarize = lambda t: t


def check_workspace_dirs_all():
    root = make_root({"ws1": ["a"], "ws2": ["b"]})
    wire(root, "*")
    got = sorted(os.path.basename(d) for d in ar.workspace_dirs())
    assert got == ["ws1", "ws2"], got


def check_workspace_dirs_list():
    root = make_root({"ws1": ["a"], "ws2": ["b"]})
    wire(root, "ws2, ws1")
    got = [os.path.basename(d) for d in ar.workspace_dirs()]
    assert got == ["ws2", "ws1"], got


def check_active_window_filters_old():
    root = make_root({"ws1": ["old", "new"]})
    wire(root)
    old = session_path(root, "ws1", "old")
    past = time.time() - 3600
    os.utime(old, (past, past))
    names = [os.path.basename(os.path.dirname(p)) for p in ar.active_sessions()]
    assert names == ["new"], names


def check_baseline_then_speak():
    root = make_root({"ws1": ["s"]})
    wire(root)
    p = session_path(root, "ws1", "s")
    append(p, evt("历史回复"), END)          # 启动前已有的内容
    seen = {}
    ar.poll_once(seen)
    assert spoken == [], spoken               # 历史不朗读
    append(p, evt("新的回复"), END)
    ar.poll_once(seen)
    assert spoken == ["新的回复"], spoken
    ar.poll_once(seen)                        # 没有新内容
    assert spoken == ["新的回复"], spoken


def check_two_workspaces_both_speak():
    root = make_root({"ws1": ["a"], "ws2": ["b"]})
    wire(root)
    pa, pb = session_path(root, "ws1", "a"), session_path(root, "ws2", "b")
    seen = {}
    ar.poll_once(seen)                        # 建立基线
    append(pa, evt("工作区一的结论"), END)
    append(pb, evt("工作区二的结论"), END)
    ar.poll_once(seen)
    assert sorted(spoken) == sorted(["工作区一的结论", "工作区二的结论"]), spoken


def check_two_turns_same_session():
    root = make_root({"ws1": ["a"]})
    wire(root)
    p = session_path(root, "ws1", "a")
    seen = {}
    ar.poll_once(seen)
    append(p, evt("第一轮"), END, evt("第二轮"), END)
    ar.poll_once(seen)
    assert spoken == ["第一轮", "第二轮"], spoken


def check_truncated_file_resets():
    root = make_root({"ws1": ["a"]})
    wire(root)
    p = session_path(root, "ws1", "a")
    seen = {}
    append(p, evt("旧的"), END)
    ar.poll_once(seen)                        # 基线
    append(p, evt("中间"), END)
    ar.poll_once(seen)
    with open(p, "w") as fh:                  # 会话被重建，只留一条新内容
        fh.write(evt("重建后") + "\n" + END + "\n")
    ar.poll_once(seen)
    assert spoken[-1] == "重建后", spoken


CHECKS = [check_workspace_dirs_all, check_workspace_dirs_list, check_active_window_filters_old,
          check_baseline_then_speak, check_two_workspaces_both_speak,
          check_two_turns_same_session, check_truncated_file_resets]


def main():
    ok = 0
    for fn in CHECKS:
        fn()
        ok += 1
        print(f"  ok  {fn.__name__}")
    print(f"{ok}/{len(CHECKS)} passed")


if __name__ == "__main__":
    main()
