-- =============================================================================
-- 迁移：shop_product 增加可发货开关与预计到货时间
--
-- can_ship:     是否可发货（0=不可发货，预售判定直接拦截）
-- arrival_time: 预计到货时间（YYYY-MM），替代/辅助预计完工月份
--
-- 执行：mysql --default-character-set=utf8mb4 -u root -p < migration_shop_product_config.sql
-- 注意：本脚本只执行一次；MySQL 8.0.22 不支持 ADD COLUMN IF NOT EXISTS。
-- =============================================================================

USE `weidian`;

ALTER TABLE `shop_product`
  ADD COLUMN `can_ship` TINYINT(1) NOT NULL DEFAULT 1
    COMMENT '是否可发货（0=不可发货，预售判定直接拦截）',
  ADD COLUMN `arrival_time` VARCHAR(20) DEFAULT NULL
    COMMENT '预计到货时间（YYYY-MM），替代/辅助预计完工月份';

-- 校验
SHOW COLUMNS FROM `shop_product` LIKE 'can_ship';
SHOW COLUMNS FROM `shop_product` LIKE 'arrival_time';
