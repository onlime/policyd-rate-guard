-- replace the index of 1.1.0 by one with all columns that the query of the last 24 hours reads
-- depends: 20261227_03_bJ2vM-update-table-ratelimits

SET SESSION lock_wait_timeout = 10;

-- Without 1.1.0 in between, 20261227_01 has built the same index already, and the database doesn't build it again.
-- The foreign key can use it too, so it doesn't need its own any more: one index less to write per message.
ALTER TABLE `messages`
    DROP INDEX `messages_ratelimit_id_foreign`,
    DROP INDEX `messages_ratelimit_id_created_at_index`,
    ADD INDEX `messages_ratelimit_id_created_at_index` (`ratelimit_id`, `created_at`, `client_address`, `blocked`);
