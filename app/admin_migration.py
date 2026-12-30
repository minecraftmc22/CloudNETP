"""旧版管理员升级适配：状态检测、备份、候选快照与事务迁移。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import admin_auth
from .config import settings
from .models import (
    AdminAccount,
    AdminMigrationCandidate,
    AdminMigrationState,
    AdminSettings,
    AdminSession,
    AuditLog,
    User,
    utcnow,
)
from .security import password_problem, hash_password, username_problem

log = logging.getLogger("uvicorn.error").getChild("cloudnetp.admin_migration")

STATE_ID = 1

# 首次初始化令牌：优先 .env 的 ADMIN_BOOTSTRAP_TOKEN；否则落到存储目录的文件里，
# 多实例共享同一个存储目录时读同一份令牌。存储目录不可写时退化为进程内临时令牌。
_BOOTSTRAP_EPHEMERAL = ""


def bootstrap_token_path() -> Path:
    return Path(settings.STORAGE_DIR) / ".admin_bootstrap_token"


def bootstrap_token() -> str:
    """首次启用管理后台创建站长所需的初始化令牌。"""
    global _BOOTSTRAP_EPHEMERAL
    env_token = (settings.ADMIN_BOOTSTRAP_TOKEN or "").strip()
    if env_token:
        return env_token
    path = bootstrap_token_path()
    try:
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            if token:
                return token
    except OSError:
        pass
    if _BOOTSTRAP_EPHEMERAL:
        return _BOOTSTRAP_EPHEMERAL
    token = secrets.token_urlsafe(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except OSError:
        _BOOTSTRAP_EPHEMERAL = token
    return token


def verify_bootstrap_token(candidate: str) -> bool:
    expected = bootstrap_token()
    value = str(candidate or "").strip()
    return bool(expected and value) and hmac.compare_digest(value, expected)


def clear_bootstrap_token() -> None:
    """初始化完成后清掉自动生成的令牌文件（.env 配置的令牌不动）。"""
    global _BOOTSTRAP_EPHEMERAL
    _BOOTSTRAP_EPHEMERAL = ""
    if (settings.ADMIN_BOOTSTRAP_TOKEN or "").strip():
        return
    try:
        bootstrap_token_path().unlink(missing_ok=True)
    except OSError:
        pass


def get_state(db: Session) -> AdminMigrationState | None:
    return db.get(AdminMigrationState, STATE_ID)


def legacy_admin_users(db: Session) -> list[User]:
    return list(
        db.scalars(
            select(User)
            .where(or_(User.role == 1, User.is_super.is_(True)))
            .order_by(User.id.asc())
        ).all()
    )


def admin_count(db: Session) -> int:
    return int(db.scalar(select(func.count()).select_from(AdminAccount)) or 0)


def is_required(db: Session) -> bool:
    """是否处于旧版升级适配未完成状态。"""
    state = get_state(db)
    if state is not None and state.status == "completed":
        return False
    if admin_count(db) > 0:
        return False
    return bool(legacy_admin_users(db))


def is_setup_required(db: Session) -> bool:
    """全新安装：没有任何管理员账号，也没有旧版管理员候选。"""
    state = get_state(db)
    if state is not None and state.status == "completed":
        return False
    if admin_count(db) > 0:
        return False
    return not legacy_admin_users(db)


def can_operate_migration(db: Session, user: User | None) -> bool:
    """旧版升级适配只能由旧版站长（is_super）操作；若旧库没有任何超管标记，
    允许旧版管理员候选操作，避免历史数据把自己锁死。"""
    if user is None:
        return False
    legacy = legacy_admin_users(db)
    if not any(u.id == user.id for u in legacy):
        return False
    if user.is_super:
        return True
    return not any(u.is_super for u in legacy)


def ensure_state(db: Session) -> AdminMigrationState:
    """确保有状态行与旧管理员候选快照；不负责提交。"""
    state = get_state(db)
    if state is not None:
        if state.status != "completed":
            _ensure_candidates(db)
        return state
    if admin_count(db) > 0:
        now = utcnow()
        state = AdminMigrationState(
            id=STATE_ID,
            status="completed",
            target_version=settings.VERSION,
            started_at=now,
            completed_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(state)
        db.flush()
        return state
    now = utcnow()
    legacy = legacy_admin_users(db)
    state = AdminMigrationState(
        id=STATE_ID,
        status="pending" if legacy else "pending",
        target_version=settings.VERSION,
        started_at=now if legacy else None,
        created_at=now,
        updated_at=now,
    )
    db.add(state)
    db.flush()
    _ensure_candidates(db)
    return state


def _ensure_candidates(db: Session) -> list[AdminMigrationCandidate]:
    existing = list(
        db.scalars(select(AdminMigrationCandidate).order_by(AdminMigrationCandidate.id.asc())).all()
    )
    if existing:
        return existing
    now = utcnow()
    rows: list[AdminMigrationCandidate] = []
    for user in legacy_admin_users(db):
        decision = "super" if user.is_super else "admin"
        row = AdminMigrationCandidate(
            source_user_id=user.id,
            username=user.username,
            display_name=user.display_name,
            legacy_role=int(user.role or 0),
            legacy_is_super=bool(user.is_super),
            default_decision=decision,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        rows.append(row)
    db.flush()
    return rows


def status_payload(db: Session) -> dict:
    if not is_setup_required(db) and not is_required(db):
        state = get_state(db)
        return {
            "required": False,
            "setupRequired": False,
            "status": "completed",
            "targetVersion": (state.target_version if state else settings.VERSION),
            "candidateCount": 0,
        }
    state = ensure_state(db)
    if is_setup_required(db):
        return {
            "required": False,
            "setupRequired": True,
            "status": "setup",
            "targetVersion": state.target_version or settings.VERSION,
            "candidateCount": 0,
        }
    candidates = _ensure_candidates(db)
    return {
        "required": True,
        "setupRequired": False,
        "status": state.status,
        "targetVersion": state.target_version or settings.VERSION,
        "candidateCount": len(candidates),
        "backupReady": bool(state.backup_path and Path(state.backup_path).is_file()),
    }


# --------------------------------------------------------------------------- #
# 备份
# --------------------------------------------------------------------------- #
def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(value)).decode("ascii")}
    return str(value)


def _backup_sqlite_file(src_path: Path, dst_path: Path) -> None:
    src = sqlite3.connect(str(src_path), timeout=30)
    try:
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _backup_logical(db: Session, dst_path: Path) -> None:
    from .db import Base

    data: dict[str, Any] = {
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "version": settings.VERSION,
        "tables": {},
    }
    for table in Base.metadata.sorted_tables:
        rows = []
        for row in db.execute(select(table)).mappings():
            rows.append({k: v for k, v in row.items()})
        data["tables"][table.name] = rows
    dst_path.write_text(
        json.dumps(data, ensure_ascii=False, default=_json_default),
        encoding="utf-8",
    )


def ensure_backup(db: Session, state: AdminMigrationState) -> tuple[str, str]:
    """迁移前备份；已有且校验通过则复用。返回 (path, sha256)。"""
    if state.backup_path:
        path = Path(state.backup_path)
        if path.is_file() and state.backup_sha256:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest == state.backup_sha256:
                return str(path), state.backup_sha256
            # 文件已被改动/损坏，重新备份覆盖
    backup_dir = settings.STORAGE_DIR / "db" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bind = db.get_bind()
    url = getattr(bind, "url", None)
    sqlite_file: Path | None = None
    if url is not None and getattr(url, "get_backend_name", lambda: "")() == "sqlite":
        database = getattr(url, "database", None)
        if database and str(database) != ":memory:" and Path(str(database)).is_file():
            sqlite_file = Path(str(database))
    try:
        if sqlite_file is not None:
            dst = backup_dir / f"admin_split_{stamp}.sqlite3"
            _backup_sqlite_file(sqlite_file, dst)
        else:
            dst = backup_dir / f"admin_split_{stamp}.json"
            _backup_logical(db, dst)
        try:
            dst.chmod(0o600)
        except OSError:
            pass
        sha = hashlib.sha256(dst.read_bytes()).hexdigest()
    except Exception as exc:  # noqa: BLE001
        state.last_error = f"备份失败：{exc}"[:500]
        state.updated_at = utcnow()
        db.flush()
        log.exception("管理员迁移前备份失败")
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            f"迁移前备份失败，已中止迁移：{exc}",
        ) from None
    state.backup_path = str(dst)
    state.backup_sha256 = sha
    state.last_error = None
    state.started_at = state.started_at or utcnow()
    state.updated_at = utcnow()
    db.flush()
    return str(dst), sha


# --------------------------------------------------------------------------- #
# 迁移执行
# --------------------------------------------------------------------------- #
_DECISIONS = {"super", "admin", "drop"}


def _validate_password(value: str | None) -> str:
    if not value or not str(value).strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "保留的管理员账号必须重设独立密码")
    problem = password_problem(str(value))
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    return str(value)


def _create_admin_account(
    db: Session,
    *,
    username: str,
    password: str,
    is_super: bool,
    display_name: str | None,
    legacy_user_id: int | None,
) -> AdminAccount:
    problem = username_problem(username)
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    exists = db.scalar(
        select(AdminAccount).where(func.lower(AdminAccount.username) == username.lower())
    )
    if exists is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"管理员用户名 {username} 已存在")
    now = utcnow()
    admin = AdminAccount(
        username=username,
        password_hash=hash_password(password),
        display_name=(display_name or username)[:32],
        is_super=bool(is_super),
        disabled=False,
        permission_overrides={},
        token_version=1,
        legacy_user_id=legacy_user_id,
        created_at=now,
        updated_at=now,
    )
    db.add(admin)
    db.flush()
    admin_auth.ensure_admin_settings(db, admin.id)
    return admin


def complete_migration(
    db: Session,
    *,
    decisions: list[dict] | None = None,
    new_admin: dict | None = None,
    legacy_user_id: int | None = None,
) -> dict:
    """执行迁移（调用方负责事务/提交与迁移锁）。幂等：已完成直接返回。"""
    state = get_state(db)
    if state is not None and state.status == "completed":
        return {
            "alreadyCompleted": True,
            "status": "completed",
            "admins": [],
            "dropped": [],
        }
    setup = is_setup_required(db)
    if setup:
        if not new_admin or not isinstance(new_admin, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请输入站长账号和密码")
        username = str(new_admin.get("username") or "").strip()
        password = _validate_password(new_admin.get("password"))
        state = ensure_state(db)
        admin = _create_admin_account(
            db,
            username=username,
            password=password,
            is_super=True,
            display_name=username,
            legacy_user_id=None,
        )
        now = utcnow()
        state.status = "completed"
        state.completed_at = now
        state.completed_by_admin_id = admin.id
        state.updated_at = now
        state.last_error = None
        admin_auth.log_admin_action(
            db,
            "admin_migration_complete",
            admin.id,
            {"mode": "fresh_setup", "created": [{"id": admin.id, "username": admin.username, "role": "super"}]},
        )
        db.flush()
        return {
            "alreadyCompleted": False,
            "status": "completed",
            "admins": [{"id": admin.id, "username": admin.username, "isSuper": True}],
            "dropped": [],
        }

    state = ensure_state(db)
    if state.status == "completed":
        return {"alreadyCompleted": True, "status": "completed", "admins": [], "dropped": []}
    ensure_backup(db, state)
    candidates = _ensure_candidates(db)
    if not candidates:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可迁移的旧版管理员")
    decisions = decisions or []
    by_source: dict[int, dict] = {}
    for item in decisions:
        if not isinstance(item, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "迁移决策格式不正确")
        try:
            sid = int(item.get("sourceUserId") if "sourceUserId" in item else item.get("source_user_id"))
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "迁移决策缺少旧用户 id") from None
        decision = str(item.get("decision") or "").strip().lower()
        if decision not in _DECISIONS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "每个旧管理员必须选择 super / admin / drop")
        by_source[sid] = item
    missing = [c.source_user_id for c in candidates if c.source_user_id not in by_source]
    if missing:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"还有 {len(missing)} 个旧管理员未选择保留方式",
        )
    unknown = [sid for sid in by_source if sid not in {c.source_user_id for c in candidates}]
    if unknown:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "迁移决策包含未知的旧用户")

    # 先统一校验（确认至少保留一个超级管理员、密码/用户名合法）
    supers = sum(1 for c in candidates if str(by_source[c.source_user_id].get("decision")) == "super")
    if supers < 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "至少需要保留一个旧管理员并设为超级管理员"
        )
    for cand in candidates:
        item = by_source[cand.source_user_id]
        decision = str(item.get("decision")).strip().lower()
        if decision in ("super", "admin"):
            _validate_password(item.get("password"))
            problem = username_problem(cand.username)
            if problem:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, f"旧账号 {cand.username}：{problem}")

    now = utcnow()
    created: list[dict] = []
    dropped: list[dict] = []
    first_super_id: int | None = None
    for cand in candidates:
        item = by_source[cand.source_user_id]
        decision = str(item.get("decision")).strip().lower()
        if decision == "drop":
            cand.final_decision = "drop"
            cand.admin_id = None
            cand.updated_at = now
            dropped.append({"id": cand.source_user_id, "username": cand.username})
        else:
            admin = _create_admin_account(
                db,
                username=cand.username,
                password=str(item.get("password")),
                is_super=(decision == "super"),
                display_name=cand.display_name,
                legacy_user_id=cand.source_user_id,
            )
            if decision == "super" and first_super_id is None:
                first_super_id = admin.id
            cand.final_decision = decision
            cand.admin_id = admin.id
            cand.updated_at = now
            created.append(
                {"id": admin.id, "username": admin.username, "isSuper": admin.is_super}
            )
    # 旧版管理员用户全部降为普通用户：保留普通身份/文件，不再拥有后台权限
    legacy_ids = [c.source_user_id for c in candidates]
    for user in db.scalars(select(User).where(User.id.in_(legacy_ids))).all():
        user.role = 0
        user.is_super = False
        user.token_version = int(user.token_version or 1) + 1

    state.status = "completed"
    state.completed_at = now
    state.completed_by_admin_id = first_super_id
    state.updated_at = now
    state.last_error = None
    admin_auth.log_admin_action(
        db,
        "admin_migration_complete",
        first_super_id,
        {
            "mode": "legacy_candidates",
            "created": created,
            "dropped": dropped,
            "backupSha256": state.backup_sha256,
            "legacyUser": legacy_user_id,
        },
    )
    db.flush()
    return {
        "alreadyCompleted": False,
        "status": "completed",
        "admins": created,
        "dropped": dropped,
    }


def candidates_payload(db: Session) -> list[dict]:
    rows = _ensure_candidates(db)
    return [
        {
            "sourceUserId": c.source_user_id,
            "username": c.username,
            "displayName": c.display_name or c.username,
            "legacyRole": c.legacy_role,
            "legacyIsSuper": bool(c.legacy_is_super),
            "defaultDecision": c.default_decision,
            "decision": c.final_decision,
            "adminId": c.admin_id,
        }
        for c in rows
    ]
