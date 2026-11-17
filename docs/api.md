# 标准查询 API

提供五级区划的直接下级查询、完整路径、分页搜索和区域文件下载。所有接口均为只读查询。

- 默认服务地址为 `http://127.0.0.1:3100`，请按 `config/backend.ini` 的监听端口替换。
- OpenAPI 3.1 文档：[openapi.json](openapi.json)，运行时可访问 `GET /api/openapi.json`，用于生成客户端或导入接口调试工具。
- 现有 `/api/data/...`、`/api/search`、`/api/export` 继续保持原有契约；页面现有搜索仍展示前 200 条，新接口支持进一步分页。
- 不需要数据库连接凭据。浏览器跨域策略维持同源，可通过反向代理统一页面与 API 地址。

## 通用规则

| 参数 | 默认值 | 规则 |
| --- | --- | --- |
| `version` | 当前数据版本 | 提供时必须为 24 位小写十六进制字符串；不能为空 |
| `history` | `1` | `1` 包含历史补层，`0` 隐藏历史补层及其全部后代 |
| `page` | `1` | 正整数；仅用于列表和搜索 |
| `pageSize` | `20` | 1～200；仅用于列表和搜索 |

标准区划路径也接受一个末尾斜杠，以兼容开发代理的路径规范化；两种写法共享导出限额。新接口拒绝未知参数和重复参数。数字参数不接受小数、负数或空字符串；分页偏移 `(page - 1) × pageSize` 不得超过 1,000,000。

区划通过 **层级 + 代码** 标识。虚拟容器可能与其省级或地级父节点使用相同代码，因此不能仅通过代码推断层级。
通常代码是 12 位数字字符串；`资料暂缺` 仅允许作为省级记录的代码使用，不代表真实行政区划代码。

响应中的 `datasetVersion` 是数据版本，`generatedAt` 是数据生成时间，均不代表官方来源截止日期。来源与截止日期可通过 `/api/data/meta.json` 读取，导出行也会保留相应字段。
首次请求可以省略 `version`；分页、查询下级和导出时应复用首次响应的 `datasetVersion`，避免发布新数据后跨请求混用版本。

列表与搜索按代码的 `C` 排序，再按层级升序排列。版本固定后，排序和分页保持稳定。
页号超出末页时返回空 `items`，同时保留真实 `total`；没有匹配时 `totalPages` 为 0。
分页使用有界页号查询；批量获取整个区域建议使用文件下载接口，避免逐页遍历产生大量请求。

## 1. 省级和直接下级列表

```http
GET /api/regions
GET /api/regions?parentLevel=3&parentCode=110101000000&page=1&pageSize=20
```

省略 `parentLevel` 和 `parentCode` 时返回省级列表；这两个参数必须同时提供。
`parentLevel` 范围为 1～5，返回其下一层级。父级存在但没有下级时返回空列表，村级记录作为父级时也返回空列表。
父级不存在或因 `history=0` 被隐藏时返回 404。

```bash
curl --fail --get 'http://127.0.0.1:3100/api/regions' \
  --data-urlencode 'parentLevel=3' \
  --data-urlencode 'parentCode=110101000000' \
  --data-urlencode 'history=0'
```

省级查询 `pageSize=1` 的响应示例：

```json
{
  "datasetVersion": "7449cc56e4935cfafb146f72",
  "generatedAt": "2026-10-20 16:58:01",
  "items": [
    {
      "code": "110000000000",
      "name": "北京市",
      "level": 1,
      "parentCode": "",
      "legacy": false,
      "virtual": false
    }
  ],
  "total": 34,
  "page": 1,
  "pageSize": 1,
  "totalPages": 34,
  "hasMore": true,
  "parent": null
}
```

`items` 包含原始区划字段及规范化的 `level`、`parentCode`、`legacy`、`virtual`；`parent` 为本次查询的父节点，省级列表为 `null`。
地级虚拟容器会直接包含在返回列表中，无需客户端从元数据额外补入。

## 2. 节点及完整路径

```http
GET /api/regions/path?level=3&code=110101000000
```

必需参数为 `level`（1～5）和 `code`，可选 `version`、`history`。
响应包含 `node`、从省级到当前节点的 `path`，以及整条路径是否包含历史补层的 `historical`。
路径保留虚拟容器和层级，即使父子同码也分别返回；显示地址时可以跳过 `virtual=true` 的节点。
`history=0` 会检查完整祖先路径，不能通过直接查询村码绕过历史父级筛选。

```bash
curl --fail --get 'http://127.0.0.1:3100/api/regions/path' \
  --data-urlencode 'level=3' \
  --data-urlencode 'code=419001000000'
```

## 3. 服务端分页搜索

```http
GET /api/regions/search?q=东城&level=0&page=1&pageSize=20
```

| 参数 | 说明 |
| --- | --- |
| `q` | 必填，去除首尾空白后为 2～100 个字或数字 |
| `province` | 可选省级代码，用于限定范围 |
| `level` | 0～5，0 为全部层级，默认 0 |

数字关键词按代码前缀查询，其他关键词按名称子串查询；`%`、`_` 等字符按字面量处理。
返回分页字段和 `items`，每个结果是 `{ "node": 区划节点, "path": 完整路径 }`。
`total` 是当前筛选的真实匹配总数，支持继续获取第 200 条之后的结果。

```bash
curl --fail --get 'http://127.0.0.1:3100/api/regions/search' \
  --data-urlencode 'q=社区' \
  --data-urlencode 'province=110000000000' \
  --data-urlencode 'level=5' \
  --data-urlencode 'pageSize=200'
```

Python 分页调用示例，使用标准库并固定首次返回的数据版本：

```python
import json
from urllib.parse import urlencode
from urllib.request import urlopen

def search_pages(base_url, query, province="", level=0):
    page, version = 1, None
    while True:
        params = {"q": query, "province": province, "level": level,
                  "history": 0, "page": page, "pageSize": 200}
        if version:
            params["version"] = version
        with urlopen(base_url + "/api/regions/search?" + urlencode(params), timeout=30) as response:
            result = json.load(response)
        if version and result["datasetVersion"] != version:
            raise RuntimeError("查询数据版本发生变化")
        version = result["datasetVersion"]
        yield from result["items"]
        if not result["hasMore"]:
            return
        page += 1
```

## 4. 区域文件下载

```http
GET /api/regions/export?level=3&code=110101000000&format=csv
```

必需参数为 `level`、`code`，可选 `version`、`history`、`format`。格式支持 `json`（默认）、`csv`、`ndjson`。
导出包含所选节点自身及所有下级，不额外输出仅用于构建路径的祖先记录；每行都保留完整路径字段。

```bash
curl --fail --get 'http://127.0.0.1:3100/api/regions/export' \
  --data-urlencode 'level=3' \
  --data-urlencode 'code=110101000000' \
  --data-urlencode 'history=0' \
  --data-urlencode 'format=csv' \
  --output dongcheng.csv
```

| 格式 | 内容 |
| --- | --- |
| JSON | 元数据、`scope`、`showLegacy`、`count` 和 `rows` 数组 |
| CSV | UTF-8 BOM、固定列顺序、所有单元格加引号、CRLF 换行，并对公式前缀加单引号防护 |
| NDJSON | 首行 `type=metadata`，之后每行 `type=record`，可逐行处理 |

导出列与现有页面保持一致：`code`、`name`、`level`、`parentCode`，五级名称和代码，`address`、`source`、`asOf`、`status`、`legacy`、`virtual`、`carriedOver`、`carriedAsOf`、`patchId`、`effectiveDate`。
CSV 布尔值为小写 `true` / `false`。历史补层、抓取失败沿用和人工修订保留各自来源及截止日期。
`legacy` 表示整条路径是否包含历史补层；`address` 跳过虚拟容器，但各层级代码列保留完整链路。

响应头包含：

| 响应头 | 说明 |
| --- | --- |
| `Content-Disposition` | `attachment` 及可安全使用的文件名 |
| `Content-Length` | 完整下载文件的字节数，客户端应检查传输是否完整 |
| `X-Dataset-Version` | 本次导出的数据版本 |
| `X-Export-Count` | 数据记录行数，不包含 CSV 标题或 NDJSON 元数据行 |
| `Cache-Control` | `no-store` |

后端使用命名游标，每批最多读取 500 条记录并补齐该批祖先路径。生成内容超过 1 MiB 后转入临时磁盘，避免随着区域大小持续增加 Python 内存。
准备完整文件并核对数量后才发送 HTTP 200，随后按块传输；生成失败不会返回伪装成成功的残缺文件。
下载结束、客户端断开或准备失败时释放文件及导出名额；文件准备完成后释放数据库连接，再传输到客户端。
每个服务实例最多同时处理 2 个新接口导出请求，超出返回 429 和 `Retry-After: 5`。HEAD 会准备相同文件并返回头信息，不发送文件正文，同样占用导出名额。
大区域文件准备可能需要更长时间，请确保临时磁盘空间和客户端、反向代理的超时设置符合实际数据量。

## 状态码与兼容性

| 状态码 | 说明 |
| --- | --- |
| 200 | 查询成功或下载已完整准备 |
| 400 | 参数无效、重复、未知，或版本格式错误 |
| 404 | 区划或数据版本不存在；历史筛选隐藏目标区划；接口不存在 |
| 429 | 导出名额已满，建议按 Retry-After 重试 |
| 503 | 数据库或文件准备暂不可用 |

错误响应格式为 `{"error":"说明"}`，不返回数据库连接信息或堆栈。文件传输途中发生网络错误时关闭连接，不向下载内容追加 JSON 错误；调用方通过 Content-Length 检查完整性。
已有页面的数据加载、200 条搜索上限和导出接口不受新契约影响。第三方系统建议使用本文件描述的标准接口，按版本固定查询，并对 429 / 503 做有界重试。
