-- ============================================================
-- CloudNETP v0.1.0 — MySQL 8.x 建表脚本
-- 字符集 utf8mb4 / InnoDB；时间列由应用层写入 UTC（naive）
-- 说明：也可以让应用启动时自动建表（SQLAlchemy create_all），
--       本脚本用于手工初始化或审阅结构。
-- ============================================================

CREATE DATABASE IF NOT EXISTS cloudnetp
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
USE cloudnetp;

-- ------------------------------------------------------------
-- 用户
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
  id            BIGINT       NOT NULL AUTO_INCREMENT,
  username      VARCHAR(32)  NOT NULL,
  password_hash VARCHAR(255) NOT NULL COMMENT 'scrypt$n$r$p$salt$hash',
  password_set  TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '0 = 第三方自动建号，首次登录需补设密码',
  display_name  VARCHAR(32)  NULL COMMENT '昵称，空则回落到 username',
  bio           VARCHAR(200) NULL COMMENT '个人简介',
  avatar        VARCHAR(64)  NULL COMMENT '头像文件名，文件在 storage/avatars/',
  dav_ha1       VARCHAR(32)  NULL COMMENT 'WebDAV Digest 用的 MD5(user:realm:password)',
  email         VARCHAR(254) NULL COMMENT '绑定邮箱，可用于登录与找回密码',
  email_verified TINYINT(1)  NOT NULL DEFAULT 0 COMMENT '邮箱验证码验过才算已验证',
  role          TINYINT      NOT NULL DEFAULT 0 COMMENT '0 普通 1 管理员',
  is_super      TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '超级管理员：只有超管能调整成员角色',
  quota_bytes   BIGINT       NOT NULL DEFAULT 10737418240 COMMENT '默认 10 GiB',
  used_bytes    BIGINT       NOT NULL DEFAULT 0 COMMENT '冗余累加，配额判断 O(1)',
  bonus_quota_bytes BIGINT   NOT NULL DEFAULT 0 COMMENT '任务奖励等额外空间，有效配额 = quota_bytes + bonus_quota_bytes',
  banned        TINYINT(1)   NOT NULL DEFAULT 0,
  ban_reason    VARCHAR(200) NULL COMMENT '封禁原因，展示给用户',
  banned_at     DATETIME     NULL COMMENT '本次封禁开始时间',
  ban_until     DATETIME     NULL COMMENT '到期自动解封；NULL = 永久',
  banned_by     BIGINT       NULL COMMENT '操作的管理员 id',
  token_version INT          NOT NULL DEFAULT 1 COMMENT '改密/踢下线时自增',
  two_factor_enabled TINYINT(1) NOT NULL DEFAULT 0 COMMENT '两步验证开关',
  created_at    DATETIME     NOT NULL,
  last_login_at DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_users_username (username),
  CONSTRAINT ck_users_role CHECK (role IN (0, 1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 封禁申诉（用户提交，管理员审核）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ban_appeals (
  id          BIGINT       NOT NULL AUTO_INCREMENT,
  user_id     BIGINT       NOT NULL,
  message     VARCHAR(1000) NOT NULL,
  status      VARCHAR(16)  NOT NULL DEFAULT 'pending' COMMENT 'pending / approved / rejected',
  ban_reason  VARCHAR(200) NULL COMMENT '申诉时的封禁原因快照',
  ban_until   DATETIME     NULL COMMENT '申诉时的解封时间快照',
  reply       VARCHAR(200) NULL COMMENT '管理员给用户的说明',
  handled_by  BIGINT       NULL,
  handled_at  DATETIME     NULL,
  created_at  DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_appeal_user (user_id, created_at),
  KEY idx_appeal_status (status, created_at),
  CONSTRAINT fk_appeal_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 申诉附件（内容寻址，和网盘共用 blobs；appeal_id 为空 = 还没提交的暂存件）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS appeal_attachments (
  id          BIGINT       NOT NULL AUTO_INCREMENT,
  user_id     BIGINT       NOT NULL,
  appeal_id   BIGINT       NULL COMMENT 'NULL = 暂存，提交申诉时绑定',
  sha256      CHAR(64)     NOT NULL,
  name        VARCHAR(200) NOT NULL,
  size        BIGINT       NOT NULL DEFAULT 0,
  kind        VARCHAR(8)   NOT NULL DEFAULT 'file' COMMENT 'image / video / file',
  created_at  DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_appeal_attach_user (user_id, appeal_id),
  KEY idx_appeal_attach_sha (sha256),
  KEY idx_appeal_attach_appeal (appeal_id),
  CONSTRAINT fk_attach_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT fk_attach_appeal FOREIGN KEY (appeal_id) REFERENCES ban_appeals (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 用户偏好（与凭据分离，读多写少）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_settings (
  user_id       BIGINT     NOT NULL,
  theme_mode    TINYINT    NOT NULL DEFAULT 2 COMMENT '0 亮 1 暗 2 跟随系统',
  accent_color  VARCHAR(16) NOT NULL DEFAULT '#c084fc',
  accent_style  JSON     NULL COMMENT '主题色样式：mode=solid|gradient, colors=[#rrggbb]',
  wallpaper     VARCHAR(64) NOT NULL DEFAULT 'sakura',
  show_mascot   TINYINT(1) NOT NULL DEFAULT 1,
  show_petals   TINYINT(1) NOT NULL DEFAULT 1,
  trash_enabled TINYINT(1) NOT NULL DEFAULT 1,
  view_mode     VARCHAR(8) NOT NULL DEFAULT 'grid',
  nav_collapsed TINYINT(1) NOT NULL DEFAULT 0,
  share_show_name TINYINT(1) NOT NULL DEFAULT 0 COMMENT '分享页显示完整昵称，0 则只显示前两位',
  lyrics_style    JSON     NULL COMMENT '歌词播放器样式（fontSize/hotColor/showTrans）',
  PRIMARY KEY (user_id),
  CONSTRAINT fk_settings_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 每首歌（音频节点）的歌词来源偏好
--   mode: auto=优先级(内嵌→在线→无) / song=指定在线歌曲 /
--         custom=自定义歌词文本 / none=不显示
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audio_prefs (
  node_id       BIGINT      NOT NULL,
  mode          VARCHAR(8)  NOT NULL DEFAULT 'auto',
  song_id       BIGINT      NULL,
  song_title    VARCHAR(200) NOT NULL DEFAULT '',
  song_artist   VARCHAR(200) NOT NULL DEFAULT '',
  custom_lyrics MEDIUMTEXT  NULL,
  PRIMARY KEY (node_id),
  CONSTRAINT fk_audio_pref_node FOREIGN KEY (node_id) REFERENCES nodes (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 内容寻址的物理文件：同一 sha256 全站只存一份
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS blobs (
  sha256     CHAR(64)  NOT NULL,
  size       BIGINT    NOT NULL,
  ref_count  INT       NOT NULL DEFAULT 0,
  created_at DATETIME  NOT NULL,
  PRIMARY KEY (sha256)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 逻辑节点树：文件夹与文件同表
--   · parent_id IS NULL = 用户根目录
--   · deleted_at IS NOT NULL = 在回收站
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS nodes (
  id                BIGINT       NOT NULL AUTO_INCREMENT,
  user_id           BIGINT       NOT NULL,
  parent_id         BIGINT       NULL,
  type              VARCHAR(6)   NOT NULL COMMENT 'folder / file',
  name              VARCHAR(255) NOT NULL,
  blob_sha256       CHAR(64)     NULL,
  size              BIGINT       NOT NULL DEFAULT 0,
  mime              VARCHAR(127) NULL,
  created_at        DATETIME     NOT NULL,
  updated_at        DATETIME     NOT NULL,
  deleted_at        DATETIME     NULL,
  restore_parent_id BIGINT       NULL COMMENT '删除时的原父，用于 O(1) 还原',
  PRIMARY KEY (id),
  KEY idx_node_parent (user_id, parent_id, deleted_at),
  KEY idx_node_search (user_id, deleted_at, name),
  KEY idx_node_trash  (user_id, deleted_at),
  KEY idx_node_blob   (blob_sha256),
  CONSTRAINT ck_nodes_type CHECK (type IN ('folder', 'file')),
  CONSTRAINT fk_node_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT fk_node_blob FOREIGN KEY (blob_sha256) REFERENCES blobs (sha256)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 分片上传会话
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS upload_sessions (
  id             CHAR(36)     NOT NULL COMMENT 'UUID4',
  user_id        BIGINT       NOT NULL,
  filename       VARCHAR(255) NOT NULL,
  size           BIGINT       NOT NULL,
  mime           VARCHAR(127) NULL,
  sha256         CHAR(64)     NOT NULL,
  target_node_id BIGINT       NULL,
  chunk_size     INT          NOT NULL,
  total_chunks   INT          NOT NULL,
  status         VARCHAR(10)  NOT NULL DEFAULT 'uploading',
  created_at     DATETIME     NOT NULL,
  updated_at     DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_sess_user (user_id, status),
  CONSTRAINT ck_sess_status CHECK (status IN ('uploading', 'completed', 'aborted')),
  CONSTRAINT fk_sess_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS upload_chunks (
  session_id  CHAR(36) NOT NULL,
  chunk_index INT      NOT NULL,
  size        INT      NOT NULL,
  sha256      CHAR(64) NOT NULL,
  PRIMARY KEY (session_id, chunk_index),
  CONSTRAINT fk_chunk_sess FOREIGN KEY (session_id) REFERENCES upload_sessions (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 分享链接
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shares (
  id             BIGINT      NOT NULL AUTO_INCREMENT,
  user_id        BIGINT      NOT NULL,
  node_id        BIGINT      NOT NULL,
  token          CHAR(43)    NOT NULL COMMENT 'secrets.token_urlsafe(32)',
  extract_code   VARCHAR(255) NULL COMMENT 'scrypt 哈希；NULL 表示免提取码',
  expires_at     DATETIME    NULL,
  max_downloads  INT         NULL,
  download_count INT         NOT NULL DEFAULT 0,
  created_at     DATETIME    NOT NULL,
  revoked        TINYINT(1)  NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  UNIQUE KEY uk_share_token (token),
  KEY idx_share_user (user_id, created_at),
  CONSTRAINT fk_share_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 分享举报（审核对象是分享链接，附文件哈希与首次被举报文件名）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS share_reports (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  share_id     BIGINT       NOT NULL,
  token        CHAR(43)     NOT NULL,
  blob_sha256  CHAR(64)     NULL COMMENT '单文件分享的文件哈希；文件夹分享为 NULL',
  first_name   VARCHAR(255) NOT NULL COMMENT '第一次被举报时的文件名',
  size         BIGINT       NOT NULL DEFAULT 0,
  is_folder    TINYINT(1)   NOT NULL DEFAULT 0,
  reason       VARCHAR(200) NOT NULL DEFAULT '',
  reporter_id  BIGINT       NULL COMMENT '登录用户举报时记录；匿名举报为 NULL',
  reporter_ip  VARCHAR(45)  NULL,
  status       VARCHAR(8)   NOT NULL DEFAULT 'pending' COMMENT 'pending/approved/rejected',
  handled_by   BIGINT       NULL,
  handled_at   DATETIME     NULL,
  created_at   DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_report_share (share_id),
  KEY idx_report_blob (blob_sha256),
  KEY idx_report_status (status, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 文件哈希黑名单：禁止分享/转存，不删除文件本体
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS blocked_blobs (
  sha256      CHAR(64)     NOT NULL,
  reason      VARCHAR(200) NOT NULL DEFAULT '',
  blocked_by  BIGINT       NULL,
  created_at  DATETIME     NOT NULL,
  PRIMARY KEY (sha256)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 审计日志
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_logs (
  id         BIGINT      NOT NULL AUTO_INCREMENT,
  user_id    BIGINT      NULL,
  action     VARCHAR(32) NOT NULL,
  detail     TEXT        NULL,
  ip         VARCHAR(45) NULL,
  created_at DATETIME    NOT NULL,
  PRIMARY KEY (id),
  KEY idx_log_user (user_id, created_at),
  KEY idx_log_action (action, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 系统设置
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS system_settings (
  k VARCHAR(64) NOT NULL,
  v TEXT        NOT NULL,
  PRIMARY KEY (k)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

INSERT INTO system_settings (k, v) VALUES
  ('allow_register', '1'),
  ('site_name', 'CloudNETP'),
  ('site_announcement', ''),
  ('default_quota_bytes', '10737418240'),
  ('max_file_size_bytes', '4294967296'),
  ('chunk_size_bytes', '5242880'),
  ('trash_retention_days', '30')
ON DUPLICATE KEY UPDATE v = VALUES(v);

-- ------------------------------------------------------------
-- 看板娘 AI 历史对话（0.3.78）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ai_chat_sessions (
  id         BIGINT       NOT NULL AUTO_INCREMENT,
  user_id    BIGINT       NOT NULL,
  title      VARCHAR(200) NOT NULL DEFAULT '',
  created_at DATETIME     NOT NULL,
  updated_at DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_ais_user (user_id, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS ai_chat_messages (
  id         BIGINT       NOT NULL AUTO_INCREMENT,
  session_id BIGINT       NOT NULL,
  role       VARCHAR(9)   NOT NULL,
  content    MEDIUMTEXT   NOT NULL,
  images     MEDIUMTEXT   NULL,
  created_at DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_aim_session (session_id, id),
  CONSTRAINT fk_aim_session FOREIGN KEY (session_id)
    REFERENCES ai_chat_sessions (id) ON DELETE CASCADE,
  CONSTRAINT ck_aim_role CHECK (role IN ('user', 'assistant'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 通行密钥（WebAuthn）：只做登录第二因子
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS passkeys (
  id            BIGINT       NOT NULL AUTO_INCREMENT,
  user_id       BIGINT       NOT NULL,
  credential_id VARCHAR(255) NOT NULL COMMENT 'base64url(无填充)，全局唯一',
  public_key    BLOB         NOT NULL COMMENT 'COSE 公钥原始字节',
  sign_count    INT          NOT NULL DEFAULT 0 COMMENT '签名计数，0 表示认证器不计数',
  transports    VARCHAR(64)  NULL COMMENT 'usb,nfc,internal 之类的提示',
  aaguid        VARCHAR(36)  NULL,
  label         VARCHAR(40)  NOT NULL DEFAULT '' COMMENT '用户备注，如「我的笔记本」',
  backed_up     TINYINT(1)   NOT NULL DEFAULT 0,
  created_at    DATETIME     NOT NULL,
  last_used_at  DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_passkeys_cred (credential_id),
  KEY idx_passkeys_user (user_id),
  CONSTRAINT fk_passkeys_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 好友关系：一行一对用户，pending / accepted
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS friendships (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  requester_id BIGINT       NOT NULL,
  addressee_id BIGINT       NOT NULL,
  status       VARCHAR(12)  NOT NULL DEFAULT 'pending',
  message      VARCHAR(120) NOT NULL DEFAULT '',
  created_at   DATETIME     NOT NULL,
  updated_at   DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_friend_pair (requester_id, addressee_id),
  KEY idx_friend_addressee (addressee_id, status),
  KEY idx_friend_requester (requester_id),
  CONSTRAINT fk_friend_requester FOREIGN KEY (requester_id)
    REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT fk_friend_addressee FOREIGN KEY (addressee_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 消息中心：一条通知一个收件人（管理类事件按管理员名单展开）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS notices (
  id         BIGINT       NOT NULL AUTO_INCREMENT,
  user_id    BIGINT       NOT NULL,
  kind       VARCHAR(24)  NOT NULL DEFAULT 'system',
  title      VARCHAR(120) NOT NULL,
  body       VARCHAR(500) NOT NULL DEFAULT '',
  link       VARCHAR(160) NOT NULL DEFAULT '',
  read_at    DATETIME     NULL,
  created_at DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_notice_user (user_id, id),
  CONSTRAINT fk_notice_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 聊天会话：单聊与群聊同表（kind 区分，direct_key 保证一对只建一次）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_conversations (
  id              BIGINT      NOT NULL AUTO_INCREMENT,
  kind            VARCHAR(8)  NOT NULL DEFAULT 'direct',
  title           VARCHAR(60) NOT NULL DEFAULT '',
  owner_id        BIGINT      NOT NULL,
  direct_key      VARCHAR(40) NULL COMMENT '单聊去重键「小id-大id」，群聊为 NULL',
  last_message_id BIGINT      NULL,
  last_message_at DATETIME    NULL,
  created_at      DATETIME    NOT NULL,
  updated_at      DATETIME    NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_conv_direct (direct_key),
  KEY idx_conv_updated (updated_at),
  CONSTRAINT ck_conv_kind CHECK (kind IN ('direct', 'group'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 会话成员：last_read_id 记「读到哪条」，未读数按它之后的消息算
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_members (
  conversation_id BIGINT      NOT NULL,
  user_id         BIGINT      NOT NULL,
  role            VARCHAR(8)  NOT NULL DEFAULT 'member',
  last_read_id    BIGINT      NOT NULL DEFAULT 0,
  joined_at       DATETIME    NOT NULL,
  cleared_id      BIGINT      NOT NULL DEFAULT 0 COMMENT '清空到哪条：这个 id 之前的历史对我不可见',
  hidden_at       DATETIME    NULL COMMENT '删除聊天：只对我隐藏，对方再发消息时恢复',
  PRIMARY KEY (conversation_id, user_id),
  KEY idx_member_user (user_id),
  CONSTRAINT ck_member_role CHECK (role IN ('owner', 'member')),
  CONSTRAINT fk_member_conv FOREIGN KEY (conversation_id)
    REFERENCES chat_conversations (id) ON DELETE CASCADE,
  CONSTRAINT fk_member_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 聊天消息：撤回只置 recalled_at 并清空 body/payload，不删行
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_messages (
  id              BIGINT      NOT NULL AUTO_INCREMENT,
  conversation_id BIGINT      NOT NULL,
  sender_id       BIGINT      NOT NULL,
  kind            VARCHAR(8)  NOT NULL DEFAULT 'text',
  body            MEDIUMTEXT  NOT NULL,
  payload         MEDIUMTEXT  NULL COMMENT 'JSON：图片 {name,width,height} / 文件 {nodes[]} / 表情 {name,stickerId}',
  forwarded_from  BIGINT      NULL,
  recalled_at     DATETIME    NULL,
  created_at      DATETIME    NOT NULL,
  PRIMARY KEY (id),
  KEY idx_msg_conv (conversation_id, id),
  KEY idx_msg_sender (sender_id, created_at),
  CONSTRAINT ck_msg_kind CHECK (kind IN ('text', 'image', 'file', 'sticker', 'system')),
  CONSTRAINT fk_msg_conv FOREIGN KEY (conversation_id)
    REFERENCES chat_conversations (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 个人表情包：每人上限由后台设置（sticker_max_per_user，默认 100）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS stickers (
  id         BIGINT      NOT NULL AUTO_INCREMENT,
  user_id    BIGINT      NOT NULL,
  name       VARCHAR(40) NOT NULL DEFAULT '',
  file       VARCHAR(80) NOT NULL,
  size       INT         NOT NULL DEFAULT 0,
  hash       VARCHAR(64) NULL COMMENT '归一化后字节的 sha256，用于「已经在我的表情里」去重',
  created_at DATETIME    NOT NULL,
  PRIMARY KEY (id),
  KEY idx_sticker_user (user_id),
  KEY idx_sticker_hash (hash),
  CONSTRAINT fk_sticker_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 拉黑：blocker 不接收 blocked 的消息，也不接受对方的好友申请
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_blocks (
  blocker_id BIGINT   NOT NULL,
  blocked_id BIGINT   NOT NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (blocker_id, blocked_id),
  KEY idx_block_blocked (blocked_id),
  CONSTRAINT fk_block_blocker FOREIGN KEY (blocker_id)
    REFERENCES users (id) ON DELETE CASCADE,
  CONSTRAINT fk_block_blocked FOREIGN KEY (blocked_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 聊天举报：snapshot 保留举报时的原文，撤回也洗不掉证据
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_reports (
  id              BIGINT       NOT NULL AUTO_INCREMENT,
  message_id      BIGINT       NOT NULL,
  conversation_id BIGINT       NOT NULL,
  reporter_id     BIGINT       NOT NULL,
  target_id       BIGINT       NOT NULL,
  reason          VARCHAR(200) NOT NULL DEFAULT '',
  snapshot        TEXT         NOT NULL,
  status          VARCHAR(8)   NOT NULL DEFAULT 'pending',
  handled_by      BIGINT       NULL,
  handled_at      DATETIME     NULL,
  created_at      DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_creport_status (status, created_at),
  KEY idx_creport_target (target_id),
  CONSTRAINT ck_creport_status CHECK (status IN ('pending', 'approved', 'rejected'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 登录设备（会话）：token 带 sid，单设备可撤销；revoked_at 非空即已下线
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS login_sessions (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  user_id      BIGINT       NOT NULL,
  sid          VARCHAR(24)  NOT NULL,
  device       VARCHAR(120) NOT NULL DEFAULT '',
  ua           VARCHAR(255) NOT NULL DEFAULT '',
  ip           VARCHAR(45)  NOT NULL DEFAULT '',
  created_at   DATETIME     NOT NULL,
  last_seen_at DATETIME     NOT NULL,
  revoked_at   DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_lsession_sid (sid),
  KEY idx_lsession_user (user_id),
  CONSTRAINT fk_lsession_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- AI 审核结果：每个对象只保留最新一次（target_type + target_id 唯一）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ai_audits (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  target_type  VARCHAR(8)   NOT NULL,
  target_id    BIGINT       NOT NULL,
  verdict      VARCHAR(12)  NOT NULL DEFAULT 'uncertain',
  reason       TEXT         NOT NULL,
  user_reply   VARCHAR(500) NOT NULL DEFAULT '',
  ban_days     INT          NULL,
  confidence   INT          NOT NULL DEFAULT 0,
  model        VARCHAR(120) NOT NULL DEFAULT '',
  raw          TEXT         NULL,
  applied      TINYINT(1)   NOT NULL DEFAULT 0,
  applied_at   DATETIME     NULL,
  applied_by   BIGINT       NULL,
  created_by   BIGINT       NULL,
  created_at   DATETIME     NOT NULL,
  updated_at   DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_ai_audit_target (target_type, target_id),
  KEY idx_ai_audit_type (target_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 跨实例共享短时运行态（验证码 / challenge / 限流 / 锁 / 租约 / 票据预算）
-- 无外键；expires_at=0 表示不过期，过期行由各写入路径顺手清理
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS runtime_state (
  name         VARCHAR(191) NOT NULL,
  value        MEDIUMTEXT   NOT NULL,
  num          INT          NOT NULL DEFAULT 0,
  expires_at   DOUBLE       NOT NULL DEFAULT 0,
  PRIMARY KEY (name),
  KEY idx_runtime_state_exp (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 持久化后台任务（多实例原子认领 + 租约 + 重试 + 指标）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS background_jobs (
  id            BIGINT       NOT NULL AUTO_INCREMENT,
  kind          VARCHAR(32)  NOT NULL,
  payload       MEDIUMTEXT   NOT NULL,
  status        VARCHAR(12)  NOT NULL DEFAULT 'pending',
  priority      INT          NOT NULL DEFAULT 0,
  attempts      INT          NOT NULL DEFAULT 0,
  max_attempts  INT          NOT NULL DEFAULT 3,
  run_after     DATETIME     NOT NULL,
  lease_owner   VARCHAR(80)  NOT NULL DEFAULT '',
  lease_until   DATETIME     NULL,
  result        MEDIUMTEXT   NULL,
  last_error    VARCHAR(500) NOT NULL DEFAULT '',
  created_at    DATETIME     NOT NULL,
  updated_at    DATETIME     NOT NULL,
  finished_at   DATETIME     NULL,
  PRIMARY KEY (id),
  KEY idx_job_kind (kind),
  KEY idx_job_status (status),
  KEY idx_job_priority (priority),
  KEY idx_job_claim (status, priority, run_after, id),
  KEY idx_job_kind_status (kind, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 文件历史版本（WebDAV 覆盖写等保留旧内容；节点删除时级联）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS node_versions (
  id          BIGINT       NOT NULL AUTO_INCREMENT,
  node_id     BIGINT       NOT NULL,
  user_id     BIGINT       NOT NULL,
  sha256      VARCHAR(64)  NOT NULL,
  size        BIGINT       NOT NULL DEFAULT 0,
  mime        VARCHAR(127) NULL,
  name        VARCHAR(255) NOT NULL DEFAULT '',
  created_at  DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_node_version_node (node_id, id),
  KEY idx_node_version_sha (sha256),
  KEY idx_node_version_user (user_id),
  CONSTRAINT fk_node_version_node FOREIGN KEY (node_id) REFERENCES nodes (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- WebDAV sync-collection 永久删除墓碑
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dav_tombstones (
  id          BIGINT        NOT NULL AUTO_INCREMENT,
  user_id     BIGINT        NOT NULL,
  path        VARCHAR(1024) NOT NULL DEFAULT '',
  is_dir      TINYINT(1)    NOT NULL DEFAULT 0,
  deleted_at  DATETIME      NOT NULL,
  PRIMARY KEY (id),
  KEY idx_dav_tombstone_user (user_id, deleted_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 协作共享文件夹成员（folder_id 属于 owner，按 read / write 授权）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS folder_collaborators (
  id          BIGINT     NOT NULL AUTO_INCREMENT,
  folder_id   BIGINT     NOT NULL,
  owner_id    BIGINT     NOT NULL,
  user_id     BIGINT     NOT NULL,
  permission  VARCHAR(8) NOT NULL DEFAULT 'read',
  created_at  DATETIME   NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_folder_collab (folder_id, user_id),
  KEY idx_fc_folder (folder_id),
  KEY idx_fc_user (user_id, folder_id),
  CONSTRAINT fk_fc_folder FOREIGN KEY (folder_id) REFERENCES nodes (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 单文件粒度协作授权
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS node_permissions (
  id          BIGINT     NOT NULL AUTO_INCREMENT,
  node_id     BIGINT     NOT NULL,
  owner_id    BIGINT     NOT NULL,
  user_id     BIGINT     NOT NULL,
  permission  VARCHAR(8) NOT NULL DEFAULT 'read',
  created_at  DATETIME   NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_node_permission (node_id, user_id),
  KEY idx_node_permission_node (node_id),
  KEY idx_node_permission_user (user_id, node_id),
  CONSTRAINT fk_np_node FOREIGN KEY (node_id) REFERENCES nodes (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ------------------------------------------------------------
-- 管理后台独立账号 / 会话 / 个人设置 / 旧版迁移
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admin_accounts (
  id                   BIGINT       NOT NULL AUTO_INCREMENT,
  username             VARCHAR(32)  NOT NULL,
  password_hash        VARCHAR(255) NOT NULL,
  display_name         VARCHAR(32)  NULL,
  bio                  VARCHAR(200) NULL,
  avatar               VARCHAR(64)  NULL,
  is_super             TINYINT(1)   NOT NULL DEFAULT 0,
  disabled             TINYINT(1)   NOT NULL DEFAULT 0,
  permission_overrides JSON         NOT NULL,
  token_version        INT          NOT NULL DEFAULT 1,
  legacy_user_id       BIGINT       NULL,
  last_login_at        DATETIME     NULL,
  created_at           DATETIME     NOT NULL,
  updated_at           DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_admin_username (username),
  UNIQUE KEY uq_admin_legacy_user (legacy_user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS admin_sessions (
  id            BIGINT       NOT NULL AUTO_INCREMENT,
  admin_id      BIGINT       NOT NULL,
  sid           VARCHAR(24)  NOT NULL,
  device        VARCHAR(120) NOT NULL DEFAULT '',
  ua            VARCHAR(255) NOT NULL DEFAULT '',
  ip            VARCHAR(45)  NOT NULL DEFAULT '',
  created_at    DATETIME     NOT NULL,
  last_seen_at  DATETIME     NOT NULL,
  revoked_at    DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_admin_session_sid (sid),
  KEY idx_admin_session_admin (admin_id),
  CONSTRAINT fk_admin_session_account FOREIGN KEY (admin_id)
    REFERENCES admin_accounts (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS admin_settings (
  admin_id            BIGINT       NOT NULL,
  theme_mode          SMALLINT     NOT NULL DEFAULT 2,
  accent_color        VARCHAR(16)  NOT NULL DEFAULT '#c084fc',
  accent_style        JSON         NOT NULL,
  wallpaper           VARCHAR(64)  NOT NULL DEFAULT 'sakura',
  background_image    VARCHAR(64)  NULL,
  wallpaper_custom    TINYINT(1)   NOT NULL DEFAULT 0,
  accent_custom       TINYINT(1)   NOT NULL DEFAULT 0,
  theme_style         VARCHAR(24)  NOT NULL DEFAULT 'classic',
  theme_style_custom  TINYINT(1)   NOT NULL DEFAULT 0,
  font_scale          SMALLINT     NOT NULL DEFAULT 100,
  font_scale_custom   TINYINT(1)   NOT NULL DEFAULT 0,
  surface_opacity     JSON         NULL,
  language            VARCHAR(16)  NULL,
  mascot              JSON         NOT NULL,
  ai_config           JSON         NULL,
  ai_memories         JSON         NOT NULL,
  updated_at          DATETIME     NOT NULL,
  PRIMARY KEY (admin_id),
  CONSTRAINT fk_admin_settings_account FOREIGN KEY (admin_id)
    REFERENCES admin_accounts (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS admin_migration_state (
  id                     SMALLINT     NOT NULL,
  status                 VARCHAR(16)  NOT NULL DEFAULT 'pending',
  target_version         VARCHAR(24)  NOT NULL DEFAULT '',
  backup_path            VARCHAR(512) NULL,
  backup_sha256          VARCHAR(64)  NULL,
  started_at             DATETIME     NULL,
  completed_at           DATETIME     NULL,
  completed_by_admin_id  BIGINT       NULL,
  last_error             VARCHAR(500) NULL,
  created_at             DATETIME     NOT NULL,
  updated_at             DATETIME     NOT NULL,
  PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS admin_migration_candidates (
  id                BIGINT       NOT NULL AUTO_INCREMENT,
  source_user_id    BIGINT       NOT NULL,
  username          VARCHAR(32)  NOT NULL,
  display_name      VARCHAR(32)  NULL,
  legacy_role       SMALLINT     NOT NULL DEFAULT 0,
  legacy_is_super   TINYINT(1)   NOT NULL DEFAULT 0,
  default_decision  VARCHAR(12)  NOT NULL DEFAULT 'admin',
  final_decision    VARCHAR(12)  NULL,
  admin_id          BIGINT       NULL,
  created_at        DATETIME     NOT NULL,
  updated_at        DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_admin_migration_source (source_user_id),
  KEY idx_admin_migration_admin (admin_id),
  CONSTRAINT fk_admin_migration_admin FOREIGN KEY (admin_id)
    REFERENCES admin_accounts (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS admin_ai_sessions (
  id          BIGINT       NOT NULL AUTO_INCREMENT,
  admin_id    BIGINT       NOT NULL,
  title       VARCHAR(200) NOT NULL DEFAULT '',
  messages    JSON         NOT NULL,
  created_at  DATETIME     NOT NULL,
  updated_at  DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_admin_ai_session (admin_id, updated_at),
  CONSTRAINT fk_admin_ai_session_account FOREIGN KEY (admin_id)
    REFERENCES admin_accounts (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS admin_notices (
  id          BIGINT       NOT NULL AUTO_INCREMENT,
  admin_id    BIGINT       NOT NULL,
  kind        VARCHAR(24)  NOT NULL DEFAULT 'system',
  title       VARCHAR(120) NOT NULL,
  body        VARCHAR(500) NOT NULL DEFAULT '',
  link        VARCHAR(160) NOT NULL DEFAULT '',
  read_at     DATETIME     NULL,
  created_at  DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_admin_notice (admin_id, id),
  CONSTRAINT fk_admin_notice_account FOREIGN KEY (admin_id)
    REFERENCES admin_accounts (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS quota_requests (
  id             BIGINT       NOT NULL AUTO_INCREMENT,
  user_id        BIGINT       NOT NULL,
  requested_bytes BIGINT      NOT NULL DEFAULT 0,
  reason         VARCHAR(500) NOT NULL,
  status         VARCHAR(16)  NOT NULL DEFAULT 'pending',
  approved_bytes BIGINT       NULL,
  reply          VARCHAR(500) NULL,
  handled_by     BIGINT       NULL,
  handled_at     DATETIME     NULL,
  created_at     DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_quota_req_user (user_id, created_at),
  KEY idx_quota_req_status (status, created_at),
  CONSTRAINT fk_quota_request_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS quota_grants (
  id          BIGINT      NOT NULL AUTO_INCREMENT,
  user_id     BIGINT      NOT NULL,
  bytes       BIGINT      NOT NULL DEFAULT 0,
  expires_at  DATETIME    NULL COMMENT 'NULL = 永久；到期后自动回收',
  status      VARCHAR(12) NOT NULL DEFAULT 'active',
  source_type VARCHAR(16) NOT NULL DEFAULT 'task',
  source_id   BIGINT      NULL,
  created_at  DATETIME    NOT NULL,
  expired_at  DATETIME    NULL,
  PRIMARY KEY (id),
  KEY idx_quota_grant_user (user_id),
  KEY idx_quota_grant_status (status, expires_at),
  CONSTRAINT fk_quota_grant_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS tasks (
  id                 BIGINT       NOT NULL AUTO_INCREMENT,
  title              VARCHAR(120) NOT NULL,
  description        TEXT         NOT NULL,
  task_type          VARCHAR(24)  NOT NULL DEFAULT 'simple',
  condition_json     JSON         NOT NULL,
  reward_bytes       BIGINT       NOT NULL DEFAULT 0,
  reward_expire_days INT          NOT NULL DEFAULT 0,
  repeat_type        VARCHAR(12)  NOT NULL DEFAULT 'once',
  starts_at          DATETIME     NULL,
  ends_at            DATETIME     NULL,
  enabled            TINYINT(1)   NOT NULL DEFAULT 1,
  sort_order         INT          NOT NULL DEFAULT 0,
  created_by         BIGINT       NULL,
  created_at         DATETIME     NOT NULL,
  updated_at         DATETIME     NOT NULL,
  PRIMARY KEY (id),
  KEY idx_task_enabled (enabled, sort_order)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS task_completions (
  id                 BIGINT       NOT NULL AUTO_INCREMENT,
  task_id            BIGINT       NOT NULL,
  user_id            BIGINT       NOT NULL,
  period_key         VARCHAR(16)  NOT NULL DEFAULT '',
  status             VARCHAR(12)  NOT NULL DEFAULT 'in_progress',
  progress           BIGINT       NOT NULL DEFAULT 0,
  proof_text         TEXT         NULL,
  reply              VARCHAR(500) NULL,
  reward_bytes       BIGINT       NULL,
  reward_expire_days INT          NULL,
  grant_id           BIGINT       NULL,
  reviewed_by        BIGINT       NULL,
  reviewed_at        DATETIME     NULL,
  created_at         DATETIME     NOT NULL,
  completed_at       DATETIME     NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_task_completion_cycle (task_id, user_id, period_key),
  KEY idx_task_comp_user (user_id, created_at),
  KEY idx_task_comp_status (status, created_at),
  CONSTRAINT fk_task_comp_task FOREIGN KEY (task_id)
    REFERENCES tasks (id) ON DELETE CASCADE,
  CONSTRAINT fk_task_comp_user FOREIGN KEY (user_id)
    REFERENCES users (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
