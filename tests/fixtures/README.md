# 测试素材（不入库）

这里放**只在本地**跑的真人素材。整目录被 `.gitignore` 忽略，只有本文件会被提交。

## 为什么放这里而不是 `data/`

`data/` 是运行时目录（SQLite 库、日志），整个被忽略；而这里的文件是**手动跑示例脚本**时要传的入参。
两者语义不同，混在一起容易误提交。

## 需要自己准备的文件

| 文件名 | 内容 | 用途 |
|---|---|---|
| `face_a.jpg` | 一张正面照，长边 ≤1280、≤1MB | `realcall_tencent.py` / `realcall_baidu.py` 的录入照 |
| `face_b.jpg` | **同一个人**的另一张正面照 | 模拟「录入一张、登录另一张」，检验阈值 |
| `live.mp4` | 2~3 秒、正脸、轻微眨眼/转头，h264 编码 | `liveness_probe.py --video` 验证活体 |

压图用仓库自带脚本：

```bash
python scripts/prep_image.py "C:/path/to/你的照片.jpg"           # 输出 face_a.jpg
python scripts/prep_image.py "C:/path/to/另一张.jpg" tests/fixtures/face_b.jpg
```

## 注意

- **不要把这些文件提交到仓库**（尤其人脸照片，属于敏感个人信息）。
- 素材只用于本地验证，不要用于演示或对外分享。
- `tests/selftest.py` 与 `tests/http_e2e.py` **不依赖**这里的文件，它们用合成字节，可离线跑。
