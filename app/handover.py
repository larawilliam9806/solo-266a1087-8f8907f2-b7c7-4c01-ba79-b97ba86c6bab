"""财务交接查询：按 SO 单号顺序找出本批可交接的领号记录。

只跟踪启用点之后、由网页领用并写入 ``number_claims`` 台账的号：
  * ``ok``      —— 录入成功（草稿也算成功），列出对应订单，可交接；
  * ``void``    —— 领号后入库事务回滚，号码作废、不补发，仍占号序、可交接；
  * ``inflight``—— 仍在入库。遇到第一个在途号即停在它前面，后面的号一律不带出，
                  即使更大的号已经落库，交接末号也不能越过这个在途小号。

每次最多扫描查询起点之后的 100 条领号记录；无可交接记录时末号沿用查询起点。
查询无状态，重启后用同一末号即可续查。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .db import get_db

HANDOVER_BATCH_SIZE = 100
ACTIVATION_KEY = "activation_seq"


class HandoverError(Exception):
    """交接查询参数或执行失败；消息直接展示给值班员。"""


@dataclass(frozen=True)
class HandoverRecord:
    seq_value: int
    order_no: str
    status: str  # ok / void
    order: dict | None


@dataclass(frozen=True)
class HandoverResult:
    start_seq: int
    end_seq: int
    activation_seq: int
    records: list[HandoverRecord] = field(default_factory=list)
    stuck: HandoverRecord | None = None
    scanned: int = 0

    @property
    def has_handover(self) -> bool:
        return bool(self.records)


def activation_seq() -> int:
    """启用起点：启用那一刻序列的末值（首个可跟踪号为该值 + 1）。"""
    row = get_db().execute(
        "SELECT value FROM app_config WHERE key = %s", (ACTIVATION_KEY,)
    ).fetchone()
    if row is None:
        # 理论上 init_db 一定写入；兜底返回 0，保证页面仍可工作。
        return 0
    return int(row["value"])


def format_order_no(seq_value: int) -> str:
    return "SO" + str(seq_value).zfill(8)


def parse_seq(value: str | None) -> int:
    """接受纯数字（60001）或完整单号（SO00060001）。"""
    if value is None:
        raise HandoverError("请填写交接起点单号。")
    text = value.strip().upper()
    if not text:
        raise HandoverError("请填写交接起点单号。")
    if text.startswith("SO"):
        text = text[2:]
    if not text.isdigit():
        raise HandoverError("单号格式不正确，应为数字或 SO 开头的单号。")
    return int(text)


def query_handover(start_seq: int) -> HandoverResult:
    conn = get_db()
    base = activation_seq()
    if start_seq < base:
        raise HandoverError(
            f"交接起点不能早于启用起点 {format_order_no(base)}。"
        )

    # 只看起点之后的领号记录，按号顺序最多取 100 条。
    rows = conn.execute(
        """
        SELECT c.seq_value, c.order_no, c.status, c.order_id,
               o.id AS o_id, o.store_id, s.name AS store_name,
               o.amount, o.note AS order_note, o.status AS order_status,
               o.created_at, o.submitted_at
        FROM number_claims c
        LEFT JOIN orders o ON o.id = c.order_id
        LEFT JOIN stores s ON s.id = o.store_id
        WHERE c.seq_value > %s
        ORDER BY c.seq_value ASC
        LIMIT %s
        """,
        (start_seq, HANDOVER_BATCH_SIZE),
    ).fetchall()

    records: list[HandoverRecord] = []
    stuck: HandoverRecord | None = None
    end_seq = start_seq  # 无可交接记录时末号沿用查询起点

    for row in rows:
        if row["status"] == "inflight":
            # 停在第一个在途号前面：它本身不可交接，其后的号也不带出。
            stuck = HandoverRecord(
                seq_value=row["seq_value"],
                order_no=row["order_no"],
                status="inflight",
                order=None,
            )
            break

        order = None
        if row["o_id"] is not None:
            order = {
                "id": row["o_id"],
                "order_no": row["order_no"],
                "store_id": row["store_id"],
                "store_name": row["store_name"],
                "amount": row["amount"],
                "note": row["order_note"],
                "status": row["order_status"],
                "created_at": row["created_at"],
                "submitted_at": row["submitted_at"],
            }
        records.append(
            HandoverRecord(
                seq_value=row["seq_value"],
                order_no=row["order_no"],
                status=row["status"],
                order=order,
            )
        )
        end_seq = row["seq_value"]

    return HandoverResult(
        start_seq=start_seq,
        end_seq=end_seq,
        activation_seq=base,
        records=records,
        stuck=stuck,
        scanned=len(rows),
    )
