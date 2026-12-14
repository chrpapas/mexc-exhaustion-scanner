-- Isolate guardian connections from rolling portfolio runtime exhaustion.
-- Idempotent role configuration only: no tables, orders, strategy state or
-- incident history are changed. Limits permit one connection per worker during
-- an old/new Render handoff. Pools are separately capped in application code.
ALTER ROLE t100_live_executor_runtime CONNECTION LIMIT 4;
ALTER ROLE t100_v40_guardian_reader CONNECTION LIMIT 2;
ALTER ROLE t100_v40_guardian_incident_writer CONNECTION LIMIT 2;
