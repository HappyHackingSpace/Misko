-- A video takes the calibration of another video of its arena when a worker
-- recognises the same camera view in both. A video that matched nothing is
-- tried again once a researcher calibrates another video of the arena, so a
-- proposal on a video records when it was claimed: a calibration made after
-- that was not among the videos it was compared with.
ALTER TABLE misko.calibration_proposals
    ADD COLUMN claimed_at timestamptz;
