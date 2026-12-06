"""副本落盘与编号注册表。

注册表状态机（registry.json 丢失/损坏时的灾备语义）：

* ``ready``       —— 已加载完整注册表（空库首次启动、目录下没有任何镜像时也直接 ready，
                     不需要扫盘，值班员可立刻生成第一份副本）；
* ``rebuilding``   —— 注册表缺失或无法解析，后台守护线程按原扫盘规则逐盘重建。
                     重建期间**绝不写注册表**：扫到一半的清单只存在于内存，
                     进程中断后自然丢弃，不会被误当成完整注册表；
* ``failed``       —— 后台扫描线程异常终止（例如模拟“重建中断”）。
                     单盘按需取数仍然可用，整库列表/批量生成继续 503。

重建期间的访问规则：

* 按副本号查详情 / 读区间 / 下载：按需只检查请求的那一块盘（与后台全量扫描同一套
  GPT 解析规则），即使另一块盘还在检查中也能立即取到；每盘一把锁，结果进入内存缓存，
  后台线程扫到同一盘时直接复用，不重复解析；
* 整库列表 ``GET /copies`` 与批量生成 ``POST /copies``：完整注册表原子保存成功前一律
  返回 503 ``REGISTRY_REBUILDING``；保存成功后，剩余名额与下一个副本号都按完整清单计算。

约定：重建期间没有外部进程改动副本目录（题目假定），因此启动时做一次 glob 快照即可。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import copies as copies_mod
from . import gpt

logger = logging.getLogger("app.store")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RegistryRebuildingError(Exception):
    """完整注册表尚未保存成功时，请求整库列表/批量生成。"""

    def __init__(self, scanned: int, total: int):
        self.scanned = scanned
        self.total = total
        super().__init__(
            f"注册表重建中（已扫 {scanned}/{total}）：整库列表与批量生成暂不可用，"
            "按副本号查详情/读区间/下载不受影响"
        )


class CopyUnreadableError(Exception):
    """按需请求的副本文件存在，但按扫盘规则无法解析出有效 GPT 表。"""

    def __init__(self, copy_no: int, reason: str, path: Path):
        self.copy_no = copy_no
        self.reason = reason
        self.path = path
        super().__init__(f"副本 #{copy_no} 无法解析：{reason}（{path}）")


@dataclass
class CopyRecord:
    copy_no: int
    batch_id: str
    filename: str
    created_at: str
    source_table: str
    mode: str
    size_bytes: int
    disk_guid: str
    partitions: list[dict] = field(default_factory=list)
    sha256: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "CopyRecord":
        return cls(
            copy_no=int(data["copy_no"]),
            batch_id=data.get("batch_id", "unknown"),
            filename=data["filename"],
            created_at=data.get("created_at", ""),
            source_table=data.get("source_table", "unknown"),
            mode=data.get("mode", ""),
            size_bytes=int(data["size_bytes"]),
            disk_guid=data["disk_guid"],
            partitions=list(data.get("partitions", [])),
            sha256=data.get("sha256"),
        )


# 注册表状态
STATE_READY = "ready"
STATE_REBUILDING = "rebuilding"
STATE_FAILED = "failed"


class CopyStore:
    def __init__(
        self,
        store_dir: str | Path,
        *,
        scan_hook: Callable[[Path], None] | None = None,
        per_scan_delay: float = 0.0,
    ):
        """初始化副本仓库。

        ``scan_hook``：后台全量扫描每开始一块盘前调用的钩子（测试可用来卡住/中断扫描，
        或演示“扫描卡住时仍可取盘”）；钩子在单盘锁之外执行，卡住它不会阻塞按需取盘。
        ``per_scan_delay``：每盘扫描前的固定延时（秒），便于真实进程演示重建窗口。
        """
        self.dir = Path(store_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.registry_path = self.dir / "registry.json"
        self._scan_hook = scan_hook
        self._per_scan_delay = max(0.0, per_scan_delay)
        self._lock = threading.RLock()
        self._records: dict[int, CopyRecord] = {}
        # 状态与重建进度
        self._state: str = STATE_READY
        self._rebuild_error: str | None = None
        self._candidates: dict[int, Path] = {}
        self._scanned_count = 0
        self._file_locks: dict[int, threading.Lock] = {}
        self._ready_event = threading.Event()

        if not self._try_load_registry():
            self._start_rebuild()

    # ------------------------------------------------------------------ 加载

    def _try_load_registry(self) -> bool:
        """尝试把 registry.json 当作完整注册表加载；成功返回 True。

        任何 JSON/结构/字段错误都视为“无法解析”，返回 False 触发后台重建。
        注册表中登记但文件已缺失的记录沿用既有容错策略：丢弃该条，注册表仍有效。
        """
        if not self.registry_path.is_file():
            return False
        try:
            payload = json.loads(self.registry_path.read_text(encoding="utf-8"))
            items = payload["copies"]
            if not isinstance(payload, dict) or not isinstance(items, list):
                raise ValueError("注册表结构不是包含 copies 列表的对象")
            records: dict[int, CopyRecord] = {}
            for item in items:
                rec = CopyRecord.from_dict(item)  # 字段缺失/类型错误会抛异常
                if (self.dir / rec.filename).is_file():
                    records[rec.copy_no] = rec
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OSError) as exc:
            logger.warning("registry.json 无法解析，转入后台重建：%s", exc)
            return False
        with self._lock:
            self._records = records
            self._state = STATE_READY
            self._ready_event.set()
        logger.info("完整注册表加载成功：%d 份副本", len(records))
        return True

    def _snapshot_candidates(self) -> dict[int, Path]:
        """按原扫盘命名规则快照目录下的全部 copy-NNNN.raw。"""
        candidates: dict[int, Path] = {}
        for path in sorted(self.dir.glob("copy-*.raw")):
            try:
                no = int(path.stem.split("-")[1])
            except (IndexError, ValueError):
                continue
            candidates[no] = path
        return candidates

    def _start_rebuild(self) -> None:
        candidates = self._snapshot_candidates()
        # 空库首次启动：没有任何镜像，无需扫盘，直接就绪可生成
        if not candidates:
            with self._lock:
                self._state = STATE_READY
                self._ready_event.set()
            logger.info("副本目录为空且无注册表，按空库直接就绪（可立即生成首份副本）")
            return

        # 上次写入中断可能留下的临时文件：绝不能把它当注册表，直接清理
        tmp = self.registry_path.with_name("registry.json.tmp")
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError as exc:  # pragma: no cover - 清理失败不影响重建
            logger.warning("清理残留 %s 失败：%s", tmp, exc)

        with self._lock:
            self._candidates = candidates
            self._file_locks = {no: threading.Lock() for no in candidates}
            self._records = {}
            self._scanned_count = 0
            self._rebuild_error = None
            self._state = STATE_REBUILDING
            self._ready_event.clear()

        thread = threading.Thread(
            target=self._rebuild_worker,
            name="registry-rebuild",
            args=(dict(candidates),),
            daemon=True,
        )
        thread.start()
        logger.info("注册表后台重建启动：共 %d 块盘待扫描", len(candidates))

    # ------------------------------------------------------------- 单盘扫描

    @staticmethod
    def _filename_for(copy_no: int) -> str:
        return f"copy-{copy_no:04d}.raw"

    def _scan_one_file(self, copy_no: int, path: Path) -> CopyRecord:
        """按原扫盘规则解析单块盘；无法解析时抛 CopyUnreadableError。"""
        try:
            inspection = gpt.inspect_path(path)
            status = inspection.primary if inspection.primary.valid else inspection.backup
            if status.header is None:
                raise CopyUnreadableError(
                    copy_no,
                    f"主备 GPT 表均无效（primary: {inspection.primary.reason}; "
                    f"backup: {inspection.backup.reason}）",
                    path,
                )
            stat = path.stat()
            return CopyRecord(
                copy_no=copy_no,
                batch_id="recovered-from-disk",
                filename=path.name,
                created_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
                source_table=status.kind,
                mode="recovered",
                size_bytes=stat.st_size,
                disk_guid=str(status.header.disk_guid).upper(),
                partitions=[e.to_meta() for e in status.entries],
            )
        except CopyUnreadableError:
            raise
        except Exception as exc:  # noqa: BLE001 - 任何解析失败都收敛为不可读
            raise CopyUnreadableError(copy_no, f"{type(exc).__name__}: {exc}", path) from exc

    def _rebuild_worker(self, candidates: dict[int, Path]) -> None:
        """后台全量扫描：逐盘解析，全部成功后原子保存完整注册表，再翻转为 ready。"""
        try:
            for no, path in sorted(candidates.items()):
                if self._scan_hook is not None:
                    self._scan_hook(path)
                if self._per_scan_delay:
                    time.sleep(self._per_scan_delay)
                # 按需取盘可能已经扫过这块盘，锁内复用缓存，不重复解析
                with self._file_locks.setdefault(no, threading.Lock()):
                    with self._lock:
                        cached = self._records.get(no)
                    if cached is None:
                        try:
                            rec = self._scan_one_file(no, path)
                        except CopyUnreadableError as exc:
                            # 与原扫盘行为一致：坏盘跳过，不纳入完整清单
                            logger.warning("重建扫描跳过不可读副本 #%s：%s", no, exc.reason)
                            rec = None
                        if rec is not None:
                            with self._lock:
                                self._records[no] = rec
                    with self._lock:
                        self._scanned_count += 1

            # 全部盘处理完：在锁内组装完整清单，锁外做文件 IO，再原子替换 + 翻转状态
            with self._lock:
                if self._state != STATE_REBUILDING:
                    return
                payload = {
                    "schema": "gpt-dr-copy-registry/1",
                    "next_copy_no": (max(self._records) + 1) if self._records else 1,
                    "copies": [self._records[k].to_dict() for k in sorted(self._records)],
                }
            tmp = self.registry_path.with_name("registry.json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.registry_path)
            with self._lock:
                self._state = STATE_READY
                self._rebuild_error = None
                self._ready_event.set()
            logger.info("注册表重建完成并已原子保存：%d 份副本", len(payload["copies"]))
        except Exception as exc:  # noqa: BLE001 - 线程不能静默死掉
            with self._lock:
                self._state = STATE_FAILED
                self._rebuild_error = f"{type(exc).__name__}: {exc}"
            logger.exception("注册表后台重建中断：%s", exc)

    # ------------------------------------------------------------------ 查询

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def is_ready(self) -> bool:
        with self._lock:
            return self._state == STATE_READY

    def rebuild_progress(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "ready": self._state == STATE_READY,
                "rebuild_scanned": self._scanned_count,
                "rebuild_total": len(self._candidates),
                "rebuild_error": self._rebuild_error,
            }

    def wait_until_ready(self, timeout: float | None = None) -> bool:
        return self._ready_event.wait(timeout)

    def require_ready(self) -> None:
        """整库级操作（列表/批量生成）的门禁：完整注册表保存前拒绝。"""
        if not self.is_ready():
            p = self.rebuild_progress()
            raise RegistryRebuildingError(p["rebuild_scanned"], p["rebuild_total"])

    def count(self) -> int:
        """当前已知副本数（重建期间为已扫/按需缓存的数量，不抛异常，供健康检查使用）。"""
        with self._lock:
            return len(self._records)

    def get(self, copy_no: int) -> CopyRecord | None:
        with self._lock:
            return self._records.get(copy_no)

    def get_or_scan(self, copy_no: int) -> CopyRecord | None:
        """按副本号取记录；重建期间按需只扫请求的这一块盘。

        文件不存在返回 None（路由层映射 404）；文件存在但 GPT 不可读抛
        ``CopyUnreadableError``（路由层映射 404 + 明确原因）。
        """
        with self._lock:
            if self._state == STATE_READY:
                return self._records.get(copy_no)
            cached = self._records.get(copy_no)
            if cached is not None:
                return cached
            filename = self._filename_for(copy_no)
            path = self.dir / filename
            file_lock = self._file_locks.setdefault(copy_no, threading.Lock())

        if not path.is_file():
            return None
        with file_lock:
            with self._lock:
                cached = self._records.get(copy_no)
                if cached is not None:
                    return cached
            rec = self._scan_one_file(copy_no, path)
            with self._lock:
                # 后台线程可能恰好同时完成；同盘同规则，结果等价，保留先到者
                self._records.setdefault(copy_no, rec)
                cached = self._records[copy_no]
            return cached

    def list_records(self) -> list[CopyRecord]:
        self.require_ready()
        with self._lock:
            return [self._records[k] for k in sorted(self._records)]

    def path_for(self, record: CopyRecord) -> Path:
        return self.dir / record.filename

    # ------------------------------------------------------------------ 生成

    def _persist(self) -> None:
        payload = {
            "schema": "gpt-dr-copy-registry/1",
            "next_copy_no": (max(self._records) + 1) if self._records else 1,
            "copies": [self._records[k].to_dict() for k in sorted(self._records)],
        }
        tmp = self.registry_path.with_name("registry.json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.registry_path)

    def create_batch(
        self,
        master_path: str | Path,
        inspection: gpt.DiskInspection,
        decision: gpt.Decision,
        count: int,
        *,
        max_total: int = 100,
    ) -> tuple[str, list[CopyRecord]]:
        # 名额与下一个副本号只能按完整清单计算：重建未完成直接 503
        self.require_ready()
        batch_id = "batch-" + uuid.uuid4().hex[:12]
        created: list[CopyRecord] = []
        with self._lock:
            if len(self._records) + count > max_total:
                raise gpt.GptError(
                    "TOO_MANY_COPIES",
                    f"副本总数将超过上限 {max_total}（现有 {len(self._records)}，本次申请 {count}，"
                    f"剩余名额 {max(0, max_total - len(self._records))}）",
                )
            for _ in range(count):
                copy_no = (max(self._records) + 1) if self._records else 1
                filename = self._filename_for(copy_no)
                dst = self.dir / filename
                plan = copies_mod.generate_copy_file(
                    master_path, dst, inspection, decision, copy_no
                )
                # 生成后立即独立复核一次 CRC/一致性，确保落盘副本可信
                report = copies_mod.verify_copy_file(dst)
                if not report["overall_valid"]:
                    raise gpt.GptError(
                        "COPY_VERIFY_FAILED",
                        f"副本 {copy_no} 重建后自检未通过：{report['consistency_problems']}",
                    )
                digest = copies_mod.sha256_file(dst)
                rec = CopyRecord(
                    copy_no=copy_no,
                    batch_id=batch_id,
                    filename=filename,
                    created_at=_now_iso(),
                    source_table=decision.source_kind,
                    mode=decision.mode,
                    size_bytes=inspection.size_bytes,
                    disk_guid=str(plan.disk_guid).upper(),
                    partitions=plan.meta_partitions(),
                    sha256=digest,
                )
                self._records[copy_no] = rec
                created.append(rec)
            self._persist()
        return batch_id, created
