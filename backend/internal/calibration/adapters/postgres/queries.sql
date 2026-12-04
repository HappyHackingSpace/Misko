-- name: GetTestExists :one
SELECT EXISTS (SELECT 1 FROM misko.tests WHERE id = @id);

-- name: GetTestSubjectRef :one
SELECT s.id, s.test_id, s.environment_revision_id, s.paradigm_key, s.paradigm_version, e.parameters
FROM misko.test_subjects s
JOIN misko.environment_revisions e ON e.id = s.environment_revision_id
WHERE s.test_id = @test_id AND s.id = @id;

-- The row lock serializes the overrides of one test subject; test subjects are
-- never updated. NO KEY UPDATE leaves trials and runs that reference it unblocked.
-- name: LockTestSubjectRef :one
SELECT s.id, s.test_id, s.environment_revision_id, s.paradigm_key, s.paradigm_version, e.parameters
FROM misko.test_subjects s
JOIN misko.environment_revisions e ON e.id = s.environment_revision_id
WHERE s.test_id = @test_id AND s.id = @id
FOR NO KEY UPDATE OF s;

-- LockTestSubjectRef for an automatic calibration, which knows only the animal.
-- It must not land beside a video replacement or a new arena default, so it
-- also takes the lock of the upload (the test) and of the arena's
-- calibrations (the revision).
-- name: LockTestSubjectRefByID :one
SELECT s.id, s.test_id, s.environment_revision_id, s.paradigm_key, s.paradigm_version, e.parameters
FROM misko.test_subjects s
JOIN misko.environment_revisions e ON e.id = s.environment_revision_id
JOIN misko.tests t ON t.id = s.test_id
WHERE s.id = @id
FOR NO KEY UPDATE OF s, e, t;

-- name: GetCurrentVideo :one
SELECT r.id, a.status
FROM misko.current_recordings r
JOIN misko.video_assets a ON a.id = r.video_asset_id
WHERE r.test_id = @test_id;

-- name: GetRevisionRef :one
SELECT id, environment_id, paradigm_key, paradigm_version, parameters
FROM misko.environment_revisions
WHERE environment_id = @environment_id AND number = @number;

-- The row lock serializes calibrations of one revision. NO KEY UPDATE does not
-- block test subjects that only reference the revision.
-- name: LockRevisionRef :one
SELECT id, environment_id, paradigm_key, paradigm_version, parameters
FROM misko.environment_revisions
WHERE environment_id = @environment_id AND number = @number
FOR NO KEY UPDATE;

-- name: ListOverrides :many
SELECT * FROM misko.calibrations WHERE test_subject_id = @test_subject_id ORDER BY created_at, id;

-- The calibrated videos of an animal's arena: per animal and video the latest
-- calibration decides, and it counts when a researcher made it and it is
-- VALID. One per video (animals of one video share its view), newest first,
-- without the animal's own video.
-- name: ListReferences :many
SELECT picked.id, picked.video_asset_id
FROM (
    SELECT DISTINCT ON (latest.recording_id) latest.id, r.video_asset_id, latest.created_at
    FROM (
        SELECT DISTINCT ON (c.test_subject_id, c.recording_id) c.id, c.recording_id, c.status, c.method, c.created_at
        FROM misko.calibrations c
        JOIN misko.test_subjects s ON s.environment_revision_id = c.environment_revision_id
        WHERE s.id = @test_subject_id AND c.test_subject_id IS NOT NULL AND c.recording_id <> @recording_id
        ORDER BY c.test_subject_id, c.recording_id, c.created_at DESC, c.id DESC
    ) latest
    JOIN misko.test_recordings r ON r.id = latest.recording_id
    JOIN misko.video_assets a ON a.id = r.video_asset_id
    WHERE latest.status = 'VALID' AND latest.method = 'MANUAL' AND a.status = 'VERIFIED'
    ORDER BY latest.recording_id, latest.created_at DESC
) picked
ORDER BY picked.created_at DESC, picked.id DESC
LIMIT @max_rows;

-- name: ListEnvironmentCalibrations :many
SELECT * FROM misko.calibrations
WHERE environment_revision_id = @environment_revision_id AND test_subject_id IS NULL AND trial_id IS NULL
ORDER BY created_at, id;

-- name: ListTrialCalibrations :many
SELECT * FROM misko.calibrations WHERE trial_id = @trial_id ORDER BY created_at, id;

-- A paradigm trial that is not deleted, with its arena's measurements and its
-- current video.
-- name: GetTrialRef :one
SELECT t.id, t.environment_revision_id, t.paradigm_key, t.paradigm_version, e.parameters,
       coalesce(t.video_asset_id::text, '')::text AS video_asset_id, coalesce(a.status, '')::text AS video_status
FROM misko.paradigm_trials t
JOIN misko.environment_revisions e ON e.id = t.environment_revision_id
LEFT JOIN misko.video_assets a ON a.id = t.video_asset_id
WHERE t.id = @id AND t.deleted_at IS NULL;

-- The row lock serializes the calibrations of one trial and a concurrent
-- video replacement. NO KEY UPDATE leaves rows referencing the trial unblocked.
-- name: LockTrialRef :one
SELECT t.id, t.environment_revision_id, t.paradigm_key, t.paradigm_version, e.parameters,
       coalesce(t.video_asset_id::text, '')::text AS video_asset_id, coalesce(a.status, '')::text AS video_status
FROM misko.paradigm_trials t
JOIN misko.environment_revisions e ON e.id = t.environment_revision_id
LEFT JOIN misko.video_assets a ON a.id = t.video_asset_id
WHERE t.id = @id AND t.deleted_at IS NULL
FOR NO KEY UPDATE OF t;

-- name: GetTrialEffective :one
SELECT coalesce(source, '')::text AS source, coalesce(calibration_id::text, '')::text AS calibration_id
FROM misko.trial_effective_calibrations
WHERE trial_id = @trial_id;

-- name: GetCalibration :one
SELECT * FROM misko.calibrations WHERE id = @id;

-- The effective calibration of every animal of a test, with what deciding its
-- status needs: the arena's measurements and the current video.
-- name: ListEffective :many
SELECT s.id AS test_subject_id, s.environment_revision_id, s.paradigm_key, s.paradigm_version, e.parameters,
       r.id AS recording_id, a.status AS video_status,
       coalesce(ec.source, '')::text AS source, coalesce(ec.calibration_id::text, '')::text AS calibration_id
FROM misko.test_subjects s
JOIN misko.environment_revisions e ON e.id = s.environment_revision_id
LEFT JOIN misko.current_recordings r ON r.test_id = s.test_id
LEFT JOIN misko.video_assets a ON a.id = r.video_asset_id
LEFT JOIN misko.effective_calibrations ec ON ec.test_subject_id = s.id
WHERE s.test_id = @test_id
ORDER BY s.created_at, s.id;

-- name: CreateCalibration :one
INSERT INTO misko.calibrations (environment_revision_id, test_subject_id, recording_id, trial_id, video_asset_id, supersedes_id, camera_id, frame_width, frame_height,
    crop_x, crop_y, crop_width, crop_height, reference_frame_us, measurement_plane, fit_points, check_points, transform,
    fit_rms_error_cm, check_rms_error_cm, check_max_error_cm, tolerance_cm, algorithm_version, status, rejection_reason, method, created_by)
VALUES (@environment_revision_id, sqlc.narg(test_subject_id), sqlc.narg(recording_id), sqlc.narg(trial_id), sqlc.narg(video_asset_id), sqlc.narg(supersedes_id), @camera_id, @frame_width, @frame_height,
    @crop_x, @crop_y, @crop_width, @crop_height, sqlc.narg(reference_frame_us), @measurement_plane, @fit_points, @check_points, @transform,
    @fit_rms_error_cm, @check_rms_error_cm, @check_max_error_cm, @tolerance_cm, @algorithm_version, @status, sqlc.narg(rejection_reason), @method, @created_by)
RETURNING *;

-- name: CreateCalibrationZone :exec
INSERT INTO misko.calibration_zones (calibration_id, zone_key, position, kind, pixels, centimeters)
VALUES (@calibration_id, @zone_key, @position, @kind, @pixels, @centimeters);

-- name: ListCalibrationZones :many
SELECT calibration_id, zone_key, position, kind, pixels, centimeters
FROM misko.calibration_zones
WHERE calibration_id = ANY(@calibration_ids::uuid[])
ORDER BY calibration_id, zone_key, position;
