"""小规模、可重复生成的五级数据，用于独立 PostgreSQL 集成测试。"""
import json
from collections import Counter
from pathlib import Path


def build_fixture(source):
    source = Path(source)
    rows = [
        (1, "110000000000", "北京市", "", False, False),
        (2, "110100000000", "市辖区", "110000000000", False, True),
        (3, "110101000000", "东城区", "110100000000", False, False),
        (4, "110101001000", "东华门街道", "110101000000", False, False),
        (1, "410000000000", "河南省", "", False, False),
        (2, "410000000000", "省直辖县级行政区划", "410000000000", False, True),
        (3, "419001000000", "济源市", "410000000000", False, False),
        (4, "419001001000", "济水街道", "419001000000", False, False),
        (3, "419002000000", "历史县", "410000000000", True, False),
        (4, "419002001000", "历史乡", "419002000000", True, False),
        (5, "419002001001", "历史社区", "419002001000", False, False),
        (5, "419001001001", "济水社区", "419001001000", False, False),
    ]
    rows += [(5, f"110101001{i:03d}", f"社区{i}'号", "110101001000", False, False) for i in range(1, 261)]
    def write(path, value):
        target = source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    parents = {2: "provinceCode", 3: "cityCode", 4: "areaCode", 5: "streetCode"}
    records = {}
    for level, code, name, parent, legacy, virtual in rows:
        value = {"code": code, "name": name, "level": level, "legacy": legacy, "virtual": virtual}
        if level > 1:
            value[parents[level]] = parent
        records[level, code] = value
    direct = records[2, "410000000000"]
    write("provinces.json", [v for (level, _), v in records.items() if level == 1])
    for level in range(2, 6):
        grouped = {}
        for (entry_level, code), value in records.items():
            if entry_level != level or value is direct:
                continue
            parent = value[parents[level]]
            path = f"l{level}/{parent if level < 4 else code[:4]}.json"
            if level < 4:
                grouped.setdefault(path, []).append(value)
            else:
                grouped.setdefault(path, {}).setdefault(parent, []).append(value)
        for path, value in grouped.items():
            write(path, value)
    levels = {}
    for level in range(1, 6):
        entries = [r for r in rows if r[0] == level]
        levels[str(level)] = {"label": f"L{level}", "source": "测试来源", "asOf": "2023-06-30" if level == 5 else "2025-12-31", "live": level < 5,
                              "count": sum(not r[4] and not r[5] for r in entries), "displayCount": len(entries),
                              "legacyCount": sum(r[4] for r in entries), "virtualCount": sum(r[5] for r in entries)}
    version = "a" * 24
    write("meta.json", {"datasetVersion": version, "generatedAt": "2026-01-01 00:00:00", "levels": levels,
                        "directCities": [direct], "legacy": {"areas": 1, "streets": 1}, "sources": [], "searchVersion": 2})
    counts = Counter(code[:2] for _, code, *_ in rows)
    write("search/manifest.json", {"version": 2, "datasetVersion": version, "generatedAt": "2026-01-01 00:00:00", "total": len(rows),
                                  "provinces": [{"code": code, "name": records[1, code]["name"], "count": counts[code[:2]], "shards": [code[:2] + "01"]} for level, code in records if level == 1]})
    write("patches.json", {"records": []})
    write("changes/summary.json", {"initial": True, "datasetVersion": version, "totalEvents": 0})
    return len(rows)
