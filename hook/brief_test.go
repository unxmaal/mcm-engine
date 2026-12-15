package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const (
	slugRule = "[RULE #21] Slug helpers keep unicode letters: slugify must not drop accents (conventions)\n" +
		"  Fix: normalise with NFKC, never encode to ascii.\n  Match: slug slugify unicode"
	tierRule = "[RULE #22] The tier key is optional in plan rows; read it with .get (data)\n" +
		"  Fix: row.get('tier', 'free').\n  Match: tier plan KeyError"
	startupSHA = "0fa4979ef02068813f1f94ea908d788c23442ba05634aca20845238ca06a2c66"
	compactSHA = "3266dd3bcd68cf37f96791e1377befa528a2a68c7c6fff8b91b511bf5741ef47"
	compactLen = 1353
)

func aFailure(at int64, cmd, text string) picFailure {
	return picFailure{Sig: "test:pytest " + cmd, Cmd: "uv run pytest " + cmd + " -q", Text: text, Tests: true, At: at}
}

func parentPicture(t *testing.T, root, session string, edit func(p *picture)) {
	t.Helper()
	p := newPicture()
	p.Ask, p.Phase, p.Calls = "make slugify keep the tier key for plan rows", "debug", 30
	p.Files = []picFile{{Path: "/p/src/slug.py", Edits: 2}, {Path: "/p/tests/test_slug.py"}}
	if edit != nil {
		edit(p)
	}
	savePicture(picturePath(root, session), p)
}

func parentCandidates(t *testing.T, root, session string, texts ...string) {
	t.Helper()
	c := cands(texts...)
	c.Ask = "make slugify keep the tier key for plan rows"
	saveCandidates(candPath(root, session), c)
}

func subStart(root, session string) []byte {
	return event(map[string]any{"hook_event_name": "SubagentStart", "session_id": session, "cwd": root,
		"agent_id": "a1", "agent_type": "general-purpose"})
}

func briefOf(t *testing.T, out string) string {
	t.Helper()
	if out == "" {
		return ""
	}
	var got struct {
		H struct {
			Name string `json:"hookEventName"`
			Text string `json:"additionalContext"`
		} `json:"hookSpecificOutput"`
	}
	if err := json.Unmarshal([]byte(out), &got); err != nil || got.H.Name != "SubagentStart" {
		t.Fatalf("not a SubagentStart answer: %q", out)
	}
	return got.H.Text
}

func hookEvent(t *testing.T, root, action string) map[string]any {
	t.Helper()
	raw, _ := os.ReadFile(eventsPath(root))
	var last map[string]any
	for _, line := range strings.Split(string(raw), "\n") {
		var rec map[string]any
		if json.Unmarshal([]byte(line), &rec) == nil && rec["action"] == action {
			last = rec
		}
	}
	return last
}

func full(p *picture) {
	p.Open = []picFailure{aFailure(20, "tests/test_old.py", "FAILED tests/test_old.py::test_a - ValueError: old"),
		aFailure(28, "tests/test_slug.py", "FAILED tests/test_slug.py::test_x - KeyError: 'tier'\nE   KeyError")}
	stored := aFix(12)
	stored.Stored = true
	p.Fixes = []picFix{stored, aFix(25)}
}

func TestTheBriefCarriesOpenFailuresAnUnstoredFixAndTheTopEntries(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	parentPicture(t, root, "s1", full)
	parentCandidates(t, root, "s1", dockerRule+"\n"+slugRule, tierRule, jsonNote)
	text := briefOf(t, captured(t, func() { runSubagentStart(subStart(root, "s1")) }))
	lines := strings.Split(text, "\n")
	if lines[0] != "[mcm-engine] From the parent session:" {
		t.Fatalf("header: %q", text)
	}
	newer, older := strings.Index(text, "tests/test_slug.py -q"), strings.Index(text, "tests/test_old.py -q")
	if newer < 0 || older < 0 || newer > older || !strings.Contains(text, "KeyError: 'tier'") {
		t.Errorf("open failures, newest first, with their error text:\n%s", text)
	}
	if strings.Count(text, "Fixed, not stored") != 1 || !strings.Contains(text, "a.py, b.py") {
		t.Errorf("one unstored fix with its files:\n%s", text)
	}
	if !strings.Contains(text, "- RULE #22: The tier key is optional in plan rows; read it with .get (get_entry('rule', 22))") ||
		!strings.Contains(text, "- RULE #21: ") || strings.Contains(text, "RULE #7") {
		t.Errorf("entries that fit the ask, in the lessons form:\n%s", text)
	}
	if strings.Contains(text, "make slugify keep") {
		t.Errorf("the brief repeats the ask:\n%s", text)
	}
	ev := hookEvent(t, root, "subagent_brief")
	if ev == nil || ev["status"] != "injected" || ev["agent_type"] != "general-purpose" || ev["failures"] != float64(2) ||
		ev["fixes"] != float64(1) || ev["entries"] != float64(2) || ev["bytes"] != float64(len(text)) {
		t.Errorf("event: %v", ev)
	}
	for k, v := range ev {
		if s, _ := v.(string); strings.Contains(s, "slugify") {
			t.Errorf("the event carries text in %s: %q", k, s)
		}
	}
}

func TestTheBriefKeepsToItsLimitsPerKind(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	var texts []string
	parentPicture(t, root, "s1", func(p *picture) {
		for i := int64(0); i < 5; i++ {
			p.Open = append(p.Open, aFailure(20+i, "tests/test_"+string(rune('a'+i))+".py", "FAILED x"))
			p.Fixes = append(p.Fixes, aFix(10+i))
			texts = append(texts, strings.ReplaceAll(tierRule, "#22", "#4"+string(rune('0'+i))))
		}
	})
	parentCandidates(t, root, "s1", texts...)
	text := briefOf(t, captured(t, func() { runSubagentStart(subStart(root, "s1")) }))
	if f, x, e := strings.Count(text, "Still failing"), strings.Count(text, "Fixed, not stored"), strings.Count(text, "get_entry("); f != 3 || x != 2 || e != 3 {
		t.Errorf("%d failures, %d fixes, %d entries:\n%s", f, x, e, text)
	}
	if strings.Contains(text, "Still failing: \x60uv run pytest tests/test_a.py") || !strings.Contains(text, "tests/test_e.py") {
		t.Errorf("kept the oldest failures:\n%s", text)
	}
}

func TestNoPictureAnEmptyPictureOrAnUnpreparedHookIsSilence(t *testing.T) {
	root := project(t)
	say := func(session string) string { return captured(t, func() { runSubagentStart(subStart(root, session)) }) }
	why := func() any { return hookEvent(t, root, "subagent_brief")["reason"] }
	t.Setenv("MCM_PREPARED", "1")
	if out := say("nobody"); out != "" || why() != "no_picture" {
		t.Errorf("no picture: %q %v", out, why())
	}
	if _, err := os.Stat(picturePath(root, "nobody")); err == nil {
		t.Error("a picture was made for a session that had none")
	}
	parentPicture(t, root, "s1", nil)
	if out := say("s1"); out != "" || why() != "empty" {
		t.Errorf("empty picture: %q %v", out, why())
	}
	parentPicture(t, root, "s1", full)
	t.Setenv("MCM_PREPARED", "")
	if out := say("s1"); out != "" || why() != "not_prepared" {
		t.Errorf("unprepared: %q %v", out, why())
	}
	if ev := hookEvent(t, root, "subagent_brief"); ev["status"] != "none" || ev["agent_type"] != "general-purpose" {
		t.Errorf("event: %v", ev)
	}
	if runSubagentStart([]byte("not json")) != 0 || runSubagentStart(event(map[string]any{"cwd": 5, "session_id": "s1"})) != 0 {
		t.Error("a bad event did not exit 0")
	}
}

func TestTheBriefIsCutAtALineBoundaryUnderItsByteCap(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	long := strings.Repeat("x", 150)
	var texts []string
	parentPicture(t, root, "s1", func(p *picture) {
		for i := int64(0); i < 3; i++ {
			p.Open = append(p.Open, aFailure(20+i, "tests/"+long+".py", "FAILED "+long))
			f := aFix(10 + i)
			f.Cmd, f.Text = "uv run pytest "+long, "FAILED "+long+long
			p.Fixes = append(p.Fixes, f)
			texts = append(texts, "[RULE #5"+string(rune('0'+i))+"] The tier key "+long+" (data)\n  tier plan slugify rows")
		}
	})
	parentCandidates(t, root, "s1", texts...)
	text := briefOf(t, captured(t, func() { runSubagentStart(subStart(root, "s1")) }))
	if len(text) > briefMaxBytes || len(text) < briefMaxBytes/2 {
		t.Fatalf("%d bytes", len(text))
	}
	for _, line := range strings.Split(text, "\n")[1:] {
		whole := strings.HasSuffix(line, "x") || strings.HasSuffix(line, "b.py") || strings.HasSuffix(line, ")")
		if !strings.HasPrefix(line, "- ") || !whole {
			t.Errorf("a cut line: %q", line)
		}
	}
	if strings.Count(text, "get_entry(") == 3 {
		t.Errorf("nothing was dropped:\n%s", text)
	}
}

func TestTheEntriesOfABriefAreTheSameEveryTime(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	parentPicture(t, root, "s1", nil)
	var texts []string
	for i := 0; i < 6; i++ {
		texts = append(texts, strings.ReplaceAll(tierRule, "#22", "#6"+string(rune('0'+i))))
	}
	parentCandidates(t, root, "s1", append(texts, slugRule, dockerRule)...)
	first := briefOf(t, captured(t, func() { runSubagentStart(subStart(root, "s1")) }))
	if !strings.Contains(first, "RULE #60") || !strings.Contains(first, "RULE #61") || !strings.Contains(first, "RULE #62") {
		t.Fatalf("ties are not broken by the order found:\n%s", first)
	}
	for i := 0; i < 20; i++ {
		if again := briefOf(t, captured(t, func() { runSubagentStart(subStart(root, "s1")) })); again != first {
			t.Fatalf("run %d differs:\n%s\n%s", i, first, again)
		}
	}
}

func TestACorruptPictureOrCandidatesFileIsSilence(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	parentPicture(t, root, "s1", nil)
	if err := os.WriteFile(candPath(root, "s1"), []byte(`{"version":1,"texts":["[RULE #2`), 0o644); err != nil {
		t.Fatal(err)
	}
	if out := captured(t, func() { runSubagentStart(subStart(root, "s1")) }); out != "" {
		t.Errorf("corrupt candidates: %q", out)
	}
	parentPicture(t, root, "s1", full)
	text := briefOf(t, captured(t, func() { runSubagentStart(subStart(root, "s1")) }))
	if !strings.Contains(text, "Still failing") || strings.Contains(text, "get_entry(") {
		t.Errorf("corrupt candidates beside a good picture:\n%s", text)
	}
	parentCandidates(t, root, "s1", tierRule)
	if err := os.WriteFile(picturePath(root, "s1"), []byte(`{"version":7,"open":[{"sig":"te`), 0o644); err != nil {
		t.Fatal(err)
	}
	if out := captured(t, func() { runSubagentStart(subStart(root, "s1")) }); out != "" {
		t.Errorf("corrupt picture: %q", out)
	}
}

func TestTheBriefReadsWhatTheParentTranscriptHasSinceThePictureWasMade(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	transcript := filepath.Join(root, "s1.jsonl")
	lines := []string{
		`{"type":"user","message":{"content":"get the deploy check green"}}`,
		`{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t1","name":"Bash","input":{"command":"sh tools/deploy-check.sh"}}]}}`,
		`{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1","is_error":true,"content":"Exit code 1\nFAILED deploy check: max_part_mb must be 48"}]}}`,
	}
	if err := os.WriteFile(transcript, []byte(lines[0]+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	ev := map[string]any{"hook_event_name": "SubagentStart", "session_id": "s1", "cwd": root, "agent_id": "a1",
		"agent_type": "Explore", "transcript_path": transcript}
	if out := captured(t, func() { runSubagentStart(event(ev)) }); out != "" {
		t.Fatalf("made a picture where there was none: %q", out)
	}
	updatePicture(transcript, picturePath(root, "s1"))
	if err := os.WriteFile(transcript, []byte(strings.Join(lines, "\n")+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	text := briefOf(t, captured(t, func() { runSubagentStart(event(ev)) }))
	if !strings.Contains(text, "sh tools/deploy-check.sh") || !strings.Contains(text, "max_part_mb must be 48") {
		t.Errorf("the failure after the last update is missing:\n%s", text)
	}
	side := filepath.Join(root, "s1", "subagents", "agent-a1.jsonl")
	if os.MkdirAll(filepath.Dir(side), 0o755) != nil || os.WriteFile(side, []byte(strings.Repeat(lines[1]+"\n"+lines[2]+"\n", 40)), 0o644) != nil {
		t.Fatal("could not write the subagent transcript")
	}
	ev["transcript_path"] = side
	before, _ := os.ReadFile(picturePath(root, "s1"))
	captured(t, func() { runSubagentStart(event(ev)) })
	if after, _ := os.ReadFile(picturePath(root, "s1")); string(after) != string(before) {
		t.Error("a subagent's transcript was fed to the parent's picture")
	}
}

func sessionStart(root, source, transcript string) []byte {
	ev := map[string]any{"hook_event_name": "SessionStart", "session_id": "s1", "cwd": root, "source": source}
	if transcript != "" {
		ev["transcript_path"] = transcript
	}
	return event(ev)
}

func sha(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func TestEverySessionStartButAPreparedCompactPrintsWhatItDid(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	parentPicture(t, root, "s1", full)
	for _, mode := range []string{"", "1"} {
		t.Setenv("MCM_PREPARED", mode)
		for _, source := range []string{"startup", "resume", "clear", "fork", ""} {
			if got := sha(captured(t, func() { runSessionStart(sessionStart(root, source, "")) })); got != startupSHA {
				t.Errorf("prepared=%q source=%q changed: %s", mode, source, got)
			}
		}
	}
	t.Setenv("MCM_PREPARED", "")
	if got := sha(captured(t, func() { runSessionStart(sessionStart(root, "compact", "")) })); got != compactSHA {
		t.Errorf("an unprepared compact changed: %s", got)
	}
	if hookEvent(t, root, "compact_picture") != nil {
		t.Error("an unprepared session-start logged a picture")
	}
}

func compactContext(t *testing.T, out string) (string, string) {
	t.Helper()
	var got struct {
		H struct {
			Name string `json:"hookEventName"`
			Text string `json:"additionalContext"`
		} `json:"hookSpecificOutput"`
	}
	if err := json.Unmarshal([]byte(out), &got); err != nil || got.H.Name != "SessionStart" {
		t.Fatalf("not a SessionStart answer: %q", out)
	}
	old := compactDirective + "\n\n" + voiceExemplar
	if !strings.HasPrefix(got.H.Text, old) {
		t.Fatalf("what it printed before is gone: %q", got.H.Text)
	}
	return old, strings.TrimPrefix(got.H.Text, old)
}

func TestAPreparedCompactAddsThePicture(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_PREPARED", "1")
	out := captured(t, func() { runSessionStart(sessionStart(root, "compact", "")) })
	if sha(out) != compactSHA || len(out) != compactLen || hookEvent(t, root, "compact_picture")["reason"] != "no_picture" {
		t.Errorf("no picture: %q", out)
	}
	parentPicture(t, root, "s1", func(p *picture) { p.Ask, p.Files = "", nil })
	if out := captured(t, func() { runSessionStart(sessionStart(root, "compact", "")) }); sha(out) != compactSHA ||
		hookEvent(t, root, "compact_picture")["reason"] != "empty" {
		t.Errorf("empty picture: %q", out)
	}
	parentPicture(t, root, "s1", func(p *picture) {
		full(p)
		for i := 0; i < 12; i++ {
			p.Files = append(p.Files, picFile{Path: "/p/src/f" + string(rune('a'+i)) + ".py"})
		}
	})
	_, added := compactContext(t, captured(t, func() { runSessionStart(sessionStart(root, "compact", "")) }))
	for _, want := range []string{"\n\n[mcm-engine] Where this session stood before the compaction", "- Ask: make slugify keep the tier key for plan rows",
		"- Phase: debug", "- Still failing: `uv run pytest tests/test_slug.py -q`", "KeyError: 'tier'", "- Fixed, not stored: ",
		"- File: /p/src/slug.py (2 edits)", "- File: /p/tests/test_slug.py"} {
		if !strings.Contains(added, want) {
			t.Errorf("lacks %q:\n%s", want, added)
		}
	}
	if n := strings.Count(added, "- File: "); n != 8 {
		t.Errorf("%d files", n)
	}
	if len(added) > compactMaxBytes+2 {
		t.Errorf("%d bytes added", len(added))
	}
	ev := hookEvent(t, root, "compact_picture")
	if ev["status"] != "injected" || ev["failures"] != float64(2) || ev["fixes"] != float64(1) || ev["files"] != float64(8) ||
		ev["ask"] != float64(1) || ev["bytes"] != float64(len(added)-2) {
		t.Errorf("event: %v", ev)
	}
}

func TestAPreparedCompactReadsTheTranscriptFirst(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_PREPARED", "1")
	transcript := filepath.Join(root, "s1.jsonl")
	body := `{"type":"user","message":{"content":"get the deploy check green"}}` + "\n" +
		`{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t1","name":"Bash","input":{"command":"sh tools/deploy-check.sh"}}]}}` + "\n" +
		`{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1","is_error":true,"content":"Exit code 1\nFAILED deploy check: max_part_mb must be 48"}]}}` + "\n"
	if err := os.WriteFile(transcript, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	_, added := compactContext(t, captured(t, func() { runSessionStart(sessionStart(root, "compact", transcript)) }))
	if !strings.Contains(added, "- Ask: get the deploy check green") || !strings.Contains(added, "sh tools/deploy-check.sh") ||
		!strings.Contains(added, "max_part_mb must be 48") {
		t.Errorf("the transcript's failure is missing:\n%s", added)
	}
	if p := loadPicture(picturePath(root, "s1")); p.Offset != int64(len(body)) {
		t.Errorf("the picture stopped at %d of %d", p.Offset, len(body))
	}
}

func TestTheCompactPictureIsCutAtALineBoundary(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_PREPARED", "1")
	long := strings.Repeat("y", 150)
	parentPicture(t, root, "s1", func(p *picture) {
		for i := int64(0); i < 3; i++ {
			p.Open = append(p.Open, aFailure(20+i, "tests/"+long+".py", "FAILED "+long))
			f := aFix(10 + i)
			f.Cmd, f.Text = "uv run pytest "+long, "FAILED "+long+long
			p.Fixes = append(p.Fixes, f)
		}
		for i := 0; i < 8; i++ {
			p.Files = append(p.Files, picFile{Path: "/p/" + long + long + string(rune('a'+i)) + ".py"})
		}
	})
	_, added := compactContext(t, captured(t, func() { runSessionStart(sessionStart(root, "compact", "")) }))
	if len(added) > compactMaxBytes+2 || len(added) < compactMaxBytes/2 {
		t.Fatalf("%d bytes", len(added))
	}
	lines := strings.Split(strings.TrimPrefix(added, "\n\n"), "\n")
	for _, line := range lines[1:] {
		if !strings.HasPrefix(line, "- ") {
			t.Errorf("a cut line: %q", line)
		}
	}
	if last := lines[len(lines)-1]; !strings.HasSuffix(last, ".py") && !strings.HasSuffix(last, "edits)") {
		t.Errorf("the last line is cut: %q", last)
	}
}
