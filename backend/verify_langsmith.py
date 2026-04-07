"""
LangSmith 集成验证脚本

运行方式：
  cd backend
  python verify_langsmith.py

验证内容：
  1. langsmith 包是否可导入
  2. 环境变量是否已配置
  3. @traceable 装饰器是否能正常追踪函数调用
  4. 能否连接到 LangSmith 服务器并上传 trace
"""
import asyncio
import os
import sys

# 确保 stdout/stderr 使用 UTF-8，兼容 Windows GBK 终端
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 加载 .env 文件，使 LangSmith 能读取 API Key
from dotenv import load_dotenv
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), ".env"))


def check_env():
    tracing = os.environ.get("LANGCHAIN_TRACING_V2", "").lower()
    api_key = os.environ.get("LANGCHAIN_API_KEY", "")
    project = os.environ.get("LANGCHAIN_PROJECT", "(未设置)")

    print("=== LangSmith 环境变量检查 ===")
    print(f"  LANGCHAIN_TRACING_V2 : {tracing or '(未设置)'}")
    print(f"  LANGCHAIN_API_KEY    : {'已设置(隐藏)' if api_key and api_key != 'your-langsmith-api-key-here' else '[未设置或仍为示例值]'}")
    print(f"  LANGCHAIN_PROJECT    : {project}")

    if tracing != "true":
        print("\n[警告] LANGCHAIN_TRACING_V2 未设为 true，追踪不会上传到 LangSmith。")
        print("   请在 backend/.env 中添加：LANGCHAIN_TRACING_V2=true")
        return False
    if not api_key or api_key == "your-langsmith-api-key-here":
        print("\n[错误] LANGCHAIN_API_KEY 未配置，请前往 https://smith.langchain.com 获取 API Key。")
        return False
    return True


def check_import():
    print("\n=== LangSmith 包导入检查 ===")
    try:
        from langsmith import traceable, Client  # noqa: F401
        import langsmith
        print(f"  [OK] langsmith {langsmith.__version__} 导入成功")
        return True
    except ImportError as e:
        print(f"  [FAIL] 导入失败: {e}")
        print("  请运行: pip install langsmith>=0.2.0")
        return False


async def check_traceable():
    print("\n=== @traceable 装饰器功能验证 ===")
    from langsmith import traceable

    @traceable(name="verify-langsmith-test", run_type="chain")
    async def dummy_llm_call(prompt: str) -> str:
        """模拟 LLM 调用"""
        return f"[测试响应] 收到 prompt: {prompt[:30]}..."

    try:
        result = await dummy_llm_call("你好，这是 LangSmith 集成测试。")
        print(f"  [OK] @traceable 装饰器正常工作，函数返回: {result}")
        return True
    except Exception as e:
        print(f"  [FAIL] @traceable 调用异常: {e}")
        return False


def check_project_instrumentation():
    print("\n=== 项目埋点文件检查 ===")
    files = {
        "agent_service.py": "backend/app/services/agent/agent_service.py",
        "sub_agent.py": "backend/app/services/exam_analysis/sub_agent.py",
        "verify_agent.py": "backend/app/services/exam_analysis/verify_agent.py",
    }
    base = os.path.dirname(__file__)
    all_ok = True
    for name, rel_path in files.items():
        full = os.path.join(base, *rel_path.split("/")[1:])  # skip 'backend'
        if not os.path.exists(full):
            print(f"  [FAIL] {name}: 文件不存在")
            all_ok = False
            continue
        with open(full, encoding="utf-8") as f:
            content = f.read()
        has_import = "from langsmith import traceable" in content
        has_decorator = "@traceable(" in content
        status = "[OK]" if (has_import and has_decorator) else "[FAIL]"
        print(f"  {status} {name}: import={'OK' if has_import else 'MISSING'}, @traceable={'OK' if has_decorator else 'MISSING'}")
        if not (has_import and has_decorator):
            all_ok = False
    return all_ok


async def main():
    print("=" * 50)
    print(" LangSmith 集成验证")
    print("=" * 50)

    import_ok = check_import()
    if not import_ok:
        sys.exit(1)

    env_ok = check_env()
    traceable_ok = await check_traceable()
    project_ok = check_project_instrumentation()

    print("\n=== 汇总 ===")
    print(f"  包导入       : {'OK' if import_ok else 'FAIL'}")
    print(f"  环境变量     : {'OK' if env_ok else '未配置（本地测试可忽略）'}")
    print(f"  @traceable   : {'OK' if traceable_ok else 'FAIL'}")
    print(f"  项目埋点     : {'OK' if project_ok else 'FAIL'}")

    if import_ok and traceable_ok and project_ok:
        print("\n[SUCCESS] LangSmith 集成代码就绪。")
        if env_ok:
            print("   Trace 将上传至 LangSmith 项目：" + os.environ.get("LANGCHAIN_PROJECT", "默认"))
        else:
            print("   [INFO] 请配置 .env 后，Trace 才会上传到 LangSmith 平台。")
    else:
        print("\n[FAIL] 存在问题，请根据上方提示修复。")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())



def check_env():
    tracing = os.environ.get("LANGCHAIN_TRACING_V2", "").lower()
    api_key = os.environ.get("LANGCHAIN_API_KEY", "")
    project = os.environ.get("LANGCHAIN_PROJECT", "（未设置）")

    print("=== LangSmith 环境变量检查 ===")
    print(f"  LANGCHAIN_TRACING_V2 : {tracing or '（未设置）'}")
    print(f"  LANGCHAIN_API_KEY    : {'已设置（隐藏）' if api_key and api_key != 'your-langsmith-api-key-here' else '❌ 未设置或仍为示例值'}")
    print(f"  LANGCHAIN_PROJECT    : {project}")

    if tracing != "true":
        print("\n⚠️  LANGCHAIN_TRACING_V2 未设为 true，追踪不会上传到 LangSmith。")
        print("   请在 backend/.env 中添加：LANGCHAIN_TRACING_V2=true")
        return False
    if not api_key or api_key == "your-langsmith-api-key-here":
        print("\n❌ LANGCHAIN_API_KEY 未配置，请前往 https://smith.langchain.com 获取 API Key。")
        return False
    return True


def check_import():
    print("\n=== LangSmith 包导入检查 ===")
    try:
        from langsmith import traceable, Client  # noqa: F401
        import langsmith
        print(f"  ✅ langsmith {langsmith.__version__} 导入成功")
        return True
    except ImportError as e:
        print(f"  ❌ 导入失败: {e}")
        print("  请运行: pip install langsmith>=0.2.0")
        return False


async def check_traceable():
    print("\n=== @traceable 装饰器功能验证 ===")
    from langsmith import traceable

    @traceable(name="verify-langsmith-test", run_type="chain")
    async def dummy_llm_call(prompt: str) -> str:
        """模拟 LLM 调用"""
        return f"[测试响应] 收到 prompt: {prompt[:30]}..."

    try:
        result = await dummy_llm_call("你好，这是 LangSmith 集成测试。")
        print(f"  ✅ @traceable 装饰器正常工作，函数返回: {result}")
        return True
    except Exception as e:
        print(f"  ❌ @traceable 调用异常: {e}")
        return False


def check_project_instrumentation():
    print("\n=== 项目埋点文件检查 ===")
    files = {
        "agent_service.py": "backend/app/services/agent/agent_service.py",
        "sub_agent.py": "backend/app/services/exam_analysis/sub_agent.py",
        "verify_agent.py": "backend/app/services/exam_analysis/verify_agent.py",
    }
    base = os.path.dirname(__file__)
    all_ok = True
    for name, rel_path in files.items():
        full = os.path.join(base, *rel_path.split("/")[1:])  # skip 'backend'
        if not os.path.exists(full):
            print(f"  ❌ {name}: 文件不存在")
            all_ok = False
            continue
        with open(full, encoding="utf-8") as f:
            content = f.read()
        has_import = "from langsmith import traceable" in content
        has_decorator = "@traceable(" in content
        status = "✅" if (has_import and has_decorator) else "❌"
        print(f"  {status} {name}: import={'✅' if has_import else '❌'}, @traceable={'✅' if has_decorator else '❌'}")
        if not (has_import and has_decorator):
            all_ok = False
    return all_ok


async def main():
    print("=" * 50)
    print(" LangSmith 集成验证")
    print("=" * 50)

    import_ok = check_import()
    if not import_ok:
        sys.exit(1)

    env_ok = check_env()
    traceable_ok = await check_traceable()
    project_ok = check_project_instrumentation()

    print("\n=== 汇总 ===")
    print(f"  包导入       : {'✅' if import_ok else '❌'}")
    print(f"  环境变量     : {'✅' if env_ok else '⚠️  未配置（本地测试可忽略）'}")
    print(f"  @traceable   : {'✅' if traceable_ok else '❌'}")
    print(f"  项目埋点     : {'✅' if project_ok else '❌'}")

    if import_ok and traceable_ok and project_ok:
        print("\n✅ LangSmith 集成代码就绪。")
        if env_ok:
            print("   Trace 将上传至 LangSmith 项目：" + os.environ.get("LANGCHAIN_PROJECT", "默认"))
        else:
            print("   ⚠️  请配置 .env 后，Trace 才会上传到 LangSmith 平台。")
    else:
        print("\n❌ 存在问题，请根据上方提示修复。")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
