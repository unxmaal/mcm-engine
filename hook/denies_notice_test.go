package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

const noticeStart = "built-in denies were removed in this version"

// noticeEnv is a fresh project and user config directory, and the table the binary ships.
func noticeEnv(t *testing.T) (project string) {
	t.Helper()
	user := t.TempDir()
	t.Setenv("HOME", user)
	t.Setenv("USERPROFILE", user)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(user, ".config"))
	t.Setenv("APPDATA", filepath.Join(user, "AppData"))
	t.Setenv("MCM_RULES_FILE", "")
	t.Setenv("MCM_KB_RULES", "0")
	shipped, loaded := embeddedRules, rulesLoaded
	embeddedRules, rulesOnce, rulesLoaded = productionRules, sync.Once{}, nil
	t.Cleanup(func() { embeddedRules, rulesOnce, rulesLoaded = shipped, sync.Once{}, loaded })
	project, _ = resolve(t.TempDir())
	os.MkdirAll(filepath.Join(project, ".git"), 0o755)
	old, _ := os.Getwd()
	if err := os.Chdir(project); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.Chdir(old) })
	return project
}

func statusPage(t *testing.T, args ...string) string {
	t.Helper()
	var page bytes.Buffer
	statusTo(&page, args)
	return page.String()
}

func TestStatusSaysOnceThatBuiltInDeniesWereRemovedAndNamesTheExamples(t *testing.T) {
	noticeEnv(t)
	first := statusPage(t)
	lines := 0
	for _, line := range strings.Split(first, "\n") {
		if strings.Contains(line, noticeStart) {
			lines++
			if !strings.Contains(line, "examples/hook-rules/stored-house-rules.json") {
				t.Errorf("the line does not name the examples file: %q", line)
			}
		}
	}
	if lines != 1 {
		t.Fatalf("the first status says it on %d lines, want one:\n%s", lines, first)
	}
	for i := 0; i < 2; i++ {
		if later := statusPage(t); strings.Contains(later, noticeStart) {
			t.Errorf("run %d after the first says it again:\n%s", i+2, later)
		}
	}
}

func TestStatusAsJSONCarriesTheNoticeOnTheFirstRunOnly(t *testing.T) {
	noticeEnv(t)
	var doc struct {
		Notice string `json:"notice"`
	}
	if json.Unmarshal([]byte(statusPage(t, "--json")), &doc) != nil || !strings.Contains(doc.Notice, noticeStart) {
		t.Fatalf("no notice in the first --json page: %+v", doc)
	}
	doc.Notice = ""
	json.Unmarshal([]byte(statusPage(t, "--json")), &doc)
	if doc.Notice != "" {
		t.Errorf("the second --json page says it again: %q", doc.Notice)
	}
}

func TestStatusSaysNothingWhileAStoredDenyRowExistsAndStillOwesItAfterwards(t *testing.T) {
	project := noticeEnv(t)
	rows := filepath.Join(project, ".claude", "mcm-rules.json")
	os.MkdirAll(filepath.Dir(rows), 0o755)
	os.WriteFile(rows, []byte(`{"rules": [{"id": "r", "tool": "Bash", "action": "deny", "reason": "x", "when": {"program": ["frob"]}}]}`), 0o644)
	for i := 0; i < 2; i++ {
		if got := statusPage(t); strings.Contains(got, noticeStart) {
			t.Fatalf("said with a stored deny row present:\n%s", got)
		}
	}
	os.WriteFile(rows, []byte(`{"rules": [{"id": "r", "tool": "Bash", "action": "ask", "reason": "x", "when": {"program": ["frob"]}}]}`), 0o644)
	if got := statusPage(t); !strings.Contains(got, noticeStart) {
		t.Errorf("an ask row is not a deny row, and nothing was said before:\n%s", got)
	}
}
