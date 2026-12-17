package main

import (
	"encoding/json"
	"os"
	"path/filepath"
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

func TestSubagentStopDraftsItsUnstoredFixOnceThenHandsItToTheParent(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	out := captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) })
	if !strings.Contains(out, `"block"`) || !strings.Contains(out, "KeyError") {
		t.Fatalf("no draft at the subagent's stop: %q", out)
	}
	if early := parentRead(t, root); strings.Contains(early, "KeyError") {
		t.Errorf("handed to the parent while the subagent could still store it: %q", early)
	}
	if again := captured(t, func() { runSubagentStop(subStop(root, parent, sub, true)) }); again != "" {
		t.Errorf("the subagent was held twice: %q", again)
	}
	if inside := captured(t, func() { runPreToolUse(subTool(root, parent)) }); strings.Contains(inside, "subagent") {
		t.Errorf("a subagent was handed a hand-over: %q", inside)
	}
	got := parentRead(t, root)
	if !strings.Contains(got, "KeyError") || !strings.Contains(got, "subagent") || !strings.Contains(got, "general-purpose") {
		t.Fatalf("the parent was not handed the subagent's fix: %q", got)
	}
	if twice := parentRead(t, root); strings.Contains(twice, "KeyError") {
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
	if got := parentRead(t, root); strings.Contains(got, "KeyError") {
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

func TestASubagentThatNeverRunsAgainStillHandsItsFixOver(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	parent, sub := subagentRun(t, root, redA, editA, greenA)
	captured(t, func() { runSubagentStop(subStop(root, parent, sub, false)) })
	if early := parentRead(t, root); strings.Contains(early, "KeyError") {
		t.Fatalf("handed over at once, while the held subagent may still store it: %q", early)
	}
	defer func(old int64) { handoverWait = old }(handoverWait)
	handoverWait = 0
	if got := parentRead(t, root); !strings.Contains(got, "KeyError") || !strings.Contains(got, "subagent") {
		t.Fatalf("a subagent held once and never run again handed nothing over: %q", got)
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
	defer func(old int64) { handoverWait = old }(handoverWait)
	handoverWait = 0
	if got := parentRead(t, root); strings.Contains(got, "KeyError") {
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
