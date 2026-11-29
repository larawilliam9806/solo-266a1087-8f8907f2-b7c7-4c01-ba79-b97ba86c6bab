"""正式订单：列表、录入草稿、提交。

试跑期间这些操作照常写入 orders 表；试跑读取的是事务内的只读快照，
因此互不影响，候选索引也永远不会建在 orders 表上。

网页录单的单号先写入领号台账（inflight），再进入入库事务：
事务提交后标记为 ok（草稿也算成功），回滚则标记为 void（号码作废、不补发）。
"""

from __future__ import annotations

import logging
import math

import psycopg

from .db import get_db

logger = logging.getLogger(__name__)

PAGE_SIZE = 25


class OrderError(Exception):
    """订单操作失败；消息直接展示给值班员。"""


def list_stores() -> list[dict]:
    return get_db().execute("SELECT id, name FROM stores ORDER BY id").fetchall()


def submitted_counts() -> dict[int, int]:
    rows = get_db().execute(
        """
        SELECT store_id, count(*) AS n
        FROM orders
        WHERE status = 'submitted'
        GROUP BY store_id
        """
    ).fetchall()
    return {row["store_id"]: row["n"] for row in rows}


def list_orders(page: int = 1) -> dict:
    conn = get_db()
    page = max(page, 1)
    total = conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"]
    pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)
    rows = conn.execute(
        """
        SELECT o.id, o.order_no, o.store_id, s.name AS store_name, o.amount,
               o.note, o.status, o.created_at, o.submitted_at
        FROM orders o
        JOIN stores s ON s.id = o.store_id
        ORDER BY o.id DESC
        LIMIT %s OFFSET %s
        """,
        (PAGE_SIZE, (page - 1) * PAGE_SIZE),
    ).fetchall()
    return {"rows": rows, "page": page, "pages": pages, "total": total}


def _claim_order_number(conn: psycopg.Connection) -> dict:
    """从序列领取单号并登记到台账，状态为 inflight。

    序列不随事务回滚，单号一旦领取即被占用；台账行先于入库事务提交，
    保证入库过程中（含进程崩溃重启）该号都能被交接查询识别为在途。
    """
    return conn.execute(
        """
        INSERT INTO number_claims (seq_value, order_no, status)
        SELECT s.seq_value,
               'SO' || lpad(s.seq_value::text, 8, '0'),
               'inflight'
        FROM nextval('order_no_seq') AS s(seq_value)
        RETURNING seq_value, order_no
        """
    ).fetchone()


def _finish_claim(
    conn: psycopg.Connection, seq_value: int, status: str, order_id: int | None
) -> None:
    """把领号记录置为终态；ok 关联订单，void 不补发。"""
    conn.execute(
        """
        UPDATE number_claims
        SET status = %s, order_id = %s, finished_at = now()
        WHERE seq_value = %s AND status = 'inflight'
        """,
        (status, order_id, seq_value),
    )


def create_order(store_id: int, amount: str, note: str, submit: bool) -> dict:
    conn = get_db()
    try:
        amount_value = float(amount)
    except (TypeError, ValueError):
        raise OrderError("金额格式不正确。") from None
    if not math.isfinite(amount_value):
        raise OrderError("金额格式不正确。")
    if amount_value <= 0:
        raise OrderError("金额必须大于 0。")
    if amount_value > 1_000_000:
        raise OrderError("金额超出演示范围（不超过 1,000,000）。")
    note = (note or "").strip()[:200]

    # 门店等参数在领号前校验，避免无谓占用单号。
    if conn.execute("SELECT id FROM stores WHERE id = %s", (store_id,)).fetchone() is None:
        raise OrderError("门店不存在。")

    # 先领号（独立语句、立即提交），再进入入库事务。
    seq_value: int | None = None
    try:
        claim = _claim_order_number(conn)
        seq_value = claim["seq_value"]
        order_no = claim["order_no"]
        with conn.transaction():
            # 同一事务内用已领取的单号落库，避免并发录单争抢唯一单号。
            row = conn.execute(
                """
                INSERT INTO orders (order_no, store_id, amount, note, status)
                VALUES (%s, %s, %s, %s, 'draft')
                RETURNING id
                """,
                (order_no, store_id, round(amount_value, 2), note),
            ).fetchone()
            if submit:
                _submit(conn, row["id"])
            order = conn.execute(
                "SELECT id, order_no, status FROM orders WHERE id = %s", (row["id"],)
            ).fetchone()
        # 入库事务已提交：领号成功（草稿也算成功）。
        _finish_claim(conn, seq_value, "ok", order["id"])
        return order
    except OrderError:
        # 业务校验在事务内抛出，事务已回滚：单号作废、不补发。
        if seq_value is not None:
            _safe_void(conn, seq_value)
        raise
    except psycopg.Error as exc:
        if seq_value is not None:
            _safe_void(conn, seq_value)
        raise OrderError(f"数据库执行失败：{_first_line(exc)}") from exc
    except Exception:
        # 兜底：任何意外失败都不让该号永久卡在 inflight。
        if seq_value is not None:
            _safe_void(conn, seq_value)
        raise


def _safe_void(conn: psycopg.Connection, seq_value: int) -> None:
    """把回滚的领号标记作废；标记本身失败只记录日志，不掩盖原异常。"""
    try:
        _finish_claim(conn, seq_value, "void", None)
    except psycopg.Error:
        logger.exception("单号 %s 作废标记失败，仍停留在在途状态", seq_value)


def submit_order(order_id: int) -> dict:
    conn = get_db()
    try:
        with conn.transaction():
            return _submit(conn, order_id)
    except psycopg.Error as exc:
        raise OrderError(f"数据库执行失败：{_first_line(exc)}") from exc


def _submit(conn: psycopg.Connection, order_id: int) -> dict:
    order = conn.execute(
        "SELECT id, status FROM orders WHERE id = %s", (order_id,)
    ).fetchone()
    if order is None:
        raise OrderError("订单不存在。")
    if order["status"] != "draft":
        raise OrderError("只有草稿订单可以提交。")
    # submitted_at 取数据库当前时间；试跑快照只读取已提交订单。
    return conn.execute(
        """
        UPDATE orders
        SET status = 'submitted', submitted_at = now()
        WHERE id = %s
        RETURNING id, order_no, status, submitted_at
        """,
        (order_id,),
    ).fetchone()


def _first_line(exc: psycopg.Error) -> str:
    message = str(exc).strip()
    return message.splitlines()[0] if message else exc.__class__.__name__
