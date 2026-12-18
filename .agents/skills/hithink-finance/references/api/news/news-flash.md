# 快讯

[业务导航](README.md)

- [快讯列表](#flash-list)：`GET /api/news/flash/list`
- [快讯刷新](#flash-refresh)：`GET /api/news/flash/refresh`

- 响应为 `{ code, message, request_id, data }`；业务结果通过 code 表达。已处理业务错误返回 HTTP 200，接入限流也可能返回 HTTP 429。
- 带 `_ms` 的时间字段为 Unix 毫秒时间戳；日期为 `yyyy-MM-dd`。其它时间字段详见返回字段说明。
- 可空字段保留 null；长整数内容标识使用字符串，游标原样回传。
- 未在下方声明为参数的查询参数一律返回 `1002`；必填参数为空白返回 `1001`。

<a id="flash-list"></a>
<a id="flash-list--快讯列表"></a>
## 快讯列表

```text
GET /api/news/flash/list
```

拉取指定栏目的最新快讯，并沿历史逐页向前。首屏 `seq` 传字符串 `0`；翻历史时传入上一页最后一条的 `items[].seq`。当 `items` 为空数组时表示没有更多历史数据。快讯 `id`、`seq` 为十进制字符串（精确保留 64 位整数各位），`tags.id` 为整数。

<a id="flash-list--请求参数"></a>
### 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `tag_id` | integer | 是 | — | 快讯栏目 ID。共用六个公开栏目：21103（A股）、34843（公告）、33775（期货）、21111（异动）、21105（港股）、21107（美股）。 |
| `seq` | string | 是 | — | 十进制数字串。首屏传字符串 0；翻历史时传入上一页最后一条的 `items[].seq`；非数字返回 `1002`，超出 64 位整数范围返回 `1003`。 |

<a id="flash-list--请求示例"></a>
### 请求示例

以下命令请求 A 股栏目首屏；`tag_id` 可替换为上表任一栏目值。

```bash
curl 'https://fuyao.aicubes.cn/api/news/flash/list?tag_id=21103&seq=0' \
  -H 'X-api-key: <your-api-key>'
```

翻历史：把上一页最后一条的 `items[].seq` 作为 `seq` 传入（下例取首屏末条 `682578572`）。

```bash
curl 'https://fuyao.aicubes.cn/api/news/flash/list?tag_id=21103&seq=682578572' \
  -H 'X-api-key: <your-api-key>'
```

以下响应节选展示快讯条目；请求标识按次返回。

<a id="flash-list--响应示例"></a>
### 响应示例

```json
{
  "code": 0,
  "message": "success",
  "request_id": "request-id",
  "data": {
    "items": [
      {
        "id": "5833519",
        "seq": "682579071",
        "title": "乌克兰国家石油天然气公司：俄罗斯袭击了三个地区的天然气和石油设施",
        "encoded_url": "https://news.10jqka.com.cn/20261205/ec85927569519375fa0.shtml",
        "summary": "乌克兰国家石油天然气公司称，俄罗斯袭击了三个地区的天然气和石油设施。",
        "tags": [
          {
            "id": 21107,
            "name": "美股"
          },
          {
            "id": 21105,
            "name": "港股"
          },
          {
            "id": 21103,
            "name": "A股"
          }
        ],
        "type": 0,
        "create_time_ms": 1796471231000,
        "update_time_ms": 1796471355000,
        "pic_url": null
      },
      {
        "id": "5833503",
        "seq": "682579051",
        "title": "今日已有71个沉寂16至17年的比特币地址被激活 合计3550枚BTC",
        "encoded_url": "https://news.10jqka.com.cn/20261205/0719498072789973765.shtml",
        "summary": "据Whale Alert监测，北京时间12月5日0时至18:17，共有71个沉寂约16至17年的地址被激活，每个地址内含50枚BTC，合计3550枚BTC，按目前比特币44896.8美元计算，合计约1.59亿美元。",
        "tags": [
          {
            "id": 21107,
            "name": "美股"
          },
          {
            "id": 21105,
            "name": "港股"
          },
          {
            "id": 21103,
            "name": "A股"
          }
        ],
        "type": 0,
        "create_time_ms": 1796470612000,
        "update_time_ms": 1796470643000,
        "pic_url": null
      }
    ]
  }
}
```

<a id="flash-list--返回字段"></a>
### 返回字段

`data` 及其嵌套字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `items` | array | 快讯列表；为空数组表示没有更多历史数据。 |
| `items[].id` | string | 快讯标识，十进制字符串，保留完整精度。 |
| `items[].seq` | string | 快讯序号，十进制字符串；翻历史时原样回传。 |
| `items[].title` | string | 快讯标题。 |
| `items[].encoded_url` | string | 密文文章详情跳转地址，非空；其文件名去掉 `.shtml` 即资讯详情的 `encoded_seq`。 |
| `items[].summary` | string 或 null | 快讯摘要。 |
| `items[].tags` | array | 快讯栏目标签。 |
| `items[].tags[].id` | integer | 栏目标签 ID。 |
| `items[].tags[].name` | string | 栏目名称。 |
| `items[].type` | integer | 快讯类型。 |
| `items[].create_time_ms` | integer | 创建时间，Unix 毫秒时间戳。 |
| `items[].update_time_ms` | integer | 更新时间，Unix 毫秒时间戳。 |
| `items[].pic_url` | string 或 null | 封面地址，无配图时可能为空。 |

<a id="flash-refresh"></a>

<a id="flash-refresh--快讯刷新"></a>
## 快讯刷新

```text
GET /api/news/flash/refresh
```

获取最新已知记录之后的新快讯。`seq` 与 `create_time_ms` 必须取自**同一条**最新已知记录。查询历史记录时，使用快讯列表并传入上一页末条 `seq`；展示结果可按 `items[].id` 去重。

`create_time_ms` 必须为非负整数且能被 1000 整除：不能被 1000 整除返回 `1002`，为负返回 `1003`。

<a id="flash-refresh--请求参数"></a>
### 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `tag_id` | integer | 是 | — | 快讯栏目 ID，与快讯列表共用六个公开栏目：21103（A股）、34843（公告）、33775（期货）、21111（异动）、21105（港股）、21107（美股）。 |
| `seq` | string | 是 | — | 十进制数字串，必须与 `create_time_ms` 取自同一条最新已知记录。 |
| `create_time_ms` | integer | 是 | — | 该条记录的创建时间，Unix 毫秒时间戳，须能被 1000 整除。 |

<a id="flash-refresh--请求示例"></a>
### 请求示例

以下命令用同一条最新已知记录的 `seq` 与 `create_time_ms` 取增量；两个取值必须来自同一条记录。

```bash
curl 'https://fuyao.aicubes.cn/api/news/flash/refresh?tag_id=21103&seq=682579051&create_time_ms=1796470612000' \
  -H 'X-api-key: <your-api-key>'
```

以下请求使用列表中同一条记录的 `seq=682579051` 和 `create_time_ms=1796470612000`，响应展示该记录之后的新快讯。请求标识按次返回。

<a id="flash-refresh--响应示例"></a>
### 响应示例

```json
{
  "code": 0,
  "message": "success",
  "request_id": "request-id",
  "data": {
    "items": [
      {
        "id": "5833519",
        "seq": "682579071",
        "title": "乌克兰国家石油天然气公司：俄罗斯袭击了三个地区的天然气和石油设施",
        "encoded_url": "https://news.10jqka.com.cn/20261205/ec85927569519375fa0.shtml",
        "summary": "乌克兰国家石油天然气公司称，俄罗斯袭击了三个地区的天然气和石油设施。",
        "tags": [
          {
            "id": 21107,
            "name": "美股"
          },
          {
            "id": 21105,
            "name": "港股"
          },
          {
            "id": 21103,
            "name": "A股"
          }
        ],
        "type": 0,
        "create_time_ms": 1796471231000,
        "update_time_ms": 1796471355000,
        "pic_url": null
      }
    ]
  }
}
```

<a id="flash-refresh--返回字段"></a>
### 返回字段

`data` 及其嵌套字段与快讯列表一致：

| 字段 | 类型 | 说明 |
|---|---|---|
| `items` | array | 该条最新已知记录之后的新快讯；为空数组表示没有更新。 |
| `items[].id` | string | 快讯标识，十进制字符串，保留完整精度。 |
| `items[].seq` | string | 快讯序号，十进制字符串，保留完整精度。 |
| `items[].title` | string | 快讯标题。 |
| `items[].encoded_url` | string | 密文文章详情跳转地址，非空；其文件名去掉 `.shtml` 即资讯详情的 `encoded_seq`。 |
| `items[].summary` | string 或 null | 快讯摘要。 |
| `items[].tags` | array | 快讯栏目标签。 |
| `items[].tags[].id` | integer | 栏目标签 ID。 |
| `items[].tags[].name` | string | 栏目名称。 |
| `items[].type` | integer | 快讯类型。 |
| `items[].create_time_ms` | integer | 创建时间，Unix 毫秒时间戳。 |
| `items[].update_time_ms` | integer | 更新时间，Unix 毫秒时间戳。 |
| `items[].pic_url` | string 或 null | 封面地址，无配图时可能为空。 |
