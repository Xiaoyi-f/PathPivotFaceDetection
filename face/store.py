"""
本地持久化存储（SQLite）。

为什么单独抽出来
--------------
v1 的模板存在 provider 的内存 dict 里：uvicorn --workers 4 或 --reload 之后
「录入完立刻登录会提示未录入」。这里把「用户 / 人脸模板 / 会话 / 审计」
放到 SQLite 里持久化，进程重启不丢。

合规注意
-------
- 绝不存原始照片/视频进数据库。基准照只在录入那一次用于「活体+比对」，
  之后只保留厂商返回的 face_id 与最小元数据；如确需保留基准照，
  必须加密（见 face/crypto.py）并设保留期。
- 相似度分数只写审计表，不出接口。
- 同意必须可溯源：consents 表记录谁、何时、同意了哪个文案版本。
  前端勾选而服务端无记录，等于没同意（无法举证）。
- 注销时 audit 不删除但去标识化：审计属「处理情况记录」，
  依《个保法》第 56 条需留存，但不该继续指向一个可识别的自然人。
"""
from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       TEXT PRIMARY KEY,
    username      TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    display_name  TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS face_templates (
    user_id        TEXT PRIMARY KEY,
    template_id    TEXT NOT NULL,           -- 厂商侧 face_id（或本地 tpl_xxx）
    model_version  TEXT NOT NULL DEFAULT '',
    provider       TEXT NOT NULL,
    bound_at       REAL NOT NULL,
    -- 基准照：仅供「活体+比对」当参考图。
    -- 三条约定的合规约束（见 docs/合规整改方案）：
    --   ① 可空：百度/微信路径根本不需要基准照，不该白存
    --   ② 必须密文：写入前经 face.crypto.seal_image()，库里不允许出现明文图
    --   ③ 必须有期限：ref_image_expire_at 到期由 purge_expired_ref_images() 置空
    ref_image            BLOB,
    ref_image_expire_at  REAL,
    ref_image_enc        TEXT NOT NULL DEFAULT '',   -- 'FRIMG1' 表示已加密
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

-- 同意留痕：《个保法》第 29 条要求敏感个人信息取得单独同意，
-- 且处理者要能证明「取得过」。只有前端勾选、服务端零记录，
-- 在监管问询时无法举证。
CREATE TABLE IF NOT EXISTS consents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        TEXT NOT NULL,
    scope          TEXT NOT NULL,            -- face_login / third_party_compare
    policy_version TEXT NOT NULL,            -- 文案版本号，改版即旧同意失效
    granted_at     REAL NOT NULL,
    revoked_at     REAL,                     -- 非空表示已撤回（保留历史，不物理删）
    evidence       TEXT NOT NULL DEFAULT ''  -- UA + IP 的哈希摘要，不存原始 IP
);

CREATE INDEX IF NOT EXISTS idx_consents_user ON consents(user_id, scope);

CREATE TABLE IF NOT EXISTS audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    user_id     TEXT,
    action      TEXT NOT NULL,             -- bind / login / wechat_login / unbind / face_login
    provider    TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '',
    matched     INTEGER NOT NULL DEFAULT 0,
    error_code  TEXT NOT NULL DEFAULT '',
    similarity  REAL,                      -- 只落审计，绝不出接口
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT ''
);
"""

# 需要留痕的同意范围。scope 是可扩展的，将来接「未成年监护人同意」也走这张表。
SCOPE_FACE_LOGIN = "face_login"                  # 采集人脸用于快捷登录
SCOPE_THIRD_PARTY = "third_party_compare"        # 为完成比对而向受托方传输图像


@dataclass
class User:
    user_id: str
    username: str
    display_name: str


@dataclass
class Template:
    user_id: str
    template_id: str
    model_version: str
    provider: str
    bound_at: float


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    # ---------------- 迁移

    def _migrate(self) -> None:
        """把老库升级到「ref_image 可空 + 有期限 + 有加密标记」。

        SQLite 不能直接去掉列的 NOT NULL，只能重建表：
        建新表 → 拷数据 → 删旧表 → 改名。整个过程在一个事务里，
        中途失败会整体回滚，不会留下半张表。
        """
        cols = {
            r["name"]: r
            for r in self._conn.execute("PRAGMA table_info(face_templates)")
        }
        if not cols:
            return

        if cols.get("ref_image") is not None and cols["ref_image"]["notnull"] == 1:
            self._conn.executescript(
                """
                BEGIN;
                CREATE TABLE face_templates__new (
                    user_id              TEXT PRIMARY KEY,
                    template_id          TEXT NOT NULL,
                    model_version        TEXT NOT NULL DEFAULT '',
                    provider             TEXT NOT NULL,
                    bound_at             REAL NOT NULL,
                    ref_image            BLOB,
                    ref_image_expire_at  REAL,
                    ref_image_enc        TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                );
                INSERT INTO face_templates__new
                    (user_id, template_id, model_version, provider, bound_at, ref_image)
                SELECT user_id, template_id, model_version, provider, bound_at, ref_image
                FROM face_templates;
                DROP TABLE face_templates;
                ALTER TABLE face_templates__new RENAME TO face_templates;
                COMMIT;
                """
            )
            cols = {
                r["name"]: r
                for r in self._conn.execute("PRAGMA table_info(face_templates)")
            }

        for name, ddl in (
            ("ref_image_expire_at", "ALTER TABLE face_templates ADD COLUMN ref_image_expire_at REAL"),
            ("ref_image_enc", "ALTER TABLE face_templates ADD COLUMN ref_image_enc TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in cols:
                self._conn.execute(ddl)
        self._conn.commit()

    # ---------------- 用户

    def create_user(self, user_id: str, username: str, password_hash: str, display_name: str = "") -> None:
        self._conn.execute(
            "INSERT INTO users(user_id, username, password_hash, display_name, created_at) "
            "VALUES (?,?,?,?,?)",
            (user_id, username, password_hash, display_name or username, time.time()),
        )
        self._conn.commit()

    def get_user_by_username(self, username: str) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()

    def get_user(self, user_id: str) -> Optional[User]:
        r = self._conn.execute(
            "SELECT user_id, username, display_name FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return User(r["user_id"], r["username"], r["display_name"]) if r else None

    # ---------------- 人脸模板

    def upsert_template(
        self, user_id: str, template_id: str, model_version: str,
        provider: str, ref_image: Optional[bytes] = None,
        ref_image_expire_at: Optional[float] = None,
        ref_image_enc: str = "",
    ) -> None:
        """写入模板。

        `ref_image` 允许为空：百度路径只需 face_token，不该白存原图。
        传进来的必须是**已加密**的密文（见 face/crypto.py），
        存储层不做加密，避免「有人绕过 crypto 直接写明文」的错觉。
        """
        self._conn.execute(
            "INSERT INTO face_templates(user_id, template_id, model_version, provider, "
            "bound_at, ref_image, ref_image_expire_at, ref_image_enc) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "template_id=excluded.template_id, model_version=excluded.model_version, "
            "provider=excluded.provider, bound_at=excluded.bound_at, "
            "ref_image=excluded.ref_image, "
            "ref_image_expire_at=excluded.ref_image_expire_at, "
            "ref_image_enc=excluded.ref_image_enc",
            (
                user_id, template_id, model_version, provider, time.time(),
                ref_image, ref_image_expire_at, ref_image_enc,
            ),
        )
        self._conn.commit()

    def get_template(self, user_id: str) -> Optional[Template]:
        r = self._conn.execute(
            "SELECT user_id, template_id, model_version, provider, bound_at "
            "FROM face_templates WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not r:
            return None
        return Template(
            r["user_id"], r["template_id"], r["model_version"], r["provider"], r["bound_at"]
        )

    def get_ref_image(self, user_id: str) -> Optional[bytes]:
        r = self._conn.execute(
            "SELECT ref_image FROM face_templates WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not r or r["ref_image"] is None:
            return None
        return bytes(r["ref_image"])

    def set_ref_image(
        self, user_id: str, blob: Optional[bytes],
        expire_at: Optional[float] = None, enc: str = "",
    ) -> None:
        """单独更新基准照（迁移脚本、定期轮换都用它）。"""
        self._conn.execute(
            "UPDATE face_templates SET ref_image = ?, ref_image_expire_at = ?, "
            "ref_image_enc = ? WHERE user_id = ?",
            (blob, expire_at, enc, user_id),
        )
        self._conn.commit()

    def describe_ref_image(self, user_id: str) -> dict:
        """只描述形状，不解密、不返回明文——给诊断接口用。"""
        r = self._conn.execute(
            "SELECT ref_image, ref_image_expire_at, ref_image_enc "
            "FROM face_templates WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not r or r["ref_image"] is None:
            return {"present": False}
        return {
            "present": True,
            "bytes": len(r["ref_image"]),
            "encoded_as": r["ref_image_enc"] or "plain",
            "expire_at": r["ref_image_expire_at"],
        }

    def iter_ref_images(self):
        """遍历所有已存基准照（迁移 / 校验脚本用）。逐条 yield，避免一次性载入。"""
        rows = self._conn.execute(
            "SELECT user_id, ref_image FROM face_templates WHERE ref_image IS NOT NULL"
        ).fetchall()
        for r in rows:
            yield r["user_id"], bytes(r["ref_image"])

    def purge_expired_ref_images(self, now: Optional[float] = None) -> list[str]:
        """删除到期基准照：只清图，保留 template_id 与账号关系。

        为什么不清整行：厂商侧的人像还在，账号仍是「已开启人脸登录」，
        只是本地不再保留比对图。到期后腾讯路径下次刷脸会要求重新录入，
        这是保留期约束换来的代价（见合规方案 D1）。

        返回被清理的 user_id：调用方要逐个写审计（合规要求「清理」可追溯）。
        因此先查后改，而不是只看 rowcount——审计需要知道清的是谁。
        """
        now = time.time() if now is None else now
        rows = self._conn.execute(
            "SELECT user_id FROM face_templates WHERE ref_image IS NOT NULL "
            "AND ref_image_expire_at IS NOT NULL AND ref_image_expire_at <= ?",
            (now,),
        ).fetchall()
        if not rows:
            return []

        ids = [r["user_id"] for r in rows]
        self._conn.execute(
            "UPDATE face_templates SET ref_image = NULL, ref_image_enc = '' "
            "WHERE ref_image IS NOT NULL AND ref_image_expire_at IS NOT NULL "
            "AND ref_image_expire_at <= ?",
            (now,),
        )
        self._conn.commit()
        return ids

    def delete_template(self, user_id: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM face_templates WHERE user_id = ?", (user_id,)
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ---------------- 同意留痕（合规：单独同意必须可溯源）

    def grant_consent(
        self, user_id: str, scope: str, policy_version: str, evidence: str = "",
    ) -> bool:
        """记录一次同意，返回是否真的新写了记录。

        幂等：同 scope、同版本、且未撤回时不重复插入——前端重复点击不该
        把表撑成流水账。版本一变则先撤回旧记录再插新的：旧同意必须失效，
        否则会出现「改了文案，用户却仍被旧同意覆盖」。
        """
        now = time.time()
        cur = self._conn.execute(
            "SELECT id, policy_version FROM consents "
            "WHERE user_id = ? AND scope = ? AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (user_id, scope),
        ).fetchone()
        if cur and cur["policy_version"] == policy_version:
            return False

        self._conn.execute(
            "UPDATE consents SET revoked_at = ? "
            "WHERE user_id = ? AND scope = ? AND revoked_at IS NULL",
            (now, user_id, scope),
        )
        self._conn.execute(
            "INSERT INTO consents(user_id, scope, policy_version, granted_at, evidence) "
            "VALUES (?,?,?,?,?)",
            (user_id, scope, policy_version, now, evidence[:500]),
        )
        self._conn.commit()
        return True

    def get_consent(self, user_id: str, scope: str) -> Optional[sqlite3.Row]:
        """当前有效的同意记录；已撤回则返回 None。"""
        return self._conn.execute(
            "SELECT id, scope, policy_version, granted_at, revoked_at, evidence "
            "FROM consents WHERE user_id = ? AND scope = ? AND revoked_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (user_id, scope),
        ).fetchone()

    def has_valid_consent(
        self, user_id: str, scope: str, policy_version: Optional[str] = None,
    ) -> bool:
        """有没有「当前版本」的有效同意。文案改版后旧同意自动不算数。"""
        row = self.get_consent(user_id, scope)
        if not row:
            return False
        return (not policy_version) or row["policy_version"] == policy_version

    def revoke_consent(self, user_id: str, scope: Optional[str] = None) -> int:
        """撤回同意：只写 revoked_at，不删记录。

        记录本身是举证材料（何时同意、同意哪版、何时撤回），
        删掉就变成「查无此人同意过」。
        """
        now = time.time()
        if scope:
            cur = self._conn.execute(
                "UPDATE consents SET revoked_at = ? "
                "WHERE user_id = ? AND scope = ? AND revoked_at IS NULL",
                (now, user_id, scope),
            )
        else:
            cur = self._conn.execute(
                "UPDATE consents SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now, user_id),
            )
        self._conn.commit()
        return cur.rowcount

    def list_consents(self, user_id: str) -> list[dict]:
        """导出用：含历史版本与撤回时间，评审时可直接交出去。"""
        rows = self._conn.execute(
            "SELECT scope, policy_version, granted_at, revoked_at, evidence "
            "FROM consents WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 注销

    def delete_account(self, user_id: str) -> dict:
        """账号注销：删掉能指向这个人的一切，但审计去标识化后留存。

        顺序有讲究：先删业务数据，再改 audit，最后删 users。
        users 一删，face_templates 的 FK CASCADE 会跟着走，但这里显式删了——
        每一步的 rowcount 都是验收证据（「确实删了几条」）。

        审计为何不删：《个保法》第 56 条要求留存处理情况记录，
        但不该继续指向一个可识别的自然人，所以换成不可逆假名并清空 detail。
        """
        anon = "anon_" + hashlib.sha256(f"anon|{user_id}".encode("utf-8")).hexdigest()[:16]
        stats = {}
        stats["consents"] = self._conn.execute(
            "DELETE FROM consents WHERE user_id = ?", (user_id,)
        ).rowcount
        stats["face_templates"] = self._conn.execute(
            "DELETE FROM face_templates WHERE user_id = ?", (user_id,)
        ).rowcount
        stats["sessions"] = self._conn.execute(
            "DELETE FROM sessions WHERE user_id = ?", (user_id,)
        ).rowcount
        stats["audit_anonymized"] = self._conn.execute(
            "UPDATE audit SET user_id = ?, detail = '' WHERE user_id = ?", (anon, user_id)
        ).rowcount
        stats["user"] = self._conn.execute(
            "DELETE FROM users WHERE user_id = ?", (user_id,)
        ).rowcount
        self._conn.commit()
        return stats

    # ---------------- 会话

    def create_session(self, token: str, user_id: str, ttl: int = 3600) -> None:
        now = time.time()
        self._conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            (token, user_id, now, now + ttl),
        )
        self._conn.commit()

    def session_user(self, token: str) -> Optional[User]:
        r = self._conn.execute(
            "SELECT user_id, expires_at FROM sessions WHERE token = ?", (token,)
        ).fetchone()
        if not r or r["expires_at"] < time.time():
            return None
        return self.get_user(r["user_id"])

    def drop_session(self, token: str) -> None:
        self._conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        self._conn.commit()

    # ---------------- 审计

    def audit(
        self, action: str, user_id: str | None = None, provider: str = "",
        path: str = "", matched: bool = False, error_code: str = "",
        similarity: float | None = None, latency_ms: int = 0, detail: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT INTO audit(ts, user_id, action, provider, path, matched, error_code, "
            "similarity, latency_ms, detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                time.time(), user_id, action, provider, path,
                int(matched), error_code, similarity, latency_ms, detail[:500],
            ),
        )
        self._conn.commit()

    def recent_audit(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT ts, user_id, action, provider, path, matched, error_code, latency_ms "
            "FROM audit ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def last_auth(self, user_id: str) -> dict | None:
        """最近一次成功登录（密码或刷脸），给应用主页展示用。

        只认 matched=1 且无错误码的记录——失败尝试不该被当成"上次登录"。
        """
        r = self._conn.execute(
            "SELECT ts, action, provider FROM audit "
            "WHERE user_id = ? AND action IN ('login','password_login') "
            "AND matched = 1 AND (error_code = 'OK' OR error_code = '') "
            "ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if not r:
            return None
        return {"ts": r["ts"], "action": r["action"], "provider": r["provider"]}

    def close(self) -> None:
        """关闭连接。Windows 下连接不关，WAL 文件会一直被占用，删不掉。"""
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass