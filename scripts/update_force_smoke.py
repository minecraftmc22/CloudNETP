# -*- coding: utf-8 -*-
"""更新器「强制更新」回归：工作区有未提交改动 / 本地与远端分叉时自动对齐远端 main。

    ./.venv/Scripts/python.exe scripts/update_force_smoke.py
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import update_service  # noqa: E402

PASS = FAIL = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  OK   {label} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL {label} {extra}")


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        encoding="utf-8", errors="replace",
    )
    return proc.stdout.strip()


def write_config(repo: Path, version: str) -> None:
    p = repo / "app" / "config.py"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f'VERSION: str = "{version}"\n', encoding="utf-8")


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cloudnetp-update-force-")).resolve()
    try:
        bare = tmp / "origin.git"
        git(tmp, "init", "--bare", "-b", "main", str(bare))
        seed = tmp / "seed"
        git(tmp, "clone", str(bare), str(seed))
        git(seed, "config", "user.name", "tester")
        git(seed, "config", "user.email", "tester@example.test")
        git(seed, "checkout", "-B", "main")
        write_config(seed, "0.1.0")
        (seed / "requirements.txt").write_text("demo==1\n", encoding="utf-8")
        commit_all(seed, "seed")
        git(seed, "push", "-u", "origin", "main")

        work = tmp / "work"
        git(tmp, "clone", str(bare), str(work))
        git(work, "config", "user.name", "tester")
        git(work, "config", "user.email", "tester@example.test")

        # 远端出新版本
        write_config(seed, "0.2.0")
        commit_all(seed, "v0.2.0")
        git(seed, "push", "origin", "main")

        # 本地先制造未提交改动，原有实现会直接拒绝更新
        cfg = work / "app" / "config.py"
        cfg.write_text(cfg.read_text(encoding="utf-8") + "# dirty local edit\n", encoding="utf-8")
        res = update_service.apply_update(root=work, restart=False, trigger="manual")
        check(
            "有未提交改动时强制更新成功",
            res.get("ok") is True and res.get("updated") is True and res.get("forced") is True
            and res.get("toVersion") == "0.2.0",
            str(res)[:220],
        )
        check("本地未提交改动被丢弃", "# dirty local edit" not in cfg.read_text(encoding="utf-8"))
        check("工作区恢复干净", git(work, "status", "--porcelain", "--untracked-files=no") == "")

        # 已经是最新版本但工作区脏：强制还原并返回 ok
        req = work / "requirements.txt"
        req.write_text("dirty===9\n", encoding="utf-8")
        res2 = update_service.apply_update(root=work, restart=False, trigger="manual")
        check(
            "已是最新版本时仍强制丢弃未提交改动",
            res2.get("ok") is True and res2.get("updated") is False and res2.get("forced") is True
            and "强制" in str(res2.get("message") or ""),
            str(res2)[:200],
        )
        check("未提交的 requirements 被还原", req.read_text(encoding="utf-8") == "demo==1\n")

        # 本地提交与远端分叉：merge --ff-only 失败后强制对齐远端
        write_config(work, "0.9.9-local")
        commit_all(work, "local unpushed commit")
        write_config(seed, "0.3.0")
        commit_all(seed, "v0.3.0")
        git(seed, "push", "origin", "main")
        res3 = update_service.apply_update(root=work, restart=False, trigger="manual")
        check(
            "本地提交分叉时强制对齐远端",
            res3.get("ok") is True and res3.get("updated") is True and res3.get("forced") is True
            and res3.get("toVersion") == "0.3.0"
            and "diverged" in (res3.get("forcedReasons") or []),
            str(res3)[:240],
        )
        check("分叉后 HEAD 跟远端一致", git(work, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n===== {PASS} 通过 / {FAIL} 失败 =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
