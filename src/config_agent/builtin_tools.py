"""内置只读工具：文件读取/通配/搜索 + Web 抓取。

设计为普通 Python 函数，供 YAML 的 python 执行器通过 dotted path 绑定，
因此它们自动获得 capability 契约校验、工具注册、SSE 工具事件——
和 query_order 等业务能力走完全相同的链路。

安全边界（有意为"窄"）：
- 文件系统：只读，且路径必须落在允许的根目录内（resolve 后判断，挡 ../ 与符号链接越界）。
- Web：仅 http/https、域名白名单、禁内网地址（SSRF）、限响应体大小、超时。
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

# 允许只读访问的项目根；相对路径都相对它。可用环境变量覆盖（相对路径相对项目根）。
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_MAX_FILE_BYTES = 100_000  # 单文件读取上限，防止把大文件塞进模型上下文
_MAX_MATCHES = 200
_WEB_MAX_BYTES = 100_000
_WEB_TIMEOUT = 10.0

# 默认只放行公网 + 回环测试域名；白名单由 web_fetch 的参数 allowed_domains 收窄。
_PRIVATE_NETS = [
    ipaddress.ip_network(n) for n in (
        "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10", "0.0.0.0/8",
    )
]


def _allowed_root() -> Path:
    raw = os.environ.get("CONFIG_AGENT_TOOLS_ROOT")
    if not raw:
        return _PROJECT_ROOT
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = _PROJECT_ROOT / candidate
    return candidate.resolve()


def _resolve_safe(path: str) -> tuple[Path, str | None]:
    """把路径解析到允许根内；越界返回 (path, 错误信息)。"""
    root = _allowed_root()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root)  # 越界或符号链接跳出会抛 ValueError
    except ValueError:
        return candidate, f"路径越界：{path!r} 不在允许根目录 {str(root)!r} 内"
    return resolved, None


def read_file(path: str) -> dict[str, Any]:
    """读取允许根目录内的一个文本文件（只读，超限截断）。"""
    safe, err = _resolve_safe(path)
    if err:
        return {"ok": False, "error": err}
    if not safe.is_file():
        return {"ok": False, "error": f"不是文件：{path}"}
    try:
        raw = safe.read_bytes()
    except OSError as exc:
        return {"ok": False, "error": f"读取失败：{exc}"}
    truncated = len(raw) > _MAX_FILE_BYTES
    text = raw[:_MAX_FILE_BYTES].decode("utf-8", errors="replace")
    return {
        "ok": True,
        "path": path,
        "content": text,
        "truncated": truncated,
        "bytes": len(raw),
    }


def glob_files(pattern: str, path: str = ".") -> dict[str, Any]:
    """在允许根目录内按 glob 模式列文件（只读，返回相对路径）。"""
    safe, err = _resolve_safe(path)
    if err:
        return {"ok": False, "error": err}
    if not safe.is_dir():
        return {"ok": False, "error": f"不是目录：{path}"}
    root = _allowed_root()
    matches: list[str] = []
    for candidate in safe.rglob(pattern):
        try:
            rel = candidate.resolve(strict=False).relative_to(root)
        except ValueError:
            continue  # 跳过越界的符号链接
        matches.append(str(rel))
        if len(matches) >= _MAX_MATCHES:
            break
    return {"ok": True, "pattern": pattern, "root": path, "matches": matches, "count": len(matches)}


def grep_files(
    pattern: str,
    path: str = ".",
    glob: str = "*",
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """在允许根目录内按正则搜索文本行（只读，返回命中行，带截断上限）。"""
    safe, err = _resolve_safe(path)
    if err:
        return {"ok": False, "error": err}
    if not safe.is_dir():
        return {"ok": False, "error": f"不是目录：{path}"}
    try:
        regex = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    except re.error as exc:
        return {"ok": False, "error": f"正则无效：{exc}"}
    root = _allowed_root()
    hits: list[dict[str, Any]] = []
    truncated = False
    for candidate in safe.rglob(glob):
        if not candidate.is_file():
            continue
        try:
            rel = str(candidate.resolve(strict=False).relative_to(root))
        except ValueError:
            continue
        if not fnmatch.fnmatch(rel, glob) and not fnmatch.fnmatch(candidate.name, glob):
            continue
        try:
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(content.splitlines(), start=1):
            if regex.search(line):
                hits.append({"path": rel, "line": lineno, "text": line[:300]})
                if len(hits) >= _MAX_MATCHES:
                    truncated = True
                    break
        if truncated:
            break
    return {"ok": True, "pattern": pattern, "hits": hits, "count": len(hits), "truncated": truncated}


def _is_public_host(host: str) -> tuple[bool, str | None]:
    """拒绝明显的内网/环网地址，缓解 SSRF；返回 (是否放行, 错误)。"""
    host = host.strip().lower().rstrip(".")
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return False, "拒绝访问本地/环回地址"
    try:
        ip = ipaddress.ip_address(host)
        if any(ip in net for net in _PRIVATE_NETS):
            return False, f"拒绝访问私有/保留地址 {host}"
        return True, None
    except ValueError:
        return True, None  # 域名：由白名单和 DNS 后的 httpx 负责


def web_fetch(url: str, allowed_domains: str = "") -> dict[str, Any]:
    """抓取公开网页正文（仅 http/https，域名白名单，禁内网，限大小）。"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return {"ok": False, "error": f"URL 无效：{url}"}
    if parsed.scheme not in {"http", "https"}:
        return {"ok": False, "error": f"仅支持 http/https，收到 {parsed.scheme!r}"}
    host = parsed.hostname or ""
    if not host:
        return {"ok": False, "error": "URL 缺少主机名"}

    public, err = _is_public_host(host)
    if not public:
        return {"ok": False, "error": err}

    # 白名单：逗号分隔域名，支持 *.example.com 后缀匹配；为空表示不额外限制（仍禁内网）。
    whitelist = [d.strip().lower().lstrip(".") for d in allowed_domains.split(",") if d.strip()]
    if whitelist:
        allowed = any(
            (host == d or host.endswith("." + d)) if not d.startswith("*.") else host.endswith(d[2:])
            for d in whitelist
        )
        if not allowed:
            return {"ok": False, "error": f"域名 {host!r} 不在白名单：{', '.join(whitelist)}"}

    try:
        with httpx.Client(timeout=_WEB_TIMEOUT, follow_redirects=False) as client:
            resp = client.get(url, headers={"User-Agent": "config-agent-bot/1.0"})
            # 手动跟随有限重定向，且每一跳都重新校验，防止白名单域名跳转到内网。
            hops = 0
            while resp.is_redirect and hops < 3:
                nxt = resp.headers.get("location", "")
                target = httpx.URL(url).join(nxt)
                parsed = urlparse(str(target))
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    return {"ok": False, "error": f"重定向目标无效：{nxt}"}
                nh, nerr = _is_public_host(parsed.hostname)
                if not nh:
                    return {"ok": False, "error": f"重定向被拒绝：{nerr}"}
                if whitelist:
                    h = parsed.hostname.lower()
                    if not any(h == d or h.endswith("." + d) for d in whitelist if not d.startswith("*.")):
                        return {"ok": False, "error": f"重定向域名 {h!r} 不在白名单"}
                url = str(target)
                resp = client.get(url, headers={"User-Agent": "config-agent-bot/1.0"})
                hops += 1
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"抓取失败：{exc}"}

    raw = resp.content[:_WEB_MAX_BYTES]
    truncated = len(resp.content) > _WEB_MAX_BYTES
    return {
        "ok": True,
        "url": url,
        "status_code": resp.status_code,
        "content_type": resp.headers.get("content-type", ""),
        "content": raw.decode("utf-8", errors="replace"),
        "truncated": truncated,
        "bytes": len(resp.content),
    }
