package main

import "testing"

func TestTheNoticeEventCarriesTheFingerprintFeedbackNeeds(t *testing.T) {
	root, _ := cogHook(t)
	seedScan(t, root, basisCand(fpA))
	if got := say(t, root); got == "" {
		t.Fatal("no notice")
	}
	if no := lastEvent(t, root, "cognition_notice"); no["fingerprint"] != fpA {
		t.Fatalf("notice event: %v", no)
	}
}

func TestEveryCandidateHasOneEndEvenWhenTheOutputFails(t *testing.T) {
	root, now := cogHook(t)
	cands := []cogCandidate{}
	for _, fp := range []string{fpA, fpB} {
		c := cogCandidate{Version: 1, Producer: "changed_basis", FactType: "basis_replaced", Urgency: "invalidated",
			References: []string{"knowledge#41", "rule#12", "rule#31"}, ExpiresAt: "2099-01-01T00:00:00+00:00",
			Template: "basis.decision_replaced", Fingerprint: fp,
			Params: map[string]string{"decision": "knowledge#41", "basis": "rule#12", "successor": "rule#31"}}
		cands = append(cands, c)
	}
	r := &cogRun{event: map[string]any{"session_id": "s1", "cwd": root}, cwd: root, session: "s1", cid: "c1", channel: "context", now: *now}
	spoke := cogDeliver(r, func() ([]cogCandidate, string, string) { return cands, "scan1", "" }, func(string) bool { return false })
	if spoke {
		t.Fatal("spoke through a write that failed")
	}
	cd := lastEvent(t, root, "cognition_candidate")
	sum := cd["selected"].(float64)
	for _, n := range cd["rejected"].(map[string]any) {
		sum += n.(float64)
	}
	if cd["total"] != 2.0 || sum != 2.0 || rejected(t, root)["output_failed"] != 1.0 {
		t.Fatalf("candidate event does not add up: %v", cd)
	}
}
