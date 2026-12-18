# 个股分时新闻

[业务导航](README.md)

- 响应为 `{ code, message, request_id, data }`；业务结果通过 code 表达。已处理业务错误返回 HTTP 200，接入限流也可能返回 HTTP 429。
- 带 `_ms` 的时间字段为 Unix 毫秒时间戳；日期为 `yyyy-MM-dd`。其它时间字段详见返回字段说明。
- 可空字段保留 null；长整数内容标识使用字符串，游标原样回传。
- `thscode` 使用完整同花顺代码，可通过标的检索取得。

```text
GET /api/news/stock/timeline-list
```

查询个股分时新闻。`offset` 首屏传 `first`，之后把上一页响应的 `offset` 原样回传，直到 `has_more` 为 `false`。可通过 `size` 指定每页条数；相邻页可能包含重复记录，跨页展示时可按 `items[].id` 去重。

本接口返回与标的相关的资讯条目，包括标题、摘要、来源和跳转地址。查询公告请使用[个股公告列表](news-notice.md#notice-list--个股公告列表)。

使用 `jump_url` 打开对应的新闻内容。

## 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `thscode` | string | 是 | — | 完整同花顺代码，例如 `300033.SZ`；由标的检索取得。 |
| `offset` | string | 是 | — | 分页偏移量，首屏 `first`；后续原样回传上一页响应的 `offset`。 |
| `size` | integer | 否 | — | 每页条数，范围 1 至 100。 |

## 请求示例

以下示例查询同花顺分时新闻首屏；`thscode` 可直接替换为标的检索得到的代码。

```bash
curl 'https://fuyao.aicubes.cn/api/news/stock/timeline-list?thscode=300033.SZ&offset=first' \
  -H 'X-api-key: <your-api-key>'
```

下一页：把上一页响应的 `offset` 原样回传（下例取自首屏返回的 `offset`）。

```bash
curl 'https://fuyao.aicubes.cn/api/news/stock/timeline-list?thscode=300033.SZ&offset=1793592163.347126' \
  -H 'X-api-key: <your-api-key>'
```

以下响应节选展示新闻条目和分页游标；请求标识按次返回。

## 响应示例

```json
{
  "code": 0,
  "message": "success",
  "request_id": "request-id",
  "data": {
    "items": [
      {
        "id": "1_682576263",
        "type": 1,
        "title": "“六张网”+AI应用低估值绩优潜力股出炉，仅12只",
        "author": "",
        "source": "证券时报网",
        "summary": "　　机构对A股持谨慎乐观态度。　　综合来看，券商机构在结构与节奏方面虽有一定分歧，但对2027年中国资产普遍持谨慎偏乐观态度。多家券商认为，今年下半年以来，A股市场已经历一轮深度调整，估值回调，风险得到释放。　　在上涨动力上，机构判断市场风",
        "publish_time_ms": 1796429352000,
        "jump_url": "https://news.10jqka.com.cn/20261205/c682576263.shtml",
        "pic_url": "https://u.thsi.cn/imgsrc/news/43770cc949ca2e658dd8cdc6fdeb385e.jpg"
      },
      {
        "id": "1_682530613",
        "type": 1,
        "title": "同花顺：12月3日获融资买入2.09亿元",
        "author": "两融研究",
        "source": "同花顺iNews",
        "summary": "据同花顺iFinD数据显示，同花顺12月3日获融资买入2.09亿元，该股当前融资余额50.02亿元，占流通市值的5.61%，超过历史80%分位水平。交易日期融资买入额融资偿还额融资余额2026-12-03208909751.00259858",
        "publish_time_ms": 1796346384000,
        "jump_url": "https://news.10jqka.com.cn/20261204/c682530613.shtml",
        "pic_url": ""
      }
    ],
    "has_more": true,
    "offset": "1793592163.347126"
  }
}
```

## 返回字段

`data` 及其嵌套字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `items` | array | 分时新闻列表；可能为空。 |
| `items[].id` | string | 内容 ID。 |
| `items[].type` | integer 或 null | 内容类型。 |
| `items[].title` | string | 新闻标题。 |
| `items[].author` | string 或 null | 作者。 |
| `items[].source` | string 或 null | 新闻来源。 |
| `items[].summary` | string 或 null | 新闻摘要。 |
| `items[].publish_time_ms` | integer 或 null | 发布时间，Unix 毫秒时间戳。 |
| `items[].jump_url` | string | 新闻内容跳转地址，HTTP/HTTPS URL。 |
| `items[].pic_url` | string 或 null | 新闻图片地址。 |
| `has_more` | boolean | 是否还有下一页。 |
| `offset` | string | 下一页偏移量，用于后续分页请求。 |
