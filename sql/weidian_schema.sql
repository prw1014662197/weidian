-- =============================================================================
-- 微店智能助手 · 第一阶段：MySQL 建表脚本（修正版）
-- 数据库：weidian    字符集：utf8mb4    引擎：InnoDB
-- 适用：MySQL 5.7.8+ / 8.0（JSON 列需 5.7+）
-- 执行方式：mysql --default-character-set=utf8mb4 -u root -p < weidian_schema.sql
-- =============================================================================

SET NAMES utf8mb4;
SET FOREIGN_KEY_CHECKS = 0;

CREATE DATABASE IF NOT EXISTS `weidian`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE `weidian`;

DROP TABLE IF EXISTS `merchant_info`;
DROP TABLE IF EXISTS `raw_order`;
DROP TABLE IF EXISTS `shop_product`;
DROP TABLE IF EXISTS `export_record`;
DROP TABLE IF EXISTS `processed_order`;
DROP TABLE IF EXISTS `undelivered_order`;
DROP TABLE IF EXISTS `misjudge_sample`;
DROP TABLE IF EXISTS `operation_log`;
DROP TABLE IF EXISTS `process_task`;

-- =============================================================================
-- ① 商户信息表 merchant_info
-- =============================================================================
CREATE TABLE `merchant_info` (
  `商户ID`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT       COMMENT '商户ID（主键）',
  `商户名称`          VARCHAR(100)    NOT NULL                      COMMENT '商户名称，导出记录中的“操作人”取此值',
  `微店店铺ID/授权信息` VARCHAR(500)  DEFAULT NULL                  COMMENT '微店店铺ID及授权信息（店铺ID、appkey、access_token 等，敏感字段建议应用层加密）',
  `创建时间`          DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  PRIMARY KEY (`商户ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='① 商户信息表';

INSERT INTO `merchant_info` (`商户名称`, `微店店铺ID/授权信息`, `创建时间`)
VALUES ('默认商户', NULL, NOW());

-- =============================================================================
-- ② 原始订单数据表 raw_order
--    每次导入生成新批次，全量写入，不覆盖、不追加历史批次
-- =============================================================================
CREATE TABLE `raw_order` (
  `原始订单ID`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT    COMMENT '原始订单ID（主键）',
  `导入批次ID`            BIGINT UNSIGNED NOT NULL                   COMMENT '导入批次ID（= 处理任务表任务ID）',
  `导入时间`              DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '本批次导入时间',
  `订单编号`              VARCHAR(64)     NOT NULL                   COMMENT '平台订单编号（同一订单号可多行）',
  `商品ID`                VARCHAR(64)     DEFAULT NULL               COMMENT '商品ID（等同本店商品ID）',
  `SKU ID`                VARCHAR(64)     DEFAULT NULL               COMMENT 'SKU ID（等同本店商品SKU ID）',
  `订单状态`              VARCHAR(32)     DEFAULT NULL               COMMENT '平台订单状态原文（如 待发货/已发货/已关闭）',
  `退款状态`              VARCHAR(32)     DEFAULT NULL               COMMENT '退款状态原文（如 无退款/退款中/已退款）',
  `支付时间`              DATETIME        DEFAULT NULL               COMMENT '买家支付时间',
  `商品名称`              VARCHAR(255)    DEFAULT NULL               COMMENT '商品名称',
  `商品型号`              VARCHAR(255)    DEFAULT NULL               COMMENT '商品型号（SKU 规格名）',
  `商品件数`              INT UNSIGNED    NOT NULL DEFAULT 1         COMMENT '商品件数',
  `买家留言`              TEXT            DEFAULT NULL               COMMENT '买家留言/买家备注原文',
  `卖家备注`              TEXT            DEFAULT NULL               COMMENT '卖家备注原文',
  `物流方式`              VARCHAR(64)     DEFAULT NULL               COMMENT '物流方式（如 中通/顺丰/自提）',
  `收货人/提货人姓名`     VARCHAR(64)     DEFAULT NULL               COMMENT '收货人/提货人姓名',
  `收货人/提货人手机号`   VARCHAR(32)     DEFAULT NULL               COMMENT '收货人/提货人手机号',
  `收货/提货详细地址`     VARCHAR(500)    DEFAULT NULL               COMMENT '收货/提货详细地址',
  `下单模板信息`          VARCHAR(500)    DEFAULT NULL               COMMENT '下单模板信息',
  PRIMARY KEY (`原始订单ID`),
  KEY `idx_raw_order_no` (`订单编号`),
  KEY `idx_raw_batch`    (`导入批次ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='② 原始订单数据表（按批次全量快照）';

-- =============================================================================
-- ③ 店铺商品数据表 shop_product
-- =============================================================================
CREATE TABLE `shop_product` (
  `自增ID`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT      COMMENT '自增ID（主键）',
  `商品ID`          VARCHAR(64)     NOT NULL                     COMMENT '商品ID（等同原始订单表商品ID）',
  `商品标题`        VARCHAR(500)    DEFAULT NULL                 COMMENT '商品标题',
  `商品型号`        VARCHAR(255)    DEFAULT NULL                 COMMENT '商品型号',
  `型号ID`          VARCHAR(64)     NOT NULL                     COMMENT '型号ID（等同原始订单表SKU ID）',
  `商品类型`        VARCHAR(64)     DEFAULT NULL                 COMMENT '商品类型（现货/预售等）',
  `预计完工月份`    VARCHAR(20)     DEFAULT NULL                 COMMENT '预计完工月份，约定格式 YYYY-MM（如 2026-03），用于话术自动填充',
  `发货时间`        DATETIME        DEFAULT NULL                 COMMENT '发货时间',
  `卖家备注`        TEXT            DEFAULT NULL                 COMMENT '卖家备注',
  `can_ship`        TINYINT(1)      NOT NULL DEFAULT 1           COMMENT '是否可发货（0=不可发货，预售判定直接拦截）',
  `arrival_time`    VARCHAR(20)     DEFAULT NULL                 COMMENT '预计到货时间（YYYY-MM），替代/辅助预计完工月份',
  PRIMARY KEY (`自增ID`),
  UNIQUE KEY `uk_product_model` (`商品ID`, `型号ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='③ 店铺商品数据表';

-- =============================================================================
-- ④ 导出记录表 export_record
--    [修正] 说明写入时机：进入“生成中”时先插入本表（快照数暂填0）拿到导出记录ID，
--           再写 ⑤⑥；进入“完成”时回填快照数与处理后/未发货数据表ID。
-- =============================================================================
CREATE TABLE `export_record` (
  `导出记录ID`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT  COMMENT '导出记录ID（主键）',
  `导入批次ID`            BIGINT UNSIGNED NOT NULL                 COMMENT '导入批次ID（= 处理任务表任务ID）',
  `导出时间`              DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '导出时间',
  `处理后订单数据表ID`    BIGINT UNSIGNED DEFAULT NULL             COMMENT '本次导出对应的处理后订单数据表ID（逻辑引用，完成时回填）',
  `未发货数据表ID`        BIGINT UNSIGNED DEFAULT NULL             COMMENT '本次导出对应的未发货数据表ID（逻辑引用，完成时回填）',
  `导出单数快照`          INT UNSIGNED    NOT NULL DEFAULT 0       COMMENT '导出单数快照（按订单编号去重，完成时回填）',
  `未发货单数快照`        INT UNSIGNED    NOT NULL DEFAULT 0       COMMENT '未发货单数快照（完成时回填）',
  `操作人`                VARCHAR(100)    DEFAULT NULL             COMMENT '操作人（商户名称）',
  PRIMARY KEY (`导出记录ID`),
  KEY `idx_export_batch` (`导入批次ID`),
  KEY `idx_export_time`  (`导出时间`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='④ 导出记录表';

-- =============================================================================
-- ⑤ 处理后订单数据表 processed_order
--    [修正] 导出记录ID 允许先 NULL：生成中先写本表，完成时回填导出记录ID；
--           商品字段 VARCHAR(4000) 防超长。
-- =============================================================================
CREATE TABLE `processed_order` (
  `处理后订单数据表ID`   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT   COMMENT '处理后订单数据表ID（主键，全新自增）',
  `导出记录ID`           BIGINT UNSIGNED DEFAULT NULL              COMMENT '导出记录ID（生成中可先为 NULL，完成时回填）',
  `订单编号`             VARCHAR(64)     NOT NULL                  COMMENT '订单编号（同一导出记录内同订单号只一行）',
  `商品`                 VARCHAR(4000)   NOT NULL DEFAULT ''       COMMENT '商品字段（格式：商品名称*件数，多型号用逗号分隔）',
  `收货人/提货人姓名`    VARCHAR(64)     DEFAULT NULL              COMMENT '收货人/提货人姓名',
  `收货人/提货人手机号`  VARCHAR(32)     DEFAULT NULL              COMMENT '收货人/提货人手机号',
  `收货/提货详细地址`    VARCHAR(500)    DEFAULT NULL              COMMENT '收货/提货详细地址',
  `卖家备注`             TEXT            DEFAULT NULL              COMMENT '卖家备注',
  `商品行明细`           JSON            DEFAULT NULL              COMMENT '商品行明细（合并前的商品名称/型号/件数，供复核与重新拆分回溯）',
  `原始商品快照`         TEXT            DEFAULT NULL              COMMENT 'AI 追加前的原始商品字段快照（用于回滚）',
  `追加记录`             JSON            DEFAULT NULL              COMMENT 'AI 追加记录（JSON 数组：指令、规则、改前改后与批次ID）',
  PRIMARY KEY (`处理后订单数据表ID`),
  UNIQUE KEY `uk_export_order_no` (`导出记录ID`, `订单编号`),
  KEY `idx_processed_export` (`导出记录ID`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='⑤ 处理后订单数据表';

-- =============================================================================
-- ⑥ 未发货数据表 undelivered_order
--    [修正1] 导出记录ID 允许先 NULL：校验中/拆单时先写入，完成时回填。
--    [修正2] 加 更新时间，便于排查纳入时间。
--    [修正3] 明确“存疑”行归属：写入未发货表（订单状态=未处理），
--            同时复制一份进处理后表并打标；复核可将其置为已纳入或已作废。
-- =============================================================================
CREATE TABLE `undelivered_order` (
  `未发货数据表ID`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT    COMMENT '未发货数据表ID（主键）',
  `导出记录ID`            BIGINT UNSIGNED DEFAULT NULL               COMMENT '导出记录ID（处理中可先为 NULL，完成时回填）',
  `原始订单ID`            BIGINT UNSIGNED NOT NULL                   COMMENT '原始订单ID（溯源到导入批次）',
  `导入批次ID`            BIGINT UNSIGNED NOT NULL                   COMMENT '导入批次ID（= 处理任务表任务ID）',
  -- 以下为继承自原始订单数据表的全部字段
  `订单编号`              VARCHAR(64)     NOT NULL                   COMMENT '平台订单编号（同一订单号可多行）',
  `商品ID`                VARCHAR(64)     DEFAULT NULL               COMMENT '商品ID（等同本店商品ID）',
  `SKU ID`                VARCHAR(64)     DEFAULT NULL               COMMENT 'SKU ID（等同本店商品SKU ID）',
  `订单状态`              VARCHAR(32)     DEFAULT NULL               COMMENT '平台订单状态原文',
  `退款状态`              VARCHAR(32)     DEFAULT NULL               COMMENT '退款状态原文',
  `支付时间`              DATETIME        DEFAULT NULL               COMMENT '买家支付时间',
  `商品名称`              VARCHAR(255)    DEFAULT NULL               COMMENT '商品名称',
  `商品型号`              VARCHAR(255)    DEFAULT NULL               COMMENT '商品型号（SKU 规格名）',
  `商品件数`              INT UNSIGNED    NOT NULL DEFAULT 1         COMMENT '商品件数',
  `买家留言`              TEXT            DEFAULT NULL               COMMENT '买家留言/买家备注原文',
  `卖家备注`              TEXT            DEFAULT NULL               COMMENT '卖家备注原文',
  `物流方式`              VARCHAR(64)     DEFAULT NULL               COMMENT '物流方式（如 中通/顺丰/自提）',
  `收货人/提货人姓名`     VARCHAR(64)     DEFAULT NULL               COMMENT '收货人/提货人姓名',
  `收货人/提货人手机号`   VARCHAR(32)     DEFAULT NULL               COMMENT '收货人/提货人手机号',
  `收货/提货详细地址`     VARCHAR(500)    DEFAULT NULL               COMMENT '收货/提货详细地址',
  `下单模板信息`          VARCHAR(500)    DEFAULT NULL               COMMENT '下单模板信息',
  -- 以下为未发货数据表额外字段
  `未发类型`              ENUM('地址','留言','拆单','存疑') NOT NULL DEFAULT '存疑' COMMENT '未发类型：地址/留言/拆单/存疑',
  `未发原因`              TEXT            DEFAULT NULL               COMMENT '未发原因（具体到字段的错误说明）',
  `回复话术`              TEXT            DEFAULT NULL               COMMENT '发买家的预期管理话术（支持编辑回写）',
  `置信度`                DECIMAL(4,3)    DEFAULT NULL               COMMENT '模型判定置信度（0.000-1.000，<0.7 为存疑）',
  `判定依据`              JSON            DEFAULT NULL               COMMENT '判定依据（命中留言原文片段、模型判定理由、置信度等）',
  `未发订单状态`          ENUM('未处理','已纳入','已作废') NOT NULL DEFAULT '未处理'
                                                                     COMMENT '订单状态：未处理/已纳入/已作废（软删，不物理删）',
  `更新时间`              DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间（纳入/作废时自动更新）',
  PRIMARY KEY (`未发货数据表ID`),
  KEY `idx_undelivered_export`   (`导出记录ID`),
  KEY `idx_undelivered_batch`    (`导入批次ID`),
  KEY `idx_undelivered_raw`      (`原始订单ID`),
  KEY `idx_undelivered_order_no` (`订单编号`),
  KEY `idx_undelivered_status`   (`未发订单状态`, `未发类型`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='⑥ 未发货数据表';

-- =============================================================================
-- ⑦ 误判样本表 misjudge_sample
-- =============================================================================
CREATE TABLE `misjudge_sample` (
  `样本ID`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT       COMMENT '样本ID（主键）',
  `未发货数据表ID`    BIGINT UNSIGNED NOT NULL                      COMMENT '未发货数据表ID（误判来源行）',
  `留言原文`          TEXT            DEFAULT NULL                  COMMENT '留言原文（few-shot 示例素材）',
  `商品`              VARCHAR(4000)   DEFAULT NULL                  COMMENT '商品（名称*件数，多行逗号分隔）',
  `模型判定`          VARCHAR(500)    DEFAULT NULL                  COMMENT '模型原判定结果（如 拦截/存疑及类型）',
  `置信度`            DECIMAL(4,3)    DEFAULT NULL                  COMMENT '模型原始置信度（0.000-1.000）',
  `人工修正结果`      VARCHAR(500)    DEFAULT NULL                  COMMENT '人工修正结果（如 纳入处理/保持拦截）',
  `创建时间`          DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  PRIMARY KEY (`样本ID`),
  KEY `idx_misjudge_undelivered` (`未发货数据表ID`),
  KEY `idx_misjudge_time`        (`创建时间`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='⑦ 误判样本表';

-- =============================================================================
-- ⑧ 操作日志表 operation_log
--    [修正] 去掉任务/批次外键：日志需长期保留，不随任务删除而置空或受限。
-- =============================================================================
CREATE TABLE `operation_log` (
  `日志ID`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT            COMMENT '日志ID（主键）',
  `任务ID`        BIGINT UNSIGNED DEFAULT NULL                       COMMENT '任务ID（= 导入批次ID，非任务级日志可空，逻辑关联不建外键）',
  `导入批次ID`    BIGINT UNSIGNED DEFAULT NULL                       COMMENT '导入批次ID（= 处理任务表任务ID，逻辑关联不建外键）',
  `环节`          VARCHAR(64)     DEFAULT NULL                       COMMENT '环节（导入/校验/拆单确认/生成/导出/监控等）',
  `级别`          ENUM('DEBUG','INFO','WARN','ERROR') NOT NULL DEFAULT 'INFO'
                                                                     COMMENT '日志级别（含监控异常与失败重试）',
  `内容`          TEXT            DEFAULT NULL                       COMMENT '日志内容/异常原因推测与处理建议',
  `时间`          DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '时间',
  PRIMARY KEY (`日志ID`),
  KEY `idx_log_task`    (`任务ID`),
  KEY `idx_log_batch`   (`导入批次ID`),
  KEY `idx_log_time`    (`时间`),
  KEY `idx_log_level`   (`级别`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='⑧ 操作日志表';

-- =============================================================================
-- ⑨ 处理任务表 process_task
--    任务ID 同时作为导入批次ID；状态机持久化 + 队列消费幂等判断
-- =============================================================================
CREATE TABLE `process_task` (
  `任务ID`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT            COMMENT '任务ID（主键，同时作为导入批次ID）',
  `导入批次ID`    BIGINT UNSIGNED NOT NULL                           COMMENT '导入批次ID（= 任务ID，冗余存储便于前端选择批次）',
  `当前状态`      ENUM('导入中','校验中','待拆单确认','生成中','完成','失败') NOT NULL DEFAULT '导入中'
                                                                     COMMENT '当前状态（状态机：导入中→校验中→待拆单确认→生成中→完成，异常为失败）',
  `失败原因`      TEXT            DEFAULT NULL                       COMMENT '失败原因（网络/模型异常等）',
  `重试次数`      INT UNSIGNED    NOT NULL DEFAULT 0                 COMMENT '重试次数',
  `创建时间`      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `更新时间`      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (`任务ID`),
  UNIQUE KEY `uk_task_batch` (`导入批次ID`),
  KEY `idx_task_status_time` (`当前状态`, `创建时间`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='⑨ 处理任务表';

-- =============================================================================
-- 外键约束（全部表建成后统一添加，避免建表顺序/循环依赖问题）
-- =============================================================================
ALTER TABLE `raw_order`
  ADD CONSTRAINT `fk_raw_batch`
  FOREIGN KEY (`导入批次ID`) REFERENCES `process_task` (`任务ID`)
  ON DELETE RESTRICT ON UPDATE RESTRICT;

ALTER TABLE `export_record`
  ADD CONSTRAINT `fk_export_batch`
  FOREIGN KEY (`导入批次ID`) REFERENCES `process_task` (`任务ID`)
  ON DELETE RESTRICT ON UPDATE RESTRICT;

ALTER TABLE `processed_order`
  ADD CONSTRAINT `fk_processed_export`
  FOREIGN KEY (`导出记录ID`) REFERENCES `export_record` (`导出记录ID`)
  ON DELETE CASCADE ON UPDATE RESTRICT;

ALTER TABLE `undelivered_order`
  ADD CONSTRAINT `fk_undelivered_export`
  FOREIGN KEY (`导出记录ID`) REFERENCES `export_record` (`导出记录ID`)
  ON DELETE CASCADE ON UPDATE RESTRICT;

ALTER TABLE `undelivered_order`
  ADD CONSTRAINT `fk_undelivered_raw`
  FOREIGN KEY (`原始订单ID`) REFERENCES `raw_order` (`原始订单ID`)
  ON DELETE RESTRICT ON UPDATE RESTRICT;

ALTER TABLE `undelivered_order`
  ADD CONSTRAINT `fk_undelivered_batch`
  FOREIGN KEY (`导入批次ID`) REFERENCES `process_task` (`任务ID`)
  ON DELETE RESTRICT ON UPDATE RESTRICT;

ALTER TABLE `misjudge_sample`
  ADD CONSTRAINT `fk_misjudge_undelivered`
  FOREIGN KEY (`未发货数据表ID`) REFERENCES `undelivered_order` (`未发货数据表ID`)
  ON DELETE CASCADE ON UPDATE RESTRICT;

-- [修正] operation_log 不建外键，逻辑关联由应用层保证

SET FOREIGN_KEY_CHECKS = 1;

SHOW TABLES;