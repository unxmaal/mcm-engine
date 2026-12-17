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
