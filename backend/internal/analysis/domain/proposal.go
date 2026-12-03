package domain

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"time"
)

const (
	// MaxProposalFrameBytes keeps a base64 frame inside one API request.
	MaxProposalFrameBytes = 700 << 10
	// MaxProposalAttempts is how many times a proposal is claimed in total.
	MaxProposalAttempts = 3
	maxProposalResult   = 64 << 10
)

var (
	ErrInvalidProposal       = errors.New("a proposal needs a paradigm version, finite parameters and a JPEG or PNG frame of at most 700 KiB")
	ErrInvalidProposalResult = errors.New("a proposal result must be a JSON object of at most 64 KiB")
)

// ReasonInvalidDetection fails a proposal on a video whose answer is not a detection.
const ReasonInvalidDetection = "INVALID_DETECTION"

// Proposal asks a worker to detect the apparatus. On one reference frame it
// proposes calibration points the researcher confirms in the panel, and never
// becomes a calibration by itself. On the stored video of one animal of a
// test (VideoAssetID, TestSubjectID and RecordingID set) it is an automatic
// calibration: the answer is stored as that animal's calibration on that
// video, CalibrationID.
type Proposal struct {
	ID              string
	ParadigmKey     string
	ParadigmVersion int
	Parameters      map[string]float64
	Frame           []byte
	FrameType       string
	VideoAssetID    string
	TestSubjectID   string
	RecordingID     string
	CalibrationID   string
	Status          Status
	Attempt         int
	// PriorAttempts is the attempt count when the proposal was last queued
	// again; the attempt limit counts from there.
	PriorAttempts  int
	WorkerID       string
	LeaseExpiresAt *time.Time
	// ClaimedAt is when the current attempt was leased: what was calibrated
	// after it was not among the videos the worker compared.
	ClaimedAt     *time.Time
	Result        json.RawMessage
	FailureReason string
	CreatedBy     string
	CreatedAt     time.Time
	FinishedAt    *time.Time
}

// NewProposal validates a frame by its magic bytes, so the worker never
// decodes anything but a JPEG or a PNG.
func NewProposal(key string, version int, parameters map[string]float64, frame []byte, createdBy string) (Proposal, error) {
	frameType := ""
	switch {
	case bytes.HasPrefix(frame, []byte{0xFF, 0xD8, 0xFF}):
		frameType = "image/jpeg"
	case bytes.HasPrefix(frame, []byte("\x89PNG\r\n\x1a\n")):
		frameType = "image/png"
	}
	if frameType == "" || len(frame) > MaxProposalFrameBytes || key == "" || version < 1 || createdBy == "" {
		return Proposal{}, ErrInvalidProposal
	}
	params, err := finiteParameters(parameters)
	if err != nil {
		return Proposal{}, err
	}
	return Proposal{ParadigmKey: key, ParadigmVersion: version, Parameters: params, Frame: frame, FrameType: frameType, Status: Queued, CreatedBy: createdBy}, nil
}

// NewVideoProposal queues the automatic calibration of one animal of a test
// on a recording of that test.
func NewVideoProposal(key string, version int, parameters map[string]float64, videoAssetID, testSubjectID, recordingID, createdBy string) (Proposal, error) {
	if key == "" || version < 1 || videoAssetID == "" || testSubjectID == "" || recordingID == "" || createdBy == "" {
		return Proposal{}, ErrInvalidProposal
	}
	params, err := finiteParameters(parameters)
	if err != nil {
		return Proposal{}, err
	}
	return Proposal{ParadigmKey: key, ParadigmVersion: version, Parameters: params, VideoAssetID: videoAssetID, TestSubjectID: testSubjectID,
		RecordingID: recordingID, Status: Queued, CreatedBy: createdBy}, nil
}

func finiteParameters(parameters map[string]float64) (map[string]float64, error) {
	params := make(map[string]float64, len(parameters))
	for k, v := range parameters {
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return nil, ErrInvalidProposal
		}
		params[k] = v
	}
	return params, nil
}

// OnVideo tells an automatic calibration from a proposal on a reference frame.
func (p Proposal) OnVideo() bool { return p.VideoAssetID != "" }

// Claim leases a queued proposal, or one whose lease expired with attempts left.
func (p Proposal) Claim(workerID string, now time.Time, lease time.Duration) (Proposal, error) {
	expired := p.Status == Running && p.LeaseExpiresAt != nil && !now.Before(*p.LeaseExpiresAt)
	if (p.Status != Queued && !expired) || p.Attempt-p.PriorAttempts >= MaxProposalAttempts {
		return Proposal{}, ErrNotClaimable
	}
	until := now.Add(lease)
	p.Status, p.Attempt, p.WorkerID, p.LeaseExpiresAt, p.ClaimedAt = Running, p.Attempt+1, workerID, &until, &now
	return p, nil
}

// Complete stores the worker's answer for the attempt it holds.
func (p Proposal) Complete(workerID string, attempt int, result json.RawMessage, now time.Time) (Proposal, error) {
	if p.Status != Running || p.WorkerID != workerID || p.Attempt != attempt {
		return Proposal{}, ErrStaleAttempt
	}
	var object map[string]json.RawMessage
	if len(result) > maxProposalResult || json.Unmarshal(result, &object) != nil || object == nil {
		return Proposal{}, ErrInvalidProposalResult
	}
	p.Status, p.LeaseExpiresAt, p.Result, p.FinishedAt = Succeeded, nil, result, &now
	return p, nil
}

// Refuse ends an answered proposal on a video whose answer cannot be stored
// as a calibration.
func (p Proposal) Refuse(reason string, now time.Time) Proposal {
	p.Status, p.Result, p.FailureReason, p.FinishedAt = Failed, nil, reason, &now
	return p
}

// DetectedPoint pairs a pixel of the full frame with plane coordinates in centimeters.
type DetectedPoint struct {
	PixelX float64 `json:"pixelX"`
	PixelY float64 `json:"pixelY"`
	WorldX float64 `json:"worldX"`
	WorldY float64 `json:"worldY"`
}

// Detection is a worker's answer to a proposal on a video: a complete
// calibration measured on its frames, the calibrated video whose camera view
// it recognised, or the reason there is neither.
type Detection struct {
	Detected    bool   `json:"detected"`
	Reason      string `json:"reason"`
	FrameWidth  int    `json:"frameWidth"`
	FrameHeight int    `json:"frameHeight"`
	Calibration struct {
		MeasurementPlane string          `json:"measurementPlane"`
		FitPoints        []DetectedPoint `json:"fitPoints"`
		CheckPoints      []DetectedPoint `json:"checkPoints"`
	} `json:"calibration"`
	// Match is set instead of Calibration when the worker recognised the
	// camera view of a calibrated video the claim referenced.
	Match *ViewMatch `json:"match"`
}

// ViewMatch names the calibration of the recognised view and how far the
// camera moved since, in pixels to add to that calibration's pixels.
type ViewMatch struct {
	CalibrationID string  `json:"calibrationId"`
	Score         float64 `json:"score"`
	ShiftX        float64 `json:"shiftX"`
	ShiftY        float64 `json:"shiftY"`
}

// Detection reads the answer of a proposal on a video.
func (p Proposal) Detection() (Detection, error) {
	var d Detection
	if err := json.Unmarshal(p.Result, &d); err != nil {
		return Detection{}, ErrInvalidProposalResult
	}
	return d, nil
}
