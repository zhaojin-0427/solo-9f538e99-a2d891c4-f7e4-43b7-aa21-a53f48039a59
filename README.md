# canuds — CAN candump → ISO-TP 重组 → UDS 请求/应答配对解析服务

售后技师的 CAN 总线 `candump` 日志里，多台 ECU 的多帧应答交错，还夹杂坏帧与
残缺尾行。本项目提供一个**零第三方依赖**（仅 Python 3.11+ 标准库）的流式
解析 API 与 CLI：

- 按 OBD 11 位地址识别方向：功能寻址 `0x7DF`，物理请求 `0x7E0–0x7E7`，
  应答 `0x7E8–0x7EF`（ECU 索引 `k = CAN_ID - 0x7E8`）；
- 流式重组 ISO 15765-2（SF / FF+CF / FC 忽略），交错多帧按 CAN ID 各自
  维护状态机；
- 把 UDS 请求与应答按 ECU FIFO 配对，逐条返回请求时刻、ECU、服务号、
  肯定应答数据或否定码（含 NRC 名称与常见 OBD PID/UDS DID 解码）；
- 时限：首个应答 **50 ms**；收到 `7F .. 78`（responsePending，**不算最终
  应答**）后延长到该帧时刻 + **5 s**，多个 `0x78` 逐次续期；
- 一条功能寻址请求展开为 8 个 ECU 槽位（`0x7E8..0x7EF`），多台 ECU 的应答
  各成一行，静默 ECU 列 `timeout`；物理请求对应唯一 ECU；
- 续帧序号跳变、缺首帧、长度声明不符、坏行、截断：只把**涉及的那条报文**
  标为 `corrupt` 并给出 1-based 行号/行区间/原因，状态机立即进入丢弃模式，
  后续报文从新 SF/FF 重新开始，**不会错配到前一条请求**；其他 ECU 照常出结果；
- 300 MB 日志逐行流式处理，结果也流式写出，常驻内存实测约 **22 MiB**
  （限制 64 MiB，见下文“验证”）；
- 服务可通过 **Docker Compose** 一键启动。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐交付方式）

```bash
docker compose up --build          # 启动 API，监听 0.0.0.0:8080
# 健康检查
curl -sS http://127.0.0.1:8080/healthz
# 上传随仓合法日志
curl -sS -F file=@samples/valid/obd_session.log \
     http://127.0.0.1:8080/api/parse -o result.json
python3 -m json.tool result.json | less
```

也可以直接用镜像跑 CLI：

```bash
docker run --rm -v "$PWD/samples:/data:ro" canuds-api:1.0.0 \
  python -m canuds parse /data/valid/obd_session.log --pretty
```

> 本环境未安装 Docker，镜像构建与 Compose 启动未在沙箱内执行；服务本身已用
> 原生 `python3 -m canuds serve` 完整验证（等价入口、同一代码路径）。

### 方式 B：本机直接运行（无需安装依赖）

```bash
python3 -m canuds serve --host 0.0.0.0 --port 8080
python3 -m canuds parse samples/valid/obd_session.log --pretty
python3 -m canuds parse big.log --jsonl -o big.jsonl --stats
python3 tools/verify.sh            # 全量自检（含 300 MB / 64 MiB）
```

Python ≥ 3.11。仓库不含任何第三方包。

---

## 2. HTTP API 契约

### `GET /healthz`

```json
{"status":"ok","service":"canuds","version":"1.0.0","schema":"canuds-parse/v1"}
```

### `POST /api/parse`（别名 `/parse`、`/v1/parse`、`/api/v1/parse`、`/upload`、`/api/upload`）

三种上传编码都支持，大文件一律先流式落临时文件再逐行解析：

1. `multipart/form-data`，文件字段名任意（优先 `file`/`log`/`upload`，或任何
   带 `filename=` 的 part）：
   ```bash
   curl -sS -F file=@capture.log http://host:8080/api/parse
   ```
2. 原始请求体（`Content-Type: application/octet-stream` 或 `text/*`）：
   ```bash
   curl -sS --data-binary @capture.log \
        -H 'Content-Type: application/octet-stream' \
        http://host:8080/api/parse
   ```
3. `application/json`，小日志：`{"log": "<文本>"}` / `{"content": ...}` /
   `{"log_b64": "<base64>"}`（上限 64 MB，大日志请用前两种）。

查询参数（均可省略）：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `first_timeout_ms` | `50` | 首个应答时限 |
| `pending_extend_ms` | `5000` | 每个 `0x78` 后的延长时限 |
| `virtual_dt_ms` | `1` | 日志完全没有时间戳时，每行推进的虚拟时钟 |
| `format` | `json` | `jsonl` 时返回逐行 JSON 记录流 |

成功响应 `200`，`Content-Type: application/json`（或
`application/x-ndjson`），响应体为流式 `canuds-parse/v1` 信封；坏行/损坏
不会导致 HTTP 失败，而是体现在 `bad_lines` / `corrupt_messages` 中。
上传本身无法解析（如 multipart 缺 boundary）返回 `400 {"error":"upload_failed"}`；
未知路径 `404`。

### 响应信封

```json
{
  "schema": "canuds-parse/v1",
  "generator": "canuds/1.0.0",
  "options": { "first_timeout_ms": 50.0, "pending_extend_ms": 5000.0,
                "functional_ecu_count": 8, "virtual_dt_ms": 1.0 },
  "results": [ /* 每个“请求 × ECU”一行，见下 */ ],
  "corrupt_messages": [ /* ISO-TP/帧级损坏记录 */ ],
  "bad_lines": [ /* 无法解码的物理行 */ ],
  "unmatched_responses": [ /* 找不到在途请求的应答（含超时后迟到） */ ],
  "summary": { /* 计数与统计 */ }
}
```

### `results[]` 行字段（核心交付）

```json
{
  "result_id": "R0003-E3",
  "request_seq": 3,
  "request_line": 7,
  "request_time": "1733875200.000000",
  "request_time_sec": 1733875200.0,
  "request_can_id": "0x7DF",
  "addressing": "functional",          // functional | physical
  "ecu_index": 3,                        // 0..7
  "ecu": "0x7EB",
  "ecu_id": "7EB",
  "ecu_name": "ECU_7EB",
  "service": "01",                      // 请求 SID（两位 hex）
  "service_name": "OBD_MODE_01_CURRENT_POWERTRAIN_DATA",
  "request_uds_hex": "020100",           // 重组后的 UDS 请求（已去 PCI/填充）
  "request_decoded": { "subfunction": "0x00", "pid": "00" },
  "status": "answered",                 // answered | timeout | corrupt
  "timing": {
    "request_time_sec": 1733875200.0,
    "first_response_latency_ms": 20.0, // 首个应答 PDU（可能是 0x78）距请求
    "final_response_latency_ms": 1200.0,// 最终应答首帧距请求
    "first_deadline_ms": 50.0,
    "pending_count": 1,
    "last_pending_time_sec": 1733875202.02,
    "extended_deadline_ms": 5000.0,
    "applicable_deadline_sec": 1733875207.02,
    "within_limit": true
  },
  "pending_responses": [
    { "line": 9, "line_end": 9, "time": "1733875202.020000",
      "time_sec": 1733875202.02, "uds_hex": "7F0178",
      "nrc": "78", "nrc_name": "requestCorrectlyReceivedResponsePending" }
  ],
  "response": {
    "can_id": "0x7EB", "line_start": 11, "line_end": 11,
    "time": "1733875203.200000", "time_sec": 1733875203.2,
    "frame_count": 1,
    "uds_hex": "410018000000",
    "kind": "positive",                  // positive | negative | pending
    "positive": true,
    "response_sid": "41",
    "service": "01",
    "data_hex": "0018000000",
    "nrc": null, "nrc_name": null,
    "decoded": { "pid": "00",
                 "pid_decoded": {"name":"supported_pids_bitmap","value":"18000000","unit":"bitmap"} }
  },
  "timeout": null,                       // status=timeout 时的原因/截止信息
  "corruption": null                     // status=corrupt 时的损坏记录
}
```

否定应答示例（`R0007-E0`）：`response.kind="negative"`、
`response.nrc="11"`、`response.nrc_name="serviceNotSupported"`、
`response.uds_hex="7F0311"`。`0x78` 不会出现在 `response` 中作为最终答案，
而是进入 `pending_responses` 并续期。

`timeout` 对象：

```json
{ "reason": "no_response",               // 无任何应答
  // 或 "no_final_response_after_pending"（只收到过 0x78）
  "first_timeout_ms": 50.0, "pending_extend_ms": 5000.0,
  "deadline_sec": 1733875200.05,
  "observed_until_sec": 1733875201.0,
  "pending_count": 0 }
```

`corrupt_messages[]` / 行内 `corruption` 的原因码：

| reason | 含义 | 关键行字段 |
| --- | --- | --- |
| `sequence_gap` | CF 序号跳变/重复 | `line`（出错 CF）、`line_start`（FF 行）、`expected_sequence`、`actual_sequence` |
| `missing_first_frame` | 有 CF 但无 FF（孤儿 CF 运行合并为一条） | `line`、`actual_sequence` |
| `length_declaration` | FF 长度声明非法（如 ≤7、转义长度缺失/越界） | `declared_length` |
| `length_mismatch` | EOF/新首帧时重组字节数与声明不符 | `line_start`/`line_end`、`declared_length` |
| `truncated` | SF 声明长度超出实际帧字节 | `declared_length` |
| `bad_frame` | 空帧/未知 PCI 类型 | `line` |
| `superseded` | 未完成传输被新 SF/FF 取代 | `line_start`/`line_end` |
| `bad_uds_message` | 重组成功但载荷为空（防御性） | `line_start`/`line_end` |

`bad_lines[]` 原因码：`unrecognized_line`、`bad_hex_payload`（奇数位或非
hex）、`bad_byte_list`、`dlc_length_mismatch`（`[DLC]` 与字节数不符）；
空行与 `#`/`//`/`;` 开头的注释行不计入坏行。

`summary` 提供全部计数：`lines_total`、`bad_lines`、`frames_total`、
`frames_in_scope/out_of_scope`、`request_messages`、`response_messages`、
`requests_total`、`functional/physical_requests`、`result_rows`、
`answered`、`timeout`、`corrupt`、`pending_indicators_0x78`、
`corrupt_messages`、`unmatched_responses`。

`?format=jsonl` 时每行一条记录：`{"type":"result","row":{...}}`、
`{"type":"corrupt_message","record":{...}}`、`{"type":"bad_line",...}`、
`{"type":"unmatched_response",...}`，最后一条
`{"type":"summary","summary":{...}}`，且此模式不保留任何异常列表，内存最省。

---

## 3. 解析与配对语义（实现要点）

1. **行解析**（`canuds/candump.py`）：逐行流式，兼容 `candump -L` 的
   `(epoch) iface ID#HEX`、原生 `can0 7E0 [8] 02 ..`、裸 `ID#HEX`、
   `[秒]`/`(秒)` 前缀与 `YYYY-MM-DD HH:MM:SS.ffffff` 墙钟前缀；行号为
   含空行/注释在内的 1-based 物理行号，末行无换行也会被读取。
2. **ISO-TP**（`canuds/isotp.py`）：每个 CAN ID 独立状态；SF 按 PCI 长度
   取载荷并丢弃填充；FF 支持 12 位长度与 `FF_DL=0` 的 4 字节转义；CF 序号
   从 1 起按 mod 16 校验；按声明长度截断最后一个 CF 的填充。FC（PCI=3）
   直接忽略。出错的传输进入 `bad` 丢弃态，吸收同传输后续 CF，直到下一
   SF/FF；EOF 时仍未完成的健康组装报 `length_mismatch`。
3. **配对**（`canuds/engine.py`）：请求消息重组完成才建请求组（损坏的请求
   不产生请求，因此其后续应答不会被错配）。每个 ECU 维护 FIFO 在途槽位；
   响应按“正在组装的槽位 → 最老在途槽位”匹配。截止时间在**处理每行之前**
   先扫描：超时槽位立即结算并出队，所以迟到的响应不会挂到已超时请求上，
   而进入 `unmatched_responses`（带 `pairing_hint` 指向上一条超时请求）。
   结果组严格按请求首帧行序通过 sink 流式输出；功能请求的 8 个槽位全部
   结算后成组发出。
4. **超时规则**：`deadline = 请求首帧时刻 + 50 ms`；收到 `7F SID 78`
   （该 PDU 本身是完整 SF）后 `deadline = 0x78 时刻 + 5 s`，并记录到
   `pending_responses`；其他肯定/否定应答均为最终。多帧应答只要其首帧
   （FF）在窗口内开始组装，后续 CF 不再受 50 ms 限制，完整性由 ISO-TP
   状态机/损坏记录保证。日志无时间戳时用每行 1 ms 的虚拟时钟（可配置）。
5. **功能寻址策略**：`0x7DF` 请求对 `0x7E8..0x7EF` 八个固定响应地址各建
   一个槽位；有应答的出 `answered`（或 `corrupt`），无应答的出 `timeout`。
   这样“一条功能请求配多台 ECU 应答”和“超时无应答也要列出”都可直接
   逐条消费；若只关心实际出现的 ECU，按 `status`/`ecu` 过滤即可。
6. **解码**（`canuds/uds.py`）：服务号/ NRC 名称表覆盖常见 OBD 模式
   `01–0A` 与 UDS `10/11/14/19/22/27/2E/31/34–37/3E/85` 等；肯定应答
   自动识别 `SID+0x40`，并解码 mode 01 常用 PID（转速、车速、水温、负荷、
   油量、电压等）、mode 09 的 VIN、UDS DID `F190` 的 VIN 与 `F187` 等
   可打印 DID 文本。

---

## 4. 内存与 300 MB 日志

- 文件按行迭代（`open(...)` + `enumerate`），任何时刻只保留当前行、每个
  CAN ID 至多一个 ≤4095 字节的重组缓冲、每 ECU 少量在途槽位；
- 结果行在请求组结算时经 `row_sink` 立即序列化写出，引擎不保存结果集；
  CLI 默认输出流式 JSON 信封，`--jsonl` 还会流式输出异常记录且不保留列表；
- HTTP 上传先分块 spool 到临时文件（multipart 用 `read1` 滚动扫描边界，
  不整包读入内存），再走同一流式管线；
- 实测（CPython 3.11，Linux，`tools/verify.py` 第 5 节，最终代码）：
  300,021,016 字节、6,522,196 行、2,508,538 个请求周期的日志，
  `--jsonl` 流式解析 178.5 s，解析进程峰值 RSS（`ru_maxrss`）
  **22.1 MiB**，远低于 64 MiB 上限；2,508,538 行结果与生成周期数逐一相等，
  0 损坏 / 0 坏行 / 0 错配。20 MB 对照运行约 12 s、峰值 21.8 MiB；
  经 HTTP API 原始上传 20 MB（产出 205 MB JSON）时服务进程 RSS 约
  23.8 MiB。完整自检共 314 项断言全部通过（含 22 个单元测试、8 份
  金标准深比较、`samples/expectations.json` 语义断言与 API 冒烟）。

---

## 5. 自检与复现

```bash
python3 -m unittest discover -s tests -p 'test_*.py'   # 22 个单元测试
python3 tools/verify.py                                # 全部检查
SKIP_LARGE=1 python3 tools/verify.py                   # 跳过 300MB
LARGE_BYTES=20000000 SKIP_API=1 python3 tools/verify.py# 快速压测
bash scripts/verify.sh                                 # 重建样本并全量自检
```

`tools/verify.py` 做五件事：① 单元测试；② 8 个样本与签入的
`*.expected.json` 深比较；③ `samples/expectations.json` 人工语义断言
（300+ 项，含精确行号/hex/时延）；④ 拉起 `canuds serve` 跑 multipart/raw/
JSONL/404；⑤ 生成 300 MB 日志并校验 RSS ≤ 64 MiB、结果行数 == 生成周期数、
无损坏/坏行/错配。

目录：

```
canuds/            解析包（candump / isotp / uds / engine / report / api / cli）
tests/test_engine.py   22 个 unittest
samples/           合法日志 + expected 参考结果 + 坏样本 + expectations 神谕
tools/             build_fixtures.py（造样本）、make_large_log.py（压测）、verify.py
scripts/verify.sh  一键自检
Dockerfile         python:3.12-alpine，非 root，带 HEALTHCHECK
docker-compose.yml Compose 启动 API（8080）
```

## 6. 已知边界

- 面向经典 CAN 8 字节帧与 OBD 11 位地址；CAN FD 更长 payload 与 29 位
  诊断地址（如 `0x18DAF110`）会被识别为帧但不进入本任务的 11 位配对范围
  （计入 `frames_out_of_scope`）。ISO-TP 仍支持 12 位长度与转义长度。
- 日志不带任何时间戳时，超时只能按虚拟行时钟判定；真实 50 ms/5 s 语义请
  使用带时间戳的 `candump -L` 或等价日志（随仓主样本即此格式）。
- 同一 ECU 存在真正重叠的在途请求（不符合“一问一答”的诊断会话习惯）时，
  按 FIFO 确定性配对；离线日志无法还原更复杂的事务标识。
