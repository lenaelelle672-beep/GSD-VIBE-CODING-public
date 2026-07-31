import argparse
import os
import requests
import json
import sys


def _load_local_console_env() -> None:
    env_path = os.path.join(os.path.dirname(__file__), ".env.local")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("GSD_CONSOLE_"):
                os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def _console_headers() -> dict:
    token = os.environ.get("GSD_CONSOLE_TOKEN", "")
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}

def main():
    _load_local_console_env()
    parser = argparse.ArgumentParser(description="GSD V3 Headless Automation Trigger (终端无头起爆器)")
    parser.add_argument("--prompt", required=True, help="Task prompt / requirement specification.")
    parser.add_argument("--project", default="demo-project", help="Registered project name (e.g. demo-project).")
    parser.add_argument("--reuse", default=None, help="Task ID to reuse or sandbox path (e.g. US-002)")

    args = parser.parse_args()

    target_url = "http://127.0.0.1:8999/api/run"
    payload = {
        "prompt": args.prompt,
        "project_name": args.project,
    }
    if args.reuse:
        payload["sandbox_reuse"] = args.reuse

    print(f"🚀 发送爆破指令至 {target_url} ...")
    print(f"📦 Project: {args.project}")
    try:
        response = requests.post(target_url, json=payload, headers=_console_headers(), timeout=5.0)
        response.raise_for_status()
        res_data = response.json()
        print("\n✅ 引擎已成功接管该任务并发射升空！")
        print(f"🗂️ 控制台反馈的任务分片 (Pods): {json.dumps(res_data.get('pods', []), indent=2)}")
    except requests.exceptions.Timeout:
        print("❌ 请求控制台超时，请检查您的 8999 端口是否被阻塞。")
        sys.exit(1)
    except requests.exceptions.ConnectionError:
        print("❌ 无法连接到 127.0.0.1:8999。控制台是不是没起？")
        sys.exit(1)
    except Exception as e:
        print(f"❌ 发送失败。内部断联: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
