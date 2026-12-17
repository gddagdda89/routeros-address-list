"""
HTTP 请求与文件原子写入安全工具模块
HTTP Request & Atomic File Operations Utility Module
"""

from hashlib import sha256
from ipaddress import ip_network
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from src.common.logging import setup_logger

logger = setup_logger("common_http")

class DataValidationError(Exception):
    """当上游数据源抓取条目不符合安全阈值时抛出的熔断异常"""
    pass

def create_session(
    retries: int = 3,
    backoff_factor: float = 0.5,
    status_forcelist: tuple = (500, 502, 503, 504)
) -> requests.Session:
    """
    创建具备自动重试与指数退避机制的 requests.Session。
    Create a requests.Session with automatic retry and exponential backoff.
    """
    session = requests.Session()
    retry_strategy = Retry(
        total=retries,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
        raise_on_status=False
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def verify_full_response(response: requests.Response) -> None:
    """A partial HTTP response must never be treated as a complete snapshot."""
    response.raise_for_status()
    if response.status_code != 200 or "Content-Range" in response.headers:
        raise DataValidationError(f"Expected a complete HTTP 200 response (got {response.status_code})")


def verify_body_size(response: requests.Response, size: int) -> None:
    """For an identity transfer, reject a body that doesn't match its declared size."""
    declared = response.headers.get("Content-Length")
    encoding = response.headers.get("Content-Encoding", "identity").lower()
    if declared is not None and encoding == "identity":
        if not declared.isascii() or not declared.isdecimal() or int(declared) != size:
            raise DataValidationError("Incomplete upstream response body")


def record_source(url: str, digest: str, size: int, response: requests.Response) -> None:
    """Log verifiable provenance in CI without including signed redirect URLs."""
    manifest = os.environ.get("ROUTEROS_SOURCE_MANIFEST")
    if not manifest:
        return
    original = urlsplit(url)
    source = (original.hostname or "") + original.path
    source = re.sub(r"[^a-zA-Z0-9._/-]", "_", source)
    record = {"source": source, "sha256": digest, "size": size}
    for candidate in [response.url, *(hop.headers.get("Location", "") for hop in response.history)]:
        url = urlsplit(candidate)
        if url.hostname == "github.com":
            match = re.fullmatch(r"/[^/]+/[^/]+/releases/download/([a-zA-Z0-9._-]+)/[^/]+", url.path)
            if match:
                record["version"] = match[1]
                break
    with Path(manifest).open("a", encoding="utf-8") as file:
        file.write(json.dumps(record) + "\n")


def fetch_cidrs(session: requests.Session, url: str, version: int) -> list[str]:
    """Fetch and validate a nonempty IPv4 or IPv6 prefix snapshot."""
    try:
        with session.get(url, timeout=15) as response:
            verify_full_response(response)
            raw = response.content
            verify_body_size(response, len(raw))
            lines = [line.strip() for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
            if not lines:
                raise DataValidationError(f"Empty IPv{version} list: {url}")
            for number, value in enumerate(lines, 1):
                try:
                    network = ip_network(value, strict=True)
                    if network.version != version or "/" not in value or "%" in value:
                        raise ValueError("wrong address family or missing prefix length")
                except ValueError as error:
                    raise DataValidationError(
                        f"Malformed IPv{version} prefix at row {number}: {url}"
                    ) from error
            record_source(url, sha256(raw).hexdigest(), len(raw), response)
            return lines
    except (requests.RequestException, UnicodeError) as error:
        raise DataValidationError(f"Could not download or decode IPv{version} list: {url}") from error


def safe_write_file(target_path: str, content: str, encoding: str = "UTF-8") -> None:
    """
    原子写入文件：先写入同目录下的临时文件 (.tmp)，成功后再原子替换目标文件。
    避免程序中断或网络异常导致目标文件被置空或损坏。
    
    Atomic file write: writes to temporary file (.tmp) first, then atomically replaces target.
    """
    target_dir = os.path.dirname(target_path)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    
    tmp_path = f"{target_path}.tmp"
    try:
        with open(tmp_path, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise IOError(f"原子写入文件 {target_path} 失败: {e}") from e
