"""标准区划查询契约，复用现有版本和数据范围规则。"""
import re
import uuid

from .repository import ApiError, node, require_code

ROUTES = {
    "/api/regions": {"version", "history", "parentLevel", "parentCode", "page", "pageSize"},
    "/api/regions/path": {"version", "history", "level", "code"},
    "/api/regions/search": {"version", "history", "q", "province", "level", "page", "pageSize"},
    "/api/regions/export": {"version", "history", "level", "code", "format"},
}


def integer(value, label, minimum, maximum):
    if not re.fullmatch(r"[0-9]{1,10}", value):
        raise ApiError(400, f"{label} 必须为整数")
    result = int(value)
    if not minimum <= result <= maximum:
        raise ApiError(400, f"{label} 超出范围")
    return result


class Parameters:
    def __init__(self, values, allowed):
        if any(key not in allowed for key in values):
            raise ApiError(400, "包含不支持的请求参数")
        self.values = values
        if "version" in values and not self.get("version"):
            raise ApiError(400, "数据版本号不能为空")

    def get(self, key, default=""):
        return self.values.get(key, [default])[0]

    def history(self):
        if self.get("history", "1") not in ("0", "1"):
            raise ApiError(400, "history 只能为 0 或 1")
        return self.get("history", "1") == "1"

    def level(self, name="level", default="0", minimum=1):
        return integer(self.get(name, default), name, minimum, 5)

    def pagination(self):
        page = integer(self.get("page", "1"), "page", 1, 1000000)
        size = integer(self.get("pageSize", "20"), "pageSize", 1, 200)
        if (page - 1) * size > 1000000:
            raise ApiError(400, "分页偏移过大，请缩小查询范围")
        return page, size


class Regions:
    def __init__(self, repository):
        self.repo, self.db = repository, repository.db

    def envelope(self, **values):
        return {"datasetVersion": self.repo.version, "generatedAt": self.repo.meta["generatedAt"], **values}

    def record(self, level, code, history=True):
        if level not in range(1, 6):
            raise ApiError(400, "层级无效")
        require_code(code, level == 1)
        row = self.db.execute("SELECT payload,lineage,legacy_path FROM divisions.regions WHERE version=%s AND level=%s AND code=%s",
                              (self.repo.version, level, code)).fetchone()
        if not row or not history and row[2]:
            raise ApiError(404, "所选区划不存在或已被历史筛选隐藏")
        return row

    def path(self, level, code, history=True):
        row = self.record(level, code, history)
        return self.envelope(**self.repo.paths([row])[0], historical=row[2])

    def page(self, where, params, page, size, with_paths=False):
        total = self.db.execute("SELECT count(*) FROM divisions.regions WHERE " + where, params).fetchone()[0]
        offset = (page - 1) * size
        items = []
        if offset < total:
            rows = self.db.execute('SELECT payload,lineage FROM divisions.regions WHERE ' + where +
                                   ' ORDER BY code COLLATE "C",level LIMIT %s OFFSET %s', (*params, size, offset)).fetchall()
            items = self.repo.paths(rows) if with_paths else [node(row[0]) for row in rows]
        return self.envelope(items=items, total=total, page=page, pageSize=size,
                             totalPages=(total + size - 1) // size, hasMore=offset + len(items) < total)

    def children(self, parent_level=None, parent_code=None, history=True, page=1, size=20):
        parent = None
        if parent_level is None:
            where, params = "version=%s AND level=1", [self.repo.version]
        else:
            parent = node(self.record(parent_level, parent_code, history)[0])
            where, params = "version=%s AND level=%s AND parent_code=%s", [self.repo.version, parent_level + 1, parent_code]
        if not history:
            where += " AND NOT legacy_path"
        return {**self.page(where, params, page, size), "parent": parent}

    def search(self, query, province, level, history, page, size):
        where, params = self.repo.search_filter(query, province, level, history)
        return self.page(where, params, page, size, with_paths=True)

    def export_scope(self, level, code, history):
        anchor = self.path(level, code, history)
        where = "version=%s AND lineage @> ARRAY[%s]::text[] AND lineage[%s]=%s"
        params = [self.repo.version, code, level, code]
        if not history:
            where += " AND NOT legacy_path"
        count = self.db.execute("SELECT count(*) FROM divisions.regions WHERE " + where, params).fetchone()[0]
        return anchor["path"], count, where, params

    def export_rows(self, where, params, batch_size=500):
        # 命名游标只在服务端保留结果，每批再读取该批所需的祖先，内存不随区域总量增长。
        with self.db.cursor(name="regions_export_" + uuid.uuid4().hex) as cursor:
            cursor.execute('SELECT payload,lineage FROM divisions.regions WHERE ' + where + ' ORDER BY code COLLATE "C",level', params)
            while rows := cursor.fetchmany(batch_size):
                yield from self.repo.paths(rows)


def dispatch(repository, path, parameters):
    regions = Regions(repository)
    history = parameters.history()
    if path == "/api/regions":
        page, size = parameters.pagination()
        has_level = "parentLevel" in parameters.values
        has_code = "parentCode" in parameters.values
        if has_level != has_code:
            raise ApiError(400, "parentLevel 与 parentCode 必须同时提供")
        return regions.children(parameters.level("parentLevel") if has_level else None,
                                parameters.get("parentCode") if has_code else None, history, page, size)
    if path == "/api/regions/path":
        return regions.path(parameters.level(), parameters.get("code"), history)
    if path == "/api/regions/search":
        page, size = parameters.pagination()
        return regions.search(parameters.get("q").strip(), parameters.get("province"),
                              parameters.level(default="0", minimum=0), history, page, size)
    if path == "/api/regions/export":
        from .download import prepare_download
        format_name = parameters.get("format", "json")
        if format_name not in ("json", "csv", "ndjson"):
            raise ApiError(400, "format 只能为 json、csv 或 ndjson")
        return prepare_download(regions, parameters.level(), parameters.get("code"), history, format_name)
    raise ApiError(404, "接口不存在")
