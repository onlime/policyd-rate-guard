-- update table messages
-- depends: 20261227_01_nR4xT-update-indexes

SET SESSION lock_wait_timeout = 10;

-- cc_addr, bcc_addr and subject were always empty: Postfix doesn't send this data to a policy service, see the README
ALTER TABLE `messages`
    ADD `helo` varchar(255) NULL DEFAULT NULL COMMENT 'HELO/EHLO name sent by the client' AFTER `client_name`,
    ADD `sasl_method` varchar(32) NULL DEFAULT NULL COMMENT 'SASL authentication method' AFTER `helo`,
    DROP `cc_addr`,
    DROP `bcc_addr`,
    DROP `subject`;
