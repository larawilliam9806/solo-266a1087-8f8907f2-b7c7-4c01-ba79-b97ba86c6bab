from __future__ import annotations

import psycopg
import pytest

from app import orders as orders_module
from app.db import connect_db
from app.handover import HANDOVER_BATCH_SIZE, activation_seq, format_order_no


def make_order(client, store_id="1", amount="100.00", note="", action="submit"):
    return client.post(
        "/orders",
        data={
            "store_id": store_id,
            "amount": amount,
            "note": note,
            "action": action,
        },
        follow_redirects=False,
    )


def post_handover(client, last_seq):
    return client.post("/orders/handover", data={"last_seq": last_seq})


def claim_rows(db):
    return db.execute(
        "SELECT seq_value, order_no, status, order_id FROM number_claims ORDER BY seq_value"
    ).fetchall()


def activation(app):
    with app.app_context():
        return activation_seq()


def max_claim_seq(db, default):
    row = db.execute("SELECT max(seq_value) AS m FROM number_claims").fetchone()
    return row["m"] if row["m"] is not None else default


def create_web_seqs(db, client, n, **kwargs):
    """创建 n 个网页订单，返回本次新增台账的号序（按号序升序）。"""
    before = {r["seq_value"] for r in claim_rows(db)}
    for _ in range(n):
        make_order(client, **kwargs)
    return sorted(r["seq_value"] for r in claim_rows(db) if r["seq_value"] not in before)


def insert_inflight(db):
    """模拟领号后仍在入库：占用下一个序列值并登记 inflight，返回其号序。"""
    seq = db.execute("SELECT nextval('order_no_seq') AS s").fetchone()["s"]
    db.execute(
        """
        INSERT INTO number_claims (seq_value, order_no, status)
        VALUES (%s, %s, 'inflight')
        """,
        (seq, format_order_no(seq)),
    )
    return seq


def table_body(response):
    """只取结果表格 tbody，避免输入框回填的单号造成误判。"""
    html = response.get_data(as_text=True)
    chunks = []
    idx = 0
    while True:
        start = html.find("<tbody>", idx)
        if start < 0:
            break
        end = html.find("</tbody>", start)
        chunks.append(html[start:end])
        idx = end
    return "\n".join(chunks)


def result_seqs(response):
    """解析交接结果表每行的单号（每行只取第一个 SO 号，即领号单号）。"""
    import re

    html = response.get_data(as_text=True)
    start = html.find('class="orders-table handover-table')
    end = html.find("</table>", start)
    panel = html[start:end] if start >= 0 else ""
    return [
        int(m.group(1))
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", panel, flags=re.S)
        for m in [re.search(r">SO(\d{8})<", row)]
        if m
    ]


@pytest.fixture(autouse=True)
def _resolve_leftover_inflight(db):
    """每个用例结束后清掉残留的在途号，避免跨用例阻塞交接扫描。"""
    yield
    db.execute(
        """
        UPDATE number_claims
        SET status = 'void', finished_at = now()
        WHERE status = 'inflight'
        """
    )


# ---------------------------------------------------------------------------
# 启用起点与台账
# ---------------------------------------------------------------------------


def test_orders_page_shows_activation_start(client, app, db):
    base = activation(app)
    response = client.get("/orders")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "财务交接查询" in body
    assert format_order_no(base) in body
    # 启用点及其之前的号都不在台账里。
    assert db.execute(
        "SELECT count(*) AS n FROM number_claims WHERE seq_value <= %s", (base,)
    ).fetchone()["n"] == 0


def test_web_order_creates_ok_claim_draft_counts(client, app, db):
    base = activation(app)
    response = make_order(client, action="draft")
    assert response.status_code == 302
    rows = claim_rows(db)
    assert len(rows) >= 1
    claim = rows[-1]
    assert claim["status"] == "ok"
    assert claim["seq_value"] > base
    order = db.execute(
        "SELECT id, order_no, status FROM orders WHERE id = %s",
        (claim["order_id"],),
    ).fetchone()
    assert order["status"] == "draft"  # 草稿也算成功
    assert order["order_no"] == claim["order_no"]


def test_non_web_orders_are_not_tracked(client, app, db):
    """直接 SQL（非网页）领用的号不进台账，交接查询看不到。"""
    base = activation(app)
    start = max_claim_seq(db, base)
    other = connect_db(app.config["DATABASE_URL"], app.config["APP_TIMEZONE"])
    try:
        other.execute(
            """
            INSERT INTO orders (order_no, store_id, amount, note, status,
                                created_at, submitted_at)
            SELECT 'SO' || lpad(nextval('order_no_seq')::text, 8, '0'),
                   1, 50.00, '', 'submitted', now(), now()
            """
        )
    finally:
        other.close()
    # 该号没有台账记录，从当前最大号往后查无可交接。
    response = post_handover(client, format_order_no(start))
    assert "暂无可交接记录" in response.get_data(as_text=True)


# ---------------------------------------------------------------------------
# 正常交接：成功 + 草稿
# ---------------------------------------------------------------------------


def test_handover_returns_successive_orders_and_advances_end(client, app, db):
    base = activation(app)
    seqs = create_web_seqs(db, client, 2, action="draft")
    first, second = seqs[0], seqs[1]
    # 第二个改成提交态，验证草稿与已提交都算成功。
    db.execute(
        "UPDATE orders SET status='submitted', submitted_at=now() WHERE order_no=%s",
        (format_order_no(second),),
    )

    response = post_handover(client, format_order_no(first - 1))
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert format_order_no(first) in body
    assert format_order_no(second) in body
    assert "录入成功" in body
    assert f"SO{second:08d}" in body
    assert "下次续查请填它" in body


def test_handover_filters_by_start_number(client, app, db):
    seqs = create_web_seqs(db, client, 2)
    first, second = seqs[0], seqs[1]

    response = post_handover(client, format_order_no(first))
    seqs_out = result_seqs(response)
    assert first not in seqs_out  # 起点本身不带出
    assert second in seqs_out
    assert f"SO{second:08d}" in response.get_data(as_text=True)  # 末号推进，不沿用起点


def test_no_handover_keeps_start_as_end(client, app, db):
    base = activation(app)
    start = max_claim_seq(db, base)
    response = post_handover(client, format_order_no(start))
    body = response.get_data(as_text=True)
    assert "暂无可交接记录" in body
    assert f"SO{start:08d}" in body  # 末号沿用查询起点
    assert "交接末号沿用查询起点" in body


def test_plain_number_input_accepted(client, app, db):
    seqs = create_web_seqs(db, client, 1)
    response = post_handover(client, str(seqs[0] - 1))
    assert response.status_code == 200
    assert format_order_no(seqs[0]) in response.get_data(as_text=True)


# ---------------------------------------------------------------------------
# 回滚作废：号码不补发
# ---------------------------------------------------------------------------


def test_rollback_marks_claim_void_and_number_not_reissued(client, app, db):
    seqs = create_web_seqs(db, client, 1)  # 先有一个成功号
    ok_seq = seqs[0]

    original = orders_module._submit

    def fail_submit(conn, order_id):
        original(conn, order_id)
        raise psycopg.errors.CheckViolation("模拟入库事务失败")

    orders_module._submit = fail_submit
    try:
        response = make_order(client, action="submit")  # 领号后回滚
    finally:
        orders_module._submit = original
    assert response.status_code == 400

    void_seq = ok_seq + 1
    void_claim = next(c for c in claim_rows(db) if c["seq_value"] == void_seq)
    assert void_claim["status"] == "void"
    assert void_claim["order_id"] is None
    assert db.execute(
        "SELECT count(*) AS n FROM orders WHERE order_no = %s",
        (void_claim["order_no"],),
    ).fetchone()["n"] == 0

    next_seqs = create_web_seqs(db, client, 1)
    assert next_seqs[0] == void_seq + 1  # 不补发作废号
    new_seq = next_seqs[0]

    response = post_handover(client, format_order_no(ok_seq - 1))
    body = response.get_data(as_text=True)
    assert "作废（不补发）" in body
    assert format_order_no(void_seq) in body
    assert format_order_no(new_seq) in body
    assert f"SO{new_seq:08d}" in body  # 作废号也占号序、推进末号


# ---------------------------------------------------------------------------
# 在途号：停在它前面，大号不能越过小号
# ---------------------------------------------------------------------------


def test_inflight_blocks_and_is_marked_stuck(client, app, db):
    ok_seqs = create_web_seqs(db, client, 1)
    ok_seq = ok_seqs[0]
    stuck_seq = insert_inflight(db)  # 小号在途
    later_seqs = create_web_seqs(db, client, 1)  # 大号先落库
    later_seq = later_seqs[0]
    assert ok_seq < stuck_seq < later_seq

    response = post_handover(client, format_order_no(ok_seq - 1))
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    seqs_out = result_seqs(response)
    assert ok_seq in seqs_out
    assert stuck_seq not in seqs_out  # 在途号不进交接结果
    assert later_seq not in seqs_out  # 大号不能越过在途小号
    assert "仍在入库（在途）" in body
    assert format_order_no(stuck_seq) in body
    assert "已停在它前面" in body
    assert f"SO{ok_seq:08d}" in body  # 末号停在在途号前面


def test_first_inflight_returns_no_record_end_stays_at_start(client, app, db):
    base = activation(app)
    start = max_claim_seq(db, base)
    stuck_seq = insert_inflight(db)

    response = post_handover(client, format_order_no(start))
    body = response.get_data(as_text=True)
    assert "暂无可交接记录" in body
    assert f"SO{start:08d}" in body  # 末号沿用起点
    assert format_order_no(stuck_seq) in body  # 仍标出卡住的号


def test_resume_after_inflight_clears_with_same_end_number(client, app, db):
    ok_seqs = create_web_seqs(db, client, 1)
    ok_seq = ok_seqs[0]
    stuck_seq = insert_inflight(db)
    later_seqs = create_web_seqs(db, client, 1)
    later_seq = later_seqs[0]

    blocked = post_handover(client, format_order_no(ok_seq - 1))
    assert f"SO{ok_seq:08d}" in blocked.get_data(as_text=True)

    # 在途号随后入库成功（模拟重启/另一连接完成入库）。
    order = db.execute(
        """
        INSERT INTO orders (order_no, store_id, amount, note, status)
        VALUES (%s, 1, 12.00, '', 'draft')
        RETURNING id
        """,
        (format_order_no(stuck_seq),),
    ).fetchone()
    db.execute(
        """
        UPDATE number_claims
        SET status = 'ok', order_id = %s, finished_at = now()
        WHERE seq_value = %s
        """,
        (order["id"], stuck_seq),
    )

    # 用上次的末号 ok_seq 续查，带出在途号及其后的大号。
    response = post_handover(client, format_order_no(ok_seq))
    body = response.get_data(as_text=True)
    assert format_order_no(stuck_seq) in body
    assert format_order_no(later_seq) in body
    assert "仍在入库（在途）" not in body
    assert f"SO{later_seq:08d}" in body


# ---------------------------------------------------------------------------
# 上限 100 条
# ---------------------------------------------------------------------------


def test_batch_limited_to_100(client, app, db):
    seqs = create_web_seqs(db, client, HANDOVER_BATCH_SIZE + 5)
    start = seqs[0] - 1
    response = post_handover(client, format_order_no(start))
    body = response.get_data(as_text=True)
    assert f"可交接 <strong>{HANDOVER_BATCH_SIZE}</strong> 条" in body
    seqs_out = result_seqs(response)
    assert seqs_out == seqs[:HANDOVER_BATCH_SIZE]  # 恰好前 100 条，第 101 条不带出
    assert f"SO{seqs[HANDOVER_BATCH_SIZE - 1]:08d}" in body


# ---------------------------------------------------------------------------
# 重启续查：状态全部在数据库，进程重启不影响
# ---------------------------------------------------------------------------


def test_restart_resumes_with_same_end_number(client, app, db):
    seqs = create_web_seqs(db, client, 2)
    first, second = seqs[0], seqs[1]
    base = activation(app)

    from app import create_app

    restarted = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": app.config["DATABASE_URL"],
            "SEED_ORDERS": app.config["SEED_ORDERS"],
            "APP_TIMEZONE": app.config["APP_TIMEZONE"],
        }
    )
    client2 = restarted.test_client()

    assert activation(app) == base  # 启用点不变
    response = post_handover(client2, format_order_no(first))
    body = response.get_data(as_text=True)
    seqs_out = result_seqs(response)
    assert second in seqs_out
    assert first not in seqs_out
    assert format_order_no(second) in body


# ---------------------------------------------------------------------------
# 入参校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, message",
    [
        ("", "请填写交接起点单号"),
        ("   ", "请填写交接起点单号"),
        ("abc", "单号格式不正确"),
        ("SO-12", "单号格式不正确"),
    ],
)
def test_invalid_input(client, value, message):
    response = post_handover(client, value)
    assert response.status_code == 400
    assert message in response.get_data(as_text=True)


def test_start_before_activation_rejected(client, app, db):
    base = activation(app)
    response = post_handover(client, format_order_no(base - 1))
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert "不能早于启用起点" in body
    assert format_order_no(base) in body
