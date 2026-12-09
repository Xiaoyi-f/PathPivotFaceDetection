# 接口文档 · 人脸登录子系统

> 适用代码：`api/main.py`（2026-12-09 版本）
> 机器可读版：`docs/openapi.json` / `docs/openapi.yaml`（OpenAPI 3.1，15 个路径）
> 本文与 openapi 的分工：**openapi 给工具用（Postman / codegen / Swagger UI），本文给人用**——
> 补充了错误码全表、响应字段说明、合规约束与「失败后该做什么」，这些 openapi 表达不了。

重新生成 openapi：

```bash
python scripts/export_openapi.py            # 生成 docs/openapi.json + docs/openapi.yaml
python scripts/export_openapi.py --public   # 对外发布时去掉 demo/seed 与 debug/selfcheck
```

服务运行中也可直接看交互文档：`http://127.0.0.1:8010/docs`（Swagger UI）、`/redoc`、`/openapi.json`。

---

## 0. 通用约定

### 0.1 Base URL

```
http://127.0.0.1:8010
```

生产环境应置于 HTTPS 反代之后（见 README「上线前必做」）。

### 0.2 认证

除 `/health`、`/api/v1/debug/selfcheck`、`/api/v1/demo/seed`、`/api/v1/face/login`、`/legal/face-policy` 外，
其余接口都需要**会话 token**：

| 传参方式 | 接口 |
|---|---|
| 查询串 `?token=xxx` | `GET /api/v1/auth/profile`、`GET /api/v1/consent` |
| 表单字段 `token` | 其余 POST 接口 |

token 是服务端 `secrets` 生成的不透明字符串，落库在 `sessions` 表，**当前实现无固定过期时间**（只在登出/注销时删除）。

> ⚠️ 已知缺陷（未修）：token 走 URL 查询串会进浏览器历史、Referer 与访问日志。
> 生产前应改成 `Authorization: Bearer <token>`。见文末「已知偏差」。

### 0.3 Content-Type

两类请求体，混用会直接 422：

| Content-Type | 接口 |
|---|---|
| `application/x-www-form-urlencoded` | `auth/register`、`auth/login`、`auth/logout`、`consent/grant`、`consent/revoke`、`account/delete`、`face/unbind` |
| `multipart/form-data` | `face/bind`（传图+视频）、`face/login`（传视频） |

**不要发 JSON**。所有字段都是 `Form(...)`/`File(...)`，发 `application/json` 会得到 422「缺少或错填字段」。

### 0.4 三种错误形态（必须都处理）

| 形态 | HTTP | body | 何时出现 |
|---|---|---|---|
| ① 业务失败 | **200** | `{ok:false, stage, error_code, message}` | 活体不过、不是本人、未录入、需重新采集、需同意 |
| ② 请求失败 | 400 / 401 / 403 / 404 / 409 / 413 | `{detail:"..."}` | 密码太短、token 失效、缺同意、用户名占用、文件过大 |
| ③ 参数校验失败 | 422 | `{ok:false, stage:"validate", error_code:"INVALID_PARAM", message, detail}` | 缺字段、类型错、Content-Type 错 |

**客户端必须判 `ok` 与 `error_code`，不能只看 HTTP 状态码。**

### 0.5 时间与大小

- 所有时间戳是 **Unix 秒（float）**，UTC 基准，前端自行转本地时区。
- 上传上限：图片 `MAX_IMAGE_BYTES`（默认 2,000,000 B）、视频 `MAX_MEDIA_BYTES`（默认 3,500,000 B），可用环境变量调整。

---

## 1. 错误码总表

`error_code` 取值来自 `face/base.py::FaceErrorCode`。除标注外均由服务端产生。

| error_code | 典型 HTTP | 典型 stage | 含义 | 客户端该做什么 |
|---|---|---|---|---|
| `NO_FACE` | 200 | detect | 画面里没检测到人脸 | 提示正对屏幕、脸占画面 1/3 以上，重拍 |
| `MULTI_FACE` | 200 | detect | 检测到多张人脸 | 提示只留一人，重拍 |
| `LOW_QUALITY` | 200 | detect | 模糊 / 侧脸 / 遮挡 / 太暗 / 太小 | 换到亮处、靠近、保持 3 秒不动 |
| `LIVENESS_FAIL` | 200 | liveness / liveness_silent / compare | 判定不是真人（照片/视频攻击） | 重拍；连续失败应引导改密码登录 |
| `NOT_MATCH` | 200 | compare | 活体通过但与录入照不是同一人 | 提示本人操作；多次失败锁定或转密码 |
| `NOT_BOUND` | 200 | precheck | 该账号未录入人脸，或基准照已过保留期 | 密码登录 → 重新开启人脸登录 |
| `PROVIDER_MISMATCH` | 200 | precheck | 模板由其他厂商录入（切换过 provider），标识不通用 | 密码登录 → 主页「重新采集」 |
| `CONSENT_REQUIRED` | **403**（bind）/ **200**（login） | consent | 缺少当前文案版本的有效同意 | 重新走同意弹窗；login 场景先密码登录 |
| `POLICY_VERSION_MISMATCH` | **409** | consent | 前端持有的文案版本与服务端不一致 | 刷新页面、重新阅读并同意 |
| `REF_IMAGE_UNREADABLE` | 200 | precheck | 基准照解密失败（密钥轮换或密文损坏） | 密码登录 → 重新录入 |
| `UNAUTHORIZED` | 200 | compare | 云端密钥无效 / 服务未开通 / 欠费 | 不是用户问题，提示「服务暂时不可用」并告警 |
| `SERVICE_ERROR` | 200 | compare / dispatch | 云端异常、超时、网络 | 可重试一次，仍失败转密码 |
| `INVALID_PARAM` | 422 / 200 | validate / dispatch | 参数缺失或非法；或比对基准缺失 | 修参数；dispatch 场景多见于服务端配置 |
| `DUPLICATE_BIND` | — | — | **预留，当前无代码产生** | — |
| `BAD_PASSWORD` | 403（仅审计留痕） | — | 注销时二次验密失败 | 重新输入密码 |
| `OK` | 200 | — | 成功（写在审计表） | — |

### stage 枚举（9 个）

| stage | 出现位置 |
|---|---|
| `validate` | 422 参数校验 |
| `consent` | 同意拦截（bind 403、grant 409、login 200） |
| `detect` | 录入的图像质量检查 |
| `liveness_silent` | 录入时的静默活体（与 `liveness` 区分） |
| `liveness` | 登录时的活体检查（百度两步路径） |
| `precheck` | 登录前置校验：未录入 / 厂商不符 / 解密失败 |
| `bind` | 写入厂商人像库失败 |
| `compare` | 比对阶段（含活体通过后比对失败） |
| `dispatch` | 编排分派失败（基准缺失等） |

### path 枚举（写进审计，用于回溯「这一单怎么比出来的」）

| path | 含义 |
|---|---|
| `merged_compare` | 单次调用：视频 + 基准照 → 活体与比对一次算完（腾讯 `LivenessCompare`、mock） |
| `template_hosting` | 录入：模板写入厂商人像库 |
| `template_hosting_search` | 百度：库内 1:1 检索，**不需要原图** |
| `two_step` | 百度：先活体再比对（活体失败也标这个） |
| `match_two_images` | 两张图直接比，不查库 |
| `local_vector` | 本地特征向量比对 |
| `null` | 分派失败，未产生实际比对 |

### 同意范围（scope）

| scope | 含义 | 何时必需 |
|---|---|---|
| `face_login` | 采集人脸用于快捷登录 | 录入（bind），**所有 provider** |
| `third_party_compare` | 为完成比对向受托方（腾讯云/百度）传输人脸图像 | 录入（bind）与刷脸登录（login），**仅当 `FACE_PROVIDER` 不是 `mock`** |

> 刷脸登录同时要求 `third_party_compare` 有效——只撤回它也会导致刷脸不可用。这一条在旧版 README 里漏写了。
>
> `mock` 不需要第三方传输，所以只要求 `face_login`；这也意味着**用 mock 做的同意测试不能代替真实云环境**。

---

## 2. 数据模型

### 2.1 Profile（出现在几乎所有成功响应里）

| 字段 | 类型 | 说明 |
|---|---|---|
| `user_id` | string | 形如 `u_85ccda8a0932` |
| `username` | string | 账号名 |
| `display_name` | string | 展示名，未设置时为空串 |
| `face_bound` | bool | 是否有生效的人脸模板 |
| `template_id` | string | 模板标识**前 8 位 + `…`**，完整值不出接口 |
| `template_provider` | string | 模板录入时的厂商：`mock` / `tencent` / `baidu` |
| `provider_mismatch` | bool | 模板厂商 ≠ 当前 `FACE_PROVIDER`，前端应提示「重新采集」 |
| `model_version` | string | 厂商模型版本，如 `baidu-face-v3` |
| `bound_at` | number\|null | 录入时间（Unix 秒） |
| `face_data.stored` | bool | 本地是否存有基准照密文（百度路径恒 `false`） |
| `face_data.expire_at` | number\|null | 基准照过期时间；到期自动清空 |
| `face_data.retention_days` | int | 保留期配置，默认 30 天 |
| `consent` | object | 按 scope 归并的**未撤回**同意：`{scope: {policy_version, granted_at}}` |
| `policy_version` | string | 当前规则文案版本，默认 `2026-12-01` |
| `last_login` | object\|null | `{method:"face"\|"password", provider, at}` |

> **不返回** `similarity`（相似度只写审计表）、不返回人脸图、不返回完整 `template_id`。

---

## 3. 端点明细

### 3.1 认证

#### POST `/api/v1/auth/register`

注册账号，成功后直接返回 token（免二次登录）。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `username` | form | string | ✅ | 全局唯一 |
| `password` | form | string | ✅ | **至少 6 位** |

成功 200：

```json
{"ok": true, "token": "…", "profile": {"user_id": "u_…", "face_bound": false, "...": "..."}}
```

失败：`400 密码至少 6 位` / `409 用户名已被占用` / `422`

#### POST `/api/v1/auth/login`

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `username` | form | string | ✅ | |
| `password` | form | string | ✅ | 错误统一 401，不区分账号是否存在 |

成功 200：`{"ok": true, "token": "…", "profile": {...}}`
失败：`401 账号或密码错误`

#### GET `/api/v1/auth/profile`

| 字段 | 位置 | 必填 | 说明 |
|---|---|---|---|
| `token` | query | ✅ | `?token=xxx` |

成功 200：`{"ok": true, "profile": {...}}`
失败：`401 登录已失效`

#### POST `/api/v1/auth/logout`

| 字段 | 位置 | 必填 | 说明 |
|---|---|---|---|
| `token` | form | ❌ | 无效 token 也返回 ok（幂等） |

成功 200：`{"ok": true}`（不会返回 401）

#### POST `/api/v1/account/delete`

注销账号，不可逆。要求**重新输入密码**——token 可能被窃取，仅凭会话就能删号等于给会话劫持开了删库入口。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `token` | form | string | ✅ | 会话 token |
| `password` | form | string | ✅ | 当前账号密码，用于二次验密 |

成功 200：

```json
{
  "ok": true,
  "remote_deleted": true,
  "deleted": {
    "consents": 2,
    "face_templates": 1,
    "sessions": 1,
    "audit_anonymized": 5,
    "user": 1
  }
}
```

`deleted` 是每一张表的实际删除/改写行数，作为「确实删干净了」的举证。

失败：`401 登录已失效` / `403 密码不正确，无法注销`（后者会写一条 `BAD_PASSWORD` 审计）

> `remote_deleted=false` 表示云端人像删除失败——本地数据已删，但厂商库里还有残留，需人工补删。

### 3.2 同意（合规）

#### POST `/api/v1/consent/grant`

| 字段 | 位置 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|---|
| `token` | form | string | ✅ | `""` | 会话 token |
| `scopes` | form | string | ❌ | `face_login,third_party_compare` | 逗号分隔，可只授一个 |
| `policy_version` | form | string | ❌ | 服务端当前版本 | 前端读到的版本；不一致返回 409 |

成功 200：

```json
{
  "ok": true,
  "policy_version": "2026-12-01",
  "granted": ["face_login", "third_party_compare"],
  "newly_recorded": ["face_login"],
  "consent": {"face_login": {"policy_version": "2026-12-01", "granted_at": 1796647222.35}},
  "profile": {"...": "..."}
}
```

`newly_recorded` 为空数组表示本来就有有效同意（接口幂等，不会重复插入）。

失败：`400 未知的同意范围` / `401` / `409 POLICY_VERSION_MISMATCH`

#### POST `/api/v1/consent/revoke`

| 字段 | 位置 | 必填 | 说明 |
|---|---|---|---|
| `token` | form | ✅ | |
| `scopes` | form | ❌ | 逗号分隔；**为空=撤回全部** |

> ⚠️ **撤回即删除，且是全量的**：只要该用户有模板，撤回任一 scope 都会调用云端删除人像并删除本地模板。
> 不存在「只撤第三方比对、保留刷脸登录」的中间状态。

成功 200：

```json
{"ok": true, "revoked": 2, "template_deleted": true, "remote_deleted": true, "profile": {...}}
```

`revoked` 是本次标记撤回的记录条数；`remote_deleted=false` 表示云端删除失败（本地仍已删，需运维补删）。

#### GET `/api/v1/consent`

| 字段 | 位置 | 必填 |
|---|---|---|
| `token` | query | ✅ |

成功 200：

```json
{
  "ok": true,
  "policy_version": "2026-12-01",
  "required_scopes": ["face_login", "third_party_compare"],
  "consent": {"face_login": {"policy_version": "2026-12-01", "granted_at": 1796647222.35}},
  "needs_consent": false
}
```

`needs_consent=true` 时前端必须弹同意框。

⚠️ `required_scopes` **随 provider 变化**：`mock` 下只有 `["face_login"]`（不对外传输），`tencent` / `baidu` 下是两者。
前端不要硬编码，按返回值渲染勾选项。

### 3.3 人脸

#### POST `/api/v1/face/bind`（multipart）

录入三步：`detect`（质量）→ 静默活体 + 与照片一致性比对 → 写入厂商人像库。

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `token` | form | string | ✅ | 缺 token 返回 401（不是 422） |
| `image` | file | binary | ✅ | 正脸照，≤ 2,000,000 B |
| `video` | file | binary | ✅ | 3 秒左右活体视频，≤ 3,500,000 B |

成功 200：

```json
{"ok": true, "template_id": "71142562…", "model_version": "baidu-face-v3", "latency_ms": 4820, "profile": {...}}
```

失败：

| 情况 | HTTP | body |
|---|---|---|
| 无有效同意 | **403** | `{ok:false, stage:"consent", error_code:"CONSENT_REQUIRED", missing_scopes:[...]}`（在读上传之前拦下） |
| 图像质量/活体/入库失败 | **200** | `{ok:false, stage:"detect"\|"liveness_silent"\|"bind", error_code, message}` |
| 文件为空 | 400 | `{detail:"文件为空"}` |
| 文件过大 | 413 | `{detail:"文件过大：…"}` |
| token 失效 | 401 | `{detail:"登录已失效，请重新用密码登录"}` |

#### POST `/api/v1/face/unbind`

| 字段 | 位置 | 必填 |
|---|---|---|
| `token` | form | ✅ |

关闭人脸登录 = 删模板 + 删云端人像 + **撤回全部同意并留痕**。

成功 200：`{"ok": true, "remote_deleted": true, "profile": {...}}`；失败 `401`

#### POST `/api/v1/face/login`（multipart，**无需 token**）

| 字段 | 位置 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `username` | form | string | ✅ | 不存在时返回 401，不透露账号是否存在 |
| `video` | file | binary | ✅ | 活体视频，≤ 3,500,000 B |

成功 200：

```json
{"ok": true, "token": "…", "path": "template_hosting_search", "latency_ms": 4947, "profile": {...}}
```

**业务失败也是 200**，按 `error_code` 分流：

| error_code | stage | 用户下一步 |
|---|---|---|
| `NOT_BOUND` | precheck | 密码登录后重新开启（含保留期届满的情况） |
| `PROVIDER_MISMATCH` | precheck | 密码登录后「重新采集」 |
| `CONSENT_REQUIRED` | consent | 密码登录后重新开启 |
| `REF_IMAGE_UNREADABLE` | precheck | 重新录入 |
| `NO_FACE` / `MULTI_FACE` / `LOW_QUALITY` | detect | 重拍 |
| `LIVENESS_FAIL` | liveness / compare | 重拍 |
| `NOT_MATCH` | compare | 确认本人；多次失败转密码 |

HTTP 层失败：`401 账号或人脸不匹配`（账号不存在）、`413 文件过大`、`422`。

### 3.4 运维

#### GET `/health`

无鉴权。返回：

```json
{
  "ok": true,
  "provider": "baidu",
  "provider_display": "百度智能云",
  "supports_local_vector": false,
  "supports_template_hosting": true,
  "supports_liveness_compare": false,
  "merged_call": false,
  "degraded": false,
  "degraded_reason": [],
  "available_providers": ["baidu", "mock", "tencent", "wechat"],
  "stats": {"bind": 3, "login": 12, "cloud_calls": 15},
  "time": 1796647222.35
}
```

- `merged_call` = `supports_liveness_compare`，表示「活体+比对是否合并成一次调用」。
- `degraded=true` 表示**当前跑的不是你配置的那个 provider**（初始化失败回落 mock），原因在 `degraded_reason`。
  只看 `provider` 字段会漏掉这种情况。
- `available_providers` 是静态名单合并注册表，**含 `wechat`**——但微信核身那一路是半成品（`detect`/`check_liveness` 直接返回错误、无对应路由），列出来不等于可用。

#### GET `/api/v1/debug/selfcheck`

无鉴权，会**真实调用一次云端接口**（百度取 token、腾讯探活）。返回 `{ok, result}`，用于判断卡在「密钥 / 服务未开通 / 网络」哪一环。

#### POST `/api/v1/demo/seed`

无鉴权，建演示账号 `demo / demo123456`，**响应里直接返回明文密码**。
仅用于本地演示，`PRODUCTION=1` 时应关闭（当前实现未强制，见「已知偏差」）。

成功：`{"ok": true, "created": true, "username": "demo", "password": "demo123456", "profile": {...}}`

### 3.5 页面

| 接口 | 说明 |
|---|---|
| `GET /legal/face-policy` | 《人脸信息处理规则》HTML 页；文本缺失时 404 |
| `GET /`、`/index.html` | 前端单页（返回 `web/index.html`，`Cache-Control: no-store`） |

---

## 4. 合规相关约束（接口层面的硬规则）

1. **无同意不得采集**：`bind` 在读上传之前校验 `face_login` + `third_party_compare`，缺则 403。
2. **撤回即删除**：`consent/revoke` 与 `face/unbind` 都会删本地模板 + 调云端删除；云端失败时 `remote_deleted=false`（本地仍删，需补删）。
3. **注销级联**：`account/delete` 删 `consents`、`face_templates`、`sessions`、`users`，并把 `audit` 的 `user_id` 改写为 `anon_<sha256前16>`、`detail` 清空，然后留存。
4. **保留期**：基准照默认 30 天（`REF_IMAGE_TTL_DAYS`），每日清理任务到期清空；之后登录返回 `NOT_BOUND` 并要求重新采集。
5. **举证摘要**：`consents.evidence` 存 UA/IP 的加盐 `sha256` 前 16 位，不可逆。

---

## 5. 已知偏差（文档与实现的差距，均未修）

| 项 | 现状 | 影响 |
|---|---|---|
| token 走 query/Form | 无 `Authorization` 支持 | token 可能泄漏到日志与 Referer |
| `/demo/seed` 返回明文密码、无环境开关 | `PRODUCTION=1` 也不拦 | 生产误开等于送出可用账号 |
| `/debug/selfcheck` 无鉴权且真实调云 | 可被刷配额 | 生产应关闭 |
| `sessions` 无过期清理 | 只在登出/注销删除 | 表会无限增长 |
| 无限流 | 登录无失败计数 | 可撞库、可刷云调用账单 |
| `DUPLICATE_BIND` 未实现 | 仅枚举声明 | 一人多账号可重复绑定 |
| `wechat` 被列为可用 | provider 能创建，但能力不全 | 选它等于选了不可用路径 |
| 云端删除失败无重试 | 仅返回 `remote_deleted=false` | 「已删除」可能只是一面之词 |

---

## 6. 维护约定

- 改接口签名 → 必须同步本文 + 重跑 `python scripts/export_openapi.py`。
- 改错误码 → 先加到 `face/base.py::FaceErrorCode`，再改 `api/main.py` 引用 `.value`，最后补本文第 1 节表格。
- 本文与 `docs/openapi.json` 冲突时，**以代码为准**，两者都要修。
- 一致性自检思路：反射 `app.routes` 取路径集，与 README「接口清单」、`docs/openapi.json` 的 `paths` 三方比对，路径数应恒为 15。
