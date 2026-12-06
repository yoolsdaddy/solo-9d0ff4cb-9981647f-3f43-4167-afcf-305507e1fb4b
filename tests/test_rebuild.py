"""registry.json 丢失/无法解析时的后台重建与按需取盘测试。

覆盖题目要求：
1. 重建期间按副本号查详情/读区间/下载：按需只扫请求的盘，另一块盘还在检查也能取到；
2. 整库列表与批量生成在完整注册表保存成功前返回 503；保存后按完整清单算名额与下一副本号；
3. 空库首次启动无需扫盘，可直接生成；
4. 重建中断（含中途杀进程）后再启动：仍可先取单盘；扫到一半的清单不会被当成完整注册表。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.sample import build_sample_master
from app.store import CopyStore

from tests.test_api import make_client


def _raw_client(master: Path, store: Path, **over) -> TestClient:
    cfg = Settings(
        master_raw_path=master,
        master_explicit=True,
        copy_store_dir=store,
        max_range_bytes=64 * 1024 * 1024,
        max_batch=16,
        max_total_copies=over.get("max_total_copies", 100),
        rebuild_scan_delay=0.0,
        host="127.0.0.1",
        port=0,
    )
    prebuilt = CopyStore(store, scan_hook=over["scan_hook"]) if over.get("scan_hook") else None
    client = TestClient(create_app(cfg, store=prebuilt))
    client.__enter__()
    return client


@pytest.fixture()
def populated(tmp_path):
    """造一份母盘与 3 份已生成副本（含有效 registry.json）。"""
    master = tmp_path / "sample-master.raw"
    build_sample_master(master)
    store = tmp_path / "copies"
    client = make_client(tmp_path, master, store)
    try:
        r = client.post("/api/v1/copies", json={"count": 3})
        assert r.status_code == 201, r.text
        copies = r.json()["copies"]
        assert [c["copy_no"] for c in copies] == [1, 2, 3]
    finally:
        client.__exit__(None, None, None)
    return master, store, copies


# ---------------------------------------------------------------------------
# 空库与正常加载
# ---------------------------------------------------------------------------

def test_empty_store_starts_ready_and_can_generate(tmp_path):
    master = tmp_path / "sample-master.raw"
    build_sample_master(master)
    store = tmp_path / "empty-copies"
    client = _raw_client(master, store)
    try:
        st = client.app.state.store
        assert st.is_ready() is True
        assert st.rebuild_progress()["rebuild_total"] == 0
        # 空库没有镜像：不产生注册表文件，也能直接生成
        assert not (store / "registry.json").exists()
        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 201
        assert r.json()["copies"][0]["copy_no"] == 1
        assert (store / "registry.json").is_file()
        assert client.get("/api/v1/copies").json()["count"] == 1
    finally:
        client.__exit__(None, None, None)


def test_valid_registry_loads_without_scan(populated):
    master, store, copies = populated
    registry = json.loads((store / "registry.json").read_text(encoding="utf-8"))
    assert registry["next_copy_no"] == 4

    client = _raw_client(master, store)
    try:
        st = client.app.state.store
        assert st.is_ready() is True
        # 直接走注册表，未触发重建
        assert st.rebuild_progress() == {
            "state": "ready",
            "ready": True,
            "rebuild_scanned": 0,
            "rebuild_total": 0,
            "rebuild_error": None,
        }
        r = client.get("/api/v1/copies")
        assert r.status_code == 200
        assert [c["copy_no"] for c in r.json()["copies"]] == [1, 2, 3]
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 损坏注册表 -> 后台重建
# ---------------------------------------------------------------------------

def test_corrupt_registry_triggers_background_rebuild_and_recovers(populated):
    master, store, copies = populated
    (store / "registry.json").write_text("{ this is not valid json", encoding="utf-8")

    client = _raw_client(master, store)
    try:
        st = client.app.state.store
        # 小盘可能在断言前就扫完第一块：允许处于 rebuilding 或已 ready，关键是全集为 3
        assert st.state in ("rebuilding", "ready")
        progress = st.rebuild_progress()
        assert progress["rebuild_total"] == 3

        # 重建完成后恢复 ready，且注册表被重新原子写出
        assert st.wait_until_ready(timeout=10) is True
        assert st.is_ready() is True
        payload = json.loads((store / "registry.json").read_text(encoding="utf-8"))
        assert payload["next_copy_no"] == 4
        assert [c["copy_no"] for c in payload["copies"]] == [1, 2, 3]
        # 恢复记录沿用原扫盘规则的字段
        rec1 = payload["copies"][0]
        assert rec1["batch_id"] == "recovered-from-disk"
        assert rec1["mode"] == "recovered"
        assert rec1["disk_guid"] == copies[0]["disk_guid"]

        r = client.get("/api/v1/copies")
        assert r.status_code == 200 and r.json()["count"] == 3
    finally:
        client.__exit__(None, None, None)


def test_missing_registry_triggers_rebuild(populated):
    master, store, copies = populated
    (store / "registry.json").unlink()

    st = CopyStore(store)
    # 无钩子时小盘可能很快扫完：允许经过 rebuilding，以最终 ready 与完整清单为准
    assert st.state in ("rebuilding", "ready")
    assert st.wait_until_ready(timeout=10) is True
    assert st.rebuild_progress()["rebuild_scanned"] == 3
    assert [r.copy_no for r in st.list_records()] == [1, 2, 3]


def test_stale_tmp_registry_is_removed_and_not_used(populated):
    master, store, copies = populated
    (store / "registry.json").unlink()
    tmp = store / "registry.json.tmp"
    tmp.write_text(json.dumps({"schema": "fake-half-scan", "copies": [{"copy_no": 1}]}), encoding="utf-8")

    st = CopyStore(store)
    try:
        assert st.state in ("rebuilding", "ready")
        # 半成品临时文件绝不能被当成注册表
        assert not tmp.exists()
        assert st.wait_until_ready(timeout=10) is True
        payload = json.loads((store / "registry.json").read_text(encoding="utf-8"))
        assert len(payload["copies"]) == 3
    finally:
        pass


# ---------------------------------------------------------------------------
# 扫描卡住：单盘按需可取，整库操作 503
# ---------------------------------------------------------------------------

def test_on_demand_single_copy_works_while_scan_stuck(populated):
    master, store, copies = populated
    (store / "registry.json").unlink()

    release = threading.Event()
    started = threading.Event()

    def hook(path: Path):
        # 卡在第一块盘（copy-0001.raw）的扫描之前
        if path.name == "copy-0001.raw":
            started.set()
            release.wait(timeout=10)

    client = _raw_client(master, store, scan_hook=hook)
    try:
        st = client.app.state.store
        assert started.wait(timeout=5) is True
        assert st.state == "rebuilding"
        assert st.rebuild_progress()["rebuild_scanned"] == 0

        # 1) 整库列表 / 批量生成 -> 503，且响应带进度
        r = client.get("/api/v1/copies")
        assert r.status_code == 503
        detail = r.json()["detail"]
        assert detail["code"] == "REGISTRY_REBUILDING"
        assert detail["rebuild_total"] == 3
        assert detail["rebuild_scanned"] == 0
        assert r.headers.get("retry-after") == "1"

        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 503
        assert r.json()["detail"]["code"] == "REGISTRY_REBUILDING"

        # 2) 另一块盘（#3）后台还没检查到：按需扫描立即可取详情
        g3 = client.get("/api/v1/copies/3")
        assert g3.status_code == 200, g3.text
        assert g3.json()["disk_guid"] == copies[2]["disk_guid"]
        assert g3.json()["mode"] == "recovered"

        # 3) 按需读区间：磁盘 GUID@568，可按 GPT 端序解码核对
        rg = client.get("/api/v1/copies/3/range", params={"offset": 568, "length": 16})
        assert rg.status_code == 200
        assert rg.headers["x-copy-no"] == "3"
        import uuid as uuid_mod
        assert str(uuid_mod.UUID(bytes_le=rg.content)).upper() == copies[2]["disk_guid"]

        # 4) 按需整盘下载同样可用（即使后台仍卡在 #1）
        dl = client.get("/api/v1/copies/3/download")
        assert dl.status_code == 200
        assert len(dl.content) == copies[2]["size_bytes"]

        # 5) 按需验证与分区表接口也走同一取盘路径
        v = client.get("/api/v1/copies/3/verify")
        assert v.status_code == 200 and v.json()["overall_valid"] is True
        pp = client.get("/api/v1/copies/3/partitions")
        assert pp.status_code == 200 and len(pp.json()["partitions"]) == 3

        # 6) 不存在的编号：重建期间返回 404（不是 503）
        assert client.get("/api/v1/copies/99").status_code == 404

        # 重建期间绝不落任何注册表文件（含 .tmp）
        assert not (store / "registry.json").exists()
        assert not (store / "registry.json.tmp").exists()

        # 7) 放行后台扫描 -> 完整注册表保存 -> 整库操作恢复
        release.set()
        assert st.wait_until_ready(timeout=10) is True
        assert client.get("/api/v1/copies").status_code == 200
        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 201
        # 下一个副本号按完整清单计算：已有 1..3，新副本为 #4
        assert r.json()["copies"][0]["copy_no"] == 4
    finally:
        release.set()
        client.__exit__(None, None, None)


def test_on_demand_result_is_reused_by_background_scan(populated):
    """值班员先按需取过的盘，后台扫到同一盘时复用缓存，不重复解析，进度照常推进。"""
    master, store, copies = populated
    (store / "registry.json").unlink()

    seen: list[str] = []
    seen_lock = threading.Lock()
    release = threading.Event()
    started = threading.Event()

    def hook(path: Path):
        with seen_lock:
            seen.append(path.name)
        if len(seen) == 1:
            started.set()
            release.wait(timeout=10)

    client = _raw_client(master, store, scan_hook=hook)
    try:
        st = client.app.state.store
        assert started.wait(timeout=5)
        # 先按需取 #2（后台卡在 #1）
        r = client.get("/api/v1/copies/2")
        assert r.status_code == 200
        release.set()
        assert st.wait_until_ready(timeout=10) is True
        # 完成后 #2 的记录仍是按需缓存的同一条，且全量清单完整
        assert st.rebuild_progress()["rebuild_scanned"] == 3
        assert sorted(st.get(n).copy_no for n in (1, 2, 3)) == [1, 2, 3]
        assert st.get(2).disk_guid == copies[1]["disk_guid"]
    finally:
        release.set()
        client.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 重建中断后重启
# ---------------------------------------------------------------------------

def test_interrupted_rebuild_restart_keeps_single_disk_access_and_renumbers(populated):
    master, store, copies = populated
    (store / "registry.json").unlink()

    # —— 第一次启动：后台扫描在 #1 之前被“中断”（模拟进程被杀） ——
    kill = threading.Event()
    started = threading.Event()

    def hook(path: Path):
        if path.name == "copy-0001.raw":
            started.set()
            kill.wait(timeout=10)

    client1 = _raw_client(master, store, scan_hook=hook)
    st1 = client1.app.state.store
    assert started.wait(timeout=5)
    # 中断前值班员已按需取过 #2
    r = client1.get("/api/v1/copies/2")
    assert r.status_code == 200 and r.json()["disk_guid"] == copies[1]["disk_guid"]
    # 进程退出：没有任何注册表落盘，内存里的半份清单随之丢弃
    kill.set()
    client1.__exit__(None, None, None)
    assert not (store / "registry.json").exists()

    # —— 第二次启动：从头重建；新实例仍可先取单盘 ——
    release2 = threading.Event()
    started2 = threading.Event()

    def hook2(path: Path):
        if path.name == "copy-0001.raw":
            started2.set()
            release2.wait(timeout=10)

    client2 = _raw_client(master, store, scan_hook=hook2)
    try:
        st2 = client2.app.state.store
        assert started2.wait(timeout=5)
        assert st2.state == "rebuilding"
        # 不能把上一轮的半份清单当注册表：完整清单仍不可用
        assert client2.get("/api/v1/copies").status_code == 503
        assert client2.post("/api/v1/copies", json={"count": 1}).status_code == 503

        # 单盘按需立即可取（#1，上一轮根本没扫到的盘）
        g1 = client2.get("/api/v1/copies/1")
        assert g1.status_code == 200
        assert g1.json()["disk_guid"] == copies[0]["disk_guid"]

        release2.set()
        assert st2.wait_until_ready(timeout=10) is True
        # 完整注册表基于扫到的完整清单（3 份），下一个副本号是 4 而不是 1
        payload = json.loads((store / "registry.json").read_text(encoding="utf-8"))
        assert payload["next_copy_no"] == 4

        r = client2.post("/api/v1/copies", json={"count": 2})
        assert r.status_code == 201
        assert [c["copy_no"] for c in r.json()["copies"]] == [4, 5]
        assert client2.get("/api/v1/copies").json()["count"] == 5
    finally:
        release2.set()
        client2.__exit__(None, None, None)


def test_failed_worker_keeps_on_demand_access_and_blocks_list(tmp_path, populated):
    """扫描线程异常死亡（failed）：单盘可取，整库操作持续 503，重启后恢复。"""
    master, store, copies = populated
    (store / "registry.json").unlink()

    def boom(path: Path):
        raise RuntimeError("simulated rebuild interruption")

    client = _raw_client(master, store, scan_hook=boom)
    try:
        st = client.app.state.store
        deadline = threading.Event()
        for _ in range(100):
            if st.state == "failed":
                break
            deadline.wait(0.05)
        assert st.state == "failed"
        assert st.rebuild_progress()["rebuild_error"].startswith("RuntimeError")

        # 单盘按需仍可用
        assert client.get("/api/v1/copies/1").status_code == 200
        assert client.get("/api/v1/copies/1/range", params={"offset": 0, "length": 512}).status_code == 200
        # 整库操作继续 503
        assert client.get("/api/v1/copies").status_code == 503
        assert client.post("/api/v1/copies", json={"count": 1}).status_code == 503
        # 没有伪造出注册表
        assert not (store / "registry.json").exists()
    finally:
        client.__exit__(None, None, None)

    # 重启（不带钩子）：完整扫描成功，恢复服务
    client2 = _raw_client(master, store)
    try:
        st2 = client2.app.state.store
        assert st2.wait_until_ready(timeout=10) is True
        assert client2.get("/api/v1/copies").json()["count"] == 3
    finally:
        client2.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 名额与编号
# ---------------------------------------------------------------------------

def test_quota_and_next_no_derive_from_full_registry_after_rebuild(tmp_path, populated):
    master, store, copies = populated
    (store / "registry.json").unlink()

    client = _raw_client(master, store, max_total_copies=4)
    try:
        st = client.app.state.store
        # 重建中：即使“已知”数量为 0，也不能按 0 算名额放行批量
        assert client.post("/api/v1/copies", json={"count": 4}).status_code == 503

        assert st.wait_until_ready(timeout=10) is True
        # 完整清单 3 份，上限 4：剩余名额 1
        r = client.post("/api/v1/copies", json={"count": 2})
        assert r.status_code == 400
        detail = r.json()["detail"]
        assert detail["code"] == "TOO_MANY_COPIES"
        assert "剩余名额 1" in detail["message"]

        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 201
        assert r.json()["copies"][0]["copy_no"] == 4
        # 名额用尽
        assert client.post("/api/v1/copies", json={"count": 1}).status_code == 400
    finally:
        client.__exit__(None, None, None)


def test_unreadable_copy_returns_404_with_reason(tmp_path, populated):
    master, store, copies = populated
    (store / "registry.json").unlink()
    # 造一块命名合法但内容不是 GPT 的盘
    bogus = store / "copy-0007.raw"
    bogus.write_bytes(b"not a gpt disk" * 32)

    client = _raw_client(master, store)
    try:
        st = client.app.state.store
        r = client.get("/api/v1/copies/7")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "COPY_UNREADABLE"
        # 坏盘不影响其他盘的按需读取与最终完整重建
        assert client.get("/api/v1/copies/2").status_code == 200
        assert st.wait_until_ready(timeout=10) is True
        listing = client.get("/api/v1/copies").json()
        assert sorted(c["copy_no"] for c in listing["copies"]) == [1, 2, 3]
    finally:
        client.__exit__(None, None, None)


def test_healthz_exposes_registry_state(populated):
    master, store, copies = populated
    (store / "registry.json").unlink()

    release = threading.Event()
    started = threading.Event()

    def hook(path: Path):
        if path.name == "copy-0001.raw":
            started.set()
            release.wait(timeout=10)

    client = _raw_client(master, store, scan_hook=hook)
    try:
        assert started.wait(timeout=5)
        h = client.get("/healthz").json()
        assert h["registry"]["state"] == "rebuilding"
        assert h["registry"]["ready"] is False
        assert h["registry"]["rebuild_total"] == 3
        release.set()
        st = client.app.state.store
        assert st.wait_until_ready(timeout=10)
        h2 = client.get("/healthz").json()
        assert h2["registry"]["state"] == "ready"
        assert h2["registry"]["ready"] is True
        assert h2["copy_count"] == 3
    finally:
        release.set()
        client.__exit__(None, None, None)
