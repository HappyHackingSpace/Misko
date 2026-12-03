-- A video takes the calibration of another video of its arena when a worker
-- recognises the same camera view in both. A video that matched nothing is
-- tried again once a researcher calibrates another video of the arena, so a
-- proposal on a video records when it was claimed: a calibration made after
-- that was not among the videos it was compared with.
--
-- A proposal queued again keeps counting its attempts, so an answer to an
-- earlier run never fits the current one; prior_attempts is where this run
-- started, and the attempt limit counts from there.
ALTER TABLE misko.calibration_proposals
    ADD COLUMN claimed_at timestamptz,
    ADD COLUMN prior_attempts integer NOT NULL DEFAULT 0 CHECK (prior_attempts >= 0);
