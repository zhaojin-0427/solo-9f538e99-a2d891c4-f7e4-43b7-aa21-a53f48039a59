# 样本与参考结果

本目录随交付提供**合法日志、参考结果和坏样本**，全部由 `tools/build_fixtures.py`
确定性生成（固定时间基 `1733875200.0`，可重复）。重新生成：

```bash
python3 tools/build_fixtures.py
```

每个 `*.log` 旁边都有同名 `*.expected.json`，是解析服务/CLI 的标准信封输出
（回归快照）；`expectations.json` 是独立于实现的**人工语义断言**，由
`tools/verify.py` 逐条核对（行号、状态、服务号、十六进制数据、NRC、时延）。
`manifest.json` 记录每个关键帧所在的 1-based 物理行号。

## 合法日志 `valid/`

| 文件 | 格式 | 覆盖场景 |
| --- | --- | --- |
| `obd_session.log` | `candump -L`：`(epoch) can0 ID#HEX` | 35 行的完整会话：物理单帧/多帧、功能寻址 8 槽位扇出、`0x78` 挂起后 1.2 s 最终应答、`0x78` 后 5 s 超时、两台 ECU 多帧应答帧级交错、多帧**请求** + 流控帧 `30`、否定码 `7F 03 11`、静默 ECU 超时、作用域外形如 `0x123` 与 29 位 `0x18DAF110` 的流量 |
| `plain_candump_spaced.log` | 原生 `candump` 空格格式 `can0 7E0 [8] 02 ...`，**无时间戳** | 格式兼容；无时间戳时使用每行 1 ms 的确定性虚拟时钟 |
| `datetime_prefix.log` | `2024-12-11 00:00:00.000000 can0 7E0#...` | 墙钟时间戳前缀兼容 |

`obd_session.log` 的参考结论（详见 `obd_session.expected.json`）：

- 11 条 well-formed 请求（2 条功能寻址、9 条物理寻址）→ 25 个
  “请求 × ECU”结果行（功能请求各展开为 0x7E8..0x7EF 共 8 个槽位）；
- 11 行 `answered`（含 1 条确定否定码 `7F 03 11`、1 条经 `0x78` 延长后成功
  的功能寻址应答），14 行 `timeout`；
- 2 个 `0x78` 挂起指示；0 损坏、0 坏行、0 错配。

关键配对：

- `R0002-E1`（L3 请求 09 02）↔ L4–L6 的 `7E9` 多帧 VIN
  `490201 314847424834314A584D4E313039313836`；
- `R0004-E5` / `R0005-E6`：L12–L19 中 `7ED` 与 `7EE` 的 FF/CF 交错，
  仍按 CAN ID 正确重组出 DID `F190` 的 VIN 与 DID `F187` 的零件号；
- `R0010-E6`：L27–L30 是 `7E6` 上的多帧写请求 `2E F1 90 <VIN>`，
  L28 的 `7EE#30...` 流控帧被忽略，L31 收到肯定应答 `6E F1 90`；
- `R0003-E3`：L9 收到 `7F 01 78`（20 ms），L11（3.2 s）才给最终数据，
  按“0x78 后延 5 秒”判定在时限内；
- `R0009-E2`：L26 的 `7F 01 78` 后再无最终应答，延长截止 13.02 s，
  由 L34（13.10 s）的帧驱动扫描判超时。

## 坏样本 `bad/`

| 文件 | 注入故障 | 期望的损坏记录 | 隔离验证 |
| --- | --- | --- | --- |
| `seq_gap.log` | L4 FF 声明 20 字节，L5 CF SN=1 正确，**L6 CF SN 跳为 3**（应为 2），L7 是被吸收的后续 CF | `sequence_gap`，主行 **L6**，起点 L4，`expected=2 actual=3`（`seq_gap.expected.json`） | L1–L2 与 L8–L11 的其他 ECU/同 ECU 后续交换全部正常配对（`R0003-E2`、`R0004-E0`） |
| `missing_ff.log` | L3 出现无 FF 的 CF（SN=1），L4 继续孤儿 CF | `missing_first_frame` @ **L3**（孤儿运行合并为一条） | L5–L6 同一 `7E8` 通道的新 SF 交换恢复；L7–L8 `7E9` 正常 |
| `length_mismatch.log` | L4 FF 声明 20，L5 只有 CF1（共 13 字节）后流中出现别的请求，EOF 仍未补齐 | `length_mismatch` @ **L5**，`line_start=4`，`declared_length=20`，实收 13 | L6–L7 `7EA` 的交换照常出结果；损坏的 `R0002-E5` 行带同一损坏引用 |
| `bad_lines.log` | L3 纯文本、L4/L5 奇数位 hex、L6 声明 DLC=8 但只有 3 字节 | `bad_lines`：L3 `unrecognized_line`、L4/L5 `bad_hex_payload`、L6 `dlc_length_mismatch` | L1–L2 与 L7–L8 两条合法交换不受影响 |
| `truncated_tail.log` | 末行 L6 是被截断的奇数 hex 尾行且**无换行**；同时 L4–L5 的多帧传输缺 CF2 | L6 `bad_hex_payload`；另一条 `length_mismatch`（L4–L5，声明 20 实收 13） | L1–L2 正常；`R0002-E1` 标 `corrupt` |

## 300 MB 压测日志

`tools/make_large_log.py` 按需生成（默认 300 MB，输出到
`$SOLO_CHECK_OUTPUT_DIR/large_candump_300mb.log`）。一次完整实测生成
300,021,016 字节、6,522,196 行、2,508,538 个物理交换（约 30% 为多帧
应答）。`tools/verify.py` 用 `--jsonl` 流式解析并读取进程峰值 RSS
（`ru_maxrss`），断言 ≤ 64 MiB（最终代码实测峰值 **22.1 MiB**，
178.5 s），且结果行数与生成周期数完全一致、无损坏/坏行/错配；20 MB
对照运行约 12 s、峰值 21.8 MiB，经 HTTP API 上传 20 MB 时服务进程
RSS 约 23.8 MiB。
