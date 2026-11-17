"""按批次生成导出，在发送 HTTP 成功状态前完成校验。"""
import csv
import io
import json
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import BinaryIO

LEVELS = ("province", "city", "area", "street", "village")


def export_row(path, meta):
    node = path[-1]
    def optional(key, fallback=""):
        value = node.get(key)
        return fallback if value is None else value
    result = {key: node[key] for key in ("code", "name", "level", "parentCode")}
    for i, key in enumerate(LEVELS):
        result[key] = path[i]["name"] if i < len(path) else ""
        result[key + "Code"] = path[i]["code"] if i < len(path) else ""
    historical = bool(node.get("legacy"))
    info = meta["levels"]["5" if historical else str(node["level"])]
    patched, carried = bool(node.get("patchId")), bool(node.get("carriedOver"))
    source = optional("patchSource", "人工修订") if patched else "国家统计局 2023 快照（历史补层）" if historical else info["source"]
    as_of = optional("effectiveDate", "未核验") if patched else optional("carriedAsOf", "未核验") if carried else info["asOf"]
    status = "人工修订" if patched else "沿用旧版（本次抓取失败）" if carried else "历史补层" if historical else "显示用层级容器" if node.get("virtual") else "冻结快照" if node["level"] == 5 else "官方四级数据" if info["live"] else "回退数据"
    return {**result, "address": " / ".join(p["name"] for p in path if not p.get("virtual")),
            "source": source, "asOf": as_of, "status": status, "legacy": any(p.get("legacy") for p in path),
            "virtual": bool(node.get("virtual")), "carriedOver": carried, "carriedAsOf": optional("carriedAsOf"),
            "patchId": optional("patchId"), "effectiveDate": optional("effectiveDate")}


def csv_cell(value):
    text = "true" if value is True else "false" if value is False else "" if value is None else str(value)
    return "'" + text if re.match(r"^\s*[=+@-]|^[\t\r\n]", text) else text


@dataclass
class Download:
    file: BinaryIO
    size: int
    content_type: str
    filename: str
    version: str
    count: int


def prepare_download(regions, level, code, history, format_name, batch_size=500):
    scope, count, where, params = regions.export_scope(level, code, history)
    meta = regions.repo.meta
    metadata = {"datasetVersion": regions.repo.version, "generatedAt": meta["generatedAt"], "exportedAt": datetime.now(timezone.utc).isoformat(),
                "scope": [{key: entry[key] for key in ("code", "name", "level")} for entry in scope], "showLegacy": history, "count": count}
    content_types = {"json": "application/json; charset=utf-8", "csv": "text/csv; charset=utf-8", "ndjson": "application/x-ndjson; charset=utf-8"}
    if format_name not in content_types:
        from .repository import ApiError
        raise ApiError(400, "format 只能为 json、csv 或 ndjson")
    stream = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
    def write(value):
        stream.write(value.encode("utf-8"))
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    actual = 0
    try:
        if format_name == "json":
            write(encode(metadata)[:-1] + ',"rows":[')
        elif format_name == "ndjson":
            write(encode({"type": "metadata", **metadata}) + "\n")
        else:
            write("\ufeff")
        for hit in regions.export_rows(where, params, batch_size):
            row = export_row(hit["path"], meta)
            if format_name == "json":
                write(("," if actual else "") + encode(row))
            elif format_name == "ndjson":
                write(encode({"type": "record", **row}) + "\n")
            else:
                line = io.StringIO(newline="")
                writer = csv.writer(line, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
                if not actual:
                    writer.writerow(row.keys())
                writer.writerow(csv_cell(value) for value in row.values())
                write(line.getvalue())
            actual += 1
        if actual != count:
            raise RuntimeError("导出数量与快照不一致")
        if format_name == "json":
            write("]}")
        size = stream.tell()
        stream.seek(0)
        safe_code = code if re.fullmatch(r"[0-9]{12}", code) else "unavailable"
        return Download(stream, size, content_types[format_name], f"regions-{level}-{safe_code}.{format_name}", regions.repo.version, count)
    except BaseException:
        stream.close()
        raise
