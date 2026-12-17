#!/usr/bin/env python3
"""Thin local client for the BLD internal inquiry API."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

BASE = "http://127.0.0.1:5055"

# 优先使用 Claw 项目下的 key，兼容旧位置
KEY_CANDIDATES = [
    Path("/Users/linzhenyue/WorkBuddy/Claw/.workbuddy/.inquiry_api_key"),
    Path("/Users/linzhenyue/Documents/Playground/.inquiry_api_key"),
]


def _find_key_file() -> Path:
    """查找可用的 API key 文件。"""
    for candidate in KEY_CANDIDATES:
        if candidate.exists():
            return candidate
    return KEY_CANDIDATES[0]  # 返回第一个，用于报错提示


def fail(error: str, message: str, code: int = 1) -> int:
    print(json.dumps({"ok": False, "error": error, "message": message}, ensure_ascii=False))
    return code


def read_api_key() -> str:
    if token := os.environ.get("BLD_API_KEY", "").strip():
        return token
    key_file = _find_key_file()
    try:
        token = key_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(fail("key_unavailable", str(exc)))
    if not token or token == "PASTE_INQUIRY_API_KEY_HERE":
        raise SystemExit(fail("key_missing", f"Please put the inquiry API key into {key_file}"))
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def encode_payload(payload: dict) -> bytes:
    values = dict(payload)
    rate = values.pop("exchange_rate", None)
    if rate is None:
        return json.dumps(values, ensure_ascii=False).encode()
    try:
        exact = Decimal(str(rate))
    except InvalidOperation as exc:
        raise ValueError("汇率格式无效") from exc
    if not exact.is_finite() or exact <= 0:
        raise ValueError("汇率必须是大于零的有限数字")
    # Decimal produces a JSON number without a binary floating-point conversion.
    fields = json.dumps(values, ensure_ascii=False)[1:-1]
    separator = ", " if fields else ""
    return f'{{{fields}{separator}"exchange_rate":{exact}}}'.encode()


def call(path: str, token: str, payload=None, key=""):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        BASE + path, data=encode_payload(payload) if payload is not None else None, headers=headers
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=120) as response:
        return json.load(response)


def download(artifact: dict, token: str, directory: str) -> str:
    path = artifact["download_url"]
    if path != "/api/v1/artifacts/" + artifact["id"]:
        raise ValueError("下载地址不属于当前接口")
    folder = Path(directory).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / Path(artifact["filename"]).name
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token}"})
    digest = hashlib.sha256()
    with NamedTemporaryFile(dir=folder, prefix=".bld-", delete_on_close=False) as stream:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=120) as response:
            while chunk := response.read(1024 * 1024):
                stream.write(chunk)
                digest.update(chunk)
        if stream.tell() != artifact["size_bytes"] or digest.hexdigest() != artifact["sha256"]:
            raise ValueError("结果文件校验失败")
        stream.close()
        os.link(stream.name, destination)
    return str(destination)


def build_common_payload(args: argparse.Namespace) -> dict:
    payload: dict[str, object] = {
        "price_mode": args.price_mode,
        "rows_limit": args.rows_limit,
        "unmatched_limit": args.unmatched_limit,
    }
    if args.exchange_rate is not None:
        payload["exchange_rate"] = args.exchange_rate
    if getattr(args, "source_name", None):
        payload["source_name"] = args.source_name
    if getattr(args, "match_column", None) not in (None, ""):
        payload["match_column"] = args.match_column
    return payload


def add_text_or_numbers(payload: dict, args: argparse.Namespace) -> None:
    if args.text:
        payload["text"] = args.text
    elif args.number:
        payload["numbers"] = args.number
    else:
        raise SystemExit(fail("missing_input", "Pass --text or at least one --number"))


def run(args: argparse.Namespace) -> int:
    payload = build_common_payload(args)
    export = args.command.startswith("export")
    file = args.command.endswith("file")
    key = args.idempotency_key or uuid4().hex
    token = read_api_key()
    if not token.isascii() or not token.isprintable() or " " in token:
        return fail("invalid_key", "请核对密钥配置。")
    if args.download_dir and (args.legacy or not export):
        return fail("invalid_download", "下载目录仅适用于 v1 导出。")
    try:
        if file:
            if args.legacy:
                payload["file_path"] = args.file_path
            else:
                source = Path(args.file_path).expanduser()
                if source.suffix.lower() not in {".xls", ".xlsx"} or source.stat().st_size > 12 * 1024 * 1024:
                    return fail("invalid_file", "仅支持 12 MiB 以内的 .xls 或 .xlsx。")
                payload.update(filename=source.name, content_base64=base64.b64encode(source.read_bytes()).decode())
        else:
            add_text_or_numbers(payload, args)
        if args.legacy:
            if export:
                payload["export"] = True
            endpoint = ("file" if file else "numbers") if export else "analyze"
            result = call("/api/internal/inquiry/" + endpoint, token, payload)
            ok = result.get("ok") is True
        else:
            endpoint = "workbook" if file else "export" if export else "analyze"
            if file:
                payload["export"] = export
            path = "/api/v1/inquiries/" + endpoint
            index = call("/api/v1", token)
            if "inquiries" not in index["data"]["capabilities"]:
                return fail("unsupported", "服务未开放询价。")
            paths = call("/api/v1/openapi.json", token)["paths"]
            if "post" not in paths.get(path, {}):
                return fail("unsupported", "当前服务未提供该 v1 询价接口。")
            result = call(path, token, payload, key)
            ok = "data" in result and "error" not in result
            if ok and args.download_dir:
                result["local_file"] = download(result["data"]["artifact"], token, args.download_dir)
    except urllib.error.HTTPError as exc:
        try:
            error = json.load(exc).get("error")
        except (ValueError, AttributeError, OSError):
            error = None
        result = {"ok": False, "status": exc.code, "error": error or "HTTP request failed"}
        ok = False
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        result = {"ok": False, "error": "client_error", "message": str(exc)}
        ok = False
    if not args.legacy:
        result["idempotency_key"] = key
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Call the local BLD internal inquiry API for OpenClaw robots")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common_flags(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument("--legacy", action="store_true", help="仅供既有内部接口消费者显式选择")
        cmd.add_argument("--idempotency-key", help="同一 v1 请求重试时复用")
        cmd.add_argument("--download-dir", help="导出时下载到指定目录，校验文件且不覆盖同名文件")
        cmd.add_argument(
            "--price-mode",
            default="tax",
            choices=["none", "tax", "net", "usd"],
            help="价格模式：none 不导出价格 / tax 含税价 / net 不含税价 / usd 美金价",
        )
        cmd.add_argument("--exchange-rate", type=str, help="汇率（仅 usd 模式需要）")
        cmd.add_argument("--rows-limit", type=int, default=200, help="最多返回行数（默认 200）")
        cmd.add_argument("--unmatched-limit", type=int, default=100, help="未匹配条目显示上限（默认 100）")

    analyze_text = sub.add_parser("analyze-text", help="分析号码列表（纯分析，不生成文件）")
    analyze_text.add_argument("--text", help="原始文本（含询价号，自动拆分）")
    analyze_text.add_argument("--number", action="append", help="单个询价号，可重复传递")
    add_common_flags(analyze_text)
    analyze_text.set_defaults(func=run)

    export_text = sub.add_parser("export-text", help="从号码列表生成 Excel 工作簿")
    export_text.add_argument("--text", help="原始文本（含询价号，自动拆分）")
    export_text.add_argument("--number", action="append", help="单个询价号，可重复传递")
    export_text.add_argument(
        "--source-name",
        required=True,
        help="源名称，用于输出文件名（例如：上海客户询价 → re260711_上海客户询价.xlsx）",
    )
    add_common_flags(export_text)
    export_text.set_defaults(func=run)

    analyze_file = sub.add_parser("analyze-file", help="分析客户工作簿（纯分析，不生成文件）")
    analyze_file.add_argument("--file-path", required=True, help="源文件绝对路径（.xls/.xlsx）")
    analyze_file.add_argument("--match-column", help="匹配列：0-based 列索引或 Excel 列字母（如 A），不传时自动识别")
    add_common_flags(analyze_file)
    analyze_file.set_defaults(func=run)

    export_file = sub.add_parser("export-file", help="从客户文件生成增强版 Excel 工作簿")
    export_file.add_argument("--file-path", required=True, help="源文件绝对路径（.xls/.xlsx）")
    export_file.add_argument("--match-column", help="匹配列：0-based 列索引或 Excel 列字母（如 A），不传时自动识别")
    export_file.add_argument("--source-name", help="自定义输出文件名标签。不传则沿用源文件名")
    add_common_flags(export_file)
    export_file.set_defaults(func=run)

    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
