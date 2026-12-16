-- =============================================================================
-- 迁移：processed_order 唯一索引从「订单编号」改为「导出记录ID + 订单编号」
--
-- 背景：不同导出记录（批次）必须互相隔离，同一订单号可以分别存在于不同
--       导出记录中；同一导出记录内仍需保证订单编号唯一。
--
-- 执行：mysql --default-character-set=utf8mb4 -u root -p < migration_processed_order_unique.sql
-- 建议在业务低峰执行（ALTER TABLE 会短暂锁表）。
-- =============================================================================

USE `weidian`;

-- -----------------------------------------------------------------------------
-- 1) 先查看现有唯一索引（确认旧约束名）
-- -----------------------------------------------------------------------------
SELECT
    index_name,
    GROUP_CONCAT(column_name ORDER BY seq_in_index) AS columns
FROM information_schema.statistics
WHERE table_schema = DATABASE()
  AND table_name = 'processed_order'
  AND non_unique = 0
GROUP BY index_name;

-- -----------------------------------------------------------------------------
-- 2) 动态删除“单列 订单编号”的唯一索引（旧名字不确定也能处理）
--    只匹配只包含“订单编号”一列的唯一索引，不会误删联合索引。
-- -----------------------------------------------------------------------------
SET @old_index := (
    SELECT index_name
    FROM information_schema.statistics
    WHERE table_schema = DATABASE()
      AND table_name = 'processed_order'
      AND non_unique = 0
      AND column_name = '订单编号'
    GROUP BY index_name
    HAVING COUNT(*) = 1
    LIMIT 1
);

SET @sql := IF(
    @old_index IS NULL,
    'SELECT ''未找到单列订单编号唯一索引，跳过'' AS msg',
    CONCAT('ALTER TABLE `processed_order` DROP INDEX `', @old_index, '`')
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- -----------------------------------------------------------------------------
-- 3) 新增联合唯一索引（已存在则跳过，脚本可重复执行）
-- -----------------------------------------------------------------------------
SET @has_new := (
    SELECT COUNT(*)
    FROM information_schema.statistics
    WHERE table_schema = DATABASE()
      AND table_name = 'processed_order'
      AND index_name = 'uk_export_order_no'
);

SET @sql := IF(
    @has_new > 0,
    'SELECT ''uk_export_order_no 已存在，跳过'' AS msg',
    'ALTER TABLE `processed_order` ADD UNIQUE KEY `uk_export_order_no` (`导出记录ID`, `订单编号`)'
);
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- -----------------------------------------------------------------------------
-- 4) 校验结果
-- -----------------------------------------------------------------------------
SHOW INDEX FROM `processed_order`
WHERE Key_name IN ('uk_export_order_no', 'uk_processed_order_no');

-- 可选：联合唯一索引的最左列已经是 导出记录ID，
-- 普通索引 idx_processed_export 在查询上冗余；如确认不需要可手动删除：
-- ALTER TABLE `processed_order` DROP INDEX `idx_processed_export`;
