# 公告

[业务导航](README.md)

- [个股公告列表](#notice-list)：`GET /api/news/notice/list`
- [公告详情与解读](#notice-detail)：`GET /api/news/notice/detail`

- 响应为 `{ code, message, request_id, data }`；业务结果通过 code 表达。已处理业务错误返回 HTTP 200，接入限流也可能返回 HTTP 429。
- 公告列表查询 A 股个股，`thscode` 使用完整同花顺代码，例如 `300033.SZ`，可通过标的检索取得；未知代码或格式不符返回 `1002`。
- `ctime`、`time` 为字符串游标，使用时保持原值；`date` 为日期字符串。
- 可空字段保留 null；从列表取得 `items[].seq`，再将其原样传给公告详情。

<a id="notice-list"></a>
<a id="notice-list--个股公告列表"></a>
## 个股公告列表

```text
GET /api/news/notice/list
```

按个股查询公告列表。`ctime` 是分页游标：首屏传字符串 `0`，之后传入上一页响应返回的 `next_ctime`；当 `items` 为空数组时结束。`items[].seq` 可直接用于[公告详情与解读](#notice-detail--公告详情与解读)。

<a id="notice-list--请求参数"></a>
### 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `thscode` | string | 是 | — | 完整同花顺代码，例如 `300033.SZ`；可通过标的检索取得。 |
| `ctime` | string | 否 | `0` | 不透明字符串。首屏传 `0`，后续原样回传 `next_ctime`，包括科学计数法游标；空白值返回 `1002`。 |
| `limit` | integer | 否 | `20` | 每页条数，范围 1 至 100；越界返回 `1003`。 |
| `classify` | string | 否 | `all` | 公告分类，`all` 表示全部。 |

<a id="notice-list--请求示例"></a>
### 请求示例

首屏传字符串 `0`。以下请求将每页条数设为 3。

```bash
curl 'https://fuyao.aicubes.cn/api/news/notice/list?thscode=300033.SZ&ctime=0&limit=3&classify=all' \
  -H 'X-api-key: <your-api-key>'
```

<a id="notice-list--响应示例"></a>
### 响应示例

```json
{
  "code": 0,
  "message": "success",
  "request_id": "e23a7ec036c4460b921ada073a9e5b80",
  "data": {
    "items": [
      {
        "seq": "60233885",
        "guid": "4614ce997a1a1ae",
        "title": "同花顺：2026年三季度报告",
        "time": "1.792685248233885E9",
        "date": "2026-10-23",
        "type": null,
        "pc_url": "http://news.10jqka.com.cn/field/sn/20261023/60233885.shtml",
        "note_type": "001001001002001"
      },
      {
        "seq": "59886703",
        "guid": "52a4f0b228ca1f1c",
        "title": "同花顺：2026年半年度分红派息实施公告",
        "time": "1.789402004886703E9",
        "date": "2026-09-15",
        "type": null,
        "pc_url": "http://news.10jqka.com.cn/field/sn/20260915/59886703.shtml",
        "note_type": "001006003"
      },
      {
        "seq": "59689449",
        "guid": "c493da54ebe5fb8",
        "title": "同花顺：第六届董事会第十三次会议决议公告",
        "time": "1.788797014689449E9",
        "date": "2026-09-08",
        "type": null,
        "pc_url": "http://news.10jqka.com.cn/field/sn/20260908/59689449.shtml",
        "note_type": "001011001"
      }
    ],
    "total": 1041,
    "is_classify": true,
    "types": [
      {
        "name": "全部公告",
        "value": "all",
        "stat": "qbgg"
      },
      {
        "name": "业绩公告",
        "value": "eq-f1001",
        "stat": "yjgg"
      },
      {
        "name": "重大事项",
        "value": "eq-f1002",
        "stat": "zdsx"
      },
      {
        "name": "其他公告",
        "value": "nin-f1001-f1002",
        "stat": "qtgg"
      }
    ],
    "next_ctime": "1.788797014689449E9"
  }
}
```

<a id="notice-list--返回字段"></a>
### 返回字段

`data` 元数据与列表条目：

| 字段 | 类型 | 说明 |
|---|---|---|
| `items` | array | 公告列表；可能为空。 |
| `total` | integer | 数量参考值，可随游标变化；分页结束以空 `items` 为准。 |
| `is_classify` | boolean | 是否存在公告分类。 |
| `types` | array | 公告分类列表；无分类时为空数组。 |
| `next_ctime` | string 或 null | 下一页游标，取本页末条 `time`；本页为空时不回填。 |

`data.items[]` 字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | string | 公告序号，原样传给公告详情。 |
| `guid` | string 或 null | 公告 GUID。 |
| `title` | string | 公告标题。 |
| `time` | string | 分页时间游标，可用于回填下一页 `ctime`。 |
| `date` | string 或 null | 发布日期。 |
| `pc_url` | string | 公告详情最终跳转地址，非空。 |
| `type` | string 或 null | 公告分类。 |
| `note_type` | string 或 null | 公告类型。 |

`data.types[]` 字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `name` | string | 分类名称。 |
| `value` | string | 分类取值。 |
| `stat` | string | 分类英文简称。 |

<a id="notice-list--分页与详情联合使用"></a>
### 分页与详情联合使用

1. 首屏请求取得 `data.items` 和 `data.next_ctime`。游标始终保留为字符串，不进行数值转换。
2. 将本次响应中的 `next_ctime` 原样回填到下一页的 `ctime`；下面的值取自上方真实响应。

```bash
curl 'https://fuyao.aicubes.cn/api/news/notice/list?thscode=300033.SZ&ctime=1.788797014689449E9&limit=3&classify=all' \
  -H 'X-api-key: <your-api-key>'
```

该游标对应的真实下一页响应：

```json
{
  "code": 0,
  "message": "success",
  "request_id": "3dada7c8149142c587499660eef641ad",
  "data": {
    "items": [
      {
        "seq": "59689469",
        "guid": "306a88cb585b2582",
        "title": "同花顺：2026年第二次临时股东会决议公告",
        "time": "1.788797011689469E9",
        "date": "2026-09-08",
        "type": null,
        "pc_url": "http://news.10jqka.com.cn/field/sn/20260908/59689469.shtml",
        "note_type": "001011003001"
      },
      {
        "seq": "59689465",
        "guid": "1d397ef5d222dc62",
        "title": "同花顺：关于调整第六届董事会专门委员会委员的公告",
        "time": "1.788796958689465E9",
        "date": "2026-09-08",
        "type": null,
        "pc_url": "http://news.10jqka.com.cn/field/sn/20260908/59689465.shtml",
        "note_type": "001031001"
      },
      {
        "seq": "59689475",
        "guid": "d3cc4f7e38bcfc5b",
        "title": "同花顺：同花顺2026年第二次临时股东会法律意见书",
        "time": "1.788796852689475E9",
        "date": "2026-09-08",
        "type": null,
        "pc_url": "http://news.10jqka.com.cn/field/sn/20260908/59689475.shtml",
        "note_type": "001011022001,001014003"
      }
    ],
    "total": 1038,
    "is_classify": true,
    "types": [
      {
        "name": "全部公告",
        "value": "all",
        "stat": "qbgg"
      },
      {
        "name": "业绩公告",
        "value": "eq-f1001",
        "stat": "yjgg"
      },
      {
        "name": "重大事项",
        "value": "eq-f1002",
        "stat": "zdsx"
      },
      {
        "name": "其他公告",
        "value": "nin-f1001-f1002",
        "stat": "qtgg"
      }
    ],
    "next_ctime": "1.788796852689475E9"
  }
}
```

3. 从列表中选取 `items[].seq` 查询[公告详情与解读](#notice-detail--公告详情与解读)。例如，上方首条公告的 `seq` 为 `60233885`，详情页使用相同值，并核对返回的 `seq`、`title` 与列表一致。

继续翻页时，每次都使用刚收到的 `next_ctime`；返回空 `items` 时结束。`total` 是数量参考值，可能随游标变化，不用于推算固定总页数。

<a id="notice-detail"></a>

<a id="notice-detail--公告详情与解读"></a>
## 公告详情与解读

```text
GET /api/news/notice/detail
```

返回公告基本信息及结构化解读。`report_period`、`summary`、`monthly_report_interpretation` 可能为 null。阅读全文时，请打开列表记录中 `pc_url` 指向的公告页。

从[个股公告列表](#notice-list--个股公告列表)返回的 `items[].seq` 取得公告序号，并原样传入。公告不存在或不可对外提供时返回 `3001`。

<a id="notice-detail--请求参数"></a>
### 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `seq` | string | 是 | — | 公告序号，取自列表 `items[].seq` 并原样传入。允许字母、数字及 `. _ ~ + = -`，且不得为 `.` 或 `..`；其它取值返回 `1002`。 |

<a id="notice-detail--请求示例"></a>
### 请求示例

先调用[个股公告列表](#notice-list--个股公告列表)，从响应的 `items[].seq` 取得公告序号。下面的 `seq=60233885` 来自列表页真实示例的首条记录；实际调用时使用本次列表响应中的值。

```bash
curl 'https://fuyao.aicubes.cn/api/news/notice/detail?seq=60233885' \
  -H 'X-api-key: <your-api-key>'
```

<a id="notice-detail--响应示例"></a>
### 响应示例

以下响应的 `seq` 和 `title` 对应列表页示例中的首条记录。

```json
{
  "code": 0,
  "message": "success",
  "request_id": "f29855f0b0c140cdb2dd12aafe7b66a9",
  "data": {
    "seq": "60233885",
    "guid": "4614ce997a1a1ae",
    "title": "同花顺：2026年三季度报告",
    "report_period": "2026Q3",
    "summary": {
      "notice_type": "FINANCIAL_REPORT",
      "items": [
        {
          "title": "业务规模扩张",
          "content": "报告期内公司紧抓市场机遇，业务规模持续扩大，增值电信业务及广告与互联网推广业务等收入增加，推动营业收入增长。"
        },
        {
          "title": "产品能力升级",
          "content": "公司以人工智能为驱动，持续推进产品创新与服务模式升级，深化金融数据挖掘及大模型应用，提升产品竞争力和用户体验，进而带动收入与利润提升。"
        },
        {
          "title": "经营效率增强",
          "content": "经营活动现金流量净额大幅增加，体现公司经营韧性和现金流管理能力较强，支撑利润实现稳健提升；同时所得税费用随利润总额增加而上升，但整体仍推动净利润增长。"
        }
      ]
    },
    "monthly_report_interpretation": null
  }
}
```

<a id="notice-detail--返回字段"></a>
### 返回字段

`data` 及其嵌套字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | string | 公告序号，与请求中的取值一致。 |
| `guid` | string 或 null | 公告 GUID。 |
| `title` | string | 公告标题。 |
| `report_period` | string 或 null | 报告期，仅财报类公告有值。 |
| `summary` | object 或 null | 公告解读。 |
| `summary.notice_type` | string | 公告类型。 |
| `summary.items` | array | 解读项列表。 |
| `summary.items[].title` | string | 解读项标题。 |
| `summary.items[].content` | string | 解读项内容。 |
| `monthly_report_interpretation` | object 或 null | 月度公告解读。 |
| `monthly_report_interpretation.notice_type` | string | 公告类型。 |
| `monthly_report_interpretation.has_findings` | boolean | 是否有解读发现。 |
| `monthly_report_interpretation.findings` | array | 解读发现列表。 |
| `monthly_report_interpretation.findings[].title` | string | 发现标题。 |
| `monthly_report_interpretation.findings[].blocks` | array | 发现内容块。 |
| `monthly_report_interpretation.findings[].blocks[].sub_title` | string | 内容块小标题。 |
| `monthly_report_interpretation.findings[].blocks[].content_html` | string | 内容块 HTML。 |
| `monthly_report_interpretation.summary_html` | string | 月度解读摘要 HTML。 |
