"""web_search 占位符过滤回归（不含任何真实 key）。用法：.venv/bin/python test_web_search_key.py"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from plugins_func.functions.web_search import _usable_api_key as U

placeholders = ["sk-xxx", "SK-XXX", " sk-xxx ", "sk-xxxxxxxxxxxxxxxx", "sk-xxxxxxxxxxxx-xxx", "你的api key",
                "your_api_key", "your-api-key", "${DEEPSEEK_API_KEY}", "placeholder", "", None, 123]
bad = [p for p in placeholders if U(p) != ""]
fake_real = "sk-" + "0123456789abcdef" * 2
ok = not bad and U(fake_real) == fake_real
print("占位符全部被过滤:", not bad, bad or "")
print("形态正常的 key 原样保留:", U(fake_real) == fake_real)
print("结果：" + ("全部通过" if ok else "失败"))
sys.exit(0 if ok else 1)
