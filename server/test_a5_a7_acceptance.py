"""
A5 & A7 验收测试脚本
- A5: control_computer 白名单、二次确认状态流转、硬红线防御、Mac系统状态、音量调节
- A7: web_search DeepSeek 官方搜索、结构化输出、容错与超时
- 注册表与回归测试: search_notes 依然可用，PluginExecutor 同时包含 search_notes、web_search、control_computer
"""

import os
import sys
import asyncio
import yaml

# 切换到 server 目录以加载相关模块
SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from plugins_func.loadplugins import auto_import_modules
from plugins_func.register import all_function_registry, Action
from core.providers.tools.server_plugins.plugin_executor import ServerPluginExecutor
from plugins_func.functions.control_computer import control_computer
from plugins_func.functions.web_search import web_search
from plugins_func.functions.search_notes import search_notes


class MockConnection:
    def __init__(self, config):
        self.config = config
        self.pending_action = None


async def run_tests():
    print("=" * 60)
    print("【1. 加载所有插件与注册表检查】")
    print("=" * 60)
    auto_import_modules("plugins_func.functions")
    
    assert "search_notes" in all_function_registry, "search_notes 必须在注册表"
    assert "web_search" in all_function_registry, "web_search 必须在注册表"
    assert "control_computer" in all_function_registry, "control_computer 必须在注册表"
    print("✅ 注册表检查通过: search_notes, web_search, control_computer 均已成功注册")

    # 读取实际 .config.yaml
    config_path = os.path.join(SERVER_DIR, "data/.config.yaml")
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    conn = MockConnection(config)

    # 验证 ServerPluginExecutor 能正确识别并导出 tools
    executor = ServerPluginExecutor(conn)
    tools = executor.get_tools()
    print("ServerPluginExecutor 暴露的工具列表:", list(tools.keys()))
    assert "search_notes" in tools, "ServerPluginExecutor 应包含 search_notes"
    assert "web_search" in tools, "ServerPluginExecutor 应包含 web_search"
    assert "control_computer" in tools, "ServerPluginExecutor 应包含 control_computer"
    print("✅ ServerPluginExecutor 工具集检查通过")

    print("\n" + "=" * 60)
    print("【2. A7: web_search 官方 DeepSeek 搜索验收】")
    print("=" * 60)
    res_search = await web_search(conn, query="2026年最新科技新闻")
    print("返回动作类型:", res_search.action)
    print("返回内容摘要:\n", res_search.result[:300] + "..." if len(res_search.result) > 300 else res_search.result)
    assert res_search.action == Action.REQLLM
    assert "【联网搜索结果】" in res_search.result, "搜索结果必须包含结构化前缀"
    assert "标题：" in res_search.result, "搜索结果必须包含标题项"
    print("✅ A7 搜索功能与结构化结果组装成功！")

    print("\n" + "=" * 60)
    print("【3. A5: control_computer 白名单防御与非写操作】")
    print("=" * 60)
    # 3.1 拒绝非法动作
    res_deny = await control_computer(conn, action="rm_file", target="~/Desktop/test")
    print("非法动作 rm_file 响应:", res_deny.result)
    assert res_deny.action == Action.REQLLM
    assert "这个我不干" in res_deny.result
    print("✅ 白名单防御生效：非法指令被傲娇拒绝")

    # 3.2 读操作：查看系统状态
    res_status = await control_computer(conn, action="system_status")
    print("系统状态响应:", res_status.result)
    assert "【Mac系统状态】" in res_status.result
    assert "CPU负载" in res_status.result
    assert "磁盘" in res_status.result
    print("✅ 系统状态获取成功")

    # 3.3 读/控制操作：音量调节
    res_vol_up = await control_computer(conn, action="volume_up")
    print("调大音量响应:", res_vol_up.result)
    assert "音量已经调大" in res_vol_up.result
    res_vol_down = await control_computer(conn, action="volume_down")
    print("调小音量响应:", res_vol_down.result)
    assert "音量已经调小" in res_vol_down.result
    print("✅ 音量调节执行成功")

    print("\n" + "=" * 60)
    print("【4. A5: control_computer 写操作二次确认机制】")
    print("=" * 60)
    # 4.1 open_app 未确认
    conn.pending_action = None
    res_app_unconf = await control_computer(conn, action="open_app", target="微信", confirmed=False)
    print("未确认打开应用响应:", res_app_unconf.result)
    assert "【需要确认】" in res_app_unconf.result
    assert conn.pending_action is not None, "未确认的写操作必须存入 pending_action"
    assert conn.pending_action["action"] == "open_app"
    assert conn.pending_action["target"] == "微信"
    print("✅ 首次打开应用未执行，已拦截并存入 pending_action")

    # 4.2 open_app 已确认 (第二轮唤起，从 pending 继承 target)
    res_app_conf = await control_computer(conn, action="open_app", confirmed=True)
    print("确认后打开应用响应:", res_app_conf.result)
    assert "已经帮你把" in res_app_conf.result
    assert conn.pending_action is None, "执行后 pending_action 必须清空"
    print("✅ 二次确认后成功打开应用并清空 pending_action")

    # 4.3 screenshot 未确认与确认流程
    res_shot_unconf = await control_computer(conn, action="screenshot", confirmed=False)
    print("未确认截屏响应:", res_shot_unconf.result)
    assert "【需要确认】" in res_shot_unconf.result
    assert conn.pending_action["action"] == "screenshot"
    
    res_shot_conf = await control_computer(conn, action="screenshot", confirmed=True)
    print("确认后截屏响应:", res_shot_conf.result)
    assert "截屏搞定啦" in res_shot_conf.result
    # 清理测试生成的截图文件
    shot_filename = res_shot_conf.result.split("：")[-1].strip()
    desktop_file = os.path.expanduser(f"~/Desktop/{shot_filename}")
    if os.path.exists(desktop_file):
        os.remove(desktop_file)
        print(f"已清理测试截图: {desktop_file}")
    print("✅ 截屏二次确认与执行成功")

    # 4.4 lock_screen 未确认
    res_lock_unconf = await control_computer(conn, action="lock_screen", confirmed=False)
    print("未确认锁屏响应:", res_lock_unconf.result)
    assert "【需要确认】" in res_lock_unconf.result
    assert conn.pending_action["action"] == "lock_screen"
    conn.pending_action = None
    print("✅ 锁屏二次确认逻辑正常")

    # 4.5 防绕过：LLM 无 pending_action 直接传 confirmed=True
    conn.pending_action = None
    res_bypass_no_target = await control_computer(conn, action="screenshot", confirmed=True)
    print("无 pending 时直接 confirmed=True (screenshot):", res_bypass_no_target.result)
    assert "没确认过的事我不干" in res_bypass_no_target.result
    print("✅ 防绕过检查 1 通过：无 pending 时直接确认被拒绝")

    # 4.6 防绕过：超时检查（超过 120 秒）
    import time
    conn.pending_action = {
        "action": "screenshot",
        "target": None,
        "time": time.time() - 130,  # 模拟 130 秒前
    }
    res_timeout = await control_computer(conn, action="screenshot", confirmed=True)
    print("超过 120 秒确认响应:", res_timeout.result)
    assert "两分钟" in res_timeout.result
    assert conn.pending_action is None, "超时记录应被清空"
    print("✅ 超时机制生效：超过 120 秒拦截并提示重新说明")

    # 4.7 防绕过：动作不匹配检查
    conn.pending_action = {
        "action": "screenshot",
        "target": None,
        "time": time.time(),
    }
    res_mismatch = await control_computer(conn, action="lock_screen", confirmed=True)
    print("动作不匹配响应:", res_mismatch.result)
    assert "你刚才说的不是这个事" in res_mismatch.result
    conn.pending_action = None
    print("✅ 动作匹配检查生效：动作不一致被拦截")

    print("\n" + "=" * 60)
    print("【5. 回归测试: search_notes 知识库检索】")
    print("=" * 60)
    res_notes = search_notes(keywords="TTS 延迟", top_k=2)
    print("search_notes 响应动作:", res_notes.action)
    print("search_notes 结果片段:\n", res_notes.result[:200] + "...")
    assert res_notes.action == Action.REQLLM
    assert "hits" in res_notes.result
    print("✅ search_notes 检索依然完全正常，无任何受损或冲突")

    print("\n" + "=" * 60)
    print("🎉 ALL ACCEPTANCE TESTS PASSED SUCCESSFULLY! 🎉")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(run_tests())
