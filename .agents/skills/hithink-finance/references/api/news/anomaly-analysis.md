# 日期范围异动解读

[业务导航](README.md)

- 响应为 `{ code, message, request_id, data }`；业务结果通过 code 表达。已处理业务错误返回 HTTP 200，接入限流也可能返回 HTTP 429。
- 带 `_ms` 的时间字段为 Unix 毫秒时间戳；日期为 `yyyy-MM-dd`。其它时间字段详见返回字段说明。
- 可空字段保留 null；长整数内容标识使用字符串，游标原样回传。
- `thscode` 为项目统一的完整同花顺代码（例如 `300033.SZ`），可通过标的检索取得；未知代码或格式不符返回 `1002`。
- `begin_date` 晚于 `end_date` 返回 `1004`；日期格式非法返回 `1002`。

```text
GET /api/news/anomaly/analysis
```

按日期区间查询异动解读，可用 `thscode` 限定单只标的；省略 `thscode` 表示查询全量。四个时间字段（`create_time`、`last_anomaly_time`、`first_publish_time`、`tag_code_update_time`）均为 Unix 毫秒时间戳。查询较长区间时，可按 1 至 3 天分段，便于整理结果。

## 请求参数

| 参数 | 类型 | 必需 | 默认值 | 说明 |
|---|---|---|---|---|
| `begin_date` | string | 是 | — | 开始日期，格式 yyyy-MM-dd。建议与 `end_date` 相距 1 至 3 天。 |
| `end_date` | string | 是 | — | 结束日期，格式 yyyy-MM-dd。 |
| `thscode` | string | 否 | — | 完整同花顺代码，例如 `300033.SZ`；可通过标的检索取得，省略查询全量。 |

## 请求示例

以下命令查询全市场 3 天窗口的异动解读；加 `thscode` 可限定单只标的。

```bash
curl 'https://fuyao.aicubes.cn/api/news/anomaly/analysis?begin_date=2026-12-03&end_date=2026-12-05' \
  -H 'X-api-key: <your-api-key>'
```

以下响应节选展示一条异动解读；请求标识按次返回。

## 响应示例

```json
{
  "code": 0,
  "message": "success",
  "request_id": "request-id",
  "data": {
    "items": [
      {
        "analysis_id": "22017513",
        "domain": "FUTURES",
        "analysis_content": "1、AI算力需求预期，据上海金属网12月2日报道，人工智能股票延续复苏态势，锡市得到提振继续上行；据2026年12月2日异动解读援引市场分析，AI与半导体产业需求爆发式增长，从终端传导至上游锡焊料环节，显著强化了锡的刚需放量逻辑，AI服务器、数据中心建设正迎来爆发式增长，直接带动高端PCB和先进封装用锡焊料需求扩容；中信期货认为，AI与半导体需求扩张是锡价中长期上行的核心驱动\n2、低库存，据上海有色12月2日报道，锡价由于两市显性库存接近低位区，且价格在整数关下方的跌势相当充分，盘面情绪领先于铜，两市周K线转阳；据同花顺iFinD数据，12月2日LME锡库存录得3475吨，较均值减少41.86%，最近一周累计减少330吨、降幅8.67%；11月27日沪锡期货库存录得3038吨，较上一交易日减少566吨\n3、矿端供应偏紧，据华闻期货研究所12月2日报告，10月我国锡矿砂及精矿进口量为18095吨，环比减少16.24%，其中自缅甸进口4738吨，环比减少13.96%，矿端约束仍存；锡精矿加工费10月下旬开始再次转跌且跌势快，部分中小炼厂开工承压，11月27日当周云南、江西两地精炼锡合计开工率为61.36%，环比下降0.19个百分点",
        "key_word_list": [
          "AI算力需求预期",
          "低库存",
          "矿端供应偏紧"
        ],
        "anomaly_type": null,
        "tag_code": "SHARP_RISE",
        "tag_name": "大涨",
        "link_url": "https://flow.10jqka.com.cn/app/anomaly_analysis/?marketId=65&thsHqCode=sn9999&date=2026-12-03",
        "create_time": 1796218442659,
        "last_anomaly_time": 1796218440051,
        "first_publish_time": 1796222223390,
        "tag_code_update_time": 1796218442659
      }
    ],
    "was_truncated": false
  }
}
```

## 返回字段

`data` 及其嵌套字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `items` | array | 异动解读列表。 |
| `items[].analysis_id` | string | 异动解读 ID，可作为业务方幂等键使用。 |
| `items[].domain` | string 或 null | 域。 |
| `items[].analysis_content` | string 或 null | 解读内容。 |
| `items[].key_word_list` | array 或 null | 关键词列表。 |
| `items[].anomaly_type` | string 或 null | 异动类型。 |
| `items[].tag_code` | string 或 null | 标签编码。 |
| `items[].tag_name` | string 或 null | 标签名称。 |
| `items[].link_url` | string | 相关内容链接地址（结果页地址）。 |
| `items[].create_time` | integer 或 null | 异动解读发生时间，Unix 毫秒时间戳。 |
| `items[].last_anomaly_time` | integer 或 null | 最后一次异动时间，Unix 毫秒时间戳。 |
| `items[].first_publish_time` | integer 或 null | 第一次进行解读的时间，Unix 毫秒时间戳。 |
| `items[].tag_code_update_time` | integer 或 null | 标签编码变更时间，Unix 毫秒时间戳。 |
| `was_truncated` | boolean | 响应数据是否被截断；true 表示结果已截断。 |
