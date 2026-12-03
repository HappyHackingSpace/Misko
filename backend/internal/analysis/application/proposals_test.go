package application

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"testing"
	"time"

	access "github.com/HappyHackingSpace/Misko/backend/internal/access/domain"
	"github.com/HappyHackingSpace/Misko/backend/internal/analysis/domain"
)

var jpegFrame = []byte{0xFF, 0xD8, 0xFF, 0xE0}

type proposalStore struct {
	fakeStore
	proposal domain.Proposal
	queued   bool
	purged   time.Time
}

func (s *proposalStore) Transaction(_ context.Context, fn func(Store) error) error {
	proposal, queued := s.proposal, s.queued
	err := fn(s)
	if err != nil {
		s.proposal, s.queued = proposal, queued
	}
	return err
}

func (s *proposalStore) CreateProposal(_ context.Context, p domain.Proposal) (domain.Proposal, error) {
	p.ID = "p-1"
	s.proposal, s.queued = p, true
	return p, nil
}

func (s *proposalStore) CreateVideoProposal(_ context.Context, p domain.Proposal) (bool, error) {
	if s.proposal.ID != "" {
		return false, nil
	}
	p.ID = "p-1"
	s.proposal, s.queued = p, true
	return true, nil
}

func (s *proposalStore) DeleteProposalsBefore(_ context.Context, before time.Time) error {
	s.purged = before
	return nil
}

func (s *proposalStore) Proposal(_ context.Context, id string) (domain.Proposal, error) {
	if id != s.proposal.ID {
		return domain.Proposal{}, ErrProposalNotFound
	}
	return s.proposal, nil
}

func (s *proposalStore) LockProposal(c context.Context, id string) (domain.Proposal, error) {
	return s.Proposal(c, id)
}

func (s *proposalStore) FailExpiredProposals(context.Context, time.Time) error { return nil }

func (s *proposalStore) ClaimNextProposal(_ context.Context, _ []domain.Capability, _ time.Time) (domain.Proposal, error) {
	if !s.queued {
		return domain.Proposal{}, ErrNoJob
	}
	return s.proposal, nil
}

func (s *proposalStore) UpdateProposal(_ context.Context, p domain.Proposal) (domain.Proposal, error) {
	s.proposal, s.queued = p, false
	return p, nil
}

// Anyone who calibrates an environment, a test animal or a trial may ask for
// a proposal; a viewer may not.
func TestProposalsAreRequestedByThoseWhoCalibrate(t *testing.T) {
	for _, role := range access.Roles() {
		store := &proposalStore{}
		f := newFixture()
		s := New(Dependencies{Store: store, Objects: f.objects, Catalog: f.catalog, Tokens: fakeTokens{}}, settings, func() time.Time { return now })
		_, err := s.RequestProposal(ctx, access.Actor{UserID: "u", Role: role}, "MWM", 1, nil, jpegFrame)
		may := role.Allows(access.ApparatusWrite) || role.Allows(access.TestRun) || role.Allows(access.TrialRun)
		if may != (err == nil) || (!may && !errors.Is(err, access.ErrForbidden)) {
			t.Errorf("%s: %v", role, err)
		}
	}
}

func TestAProposalIsClaimedAndAnswered(t *testing.T) {
	store := &proposalStore{}
	f := newFixture()
	s := New(Dependencies{Store: store, Objects: f.objects, Catalog: f.catalog, Tokens: fakeTokens{}}, settings, func() time.Time { return now })
	manager := access.Actor{UserID: "m", Role: access.LabManager}
	if _, err := s.RequestProposal(ctx, manager, "UNKNOWN", 1, nil, jpegFrame); !errors.Is(err, domain.ErrInvalidProposal) {
		t.Fatalf("unknown paradigm: %v", err)
	}
	p, err := s.RequestProposal(ctx, manager, "MWM", 1, map[string]float64{"tank_diameter_cm": 120}, jpegFrame)
	if err != nil || p.Status != domain.Queued || !store.purged.Equal(now.Add(-proposalTTL)) {
		t.Fatalf("request: %+v %v", p, err)
	}
	claimed, err := s.ClaimProposal(ctx, worker)
	if err != nil || claimed.Attempt != 1 || claimed.WorkerID != worker.ID || string(claimed.Frame) != string(jpegFrame) || claimed.VideoURL != "" {
		t.Fatalf("claim: %+v %v", claimed, err)
	}
	if _, err := s.ClaimProposal(ctx, worker); !errors.Is(err, ErrNoJob) {
		t.Fatalf("nothing left: %v", err)
	}
	done, err := s.CompleteProposal(ctx, worker, p.ID, 1, json.RawMessage(`{"detected":true}`))
	if err != nil || done.Status != domain.Succeeded {
		t.Fatalf("complete: %+v %v", done, err)
	}
	read, err := s.Proposal(ctx, access.Actor{UserID: "v", Role: access.Viewer}, p.ID)
	if err != nil || string(read.Result) != `{"detected":true}` {
		t.Fatalf("read: %+v %v", read, err)
	}
}

type fakeCalibrator struct {
	err      error
	detected []domain.Detection
}

func (c *fakeCalibrator) CalibrateTestSubject(_ context.Context, testSubjectID, recordingID, createdBy string, d domain.Detection) (string, error) {
	if testSubjectID != "subject" || recordingID != "rec" || createdBy != "tech" {
		return "", errors.New("wrong target")
	}
	c.detected = append(c.detected, d)
	return "cal-1", c.err
}

func (c *fakeCalibrator) References(_ context.Context, p domain.Proposal) ([]Reference, error) {
	if p.TestSubjectID != "subject" || p.RecordingID != "rec" {
		return nil, errors.New("wrong target")
	}
	return []Reference{{CalibrationID: "c-9", VideoAssetID: "asset-9", Zones: []domain.Zone{{Key: "novel"}}}}, nil
}

const viewMatch = `{"detected":true,"frameWidth":640,"frameHeight":480,"match":{"calibrationId":"c-9","score":0.93,"shiftX":3,"shiftY":-2}}`

const tankDetection = `{"detected":true,"frameWidth":640,"frameHeight":480,"calibration":{"measurementPlane":"WATER_SURFACE",
	"fitPoints":[{"pixelX":500,"pixelY":240,"worldX":60,"worldY":0}],"checkPoints":[{"pixelX":480,"pixelY":150,"worldX":52,"worldY":30}]}}`

// A proposal on a stored video is queued once per animal and video, hands the
// worker a signed read of that video and of the calibrated videos of the
// arena, and stores its answer as a calibration: what it measured, or the
// calibration of the view it recognised. An answer that cannot become one
// fails the proposal with the reason.
func TestAVideoProposalBecomesACalibration(t *testing.T) {
	request := VideoProposalRequest{ParadigmKey: "MWM", ParadigmVersion: 1, Parameters: map[string]float64{"tank_diameter_cm": 120},
		VideoAssetID: "asset-1", TestSubjectID: "subject", RecordingID: "rec", CreatedBy: "tech"}
	for name, tc := range map[string]struct {
		answer      string
		refusal     error
		status      domain.Status
		calibration string
		stored      int
	}{
		"detected":        {tankDetection, nil, domain.Succeeded, "cal-1", 1},
		"not detected":    {`{"detected":false,"reason":"NO_TANK_DETECTED"}`, nil, domain.Succeeded, "", 0},
		"refused":         {tankDetection, fmt.Errorf("%w: the video was replaced", ErrDetectionRefused), domain.Failed, "", 1},
		"not a detection": {`{"detected":"yes"}`, nil, domain.Failed, "", 0},
		"known view":      {viewMatch, nil, domain.Succeeded, "cal-1", 1},
		"unnamed view":    {`{"detected":true,"match":{"calibrationId":""}}`, nil, domain.Failed, "", 0},
		"unoffered view":  {`{"detected":true,"match":{"calibrationId":"c-0"}}`, nil, domain.Failed, "", 0},
	} {
		store, calibrator, f := &proposalStore{}, &fakeCalibrator{err: tc.refusal}, newFixture()
		s := New(Dependencies{Store: store, Objects: f.objects, Sources: f.sources, Catalog: f.catalog, Tokens: fakeTokens{}, Calibrator: calibrator},
			settings, func() time.Time { return now })
		if created, err := s.RequestVideoProposal(ctx, request); err != nil || !created {
			t.Fatalf("%s request: %v %v", name, created, err)
		}
		if created, err := s.RequestVideoProposal(ctx, request); err != nil || created {
			t.Fatalf("%s repeated request: %v %v", name, created, err)
		}
		claimed, err := s.ClaimProposal(ctx, worker)
		if err != nil || !claimed.OnVideo() || claimed.VideoURL == "" || !claimed.LeaseExpiresAt.Equal(now.Add(videoProposalLease)) ||
			claimed.ClaimedAt == nil || !claimed.ClaimedAt.Equal(now) {
			t.Fatalf("%s claim: %+v %v", name, claimed, err)
		}
		if refs := claimed.References; len(refs) != 1 || refs[0].CalibrationID != "c-9" || refs[0].VideoURL == "" || refs[0].Zones[0].Key != "novel" {
			t.Fatalf("%s references: %+v", name, refs)
		}
		done, err := s.CompleteProposal(ctx, worker, claimed.ID, 1, json.RawMessage(tc.answer))
		if err != nil || done.Status != tc.status || done.CalibrationID != tc.calibration || len(calibrator.detected) != tc.stored {
			t.Fatalf("%s complete: %+v %v, stored %d", name, done, err, len(calibrator.detected))
		}
		if tc.status == domain.Failed && (done.FailureReason == "" || done.Result != nil) {
			t.Fatalf("%s failure: %+v", name, done)
		}
		if name == "known view" && (calibrator.detected[0].Match == nil || *calibrator.detected[0].Match != domain.ViewMatch{CalibrationID: "c-9", Score: 0.93, ShiftX: 3, ShiftY: -2}) {
			t.Fatalf("the recognised view reaches the calibrator: %+v", calibrator.detected[0])
		}
	}

	bad := request
	bad.RecordingID = ""
	s := New(Dependencies{Store: &proposalStore{}, Catalog: newFixture().catalog}, settings, func() time.Time { return now })
	if _, err := s.RequestVideoProposal(ctx, bad); !errors.Is(err, domain.ErrInvalidProposal) {
		t.Fatalf("a request without a recording: %v", err)
	}

	// A video that cannot be signed for leaves the proposal queued, its attempts untouched.
	store := &proposalStore{}
	unsigned := New(Dependencies{Store: store, Catalog: newFixture().catalog}, settings, func() time.Time { return now })
	if _, err := unsigned.RequestVideoProposal(ctx, request); err != nil {
		t.Fatal(err)
	}
	if _, err := unsigned.ClaimProposal(ctx, worker); !errors.Is(err, ErrStorageNotConfigured) || store.proposal.Attempt != 0 || !store.queued {
		t.Fatalf("an unsigned claim: %v %+v", err, store.proposal)
	}
}
