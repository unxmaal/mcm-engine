package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func sideLines(parts ...string) string {
	var out []string
	for _, line := range strings.Split(strings.TrimSpace(strings.Join(parts, "")), "\n") {
		out = append(out, `{"isSidechain":true,`+line[1:])
	}
	return strings.Join(out, "\n") + "\n"
}

func subagentRun(t *testing.T, root string, parts ...string) (parent, sub string) {
	t.Helper()
	parent = filepath.Join(root, "t", "s1.jsonl")
	sub = filepath.Join(root, "t", "s1", "subagents", "agent-a1.jsonl")
	if err := os.MkdirAll(filepath.Dir(sub), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(parent, []byte(tAsk("build it")), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(sub, []byte(sideLines(parts...)), 0o644); err != nil {
		t.Fatal(err)
	}
	return parent, sub
}

func idle(n int) string {
	var out string
	for i := 0; i < n; i++ {
		id := "r" + string(rune('a'+i))
		out += tUse(id, "Read", map[string]any{"file_path": "/p/x.py"}) + tRes(id, "x", false)
	}
	return out
}

func subTool(root, parent string) []byte {
	return event(map[string]any{"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": root, "agent_id": "a1",
		"agent_type": "general-purpose", "transcript_path": parent, "tool_name": "Read",
		"tool_input": map[string]any{"file_path": filepath.Join(root, "x.py")}})
}

func TestASubagentIsNotHandedItsParentsFix(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, _ := subagentRun(t, root, idle(2))
	pictureWith(t, root, 40, aFix(10))
	if out := captured(t, func() { runPreToolUse(subTool(root, parent)) }); strings.Contains(out, "KeyError") {
		t.Errorf("a subagent was handed the parent's fix: %q", out)
	}
	out := captured(t, func() {
		runPreToolUse(preTool(root, "Read", map[string]any{"file_path": filepath.Join(root, "x.py")}))
	})
	if !strings.Contains(out, "KeyError") {
		t.Errorf("the parent lost its own draft: %q", out)
	}
}

func TestASubagentIsHandedItsOwnFixOnce(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, _ := subagentRun(t, root, redA, editA, greenA, idle(fixDraftAfter))
	runPrepare(event(map[string]any{"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": root, "agent_id": "a1",
		"transcript_path": parent, "tool_name": "Read"}))
	out := captured(t, func() { runPreToolUse(subTool(root, parent)) })
	if !strings.Contains(out, "KeyError") || !strings.Contains(out, "add_rule") {
		t.Fatalf("no draft for the subagent's own fix: %q", out)
	}
	if again := captured(t, func() { runPreToolUse(subTool(root, parent)) }); strings.Contains(again, "KeyError") {
		t.Errorf("drafted twice: %q", again)
	}
	mine := captured(t, func() {
		runPreToolUse(preTool(root, "Read", map[string]any{"file_path": filepath.Join(root, "x.py")}))
	})
	if strings.Contains(mine, "KeyError") {
		t.Errorf("the parent was handed the subagent's fix on its own call: %q", mine)
	}
	if p := loadPicture(picturePath(root, "s1")); len(p.Fixes) != 0 || p.Ask != "build it" {
		t.Errorf("subagent records reached the parent's picture: ask %q fixes %+v", p.Ask, p.Fixes)
	}
}

func TestASubagentThatStoredGetsNoDraft(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, _ := subagentRun(t, root, redA, editA, greenA, kb("k", "add_rule"), idle(fixDraftAfter))
	runPrepare(event(map[string]any{"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": root, "agent_id": "a1",
		"transcript_path": parent, "tool_name": "Read"}))
	if out := captured(t, func() { runPreToolUse(subTool(root, parent)) }); strings.Contains(out, "KeyError") {
		t.Errorf("a stored fix was drafted: %q", out)
	}
}

func TestTheSubagentTranscriptIsFoundFromEitherPath(t *testing.T) {
	sub := filepath.FromSlash("/h/p/s1/subagents/agent-a1.jsonl")
	for name, ev := range map[string]map[string]any{
		"parent path": {"agent_id": "a1", "transcript_path": filepath.FromSlash("/h/p/s1.jsonl")},
		"own path":    {"agent_id": "a1", "transcript_path": sub},
		"stop field":  {"agent_id": "a1", "transcript_path": filepath.FromSlash("/h/p/s1.jsonl"), "agent_transcript_path": sub},
	} {
		if got := agentTranscript(ev); got != sub {
			t.Errorf("%s: %q", name, got)
		}
	}
	if got := agentTranscript(map[string]any{"agent_id": "../x", "transcript_path": "/h/p/s1.jsonl"}); got != "" {
		t.Errorf("an agent id with a path in it was followed: %q", got)
	}
	if got := agentTranscript(map[string]any{"transcript_path": "/h/p/s1.jsonl"}); got != "" {
		t.Errorf("a main-thread event has a subagent transcript: %q", got)
	}
}

func TestFixReplayReadsASubagentTranscript(t *testing.T) {
	root := project(t)
	_, sub := subagentRun(t, root, redA, editA, greenA)
	out := captured(t, func() { debugFixes(event(map[string]any{"transcript_path": sub})) })
	var got struct {
		Fixes []map[string]any `json:"fixes"`
	}
	if json.Unmarshal([]byte(out), &got) != nil || len(got.Fixes) != 1 {
		t.Errorf("replay of a subagent transcript: %q", out)
	}
}

func subStop(root, parent, sub string, active bool) []byte {
	return event(map[string]any{"hook_event_name": "SubagentStop", "session_id": "s1", "cwd": root, "agent_id": "a1",
		"agent_type": "general-purpose", "transcript_path": parent, "agent_transcript_path": sub, "stop_hook_active": active})
}

func parentRead(t *testing.T, root string) string {
	t.Helper()
	return captured(t, func() {
		runPreToolUse(preTool(root, "Read", map[string]any{"file_path": filepath.Join(root, "x.py")}))
	})
}

func parentStop(t *testing.T, root string) string {
	t.Helper()
	return captured(t, func() { runStop(stopEvent(root, false)) })
}

func TestSubagentStopDraftsItsUnstoredFixOnceThenHandsItToTheParent(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	out := captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) })
	if !strings.Contains(out, `"block"`) || !strings.Contains(out, "KeyError") {
		t.Fatalf("no draft at the subagent's stop: %q", out)
	}
	if again := captured(t, func() { runSubagentStop(subStop(root, parent, sub, true)) }); again != "" {
		t.Errorf("the subagent was held twice: %q", again)
	}
	if inside := captured(t, func() { runPreToolUse(subTool(root, parent)) }); strings.Contains(inside, "subagent") {
		t.Errorf("a subagent was handed a hand-over: %q", inside)
	}
	if call := parentRead(t, root); strings.Contains(call, "KeyError") || strings.Contains(call, "subagent") {
		t.Errorf("a tool call of the parent carried a hand-over: %q", call)
	}
	got := parentStop(t, root)
	if !strings.Contains(got, "KeyError") || !strings.Contains(got, "A subagent (general-purpose) made a fix and did not store it.") {
		t.Fatalf("the parent was not handed the subagent's fix: %q", got)
	}
	if twice := parentStop(t, root) + parentRead(t, root); strings.Contains(twice, "KeyError") {
		t.Errorf("handed over twice: %q", twice)
	}
	log, _ := os.ReadFile(eventsPath(root))
	for _, want := range []string{`"at":"subagent_stop"`, `"at":"handover"`, `"agent_type":"general-purpose"`} {
		if !strings.Contains(string(log), want) {
			t.Errorf("events lack %s:\n%s", want, log)
		}
	}
}

func TestASubagentThatStoresAfterTheDraftHandsNothingOver(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) })
	f, err := os.OpenFile(sub, os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		t.Fatal(err)
	}
	f.WriteString(sideLines(kb("k", "add_rule")))
	f.Close()
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, true)) })
	if got := parentStop(t, root); strings.Contains(got, "KeyError") {
		t.Errorf("a stored fix was handed over: %q", got)
	}
}

func TestSubagentStopSaysNothingWithoutAFixOrWithoutPreparedMode(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_PREPARED", "1")
	parent, sub := subagentRun(t, root, idle(3))
	if out := captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) }); out != "" {
		t.Errorf("spoke with no fix: %q", out)
	}
	t.Setenv("MCM_PREPARED", "")
	parent, sub = subagentRun(t, root, redA, editA, greenA)
	if out := captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) }); out != "" {
		t.Errorf("spoke without prepared mode: %q", out)
	}
	if runSubagentStop([]byte("not json")) != 0 {
		t.Error("bad input is not a quiet no-op")
	}
}

func TestTheParentsStopHandsOverASubagentFixWhenNoToolCallFollows(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, true)) })
	out := captured(t, func() { runStop(stopEvent(root, false)) })
	if !strings.Contains(out, `"block"`) || !strings.Contains(out, "subagent") || !strings.Contains(out, "KeyError") {
		t.Fatalf("stop did not hand over: %q", out)
	}
	if again := captured(t, func() { runStop(stopEvent(root, false)) }); again != "" {
		t.Errorf("handed over twice at stop: %q", again)
	}
}

func TestAHeldSubagentThatThenStoresIsNotHandedOverLater(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) })
	f, err := os.OpenFile(sub, os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		t.Fatal(err)
	}
	f.WriteString(sideLines(kb("k", "add_rule")))
	f.Close()
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, true)) })
	if got := parentStop(t, root); strings.Contains(got, "KeyError") {
		t.Errorf("a fix stored after the hold was handed over: %q", got)
	}
}

func TestTheParentsStopDoesNotWaitForAHeldSubagent(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) })
	if out := captured(t, func() { runStop(stopEvent(root, false)) }); !strings.Contains(out, "KeyError") {
		t.Errorf("the parent's stop missed a subagent fix: %q", out)
	}
}

func manyHandovers(t *testing.T, root string, n int) {
	t.Helper()
	path := handoverPath(root, "s1")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < n; i++ {
		f := picFix{Sig: "sig", Cmd: "cmd-" + strconv.Itoa(i) + "-end", Text: "KeyError", At: int64(i + 1)}
		appendEvent(path, map[string]any{"key": "a" + strconv.Itoa(i) + " " + fixKey(f), "agent_type": "general-purpose",
			"ts": 1, "final": true, "fix": f})
	}
}

func TestSeveralHandoversComeAsOneNoteAtTheEndOfTheTurn(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	subagentRun(t, root, idle(1))
	manyHandovers(t, root, 3)
	if call := parentRead(t, root); strings.Contains(call, "cmd-") {
		t.Fatalf("a tool call of the parent carried a hand-over: %q", call)
	}
	out := parentStop(t, root)
	for _, want := range []string{`"block"`, "Subagents made 3 fixes and did not store them.", "cmd-0-end", "cmd-1-end", "cmd-2-end", "general-purpose", "add_rule"} {
		if !strings.Contains(out, want) {
			t.Errorf("the note lacks %q: %q", want, out)
		}
	}
	if strings.Contains(out, "more") {
		t.Errorf("three fit, yet the note says more: %q", out)
	}
	if again := parentStop(t, root); again != "" {
		t.Errorf("handed over twice: %q", again)
	}
	log, _ := os.ReadFile(eventsPath(root))
	if strings.Count(string(log), `"at":"handover"`) != 1 || !strings.Contains(string(log), `"fixes":3`) {
		t.Errorf("events:\n%s", log)
	}
}

func TestManyHandoversAreOneShortNoteAndThenNoMore(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	subagentRun(t, root, idle(1))
	own := []any{"1 mine", "2 mine", "3 mine"}
	sp := statePath(root)
	writeState(sp, map[string]any{"s1": map[string]any{"builtin_calls": int64(0), "last_reset_at": nowEpoch(),
		"first_seen_at": nowISO(), "fix_shown": own}}, "s1")
	manyHandovers(t, root, 40)
	out := parentStop(t, root)
	if n := strings.Count(out, "cmd-"); n != handoverLines {
		t.Errorf("the note lists %d fixes, want %d: %q", n, handoverLines, out)
	}
	if !strings.Contains(out, "Subagents made 32 fixes") || !strings.Contains(out, "and 27 more") {
		t.Errorf("the note does not count what it left out: %q", out)
	}
	if len(out) > 2600 {
		t.Errorf("the note is %d bytes", len(out))
	}
	for i := 0; i < 5; i++ {
		if again := parentStop(t, root) + parentRead(t, root); strings.Contains(again, "cmd-") {
			t.Fatalf("a hand-over came back: %q", again)
		}
	}
	state := readState(sp)
	s, _ := state["s1"].(map[string]any)
	if kept, _ := s["fix_shown"].([]any); len(kept) != len(own) {
		t.Errorf("hand-overs crowded the session's own shown list: %v", kept)
	}
}

func TestAHandoverShownByTheOldListIsNotShownAgainWhenTheListMovesOn(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	subagentRun(t, root, idle(1))
	manyHandovers(t, root, 3)
	var old []any
	for _, h := range readHandovers(handoverPath(root, "s1")) {
		old = append(old, handoverShown(h))
	}
	sp := statePath(root)
	entry := map[string]any{"builtin_calls": int64(0), "last_reset_at": nowEpoch(), "first_seen_at": nowISO(), "fix_shown": old}
	writeState(sp, map[string]any{"s1": entry}, "s1")
	if out := parentStop(t, root); strings.Contains(out, "cmd-") {
		t.Fatalf("shown again while still on the old list: %q", out)
	}
	state := readState(sp)
	s, _ := state["s1"].(map[string]any)
	s["fix_shown"] = []any{}
	writeState(sp, state, "s1")
	for i := 0; i < 4; i++ {
		if out := parentStop(t, root); strings.Contains(out, "cmd-") {
			t.Fatalf("shown again once the old list moved on: %q", out)
		}
	}
}

func TestAHugeHandoverFileIsReadFromItsTailOnly(t *testing.T) {
	root := project(t)
	path := handoverPath(root, "s1")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	old, _ := json.Marshal(map[string]any{"key": "old 1 sig", "final": true, "ts": 1,
		"fix": picFix{Sig: "sig", Cmd: "old", Text: strings.Repeat("x", 900), At: 1}})
	var big []byte
	for len(big) < 8*handoverTail {
		big = append(append(big, old...), '\n')
	}
	if err := os.WriteFile(path, big, 0o644); err != nil {
		t.Fatal(err)
	}
	manyHandovers(t, root, 3)
	appendEvent(path, map[string]any{"key": "a0 1 sig", "shown": true})
	if raw := readTail(path, handoverTail); len(raw) > handoverTail || len(raw) < handoverTail/2 {
		t.Fatalf("read %d bytes of a %d byte file, bound %d", len(raw), len(big), handoverTail)
	}
	got := readHandovers(path)
	seen := map[string]bool{}
	for _, h := range got {
		seen[h.Key] = h.Shown
		if h.Key != "old 1 sig" && !strings.HasPrefix(h.Fix.Cmd, "cmd-") {
			t.Errorf("a record cut in half was read: %+v", h)
		}
	}
	if shown, ok := seen["a0 1 sig"]; !ok || !shown {
		t.Errorf("the newest hand-over or its shown mark was lost: %v", seen)
	}
	if _, ok := seen["a2 3 sig"]; !ok {
		t.Errorf("a new hand-over was lost: %v", seen)
	}
}

func TestATailThatStartsMidRecordDropsThatLine(t *testing.T) {
	path := filepath.Join(t.TempDir(), "h.jsonl")
	if err := os.WriteFile(path, []byte(`{"key":"first","final":true}`+"\n"+`{"key":"second","final":true}`+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := string(readTail(path, 40)); got != `{"key":"second","final":true}`+"\n" {
		t.Errorf("tail of 40 bytes: %q", got)
	}
	exact := `{"key":"second","final":true}` + "\n"
	if got := string(readTail(path, len(exact))); got != exact {
		t.Errorf("a tail that starts on a line boundary lost its first line: %q", got)
	}
	if got := string(readTail(path, 4096)); !strings.HasPrefix(got, `{"key":"first"`) {
		t.Errorf("a file under the bound lost its first line: %q", got)
	}
	if got := readTail(filepath.Join(t.TempDir(), "none"), 40); got != nil {
		t.Errorf("a missing file: %q", got)
	}
}

func BenchmarkReadHandoversOnAnEightMegabyteFile(b *testing.B) {
	path := filepath.Join(b.TempDir(), "h.jsonl")
	line, _ := json.Marshal(map[string]any{"key": "k 1 sig", "final": true, "ts": 1,
		"fix": picFix{Sig: "sig", Cmd: "c", Text: strings.Repeat("x", 400), At: 1}})
	var big []byte
	for i := 0; len(big) < 8<<20; i++ {
		big = append(append(big, bytes.Replace(line, []byte("k 1"), []byte("k "+strconv.Itoa(i)), 1)...), '\n')
	}
	if err := os.WriteFile(path, big, 0o644); err != nil {
		b.Fatal(err)
	}
	for i := 0; i < b.N; i++ {
		readHandovers(path)
	}
}
