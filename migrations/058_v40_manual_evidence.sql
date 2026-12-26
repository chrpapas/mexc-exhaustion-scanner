-- V40 manual intervention: append-only exchange fill evidence staging.
--
-- Tables and grants only; no exchange order.
BEGIN;
SET LOCAL lock_timeout='5s';
COMMIT;
