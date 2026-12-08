# 版本发布 · 静态交付验收（普通版 / 压缩版双编码）

为 `release_mgmt`（版本发布）新增的静态交付验收子系统。核心原则：

> **浏览器实际收到的普通版（`Accept-Encoding: identity`）与压缩版（`gzip` 副本）
> 都必须被实测确认属于本次候选；任一响应含调试源码即拒绝放行；错误只指出资产与编码，
> 不回显文件正文；健康检查始终可用。**

所有验收结论都来自对真实 HTTP 响应的字节级核验（线上字节摘要 + 解压后字节摘要），
而不是只检查源站文件。

## 组成

| 模块 | 职责 |
| --- | --- |
| `app/delivery/codec.py` | sha256 摘要、确定性 gzip、解压、版本标记提取、编码中文名 |
| `app/delivery/debug_scan.py` | 调试源码特征扫描（sourceMappingURL、`debugger`、调试哨兵、中文标记、Source Map 本体、调试路径），只报特征码/偏移 |
| `app/delivery/manifest.py` | 发布目录盘点：普通资产、`<资产>.gz` 压缩副本对应关系、许可清单（`license-manifest.json` 等）、内部调试资料清单与指纹 |
| `app/delivery/verifier.py` | 按浏览器方式分别请求两种编码，解码、摘要比对、调试扫描、许可清单核对，产出 `VerificationReport` |
| `app/delivery/edge.py` | 内容协商静态边缘：同一路径按 `Accept-Encoding` 返回普通/压缩表示，每个 `(资产, 编码)` 独立缓存，记录下游摘要与源站当前摘要，支持 purge/revalidate/set_root/ttl |
| `app/delivery/edge_server.py` | 仅标准库的独立边缘进程（`python -m app.delivery.edge_server --root DIR --port 8090`），含 `/__control/*` |
| `app/delivery/workflow.py` | SQLite 持久化：候选 `CAND-*`、回执 `RCPT-*`、回滚单 `TICK-*` 与每入口状态机 |
| `app/routers/release_accept.py` | HTTP 接口 `/api/release-accept/*` 与挂载在主应用的边缘路由 `/delivery/edges/{id}/...` |
| `app/delivery/fixtures.py` | 生成 `/workspace/release` 演示树：`v2-approved/`（已批准旧版）、`v3-candidate/`（候选）、`stage/`（边缘源站）、`old-harmless/`（前一版无害测试文件）、`debug-candidate/`（调试红线） |
| `app/delivery/scenario.py` | 54 项断言的端到端剧情脚本，逐条覆盖任务描述的全部场景 |
| `tests/test_static_acceptance.py` | pytest 套件（5 个测试，随机端口真实 HTTP 边缘 + TestClient） |
| `frontend/src/views/ReleaseAcceptancePanel.vue` | 版本发布页内的「静态交付验收」面板（候选、报告、放行、回滚单、缓存、迟到回执、回执回查） |

后端启动时已把 `app.triage_feature.router`（`/api/triage/*`）接入 `app.main`，
本地静态工作台 `frontend/public/desk` 同时由 Vite（`/desk/`）和后端
（存在目录时挂载到 `/desk`）提供，页面经 `/api/triage/recent` 展示反馈记录。

## 快速验证

```bash
cd /workspace/backend
./run.sh                         # 启动后端 :8000（健康检查 /api/health）

# 另一个终端：构造演示发布树并跑完整剧情（会自建 /workspace/release）
.venv/bin/python -m app.delivery.fixtures
.venv/bin/python -m app.delivery.scenario          # 54 项断言，全部 PASS 退出码 0

# 单元/集成测试
.venv/bin/python -m pytest tests/ -q

# 前端（版本发布页 http://127.0.0.1:5173/release_mgmt）
cd /workspace/frontend && npm ci && npm run dev
```

剧情脚本覆盖：双编码一致放行 → 压缩副本换成前一版无害文件后失败（错误含资产+编码、
无正文泄漏、健康检查正常）→ 恢复后通过；回滚缓存冲突下「源站正确/缓存错误」的摘要
区分；两轮回滚、迟到回执只供回查不销项；绕过缓存取新鲜旧版 + 缓存重新核验两条处置路径；
调试源码（含仅压缩响应内含调试源码）拒绝。

## HTTP 接口约定

业务接口统一前缀 `/api/release-accept`，沿用仓库 `{ok, message, ...}` 约定：
业务拒绝返回 HTTP 200 + `ok:false` 与结构化 `errors`；资源不存在返回 404。

### 候选与验收

```text
POST /candidates
  { "release_id": 3, "release_code": "RELE-0002", "version": "V3.0",
    "root": "/workspace/release/v3-candidate",      # 服务器本地发布目录
    "base_url": "http://127.0.0.1:8000/delivery/edges/rel",
    "edge_id": "rel", "assets": ["main.js", "client.js"] (可选) }
GET  /candidates                # 候选列表
GET  /candidates/{cid}          # 候选详情（含资产对应关系、清单、调试资料）
POST /candidates/{cid}/verify   # 实时双编码验收，返回 report 并落验收回执
POST /verify                    # 临时验收（请求体同候选登记，无需先登记）
POST /candidates/{cid}/release  # 放行：强制新鲜实测；通过才把 release_mgmt 记录置「已发布」
```

报告结构（节选）：

```json
{
  "ok": false,
  "summary": {"assets": 4, "encoding_entries": 8, "passed_entries": 7, "failed_entries": 1},
  "entries": [{
    "asset": "main.js", "encoding": "gzip", "ok": false, "status": "digest_mismatch",
    "observed_version": "V2.0",
    "wire_sha256": "...", "decoded_sha256": "...", "expected_sha256": "...",
    "cache_status": "HIT",
    "reasons": [{"code": "decoded_digest_mismatch",
                 "message": "资产 main.js 的压缩(gzip)解码字节与本次候选不一致（期望 bdf30e6a4fce，实际 95882a980305）…"}]
  }],
  "errors": [{"asset": "main.js", "encoding": "gzip", "code": "...", "message": "..."}]
}
```

错误消息只含资产路径、编码中文名、特征码与摘要前缀，**不含任何响应正文**；
测试用唯一正文哨兵断言其不会出现在 JSON 中。

### 回执

```text
GET  /receipts?release_id=&ticket_tid=&kind=
GET  /receipts/{rid}
POST /receipts/ingest           # 归档外部/迟到回执 {rid?, kind, ok, payload, source:"late_callback"}
```

回执不可变；迟到的上一轮成功回执只进入回查列表与回滚单 `late_receipts`，
不会把任何 `pending` 入口改成 `verified`。

### 回滚单

```text
POST /rollbacks
  { "release_id": 3, "release_code": "RELE-RB-..",
    "from_version": "V3.0", "to_version": "V2.0",
    "base_url": "http://.../delivery/edges/rb", "edge_id": "rb",
    "approved_candidate_cid": "CAND-0002",   # 自动取已批准旧版摘要
    "expected": {"main.js": {"identity": "<sha>", "gzip": "<sha>"}},  # 也可显式给出
    "assets": ["main.js"] }
GET  /rollbacks
GET  /rollbacks/{tid}           # 重新打开回滚单：状态、每入口 state/版本/摘要/源站正确性、迟到回执、时间线
POST /rollbacks/{tid}/probe     # 真实请求两编码；body {"asset":"main.js","encoding":"gzip","bypass_cache":false}
GET  /rollbacks/{tid}/cache     # 受管边缘的缓存表示（每编码一份摘要）
POST /rollbacks/{tid}/cache/purge       { "asset?": "...", "encoding?": "gzip" }
POST /rollbacks/{tid}/cache/revalidate  强制向源站重新核验
POST /rollbacks/{tid}/late-receipt      { "receipt_id": "RCPT-TICK-0001-OK" }
POST /rollbacks/{tid}/complete  # 所有入口 verified 才完成；否则 200 + ok:false + pending 清单
```

入口状态机：`pending → verified`（实测解码摘要等于获准旧版且无调试/清单问题）
或 `mismatch / error`。探测记录 `origin_decoded_sha256` 与 `origin_correct`：
当响应来自缓存且 `X-Origin-Decoded-SHA256` 等于获准版本、而实际解码摘要仍是新版本时，
即为「源站正确、缓存仍错误」。

### 交付边缘（内容协商 + 缓存）

```text
POST /api/release-accept/edges   { "edge_id": "rel", "root": "/path/to/release", "ttl": 60 }
GET  /api/release-accept/edges
GET  /api/release-accept/edges/{eid}/cache

# 内容请求（验收引擎与浏览器都走这里）
GET  /delivery/edges/{eid}/{asset_path}
     Header: Accept-Encoding: identity  → 原始普通字节
     Header: Accept-Encoding: gzip      → <asset>.gz 压缩副本（Content-Encoding: gzip）
     响应头：X-Cache(HIT/MISS/REVALIDATED/UPDATED/BYPASS)、X-Wire-SHA256、
             X-Decoded-SHA256（下游实际字节）、X-Origin-Decoded-SHA256（源站当前）、
             X-Release-Version、ETag、Age、Vary: Accept-Encoding

# 边缘控制（也可直接用独立进程的 /__control/*）
GET  /delivery/edges/{eid}/__control/cache
POST /delivery/edges/{eid}/__control/purge      {"path":"main.js","encoding":"gzip"}
POST /delivery/edges/{eid}/__control/revalidate
POST /delivery/edges/{eid}/__control/root       {"root":"/path/to/old-version"}  # 模拟源站回滚
POST /delivery/edges/{eid}/__control/ttl       {"ttl":0}
```

验收客户端也可以指向**任意**静态托管（含验收材料自带的协商/缓存服务器），
只要在候选或回滚单里给出 `base_url`；缓存控制接口仅对本系统登记的边缘生效，
对外部边缘返回 `managed:false`，探测与摘要留档不受影响。

### 与既有发布动作的关系

- 版本发布页表格里的「确认发布」动作（`POST /api/release_mgmt/{id}/actions`）
  对**登记过静态候选**的发布单同样执行新鲜双编码闸门：未通过时返回
  `{ok:false, message:"静态交付验收未通过…资产/编码…"}`；未登记候选的发布单保持原流程。
- 专用放行接口通过后会把 `release_mgmt` 记录置为 `已发布` 并写入 `static_acceptance` 摘要；
  回滚单完成后把发布单置为 `已回退` 并写入 `static_rollback_ticket`。
- `GET /api/health` 不受任何验收失败影响。

## 状态存储

- `runtime/acceptance.sqlite3`（`ACCEPTANCE_DB` 可覆盖）：候选、回执、回滚单、入口状态、事件。
- 业务仓库仍为 `runtime/workbench.sqlite3`（`WORKBENCH_DB` 可覆盖）。
- 前端面板在 `http://127.0.0.1:5173/release_mgmt`（Vite，`/api` 代理到 :8000）；
  生产构建 `npm run build` 通过（`vue-tsc` 严格类型检查 + Vite）。
