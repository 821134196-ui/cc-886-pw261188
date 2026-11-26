# 多段对象服务（本地磁盘后端）

零第三方依赖，仅使用 Python 标准库实现的 S3 风格多段上传服务，带 Web 演示页面。

## 功能与设计要点

| 需求 | 实现 |
| --- | --- |
| 分段可重传 | `PUT .../parts/N` 同号覆盖，服务端流式落盘后复核 sha256；响应带 `retransmitted` 标记；每次写段刷新 TTL |
| 提交固定每段摘要 | 提交体携带 `part_number + digest`，服务端比对已存分段，并在组装对象时对磁盘文件**二次复核**后写入不可变清单 `manifests/<key>.json` |
| 提交响应丢失可识别 | 状态机 `OPEN → COMMITTING → COMMITTED`；对 `COMMITTED` 上传原样重试返回 `replay=true` 且结果与首次完全一致；不同分段集合重试返回 409 |
| 清理不误删提交引用的分段 | 清理只回收过期的 `OPEN/ABORTED`；`COMMITTING/COMMITTED` 跳过；删除前非阻塞 `flock`，持锁（提交中）跳过；锁内重新读 meta 二次确认 |
| 下载核对摘要 | 下载响应带 RFC 9530 `Content-Digest: sha256=:…:` 头；对象按内容寻址存储 `objects/<前2位>/<sha256>`，天然去重且不可变 |
| 页面实传样例 | 浏览器 Web Crypto 本地计算每段与整文件 sha256，支持损坏重传被拒、正常重传、幂等重放、下载核对、清理演示 |

## 磁盘布局

```
data/
├── uploads/<upload_id>/meta.json        元数据 + 状态机 + 分段索引
├── uploads/<upload_id>/parts/N.part     分段暂存（提交/中止后删除）
├── uploads/<upload_id>.lock             每上传 flock（跨线程/跨进程互斥）
├── objects/ab/<64位sha256>              内容寻址、不可变对象
├── manifests/<转义key>.json             对象清单（固定每段摘要）
└── sweep-events.jsonl                   清理审计日志
```

## 快速开始

```bash
# 启动（演示参数：TTL 15s，清理间隔 3s）
./scripts/run_server.sh
# 浏览器打开 http://127.0.0.1:8000

# 端到端测试（8 个用例，进程内起真实 HTTP 服务）
python3 -I tests/test_e2e.py

# 命令行冒烟（需先启动服务）
python3 -I scripts/smoke_demo.py
```

环境变量：`HOST`、`PORT`、`OBJECT_STORE_ROOT`、`UPLOAD_TTL_SECONDS`、`SWEEP_INTERVAL_SECONDS`。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/uploads` | 初始化上传，body `{"key": "..."}` |
| GET | `/api/uploads` / `/api/uploads/<id>` | 列出/查询上传 |
| DELETE | `/api/uploads/<id>` | 中止上传 |
| PUT | `/api/uploads/<id>/parts/<n>` | 上传/重传分段；可选头 `Content-Digest: sha256=:<hex>:`，不符返回 422 |
| GET | `/api/uploads/<id>/parts` | 已传分段 |
| POST | `/api/uploads/<id>/commit` | 提交，body `{"parts":[{"part_number":1,"digest":"..."}]}`；测试头 `X-Test-Hold-Seconds` 可模拟组装耗时 |
| GET | `/api/objects` / `/api/objects/<key>` | 对象列表 / 清单 |
| GET | `/download/<key>` | 下载对象（带 Content-Digest 头） |
| POST | `/api/admin/sweep` | 立即执行一次清理 |
| GET | `/api/admin/sweeps` | 清理审计事件 |

## 页面操作流程

1. 选择样例文件 → 初始化 → 上传全部分段（浏览器端计算每段 sha256）
2. 「模拟重传损坏分段」观察 422 拒绝；「正常重传」观察覆盖且摘要不变
3. 提交 → 「重复提交」观察 `replay=true`；「篡改摘要提交」观察 422
4. 下载并自动核对：下载内容、清单摘要、本地原文件三者 sha256 一致
5. 清理面板：创建废弃上传等待 TTL 回收；「提交中持锁演示」验证 COMMITTING 期间清理被跳过
