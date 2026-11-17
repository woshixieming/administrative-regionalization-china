"""标准 API 与文件下载的隔离 PostgreSQL 集成验证。"""
import csv
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
import http.client
from functools import partial
from pathlib import Path
from unittest.mock import patch

from backend.config import ROOT, connection_options, load_config
from backend.download import Download, csv_cell, export_row, prepare_download
from backend.manage import generate_sql, import_sql
from backend.regions import Parameters, Regions
from backend.repository import ApiError, Repository


class ExportFormatTests(unittest.TestCase):
    def test_openapi_references_resolve(self):
        spec = json.loads((ROOT / "docs/openapi.json").read_text())
        def check(value):
            if isinstance(value, dict):
                if "$ref" in value:
                    target = spec
                    for part in value["$ref"].removeprefix("#/").split("/"):
                        target = target[part]
                for child in value.values():
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)
        check(spec)

    def test_csv_formula_protection_and_boolean_contract(self):
        for text in ('=cmd,"x"\nnext', ' +value', '\tvalue', '@formula', '-2'):
            self.assertTrue(csv_cell(text).startswith("'"))
        self.assertEqual(csv_cell(True), "true")
        self.assertEqual(csv_cell(False), "false")
        self.assertEqual(csv_cell(None), "")

    def test_export_provenance_and_hidden_container_address(self):
        meta = {"levels": {"3": {"source": "民政部", "asOf": "2025-12-31", "live": True},
                            "5": {"source": "统计局", "asOf": "2023-06-30", "live": False}}}
        path = [{"code": "1", "name": "省", "level": 1, "parentCode": ""},
                {"code": "1", "name": "容器", "level": 2, "parentCode": "1", "virtual": True},
                {"code": "3", "name": "历史县", "level": 3, "parentCode": "1", "legacy": True}]
        row = export_row(path, meta)
        self.assertEqual(row["address"], "省 / 历史县")
        self.assertEqual(row["asOf"], "2023-06-30")
        self.assertEqual(row["status"], "历史补层")
        path[-1].update(legacy=False, carriedOver=True, carriedAsOf="2024-12-31")
        self.assertEqual(export_row(path, meta)["asOf"], "2024-12-31")
        path[-1].update(patchId="approved", patchSource="公开依据", effectiveDate="2026-01-01")
        self.assertEqual(export_row(path, meta)["source"], "公开依据")
        self.assertEqual(export_row(path, meta)["status"], "人工修订")
        path[-1].update(patchSource=None, effectiveDate=None)
        self.assertEqual(export_row(path, meta)["source"], "人工修订")
        self.assertEqual(export_row(path, meta)["asOf"], "未核验")
        self.assertEqual(export_row(path, meta)["effectiveDate"], "")

    def test_pagination_and_unknown_parameters_are_bounded(self):
        for values in ({"page": ["0"]}, {"pageSize": ["201"]}, {"page": ["9" * 100]}, {"page": ["1000000"], "pageSize": ["200"]}):
            with self.assertRaises(ApiError):
                Parameters(values, {"page", "pageSize"}).pagination()
        with self.assertRaises(ApiError):
            Parameters({"unexpected": ["value"]}, {"page"})


@unittest.skipUnless(os.environ.get("DIVISIONS_TEST_CONFIG"), "未指定隔离 PostgreSQL 测试库")
class RegionsApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg_pool import ConnectionPool
        from backend.server import Handler, Server
        from backend_fixture import build_fixture
        cls.config = load_config(os.environ["DIVISIONS_TEST_CONFIG"])
        if not cls.config["postgres"]["dbname"].endswith("_test"):
            raise ValueError("仅允许专用测试数据库")
        cls.connect = staticmethod(lambda: psycopg.connect(**connection_options(cls.config)))
        cls.temp = tempfile.TemporaryDirectory(prefix="divisions-api-test-")
        cls.addClassCleanup(cls.temp.cleanup)
        source = Path(cls.temp.name) / "source"
        build_fixture(source)
        seed = Path(cls.temp.name) / "data.sql"
        generate_sql(source, seed)
        import_sql(cls.config, seed)
        cls.pool = ConnectionPool(kwargs=connection_options(cls.config), min_size=1, max_size=4, open=True)
        cls.addClassCleanup(cls.pool.close)
        cls.server = Server(("127.0.0.1", 0), partial(Handler, directory=str(ROOT / "web/out")), cls.pool, 8)
        cls.server.static_root = (ROOT / "web/out").resolve()
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.addClassCleanup(cls.shutdown)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def shutdown(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()

    def request(self, path, params=None, method="GET"):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        with self.opener.open(urllib.request.Request(url, method=method), timeout=15) as response:
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(len(body), int(response.headers["Content-Length"]) if method != "HEAD" else 0)
            return response.headers, body

    def get(self, path, **params):
        return json.loads(self.request(path, params)[1])

    def assert_error(self, path, status, params=None):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(path, params)
        self.assertEqual(error.exception.code, status)
        body = json.load(error.exception)
        self.assertIn("error", body)
        self.assertNotIn("traceback", str(body).lower())

    def test_children_path_and_same_code_container(self):
        root = self.get("/api/regions")
        self.assertEqual(root["total"], 2)
        self.assertIsNone(root["parent"])
        direct = self.get("/api/regions", parentLevel=1, parentCode="410000000000")
        self.assertEqual(direct["items"][0]["code"], direct["parent"]["code"])
        self.assertEqual(direct["items"][0]["level"], 2)
        self.assertTrue(direct["items"][0]["virtual"])
        path = self.get("/api/regions/path", level=3, code="419001000000")
        self.assertEqual([node["level"] for node in path["path"]], [1, 2, 3])
        self.assertEqual(path["path"][0]["code"], path["path"][1]["code"])
        first = self.get("/api/regions/search", q="410000000000", pageSize=1)
        second = self.get("/api/regions/search", q="410000000000", pageSize=1, page=2)
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["items"][0]["node"]["level"], 1)
        self.assertEqual(second["items"][0]["node"]["level"], 2)
        leaf = self.get("/api/regions", parentLevel=5, parentCode="110101001001")
        self.assertEqual(leaf["total"], 0)

    def test_trailing_slash_is_compatible_without_bypassing_export_limit(self):
        self.assertEqual(self.get("/api/regions/")["total"], 2)
        self.assertEqual(self.get("/api/regions/path/", level=3, code="110101000000")["node"]["level"], 3)
        self.server.export_slots.acquire()
        self.server.export_slots.acquire()
        try:
            self.assert_error("/api/regions/export/", 429, {"level": 3, "code": "110101000000"})
        finally:
            self.server.export_slots.release()
            self.server.export_slots.release()

    def test_openapi_is_available_without_database_access(self):
        with patch.object(self.server, "pool", None):
            spec = self.get("/api/openapi.json")
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertEqual(set(spec["paths"]), {"/api/regions", "/api/regions/path", "/api/regions/search", "/api/regions/export"})
        self.assert_error("/api/openapi.json", 400, {"version": "ignored"})

    def test_server_pagination_reaches_beyond_legacy_200_and_keeps_total(self):
        first = self.get("/api/regions/search", q="社区", level=5, pageSize=200)
        second = self.get("/api/regions/search", q="社区", level=5, pageSize=200, page=2, version=first["datasetVersion"])
        self.assertEqual(first["total"], 262)
        self.assertEqual(second["total"], first["total"])
        self.assertEqual(len(first["items"]), 200)
        self.assertEqual(len(second["items"]), 62)
        self.assertTrue(first["hasMore"])
        self.assertFalse(second["hasMore"])
        codes = [hit["node"]["code"] for hit in first["items"] + second["items"]]
        self.assertEqual(len(set(codes)), 262)
        self.assertEqual(codes, sorted(codes))
        beyond = self.get("/api/regions/search", q="社区", level=5, page=999)
        self.assertEqual(beyond["items"], [])
        self.assertEqual(beyond["total"], 262)
        legacy = self.get("/api/search", q="社区", level=5)
        self.assertEqual(len(legacy["hits"]), 200)
        self.assertEqual(legacy["total"], 262)

    def test_history_filters_descendants_and_hidden_anchors(self):
        all_rows = self.get("/api/regions", parentLevel=2, parentCode="410000000000")
        current = self.get("/api/regions", parentLevel=2, parentCode="410000000000", history=0)
        self.assertEqual(all_rows["total"] - current["total"], 1)
        self.assert_error("/api/regions/path", 404, {"level": 5, "code": "419002001001", "history": 0})
        self.assert_error("/api/regions", 404, {"parentLevel": 3, "parentCode": "419002000000", "history": 0})
        search = self.get("/api/regions/search", q="社区", level=5, history=0)
        self.assertEqual(search["total"], 261)
        self.assertTrue(all(not item.get("legacy") for hit in search["items"] for item in hit["path"]))

    def test_invalid_and_duplicate_parameters(self):
        for params in ({"parentCode": "110000000000"}, {"parentLevel": 1}, {"parentLevel": 0, "parentCode": "110000000000"},
                       {"parentLevel": 6, "parentCode": "110000000000"}, {"page": 0}, {"pageSize": 201}, {"unknown": "yes"},
                       {"history": "true"}, {"version": ""}, {"version": "invalid"}):
            self.assert_error("/api/regions", 400, params)
        self.assert_error("/api/regions?page=1&page=2", 400)
        self.assert_error("/api/regions/path", 400, {"code": "110101000000"})
        self.assert_error("/api/regions/path", 400, {"level": 3, "code": "' OR 1=1 --"})
        self.assert_error("/api/regions/search", 400, {"q": "x"})
        self.assert_error("/api/regions/export", 400, {"level": 3, "code": "110101000000", "format": "sql"})
        self.assert_error("/api/regions/path", 404, {"level": 3, "code": "999999999999"})
        self.assert_error("/api/regions/path", 404, {"level": 3, "code": "110101000000", "version": "b" * 24})
        self.assert_error("/api/regions/unknown", 404)
        self.assertEqual(self.get("/api/regions/search", q="%_", level=0)["total"], 0)

    def test_json_csv_ndjson_downloads_and_legacy_export_compatibility(self):
        params = {"level": 3, "code": "110101000000"}
        headers, body = self.request("/api/regions/export", params)
        result = json.loads(body)
        self.assertEqual(result["count"], 262)
        self.assertEqual(len(result["rows"]), 262)
        self.assertEqual(headers["X-Export-Count"], "262")
        self.assertEqual(headers["X-Dataset-Version"], result["datasetVersion"])
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertTrue(all(row["areaCode"] == params["code"] for row in result["rows"]))
        self.assertTrue(all(row["asOf"] == "2023-06-30" for row in result["rows"] if row["level"] == 5))
        csv_headers, raw = self.request("/api/regions/export", {**params, "format": "csv"})
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        records = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(len(records), 262)
        self.assertEqual(records[0]["legacy"], "false")
        self.assertIn("text/csv", csv_headers["Content-Type"])
        _, raw = self.request("/api/regions/export", {**params, "format": "ndjson"})
        lines = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(lines[0]["type"], "metadata")
        self.assertEqual(len(lines) - 1, lines[0]["count"])
        self.assertEqual(lines[1]["type"], "record")
        self.assertIn("rows", self.get("/api/export", **params))
        _, head = self.request("/api/regions/export", params, method="HEAD")
        self.assertEqual(head, b"")

    def test_export_historical_scope_and_virtual_address(self):
        all_rows = self.get("/api/regions/export", level=1, code="410000000000")
        current = self.get("/api/regions/export", level=1, code="410000000000", history=0)
        self.assertEqual(all_rows["count"] - current["count"], 3)
        direct = next(row for row in current["rows"] if row["code"] == "419001000000")
        self.assertEqual(direct["address"], "河南省 / 济源市")
        self.assert_error("/api/regions/export", 404, {"level": 3, "code": "419002000000", "history": 0})

    def test_export_uses_multiple_batches_and_spills_to_disk(self):
        import tempfile as temp_module
        original = temp_module.SpooledTemporaryFile
        with self.connect() as db, patch("backend.download.tempfile.SpooledTemporaryFile", side_effect=lambda **kwargs: original(max_size=1024, mode=kwargs["mode"])):
            regions = Regions(Repository(db))
            download = prepare_download(regions, 3, "110101000000", True, "json", batch_size=31)
            try:
                result = json.load(download.file)
                self.assertEqual(result["count"], len(result["rows"]))
                self.assertEqual(result["count"], 262)
            finally:
                download.file.close()

    def test_export_admission_control_and_preparation_failure(self):
        self.server.export_slots.acquire()
        self.server.export_slots.acquire()
        try:
            self.assert_error("/api/regions/export", 429, {"level": 3, "code": "110101000000"})
            self.assertEqual(self.get("/api/health")["status"], "ok")
        finally:
            self.server.export_slots.release()
            self.server.export_slots.release()
        with patch("backend.server.dispatch", side_effect=RuntimeError("private diagnostic")):
            self.assert_error("/api/regions/export", 503, {"level": 3, "code": "110101000000"})
        self.assertEqual(self.get("/api/regions/export", level=3, code="110101000000")["count"], 262)

    def test_interrupted_download_releases_file_and_admission_slot(self):
        stream = io.BytesIO(b"download content")
        download = Download(stream, len(stream.getvalue()), "text/csv", "test.csv", "a" * 24, 1)
        with patch("backend.server.Handler.api", return_value=download), patch("backend.server.Handler.send_download", side_effect=BrokenPipeError):
            with self.assertRaises((http.client.RemoteDisconnected, urllib.error.URLError)):
                self.request("/api/regions/export", {"level": 3, "code": "110101000000"})
        self.assertTrue(stream.closed)
        self.assertTrue(self.server.export_slots.acquire(blocking=False))
        self.assertTrue(self.server.export_slots.acquire(blocking=False))
        self.server.export_slots.release()
        self.server.export_slots.release()

    def test_preparation_failure_closes_temporary_file_before_response(self):
        import tempfile as temp_module
        original = temp_module.SpooledTemporaryFile
        files = []
        def factory(**kwargs):
            stream = original(**kwargs)
            files.append(stream)
            return stream
        with self.connect() as db:
            regions = Regions(Repository(db))
            with patch("backend.download.tempfile.SpooledTemporaryFile", side_effect=factory), patch.object(regions, "export_rows", side_effect=RuntimeError("generation failed")):
                with self.assertRaises(RuntimeError):
                    prepare_download(regions, 3, "110101000000", True, "json")
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].closed)

    def test_pinned_versions_remain_consistent_after_pointer_switch(self):
        from psycopg.types.json import Jsonb
        with self.connect() as db:
            original = Repository(db)
            version = uuid.uuid4().hex[:24]
            db.execute("INSERT INTO divisions.datasets(version,checksum,meta) VALUES(%s,%s,%s)",
                       (version, "test", Jsonb({**original.meta, "datasetVersion": version})))
            db.execute("""INSERT INTO divisions.regions SELECT %s,level,code,name,parent_level,parent_code,province_code,lineage,legacy_path,payload
                          FROM divisions.regions WHERE version=%s""", (version, original.version))
            db.execute("UPDATE divisions.regions SET name=%s,payload=jsonb_set(payload,'{name}',%s::jsonb) WHERE version=%s AND level=1 AND code='110000000000'",
                       ("新版北京市", json.dumps("新版北京市"), version))
            db.execute("UPDATE divisions.current_dataset SET version=%s", (version,))
            db.commit()
            try:
                current = self.get("/api/regions/path", level=3, code="110101000000")
                pinned = self.get("/api/regions/path", level=3, code="110101000000", version=original.version)
                self.assertEqual(current["path"][0]["name"], "新版北京市")
                self.assertEqual(pinned["path"][0]["name"], "北京市")
                exported = self.get("/api/regions/export", level=3, code="110101000000", version=original.version)
                self.assertEqual(exported["datasetVersion"], original.version)
                self.assertTrue(all(row["province"] == "北京市" for row in exported["rows"]))
            finally:
                db.execute("UPDATE divisions.current_dataset SET version=%s", (original.version,))
                db.execute("DELETE FROM divisions.regions WHERE version=%s", (version,))
                db.execute("DELETE FROM divisions.datasets WHERE version=%s", (version,))
                db.commit()
