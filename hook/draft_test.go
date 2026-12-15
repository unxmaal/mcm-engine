package main

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
)

func aFix(at int64) picFix {
	return picFix{Sig: "test:pytest tests/test_a.py", Cmd: "cd /p && uv run pytest tests/test_a.py -q",
		Text: "FAILED tests/test_a.py::test_x - KeyError: 'tier'", Files: []string{"/p/src/a.py", "/p/src/b.py"}, Opened: at - 4, At: at}
}

func pictureWith(t *testing.T, root string, calls int64, fixes ...picFix) {
	t.Helper()
	p := newPicture()
	p.Calls, p.Fixes = calls, fixes
	savePicture(picturePath(root, "s1"), p)
}

func TestTheDraftNamesTheCommandTheErrorTheFilesAndWhatToCall(t *testing.T) {
	d := fixDraft(aFix(10))
	for _, want := range []string{"uv run pytest tests/test_a.py", "KeyError: 'tier'", "a.py", "b.py", "add_rule", "report_error"} {
		if !strings.Contains(d, want) {
			t.Errorf("draft lacks %q:\n%s", want, d)
		}
	}
	f := aFix(10)
	f.Reported = true
	if strings.Contains(fixDraft(f), "report_error") {
		t.Error("an error already reported is asked for again")
	}
	if n := len(fixDraft(aFix(10))); n > 900 {
		t.Errorf("draft is %d bytes", n)
	}
}

func TestAPreparedPreToolUseHandsOverAnUnstoredFixOnceAfterAFewCalls(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	t.Setenv("MCM_MCP_URL", "")
	read := func() string {
		return captured(t, func() {
			runPreToolUse(preTool(root, "Read", map[string]any{"file_path": filepath.Join(root, "x.py")}))
		})
	}
	pictureWith(t, root, 12, aFix(10))
	if out := read(); strings.Contains(out, "add_rule") {
		t.Errorf("drafted two calls after the fix, before the agent had a chance to store it: %q", out)
	}
	pictureWith(t, root, 10+fixDraftAfter, aFix(10))
	out := read()
	if !strings.Contains(out, "KeyError") || !strings.Contains(out, "add_rule") || !strings.Contains(out, "additionalContext") {
		t.Errorf("no draft: %q", out)
	}
	if again := read(); strings.Contains(again, "KeyError") {
		t.Errorf("drafted twice: %q", again)
	}
}

func TestAStoredFixOrAnUnpreparedHookDraftsNothing(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "")
	stored := aFix(10)
	stored.Stored = true
	read := func() string {
		return captured(t, func() {
			runPreToolUse(preTool(root, "Read", map[string]any{"file_path": filepath.Join(root, "x.py")}))
		})
	}
	t.Setenv("MCM_PREPARED", "1")
	pictureWith(t, root, 40, stored)
	if out := read(); strings.Contains(out, "add_rule") {
		t.Errorf("a stored fix was drafted: %q", out)
	}
	t.Setenv("MCM_PREPARED", "")
	pictureWith(t, root, 40, aFix(10))
	if out := read(); strings.Contains(out, "KeyError") {
		t.Errorf("drafted without prepared mode: %q", out)
	}
}

func stopEvent(root string, active bool) []byte {
	return event(map[string]any{"hook_event_name": "Stop", "session_id": "s1", "cwd": root, "stop_hook_active": active})
}

func TestStopHandsOverAnUnstoredFixOnceAndNeverLoops(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_PREPARED", "1")
	pictureWith(t, root, 11, aFix(10))
	if out := captured(t, func() { runStop(stopEvent(root, true)) }); out != "" {
		t.Errorf("spoke while a stop hook was already active: %q", out)
	}
	out := captured(t, func() { runStop(stopEvent(root, false)) })
	var got map[string]any
	if json.Unmarshal([]byte(out), &got) != nil || got["decision"] != "block" || !strings.Contains(got["reason"].(string), "KeyError") {
		t.Fatalf("stop output: %q", out)
	}
	if again := captured(t, func() { runStop(stopEvent(root, false)) }); again != "" {
		t.Errorf("asked twice: %q", again)
	}
	pictureWith(t, root, 50, aFix(10))
	if out := captured(t, func() {
		runPreToolUse(preTool(root, "Read", map[string]any{"file_path": filepath.Join(root, "x.py")}))
	}); strings.Contains(out, "KeyError") {
		t.Errorf("PreToolUse drafted what Stop already had: %q", out)
	}
}

func TestStopSaysNothingWithoutPreparedModeOrAFix(t *testing.T) {
	root := project(t)
	pictureWith(t, root, 11, aFix(10))
	t.Setenv("MCM_PREPARED", "")
	if out := captured(t, func() { runStop(stopEvent(root, false)) }); out != "" {
		t.Errorf("unprepared stop spoke: %q", out)
	}
	t.Setenv("MCM_PREPARED", "1")
	pictureWith(t, root, 11)
	if out := captured(t, func() { runStop(stopEvent(root, false)) }); out != "" {
		t.Errorf("stop spoke with no fix: %q", out)
	}
	if out := captured(t, func() { runStop([]byte("not json")) }); out != "" {
		t.Errorf("stop spoke on a broken event: %q", out)
	}
}
