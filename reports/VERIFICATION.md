# 验证报告（canuds）

生成时间：2026-12-11（UTC+8 沙箱）。复现：`bash scripts/verify.sh`
（或 `python3 tools/verify.py`；`SKIP_LARGE=1` 跳过 300 MB 压测）。

## 环境

- OS：Linux 7.0.0-44-generic x86_64（容器沙箱，12 CPU / 15 GiB）
- Python：CPython 3.11.2（运行时仅用标准库；Docker 目标镜像 `python:3.12-alpine`）
- 沙箱内**没有 docker CLI / daemon socket**，因此未在本机执行
  `docker compose build/up`；已用与容器 `CMD` 完全相同的入口
  `python -m canuds serve --host 0.0.0.0 --port 8080` 做端到端验证，
  并用 YAML 解析器校验 `docker-compose.yml` 结构。交付环境具备 Docker 时
  执行 `docker compose up --build` 即可。

## 结果总览：314 项断言全部通过，0 失败

完整日志：[`verify-full-314.log`](./verify-full-314.log)
（含每条 PASS；结尾 `RESULT: 314 passed, 0 failed`）。
单元测试：[`unittest.txt`](./unittest.txt)（22 tests OK）。

| 验证层 | 内容 | 结果 |
| --- | --- | --- |
| 单元测试 `tests/test_engine.py` | 行格式、SF/FF/CF、序号跳变、缺 FF、长度不符、FC 忽略、50 ms/0x78+5 s 超时、功能寻址 8 槽、交错多帧、损坏隔离、JSONL 流 | 22/22 通过 |
| 金标准回归 | 8 份样本（3 合法 + 5 坏样本）的 CLI 输出与签入 `*.expected.json` 深比较 | 8/8 一致 |
| 人工语义神谕 `samples/expectations.json` | 300+ 条精确断言：行号、状态、ECU、服务号、hex、NRC、时延、解码值、损坏原因/序号 | 全部通过 |
| HTTP API | 启动 `/healthz`；multipart 上传 35 行主会话（25 行结果）；raw 上传 `seq_gap.log`（L6 sequence_gap + 后续恢复）；multipart `bad_lines.log`（L3–L6）；`?format=jsonl`；未知路由 404；`Expect: 100-continue` | 10/10 通过 |
| 300 MB 内存压测 | 生成 300,021,016 B / 6,522,196 行 / 2,508,538 周期日志，`--jsonl` 流式解析 | 见下 |

## 300 MB / 64 MiB 硬性指标（最终代码）

```
generated 300.0 MB, 6522196 lines, 2508538 cycles in 21.06s
parse elapsed 178.5s  peak RSS 22.1 MiB (limit 64 MiB)
rows=2508538 answered=2508538 bad=0 corr=0
PASS peak RSS <= 64 MiB (actual 22.1 MiB)
PASS large log row count == generated cycles
PASS large log parses without corruption/bad lines
```

- 峰值常驻内存以进程自身 `resource.getrusage(RUSAGE_SELF).ru_maxrss`
  （Linux 单位 KiB）为准，**22.1 MiB ≤ 64 MiB**，余量约 3 倍；
  解析中 `ps` 采样 RSS 稳定在 ~14 MiB（当前驻留），高水位来自解释器与
  瞬时对象。
- 20 MB 对照：438,362 行 / 168,601 周期，解析 ~12 s，峰值 21.8 MiB。
- HTTP 服务路径规模验证：用 20 MB 日志 raw 上传 `/api/parse`，
  13.0 s 返回 205,359,757 B JSON（168,601 行），服务进程解析后
  RSS 23.8 MiB，日志无 traceback。

## 故障隔离证据（坏样本）

- `bad/seq_gap.log`：L6 CF 序号 3 ≠ 期望 2 → 仅该报文
  `sequence_gap`（line=6, line_start=4）；其后 L8–L11 的 `7EA`/`7E8`
  交换仍正确配对（`R0003-E2=41056E`、`R0004-E0=410D3C`）。
- `bad/missing_ff.log`：L3 孤儿 CF → `missing_first_frame@L3`，L4 合并
  吸收；L5–L6 同一 `7E8` 通道恢复。
- `bad/length_mismatch.log`：L4 FF 声明 20、仅重组 13 字节 → EOF
  `length_mismatch`（L4–L5，declared=20），`R0002-E5` 标 corrupt；
  L6–L7 `7EA` 正常。
- `bad/bad_lines.log`：L3/L4/L5/L6 四类坏行全部带行号上报，两条合法
  交换正常。
- `bad/truncated_tail.log`：无换行的奇数 hex 尾行 L6 → `bad_hex_payload`，
  同时残缺多帧 → `length_mismatch`（L4–L5）；`R0002-E1=corrupt`。

## 复现实验命令

```bash
python3 tools/build_fixtures.py     # 重新生成 samples/ 下日志与 manifest
python3 -m unittest discover -s tests
python3 tools/verify.py             # 完整五段（含 300 MB，约 3 分钟）
SKIP_LARGE=1 python3 tools/verify.py
docker compose up --build           # 交付环境中启动 API :8080
curl -sS -F file=@samples/valid/obd_session.log http://127.0.0.1:8080/api/parse | jq .summary
```

## 收尾复验（最终代码状态）

- 在 314 项全量运行之后，仅新增了 `Expect: 100-continue` 即时应答
  （`canuds/api.py`）与 `python -m canuds selftest` 的包发现修复
  （`tests/__init__.py`、`cli.py`）；解析/配对引擎未再变动。
- 对最终代码重跑 `SKIP_LARGE=1 python3 tools/verify.py`：
  **310 passed, 0 failed**（含全部 10 项 API 冒烟，覆盖新 `Expect` 调用路径）。
- 另用 curl 带 `Expect: 100-continue` 分别验证 multipart 与 raw 上传均 200；
  `python3 -m canuds selftest` 与 `python3 -m unittest discover -s tests`
  均为 22 tests OK；按 Docker `CMD` 形式 `serve --host 0.0.0.0` 启动并
  `GET /healthz` 通过，SIGTERM 优雅退出。
