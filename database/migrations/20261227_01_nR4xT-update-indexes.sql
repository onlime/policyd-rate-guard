-- index the messages of a sender by time
-- depends: 20230906_01_Cle31-update-indexes

-- Give up instead of waiting for a long transaction or a backup: the daemon's statements would queue up behind it
SET SESSION lock_wait_timeout = 10;

-- All columns that the query of the last 24 hours reads. In 1.1.0, only the first two: 20261227_04 replaces that index
ALTER TABLE `messages` ADD INDEX `messages_ratelimit_id_created_at_index` (`ratelimit_id`, `created_at`, `client_address`, `blocked`);
