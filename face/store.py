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
  之后只保留厂商返回的 face_id 与最小元数据；如需基准照复查，
  应在对象存储里加密保存并设置保留期，而不是塞进业务库。
- 相似度分数只写审计表，不出接口。
"""
from __future__ import annotations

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
    -- 基准照：仅供「活体+比对」当参考图。生产环境应改为加密对象存储，
    -- 这里为了本机演示闭环才落库；见 README「基准照怎么存」。
    ref_image      BLOB NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);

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
        provider: str, ref_image: bytes,
    ) -> None:
        self._conn.execute(
            "INSERT INTO face_templates(user_id, template_id, model_version, provider, bound_at, ref_image) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "template_id=excluded.template_id, model_version=excluded.model_version, "
            "provider=excluded.provider, bound_at=excluded.bound_at, ref_image=excluded.ref_image",
            (user_id, template_id, model_version, provider, time.time(), ref_image),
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
        return bytes(r["ref_image"]) if r else None

    def delete_template(self, user_id: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM face_templates WHERE user_id = ?", (user_id,)
        )
        self._conn.commit()
        return cur.rowcount > 0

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