# 调度录音归档台（Ogg Opus 边录边传 · 校验即归档）

调度台对讲终端把每通通话编码为一条 **Ogg Opus** 流，用一次持续的分块上传推送
（可能长达数小时）。本服务在上传进行中就按页校验、按 **48 kHz 扣除 OpusHead
pre-skip** 计算“已校验部分”的时长，页面可从头播放/下载该部分；上传中断或遇到
坏页时，把坏页之前已校验的页原样保留并补一个带正确 CRC 的 **EOS 结束页**，
作为一份可直接播放的完整录音存档，同时保留与上传字节完全一致的原始流并标出
中止原因与字节偏移。强停重启后已校验内容仍可收听，重启前未结束的上传按中止处理。

- 后端：**仅 Python 3.11 标准库**（`http.server` 多线程 + 流式 Ogg 解析），零第三方依赖
- 前端：原生 HTML/CSS/JS 单页，无构建步骤
- 部署：`docker compose up --build` 即可

---

## 快速开始

### 方式一：Docker Compose（推荐）

```bash
docker compose up --build -d
# 或前台运行查看日志
docker compose up --build
```

- 网页地址：<http://localhost:8000/>
- 兼容地址：<http://localhost:8080/>（应用在容器内同时监听 8000 与 8080，compose 分别发布）
- 健康检查：`GET /api/health`（另支持 `/health`、`/healthz` 别名）
- 数据持久化到宿主机 `./data`（`./data/calls/<call_id>/`），容器重建/重启不丢。

### 方式二：直接用 Python 运行（开发/自测）

```bash
python3 -m app.server                      # 默认 0.0.0.0:8000，数据目录 ./data
python3 -m app.server --port 18000 --data-dir /tmp/archive-data
# 也可用环境变量：HOST / PORT / ARCHIVE_DATA_DIR / WEB_DIR
```

然后打开 <http://localhost:8000/>。

### 终端推送示例

```bash
# 1) 创建通话，得到 call_id
curl -X POST http://localhost:8000/api/calls \
  -H 'Content-Type: application/json' \
  -d '{"title":"3号调度台 · 09:00 早班"}'

# 2) 一次持续上传整段 Ogg Opus（Content-Length 与 Transfer-Encoding: chunked 都支持）
curl -X POST --data-binary @call.ogg \
  http://localhost:8000/api/calls/<call_id>/stream

# 或分块追加（终端“分块上传”语义），最后显式收尾
curl -X POST --data-binary @chunk-000.bin \
  http://localhost:8000/api/calls/<call_id>/chunks
curl -X POST --data-binary @chunk-001.bin \
  http://localhost:8000/api/calls/<call_id>/chunks
curl -X POST http://localhost:8000/api/calls/<call_id>/complete
```

随仓库附带一个终端模拟/故障注入工具（生成/准备好一个真实 `.ogg` 后即可使用）：

```bash
python3 scripts/simulate_push.py --file test.ogg --mode chunks \
    --chunk-size 16384 --interval 0.2          # 页面上可看到时长逐页增长
python3 scripts/simulate_push.py --file test.ogg --mode stream --http-chunked
python3 scripts/simulate_push.py --file test.ogg --fault crc   # crc/magic/version/seq/serial/disconnect
```

---

## 网页功能

- **通话列表**：状态徽标（上传中 / 已完整归档 / 已中止·前缀已归档 / 整份不收）、
  已校验时长、字节数、中止原因摘要，每秒自动刷新。
- **新建通话**：可填标题与自定义通话编号（字母/数字/`-_.`，≤64）。
- **实时指标**：
  - 已校验时长 `mm:ss.t`（公式见下）；
  - `granule - pre-skip` 的 PCM 采样位置；
  - 已校验页数与末页序号、已收字节、校验切点偏移、pre-skip、Head/Tags 状态、存档大小与 sha256。
- **试听**：播放器载入的是点击时刻创建的**固定快照**
  （`POST /api/calls/<id>/snapshots` → `/api/snapshots/<sid>/audio`），
  支持 HTTP Range 拖动；上传继续不会改变已加载的播放内容。
- **下载**：
  - “下载已校验部分”指向 `GET /api/calls/<id>/download`，在**请求开始那一刻**
    捕获校验切点，返回最后一个完整包之前的原始页前缀 + 该包所在页（去掉尾部残片）
    + 新合成 EOS 页；
  - 已收尾通话则下载 `archive.ogg`（中止场景即上述前缀+EOS；正常完成即原始完整流）；
  - “下载原始字节（含坏页）”返回 `raw.ogg`，与实际上传字节逐字节一致，供核对。
- **推送面板**：选择本地 `.ogg/.opus` 后可“单次分块上传（整文件流，带进度）”，
  或用“边录边传模拟”按块大小/间隔分段推送，支持“停止并归档”“模拟断网”。
- **原因横幅**：中止/坏页/拒收时醒目展示中文原因、原始报错、**字节偏移（十进制+十六进制+KiB）**、
  以及坏页的期望/实际序号、序列号、CRC 等细节。

---

## 校验与时长规则（与需求逐条对应）

### Ogg 页校验（流式，逐页）

每页（最长 65307 字节）在缓冲到完整页后依次检查，任一失败即判定为**坏页**并停止接收：

| 原因码 | 触发条件 |
| --- | --- |
| `bad_page_crc` | 页 CRC-32（Ogg 多项式 `0x04C11DB7`，CRC 字段先置零）不匹配 |
| `bad_page_magic` | 捕获模式不是 `OggS` |
| `bad_page_version` | 页版本号不是 `0` |
| `bad_page_seq` | 页序号不是上一页序号 +1（跳号/重号） |
| `bad_page_serial` | 页序列号与本流已建立的 serial 不一致 |

### 必要头

- 第一个包必须是 `OpusHead`（解析 version/channels/pre-skip/输入采样率）；
  第二个必要包是 `OpusTags`。
- 直到收尾仍缺 `OpusHead` 或 `OpusTags` 的通话状态为 `rejected`，**整份不收**
  （不生成可播放归档，音频接口返回 409/404）；若坏页发生在必要头齐备之前，同样按拒收处理。

### 已校验时长

依据 RFC 7845 §4.3：

```
PCM 采样位置 = granule_position - pre_skip
已校验时长(秒) = max(0, 最后一个完整包所在页的 granule - OpusHead.pre_skip) / 48000
```

- granule 只取“该页上有完整包完成”的页（RFC 7845 §4：页 granule 即截至该页
  最后一个完整包的采样数；整页被一个未完成包占满时 granule 为 `-1`，不采用）。
- 校验与切点以**完整包**为单位：`valid_offset` = 页内**最后一个完整包**的结束偏移。
  若某页以一个跨页包的分片结尾（末个 lacing 值 255），只有该页内已完整的包计入；
  该页会去掉尾部残片后重建（lacing 表与 CRC 重新计算），再接合成 EOS 页。
  因此：
  - 跨页包收齐之前，下载/试听内容不变；
  - 收齐之后，切点落在该包所在页内最后一个完整包处，快照从此时开始能听到它；
  - 最后一个完整包所在页之前的各页始终按原始字节原样保留。
  真实 Opus muxer（ffmpeg/libopus/opusenc）的页通常在包边界结束，此时
  “最后一个完整包”与“最后一个完整页”一致。

### 归档收尾

- **正常完成**（读到流结束且已见到 EOS 页、两个头齐全）：`archive.ogg` 为 `raw.ogg` 的
  流式拷贝（字节一致，含原始 EOS 页），状态 `completed`。
- **中止 / 坏页 / 断网 / 重启恢复**（头齐全）：
  `archive.ogg = raw 中最后一个完整包之前的页（逐字节原样复制）`
  `+ 最后一个完整包所在页（去掉尾部残片后重建）`
  `+ build_eos_page(serial, 该页序号 + 1, checkpoint_granule)`
  （27 字节空 EOS 页，含正确 CRC；序号连续），状态 `aborted`，记录
  `abort_reason / abort_message / abort_offset / bad_page`。
- 坏页之后以及未收全的残页字节仍保留在 `raw.ogg` 中，页面与 API 标出原因和偏移。
- 归档先写 `archive.ogg.tmp` → fsync → 原子 `os.replace`；`meta.json` 同样原子替换。

### 快照与并发、内存

- 在线试听/下载的“虚拟视图” = 原始前缀 + 重建后的切点页 + 新合成 EOS 页：前缀从
  `raw.ogg` 按 64 KiB 缓冲流式读取，切点页与 EOS 页各不超过一页；切点、切点页字节
  与 EOS 参数在**请求开始时**快照到内存字典（快照本身只有几十字节到一页元数据，
  最多保留 256 个），之后的上传不会改变已捕获的视图。
- 归档收尾只新增 `archive.ogg` 并原子更新 `meta.json`，**从不改写或删除 `raw.ogg`**；
  因此收尾瞬间在途的下载/播放继续读取同一前缀，字节不受影响。
- 每个通话一把 `RLock`；不同通话的上传线程、下载线程、归档线程互不阻塞
  （`ThreadingHTTPServer` + `daemon_threads`）。
- 上传读循环、CRC、页缓冲（≤ 一个页 ~64 KiB）、归档拷贝、下载 Range 输出全部定长缓冲；
  不缓存音频包/整文件。压测：合成 **210 MB / 约 12.3 小时**流，进程峰值 RSS ≈ **22 MB**，
  归档拷贝与 210 MB 下载排空后 RSS 不变。

### 强停重启恢复

- 每收到数据即写入 `raw.ogg`（`O_APPEND` 写系统调用，无用户态缓冲滞留），
  校验状态节流持久化到 `meta.json`（终态强制写）。
- 启动时扫描 `data/calls/*/meta.json`：对仍为 `uploading` 的通话，**重新顺序扫描
  `raw.ogg`**（同一套校验器）重建切点/头/granule：
  - 扫到坏页 → 按对应坏页原因归档/拒收；
  - 扫到完整 EOS 且头齐全 → 补判 `completed` 并生成归档；
  - 否则按 `process_restart` 中止，用已校验前缀 + EOS 生成 `archive.ogg`。
- 已终态但 `archive.ogg` 缺失的，按 meta 中的切点重建。
- 旧版本写出的中止归档若在旧规则下切在了跨页包中间（`meta.json` 中无
  `archive_rule: 2`），启动时会用同一套扫描器重新推导“最后一个完整包”切点并原子重建，
  一次修复后写入 `archive_rule: 2`，之后重启不再重扫。修复过程中 `raw.ogg` 与
  `abort_offset` 均不改动；`archive_bytes / archive_sha256` 始终描述磁盘上的最终文件，
  因此修复中途强停再启动仍自洽。
- 集成测试以 `SIGKILL` 强杀子进程后用同一数据目录重启验证：状态变为
  `aborted/process_restart`，时长恢复，下载归档经 ffmpeg 解码采样数精确吻合。

---

## HTTP API 摘要

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/upload` | 二合一便捷端点：直接接收原始 Ogg 字节并自动建通话（query 可选 `?title=&call_id=`，或 `X-Title` 头），响应即该通话 meta |
| `GET /api/health` | 健康与存储统计 |
| `GET /api/reasons` | 原因码 → 中文标签 |
| `POST /api/calls` | 创建通话，body：`{"title": "...", "call_id": "可选"}` → 201 + meta |
| `GET /api/calls` | 通话摘要列表（新→旧） |
| `GET /api/calls/<id>` | 单个通话完整状态（含时长/偏移/坏页细节） |
| `POST|PUT /api/calls/<id>/stream` | 一次连续上传原始 Ogg 字节（支持 Content-Length / chunked）；结束自动收尾；坏页返回 422 + meta |
| `POST /api/calls/<id>/chunks` | 追加一个原始分块（Content-Length body），返回最新 meta；坏页 422 |
| `POST /api/calls/<id>/complete` | 声明分块推送结束，按是否见到 EOS 判定完成/中止 |
| `POST /api/calls/<id>/abort` | 人工中止并归档已校验前缀 |
| `POST /api/calls/<id>/snapshots` | 为当前可播放位置创建固定快照 → `{snapshot_id, audio_url, download_url, ...}` |
| `GET /api/snapshots/<sid>/audio` | 快照内联播放（支持 `Range`，206/416） |
| `GET /api/snapshots/<sid>/download` | 快照附件下载 |
| `GET /api/calls/<id>/audio` | 最新位置内联播放（每次请求捕获当前切点，支持 Range） |
| `GET /api/calls/<id>/download` | 最新位置附件下载（下载开始时刻的已校验位置） |
| `GET /api/calls/<id>/raw` | 原始上传字节（证据，含坏页/残页） |

媒体响应均为 `Content-Type: audio/ogg`、`Accept-Ranges: bytes`、`Cache-Control: no-store`，
并带 `Access-Control-Allow-Origin: *`；`OPTIONS` 预检放行。

### `meta.json` 关键字段

```json
{
  "id": "20261211191008-017a64",
  "status": "aborted",            // uploading | completed | aborted | rejected
  "serial": 4287550896,
  "pre_skip": 312, "channels": 1, "input_sample_rate": 48000,
  "head_seen": true, "tags_seen": true, "eos_seen": false,
  "page_count": 3, "last_seq": 2,
  "raw_bytes": 15633, "valid_offset": 4870,
  "last_page_offset": 4843, "last_page_seq": 2,
  "last_page_segments_kept": 1, "last_page_segments_total": 2,
  "checkpoint_granule": 48000,
  "duration_seconds": 0.994, "duration_ms": 994,
  "abort_reason": "bad_page_crc",
  "abort_message": "CRC mismatch at page offset 4870: ...",
  "abort_offset": 4870, "bad_offset": 4870,
  "bad_page": {"stored_crc": "0x...", "calculated_crc": "0x...", "seq": 3, "serial": "0x..."},
  "archive_bytes": 4897, "archive_sha256": "...", "archive_rule": 2
}
```

---

## 数据目录

```
data/
└── calls/
    └── <call_id>/
        ├── raw.ogg        # 收到的全部上传字节（追加写，永不改写；含坏页/残页）
        ├── archive.ogg    # 可播放归档：好页前缀 + 合成 EOS（completed 时等于 raw 拷贝）
        └── meta.json      # 状态/校验点/原因/偏移（原子写）
```

Docker Compose 把 `./data` 绑定挂载到容器 `/data`（`ARCHIVE_DATA_DIR=/data`）。

---

## 项目结构

```
app/
  __init__.py
  ogg.py        # Ogg CRC、流式页解析/校验、包扫描、OpusHead 解析、EOS 合成、时长公式
  store.py      # CallStore/CallSession、raw 落盘、meta、归档构建、快照、重启恢复
  server.py     # stdlib HTTP 服务、路由、chunked 解码、Range 流式输出、静态 UI
web/
  index.html    # 归档网页
  styles.css
  app.js
scripts/
  simulate_push.py   # 终端推送/分块/HTTP-chunked/断网/坏页注入模拟
tests/
  test_core.py            # 解析器/逐字节喂入/每个页切点归档 + ffmpeg 解码核对
  test_integration.py     # HTTP 全链路、四类坏页、拒收、Range、并发、SIGKILL 重启
  test_partial_packets.py # 跨页包残片切点、快照不变性、旧归档修复
  test_stress_memory.py   # 200MB/12h 合成流的内存有界性压测
Dockerfile
docker-compose.yml
.dockerignore
```

## 自测

```bash
# 核心 + 归档可播放性（需要 ffmpeg/ffprobe；脚本默认使用 /tmp/tools 下的静态二进制）
python3 tests/test_core.py /path/to/test.ogg
# HTTP 集成（含子进程 SIGKILL 重启）
python3 tests/test_integration.py /path/to/test.ogg
# 跨页包 / 残片切点 / 旧归档修复回归（无需 ffmpeg 或夹具）
python3 tests/test_partial_packets.py
# 内存压测
python3 tests/test_stress_memory.py 200
# 前端可用 node --check web/app.js 做语法检查；
# 已用 Puppeteer + 无头 Chrome 验证：列表/横幅/播放器真实播放推进/下载/UI 模拟全流程。
```

用 ffmpeg 生成任意时长的真实 Opus 夹具：

```bash
ffmpeg -f lavfi -i "sine=frequency=440:sample_rate=48000:duration=3" \
       -c:a libopus -b:a 32k test3s.ogg
```

---

## 设计取舍说明

- 校验/归档的原子单位是 **完整 Ogg 包**。解析器逐页校验 CRC/序号/序列号，同时跟踪
  跨页包的 lacing 拼装；只有当页内出现完整包时才推进切点。真实 Opus 复用流的页通常
  在包边界结束，此时切点就是页边界；对跨页未完成包，切点落在该页内最后一个完整包处，
  残片不进入试听/下载/归档，待包补齐后自动前移。时长采用最后一个完整包所在页的
  granule 并按规范扣 pre-skip（整页被未完成包占满、granule=-1 时跳过）。
- 不引入数据库/第三方框架：状态就是每通话一个小 JSON + 两个文件，便于容器化、审计与恢复；
  所有大数据通路（上传落盘、归档拷贝、下载）均为固定缓冲流式 I/O。
