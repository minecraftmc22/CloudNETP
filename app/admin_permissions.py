"""管理后台权限目录与路由权限映射。

后台管理员分两类：
- 超级管理员（is_super=True）：拥有全部权限，包括所有 super_only 项；
- 普通管理员：默认权限集合（DEFAULT_PERMISSIONS）再叠加个人的
  permission_overrides（True 增加 / False 关闭），但永远不能获得 super_only 项。

所有 /api/admin/* 业务接口由 admin_guard 统一鉴权；未登记的路径默认拒绝（除非
在豁免前缀中：管理员登录/迁移接口）。新增后台路由时记得更新 permission_for()。
"""

from __future__ import annotations

from typing import Any

# key, group, label, default_for_normal_admin, super_only
_DEFS: list[tuple[str, str, str, bool, bool]] = [
    ("overview.view", "overview", "查看概览", True, False),
    ("users.view", "users", "查看用户列表/详情", True, False),
    ("users.edit", "users", "编辑用户资料/配额", True, False),
    ("users.ban", "users", "封禁/解封用户", True, False),
    ("users.password", "users", "重置用户密码", True, False),
    ("users.avatar", "users", "管理用户头像", True, False),
    ("users.delete", "users", "删除用户", True, False),
    ("audit.view", "audit", "查看审核页面", True, False),
    ("audit.reports", "audit", "处理分享举报", True, False),
    ("audit.chat_reports", "audit", "处理聊天举报", True, False),
    ("audit.appeals", "audit", "处理封禁申诉", True, False),
    ("audit.quota_requests", "audit", "处理存储扩容申请", True, False),
    ("tasks.view", "tasks", "查看任务中心", True, False),
    ("tasks.manage", "tasks", "管理任务与审核提交", True, False),
    ("feedback.view", "feedback", "查看意见反馈", True, False),
    ("feedback.manage", "feedback", "处理/删除意见反馈", True, False),
    ("logs.view", "logs", "查看审计日志", True, False),
    ("logs.purge", "logs", "清理审计日志", False, True),
    ("storage.view", "storage", "查看存储/队列概况", True, False),
    ("storage.orphans", "storage", "清理孤儿/无人引用文件", True, False),
    ("storage.cleanup", "storage", "执行自动/快传清理", True, False),
    ("jobs.view", "storage", "查看后台任务队列", True, False),
    ("jobs.retry", "storage", "重试后台任务", True, False),
    ("settings.site", "settings", "修改站点设置", True, False),
    ("settings.quick", "settings", "查看/清理快传设置", True, False),
    ("settings.security", "settings", "后台安全入口设置", False, True),
    ("settings.mail", "settings", "邮箱服务配置", False, True),
    ("settings.oauth", "settings", "第三方登录配置", False, True),
    ("settings.ai_default", "settings", "默认 AI 接口配置", False, True),
    ("settings.ai_audit", "settings", "AI 审核接口配置", False, True),
    ("settings.lyrics", "settings", "歌词来源与凭据", False, True),
    ("settings.netease", "settings", "网易云登录态/Cookie", False, True),
    ("settings.db", "settings", "数据库与容灾配置", False, True),
    ("settings.update", "settings", "版本更新", False, True),
    ("audit.ai", "audit", "使用 AI 审核队列/批量审核", True, False),
    ("admins.view", "admins", "查看管理员账号", False, True),
    ("admins.manage", "admins", "管理管理员账号与权限", False, True),
]

PERMISSIONS: dict[str, dict[str, Any]] = {
    key: {
        "key": key,
        "group": group,
        "label": label,
        "default": default,
        "superOnly": super_only,
    }
    for key, group, label, default, super_only in _DEFS
}
SUPER_ONLY: frozenset[str] = frozenset(k for k, v in PERMISSIONS.items() if v["superOnly"])
DEFAULT_PERMISSIONS: frozenset[str] = frozenset(
    k for k, v in PERMISSIONS.items() if v["default"] and not v["superOnly"]
)


def normalize_overrides(raw: Any) -> dict[str, bool]:
    """只保留已知、非超管专属且值为 bool 的覆盖项（持久化前清洗）。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, bool] = {}
    for key, value in raw.items():
        if key in PERMISSIONS and key not in SUPER_ONLY and isinstance(value, bool):
            out[str(key)] = value
    return out


def validate_overrides(raw: Any) -> str | None:
    """校验提交的覆盖项；返回错误文案或 None。"""
    if not isinstance(raw, dict):
        return "权限覆盖必须是对象"
    for key, value in raw.items():
        if key not in PERMISSIONS:
            return f"未知权限项：{key}"
        if key in SUPER_ONLY:
            return f"{key} 是超级管理员专属权限，不能授予普通管理员"
        if not isinstance(value, bool):
            return f"权限项 {key} 的值必须是布尔值"
    return None


def effective_permissions(admin: Any) -> dict[str, bool]:
    """计算某个管理员的有效权限表（key -> bool）。"""
    if getattr(admin, "is_super", False):
        return {key: True for key in PERMISSIONS}
    overrides = normalize_overrides(getattr(admin, "permission_overrides", None))
    result = {key: False for key in PERMISSIONS}
    for key in DEFAULT_PERMISSIONS:
        result[key] = True
    for key, value in overrides.items():
        if key not in SUPER_ONLY:
            result[key] = bool(value)
    for key in SUPER_ONLY:
        result[key] = False
    return result


def has_permission(admin: Any, key: str | None) -> bool:
    if key is None:
        return True
    if getattr(admin, "is_super", False):
        return True
    if key in SUPER_ONLY:
        return False
    overrides = normalize_overrides(getattr(admin, "permission_overrides", None))
    if key in overrides:
        return bool(overrides[key])
    return key in DEFAULT_PERMISSIONS


def catalog_payload() -> dict:
    return {
        "items": list(PERMISSIONS.values()),
        "defaults": sorted(DEFAULT_PERMISSIONS),
        "superOnly": sorted(SUPER_ONLY),
    }


def permission_for(method: str, path: str) -> str | None:
    """把后台请求路径映射到权限 key；None = 仅要求已登录管理员。

    未登记的 /api/admin/* 路径返回 "__unmapped__"：超管仍可访问（方便新增
    运维接口），普通管理员默认拒绝，避免新接口漏配权限后对普通管理员敞开。
    """
    m = method.upper()
    p = (path or "").rstrip("/") or "/"
    if not p.startswith("/api/admin"):
        return None
    sub = p[len("/api/admin") :] or "/"
    # 登录/迁移/个人设置由各自的认证逻辑处理；个人设置只要求管理员已登录
    if sub.startswith("/auth/") or sub.startswith("/migration/"):
        return None
    if sub == "/me" or sub.startswith("/me/"):
        return None
    if sub == "/admins" or sub.startswith("/admins/"):
        return "admins.manage" if m != "GET" else "admins.view"
    if sub == "/overview":
        return "overview.view"
    if sub == "/users":
        return "users.view"
    if sub == "/avatar" or sub.startswith("/avatar/"):
        # 后台列表 / 资料弹窗里的用户头像：只要能看到用户列表就能读（0.8.8 新增接口，
        # 漏登记权限会被 __unmapped__ 默认拒绝，普通管理员头像全部 403）
        return "users.view"
    if sub.startswith("/users/"):
        if "/password" in sub:
            return "users.password"
        if "/avatar" in sub:
            return "users.avatar"
        if m == "DELETE":
            return "users.delete"
        if m == "GET":
            return "users.view"
        # PATCH /users/{id} 内同一请求可能只改配额/资料或封禁/资料封禁：
        # 由路由按实际提交字段二次校验 users.edit / users.ban，这里不先卡死。
        return None
    if sub == "/settings" or sub.startswith("/settings/"):
        # GET 也需要 settings.site：普通管理员默认可以查看/修改非凭据站点设置
        return "settings.site"
    if sub == "/quick" or sub.startswith("/quick/"):
        if "/cleanup" in sub:
            return "storage.cleanup"
        return "settings.quick"
    if sub == "/security" or sub.startswith("/security/"):
        return "settings.security"
    if sub == "/db" or sub.startswith("/db/"):
        return "settings.db"
    if sub == "/netease" or sub.startswith("/netease/"):
        return "settings.netease"
    if sub == "/ai" or sub.startswith("/ai/"):
        return "settings.ai_default"
    if sub == "/lyrics" or sub.startswith("/lyrics/"):
        return "settings.lyrics"
    if sub == "/mail" or sub.startswith("/mail/"):
        return "settings.mail"
    if sub == "/oauth" or sub.startswith("/oauth/"):
        return "settings.oauth"
    if sub == "/ai-audit" or sub.startswith("/ai-audit/"):
        # 配置读取（snapshot 只回掩码）跟审核页一起开放给 audit.ai；改配置 / 测试连接
        # 会把密钥带到任意主机，仍只给超管
        if m == "GET" and sub == "/ai-audit/config":
            return "audit.ai"
        if sub.startswith("/ai-audit/config") or sub.startswith("/ai-audit/test"):
            return "settings.ai_audit"
        return "audit.ai"
    if sub == "/update" or sub.startswith("/update/"):
        return "settings.update"
    if sub == "/logs" or sub.startswith("/logs/"):
        if sub.endswith("/purge") or "/purge" in sub:
            return "logs.purge"
        return "logs.view"
    if sub == "/reports" or sub.startswith("/reports/"):
        return "audit.reports"
    if sub == "/chat-reports" or sub.startswith("/chat-reports/"):
        return "audit.chat_reports"
    if sub == "/blacklist" or sub.startswith("/blacklist/"):
        return "audit.reports"
    if sub == "/appeals" or sub.startswith("/appeals/"):
        return "audit.appeals"
    if sub == "/quota-requests" or sub.startswith("/quota-requests/"):
        return "audit.quota_requests"
    if sub == "/tasks" or sub.startswith("/tasks/"):
        return "tasks.view" if m == "GET" else "tasks.manage"
    if sub == "/task-submissions" or sub.startswith("/task-submissions/"):
        return "tasks.view" if m == "GET" else "tasks.manage"
    if sub == "/feedback" or sub.startswith("/feedback/"):
        return "feedback.view" if m == "GET" else "feedback.manage"
    if sub == "/jobs" or sub.startswith("/jobs/"):
        return "jobs.retry" if m == "POST" else "jobs.view"
    if sub == "/storage" or sub.startswith("/storage/"):
        if sub.startswith("/storage/orphans"):
            return "storage.orphans"
        if sub.startswith("/storage/cleanup"):
            return "storage.view" if m == "GET" else "storage.cleanup"
        return "storage.view"
    if sub.startswith("/maintenance/"):
        return "storage.orphans"
    # 未登记路径：普通管理员拒绝，超管放行
    return "__unmapped__"
