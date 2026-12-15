## 改了什么

<!-- 一句话说明这个 PR 解决的问题；必要时补充背景。 -->

## 关联 Issue

<!-- Closes #123 / Refs #456；没有就写「无」。 -->

## 类型

- [ ] Bug 修复
- [ ] 新功能
- [ ] 安全加固（请先按 SECURITY.md 私下沟通，不要在公开 PR 里贴利用细节）
- [ ] 性能 / 重构
- [ ] 文档 / i18n
- [ ] 部署 / Docker

## 测试

<!-- 写清楚怎么验证的，附命令和结果。 -->

- [ ] `python -m compileall -q app`
- [ ] `python scripts/i18n_check.py`（0 缺译）
- [ ] `python scripts/changelog_check.py`（版本号一致）
- [ ] 相关 `scripts/*_smoke.py` / `*_ui.py` 通过：
- [ ] 测试使用隔离数据库 / 临时 `STORAGE_DIR`，没有写入 `.env` 指向的真实库

## 检查清单

- [ ] 版本号四处同步：`app/config.py`、`static/sw.js`、`static/index.html`、`about.js`
- [ ] 更新日志已补，且没有泄露真实后台入口 / 密钥 / 用户数据
- [ ] 新文案已补 `static/js/i18n/en-US.js`
- [ ] 数据库变更走 `ensure_schema` 的补列 / 回填，兼容 SQLite 与 MySQL
- [ ] 写操作有 `check_origin`，后台接口有权限校验，敏感操作有审计日志
- [ ] 没有提交 `.env`、`dev.db`、`storage/`、密钥或真实用户数据
- [ ] UI 改动附截图（桌面 + 手机）

## 截图 / 补充

<!-- 可选：前后对比、录屏、兼容性说明。 -->