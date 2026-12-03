"""券消费的并发超发（change fix-storefront-transaction-consistency §3）。

判据：`max_uses=1` 的券，两个线程同时 `consume()` → 恰好一个 True、一个 False，
`used_count == 1`。

**为什么不是裸 barrier**：最初版本用纯 barrier 起跑，旧码（无锁）在这里**通过了**
——`_load` 到 `_save` 的窗口太窄，两线程往往错开，抓不到真实缺陷。红不了的负例
等于没有负例。所以用一个只**撑开既有窗口**的子类：两线程都读完（`_load` 返回前
对表）再各自走完读改写。它不改变 `consume` 的语义，只把「先读后写」的竞态变成
确定性的——这正是锁要挡的那一段。

旧码：两线程都读到 used=0，都判未达上限，都返回 True（券被超发两次）；
新码：锁让第二个线程在第一个写完后才读，读到 used=1 返回 False。
"""
from __future__ import annotations

import threading

from fd_erp_vertical_templates.coupons import CouponBook


def _book(tmp_path) -> CouponBook:
    return CouponBook("t1", tmp_path)


class _WideWindowBook(CouponBook):
    """只撑开 load→save 的窗口：让并发的两个 consume 都读到同一个旧值。

    `barrier` 刻意带超时并对 BrokenBarrier 放行：加了锁之后只有一个线程能走到
    这里，它等不到第二个伙伴——超时后照常返回，测试继续。这保证同一份测试在
    「有锁/无锁」两种实现上都能跑到底，而不是靠挂死来区分。
    """

    def __init__(self, tenant_id, data_dir, barrier: threading.Barrier):
        super().__init__(tenant_id, data_dir)
        self._gate = barrier

    def _load(self):
        rows = super()._load()
        try:
            self._gate.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        return rows


def test_coupon_consume_is_atomic_under_concurrency(tmp_path):
    gate = threading.Barrier(2)
    book = _WideWindowBook("t1", tmp_path, gate)
    book.upsert({"code": "ONE", "kind": "amount", "value": "5", "max_uses": 1})

    results: list[bool] = []
    errors: list[BaseException] = []

    def worker():
        try:
            results.append(book.consume("ONE"))
        except BaseException as exc:  # noqa: BLE001 - 线程内异常回传到断言
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    # 无锁实现有两条并发路径都会坏：读改写超发，或同一 .tmp 名相撞导致一方
    # os.replace 找不到文件。两条都是「消费不是原子的」，判据只认「恰好一次成功
    # 且计数为 1」，不挑具体哪条先炸。
    assert not errors, f"并发消费抛错（消费不是原子的）：{errors}"
    assert sorted(results) == [False, True], f"券被并发超发：{results}"
    hit = next(r for r in book.list() if r["code"] == "ONE")
    assert hit["used_count"] == 1, hit


def test_consume_still_refuses_when_exhausted(tmp_path):
    """回归：顺序调用下语义不变。"""
    book = _book(tmp_path)
    book.upsert({"code": "ONE", "kind": "amount", "value": "5", "max_uses": 1})
    assert book.consume("ONE") is True
    assert book.consume("ONE") is False
    hit = next(r for r in book.list() if r["code"] == "ONE")
    assert hit["used_count"] == 1
