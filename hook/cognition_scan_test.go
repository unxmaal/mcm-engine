package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

const cogT0 = 1797300000.0

type cogServer struct {
	mu     sync.Mutex
	bodies []string
	args   []map[string]any
}

func (s *cogServer) calls() []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]map[string]any{}, s.args...)
}

func (s *cogServer) sent() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return strings.Join(s.bodies, "\n")
}

// cogKB answers cognition_candidates with what reply returns and every other tool with a miss.
func cogKB(t *testing.T, reply func(args map[string]any) (string, bool)) *cogServer {
	t.Helper()
	s := &cogServer{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var msg map[string]any
		json.Unmarshal(raw, &msg)
		s.mu.Lock()
		s.bodies = append(s.bodies, string(raw))
		s.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch msg["method"] {
		case "initialize":
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"protocolVersion": "2025-03-26", "capabilities": map[string]any{}}})
		case "tools/call":
			params, _ := msg["params"].(map[string]any)
			text, isError := miss, false
			if params["name"] == "cognition_candidates" {
				args, _ := params["arguments"].(map[string]any)
				s.mu.Lock()
				s.args = append(s.args, args)
				s.mu.Unlock()
				text, isError = reply(args)
			}
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"content": []any{map[string]any{"type": "text", "text": text}}, "isError": isError}})
		default:
			w.WriteHeader(http.StatusAccepted)
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("MCM_MCP_URL", srv.URL)
	return s
}

// cogHook is a project with cognition live and a clock the test moves.
func cogHook(t *testing.T) (string, *float64) {
	t.Helper()
	quietHook(t)
	t.Setenv("MCM_KB_RULES", "0")
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_COGNITION", "live")
	t.Setenv("MCM_COGNITION_PROJECT", "")
	t.Setenv("MCM_INJECT_MAX_BYTES", "")
	now := cogT0
	old := cogClock
	cogClock = func() float64 { return now }
	oldArg, oldNoscan := preparedArg, noscanArg
	t.Cleanup(func() { cogClock, preparedArg, noscanArg = old, oldArg, oldNoscan })
	return project(t), &now
}

func cand(producer, fact, template, fp string, params map[string]string) map[string]any {
	refs := []string{}
	for _, v := range params {
		if strings.Contains(v, "#") {
			refs = append(refs, v)
		}
	}
	urgency := map[string]string{"changed_basis": "invalidated", "conflicting_evidence": "conflict",
		"pending_intention": "open", "exploration": "exploratory"}[producer]
	return map[string]any{"version": 1, "producer": producer, "fact_type": fact, "references": refs,
		"evidence_revision": "r", "scope": map[string]any{"project": "t", "workspace": ""},
		"observed_at": "2026-12-15T00:00:00+00:00", "evidence_at": "2026-12-12T09:00:00+00:00",
		"expires_at": "2099-01-01T00:00:00+00:00", "confidence": "verified", "urgency": urgency, "due_at": nil,
		"template": template, "params": params, "fingerprint": fp, "labels": map[string]string{}}
}

func basisCand(fp string) map[string]any {
	return cand("changed_basis", "basis_replaced", "basis.decision_replaced", fp,
		map[string]string{"decision": "knowledge#41", "basis": "rule#12", "successor": "rule#31"})
}

func cogDoc(cursor string, cands ...map[string]any) string {
	if cands == nil {
		cands = []map[string]any{}
	}
	stats := map[string]any{}
	for _, name := range []string{"changed_basis", "conflicting_evidence", "pending_intention", "exploration"} {
		n := 0
		for _, c := range cands {
			if c["producer"] == name {
				n++
			}
		}
		stats[name] = map[string]any{"status": "ok", "reason": "", "examined": 3, "candidates": n, "truncated": false, "rejected": map[string]any{}}
	}
	raw, _ := json.Marshal(map[string]any{"version": 1, "policy": "301.1", "scope": map[string]any{"project": "t", "workspace": ""},
		"seed": 1, "candidates": cands, "producers": stats, "cursor": cursor, "wrapped": false, "truncated": false,
		"deadline": false, "input": map[string]any{"watched": 0, "checked": 0, "rejected": map[string]any{}}})
	return string(raw)
}

func promptEvent(root, prompt string) map[string]any {
	return map[string]any{"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": root, "prompt": prompt}
}

func cogEvents(t *testing.T, root, action string) []map[string]any {
	t.Helper()
	raw, _ := os.ReadFile(eventsPath(root))
	var out []map[string]any
	for _, line := range strings.Split(string(raw), "\n") {
		var rec map[string]any
		if json.Unmarshal([]byte(line), &rec) == nil && rec["action"] == action {
			out = append(out, rec)
		}
	}
	return out
}

func scanFile(t *testing.T, root string) *cogScanFile {
	t.Helper()
	f, why := cogLoadScan(cogScanPath(root))
	if f == nil {
		t.Fatalf("no scan file: %s", why)
	}
	return f
}

func claudeFiles(t *testing.T, root string) []string {
	t.Helper()
	var out []string
	filepath.Walk(filepath.Join(root, ".claude"), func(path string, info os.FileInfo, err error) error {
		if err == nil && !info.IsDir() {
			rel, _ := filepath.Rel(root, path)
			out = append(out, filepath.ToSlash(rel))
		}
		return nil
	})
	return out
}

func TestOffMakesNoCallNoFileAndNoEvent(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) {
		return cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), false
	})
	for _, mode := range []string{"", "off", "OFF "} {
		t.Setenv("MCM_COGNITION", mode)
		prepare(promptEvent(root, "tidy the changelog"))
		preparedArg = true
		out := captured(t, func() { runUserPromptSubmit(event(promptEvent(root, "tidy the changelog"))) })
		code := runCognitionWake(event(promptEvent(root, "tidy the changelog")))
		preparedArg = false
		if out != "" || code != 0 {
			t.Fatalf("mode %q: wrote %q, exit %d", mode, out, code)
		}
	}
	if n := len(kb.calls()); n != 0 {
		t.Fatalf("%d scans with cognition off", n)
	}
	for _, f := range claudeFiles(t, root) {
		if strings.Contains(f, "cognition") {
			t.Errorf("off mode left %s", f)
		}
	}
	raw, _ := os.ReadFile(eventsPath(root))
	if strings.Contains(string(raw), "cognition") {
		t.Errorf("off mode logged %s", raw)
	}
}

func TestAnInvalidModeIsOffAndLoggedOncePerSession(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) {
		return cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), false
	})
	t.Setenv("MCM_COGNITION", "yes please")
	preparedArg = true
	for i := 0; i < 3; i++ {
		prepare(promptEvent(root, "tidy the changelog"))
		if out := captured(t, func() { runUserPromptSubmit(event(promptEvent(root, "tidy the changelog"))) }); out != "" {
			t.Fatalf("wrote %q", out)
		}
	}
	other := promptEvent(root, "tidy the changelog")
	other["session_id"] = "s2"
	runUserPromptSubmit(event(other))
	if n := len(kb.calls()); n != 0 {
		t.Fatalf("%d scans with an invalid mode", n)
	}
	got := cogEvents(t, root, "cognition_opportunity")
	if len(got) != 2 || got[0]["reason"] != "invalid_mode" || got[0]["decision"] != "skipped" || got[1]["session_id"] != "s2" {
		t.Fatalf("events: %v", got)
	}
	raw, _ := os.ReadFile(eventsPath(root))
	if strings.Contains(string(raw), "please") {
		t.Error("the value itself was logged")
	}
}

func TestAPromptScansOnceAndKeepsCandidatesAndCursor(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) {
		return cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), false
	})
	prepare(promptEvent(root, "tidy the changelog"))
	calls := kb.calls()
	if len(calls) != 1 {
		t.Fatalf("%d scans", len(calls))
	}
	for k := range calls[0] {
		if k != "project" && k != "watched" && k != "cursor" && k != "seed" && k != "limit" {
			t.Errorf("the request carries %q", k)
		}
	}
	if calls[0]["cursor"] != "" {
		t.Errorf("first cursor %v", calls[0]["cursor"])
	}
	f := scanFile(t, root)
	if f.Cursor != "1:knowledge:9:0" || len(f.Candidates) != 1 || f.Candidates[0].Fingerprint != "aaaaaaaaaaaaaaaa" ||
		f.Candidates[0].Params["basis"] != "rule#12" || f.At != cogT0 || f.Fails != 0 || f.Scan == "" {
		t.Fatalf("file: %+v", f)
	}
	raw, _ := os.ReadFile(cogScanPath(root))
	for _, not := range []string{"evidence_revision", "scope", "policy", "input"} {
		if strings.Contains(string(raw), `"`+not+`"`) {
			t.Errorf("the file keeps %q", not)
		}
	}
	got := cogEvents(t, root, "cognition_scan")
	if len(got) != 1 || got[0]["status"] != "ok" || got[0]["cid"] != f.Scan || got[0]["candidates"] != 1.0 {
		t.Fatalf("events: %v", got)
	}
	if per, _ := got[0]["producers"].(map[string]any); per["changed_basis"] != 1.0 || per["exploration"] != 0.0 || len(per) != 4 {
		t.Errorf("per producer: %v", got[0]["producers"])
	}
	if _, has := got[0]["ms"]; !has || got[0]["truncated"] != false {
		t.Errorf("event: %v", got[0])
	}
}

func TestOnlyAPromptScans(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	prepare(map[string]any{"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": root, "tool_name": "Bash",
		"tool_input": map[string]any{"command": "ls"}, "tool_response": "ok"})
	prepare(map[string]any{"session_id": "s1", "cwd": root, "tool_name": "Bash", "tool_input": map[string]any{"command": "ls"}})
	prepare(map[string]any{"hook_event_name": "Stop", "session_id": "s1", "cwd": root})
	if n := len(kb.calls()); n != 0 {
		t.Fatalf("%d scans outside a prompt", n)
	}
	noscanArg = true
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 0 {
		t.Fatalf("%d scans with noscan", n)
	}
	noscanArg = false
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 1 {
		t.Fatalf("%d scans on a prompt", n)
	}
}

func TestNothingOfThePromptOrTheSessionIsSent(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	transcript := filepath.Join(root, "zebra-transcript.jsonl")
	writeFile(t, transcript, `{"type":"user","message":{"content":"quokka wombat"}}`+"\n")
	t.Setenv("MCM_KB_RULES", "0")
	ev := promptEvent(root, "Refactor the flamingo uploader and rerun pytest tests/test_giraffe.py")
	ev["session_id"], ev["transcript_path"] = "sess-ocelot", transcript
	cognitionPrepare(ev, root)
	if len(kb.calls()) != 1 {
		t.Fatal("no scan")
	}
	sent := strings.ToLower(kb.sent())
	for _, word := range []string{"refactor", "flamingo", "uploader", "pytest", "giraffe", "ocelot", "zebra", "quokka",
		strings.ToLower(filepath.Base(filepath.Dir(root)))} {
		if strings.Contains(sent, word) {
			t.Errorf("the request holds %q", word)
		}
	}
}

func TestAScanIsDueOnceInFifteenMinutes(t *testing.T) {
	root, now := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	steps := []struct {
		after float64
		want  int
	}{{0, 1}, {1, 1}, {14 * 60, 1}, {15 * 60, 2}, {16 * 60, 2}, {30 * 60, 3}}
	for _, s := range steps {
		*now = cogT0 + s.after
		prepare(promptEvent(root, "tidy the changelog"))
		if n := len(kb.calls()); n != s.want {
			t.Fatalf("at +%v s: %d scans, want %d", s.after, n, s.want)
		}
	}
	if seeds := kb.calls(); seeds[0]["seed"] == seeds[1]["seed"] {
		t.Error("the seed did not move")
	}
}

func TestFailuresBackOffFiveFifteenSixtyAndASuccessClears(t *testing.T) {
	root, now := cogHook(t)
	fail := true
	kb := cogKB(t, func(map[string]any) (string, bool) {
		if fail {
			return "boom", true
		}
		return cogDoc("1:knowledge:9:0"), false
	})
	at := cogT0
	step := func(after float64, want int) {
		t.Helper()
		*now = at + after
		prepare(promptEvent(root, "tidy the changelog"))
		if n := len(kb.calls()); n != want {
			t.Fatalf("at +%v s: %d scans, want %d", after, n, want)
		}
	}
	step(0, 1)
	step(4*60, 1)
	step(5*60, 2)
	at += 5 * 60
	step(14*60, 2)
	step(15*60, 3)
	at += 15 * 60
	step(59*60, 3)
	step(60*60, 4)
	at += 60 * 60
	step(59*60, 4)
	fail = false
	step(60*60, 5)
	at += 60 * 60
	if f := scanFile(t, root); f.Fails != 0 {
		t.Fatalf("fails %d after a success", f.Fails)
	}
	step(14*60, 5)
	step(15*60, 6)
	got := cogEvents(t, root, "cognition_scan")
	if got[0]["status"] != "is_error" || got[len(got)-1]["status"] != "empty" {
		t.Errorf("statuses: %v ... %v", got[0]["status"], got[len(got)-1]["status"])
	}
}

func TestConcurrentPreparesScanOnce(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) {
		time.Sleep(50 * time.Millisecond)
		return cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), false
	})
	var wg sync.WaitGroup
	for i := 0; i < 6; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			cognitionPrepare(promptEvent(root, "tidy the changelog"), root)
		}()
	}
	wg.Wait()
	if n := len(kb.calls()); n != 1 {
		t.Fatalf("%d scans from six prepares", n)
	}
	if f := scanFile(t, root); len(f.Candidates) != 1 {
		t.Fatalf("file: %+v", f)
	}
}

func TestAFailedScanKeepsTheCursorAndAnEmptyOneAdvancesIt(t *testing.T) {
	root, now := cogHook(t)
	mode := "ok"
	kb := cogKB(t, func(map[string]any) (string, bool) {
		switch mode {
		case "fail":
			return `{"version": 1, "cursor": "1:rule:99:0", "candidates": "none"}`, false
		case "empty":
			return cogDoc("1:negative:4:0"), false
		}
		return cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), false
	})
	prepare(promptEvent(root, "tidy the changelog"))
	mode = "fail"
	*now += 15 * 60
	prepare(promptEvent(root, "tidy the changelog"))
	f := scanFile(t, root)
	if f.Cursor != "1:knowledge:9:0" || len(f.Candidates) != 1 || f.Fails != 1 || f.At != cogT0 {
		t.Fatalf("after a failed scan: %+v", f)
	}
	mode = "empty"
	*now += 5 * 60
	prepare(promptEvent(root, "tidy the changelog"))
	f = scanFile(t, root)
	if f.Cursor != "1:negative:4:0" || f.Fails != 0 || len(f.Candidates) != 1 {
		t.Fatalf("after an empty scan: %+v", f)
	}
	calls := kb.calls()
	if calls[1]["cursor"] != "1:knowledge:9:0" || calls[2]["cursor"] != "1:knowledge:9:0" {
		t.Errorf("cursors sent: %v %v", calls[1]["cursor"], calls[2]["cursor"])
	}
}

func TestAnAnswerThatIsNotTheContractIsAFailedScan(t *testing.T) {
	bad := basisCand("aaaaaaaaaaaaaaaa")
	bad["references"] = []string{"rule#12", "file#/etc/passwd"}
	wrongType := basisCand("aaaaaaaaaaaaaaaa")
	wrongType["params"] = map[string]any{"decision": 41}
	fp := basisCand("not-a-fingerprint")
	var many []map[string]any
	for i := 0; i < 9; i++ {
		many = append(many, basisCand("aaaaaaaaaaaaaaa"+string(rune('0'+i))))
	}
	cases := []struct {
		name, text string
		isError    bool
		status     string
		fails      int
	}{
		{"not json", "candidates: none", false, "bad", 1},
		{"version 2", strings.Replace(cogDoc("1:knowledge:9:0"), `"version":1`, `"version":2`, 1), false, "bad", 1},
		{"no version", `{"candidates": [], "cursor": "1:knowledge:9:0"}`, false, "bad", 1},
		{"no candidates", `{"version": 1, "cursor": "1:knowledge:9:0"}`, false, "bad", 1},
		{"bad reference", cogDoc("1:knowledge:9:0", bad), false, "bad", 1},
		{"param of the wrong type", cogDoc("1:knowledge:9:0", wrongType), false, "bad", 1},
		{"bad fingerprint", cogDoc("1:knowledge:9:0", fp), false, "bad", 1},
		{"too many", cogDoc("1:knowledge:9:0", many...), false, "bad", 1},
		{"bad cursor", cogDoc("../../etc"), false, "bad", 1},
		{"oversized", cogDoc("1:knowledge:9:0") + strings.Repeat(" ", cogAnswerCap), false, "too_big", 1},
		{"isError", cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), true, "is_error", 1},
		{"refused", `{"version": 1, "policy": "301.1", "error": "store_unavailable"}`, false, "refused", 1},
		{"no tool", "Unknown tool: cognition_candidates", true, "no_tool", 3},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			root, now := cogHook(t)
			cogKB(t, func(map[string]any) (string, bool) { return c.text, c.isError })
			prepare(promptEvent(root, "tidy the changelog"))
			f := scanFile(t, root)
			if f.Fails != c.fails || f.Cursor != "" || len(f.Candidates) != 0 || f.Status != c.status {
				t.Fatalf("file: %+v", f)
			}
			got := cogEvents(t, root, "cognition_scan")
			if len(got) != 1 || got[0]["status"] != c.status {
				t.Fatalf("events: %v", got)
			}
			if c.status == "no_tool" {
				*now += 16 * 60
				if cogDue(scanFile(t, root), *now) {
					t.Error("a server without the tool is asked again after 16 minutes")
				}
				*now += 44 * 60
				if !cogDue(scanFile(t, root), *now) {
					t.Error("not asked again after an hour")
				}
			}
		})
	}
}

func TestAServerThatRejectsTheToolByProtocolErrorHasNoTool(t *testing.T) {
	root, _ := cogHook(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg map[string]any
		json.NewDecoder(r.Body).Decode(&msg)
		w.Header().Set("Content-Type", "application/json")
		switch msg["method"] {
		case "initialize":
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"result": map[string]any{"protocolVersion": "2025-03-26", "capabilities": map[string]any{}}})
		case "tools/call":
			json.NewEncoder(w).Encode(map[string]any{"jsonrpc": "2.0", "id": msg["id"],
				"error": map[string]any{"code": -32602, "message": "Unknown tool: cognition_candidates"}})
		default:
			w.WriteHeader(http.StatusAccepted)
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("MCM_MCP_URL", srv.URL)
	prepare(promptEvent(root, "tidy the changelog"))
	if f := scanFile(t, root); f.Status != "no_tool" || f.Fails != 3 {
		t.Fatalf("file: %+v", f)
	}
}

func TestAServerThatNeverAnswersCostsTheBudgetAndNoMore(t *testing.T) {
	root, _ := cogHook(t)
	release := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-release:
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(func() { close(release); srv.Close() })
	t.Setenv("MCM_MCP_URL", srv.URL)
	t0 := time.Now()
	cognitionPrepare(promptEvent(root, "tidy the changelog"), root)
	// It came back while the server was still silent, so it gave up by itself; the event below says why.
	if d := time.Since(t0); d > hung || d < 600*time.Millisecond || cogBudget > time.Second {
		t.Fatalf("took %v with a budget of %v", d, cogBudget)
	}
	got := cogEvents(t, root, "cognition_scan")
	if len(got) != 1 || got[0]["status"] != "timeout" {
		t.Fatalf("events: %v", got)
	}
	if f := scanFile(t, root); f.Fails != 1 {
		t.Fatalf("file: %+v", f)
	}
}

func TestNoEndpointNoScanAndNoFile(t *testing.T) {
	root, _ := cogHook(t)
	cognitionPrepare(promptEvent(root, "tidy the changelog"), root)
	if _, err := os.Stat(cogScanPath(root)); err == nil {
		t.Error("a scan file with no server to ask")
	}
}

func TestABrokenScanFileAStaleReservationAndAClockGoingBackAreSurvived(t *testing.T) {
	root, now := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) {
		return cogDoc("1:knowledge:9:0", basisCand("aaaaaaaaaaaaaaaa")), false
	})
	os.MkdirAll(filepath.Dir(cogScanPath(root)), 0o755)
	writeFile(t, cogScanPath(root), `{"version": 1, "tried": "soon", [`)
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 1 {
		t.Fatalf("%d scans over a broken file", n)
	}
	f := scanFile(t, root)
	f.Tried = *now + 300
	saveScan(t, root, f)
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 1 {
		t.Fatalf("%d scans with the clock five minutes behind the stamp", n)
	}
	f.Tried = *now + 7200
	saveScan(t, root, f)
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 2 {
		t.Fatalf("%d scans with a stamp two hours ahead", n)
	}
	f = scanFile(t, root)
	f.Tried, f.At = *now-10, *now-3600
	saveScan(t, root, f)
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 2 {
		t.Fatalf("%d scans ten seconds into another's reservation", n)
	}
	*now += 15 * 60
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 3 {
		t.Fatalf("%d scans after the reservation ran out", n)
	}
}

func saveScan(t *testing.T, root string, f *cogScanFile) {
	t.Helper()
	raw, err := json.Marshal(f)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, cogScanPath(root), string(raw))
}

func TestCandidatesOfAnEarlierScanAreKeptUntilTheyExpire(t *testing.T) {
	root, now := cogHook(t)
	old := basisCand("aaaaaaaaaaaaaaaa")
	old["expires_at"] = time.Unix(int64(cogT0)+1200, 0).UTC().Format(time.RFC3339)
	fresh := basisCand("bbbbbbbbbbbbbbbb")
	reply := cogDoc("1:knowledge:9:0", old)
	cogKB(t, func(map[string]any) (string, bool) { return reply, false })
	prepare(promptEvent(root, "tidy the changelog"))
	reply = cogDoc("1:rule:3:0", fresh)
	*now += 15 * 60
	prepare(promptEvent(root, "tidy the changelog"))
	if f := scanFile(t, root); len(f.Candidates) != 2 {
		t.Fatalf("after the second scan: %+v", f.Candidates)
	}
	reply = cogDoc("1:rule:9:0")
	*now += 15 * 60
	prepare(promptEvent(root, "tidy the changelog"))
	if f := scanFile(t, root); len(f.Candidates) != 1 || f.Candidates[0].Fingerprint != "bbbbbbbbbbbbbbbb" {
		t.Fatalf("after the first one expired: %+v", f.Candidates)
	}
}

func fetched(root, kind string, id int, response any) map[string]any {
	return map[string]any{"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": root,
		"tool_name": "mcp__mcm-engine__get_entry", "tool_input": map[string]any{"entity_type": kind, "entry_id": id},
		"tool_response": response}
}

func watchedSent(t *testing.T, kb *cogServer) []string {
	t.Helper()
	calls := kb.calls()
	list, _ := calls[len(calls)-1]["watched"].([]any)
	var out []string
	for _, v := range list {
		out = append(out, v.(string))
	}
	return out
}

func TestWatchedAreEntriesFetchedAndLessonsShownNotSearchHits(t *testing.T) {
	root, now := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	prepare(fetched(root, "rule", 12, `{"result":"#12 [rule] Never frobnicate\n  hash=1"}`))
	prepare(fetched(root, "knowledge", 41, []any{map[string]any{"type": "text", "text": "#41 [knowledge] deploy plan"}}))
	prepare(fetched(root, "negative", 5, `{"result":"NOT_FOUND: negative 5"}`))
	prepare(fetched(root, "error", 6, nil))
	prepare(fetched(root, "plugin", 7, "#7 [plugin] x"))
	prepare(map[string]any{"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": root,
		"tool_name": "mcp__mcm-engine__search", "tool_input": map[string]any{"query": "frobnicate"},
		"tool_response": "[RULE #77] seen in a search\n[KNOWLEDGE/FINDING #78] also seen"})
	writeFile(t, statePath(root), `{"s1": {"last_reset_at": 1.0, "lessons_shown": {"rule:90": 3, "knowledge:91": 4, "plugin:x": 1}, "admit_shown": {"negative:92": 1}}}`)
	if n := len(kb.calls()); n != 0 {
		t.Fatalf("%d scans after a tool call", n)
	}
	prepare(promptEvent(root, "tidy the changelog"))
	got := watchedSent(t, kb)
	want := []string{"knowledge#41", "rule#12", "knowledge#91", "negative#92", "rule#90"}
	if strings.Join(got, " ") != strings.Join(want, " ") {
		t.Fatalf("watched %v, want %v", got, want)
	}
	l, _ := cogLoadLedger(cogLedgerPath(root))
	if l.Watched["rule#12"].Src != "fetch" || l.Watched["rule#90"].Src != "lesson" {
		t.Fatalf("sources: %+v", l.Watched)
	}
	*now += 31 * 24 * 3600
	prepare(fetched(root, "rule", 13, "#13 [rule] newer"))
	writeFile(t, statePath(root), `{}`)
	prepare(promptEvent(root, "tidy the changelog"))
	if got := watchedSent(t, kb); strings.Join(got, " ") != "rule#13" {
		t.Fatalf("after 31 days: %v", got)
	}
}

func TestWatchedIsCappedAtThirtyTwoNewestFirst(t *testing.T) {
	root, now := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	for i := 1; i <= 40; i++ {
		*now++
		id := 100 + i
		prepare(fetched(root, "rule", id, "#"+strconv.Itoa(id)+" [rule] title"))
	}
	prepare(promptEvent(root, "tidy the changelog"))
	got := watchedSent(t, kb)
	if len(got) != 32 || got[0] != "rule#140" || got[31] != "rule#109" {
		t.Fatalf("watched %d: %v", len(got), got)
	}
}

func TestTheProjectSentIsTheRootsNameOrTheOverride(t *testing.T) {
	root, now := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	deep := filepath.Join(root, "src", "pkg")
	if err := os.MkdirAll(deep, 0o755); err != nil {
		t.Fatal(err)
	}
	prepare(promptEvent(deep, "tidy the changelog"))
	t.Setenv("MCM_COGNITION_PROJECT", "  mcm-engine ")
	*now += 15 * 60
	prepare(promptEvent(deep, "tidy the changelog"))
	t.Setenv("MCM_COGNITION_PROJECT", strings.Repeat("é", 100))
	*now += 15 * 60
	prepare(promptEvent(deep, "tidy the changelog"))
	calls := kb.calls()
	if len(calls) != 3 {
		t.Fatalf("%d scans", len(calls))
	}
	want := []string{filepath.Base(root), "mcm-engine", strings.Repeat("é", 64)}
	got := cogEvents(t, root, "cognition_scan")
	for i, w := range want {
		if calls[i]["project"] != w || got[i]["project"] != w {
			t.Errorf("scan %d: sent %v, logged %v, want %q", i, calls[i]["project"], got[i]["project"], w)
		}
	}
	if !strings.Contains(kb.sent(), `"project":"`+filepath.Base(root)+`"`) {
		t.Error("the request body does not hold the root's name")
	}
}

func TestEveryProducerSuppressedForNoProjectIsItsOwnStatus(t *testing.T) {
	root, now := cogHook(t)
	suppressed := func(keep string) string {
		var doc map[string]any
		json.Unmarshal([]byte(cogDoc("1:negative:4:0")), &doc)
		for name, st := range doc["producers"].(map[string]any) {
			if name != keep {
				st.(map[string]any)["status"], st.(map[string]any)["reason"] = "suppressed", "no_project"
			}
		}
		raw, _ := json.Marshal(doc)
		return string(raw)
	}
	doc, one := suppressed(""), suppressed("exploration")
	reply := doc
	kb := cogKB(t, func(map[string]any) (string, bool) { return reply, false })
	prepare(promptEvent(root, "tidy the changelog"))
	f := scanFile(t, root)
	if f.Status != "no_project" || f.Fails != 0 || f.Cursor != "1:negative:4:0" {
		t.Fatalf("file: %+v", f)
	}
	if got := lastEvent(t, root, "cognition_scan"); got["status"] != "no_project" || got["fails"] != 0.0 {
		t.Fatalf("event: %v", got)
	}
	*now += 14 * 60
	prepare(promptEvent(root, "tidy the changelog"))
	*now += 60
	reply = one
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 2 {
		t.Fatalf("%d scans", n)
	}
	if got := lastEvent(t, root, "cognition_scan"); got["status"] != "empty" {
		t.Fatalf("one producer running: %v", got)
	}
}
