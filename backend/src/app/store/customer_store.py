"""客户档案、对话流水、轨迹与审计的存储层：**只面向 Postgres**。

早期版本带过 SQLite 分支（单文件、零外部依赖），现在已经删掉，理由写在 ADR 里：
一个部署只有一处业务库，两套方言会让「本地跑通、线上不对」成为常态，
而 SQLite 的单写锁也撑不住多副本。代价是本地与 CI 都必须先有一个 Postgres。

由此收敛掉四处方言差异，全部只剩一种写法：

1. 占位符：统一写 ``?``，落库前由 ``_sql`` 翻成 psycopg 的 ``%s``（只此一处转换）；
2. 灌种子的 upsert：``ON CONFLICT (id) DO UPDATE``；
3. 幂等插入：``ON CONFLICT DO NOTHING``；
4. 会话序号 ``seq``：``MAX(seq)+1`` 并发下会撞唯一索引，靠重试收敛。

并发模型没变：单连接 + 进程内锁。多副本部署时每个副本各持一条连接，
靠数据库的行锁与唯一索引保证正确性。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from app.core.errors import ValidationError
from app.security.masking import mask_pii

SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    id_card TEXT NOT NULL,
    advisor TEXT NOT NULL,
    last_interaction_at TEXT
);
CREATE TABLE IF NOT EXISTS assets (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    product TEXT NOT NULL,
    status TEXT NOT NULL,
    expires_at TEXT,
    premium_cents INTEGER NOT NULL DEFAULT 0,
    dedupe_key TEXT
);
-- uq_assets_dedupe 不放这里：SCHEMA 是一整串先执行的，老库的 assets 还没有
-- dedupe_key 列，索引会比 ADD COLUMN 先跑、直接报 column does not exist。
-- 索引统一在 _COLUMN_PATCHES 里建（先 ALTER 补列，再建索引）。
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    title TEXT NOT NULL,
    due_at TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    dedupe_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(name);
CREATE INDEX IF NOT EXISTS idx_assets_contact ON assets(contact_id);
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    idem_key TEXT,
    result TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_customer ON tasks(customer_name);
CREATE INDEX IF NOT EXISTS idx_actions_thread ON actions(thread_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_actions_idem ON actions(idem_key) WHERE idem_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    meta TEXT,
    tenant_id TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_messages_thread_seq ON messages(thread_id, seq);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, seq);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    seq BIGINT NOT NULL,
    trace_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    task_id TEXT,
    node TEXT NOT NULL,
    tool TEXT,
    tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_ms DOUBLE PRECISION NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    tenant_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_trace ON runs(trace_id, seq);
CREATE TABLE IF NOT EXISTS thread_memory (
    thread_id TEXT PRIMARY KEY,
    slots TEXT NOT NULL,
    covered_seq INTEGER NOT NULL DEFAULT 0,
    chars_covered INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

# 白名单：表名/列名不参与 SQL 拼接，静态扫描（bandit B608）也不会报
_RAW_QUERIES = {
    "contacts": "SELECT * FROM contacts",
    "assets": "SELECT * FROM assets",
}

# 允许改的列也走白名单：(表, 列) -> SQL。没有这条约束，就等于把「改哪一列」交给调用方。
_UPDATES = {
    ("contacts", "last_interaction_at"): "UPDATE contacts SET last_interaction_at = ? WHERE id = ?",
    ("assets", "status"): "UPDATE assets SET status = ? WHERE id = ?",
}

# 灌种子：同一个 id 写第二次是「覆盖」而不是报错
_SEED_UPSERT: dict[str, str] = {
    "contacts": (
        "INSERT INTO contacts (id, name, phone, id_card, advisor, last_interaction_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
        "name = EXCLUDED.name, phone = EXCLUDED.phone, id_card = EXCLUDED.id_card, "
        "advisor = EXCLUDED.advisor, last_interaction_at = EXCLUDED.last_interaction_at"
    ),
    "assets": (
        "INSERT INTO assets (id, contact_id, product, status, expires_at, premium_cents) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
        "contact_id = EXCLUDED.contact_id, product = EXCLUDED.product, "
        "status = EXCLUDED.status, expires_at = EXCLUDED.expires_at, "
        "premium_cents = EXCLUDED.premium_cents"
    ),
}

_INSERT_TASK_IGNORE = (
    "INSERT INTO tasks "
    "(id, customer_name, title, due_at, status, dedupe_key, created_at) "
    "VALUES (?, ?, ?, ?, 'open', ?, ?) ON CONFLICT DO NOTHING"
)

# 出单：assets 既是「已成交保单」也是「这次出单的结果」，所以新单直接落这张表。
# 幂等靠 dedupe_key 上的唯一索引，重放撞键就什么都不写，返回同一行。
_DELETE_ASSET = "DELETE FROM assets WHERE id = ?"

_INSERT_ASSET_IGNORE = (
    "INSERT INTO assets "
    "(id, contact_id, product, status, expires_at, premium_cents, dedupe_key) "
    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING"
)

_INSERT_DECISION_IGNORE = (
    "INSERT INTO actions "
    "(id, thread_id, kind, status, detail, idem_key, result, created_at) "
    "VALUES (?, ?, 'confirm_task', ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING"
)

# 老库补列清单：只加列，幂等。新库由 SCHEMA 直接建全，跑这些语句是空转。
_COLUMN_PATCHES = (
    "ALTER TABLE actions ADD COLUMN IF NOT EXISTS idem_key TEXT",
    "ALTER TABLE actions ADD COLUMN IF NOT EXISTS result TEXT",
    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS deleted_at TEXT",
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS task_id TEXT",
    # 出单幂等键：老库靠这三条补上，不重建表
    "ALTER TABLE assets ADD COLUMN IF NOT EXISTS dedupe_key TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_assets_dedupe ON assets(dedupe_key) "
    "WHERE dedupe_key IS NOT NULL",
)

SEQ_RETRIES = 5


def masked_dsn(dsn: str) -> str:
    """把连接串里的密码换成 ``***``：日志、异常、启动信息都可能带出它。"""

    if "@" not in dsn or "//" not in dsn:
        return dsn
    head, tail = dsn.split("//", 1)
    credentials, _, host = tail.partition("@")
    user, _, _password = credentials.partition(":")
    return f"{head}//{user}:***@{host}"


# 进程内单调计数：给 runs 的同一轨迹排序用（时间戳在同一毫秒内不可靠）
_RUN_SEQ = itertools.count(1)


@dataclass(frozen=True, slots=True)
class Message:
    """一条对话流水。``seq`` 会话内自增，``meta`` 是证据（模型、召回、引用校验结果）。"""

    id: str
    thread_id: str
    seq: int
    role: str
    content: str
    meta: dict[str, object]
    tenant_id: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class ThreadMemory:
    """一段会话的压缩记忆：槽位 JSON + 已被压缩覆盖到的消息 seq。

    ``covered_seq`` 是水位线：小于等于它的消息不再进 prompt，但原文一行没删。
    """

    thread_id: str
    slots: str
    covered_seq: int
    chars_covered: int
    updated_at: str


@dataclass(frozen=True, slots=True)
class Run:
    """一次任务里一个节点的记账行。

    与 ``Message`` 的区别：消息是「人和系统说了什么」，run 是「系统内部做了什么」。
    前者要给人看、按轮存；后者要给统计用、按节点存——所以它是一张窄表，不是一段 JSON。
    """

    id: str
    seq: int
    trace_id: str
    thread_id: str
    task_id: str | None
    node: str
    tool: str | None
    tokens: int
    cost_usd: float
    duration_ms: float
    status: str
    tenant_id: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class Contact:
    """一行联系人。字段只读，取出来以后没人能就地改它。"""

    id: str
    name: str
    phone: str
    id_card: str
    advisor: str
    last_interaction_at: str


@dataclass(frozen=True, slots=True)
class Asset:
    id: str
    contact_id: str
    product: str
    status: str
    expires_at: str
    premium_cents: int
    # 只有「出单」写进来的新单才有幂等键；种子里的存量保单为 None
    dedupe_key: str | None = None


@dataclass(frozen=True, slots=True)
class Task:
    """一条跟进任务。``id`` 由 ``dedupe_key`` 派生，所以重放算出来也是同一个 id。"""

    id: str
    customer_name: str
    title: str
    due_at: str | None
    status: str
    dedupe_key: str
    created_at: str
    deleted_at: str | None = None


class CustomerStore:
    """客户、任务、审计与对话流水的读写入口（同步实现）。

    异步调用方用 ``asyncio.to_thread`` 包一层；单连接 + 进程内锁的并发模型没变，
    多副本部署时每个副本一条连接，正确性交给数据库的锁与唯一索引。
    """

    def __init__(self, dsn: str) -> None:
        if not dsn.strip():
            raise ValidationError(
                "业务库必须配置 app.store_dsn", details={"field": "app.store_dsn"}
            )
        self._dsn = dsn
        self._conn: Any = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 生命周期

    def open(self) -> CustomerStore:
        self._conn = self._open_postgres()
        return self

    def _open_postgres(self) -> Any:
        import psycopg
        from psycopg.rows import dict_row

        conn = psycopg.connect(self._dsn, autocommit=True, row_factory=dict_row)
        conn.execute(SCHEMA)
        # 老库补列：ADD COLUMN IF NOT EXISTS 原生幂等，不用查 information_schema。
        # 这是「最小迁移」——只加列、不改列、不删列；正式迁移交给 migrations/。
        for statement in _COLUMN_PATCHES:
            conn.execute(statement)
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def dsn(self) -> str:
        """只给日志与诊断用；密码部分在打日志前由 ``masked_dsn`` 盖掉。"""

        return self._dsn

    @property
    def conn(self) -> Any:
        if self._conn is None:
            raise ValidationError(
                "存储未打开：先调 open()", details={"store": masked_dsn(self._dsn)}
            )
        return self._conn

    @staticmethod
    def _sql(sql: str) -> str:
        """统一的 ``?`` 占位符翻译成 psycopg 的 ``%s``。整个文件只在这里做转换。"""

        return sql.replace("?", "%s")

    def _execute(self, sql: str, params: tuple[object, ...] = ()) -> Any:
        with self._lock:
            return self.conn.execute(self._sql(sql), params)

    # ------------------------------------------------------------------ 灌数据

    def load_seed(self, seed_dir: str | Path) -> tuple[int, int]:
        """从 ``seed/contacts.yaml`` 与 ``seed/assets.yaml`` 灌数据，返回各表行数。

        「写第二次就覆盖」≈ JPA 的 merge（upsert）：id 已存在就整行覆盖，而不是插入报错。
        """
        directory = Path(seed_dir)
        contacts = self._read_list(directory / "contacts.yaml", "contacts")
        assets = self._read_list(directory / "assets.yaml", "assets")

        with self._lock:
            for row in contacts:
                self.conn.execute(
                    self._sql(_SEED_UPSERT["contacts"]),
                    (
                        row["id"],
                        row["name"],
                        mask_pii(str(row["phone"])),
                        mask_pii(str(row["id_card"])),
                        row["advisor"],
                        row.get("last_interaction_at", ""),
                    ),
                )
            for row in assets:
                self.conn.execute(
                    self._sql(_SEED_UPSERT["assets"]),
                    (
                        row["id"],
                        row["contact_id"],
                        row["product"],
                        row["status"],
                        row.get("expires_at", ""),
                        int(row.get("premium_cents", 0)),
                    ),
                )
        return len(contacts), len(assets)

    @staticmethod
    def _read_list(path: Path, key: str) -> list[dict[str, str]]:
        if not path.exists():
            raise ValidationError(
                f"种子文件不存在：{path.name}", details={"path": str(path), "key": key}
            )
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        rows = payload.get(key) or []
        if not rows:
            raise ValidationError(f"种子文件为空：{path.name}", details={"path": str(path)})
        return rows

    # ------------------------------------------------------------------ 写入

    def record_interaction(self, contact_id: str, at: str) -> None:
        """更新「最近互动时间」。

        库是唯一真相源：这里改完，下一次查询立刻看到新值 —— 任何一层都不该缓存
        ``last_interaction_at``，否则「改库后再问」就会拿到旧答案。
        """
        self._update("contacts", "last_interaction_at", at, contact_id)

    def set_asset_status(self, asset_id: str, status: str) -> None:
        """更新资产状态（待续保 / 已续保 / 已失效…）。取值由业务方保证，这一层不校验枚举。"""
        self._update("assets", "status", status, asset_id)

    def add_asset(
        self,
        *,
        customer_name: str,
        product: str,
        status: str,
        premium_cents: int,
        expires_at: str | None,
        dedupe_key: str,
    ) -> Asset:
        """出单：把这次确认过的保单写进 ``assets``，同一个 ``dedupe_key`` 只落一行。

        三层保证与 ``add_task`` 同构：id 由 key 派生（``po-`` + sha256 前 12 位）、
        插入撞唯一键就忽略、``dedupe_key`` 上还有部分唯一索引。
        少任何一层，并发重放都会出两张保单——那比多一条待办严重得多。

        为什么按客户名而不是 contact_id：调用方（模型 / 图）手上只有名字，
        在这里解析一次，避免每个调用点各写一遍「查人 + 报错」。
        """

        if not dedupe_key.strip():
            raise ValidationError("dedupe_key 不能为空", details={"field": "dedupe_key"})
        if not customer_name.strip() or not product.strip():
            raise ValidationError(
                "客户名与产品名都不能为空",
                details={"field": "customer_name/product"},
            )
        if premium_cents < 0:
            raise ValidationError("保费不能为负", details={"field": "premium_cents"})
        contact = self.find_contact(customer_name)
        if contact is None:
            raise ValidationError(
                f"客户不存在，不能出单：{customer_name}",
                details={"field": "customer_name", "code": "NO_SUCH_CUSTOMER"},
            )
        asset_id = "po-" + hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:12]
        self._execute(
            _INSERT_ASSET_IGNORE,
            (
                asset_id,
                contact.id,
                product,
                status,
                expires_at,
                premium_cents,
                dedupe_key,
            ),
        )
        asset = self.get_asset(asset_id)
        if asset is None:
            raise ValidationError("出单后查不到保单", details={"asset_id": asset_id})
        return asset

    def drop_asset(self, asset_id: str) -> None:
        """物理删一行保单。**只给测试与评测收尾用**，业务代码不该调。

        为什么业务侧不提供删除：保单是财务凭证，正常流程只能「作废」（改状态），
        不能消失；这里存在只是为了跑完评测把数据清干净。
        """

        self._execute(_DELETE_ASSET, (asset_id,))

    def get_asset(self, asset_id: str) -> Asset | None:
        row = self._execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()
        return _to_asset(row) if row is not None else None

    def _update(self, table: str, column: str, value: str, row_id: str) -> None:
        query = _UPDATES.get((table, column))
        if query is None:
            raise ValidationError(
                f"不允许更新 {table}.{column}",
                details={"table": table, "column": column},
            )
        cursor = self._execute(query, (value, row_id))
        if cursor.rowcount == 0:
            raise ValidationError(
                f"要更新的行不存在：{row_id}",
                details={"table": table, "column": column, "id": row_id},
            )

    # ------------------------------------------------------------------ 查询

    def find_contact(self, name: str) -> Contact | None:
        """按姓名精确查。找不到返回 ``None``，由调用方决定怎么说「没找到」。"""
        row = self._execute("SELECT * FROM contacts WHERE name = ?", (name,)).fetchone()
        return _to_contact(row) if row else None

    def list_assets(self, contact_id: str) -> tuple[Asset, ...]:
        rows = self._execute(
            "SELECT * FROM assets WHERE contact_id = ? ORDER BY expires_at", (contact_id,)
        ).fetchall()
        return tuple(_to_asset(row) for row in rows)

    def contact_count(self) -> int:
        return int(self._execute("SELECT COUNT(*) AS count FROM contacts").fetchone()["count"])

    def list_contact_names(self) -> tuple[str, ...]:
        """已知客户名，按长度倒序：给"从一句话里认人"用。

        返回元组而不是列表：调用方只该拿去匹配，不该顺手改。
        长度倒序是调用方的排序提示，"张伟" 与 "张伟民" 同句时长的先匹配上。
        """
        rows = self._execute("SELECT name FROM contacts ORDER BY length(name) DESC").fetchall()
        return tuple(str(row["name"]) for row in rows)

    # ------------------------------------------------------------------ 跟进任务

    def add_task(
        self,
        *,
        customer_name: str,
        title: str,
        dedupe_key: str,
        due_at: str | None = None,
        created_at: str | None = None,
    ) -> Task:
        """幂等建任务：同一个 ``dedupe_key`` 无论写几次都只有一行、返回同一个 id。

        两层保证：id 由 key 派生（``tk-`` + sha256 前 12 位），插入忽略冲突，
        ``dedupe_key`` 上还有 UNIQUE 约束。少任何一层，并发重放都可能出两行。
        """

        if not dedupe_key.strip():
            raise ValidationError("dedupe_key 不能为空", details={"field": "dedupe_key"})
        if not customer_name.strip() or not title.strip():
            raise ValidationError(
                "客户名与任务标题都不能为空",
                details={"field": "customer_name/title"},
            )
        task_id = "tk-" + hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:12]
        created = created_at or datetime.now(UTC).isoformat(timespec="seconds")
        self._execute(
            _INSERT_TASK_IGNORE,
            (task_id, customer_name, title, due_at, dedupe_key, created),
        )
        task = self.get_task(task_id)
        if task is None:
            raise ValidationError("任务写入后查不到", details={"task_id": task_id})
        return task

    def get_task(self, task_id: str) -> Task | None:
        row = self._execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _to_task(row) if row is not None else None

    def close_task(self, task_id: str) -> Task | None:
        """逻辑删除：只改状态和时间，不删行。

        为什么不用物理删除：审计要能回答「这条待办是谁什么时候撤的」，报表要能算
        「本月建了多少、撤了多少」，误删还要能恢复。物理删掉这三件事全做不了。

        返回值语义：删掉了返回该任务；任务不存在、或已经是删除状态，返回 ``None``
        ——重复调用得到同一个结果，幂等由这条 UPDATE 自己保证（第二次影响 0 行）。
        """

        now = datetime.now(UTC).isoformat(timespec="seconds")
        cursor = self._execute(
            "UPDATE tasks SET status = 'deleted', deleted_at = ? "
            "WHERE id = ? AND status != 'deleted'",
            (now, task_id),
        )
        if cursor.rowcount == 0:
            return None
        return self.get_task(task_id)

    def find_open_task(self, customer_name: str) -> Task | None:
        """该客户最近一条未删除的任务。删除类指令先说"删哪条"，靠的就是它。"""

        row = self._execute(
            "SELECT * FROM tasks WHERE customer_name = ? AND status != 'deleted' "
            "ORDER BY created_at DESC LIMIT 1",
            (customer_name,),
        ).fetchone()
        return _to_task(row) if row is not None else None

    def list_tasks(
        self, customer_name: str | None = None, *, include_deleted: bool = False
    ) -> tuple[Task, ...]:
        """默认不返回已删除的任务：列表页给人看的，不该出现撤回的行。"""

        # 静态扫描（bandit B608）和 code review 都得替你紧张一次；
        # 这里条件只有「有没有客户名 × 要不要含已删」四种，穷举比拼接更安全也更好读。
        if customer_name is None and include_deleted:
            rows = self._execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
        elif customer_name is None:
            rows = self._execute(
                "SELECT * FROM tasks WHERE status != 'deleted' ORDER BY created_at"
            ).fetchall()
        elif include_deleted:
            rows = self._execute(
                "SELECT * FROM tasks WHERE customer_name = ? ORDER BY created_at",
                (customer_name,),
            ).fetchall()
        else:
            rows = self._execute(
                "SELECT * FROM tasks WHERE customer_name = ? AND status != 'deleted' "
                "ORDER BY created_at",
                (customer_name,),
            ).fetchall()
        return tuple(_to_task(row) for row in rows)

    def count_assets(self) -> int:
        """保单总行数：用例拿它验「确认后正好多一张」，比按客户名点算更省事。"""

        row = self._execute("SELECT count(*) AS count FROM assets").fetchone()
        return int(row["count"]) if row else 0

    def count_tasks(self, *, include_deleted: bool = False) -> int:
        if include_deleted:
            row = self._execute("SELECT count(*) AS count FROM tasks").fetchone()
        else:
            row = self._execute(
                "SELECT count(*) AS count FROM tasks WHERE status != 'deleted'"
            ).fetchone()
        return int(row["count"]) if row else 0

    # ------------------------------------------------------------------ 确认动作审计

    def append_message(
        self,
        *,
        thread_id: str,
        role: str,
        content: str,
        meta: dict[str, object] | None = None,
        tenant_id: str | None = None,
    ) -> str:
        """追加一条对话。**只追加，不更新、不删除**。

        内容在入口就脱敏（手机号 / 证件号 / 卡号），`meta` 里标 ``pii_masked``，
        审计能还原「这一轮出现过敏感信息」，但回查不到明文——明文要回查得走单独加密列。

        ``seq`` 在锁内算，保证同一会话的序号连续。Postgres 下锁只在本进程内有效，
        多进程仍可能算出同一个 ``seq``，所以撞唯一索引就重试——这条重试不是兜底，
        它是多副本部署下 ``seq`` 保持连续的唯一办法。
        """
        masked_content = mask_pii(content)
        stored_meta = dict(meta or {})
        if masked_content != content:
            stored_meta["pii_masked"] = True
        for attempt in range(SEQ_RETRIES):
            try:
                with self._lock:
                    row = self.conn.execute(
                        self._sql(
                            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq "
                            "FROM messages WHERE thread_id = ?"
                        ),
                        (thread_id,),
                    ).fetchone()
                    seq = int(row["next_seq"])
                    digest = hashlib.sha256(f"{thread_id}|{seq}|{role}".encode()).hexdigest()[:12]
                    message_id = "msg-" + digest
                    self.conn.execute(
                        self._sql(
                            "INSERT INTO messages (id, thread_id, seq, role, content, meta, "
                            "tenant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                        ),
                        (
                            message_id,
                            thread_id,
                            seq,
                            role,
                            masked_content,
                            json.dumps(stored_meta, ensure_ascii=False),
                            tenant_id,
                            datetime.now(UTC).isoformat(timespec="seconds"),
                        ),
                    )
                return message_id
            except self._conflict_errors() as exc:
                if attempt == SEQ_RETRIES - 1:
                    raise ValidationError(
                        "会话序号连续分配失败", details={"thread_id": thread_id}
                    ) from exc
        raise AssertionError("不可达：循环内必然 return 或 raise")

    def list_messages(self, thread_id: str) -> tuple[Message, ...]:
        """按序号取整个会话。审计与答错复现都从这里读。"""
        rows = self._execute(
            "SELECT * FROM messages WHERE thread_id = ? ORDER BY seq", (thread_id,)
        ).fetchall()
        return tuple(
            Message(
                id=str(row["id"]),
                thread_id=str(row["thread_id"]),
                seq=int(row["seq"]),
                role=str(row["role"]),
                content=str(row["content"]),
                meta=json.loads(row["meta"] or "{}"),
                tenant_id=row["tenant_id"],
                created_at=str(row["created_at"]),
            )
            for row in rows
        )

    def record_action(
        self, *, thread_id: str, kind: str, status: str, detail: str | None = None
    ) -> str:
        """记一条「人做过的决定」。这是审计留痕，不是业务事实，所以放得下重复。"""

        action_id = (
            "act-"
            + hashlib.sha256(
                f"{thread_id}|{kind}|{status}|{datetime.now(UTC).isoformat()}".encode()
            ).hexdigest()[:12]
        )
        self._execute(
            "INSERT INTO actions (id, thread_id, kind, status, detail, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                action_id,
                thread_id,
                kind,
                status,
                detail,
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
        return action_id

    def save_decision(
        self,
        *,
        thread_id: str,
        idem_key: str,
        status: str,
        result: str,
        detail: str | None = None,
    ) -> dict[str, str | None]:
        """把「这次确认的结论」按幂等键存下来；重放时原样读回去。

        id 由幂等键派生 + 冲突即忽略：同一请求写两次只有一行，
        且**第一次的结果不被覆盖**——重放要的是"原结果"，不是"最新结果"。
        """

        decision_id = "act-" + hashlib.sha256(idem_key.encode("utf-8")).hexdigest()[:12]
        self._execute(
            _INSERT_DECISION_IGNORE,
            (
                decision_id,
                thread_id,
                status,
                detail,
                idem_key,
                result,
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
        decision = self.get_decision(idem_key)
        if decision is None:
            raise ValidationError("决策写入后查不到", details={"idem_key": idem_key})
        return decision

    def get_decision(self, idem_key: str) -> dict[str, str | None] | None:
        row = self._execute("SELECT * FROM actions WHERE idem_key = ?", (idem_key,)).fetchone()
        return dict(row) if row is not None else None

    def list_actions(self, thread_id: str | None = None) -> tuple[dict[str, str | None], ...]:
        if thread_id is None:
            rows = self._execute("SELECT * FROM actions ORDER BY created_at").fetchall()
        else:
            rows = self._execute(
                "SELECT * FROM actions WHERE thread_id = ? ORDER BY created_at", (thread_id,)
            ).fetchall()
        # 用 `for key in row` 迭代出来是**值**，会拿值当键（改一次就踩这个坑）。
        return tuple(dict(row) for row in rows)

    def count_actions(self) -> int:
        row = self._execute("SELECT count(*) AS count FROM actions").fetchone()
        return int(row["count"]) if row else 0

    # ------------------------------------------------------------------ 会话记忆

    def save_thread_memory(
        self,
        *,
        thread_id: str,
        slots: str,
        covered_seq: int,
        chars_covered: int = 0,
        updated_at: str | None = None,
    ) -> ThreadMemory:
        """覆盖写一段会话的记忆。同一个 thread 只留最新一份，历史版本靠原文兜底。"""

        if not thread_id.strip():
            raise ValidationError("thread_id 不能为空", details={"field": "thread_id"})
        stamp = updated_at or datetime.now(UTC).isoformat(timespec="seconds")
        self._execute(
            "INSERT INTO thread_memory (thread_id, slots, covered_seq, chars_covered, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (thread_id) DO UPDATE SET slots = EXCLUDED.slots, "
            "covered_seq = EXCLUDED.covered_seq, chars_covered = EXCLUDED.chars_covered, "
            "updated_at = EXCLUDED.updated_at",
            (thread_id, slots, covered_seq, chars_covered, stamp),
        )
        memory = self.get_thread_memory(thread_id)
        if memory is None:
            raise ValidationError("记忆写入后查不到", details={"thread_id": thread_id})
        return memory

    def get_thread_memory(self, thread_id: str) -> ThreadMemory | None:
        row = self._execute(
            "SELECT * FROM thread_memory WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        if row is None:
            return None
        return ThreadMemory(
            thread_id=str(row["thread_id"]),
            slots=str(row["slots"]),
            covered_seq=int(row["covered_seq"]),
            chars_covered=int(row["chars_covered"]),
            updated_at=str(row["updated_at"]),
        )

    def record_run(
        self,
        *,
        trace_id: str,
        thread_id: str,
        node: str,
        tool: str | None = None,
        task_id: str | None = None,
        tokens: int = 0,
        cost_usd: float = 0.0,
        duration_ms: float = 0.0,
        status: str = "ok",
        tenant_id: str | None = None,
    ) -> Run:
        """写一行节点记账。

        ``id`` 用随机后缀而不是哈希派生：同一个节点在恢复/重试时会重跑，
        哈希派生会撞主键、把后一次的结果丢掉；这里不要求幂等，要求「一次不漏」。
        """

        run_id = "run-" + uuid4().hex[:12]
        # 排序不能靠时间戳：一轮对话的几个节点可能落在同一毫秒里，秒/毫秒都不可靠。
        # 这里用进程内单调计数，跨进程同一条轨迹的顺序靠 created_at 兜底（见 runs_for）。
        seq = next(_RUN_SEQ)
        created_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        self._execute(
            "INSERT INTO runs "
            "(id, seq, trace_id, thread_id, task_id, node, tool, tokens, cost_usd, duration_ms, "
            "status, tenant_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                seq,
                trace_id,
                thread_id,
                task_id,
                node,
                tool,
                tokens,
                cost_usd,
                duration_ms,
                status,
                tenant_id,
                created_at,
            ),
        )
        return Run(
            id=run_id,
            seq=seq,
            trace_id=trace_id,
            thread_id=thread_id,
            task_id=task_id,
            node=node,
            tool=tool,
            tokens=tokens,
            cost_usd=cost_usd,
            duration_ms=duration_ms,
            status=status,
            tenant_id=tenant_id,
            created_at=created_at,
        )

    def runs_for(self, trace_id: str) -> tuple[Run, ...]:
        """按 ``trace_id`` 取回一条轨迹的全部节点，顺序就是实际执行顺序。

        排序键用 ``created_at`` + ``id``：毫秒级时间戳在同一节点重复时不保证唯一，
        补一个主键兜底，保证同一份数据两次查询顺序一致。
        """

        rows = self._execute(
            "SELECT * FROM runs WHERE trace_id = ? ORDER BY seq, created_at, id", (trace_id,)
        ).fetchall()
        return tuple(_to_run(row) for row in rows)

    def runs_for_task(self, task_id: str) -> tuple[Run, ...]:
        """按业务待办号取轨迹行：回答「这个待办是被哪次请求建出来、哪次撤掉的」。

        注意只有真正落库/删库的那一步才有 ``task_id``——起草轮（确认之前）还没有任务号，
        它的证据在 ``actions`` 的确认记录与 ``tasks.dedupe_key`` 上。
        """

        rows = self._execute(
            "SELECT * FROM runs WHERE task_id = ? ORDER BY seq, created_at, id", (task_id,)
        ).fetchall()
        return tuple(_to_run(row) for row in rows)

    def runs_for_thread(self, thread_id: str) -> tuple[Run, ...]:
        """按会话取回它名下所有轨迹行，用于「这条会话内部都干了什么」的审计。

        排序按会话内自增的 ``created_at``：同一毫秒内靠主键兜底，保证顺序稳定。
        """

        rows = self._execute(
            "SELECT * FROM runs WHERE thread_id = ? ORDER BY seq, created_at, id", (thread_id,)
        ).fetchall()
        return tuple(_to_run(row) for row in rows)

    def raw_rows(self, table: str) -> Iterable[Mapping[str, Any]]:
        """原样返回表里的行——只给测试用。"""
        query = _RAW_QUERIES.get(table)
        if query is None:
            raise ValidationError(
                f"未知的表：{table}", details={"table": table, "available": sorted(_RAW_QUERIES)}
            )
        rows: list[Mapping[str, Any]] = self._execute(query).fetchall()
        return rows

    def _conflict_errors(self) -> tuple[type[BaseException], ...]:
        """唯一键冲突的异常类型：会话序号并发撞车时靠它重试。"""

        import psycopg

        return (psycopg.errors.UniqueViolation,)


def _to_run(row: Mapping[str, Any]) -> Run:
    return Run(
        id=str(row["id"]),
        seq=int(row["seq"]),
        trace_id=str(row["trace_id"]),
        thread_id=str(row["thread_id"]),
        task_id=None if row["task_id"] is None else str(row["task_id"]),
        node=str(row["node"]),
        tool=None if row["tool"] is None else str(row["tool"]),
        tokens=int(row["tokens"]),
        cost_usd=float(row["cost_usd"]),
        duration_ms=float(row["duration_ms"]),
        status=str(row["status"]),
        tenant_id=None if row["tenant_id"] is None else str(row["tenant_id"]),
        created_at=str(row["created_at"]),
    )


def _to_contact(row: Mapping[str, Any]) -> Contact:
    return Contact(
        id=str(row["id"]),
        name=str(row["name"]),
        phone=str(row["phone"]),
        id_card=str(row["id_card"]),
        advisor=str(row["advisor"]),
        last_interaction_at=str(row["last_interaction_at"] or ""),
    )


def _to_asset(row: Mapping[str, Any]) -> Asset:
    return Asset(
        id=str(row["id"]),
        contact_id=str(row["contact_id"]),
        product=str(row["product"]),
        status=str(row["status"]),
        expires_at=str(row["expires_at"] or ""),
        premium_cents=int(row["premium_cents"]),
        dedupe_key=str(row["dedupe_key"]) if row.get("dedupe_key") else None,
    )


def _to_task(row: Mapping[str, Any]) -> Task:
    return Task(
        id=str(row["id"]),
        customer_name=str(row["customer_name"]),
        title=str(row["title"]),
        due_at=str(row["due_at"]) if row["due_at"] is not None else None,
        status=str(row["status"]),
        dedupe_key=str(row["dedupe_key"]),
        created_at=str(row["created_at"]),
        deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
    )
