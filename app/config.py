"""服务配置：全部可通过环境变量覆盖，便于 Docker Compose 与本地实测。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MASTER = REPO_ROOT / "data" / "sample-master.raw"
DEFAULT_STORE = REPO_ROOT / "data" / "copies"


@dataclass(frozen=True)
class Settings:
    master_raw_path: Path
    master_explicit: bool
    copy_store_dir: Path
    max_range_bytes: int
    max_batch: int
    max_total_copies: int
    rebuild_scan_delay: float
    host: str
    port: int

    @classmethod
    def from_env(cls) -> "Settings":
        master_env = os.environ.get("MASTER_RAW_PATH")
        store_env = os.environ.get("COPY_STORE_DIR")
        return cls(
            master_raw_path=Path(master_env) if master_env else DEFAULT_MASTER,
            master_explicit=master_env is not None,
            copy_store_dir=Path(store_env) if store_env else DEFAULT_STORE,
            max_range_bytes=int(os.environ.get("MAX_RANGE_BYTES", str(64 * 1024 * 1024))),
            max_batch=int(os.environ.get("MAX_BATCH", "16")),
            max_total_copies=int(os.environ.get("MAX_TOTAL_COPIES", "100")),
            # 注册表丢失/损坏后，后台逐盘扫描每盘前的固定秒数（0=尽快），
            # 仅用于演示/实测重建窗口；生产保持 0。
            rebuild_scan_delay=float(os.environ.get("REBUILD_SCAN_DELAY", "0")),
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8000")),
        )


settings = Settings.from_env()
