-- Automatic calibration: a video of a paradigm whose calibration needs
-- nothing drawn by hand is calibrated without a researcher. The scheduler
-- queues a proposal on the stored video for every animal that has a verified
-- video and nothing calibrated; the worker measures the apparatus on frames of
-- that video and the API stores the answer as the animal's calibration on
-- that video, marked AUTOMATIC. Its CHECK points are the apparatus as measured
-- on the image, so a poor fit is REJECTED like a manual one.
ALTER TABLE misko.calibrations
    ADD COLUMN method text NOT NULL DEFAULT 'MANUAL' CHECK (method IN ('MANUAL', 'AUTOMATIC'));

-- A proposal reads either the reference frame the panel uploaded or the
-- stored video of one animal of a test. The second kind is kept: it is the
-- record that the video was tried, so it is queued once. calibration_id is
-- the calibration stored from its answer, VALID or REJECTED.
ALTER TABLE misko.calibration_proposals
    ALTER COLUMN frame DROP NOT NULL,
    ALTER COLUMN frame_type DROP NOT NULL,
    ADD COLUMN video_asset_id uuid REFERENCES misko.video_assets (id),
    ADD COLUMN test_subject_id uuid REFERENCES misko.test_subjects (id),
    ADD COLUMN recording_id uuid REFERENCES misko.test_recordings (id),
    ADD COLUMN calibration_id uuid REFERENCES misko.calibrations (id),
    ADD CONSTRAINT calibration_proposals_source_check CHECK (
        (frame IS NOT NULL AND frame_type IS NOT NULL AND video_asset_id IS NULL AND test_subject_id IS NULL
            AND recording_id IS NULL AND calibration_id IS NULL)
        OR (frame IS NULL AND frame_type IS NULL AND video_asset_id IS NOT NULL AND test_subject_id IS NOT NULL
            AND recording_id IS NOT NULL AND (calibration_id IS NULL OR status = 'SUCCEEDED')));

CREATE UNIQUE INDEX calibration_proposals_video_key ON misko.calibration_proposals (test_subject_id, recording_id)
    WHERE test_subject_id IS NOT NULL;
