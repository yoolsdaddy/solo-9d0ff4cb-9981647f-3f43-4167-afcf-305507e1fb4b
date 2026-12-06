#!/usr/bin/env python3
"""对运行中的服务做“注册表重建”真实 HTTP 实测。

前置条件（由 scripts/run_rebuild_demo.sh 准备）：
  * base 指向一个 registry.json 已损坏/缺失、正在后台重建的服务（REBUILD_SCAN_DELAY 拉开窗口）；
  * 副本目录里已有编号 1..N 的 copy-NNNN.raw。

覆盖题目点名的两条路径：
  1. 扫描卡住时：整库列表/批量生成 503；按副本号查详情/读区间/下载按需取盘成功；
  2. 重建完成/中断重启后：完整清单恢复，剩余名额与下一个副本号按完整清单计算。
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path

import httpx

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def wait_state(cli: httpx.Client, state: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        last = cli.get("/healthz").json()["registry"]
        if last["state"] == state:
            return last
        time.sleep(0.3)
    raise AssertionError(f"等待 registry.state={state} 超时，最后状态={last}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:18090")
    ap.add_argument("--copies", type=int, default=3)
    ap.add_argument("--max-total", type=int, default=100)
    args = ap.parse_args()

    with httpx.Client(base_url=args.base, timeout=30.0) as cli:
        print("\n=== 场景 E：registry.json 损坏 -> 后台重建窗口内的访问规则 ===")
        reg = wait_state(cli, "rebuilding")
        check("E1 服务启动即可用（healthz 200）且 registry=rebuilding",
              reg["state"] == "rebuilding", json.dumps(reg, ensure_ascii=False))
        check("E2 重建进度已登记全部待扫盘", reg["rebuild_total"] == args.copies,
              f"total={reg['rebuild_total']}")

        # 整库级操作必须 503
        r = cli.get("/api/v1/copies")
        check("E3 重建中 GET /copies 返回 503 REGISTRY_REBUILDING",
              r.status_code == 503 and r.json()["detail"]["code"] == "REGISTRY_REBUILDING",
              f"HTTP {r.status_code}")
        if r.status_code == 503:
            d = r.json()["detail"]
            check("E4 503 响应携带扫描进度与 Retry-After",
                  d["rebuild_total"] == args.copies and r.headers.get("retry-after") == "1",
                  json.dumps({k: d.get(k) for k in ("rebuild_scanned", "rebuild_total")}, ensure_ascii=False))

        r = cli.post("/api/v1/copies", json={"count": 1})
        check("E5 重建中 POST /copies 返回 503（不能按半份清单算名额）",
              r.status_code == 503 and r.json()["detail"]["code"] == "REGISTRY_REBUILDING",
              f"HTTP {r.status_code}")

        # 单盘按需取数：请求后台尚未扫到的盘（取编号最大的那块，最可能还没扫）
        target = args.copies
        g = cli.get(f"/api/v1/copies/{target}")
        check(f"E6 重建中按需取副本 #{target} 详情成功（只扫请求的盘）",
              g.status_code == 200, f"HTTP {g.status_code} {g.text[:160]}")
        if g.status_code != 200:
            return finish(1)
        meta = g.json()
        check("E7 按需记录标记为 recovered-from-disk",
              meta["batch_id"] == "recovered-from-disk" and meta["mode"] == "recovered",
              meta["batch_id"])

        rg = cli.get(f"/api/v1/copies/{target}/range", params={"offset": 568, "length": 16})
        decoded = str(uuid.UUID(bytes_le=rg.content)).upper() if rg.status_code == 200 else None
        check("E8 重建中 /range 读磁盘 GUID@568 成功且与按需元数据一致",
              rg.status_code == 200 and decoded == meta["disk_guid"],
              f"{decoded} vs {meta['disk_guid']}")

        p0 = meta["partitions"][0]
        rp = cli.get(f"/api/v1/copies/{target}/range",
                     params={"offset": p0["unique_guid_offset"], "length": 16})
        pu = str(uuid.UUID(bytes_le=rp.content)).upper() if rp.status_code == 200 else None
        check("E9 重建中 /range 读 PARTUUID 成功且与元数据一致",
              rp.status_code == 200 and pu == p0["unique_guid"], pu or "")

        dl = cli.get(f"/api/v1/copies/{target}/download")
        check("E10 重建中整盘下载成功且长度正确",
              dl.status_code == 200 and len(dl.content) == meta["size_bytes"],
              f"{len(dl.content)} vs {meta['size_bytes']}")

        v = cli.get(f"/api/v1/copies/{target}/verify")
        check("E11 重建中 GPT 自检可用且通过",
              v.status_code == 200 and v.json()["overall_valid"] is True)

        nf = cli.get("/api/v1/copies/999")
        check("E12 重建中不存在的副本号返回 404（而非 503）", nf.status_code == 404,
              f"HTTP {nf.status_code}")

        print("\n=== 场景 F：完整注册表保存后按完整清单计算名额与编号 ===")
        reg = wait_state(cli, "ready")
        check("F1 全量扫描完成 registry=ready", reg["ready"] is True, json.dumps(reg))
        r = cli.get("/api/v1/copies")
        check("F2 完整清单恢复且数量等于镜像数",
              r.status_code == 200 and r.json()["count"] == args.copies,
              f"count={r.json().get('count') if r.status_code == 200 else r.status_code}")

        r = cli.post("/api/v1/copies", json={"count": 1})
        check(f"F3 下一副本号按完整清单接续为 {args.copies + 1}",
              r.status_code == 201 and r.json()["copies"][0]["copy_no"] == args.copies + 1,
              f"HTTP {r.status_code} {r.text[:160]}")

        if args.max_total < args.copies + 5:
            r = cli.post("/api/v1/copies", json={"count": args.max_total})
            check("F4 剩余名额按完整清单计算，超额申请被 400 拒绝且提示剩余名额",
                  r.status_code == 400 and r.json()["detail"]["code"] == "TOO_MANY_COPIES"
                  and "剩余名额" in r.json()["detail"]["message"],
                  r.json()["detail"]["message"] if r.status_code == 400 else f"HTTP {r.status_code}")

    return finish(0)


def finish(rc: int) -> int:
    total = len(CHECKS)
    failed = [c for c in CHECKS if not c[1]]
    print("\n================ 重建实测汇总 ================")
    print(f"检查项 {total} 个：通过 {total - len(failed)}，失败 {len(failed)}")
    if failed:
        for name, _, detail in failed:
            print(f"  - {name} ({detail})")
        return 1
    print("全部通过 ✅")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
