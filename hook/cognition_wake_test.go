package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

// woken runs the wake command and returns its exit code, stderr and stdout.
func woken(t *testing.T, ev map[string]any) (int, string, string) {
	t.Helper()
	old := os.Stderr
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stderr = w
	done := make(chan string, 1)
	go func() {
		b, _ := io.ReadAll(r)
		done <- string(b)
	}()
	code := 0
	was := preparedArg
	preparedArg = true
	out := captured(t, func() { code = runCognitionWake(event(ev)) })
	preparedArg = was
	w.Close()
	os.Stderr = old
	return code, <-done, out
}

func conflictCand(fp string) map[string]any {
	return cand("conflicting_evidence", "contradicts", "conflict.contradicts", fp, map[string]string{"a": "knowledge#7", "b": "negative#8"})
}

func successorCand(fp string) map[string]any {
	return cand("changed_basis", "successor", "basis.replaced", fp, map[string]string{"entry": "rule#12", "successor": "rule#31"})
}

func TestAChangedBasisUnderADecisionWakesOnce(t *testing.T) {
	root, now := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) {
		return cogDoc("1:knowledge:9:0", conflictCand(fpB), basisCand(fpA)), false
	})
	code, errText, out := woken(t, promptEvent(root, "tidy the changelog"))
	want := "[MCM observation " + cogNoticeID(fpA) + "] Decision knowledge#41 depended on rule#12. rule#12 was replaced by rule#31 on 12 December.\n"
	if code != 2 || errText != want || out != "" {
		t.Fatalf("exit %d, stderr %q, stdout %q", code, errText, out)
	}
	sc, op, no := lastEvent(t, root, "cognition_scan"), lastEvent(t, root, "cognition_opportunity"), lastEvent(t, root, "cognition_notice")
	if sc["cid"] != op["cid"] || no["cid"] != op["cid"] || op["decision"] != "eligible" || no["channel"] != "wake" || no["notice"] != cogNoticeID(fpA) {
		t.Fatalf("events: %v %v %v", sc, op, no)
	}
	if r := rejected(t, root); r["not_wake"] != 1.0 {
		t.Fatalf("rejected: %v", r)
	}
	l, _ := cogLoadLedger(cogLedgerPath(root))
	if _, said := l.Emitted[fpA]; !said || l.Sessions["s1"].N != 1 || len(l.Day) != 1 {
		t.Fatalf("ledger: %+v", l)
	}
	*now += 16 * 60
	code, errText, out = woken(t, promptEvent(root, "tidy the changelog"))
	if code != 0 || errText != "" || out != "" || len(kb.calls()) != 2 {
		t.Fatalf("second wake: exit %d, stderr %q, stdout %q, %d scans", code, errText, out, len(kb.calls()))
	}
	later(t, root, now, "s1")
	if got := say(t, root); !strings.Contains(got, cogNoticeID(fpB)) {
		t.Fatalf("the prompt after the wake said %q", got)
	}
	if n := len(cogEvents(t, root, "cognition_notice")); n != 2 {
		t.Fatalf("%d notices", n)
	}
}

func TestEveryOtherOutcomeOfAWakeIsSilent(t *testing.T) {
	both := func(map[string]any) (string, bool) {
		return cogDoc("1:knowledge:9:0", basisCand(fpA)), false
	}
	cases := []struct {
		name  string
		reply func(map[string]any) (string, bool)
		setup func(root string, ev map[string]any)
		scans int
		shown bool
	}{
		{"only other producers", func(map[string]any) (string, bool) {
			return cogDoc("1:knowledge:9:0", conflictCand(fpA), successorCand(fpB)), false
		}, nil, 1, true},
		{"empty scan", func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false }, nil, 1, false},
		{"failed scan", func(map[string]any) (string, bool) { return "boom", true }, nil, 1, false},
		{"scan not due", both, func(root string, _ map[string]any) { seedScan(t, root, basisCand(fpA)) }, 0, true},
		{"already said", both, func(root string, _ map[string]any) {
			l := newLedger()
			l.Emitted[fpA] = cogShown{At: cogT0 - 7200, ID: cogNoticeID(fpA)}
			cogSaveLedger(cogLedgerPath(root), l, cogT0-7200)
		}, 1, false},
		{"dismissed", both, func(root string, _ map[string]any) {
			l := newLedger()
			l.Dismissed[fpA] = cogT0 - 7200
			cogSaveLedger(cogLedgerPath(root), l, cogT0-7200)
		}, 1, false},
		{"inside the gap", both, func(root string, _ map[string]any) {
			l := newLedger()
			l.LastAt, l.Day = cogT0-600, []float64{cogT0 - 600}
			cogSaveLedger(cogLedgerPath(root), l, cogT0-600)
		}, 1, false},
		{"session cap", both, func(root string, _ map[string]any) {
			l := newLedger()
			l.Prompts, l.LastAt, l.LastPrompt = 20, cogT0-7200, 10
			l.Sessions["s1"] = &cogSession{N: 2, PromptAt: cogT0 - 60}
			cogSaveLedger(cogLedgerPath(root), l, cogT0-600)
		}, 1, false},
		{"day cap", both, func(root string, _ map[string]any) {
			l := newLedger()
			l.Prompts, l.LastAt, l.LastPrompt = 20, cogT0-7200, 10
			l.Day = []float64{cogT0 - 9000, cogT0 - 8000, cogT0 - 7500, cogT0 - 7200}
			cogSaveLedger(cogLedgerPath(root), l, cogT0-600)
		}, 1, false},
		{"subagent", both, func(_ string, ev map[string]any) { ev["agent_id"] = "a7" }, 0, false},
		{"not a prompt", both, func(_ string, ev map[string]any) { ev["hook_event_name"] = "PostToolUse" }, 0, false},
		{"no cwd", both, func(_ string, ev map[string]any) { delete(ev, "cwd") }, 0, false},
		{"off", both, func(string, map[string]any) { os.Setenv("MCM_COGNITION", "off") }, 0, false},
		{"invalid", both, func(string, map[string]any) { os.Setenv("MCM_COGNITION", "1") }, 0, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			root, now := cogHook(t)
			kb := cogKB(t, c.reply)
			ev := promptEvent(root, "tidy the changelog")
			if c.setup != nil {
				c.setup(root, ev)
			}
			code, errText, out := woken(t, ev)
			if code != 0 || errText != "" || out != "" {
				t.Fatalf("exit %d, stderr %q, stdout %q", code, errText, out)
			}
			if n := len(kb.calls()); n != c.scans {
				t.Fatalf("%d scans, want %d", n, c.scans)
			}
			if len(cogEvents(t, root, "cognition_notice")) != 0 {
				t.Fatal("a notice was logged")
			}
			if c.shown {
				t.Setenv("MCM_COGNITION", "live")
				*now += 5
				if say(t, root) == "" {
					t.Fatal("the candidate was lost to the prompt channel")
				}
			}
		})
	}
}

func TestAWakeNeedsThePreparedWord(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0", basisCand(fpA)), false })
	if code := runCognitionWake(event(promptEvent(root, "tidy the changelog"))); code != 0 || len(kb.calls()) != 0 {
		t.Fatalf("exit %d, %d scans", code, len(kb.calls()))
	}
}

func TestAWakeSpeaksOnlyOfWhatItsOwnScanFound(t *testing.T) {
	root, _ := cogHook(t)
	cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0"), false })
	seedScan(t, root, basisCand(fpA))
	f := scanFile(t, root)
	f.Tried = 0
	saveScan(t, root, f)
	if code, errText, _ := woken(t, promptEvent(root, "tidy the changelog")); code != 0 || errText != "" {
		t.Fatalf("exit %d, stderr %q", code, errText)
	}
	if got := say(t, root); !strings.Contains(got, cogNoticeID(fpA)) {
		t.Fatalf("the prompt said %q", got)
	}
}

func TestTheWakeAndThePrepareOfOnePromptScanOnce(t *testing.T) {
	root, _ := cogHook(t)
	kb := cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0", conflictCand(fpB)), false })
	woken(t, promptEvent(root, "tidy the changelog"))
	prepare(promptEvent(root, "tidy the changelog"))
	if n := len(kb.calls()); n != 1 {
		t.Fatalf("%d scans, wake first", n)
	}
	root, _ = cogHook(t)
	kb = cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0", basisCand(fpA)), false })
	prepare(promptEvent(root, "tidy the changelog"))
	if code, _, _ := woken(t, promptEvent(root, "tidy the changelog")); code != 0 || len(kb.calls()) != 1 {
		t.Fatalf("exit %d, %d scans, prepare first", code, len(kb.calls()))
	}
}

func TestAWakeAgainstAServerThatNeverAnswersEndsInItsBudget(t *testing.T) {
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
	code, errText, _ := woken(t, promptEvent(root, "tidy the changelog"))
	// It came back while the server was still silent, so it gave up by itself.
	if d := time.Since(t0); code != 0 || errText != "" || d > hung || cogBudget > time.Second {
		t.Fatalf("exit %d, stderr %q, took %v with a budget of %v", code, errText, d, cogBudget)
	}
}

func TestAWakeThatCannotWriteItsLedgerSaysNothing(t *testing.T) {
	root, _ := cogHook(t)
	cogKB(t, func(map[string]any) (string, bool) { return cogDoc("1:knowledge:9:0", basisCand(fpA)), false })
	real := cogWrite
	cogWrite = func(path string, raw []byte) bool {
		return !strings.HasSuffix(path, "mcm-cognition.json") && real(path, raw)
	}
	code, errText, _ := woken(t, promptEvent(root, "tidy the changelog"))
	cogWrite = real
	if code != 0 || errText != "" {
		t.Fatalf("exit %d, stderr %q", code, errText)
	}
	if got := say(t, root); !strings.Contains(got, cogNoticeID(fpA)) {
		t.Fatalf("the prompt after said %q", got)
	}
}
