-- =============================================================================
-- 迁移：processed_order 增加 AI 订单追加所需字段
--
-- 原始商品快照：首次 AI 追加前的原始“商品”字段快照，用于回滚。
-- 追加记录：JSON 数组，按确认批次记录指令、规则、改前/改后商品字符串与
--           赠品行明细（含批次ID），支持审计与按批次回滚。
--
-- 执行：mysql --default-character-set=utf8mb4 -u root -p < migration_processed_order_ai_append.sql
-- 注意：本脚本只执行一次；MySQL 8.0.22 不支持 ADD COLUMN IF NOT EXISTS。
-- =============================================================================

USE `weidian`;

ALTER TABLE `processed_order`
  ADD COLUMN `原始商品快照` TEXT DEFAULT NULL
    COMMENT 'AI 追加前的原始商品字段快照（用于回滚）',
  ADD COLUMN `追加记录` JSON DEFAULT NULL
    COMMENT 'AI 追加记录（JSON 数组：指令、规则、改前改后与批次ID）';

-- 校验
SHOW COLUMNS FROM `processed_order` LIKE '原始商品快照';
SHOW COLUMNS FROM `processed_order` LIKE '追加记录';
