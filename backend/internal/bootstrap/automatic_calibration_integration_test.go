//go:build integration

package bootstrap

import (
	"context"
	"math"
	"testing"
)

// tankDetection is a worker's answer for a 120 cm tank seen as a circle of
// 200 px around (320, 240): FIT points at the compass points and CHECK points
// on the wall between them, moved outwards by offCm centimetres.
func tankDetection(offCm float64) map[string]any {
	point := func(degrees, wallCm float64) map[string]any {
		angle := degrees * math.Pi / 180
		px := 200 * wallCm / 60
		return map[string]any{"pixelX": 320 + px*math.Cos(angle), "pixelY": 240 - px*math.Sin(angle), "worldX": 60 * math.Cos(angle), "worldY": 60 * math.Sin(angle)}
	}
	var fit, check []any
	for _, degrees := range []float64{0, 90, 180, 270} {
		fit = append(fit, point(degrees, 60))
		check = append(check, point(degrees+45, 60+offCm))
	}
	return map[string]any{"detected": true, "frameWidth": 640, "frameHeight": 480, "confidence": 0.9,
		"calibration": map[string]any{"measurementPlane": "WATER_SURFACE", "fitPoints": fit, "checkPoints": check}}
}

// A verified video with nothing calibrated is calibrated by a worker alone:
// queued once, measured on the stored video, stored as the animal's AUTOMATIC
// calibration and then analysed. A wall the fit misses is kept as REJECTED and
// the animal waits for a researcher.
func TestAVideoWithoutCalibrationIsCalibratedAutomatically(t *testing.T) {
	ctx := context.Background()
	a := newStudyAPI(t, newStudyObjects())
	w := newStudyWorld(t, a.pool, "EXP-AUTO")
	// Two arenas nobody calibrated.
	for i := range 2 {
		env := w.id("INSERT INTO misko.environments (name, paradigm_key) VALUES ($1, 'MWM') RETURNING id", []string{"Uncalibrated pool A", "Uncalibrated pool B"}[i])
		w.arenas[i] = w.id(`INSERT INTO misko.environment_revisions (environment_id, paradigm_key, paradigm_version, number, parameters, created_by)
			VALUES ($1, 'MWM', 1, 1, '{"tank_diameter_cm": 120, "platform_diameter_cm": 10, "platform_x_cm": 30, "platform_y_cm": 30}', $2) RETURNING id`, env, studyAuthor)
	}
	good, poor := w.allocate("G1", "M-A1"), w.allocate("G2", "M-A2")
	w.start()
	test, subjects := w.session("Day 14", good, poor)
	register := map[string]any{"name": "mwm tracker", "modelVersion": "tracker 3.0", "capabilities": []any{map[string]any{"paradigmKey": "MWM", "paradigmVersion": 1}}}
	worker := "Worker " + a.expect("register", "POST", "/api/analysis/workers", "SUPERADMIN", register, 201, "")["token"].(string)
	tick := func() {
		t.Helper()
		if err := a.api.AnalysisTick(ctx); err != nil {
			t.Fatal(err)
		}
	}
	statuses := func() map[string]map[string]any {
		t.Helper()
		out := map[string]map[string]any{}
		for _, s := range a.expect("status", "GET", "/api/tests/"+test+"/calibration-status", "VIEWER", nil, 200, "")["data"].([]any) {
			out[s.(map[string]any)["testSubjectId"].(string)] = s.(map[string]any)
		}
		return out
	}
	runs := func() []any {
		t.Helper()
		return a.expect("runs", "GET", "/api/tests/"+test+"/analysis-runs", "VIEWER", nil, 200, "")["data"].([]any)
	}

	tick()
	tick()
	if n := w.id("SELECT count(*)::text FROM misko.calibration_proposals"); n != "2" {
		t.Fatalf("one automatic calibration per animal and video: %s", n)
	}
	if len(runs()) != 0 || statuses()[subjects[0]]["status"] != "WAITING_FOR_CALIBRATION" {
		t.Fatalf("nothing is analysed before the calibration: %v %v", runs(), statuses())
	}

	answers := map[string]map[string]any{subjects[0]: tankDetection(0), subjects[1]: tankDetection(5)}
	for range subjects {
		status, claimed := a.send("POST", "/api/worker/proposals/claim", worker, map[string]any{})
		video, _ := claimed["video"].(map[string]any)
		if url, _ := video["url"].(string); status != 200 || url == "" || claimed["frame"] != nil || claimed["parameters"].(map[string]any)["tank_diameter_cm"] != 120.0 {
			t.Fatalf("claim: %d %v", status, claimed)
		}
		id := claimed["id"].(string)
		subject := w.id("SELECT test_subject_id::text FROM misko.calibration_proposals WHERE id = $1", id)
		status, done := a.send("POST", "/api/worker/proposals/"+id+"/result", worker, map[string]any{"attempt": 1, "result": answers[subject]})
		if status != 200 || done["status"] != "SUCCEEDED" || done["calibrationId"] == nil {
			t.Fatalf("answer: %d %v", status, done)
		}
	}
	if status, _ := a.send("POST", "/api/worker/proposals/claim", worker, map[string]any{}); status != 204 {
		t.Fatalf("nothing left to claim: %d", status)
	}

	got := statuses()
	calibration, _ := got[subjects[0]]["calibration"].(map[string]any)
	if got[subjects[0]]["status"] != "CALIBRATED" || got[subjects[0]]["source"] != "OVERRIDE" || calibration["method"] != "AUTOMATIC" || calibration["createdBy"] != studyAuthor {
		t.Fatalf("the measured wall calibrates the animal: %v", got[subjects[0]])
	}
	if got[subjects[1]]["status"] != "WAITING_FOR_CALIBRATION" {
		t.Fatalf("a wall 5 cm off the fit is rejected: %v", got[subjects[1]])
	}
	if n := w.id("SELECT count(*)::text FROM misko.calibrations WHERE method = 'AUTOMATIC' AND status = 'REJECTED' AND test_subject_id = $1", subjects[1]); n != "1" {
		t.Fatalf("the rejected attempt is kept: %s", n)
	}

	tick()
	tick()
	analysed := runs()
	if len(analysed) != 1 || analysed[0].(map[string]any)["testSubjectId"] != subjects[0] || analysed[0].(map[string]any)["calibrationId"] != calibration["id"] {
		t.Fatalf("the calibrated animal is analysed once with its automatic calibration: %v", analysed)
	}
	if n := w.id("SELECT count(*)::text FROM misko.calibration_proposals"); n != "2" {
		t.Fatalf("a video is tried once: %s", n)
	}
}

// A video no worker could calibrate is tried again once a researcher
// calibrates another video of its arena: the claim then references that
// video, and when the worker recognises its camera view the animal takes the
// researcher's calibration, moved by the camera's shift, and is analysed.
func TestAVideoOfACalibratedViewTakesItsCalibration(t *testing.T) {
	ctx := context.Background()
	a := newStudyAPI(t, newStudyObjects())
	w := newStudyWorld(t, a.pool, "EXP-VIEW")
	env := w.id("INSERT INTO misko.environments (name, paradigm_key) VALUES ('Uncalibrated pool', 'MWM') RETURNING id")
	w.arenas[0] = w.id(`INSERT INTO misko.environment_revisions (environment_id, paradigm_key, paradigm_version, number, parameters, created_by)
		VALUES ($1, 'MWM', 1, 1, '{"tank_diameter_cm": 120, "platform_diameter_cm": 10, "platform_x_cm": 30, "platform_y_cm": 30}', $2) RETURNING id`, env, studyAuthor)
	first, second := w.allocate("G1", "M-V1"), w.allocate("G2", "M-V2")
	w.start()
	calibratedTest, calibrated := w.session("Baseline", first)
	test, waiting := w.session("Day 14", second)
	register := map[string]any{"name": "mwm tracker", "modelVersion": "tracker 3.0", "capabilities": []any{map[string]any{"paradigmKey": "MWM", "paradigmVersion": 1}}}
	worker := "Worker " + a.expect("register", "POST", "/api/analysis/workers", "SUPERADMIN", register, 201, "")["token"].(string)
	tick := func() {
		t.Helper()
		if err := a.api.AnalysisTick(ctx); err != nil {
			t.Fatal(err)
		}
	}
	claim := func() (int, map[string]any) {
		t.Helper()
		return a.send("POST", "/api/worker/proposals/claim", worker, map[string]any{})
	}
	answer := func(claimed, result map[string]any) map[string]any {
		t.Helper()
		status, done := a.send("POST", "/api/worker/proposals/"+claimed["id"].(string)+"/result", worker, map[string]any{"attempt": claimed["attempt"], "result": result})
		if status != 200 {
			t.Fatalf("answer: %d %v", status, done)
		}
		return done
	}
	status := func() map[string]any {
		t.Helper()
		return a.expect("status", "GET", "/api/tests/"+test+"/calibration-status", "VIEWER", nil, 200, "")["data"].([]any)[0].(map[string]any)
	}

	// Nothing is calibrated in the arena: both videos are tried, with nothing to compare, and no tank is found.
	tick()
	for range 2 {
		code, claimed := claim()
		if code != 200 || claimed["references"] != nil {
			t.Fatalf("first claim: %d %v", code, claimed)
		}
		answer(claimed, map[string]any{"detected": false, "reason": "NO_TANK_DETECTED"})
	}
	tick()
	if code, _ := claim(); code != 204 {
		t.Fatalf("a video that was tried is not tried again without a reason: %d", code)
	}

	detection := tankDetection(0)["calibration"].(map[string]any)
	manual := a.expect("manual calibration", "POST", "/api/tests/"+calibratedTest+"/subjects/"+calibrated[0]+"/calibrations", "SUPERADMIN", map[string]any{
		"cameraId": "pool camera", "frameWidth": 640, "frameHeight": 480, "crop": map[string]any{"x": 0, "y": 0, "width": 640, "height": 480},
		"referenceFrameUs": 1000000, "measurementPlane": "WATER_SURFACE", "fitPoints": detection["fitPoints"], "checkPoints": detection["checkPoints"]}, 201, "")
	if manual["status"] != "VALID" || manual["method"] != "MANUAL" {
		t.Fatalf("manual calibration: %v", manual)
	}

	// The other video of the arena is tried again, now against the calibrated one.
	tick()
	code, claimed := claim()
	references, _ := claimed["references"].([]any)
	if code != 200 || claimed["attempt"] != 2.0 || len(references) != 1 {
		t.Fatalf("claim after a calibration: %d %v", code, claimed)
	}
	reference := references[0].(map[string]any)
	if url, _ := reference["video"].(map[string]any)["url"].(string); reference["calibrationId"] != manual["id"] || url == "" {
		t.Fatalf("reference: %v", reference)
	}
	if subject := w.id("SELECT test_subject_id::text FROM misko.calibration_proposals WHERE id = $1", claimed["id"]); subject != waiting[0] {
		t.Fatalf("the waiting animal is retried, not the calibrated one: %s", subject)
	}
	done := answer(claimed, map[string]any{"detected": true, "frameWidth": 640, "frameHeight": 480, "confidence": 0.95,
		"match": map[string]any{"calibrationId": manual["id"], "score": 0.95, "shiftX": 4, "shiftY": -3}})
	if done["status"] != "SUCCEEDED" || done["calibrationId"] == nil {
		t.Fatalf("answer: %v", done)
	}

	got := status()
	copied, _ := got["calibration"].(map[string]any)
	if got["status"] != "CALIBRATED" || got["source"] != "OVERRIDE" || copied["method"] != "AUTOMATIC" || copied["id"] != done["calibrationId"] || copied["cameraId"] != "pool camera" {
		t.Fatalf("the animal takes the calibration of the view: %v", got)
	}
	from, to := manual["fitPoints"].([]any)[0].(map[string]any), copied["fitPoints"].([]any)[0].(map[string]any)
	if to["pixelX"] != from["pixelX"].(float64)+4 || to["pixelY"] != from["pixelY"].(float64)-3 || to["worldX"] != from["worldX"] {
		t.Fatalf("the points move with the camera: %v -> %v", from, to)
	}

	tick()
	tick()
	runs := a.expect("runs", "GET", "/api/tests/"+test+"/analysis-runs", "VIEWER", nil, 200, "")["data"].([]any)
	if len(runs) != 1 || runs[0].(map[string]any)["calibrationId"] != copied["id"] {
		t.Fatalf("the animal is analysed with the copied calibration: %v", runs)
	}
	if code, _ := claim(); code != 204 {
		t.Fatalf("nothing left to claim: %d", code)
	}
	if n := w.id("SELECT count(*)::text FROM misko.calibration_proposals"); n != "2" {
		t.Fatalf("one proposal per animal and video, queued again in place: %s", n)
	}
}
