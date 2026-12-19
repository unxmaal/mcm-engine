package main

import (
	"encoding/json"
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
