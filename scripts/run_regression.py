# -*- coding: utf-8 -*-
"""统一回归入口：按分组/名称顺序执行 scripts/ 下的回归脚本并汇总。

用法：
    python scripts/run_regression.py --list
    python scripts/run_regression.py --group features
    python scripts/run_regression.py auth_memory_smoke features_081_smoke
    python scripts/run_regression.py --group all --timeout 900 --fail-fast
    python scripts/run_regression.py --group features --json report.json

分组与脚本清单都在下面 GROUPS 里维护；脚本仍可从各自文件直接运行。
单个脚本超时会终止进程树并记为失败，不掩盖退出码；最后给出通过/失败/耗时汇总。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"

# 分组按「改动的风险面」组织；新增脚本记得登记。
# 注意：chat_smoke / chat_ui 等脚本需要先自行启动一个已 seed 的实例（固定端口），
# 不放进自包含分组里，避免离线跑 runner 时误报连接失败。
GROUPS: dict[str, list[str]] = {
    "static": ["i18n_check", "changelog_check"],
    "fast": [
        "auth_memory_smoke",
        "security_smoke",
        "passkey_login_ui",
        "auth_flow_ui",
        "hardening_063_smoke",
        "hardening_065_smoke",
    ],
    "security": [
        "security_smoke",
        "security_ui",
        "audit_fix_079_smoke",
        "audit_fix_079_ui",
        "audit_fix_080_smoke",
        "audit_fix_080_ui",
        "audit_fix_087_smoke",
        "audit_fix_087_ui",
        "audit_fix_088_ui",
        "audit_fix_089_smoke",
        "audit_fix_089_ui",
        "audit_fix_smoke",
    ],
    "features": [
        "features_081_smoke",
        "ws_chat_smoke",
        "auth_memory_smoke",
        "hardening_063_smoke",
        "hardening_065_smoke",
        "load_fuzz_smoke",
        "upload_panel_ui",
        "files_copy_ui",
        "quota_request_smoke",
        "task_smoke",
        "quota_growth_ui",
        "visual_fixes_ui",
        "audit_fix_087_ui",
        "audit_fix_088_ui",
        "audit_fix_089_ui",
    ],
    "browser": [
        "cross_browser_ui",
    ],
    "share": [
        "share_download_smoke",
        "share_preview_smoke",
        "shares_pager_ui",
    ],
    "quick": [
        "quick_smoke",
        "quick2_smoke",
        "quick2_ui",
    ],
    "ops": [
        "db_failover_smoke",
        "db_admin_smoke",
        "account_delete_check",
        "features_081_smoke",
    ],
    "admin": [
        "admin_split_smoke",
        "admin_migration_smoke",
        "human_verify_smoke",
        "human_verify_ui",
        "update_force_smoke",
        "admin_account_split_ui",
        "audit_fix_088_ui",
        "audit_fix_089_ui",
    ],
}

# 「all」只跑这个顺序里的安全集合（不包含需要真实 MySQL / 手工夹具的外部脚本）
ALL_ORDER = [
    "i18n_check",
    "changelog_check",
    "auth_memory_smoke",
    "hardening_063_smoke",
    "hardening_065_smoke",
    "audit_fix_079_smoke",
    "audit_fix_080_smoke",
    "audit_fix_087_smoke",
    "features_081_smoke",
    "admin_split_smoke",
    "admin_migration_smoke",
    "human_verify_smoke",
    "update_force_smoke",
    "security_smoke",
    "quick_smoke",
    "quick2_smoke",
    "share_download_smoke",
    "quota_request_smoke",
    "task_smoke",
    "quota_growth_ui",
    "account_delete_check",
    "db_failover_smoke",
    "db_admin_smoke",
]


def script_path(name: str) -> Path:
    name = name.strip()
    if name.endswith(".py"):
        return (SCRIPTS / name).resolve()
    return SCRIPTS / f"{name}.py"


def discover() -> list[str]:
    return sorted(
        p.stem
        for p in SCRIPTS.glob("*.py")
        if p.name.startswith(("audit_", "hardening_", "features_"))
        or p.name.endswith(("_smoke.py", "_ui.py", "_check.py"))
    )


def choose(args: argparse.Namespace) -> list[str]:
    names: list[str] = []
    if args.group == "all":
        names.extend(ALL_ORDER)
    elif args.group:
        if args.group not in GROUPS:
            raise SystemExit(f"未知分组：{args.group}（可用：{', '.join(['all', *GROUPS])}）")
        names.extend(GROUPS[args.group])
    for raw in args.scripts:
        names.append(Path(raw).stem if raw.endswith(".py") else raw)
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def run_one(name: str, *, timeout: int) -> tuple[str, int, float, str]:
    path = script_path(name)
    if not path.is_file():
        return name, 127, 0.0, f"脚本不存在：{path}"
    started = time.perf_counter()
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    try:
        proc = subprocess.run(
            [sys.executable, str(path)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout)),
        )
        elapsed = time.perf_counter() - started
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return name, int(proc.returncode), elapsed, output
    except subprocess.TimeoutExpired as exc:
        elapsed = time.perf_counter() - started
        out = ""
        if exc.stdout:
            out += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
        if exc.stderr:
            out += "\n" + (exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode("utf-8", "replace"))
        return name, 124, elapsed, out + f"\n[fail] 超时（>{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return name, 1, time.perf_counter() - started, f"[fail] 启动失败：{exc}"


def main() -> int:
    parser = argparse.ArgumentParser(description="CloudNETP 统一回归运行器")
    parser.add_argument("scripts", nargs="*", help="要运行的脚本名（不带 .py 也可以）")
    parser.add_argument("--group", "-g", help=f"分组：all 或 {', '.join(GROUPS)}")
    parser.add_argument("--list", action="store_true", help="列出分组与已发现脚本")
    parser.add_argument("--timeout", type=int, default=600, help="单个脚本超时秒数（默认 600）")
    parser.add_argument("--fail-fast", action="store_true", help="首个失败后立即停止")
    parser.add_argument("--quiet", action="store_true", help="只输出汇总（失败时附带尾部日志）")
    parser.add_argument("--json", dest="json_path", help="把结果 JSON 写到文件")
    args = parser.parse_args()

    if args.list:
        print("分组：")
        for group, items in GROUPS.items():
            print(f"  {group}: {', '.join(items)}")
        print("\n已发现的回归脚本：")
        for name in discover():
            print(f"  {name}")
        return 0

    names = choose(args)
    if not names:
        parser.print_help()
        return 2

    results: list[dict] = []
    failed = 0
    print(f"共 {len(names)} 个脚本，超时 {args.timeout}s/个，Python：{sys.executable}")
    for index, name in enumerate(names, 1):
        if not args.quiet:
            print(f"\n[{index}/{len(names)}] {name} ...", flush=True)
        actual, code, elapsed, output = run_one(name, timeout=args.timeout)
        ok = code == 0
        if not ok:
            failed += 1
        results.append(
            {"name": actual, "ok": ok, "code": code, "elapsed": round(elapsed, 2)}
        )
        if args.quiet:
            tail = ""
            if not ok:
                lines = output.strip().splitlines()
                tail = "\n".join(lines[-30:])
        else:
            tail = output.strip()
            if ok and len(tail) > 600:
                tail = "\n".join(tail.splitlines()[-8:])
            if tail:
                print(tail)
        if not ok:
            print(f"  => 失败（exit={code}，{elapsed:.1f}s）")
            if args.quiet and tail:
                print(tail)
            if args.fail_fast:
                break
        else:
            print(f"  => 通过（{elapsed:.1f}s）")
        sys.stdout.flush()

    total_time = sum(r["elapsed"] for r in results)
    print("\n===== 回归汇总 =====")
    for item in results:
        mark = "OK  " if item["ok"] else "FAIL"
        print(f"  {mark} {item['name']:<32} exit={item['code']:<3} {item['elapsed']:>6.1f}s")
    print(f"通过 {len(results) - failed} / {len(results)}，失败 {failed}，总耗时 {total_time:.1f}s")
    if args.json_path:
        Path(args.json_path).write_text(
            json.dumps(
                {"ok": failed == 0, "results": results, "elapsed": round(total_time, 2)},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
