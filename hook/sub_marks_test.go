package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func subSays(t *testing.T, root, tool string, input map[string]any) map[string]any {
	t.Helper()
	out := captured(t, func() {
		runPreToolUse(event(map[string]any{"hook_event_name": "PreToolUse", "session_id": "s1", "agent_id": "a1",
			"agent_type": "general-purpose", "cwd": root, "tool_name": tool, "tool_input": input}))
	})
	if strings.TrimSpace(out) == "" {
		return map[string]any{}
	}
	var v map[string]map[string]any
	if err := json.Unmarshal([]byte(out), &v); err != nil {
		t.Fatalf("hook wrote %q", out)
	}
	return v["hookSpecificOutput"]
}

func TestASubagentSeesTheMarksItsSessionAlreadyHas(t *testing.T) {
	quietHook(t)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
	root := project(t)
	if got := subSays(t, root, "Bash", bashIn("git switch -c x")); got["permissionDecision"] != "ask" {
		t.Fatalf("with no fetch anywhere the subagent is asked: %v", got)
	}
	hookSays(t, root, "Bash", bashIn("git fetch origin"))
	if got := subSays(t, root, "Bash", bashIn("git switch -c y")); len(got) != 0 {
		t.Errorf("the session had fetched, yet its subagent was asked: %v", got)
	}
}

func TestAMarkASubagentSetsStaysItsOwn(t *testing.T) {
	quietHook(t)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
	root := project(t)
	subSays(t, root, "Bash", bashIn("git fetch origin"))
	if got := subSays(t, root, "Bash", bashIn("git switch -c x")); len(got) != 0 {
		t.Errorf("the subagent lost its own mark: %v", got)
	}
	if got := hookSays(t, root, "Bash", bashIn("git switch -c y")); got["permissionDecision"] != "ask" {
		t.Errorf("a subagent's fetch counted for the parent: %v", got)
	}
}

func TestAOnceNoteSaidToTheParentIsStillSaidToASubagent(t *testing.T) {
	quietHook(t)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
	root := project(t)
	md := filepath.Join(root, "notes.md")
	writeFile(t, md, "x")
	if got := hookSays(t, root, "Write", fileIn(md)); got["additionalContext"] != "[mcm-engine] run gofmt after." {
		t.Fatalf("parent: %v", got)
	}
	if got := subSays(t, root, "Write", fileIn(md)); got["additionalContext"] != "[mcm-engine] run gofmt after." {
		t.Errorf("the subagent was not told once: %v", got)
	}
	if got := subSays(t, root, "Write", fileIn(md)); len(got) != 0 {
		t.Errorf("the subagent was told twice: %v", got)
	}
}

func TestAMarkASubagentClearsIsClearedForItThoughItsSessionStillHasIt(t *testing.T) {
	quietHook(t)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, actionRows))
	root := project(t)
	hookSays(t, root, "Bash", bashIn("git fetch origin"))
	subSays(t, root, "Bash", bashIn("git gc"))
	if got := subSays(t, root, "Bash", bashIn("git switch -c x")); got["permissionDecision"] != "ask" {
		t.Errorf("the subagent cleared the mark and was not asked: %v", got)
	}
	if got := hookSays(t, root, "Bash", bashIn("git switch -c y")); len(got) != 0 {
		t.Errorf("a subagent's clear reached the parent: %v", got)
	}
	subSays(t, root, "Bash", bashIn("git fetch origin"))
	if got := subSays(t, root, "Bash", bashIn("git switch -c z")); len(got) != 0 {
		t.Errorf("the subagent set the mark again and was asked: %v", got)
	}
}

func TestSessionMarksFindTheSameEntryTheMainThreadWrites(t *testing.T) {
	for _, sid := range []any{"s1", nil, float64(7)} {
		main := map[string]any{"agent_id": ""}
		sub := map[string]any{"agent_id": "a1"}
		if sid != nil {
			main["session_id"], sub["session_id"] = sid, sid
		}
		state := map[string]any{agentKey(main): map[string]any{flagsKey: map[string]any{"fetched": 1.0}}}
		if !hasFlag(sessionMarks(state, sub), "fetched") {
			t.Errorf("session id %v: the subagent did not find its session's marks", sid)
		}
		if sessionMarks(state, main) != nil {
			t.Errorf("session id %v: the main thread was given marks from above", sid)
		}
	}
}

func TestTheHouseIssueReminderIsNotShownToASubagentOfASessionThatHasItsIssue(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	if _, err := os.Stat(houseRulesFile); err != nil {
		t.Fatalf("the house rules this test runs under are not beside hook/: %v", err)
	}
	t.Setenv("MCM_RULES_FILE", houseRulesFile)
	src := filepath.Join(root, "src", "a.py")
	edit := map[string]any{"file_path": src, "old_string": "a", "new_string": "b"}
	if got := subSays(t, root, "Edit", edit); !strings.Contains(fmt.Sprint(got["additionalContext"]), "issue") {
		t.Fatalf("with no issue anywhere the subagent is reminded: %v", got)
	}
	hookSays(t, root, "Bash", bashIn("gh issue view 300"))
	out := captured(t, func() {
		runPreToolUse(event(map[string]any{"hook_event_name": "PreToolUse", "session_id": "s1", "agent_id": "a2",
			"agent_type": "general-purpose", "cwd": root, "tool_name": "Edit", "tool_input": edit}))
	})
	if strings.Contains(out, "issue") {
		t.Errorf("the session had its issue, yet a new subagent was reminded: %q", out)
	}
}
