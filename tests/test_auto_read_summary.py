#!/usr/bin/env python3
"""auto_read 语音摘要单测：urlopen 全部打桩，不联网、不装 pytest。

跑法：.venv/bin/python tests/test_auto_read_summary.py

被测行为（src/auto_read.py）：
  1. 一句话以内的回复不调用模型，原样播
  2. 长回复只播模型返回的那一句，且不超 AR_SUMMARY_MAX_CHARS
  3. 模型报错/超时 → 回退首句抽取，代码块、表格、链接不进播报
  4. AR_SUMMARY=off（SUMMARY=False）→ 不调用模型
  5. 超长时尽量停在标点上，不切半句
"""
import importlib.util
import json
import os

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "auto_read.py")
spec = importlib.util.spec_from_file_location("auto_read", SRC)
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)

LONG = """## 结论
Silero VAD 已经上线：句尾判定从 590ms 缩到 102ms。

```python
seg = make_segmenter()
```

- 细节：见 https://example.com/doc
| 指标 | 值 |
| --- | --- |
"""


class _Resp:
    def __init__(self, said):
        self._said = said

    def read(self):
        return json.dumps({"choices": [{"message": {"content": self._said}}]}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


calls = []


def stub(behaviour, key="sk-test"):
    """把 urlopen 换成 behaviour(req)→响应；key 换成固定值。"""
    calls.clear()
    orig_open, orig_key = ar.urllib.request.urlopen, ar.api_key
    ar.urllib.request.urlopen = lambda req, timeout=None: (calls.append(req), behaviour(req))[1]
    ar.api_key = lambda: key
    return orig_open, orig_key


def restore(saved):
    ar.urllib.request.urlopen, ar.api_key = saved


def run(fn):
    orig = (ar.SUMMARY, ar.SUMMARY_MAX)
    ar.SUMMARY, ar.SUMMARY_MAX = True, 45
    try:
        fn()
    finally:
        ar.SUMMARY, ar.SUMMARY_MAX = orig


def check_short_text_skips_api():
    saved = stub(lambda req: (_ for _ in ()).throw(AssertionError("短句不该调用模型")))
    try:
        assert ar.summarize("现在 3 点 20。") == "现在 3 点 20。"
        assert calls == [], calls
    finally:
        restore(saved)


def check_uses_model_sentence():
    saved = stub(lambda req: _Resp("Silero VAD 已上线，句尾延迟降到 102 毫秒。"))
    try:
        said = ar.summarize(LONG)
        assert said == "Silero VAD 已上线，句尾延迟降到 102 毫秒。", said
        assert len(calls) == 1, calls
        assert calls[0].full_url.endswith("/chat/completions"), calls[0].full_url
        assert calls[0].get_header("Authorization") == "Bearer sk-test"
    finally:
        restore(saved)


def check_over_limit_is_clipped_at_punctuation():
    saved = stub(lambda req: _Resp("甲" * 30 + "，" + "乙" * 30))
    try:
        said = ar.summarize(LONG)
        assert len(said) <= ar.SUMMARY_MAX, said
        assert said == "甲" * 30, said        # 停在逗号处，而不是硬切 45 字
    finally:
        restore(saved)


def check_api_failure_falls_back():
    def boom(req):
        raise OSError("network down")
    saved = stub(boom)
    try:
        said = ar.summarize(LONG)
        assert said, "回退结果不能为空"
        assert "make_segmenter" not in said, said        # 代码块不进播报
        assert "https" not in said, said                 # 链接不进播报
        assert len(said) <= ar.SUMMARY_MAX, said
    finally:
        restore(saved)


def check_summary_off_makes_no_call():
    saved = stub(lambda req: (_ for _ in ()).throw(AssertionError("关掉后不该调用模型")))
    ar.SUMMARY = False
    try:
        said = ar.summarize(LONG)
        assert said and len(said) <= ar.SUMMARY_MAX, said
        assert calls == [], calls
    finally:
        ar.SUMMARY = True
        restore(saved)


def check_plain_strips_markup():
    out = ar.plain(LONG)
    assert "make_segmenter" not in out, out
    assert "https" not in out and "|" not in out, out
    assert "Silero VAD 已经上线" in out, out


def check_first_sentence_stops_at_punctuation():
    said = ar.first_sentence("结论：" + "一" * 30 + "。" + "二" * 30, 45)
    assert said.endswith("。"), said
    assert not said.startswith("结论："), said


CHECKS = [check_short_text_skips_api, check_uses_model_sentence,
          check_over_limit_is_clipped_at_punctuation, check_api_failure_falls_back,
          check_summary_off_makes_no_call, check_plain_strips_markup,
          check_first_sentence_stops_at_punctuation]


def main():
    ok = 0
    for fn in CHECKS:
        run(fn)
        ok += 1
        print(f"  ok  {fn.__name__}")
    print(f"{ok}/{len(CHECKS)} passed")


if __name__ == "__main__":
    main()
