"""CLI for the always-on personal agent.

    uv run python main.py serve
    uv run python main.py post --user alice --text "帮我记一下..."
    uv run python main.py reply --session ses_xxx --text "好的"
    uv run python main.py status
    uv run python main.py memory --user alice
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from config import Settings, load_dotenv
from runtime import AgentRuntime


def _settings_from_args(args: argparse.Namespace) -> Settings:
    return Settings.from_env().with_overrides(
        data_dir=args.data_dir,
        host=args.host,
        port=args.port,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
    )


def _client_base(settings: Settings) -> str:
    host = settings.host
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{settings.port}"


def _http_post(settings: Settings, path: str, body: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _client_base(settings) + path,
        data=raw,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"请求失败 ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"无法连接 {_client_base(settings)}；请先在另一个终端运行 "
            "`uv run python main.py serve`。\n"
            f"原因: {exc.reason}"
        ) from exc


def cmd_serve(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    runtime = AgentRuntime(settings)
    try:
        runtime.start()
    except (RuntimeError, OSError) as exc:
        runtime.stop()
        raise SystemExit(f"启动失败: {exc}") from exc
    assert runtime.server is not None
    print("Personal agent 已启动。")
    print(f"  Inbox : {_client_base(settings)}  (POST /events, POST /reply)")
    print(f"  DB    : {settings.db_path}")
    print(f"  Memory: {settings.memory_dir}")
    print(f"  Outbox: {settings.outbox_log_path}")
    print("  Ctrl+C 停止。")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n正在停止...")
    finally:
        runtime.stop()
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    payload: dict[str, Any] = {}
    if args.payload:
        try:
            decoded = json.loads(args.payload)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"--payload 不是合法 JSON: {exc}") from exc
        if not isinstance(decoded, dict):
            raise SystemExit("--payload 必须是 JSON 对象")
        payload.update(decoded)
    payload.setdefault("text", args.text)

    body = {
        "user_id": args.user,
        "type": args.type,
        "payload": payload,
    }
    if args.session:
        body["session_id"] = args.session
    if args.dedupe_key:
        body["dedupe_key"] = args.dedupe_key

    response = _http_post(settings, "/events", body)
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    if args.approve and args.deny:
        raise SystemExit("--approve 和 --deny 只能选一个")
    settings = _settings_from_args(args)
    body: dict[str, Any] = {"session_id": args.session, "text": args.text}
    if args.approve:
        body["approved"] = True
    if args.deny:
        body["approved"] = False
    if args.deferred:
        body["deferred_id"] = args.deferred
    if args.user:
        body["user_id"] = args.user

    response = _http_post(settings, "/reply", body)
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    runtime = AgentRuntime(settings)
    print(json.dumps(runtime.status(), ensure_ascii=False, indent=2))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    settings = _settings_from_args(args)
    runtime = AgentRuntime(settings)
    print(runtime.memory.load_baseline(args.user))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Always-on personal agent")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--provider",
        choices=["deepseek", "anthropic"],
        default=None,
        help="LLM provider (default: deepseek)",
    )
    parser.add_argument("--model", default=None)
    parser.add_argument(
        "--effort",
        choices=["low", "medium", "high", "xhigh", "max"],
        default=None,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("serve", help="启动 worker / scheduler / dispatcher / HTTP inbox")

    post = sub.add_parser("post", help="向 inbox 发送一个事件")
    post.add_argument("--user", required=True)
    post.add_argument("--text", required=True)
    post.add_argument("--type", default="user_message")
    post.add_argument("--session", default=None)
    post.add_argument("--dedupe-key", default=None)
    post.add_argument("--payload", default=None, help="附加 JSON 对象")

    reply = sub.add_parser("reply", help="回复某个 session 或审批请求")
    reply.add_argument("--session", required=True)
    reply.add_argument("--text", default="")
    reply.add_argument("--approve", action="store_true")
    reply.add_argument("--deny", action="store_true")
    reply.add_argument("--deferred", default=None)
    reply.add_argument("--user", default=None)

    sub.add_parser("status", help="查看各组件计数和最近发件")

    memory = sub.add_parser("memory", help="打印某个用户的记忆基线")
    memory.add_argument("--user", required=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv(Path(".env"))
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "serve": cmd_serve,
        "post": cmd_post,
        "reply": cmd_reply,
        "status": cmd_status,
        "memory": cmd_memory,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
