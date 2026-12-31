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

// storeRows starts a server whose list_triggers answers with these rows, and returns a way to change them.
func storeRows(t *testing.T, rows string) (kb *triggerServer, change func(rows string, failed bool)) {
	t.Helper()
	t.Setenv("MCM_KB_RULES", "")
	forgetRuleCache()
	t.Cleanup(forgetRuleCache)
	failed := false
	kb = triggerKB(t, func() (string, bool) {
		return `{"version": 1, "rows": [` + rows + `], "programs": {}, "define": {}}`, failed
	})
	return kb, func(r string, f bool) { rows, failed = r, f }
}

const askRow = `{"id": "r", "tool": "Bash", "action": "ask", "reason": "x", "when": {"program": ["frob"]}}`

func TestStatusSaysOnceThatBuiltInDeniesWereRemovedWhenTheStoreHasNone(t *testing.T) {
	noticeEnv(t)
	kb, _ := storeRows(t, askRow)
	first := statusPage(t)
	if n := strings.Count(first, noticeStart); n != 1 {
		t.Fatalf("the first status says it %d times, want one:\n%s", n, first)
	}
	for i := 0; i < 2; i++ {
		if later := statusPage(t); strings.Contains(later, noticeStart) {
			t.Errorf("run %d after the first says it again:\n%s", i+2, later)
		}
	}
	if n := kb.asked("list_triggers"); n != 1 {
		t.Errorf("the store was asked %d times, want once", n)
	}
}

func TestTheNoticeNamesNothingOnlyASourceCheckoutHas(t *testing.T) {
	if !strings.Contains(deniesNotice, "https://github.com/unxmaal/mcm-engine/blob/main/examples/hook-rules/stored-house-rules.json") {
		t.Errorf("no address for the examples: %q", deniesNotice)
	}
	if strings.Contains(deniesNotice, "scripts/") || !strings.Contains(deniesNotice, "import_rules") {
		t.Errorf("the way to import is not one a server ships: %q", deniesNotice)
	}
	if _, err := os.Stat(filepath.Join("..", "examples", "hook-rules", "stored-house-rules.json")); err != nil {
		t.Error(err)
	}
}

func TestAProgramReadingStatusDoesNotUseUpTheNotice(t *testing.T) {
	noticeEnv(t)
	storeRows(t, "")
	noticed := func() string {
		var doc struct {
			Notice string `json:"notice"`
		}
		if err := json.Unmarshal([]byte(statusPage(t, "--json")), &doc); err != nil {
			t.Fatal(err)
		}
		return doc.Notice
	}
	for i := 0; i < 2; i++ {
		if got := noticed(); !strings.Contains(got, noticeStart) {
			t.Fatalf("--json page %d does not carry it: %q", i+1, got)
		}
	}
	if got := statusPage(t); !strings.Contains(got, noticeStart) {
		t.Errorf("a program read it first, and the person was not told:\n%s", got)
	}
	if got := noticed(); got != "" {
		t.Errorf("--json still carries it after a person was told: %q", got)
	}
}

func TestStatusAsksTheStoreNotTheCacheOfThisDirectory(t *testing.T) {
	noticeEnv(t)
	_, change := storeRows(t, frobRow)
	for i := 0; i < 2; i++ {
		if got := statusPage(t); strings.Contains(got, noticeStart) {
			t.Fatalf("said while the store serves a deny row:\n%s", got)
		}
	}
	change(frobRow, true)
	if got := statusPage(t); strings.Contains(got, noticeStart) {
		t.Fatalf("said when the store did not answer:\n%s", got)
	}
	change("", false)
	if got := statusPage(t); !strings.Contains(got, noticeStart) {
		t.Errorf("not said once the store has no deny row:\n%s", got)
	}
}

func TestStatusSaysNothingWithNoStoreToAskAndStillOwesIt(t *testing.T) {
	noticeEnv(t)
	t.Setenv("MCM_MCP_URL", "")
	if got := statusPage(t); strings.Contains(got, noticeStart) {
		t.Fatalf("said with no server set:\n%s", got)
	}
	storeRows(t, "")
	if got := statusPage(t); !strings.Contains(got, noticeStart) {
		t.Errorf("not said once a server is set:\n%s", got)
	}
}

func TestALocalDenyRowKeepsStatusQuiet(t *testing.T) {
	project := noticeEnv(t)
	storeRows(t, "")
	rows := filepath.Join(project, ".claude", "mcm-rules.json")
	os.MkdirAll(filepath.Dir(rows), 0o755)
	os.WriteFile(rows, []byte(`{"rules": [`+frobRow+`]}`), 0o644)
	if got := statusPage(t); strings.Contains(got, noticeStart) {
		t.Fatalf("said with a deny row in this project:\n%s", got)
	}
}
