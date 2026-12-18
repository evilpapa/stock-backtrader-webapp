# 资讯详情

[业务导航](README.md)

- 响应为 `{ code, message, request_id, data }`；业务结果通过 code 表达。已处理业务错误返回 HTTP 200，接入限流也可能返回 HTTP 429。
- 带 `_ms` 的时间字段为 Unix 毫秒时间戳；日期为 `yyyy-MM-dd`。其它时间字段详见返回字段说明。
- 可空字段保留 null；长整数内容标识使用字符串，游标原样回传。
- `encoded_seq` 只能是单个路径段，允许字符为字母、数字及 `. _ ~ + = -`，且不得为 `.` 或 `..`；其它取值返回 `1002`。

```text
GET /api/news/article/detail
```

仅返回可对外提供的资讯。正文保留 HTML；展示时按内容安全策略处理。不存在或不可提供时返回 `3001`。

从[快讯列表](README.md)的 `items[].encoded_url` 取得 `encoded_seq`：

1. 取 `encoded_url` 路径的最后一段文件名；
2. 去掉 `.shtml` 后缀，所得字符串即 `encoded_seq`；
3. 原样作为本接口的 `encoded_seq` 传入。

例如快讯列表的 `encoded_url` 为 `https://news.10jqka.com.cn/20261205/ec85927569519375fa0.shtml`，末段文件名为 `ec85927569519375fa0.shtml`，则 `encoded_seq` 为 `ec85927569519375fa0`。

`client_type` 取 `WEB`、`WEB_ENCRYPTED`、`PC`、`PC_LIST`（不区分大小写），推荐使用 `WEB`；也可按实际接入的客户端形态选择。

## 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `client_type` | string | 是 | — | 客户端类型：WEB、WEB_ENCRYPTED、PC、PC_LIST，不区分大小写；推荐 WEB。 |
| `encoded_seq` | string | 是 | — | 密文资讯标识，取自快讯列表 `items[].encoded_url` 末段文件名去掉 `.shtml`。 |

## 请求示例

以下命令的 `encoded_seq` 取自快讯列表首条 `encoded_url` 末段文件名去掉 `.shtml`，可直接执行。

```bash
curl 'https://fuyao.aicubes.cn/api/news/article/detail?client_type=WEB&encoded_seq=ec85927569519375fa0' \
  -H 'X-api-key: <your-api-key>'
```

以下响应展示资讯详情及 HTML 正文；请求标识按次返回。

## 响应示例

```json
{
  "code": 0,
  "message": "success",
  "request_id": "request-id",
  "data": {
    "encoded_seq": "ec85927569519375fa0",
    "title": "乌克兰国家石油天然气公司：俄罗斯袭击了三个地区的天然气和石油设施",
    "author": null,
    "summary": "乌克兰国家石油天然气公司称，俄罗斯袭击了三个地区的天然气和石油设施。",
    "content": "<p>乌克兰国家石油<a data-code=\"885430\" data-position=\"stock.2\" data-marketid=\"48\" data-type=\"stock\" href=\"#*f:885430:sc*#\">天然气</a>公司称，俄罗斯袭击了三个地区的<a data-code=\"885430\" data-position=\"stock.2\" data-marketid=\"48\" data-type=\"stock\" href=\"#*f:885430:sc*#\">天然气</a>和石油设施。</p><strong></strong>",
    "source": "同花顺7x24快讯",
    "publish_time_ms": 1796471231000,
    "is_kuaixun": true
  }
}
```

## 返回字段

`data` 及其嵌套字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `encoded_seq` | string | 请求中的密文资讯标识。 |
| `title` | string | 资讯标题。 |
| `author` | string 或 null | 作者；缺失时显式返回 null。 |
| `summary` | string 或 null | 摘要；缺失时显式返回 null。 |
| `content` | string | HTML 正文。 |
| `source` | string 或 null | 来源名称；缺失时显式返回 null。 |
| `publish_time_ms` | integer | 发布时间，Unix 毫秒时间戳。 |
| `is_kuaixun` | boolean 或 null | 是否为快讯；缺失时显式返回 null。 |
