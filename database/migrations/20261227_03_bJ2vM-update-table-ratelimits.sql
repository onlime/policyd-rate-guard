-- update table ratelimits
-- depends: 20261227_02_hW8kQ-update-table-messages

SET SESSION lock_wait_timeout = 10;

ALTER TABLE `ratelimits`
    ADD `networks_alerted_at` timestamp NULL DEFAULT NULL COMMENT 'last alert on many client networks (at most one in 24 hours)' AFTER `rcpt_total`;
