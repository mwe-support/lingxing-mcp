#!/usr/bin/env python3
"""Download a completed finance order workbook from the configured MCP origin."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from pathlib import Path

_MAX_BYTES = 25 * 1024 * 1024
_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_id")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"[a-f0-9]{32}", args.job_id):
            raise ValueError("无效的作业号")
        config = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
        with config.open("rb") as stream:
            server = tomllib.load(stream)["mcp_servers"]["lingxing_mcp"]
        url = urllib.parse.urlsplit(server["url"])
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.path != "/mcp" or url.query or url.fragment:
            raise ValueError("领星 MCP 必须配置为 HTTPS 的 /mcp 地址")
        token = os.getenv(server.get("bearer_token_env_var", "LINGXING_MCP_BEARER_TOKEN"), "").strip()
        if not token:
            raise ValueError("未找到已配置的领星 MCP Bearer 环境变量")
        output = args.output.expanduser().absolute()
        if output.exists():
            raise ValueError("输出文件已存在")
        output.parent.mkdir(parents=True, exist_ok=True)
        target = urllib.parse.urlunsplit(("https", url.netloc, "/mcp", "", ""))
        request = urllib.request.Request(target, headers={"Authorization": "Bearer " + token, "X-Mcp-Export-Job": args.job_id})
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            length = int(response.headers.get("Content-Length", "0"))
            if response.headers.get_content_type() != _TYPE or not 0 < length <= _MAX_BYTES:
                raise ValueError("返回文件类型或大小不符")
            temp = tempfile.NamedTemporaryFile(dir=output.parent, prefix=".lingxing-", suffix=".partial", delete=False)
            path = Path(temp.name)
            try:
                with temp:
                    copied = 0
                    while copied < length:
                        chunk = response.read(min(256 * 1024, length - copied))
                        if not chunk:
                            raise ValueError("下载中断，未生成不完整文件")
                        temp.write(chunk)
                        copied += len(chunk)
                os.link(path, output)
            finally:
                path.unlink(missing_ok=True)
        print(json.dumps({"ok": True, "output": str(output), "bytes": length}, ensure_ascii=False))
        return 0
    except urllib.error.HTTPError as exc:
        print(f"领星 MCP 下载失败（HTTP {exc.code}）。", file=sys.stderr)
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        print("下载失败，请检查作业状态、MCP 配置和本地输出路径。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
