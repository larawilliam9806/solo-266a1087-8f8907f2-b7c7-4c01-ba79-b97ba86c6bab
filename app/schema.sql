-- 订单库演示 schema：门店与正式订单。
-- 试跑用的快照表（trial_snap_*）和候选索引（*_idx）在试跑事务里动态创建，
-- 事务结束时回滚清理，不在此文件中定义。

CREATE SEQUENCE IF NOT EXISTS order_no_seq;

CREATE TABLE IF NOT EXISTS stores (
    id          integer PRIMARY KEY,
    name        text NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS orders (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_no      text NOT NULL UNIQUE,
    store_id      integer NOT NULL REFERENCES stores (id),
    amount        numeric(12, 2) NOT NULL CHECK (amount > 0),
    note          text NOT NULL DEFAULT '',
    status        text NOT NULL CHECK (status IN ('draft', 'submitted', 'cancelled')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    submitted_at  timestamptz,
    CONSTRAINT orders_submitted_at_required
        CHECK ((status = 'submitted') = (submitted_at IS NOT NULL))
);

-- 正式订单列表按 id 倒序展示；与试跑候选索引无关。
CREATE INDEX IF NOT EXISTS orders_recent_idx ON orders (id DESC);

-- 网页领号台账：只跟踪启用点之后、由网页领用的 SO 单号。
-- inflight：已领号、入库事务尚未结束；ok：录入成功（草稿也算成功）；
-- void：领号后入库事务回滚，号码作废且不再补发。
CREATE TABLE IF NOT EXISTS number_claims (
    seq_value     bigint PRIMARY KEY
        CHECK (seq_value > 0),
    order_no      text NOT NULL UNIQUE,
    status        text NOT NULL CHECK (status IN ('inflight', 'ok', 'void')),
    order_id      bigint REFERENCES orders (id),
    claimed_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz
);

-- 交接查询按号顺序扫描在途/作废记录。
CREATE INDEX IF NOT EXISTS number_claims_status_seq_idx
    ON number_claims (seq_value)
    WHERE status = 'inflight';

-- 单行配置表：记录交接功能的启用起点（启用时 order_no_seq 的末值）。
CREATE TABLE IF NOT EXISTS app_config (
    key   text PRIMARY KEY,
    value bigint NOT NULL
);
