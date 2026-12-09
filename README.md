# 人脸登录 · Python 后端 + Web 前端（v2）

对应《人脸登录-生产级技术方案》的可开工实现。v2 相对 v1 的变化：
**活体与比对合并为一次云调用**、修掉 3 个会导致真实调用直接失败的 bug、
补上真实的前端摄像头采集与持久化。

---

## 目录

- [一分钟跑起来](#一分钟跑起来)
- [实测状态](#实测状态2026-11-27-核对)
- [核心设计：为什么是单次调用](#核心设计为什么是单次调用)
- [百度 Provider](#百度-providerface_providerbaidu已真实调通)
- [完整链路时序](#完整链路时序)
- [登录后落地页：应用主页](#登录后落地页应用主页占位待接真系统)
- [目录结构](#目录结构)
- [接口清单](#接口清单)
- [合规落点（可验收）](#合规落点可验收)
- [三条红线在代码里的落点](#三条红线在代码里的落点)
- [上线前必做](#上线前必做)
- [关于基准照的存储](#关于基准照的存储必须知道)

配套文档：

- [docs/腾讯云接入.md](docs/腾讯云接入.md) — SDK 获取、开通步骤、错误对照
- [docs/人脸信息处理规则.md](docs/人脸信息处理规则.md) — 正式告知文本（法务审阅 + 用户页面同源）
- [docs/变更记录-v1到v2.md](docs/变更记录-v1到v2.md) — 9 条历史修复的来龙去脉

---

## 一分钟跑起来

```bat
cd face-python-sdk-demo

copy .env.example .env      :: 默认就是 mock，不需要任何密钥
start.bat
```

`start.bat` 第一步跑 `scripts/preflight.py`，检查并处理这些以前会「静默出错」的坑：

- **依赖**：核心含 `pycryptodome`（基准照加密）、`Pillow`（压缩）；按 provider 再查
  腾讯云 SDK 或 `requests`。缺什么装什么，装不上就停下来报清楚，不会拖到 `import` 崩。
  装的时候带源回退：先试你配的镜像 → 不行换阿里云 → 再不行走官方源。
  这层回退是必要的，清华镜像对 `pycryptodome` 的请求直接返回 `HTTP 403`，
  而 pip 会把 403 翻译成 `from versions: none`，看起来像“这包不存在”。
- **加密密钥**：`FACE_PROVIDER=tencent` 时没有 `FACE_REF_IMAGE_KEY` 会让录入直接 500。
  首次启动自动生成一个 32 字节密钥写进 `.env`。**这一行要备份**，丢了已入库的照片解不开。
- **端口**：8010 被占用就自动顺延到 8011，不会等 uvicorn 抛 `EADDRINUSE`。
- **`.env` 换行**：混入裸 LF 会影响 cmd 的 `for/f`，顺手转成 CRLF。
- **数据目录**：顺带显示 `data/face.db` 的体积，确认没跑在空库上。

体检结果会写到 `data/.launch.env`（纯 ASCII 的 `KEY=VALUE`），启动脚本从那里取
provider 与端口——直接解析 `.env` 会被注释、引号和换行符坑到（历史上就是这么降级成 mock 的）。

单独跑体检：`python scripts/preflight.py`（加 `--install` 才真的装包）。

浏览器会自动提示打开 <http://127.0.0.1:8010/>。
演示账号 `demo` / `demo123456`（首次打开自动创建）。

> ⚠️ **必须用 `http://127.0.0.1:8010/` 打开，不要双击 HTML 文件。**
> 浏览器只在 `https` 或 `localhost`/`127.0.0.1` 下允许访问摄像头，
> 直接 `file://` 打开会拿不到摄像头权限。

切真实腾讯云：看 [docs/腾讯云接入.md](docs/腾讯云接入.md)。

---

## 实测状态（2026-11-27 核对）

下表全部来自**真实云调用**，结论取自 `data/face.db` 的 `audit` 表，不是推测：

| 链路 | 厂商 | 状态 | 证据 |
|---|---|---|---|
| 录入 `bind` | 百度 | ✅ | 11-24 17:25 活体 **0.9995**、比对 **0.9782**，写入 `face_token` |
| 刷脸登录 `login` | 百度 | ✅ 5 次 | `template_hosting_search`，库内 `search` 命中 |
| 刷脸登录 `login` | 腾讯 | ✅ | 11-24 23:34 `matched=1`，**单次 `LivenessCompare`**，3269ms |
| 录入 `bind` | 腾讯 | ⚠️ 未验证 | `iai.CreatePerson` 建库这段从未跑过；库里现存模板是百度的 |

已知边界，别当成已解决：

- 两家都有「静态图攻击被拒」的实测（百度 0.025 / 腾讯 `Sim=0`）。
- **缺「他人冒充」负样本**：没用另一个人的脸试过被拒绝，阈值裕度未标定。
- 腾讯登录每次传基准照、不查云端人像库，所以库里模板是百度的也能登录；
  但**解绑**会拿那个 `face_token` 去删腾讯 iai 的库，切腾讯前必须先跑通一次它的录入。

---

## 这次改了什么

| 项 | v1 | v2 |
|---|---|---|
| 登录云调用次数 | 2 次（活体 + 比对） | **1 次**（`LivenessCompare` 一次搞定） |
| `CreatePerson` 字段 | `FaceContents`（**不存在**） | `Image`（正确） |
| 活体缺基准照 | 静默返回 `INVALID_PARAM`，永远过不去 | 显式校验 + 明确提示 |
| 模板存储 | provider 内存 dict，重启即丢 | SQLite 持久化 |
| 前端 | 纯 CSS 动画演示，没接后端 | `MediaRecorder` 真实录制 + 真调 API |
| Mock 上生产的口子 | `env 缺省 → mock`，静默放行 | 缺省即报错 + `PRODUCTION=1` 拒启 |
| 错误分类 | 全部 `SERVICE_ERROR` | `UNAUTHORIZED` / `LIVENESS_FAIL` / `NOT_MATCH` 分开 |
| 相似度阈值 | `Score/100 >= 0.85` 混用两个产品的分 | `Sim >= 90`（Sim 口径，独立配置） |

---

## 核心设计：为什么是单次调用

腾讯云的 `faceid.LivenessCompare` 一次就同时完成两件事：

```
传入：视频(VideoBase64) + 基准照(ImageBase64)
返回：Sim（0~100 相似度）+ Result
```

也就是说**"是不是真人"和"是不是这个人"它一次就算完了**。
v1 的 `verify_capture()` 先调 `check_liveness`，再调 `iai.VerifyPerson`，
等于把同一件事做了两遍：**双倍延迟、双倍费用**。

v2 把它收敛成一个方法：

```python
class FaceService:
    supports_liveness_compare = False   # 能力标记

    def liveness_and_compare(self, media, reference_image, threshold=None) -> CompareResult:
        """一次调用完成「活体 + 1:1 比对」"""
```

- 腾讯云：覆写为 `faceid.LivenessCompare`
- Mock：覆写为「活体约定 + 人物标识余弦」
- 不支持合并的厂商：基类退化为「先活体再比对」

业务层完全不用关心底下调了几次。

### 由此带来的一个必要改动

活体+比对需要**基准照**。所以：

1. 录入时必须把"那张正脸照"保存下来（v2 存在 SQLite 的 `ref_image` 列）
2. `verify_capture(..., reference_image=...)` 是**必填**参数，
   缺了直接返回 `INVALID_PARAM`，而不是偷偷降级

> 生产建议：基准照不要明文存业务库。改成加密对象存储 + 明确保留期，
> 库里只存对象 key。本 Demo 为了本机闭环才直接落库，见 README 末尾。

---

## 百度 Provider（`FACE_PROVIDER=baidu`，已真实调通）

加百度不是为了备胎，而是因为它绕开了一个硬门槛：

| | 腾讯云 faceid | 百度智能云 |
|---|---|---|
| 活体检测 | `faceid.LivenessCompare`（开通门槛高，需企业资质；**本仓库验证的账号已开通**） | `faceliveness/verify`（个人认证即可，500 次免费） |
| 入口 | `faceid.LivenessCompare` | `/face/v1/faceliveness/verify` |
| 库内 1:1 | `iai.CreatePerson` → `FaceId` | `faceset/user/add` → `face_token` |
| 是否需留原图 | 活体比对**必须**传基准照 | `search` + `user_id` 库内比对，**不需要原图** |
| 计费 | 按次 0.15~0.6 元 | 基础接口按 QPS 包月，10QPS 内不限量 |

**百度这条路的最大价值**：`/face/v3/search` 带 `user_id` 限定就能做 1:1，
业务侧只存 `face_token`，天然满足「不存原始人脸照片」的红线——腾讯那条路做不到。

### 实测结果（2026-11-24，全部真实回包）

| 步骤 | 接口 | 结果 |
|---|---|---|
| 鉴权 | `oauth/2.0/token` | ✅ 有效期 30 天 |
| 检测 | `/face/v3/detect` | ✅ 1 张脸，`face_probability=1`，yaw/pitch/roll 均 <5° |
| 建库 | `faceset/group/add` | ✅ 二次调用返回 `223101 already exist`，正确容忍 |
| 录入 | `faceset/user/add` | ✅ `face_token=a55a0ad0...` |
| 库内 1:1 | `/face/v3/search` | ✅ **100.00**（同图）/ **97.70**（跨照片） |
| 两图比对 | `/face/v3/match` | ✅ **97.70** |
| 视频活体 | `faceliveness/verify` | ✅ **接口可用，且能拦静态图攻击**（见下） |
| 图片活体 | `/face/v4/faceverify` | ❌ `code 6 无权限`（需企业认证） |
| 解绑 | `faceset/user/delete` | ✅ 库内无残留 |

### 三层活体：L0 已在跑，L2 接口已通（2026-11-24 真实回包）

活体不是「有/没有」的开关，按成本和强度分三层，本项目三层都接上了：

| 层 | 接口 | 成本 | 当前状态 |
|---|---|---|---|
| **L0 静默活体** | `/face/v3/detect` 回包的 `not_spoofing` | **0 次额外调用**（质量检查那次顺带返回） | ✅ 已解析进 `FaceDetectResult.liveness`，`/bind` 用它挡翻拍图 |
| **L1 图片活体** | `/face/v4/faceverify` | 1 次 | ⛔ `code 6`，需**企业认证**（个人账号用不了） |
| **L2 动作活体** | `/face/v1/faceliveness/verify` | 1 次 | ✅ 接口通（个人认证即可），静态图攻击被拒 |

实测原始回包：

```text
L0  detect → spoofing=4.8e-06, not_spoofing=0.9742   → 判定真人，通过
L2  静态图冒充视频 → score=0.025
    官方阈值 thresholds={'frr_1e-4':0.05,'frr_1e-3':0.3,'frr_1e-2':0.9}
    → 0.025 < 0.3 → 拒绝（判为攻击）
```

**这说明活体模型是真的在工作**：静态照片只拿到 0.025 分，远低于官方 0.3 的阈值。
真人方向也验证过了：11-24 17:25 的录入，活体 **0.9995**、比对 **0.9782**；
同一天还用同一套视频成功刷脸登录 5 次。

一键复现（不带 `--video` 就是攻击测试）：

```bash
python scripts/liveness_probe.py --attack          # 静态图冒充视频 → 应被拒
python scripts/liveness_probe.py --video 真人.mp4   # 真人视频 → 应通过
```

### 三个只有真调用才会暴露的坑（都已在代码里处理）

**1. QPS = 1** —— 免费额度下限是 1 次/秒，间隔 0.5s 依然被拦（`error_code=18`）。
`BaiduFaceService` 内置节流（默认 `BAIDU_QPS=1`，间隔 1.1s）。
**这也意味着百度的「活体 + 比对」两步方案在高并发下更容易限流**，这恰是腾讯单次调用的优势。

**2. 建库已存在的码是 `223101`，不是文档里的 `223114`** —— 硬编码码值会误判，
代码改成 `码值 + message 里的 "already exist"` 双重判断。

**3. 新建库后立刻 `search` 会误报 `222207 match user is not found`** ——
写入索引有秒级延迟。`verify_with_template()` 首次未命中会等 1s 重试一次，
真未录入的用户不会反复消耗调用次数。

### 第四个坑（前端侧，2026-11-24 修）：HTTP 200 + `{ok:false}` 不是成功

后端在「业务失败」时返回 **HTTP 200**，body 里 `ok:false` 加 `stage` / `error_code`。
前端最初只看 HTTP 状态码，于是：

1. 刷脸失败（活体 `216908 pictures in low quality`）被当成成功 → `state.token = undefined`
2. `localStorage` 里存进了字符串 `"undefined"`，刷新后带 `token=undefined` 请求 → 401
3. 接着点「立即开启人脸登录」→ 提交录入时 `FormData` 直接把 `undefined` 跳过 →
   后端报 **422「缺少或错填字段：token」**

修法（前端 + 后端两侧一起）：

- 前端加 `mustOk(res)`：`ok:false` 一律抛异常，错误落到原有的 `stage` 提示分支
- 加 `readToken()` / `saveToken()`：`"undefined"` / `"null"` / 空串一律清洗，不再写入
- `startCapture()` 先查 `state.token`，没有就回登录页（不发这个注定失败的请求）
- `enterApp()` 兜底：没有 token 不进主页，避免出现"假登录成功"
- 后端 `token` 从 `Form(...)` 改为 `Form("")`：缺 token 是**会话没了**（401），
  不是**参数填错**（422），提示改成「登录已失效，请重新用密码登录」
- `_friendly()` 改为「统一文案；原因：厂商原文」，不再把百度那句
  「图片活体需企业认证」盖掉

### 阈值口径：`0~100`，不是 `0.85`

百度的 `score` 是 **0~100**，方案里「余弦相似度 ≥0.85」不能直接搬。
这里默认 `BAIDU_MATCH_THRESHOLD=90`（等价 0.90），实测同人跨照片 97.7、同图 100。

### 怎么切过去

```ini
FACE_PROVIDER=baidu
BAIDU_API_KEY=你的APIKey
BAIDU_SECRET_KEY=你的SecretKey
BAIDU_GROUP_ID=face_login
BAIDU_MATCH_THRESHOLD=90
BAIDU_QPS=1
```

```bash
python examples/realcall_baidu.py            # 全链路真实验证
```

`base.py`、`api/main.py`、前端**零改动**——只换了 Provider 实现。

⚠️ **切换厂商后，切换前录入的用户需要重新录入**。库里存的是上一家返回的 `template_id`
（腾讯 `PersonId`、百度 `face_token`、mock `tpl_xxx`），彼此完全不通用。
`/face/login` 会直接返回 `PROVIDER_MISMATCH` 并提示重新开启，
而不是把上一家的 ID 发给下一家、换回一个和「没认出本人」无法区分的错误——
那种失败最容易让人往摄像头、光线、活体上排查，方向全错。

### 负样本与阈值裕度（还没做）

正向样本已经有了（真人 0.9995 过活体、0.9782 过比对）。真正缺的是**负样本**：
没用另一个人的脸试过「应当被拒」，也没统计过同人/他人的分数分布，
所以 `BAIDU_MATCH_THRESHOLD=90` 是照抄官方建议值，**不是在本项目数据上标定的结果**。

上线前建议：20 组同人 + 20 组他人样本跑一遍，看分布再定阈值；否则要么误拒率高，要么放过风险高。

活体可以单独复验（不带 `--video` 就是攻击测试）：

```bash
python scripts/liveness_probe.py --attack            # 静态图冒充视频 → 应被拒
python scripts/liveness_probe.py --video 真人.mp4     # 真人视频 → 应通过
```

视频要求：mp4/h264、1~10s、<10MB、正脸、光线均匀、做一次眨眼或左右转头。

⚠️ 视频硬要求 **h264 + mp4**。浏览器 `MediaRecorder` 默认常是 vp8，不指定 codec 会直接报格式错误。

---

## 完整链路时序

### 录入（`POST /api/v1/face/bind`）

```
浏览器                                   后端                        腾讯云
  │                                       │                            │
  ├─ getUserMedia 开启摄像头               │                            │
  ├─ canvas 抓一帧 → JPEG                 │                            │
  ├─ MediaRecorder 录 3s → WebM           │                            │
  │                                       │                            │
  ├─ multipart(image+video) ─────────────►│                            │
  │                                       ├─ detect(image) ───────────►│ iai.DetectFace
  │                                       │◄───── face_count/quality ──┤   (质量检查)
  │                                       │                            │
  │                                       ├─ liveness_and_compare ────►│ faceid.LivenessCompare
  │                                       │   (video, image)           │   ★ 活体+一致性 一次
  │                                       │◄───── Sim ────────────────┤
  │                                       │                            │
  │                                       ├─ bind_template ───────────►│ iai.CreatePerson
  │                                       │◄───── FaceId ─────────────┤   (入库)
  │                                       │                            │
  │                                       ├─ 存 SQLite(face_id, ref_image)
  │◄──── template_id / model_version ─────┤                            │
```

### 刷脸登录（`POST /api/v1/face/login`）

```
浏览器                                   后端                        腾讯云
  │                                       │                            │
  ├─ 输入用户名 + 录 3s 视频 ────────────►│                            │
  │                                       ├─ 查用户名 → user_id         │
  │                                       ├─ 取 ref_image（录入时的正脸照）│
  │                                       │                            │
  │                                       ├─ verify_capture ──────────►│ faceid.LivenessCompare
  │                                       │   (video, ref_image)       │   ★ 只有这一次
  │                                       │◄───── Sim ────────────────┤
  │                                       │                            │
  │                                       ├─ 审计表写 similarity（不出接口）│
  │◄──── token + profile ─────────────────┤                            │
```

**登录只需 1 次云调用**，比 v1 少一半。

---

## 登录后落地页：应用主页（占位，待接真系统）

登录成功不再停在「完成」卡片，而是进入一个应用主页壳。三条路径都汇到同一个入口：

| 进入路径 | 时机 |
|---|---|
| `enterApp('password')` | 密码登录成功，且该账号**已绑定**人脸 |
| `enterApp('bind')` | 人脸录入成功（首次开通）→ 顶部弹一条「下次可刷脸」的横幅 |
| `enterApp('face')` | 刷脸登录成功 |
| `enterApp('resume')` | 刷新页面时 localStorage 里的 token 仍有效，直接回到主页 |

主页结构：顶部栏（用户名 / 退出登录）+ 左侧占位导航 + 中间**业务系统挂载位** + 底部「账号与安全」（可一键关闭人脸登录，走 `/face/unbind`）。

**接入真系统只需改一行**，页面顶部：

```js
const APP_URL = '';        // 留空 → 显示占位说明；填上 → 中间区域变成 iframe
```

也可以运行时挂载：

```js
window.mountApp('https://your-app.example.com');
```

`/api/v1/auth/profile` 相应增加了 `last_login`（`{method: 'face'|'password', at}`），
密码登录现在也写审计（`action='password_login'`），否则主页的「登录时间」只有刷脸记录。

---

## 目录结构

```
face-python-sdk-demo/
├── face/
│   ├── base.py               # FaceService 抽象 + 数据模型 + 统一错误码 + 合并调用
│   ├── factory.py            # Provider 工厂（延迟加载 + 生产环境拦截 mock）
│   ├── store.py              # SQLite：用户 / 模板 / 会话 / 审计
│   ├── env.py                # .env 加载 + 密钥脱敏（脚本共用）
│   └── providers/
│       ├── mock.py           # 本地假实现，双路径 + 合并调用
│       ├── tencent.py        # 腾讯云：faceid.LivenessCompare + iai 建库
│       ├── baidu.py          # 百度：视频活体 + search 库内比对（零原图）
│       └── wechat.py         # 微信：实名核身（不产出模板）
├── api/main.py               # FastAPI：账号 + 录入 + 刷脸登录 + 解绑 + 自检
├── examples/
│   ├── demo_mock.py          # 离线演示：不装 SDK、不要 Key
│   ├── demo_tencent.py       # 走抽象层的腾讯云演示（含活体）
│   ├── realcall_tencent.py   # 裸 SDK 真实调用，看腾讯云原始回包
│   └── realcall_baidu.py     # 裸 HTTP 真实调用，看百度原始回包
├── scripts/
│   ├── preflight.py          # ★ 启动前体检：依赖 / 加密密钥 / 端口 / .env 换行
│   ├── liveness_probe.py     # ★ 活体专项探针：L0/L1/L2 三层 + 照片攻击测试
│   ├── export_openapi.py     # ★ 导出 docs/openapi.json + .yaml（离线，不用起服务）
│   ├── seal_backup.py        # ★ 明文备份加密归档 / --open 还原（替换「删了就没回滚」）
│   ├── migrate_ref_image_crypto.py  # 历史明文基准照 → 密文迁移（含 VACUUM 清残留）
│   └── prep_image.py         # 照片压缩（长边 ≤1280、≤1MB）
├── tests/
│   ├── selftest.py           # 函数级自测（23 项，离线可跑）
│   ├── http_e2e.py           # HTTP 端到端（需服务在跑）
│   ├── compliance.py         # 合规验收（数据层 10 项 + 接口层 12 项）
│   └── fixtures/             # 本地素材（人脸照/视频，已 gitignore）
├── docs/
│   ├── API.md                # ★ 接口文档：参数、响应示例、错误码全表、合规约束
│   ├── openapi.json / .yaml  # ★ 机器可读规范（scripts/export_openapi.py 生成）
│   ├── 腾讯云接入.md          # SDK 获取与开通步骤
│   ├── 人脸信息处理规则.md     # 正式告知文本（与 /legal/face-policy 页面同源内容）
│   └── 变更记录-v1到v2.md     # 9 条历史修复的来龙去脉
├── web/
│   ├── index.html            # 前端页面（登录 → 引导 → 单独同意 → 采集 → 主页）
│   └── legal-face.html       # 《人脸信息处理规则》页面（/legal/face-policy）
├── data/face.db              # SQLite（首次运行自动创建，已 gitignore）
├── .env.example              # 配置模板
├── start.bat / start.sh      # 一键启动（只负责调 preflight + 起 uvicorn）
└── requirements.txt
```

前端在 `web/index.html`，由后端 `/` 直接返回（同源，无跨域问题）。
路径可用 `FRONTEND_HTML` 覆盖；默认先找仓库内 `web/index.html`，再兼容放在仓库同级的旧布局。

---

## 接口清单

> **完整版**：[docs/API.md](docs/API.md) —— 逐端点请求参数、成功响应示例、错误码全表、合规约束。
> **机器可读版**：`docs/openapi.json` / `docs/openapi.yaml`（OpenAPI 3.1，15 个路径）。
> 重新生成：`python scripts/export_openapi.py`；对外发布加 `--public`，会去掉 `demo/seed` 与 `debug/selfcheck`。
> 服务运行中也可访问 `/docs`（Swagger UI）、`/redoc`、`/openapi.json`。

表单接口用 `application/x-www-form-urlencoded`，带文件的用 `multipart/form-data`；**发 JSON 一律 422**。

| 方法 | 路径 | 请求 | 说明 |
|---|---|---|---|
| GET | `/health` | — | provider 能力 + 调用计数（`merged_call` 表示是否合并）；`degraded=true` 表示当前不是你要的实现（未配置回落 mock，或初始化失败降级），`degraded_reason` 给出原因 |
| GET | `/api/v1/debug/selfcheck` | — | 云端连通性自检（会真实调一次云）：卡在密钥/开通/网络哪一环 |
| POST | `/api/v1/demo/seed` | — | 建演示账号 `demo`，响应含明文密码（仅开发用） |
| POST | `/api/v1/auth/register` | form `username, password` | 密码 ≥ 6 位；重名 409 |
| POST | `/api/v1/auth/login` | form `username, password` | 密码登录 → token；错误统一 401 |
| GET | `/api/v1/auth/profile` | query `token` | 当前用户信息（`face_bound`、`template_provider`、`face_data`、`consent`、`last_login`） |
| POST | `/api/v1/auth/logout` | form `token`（可空） | 幂等，无效 token 也返回 ok |
| POST | `/api/v1/consent/grant` | form `token, scopes?, policy_version?` | `scopes` 默认两者都记；版本不符 409 |
| POST | `/api/v1/consent/revoke` | form `token, scopes?` | `scopes` 空=撤回全部；**只要有模板就连带删除** |
| GET | `/api/v1/consent` | query `token` | 当前同意状态、文案版本、`needs_consent` |
| POST | `/api/v1/account/delete` | form `token, password` | 注销：级联删四表 + 审计去标识化；密码错 403 |
| POST | `/api/v1/face/bind` | multipart `token, image, video` | 录入：**无有效同意时 403 `CONSENT_REQUIRED`** |
| POST | `/api/v1/face/unbind` | form `token` | 关闭人脸登录（删模板 + 云删 + 撤回全部同意） |
| POST | `/api/v1/face/login` | multipart `username, video` | 刷脸登录，无需 token；失败为 **200 + `ok:false`** |
| GET | `/legal/face-policy` | — | 《人脸信息处理规则》页面 |

### 两个 scope

| scope | 含义 | 必要条件 |
|---|---|---|
| `face_login` | 采集人脸用于快捷登录 | 录入时必需（所有 provider） |
| `third_party_compare` | 为比对向受托方（腾讯/百度）传输人脸图像 | **录入与刷脸登录都必需**，仅 `FACE_PROVIDER != mock` 时要求 |

只撤回 `third_party_compare` 也会让刷脸不可用——因为比对本身就要把图发给厂商。
`GET /api/v1/consent` 的 `required_scopes` 会随 provider 变化，前端应照返回值渲染，不要硬编码。

### 统一的业务失败结构（HTTP 200）

```json
{
  "ok": false,
  "stage": "liveness",
  "error_code": "NOT_MATCH",
  "message": "和录入的人脸不一致，请确认是本人"
}
```

注意：**`CONSENT_REQUIRED` 在 `/face/bind` 是 403，在 `/face/login` 是 200**——按状态码分流会漏。

`stage` 取值（9 个）：`validate` / `consent` / `detect` / `liveness_silent` / `liveness` / `bind` / `precheck` / `compare` / `dispatch`

`error_code` 共 16 个（含 5 个由 api 层直接产生的业务码），全表见 [docs/API.md 第 1 节](docs/API.md#1-错误码总表)。最常遇到的是这五个：

| error_code | HTTP | 含义 | 客户端动作 |
|---|---|---|---|
| `NOT_BOUND` | 200 | 没录人脸，或基准照已过保留期 | 密码登录后重新开启 |
| `PROVIDER_MISMATCH` | 200 | 模板来自其他厂商（切换过 provider） | 密码登录后「重新采集」 |
| `CONSENT_REQUIRED` | 403 / 200 | 缺当前版本有效同意 | 重新走同意弹窗 |
| `POLICY_VERSION_MISMATCH` | 409 | 前端持有的文案版本过期 | 刷新页面重新同意 |
| `REF_IMAGE_UNREADABLE` | 200 | 基准照解密失败 | 重新录入 |

`path` 取值（写进审计，用来回溯「这一单是怎么比出来的」）：

| path | 含义 |
|---|---|
| `merged_compare` | **单次调用**：视频 + 基准照 → 活体与比对一次算完（腾讯 `LivenessCompare`、mock） |
| `template_hosting` | 录入：模板写进厂商人像库（`iai.CreatePerson` / `faceset/user/add`） |
| `template_hosting_search` | 百度：库内 `search` 带 `user_id` 做 1:1，**不需要原图** |
| `two_step` | 百度：先视频活体、再比对，两步（活体失败也标这个） |
| `match_two_images` | 两张图直接比，不查库 |
| `local_vector` | 本地特征向量比对（provider 声明支持时） |

---

## v1 → v2 修复清单

9 条修复的来龙去脉（含真实云调用下必然失败的三条）已移到 [docs/变更记录-v1到v2.md](docs/变更记录-v1到v2.md)。

---

## 三条红线在代码里的落点

| 红线 | 落点 |
|---|---|
| 特征向量不下发前端 | `FeatureResult.vector` 无任何序列化路径；`/bind`、`/login` 响应里都没有 vector（测试项已覆盖） |
| 相似度只落审计 | `CompareResult.similarity` → `store.audit()`；`/login` 响应不含 similarity（测试项已覆盖） |
| 统一错误码 | 所有 provider 返回 `FaceErrorCode`；`_classify_error()` 统一翻译厂商异常 |

---

## 合规落点（可验收）

对应《人脸登录-合规整改方案》的 G1~G8，每一条都能用命令验证：

| 要求 | 落点 | 怎么验 |
|---|---|---|
| 同意可溯源 | `consents` 表：`user_id / scope / policy_version / granted_at / revoked_at / evidence` | `GET /api/v1/consent`；`tests/compliance.py` 验收 1 |
| 无同意不得采集 | `/face/bind` 前置校验，缺同意返回 **403 `CONSENT_REQUIRED`**，且在读上传之前就拦下 | 验收 6 |
| 加密存储 | `face/crypto.py`（AES-256-GCM，AAD 绑 `user_id`） | 库文件搜不到 JPEG 头，验收 2 |
| 最短保留期 | `ref_image_expire_at` + 启动清理 + 每日循环（`PURGE_INTERVAL_SECONDS`） | 验收 2、审计 `ref_image_purged` |
| 撤回即删 | `/consent/revoke` 与 `/face/unbind` 都写 `revoked_at`，同时删本地模板与云端人像 | 验收 3 |
| 告知可获取 | `/legal/face-policy` 真实页面（原先是 `javascript:;` 空链接） | 浏览器打开 |
| 删除权完整 | `POST /api/v1/account/delete`：级联删四表 + `audit` 去标识化为 `anon_<hash>` | 验收 4 |
| 第三方告知 | 授权弹窗新增「是否涉及第三方」条目，明确受托方与不传输字段 | 页面截图 |
| 文案版本化 | `FACE_POLICY_VERSION`；版本不符的同意请求返回 409，旧同意自动失效 | compliance.py |

跑全部验收：

```bash
SKIP_HTTP=1 python tests/compliance.py        # 数据层（离线）
python tests/compliance.py                    # 接口层（需 mock 服务在跑）
```

> 接口层只在 `provider=mock` 时跑录入链路——真实云调用按次计费，测试不该烧钱。

---

## 上线前必做

**已完成（合规整改 2026-12-07）**

- [x] `.env` 已 gitignore，密钥不入仓库
- [x] 基准照 AES-256-GCM 加密 + 30 天保留期 + 到期自动清理
- [x] 单独同意服务端留痕，无同意时 `/face/bind` 返回 403
- [x] 撤回同意即删（本地 + 云端），并记录撤回时间
- [x] 账号注销（级联删除 + 审计去标识化）
- [x] 《人脸信息处理规则》真实页面

**仍待办**

- [ ] 配 `PRODUCTION=1`
- [ ] **失败锁定**：连续 5 次失败锁 15 分钟（方案写了，代码里还没实现，这是目前最大的功能缺口）
- [ ] **阈值标定**：用同人/他人各 20 组样本跑分布，替换照抄的 `90`
- [ ] 云账号按次计费：给接口加**频率限制**（防恶意刷导致账单暴涨）
- [ ] `/health` 接入监控：`provider != 预期` 就告警
- [ ] SQLite 换 PostgreSQL（多实例部署必备）
- [ ] 加 `HTTPS`（摄像头 API 在非 localhost 下强制要求安全上下文）
- [ ] 与腾讯云/百度签署 DPA、完成 PIA 报告、等保二级测评
- [ ] 处理人脸信息达 10 万人时向省级网信部门备案

---

## 关于基准照的存储（必须知道）

「活体+比对合并成一次调用」需要一张参考图，所以腾讯路径会保留**一张**基准照。

当前实现（已按合规要求改造）：

- **可空**：百度/微信路径只需要 `face_token`，`ref_image` 写 `NULL`——零原图。
- **必加密**：落库前先压缩到最长边 480px（顺带丢弃 EXIF），再 AES-256-GCM 加密；
  库里不允许出现明文图，`PRODUCTION=1` 缺密钥直接拒绝启动。
- **有期限**：`ref_image_expire_at` 默认 30 天，到期由 `purge_expired_ref_images()` 清空并写审计。
  到期后腾讯路径下次刷脸会要求重新录入——这是保留期的必然代价。
- **搬不动**：AAD 绑定 `user_id`，把 A 的密文改到 B 名下会解密失败。

仍可继续优化的方向：

- 把密文从 SQLite 挪到对象存储（COS + KMS），库里只留对象 key；
- 若改用 `iai.VerifyPerson` 这类「查库比对」接口，可完全不留本地图，
  代价是活体与比对变成两次调用（计费与延迟都上升）。