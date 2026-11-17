"""CLI 与维护后台共用的村级修订校验。"""
import re
from datetime import date
from urllib.parse import urlsplit, parse_qs


def validate(record):
    if not re.fullmatch(r"[a-f0-9]{24}", record["id"]) or not re.fullmatch(r"\d{12}", record["code"]):
        raise ValueError("修订 ID 或村级代码无效")
    date.fromisoformat(record["effectiveDate"])
    url = urlsplit(record["source"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
        raise ValueError("依据需为不含凭据的公开 HTTP/HTTPS 链接")
    if any(ord(c) < 32 for c in record["source"]):
        raise ValueError("依据链接不能含控制字符")
    if any(re.search("token|secret|password|signature|api.?key", key, re.I) for part in (url.query, url.fragment) for key in parse_qs(part, keep_blank_values=True)):
        raise ValueError("依据链接不能包含凭据或签名参数")
    if not record.get("reason", "").strip() or len(record["reason"]) > 1000:
        raise ValueError("修订原因不能为空，且不能超过 1000 字")
    if not record.get("name") and not record.get("streetCode"):
        raise ValueError("至少提供新名称或新父乡级代码")
    if record.get("streetCode") and not re.fullmatch(r"\d{9}000", record["streetCode"]):
        raise ValueError("父乡级必须为末三位为 000 的 12 位代码")
    if record.get("streetCode") and record["streetCode"][:2] != record["code"][:2]:
        raise ValueError("人工修订暂仅支持同省调整所属乡级；跨省调整需另行核实代码")
    if record.get("name") and len(record["name"]) > 200:
        raise ValueError("名称过长")
    if record.get("name") and any(ord(c) < 32 for c in record["name"]):
        raise ValueError("名称不能包含控制字符")
    if record["status"] not in ("draft", "approved", "rejected"):
        raise ValueError("审核状态无效")
    if record["status"] != "draft" and not record.get("history"):
        raise ValueError("已审核修订必须具备审核记录")

