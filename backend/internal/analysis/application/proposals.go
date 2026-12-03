package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"time"

	access "github.com/HappyHackingSpace/Misko/backend/internal/access/domain"
	"github.com/HappyHackingSpace/Misko/backend/internal/analysis/domain"
)

const (
	// Detection on one frame takes seconds; a worker that holds a proposal
	// longer has stopped.
	proposalLease = 2 * time.Minute
	// Proposals are suggestions for a form being filled now; older ones are deleted.
	proposalTTL = 24 * time.Hour
	// A proposal on a video is downloaded before detection.
	videoProposalLease = 15 * time.Minute
)

// ErrDetectionRefused means a worker's detection cannot become a calibration:
// its points are invalid, or the animal's video was calibrated or replaced
// meanwhile.
var ErrDetectionRefused = errors.New("the detection cannot be stored as a calibration")

// AutoCalibrator stores what a worker measured on a stored video as the
// calibration of the animal on that video.
type AutoCalibrator interface {
	// CalibrateTestSubject returns the id of the stored calibration, VALID or
	// REJECTED, or an error wrapping ErrDetectionRefused.
	CalibrateTestSubject(ctx context.Context, testSubjectID, recordingID, createdBy string, d domain.Detection) (string, error)
	// References lists the calibrated videos of the animal's arena, other
	// than recordingID, whose camera view a worker may recognise.
	References(ctx context.Context, p domain.Proposal) ([]Reference, error)
}

// Reference is a video of an arena that a researcher calibrated, with the
// zones drawn on it: where the view is the same, so is the calibration.
type Reference struct {
	CalibrationID string
	VideoAssetID  string
	Zones         []domain.Zone
}

// ClaimedReference is a Reference with a signed read of its video.
type ClaimedReference struct {
	Reference
	VideoURL string
}

// VideoProposalRequest asks for the automatic calibration of one animal of a
// test on a recording of that test.
type VideoProposalRequest struct {
	ParadigmKey     string
	ParadigmVersion int
	Parameters      map[string]float64
	VideoAssetID    string
	TestSubjectID   string
	RecordingID     string
	CreatedBy       string
}

// RequestProposal queues detection on a reference frame for anyone who may
// calibrate an environment, a test animal or a trial.
func (s *Service) RequestProposal(ctx context.Context, actor access.Actor, key string, version int, parameters map[string]float64, frame []byte) (domain.Proposal, error) {
	if actor.Require(access.ApparatusWrite) != nil && actor.Require(access.TestRun) != nil {
		if err := actor.Require(access.TrialRun); err != nil {
			return domain.Proposal{}, err
		}
	}
	p, err := domain.NewProposal(key, version, parameters, frame, actor.UserID)
	if err != nil {
		return domain.Proposal{}, err
	}
	if _, err := s.catalog.Contract(key, version); errors.Is(err, ErrUnknownCapability) {
		return domain.Proposal{}, domain.ErrInvalidProposal
	} else if err != nil {
		return domain.Proposal{}, err
	}
	if err := s.store.DeleteProposalsBefore(ctx, s.clock().Add(-proposalTTL)); err != nil {
		return domain.Proposal{}, err
	}
	return s.store.CreateProposal(ctx, p)
}

// RequestVideoProposal queues an automatic calibration once per animal and
// video and reports whether it was new. It is a port: the requester has
// decided the animal is waiting for a calibration.
func (s *Service) RequestVideoProposal(ctx context.Context, r VideoProposalRequest) (bool, error) {
	p, err := domain.NewVideoProposal(r.ParadigmKey, r.ParadigmVersion, r.Parameters, r.VideoAssetID, r.TestSubjectID, r.RecordingID, r.CreatedBy)
	if err != nil {
		return false, err
	}
	if _, err := s.catalog.Contract(r.ParadigmKey, r.ParadigmVersion); errors.Is(err, ErrUnknownCapability) {
		return false, domain.ErrInvalidProposal
	} else if err != nil {
		return false, err
	}
	return s.store.CreateVideoProposal(ctx, p)
}

// ClaimedProposal is a proposal leased to a worker, with a signed read of the
// video it detects on, empty for a proposal on a reference frame.
type ClaimedProposal struct {
	domain.Proposal
	VideoURL   string
	References []ClaimedReference
}

func (s *Service) proposalVideoURL(ctx context.Context, p domain.Proposal) (string, error) {
	if !p.OnVideo() {
		return "", nil
	}
	return s.videoURL(ctx, p.VideoAssetID)
}

// videoURL signs a read of a stored video for a worker.
func (s *Service) videoURL(ctx context.Context, assetID string) (string, error) {
	if s.objects == nil {
		return "", ErrStorageNotConfigured
	}
	video, err := s.sources.Source(ctx, assetID)
	if err != nil {
		return "", err
	}
	url, err := s.objects.ReadURL(ctx, video.ObjectName, video.Generation, s.now().Add(s.settings.ReadTTL))
	if err != nil {
		return "", fmt.Errorf("sign proposal video read: %w", err)
	}
	return url, nil
}

func (s *Service) Proposal(ctx context.Context, actor access.Actor, id string) (domain.Proposal, error) {
	if err := actor.Require(access.Read); err != nil {
		return domain.Proposal{}, err
	}
	return s.store.Proposal(ctx, id)
}

// ClaimProposal leases the oldest proposal for a paradigm version the worker supports.
func (s *Service) ClaimProposal(ctx context.Context, w domain.Worker) (ClaimedProposal, error) {
	now := s.clock()
	// Outside the claim's transaction, which rolls back when nothing is claimable.
	if err := s.store.FailExpiredProposals(ctx, now); err != nil {
		return ClaimedProposal{}, err
	}
	var out ClaimedProposal
	err := s.store.Transaction(ctx, func(tx Store) error {
		p, err := tx.ClaimNextProposal(ctx, w.Capabilities, now)
		if err != nil {
			return err
		}
		lease := proposalLease
		if p.OnVideo() {
			lease = videoProposalLease
		}
		claimed, err := p.Claim(w.ID, now, lease)
		if err != nil {
			return err
		}
		if out.Proposal, err = tx.UpdateProposal(ctx, claimed); err != nil {
			return err
		}
		// Inside the transaction: a video that cannot be signed for must not
		// cost the proposal one of its attempts.
		if out.VideoURL, err = s.proposalVideoURL(ctx, out.Proposal); err != nil {
			return err
		}
		out.References, err = s.references(ctx, out.Proposal)
		return err
	})
	if err != nil {
		return ClaimedProposal{}, err
	}
	return out, nil
}

// references lists the calibrated videos a proposal on a video is compared
// with, each with a signed read.
func (s *Service) references(ctx context.Context, p domain.Proposal) ([]ClaimedReference, error) {
	if !p.OnVideo() || s.calibrator == nil {
		return nil, nil
	}
	refs, err := s.calibrator.References(ctx, p)
	if err != nil {
		return nil, fmt.Errorf("list calibrated videos: %w", err)
	}
	out := make([]ClaimedReference, 0, len(refs))
	for _, ref := range refs {
		url, err := s.videoURL(ctx, ref.VideoAssetID)
		if err != nil {
			return nil, err
		}
		out = append(out, ClaimedReference{Reference: ref, VideoURL: url})
	}
	return out, nil
}

// CompleteProposal stores the answer of the worker holding the attempt. The
// answer to a proposal on a video becomes the animal's calibration.
func (s *Service) CompleteProposal(ctx context.Context, w domain.Worker, id string, attempt int, result json.RawMessage) (domain.Proposal, error) {
	now := s.clock()
	var out domain.Proposal
	err := s.store.Transaction(ctx, func(tx Store) error {
		p, err := tx.LockProposal(ctx, id)
		if err != nil {
			return err
		}
		done, err := p.Complete(w.ID, attempt, result, now)
		if err != nil {
			return err
		}
		if done, err = s.calibrate(ctx, done, now); err != nil {
			return err
		}
		if out, err = tx.UpdateProposal(ctx, done); err != nil {
			return fmt.Errorf("store proposal result: %w", err)
		}
		return nil
	})
	return out, err
}

// calibrate stores the detection of an answered proposal on a video as a
// calibration. A refused detection fails the proposal with the reason; the
// animal then waits for a manual calibration.
func (s *Service) calibrate(ctx context.Context, p domain.Proposal, now time.Time) (domain.Proposal, error) {
	if !p.OnVideo() || s.calibrator == nil {
		return p, nil
	}
	d, err := p.Detection()
	if err != nil {
		return p.Refuse(domain.ReasonInvalidDetection, now), nil
	}
	if !d.Detected {
		return p, nil
	}
	if d.Match != nil && (d.Match.CalibrationID == "" || math.IsNaN(d.Match.ShiftX+d.Match.ShiftY) || math.IsInf(d.Match.ShiftX+d.Match.ShiftY, 0)) {
		return p.Refuse(domain.ReasonInvalidDetection, now), nil
	}
	if d.Match != nil {
		// Only a calibration the worker could have been handed is copied.
		refs, err := s.calibrator.References(ctx, p)
		if err != nil {
			return domain.Proposal{}, fmt.Errorf("references of proposal: %w", err)
		}
		if !slices.ContainsFunc(refs, func(r Reference) bool { return r.CalibrationID == d.Match.CalibrationID }) {
			return p.Refuse(domain.ReasonInvalidDetection, now), nil
		}
	}
	id, err := s.calibrator.CalibrateTestSubject(ctx, p.TestSubjectID, p.RecordingID, p.CreatedBy, d)
	if errors.Is(err, ErrDetectionRefused) {
		return p.Refuse(err.Error(), now), nil
	}
	if err != nil {
		return domain.Proposal{}, fmt.Errorf("store automatic calibration: %w", err)
	}
	p.CalibrationID = id
	return p, nil
}
