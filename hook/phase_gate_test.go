package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"
)

func busyWith(t *testing.T, picture map[string]any) string {
	t.Helper()
	root := t.TempDir()
	r := &cogRun{event: map[string]any{}, cwd: root, session: "s1"}
	path := picturePath(root, "s1")
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(picture)
	if err := os.WriteFile(path, raw, 0o644); err != nil {
		t.Fatal(err)
	}
	return r.busy(0)
}

func TestANoticeIsNotWithheldOnPhaseAlone(t *testing.T) {
	if got := busyWith(t, map[string]any{"version": picVersion, "phase": "debug", "open": []any{}}); got != "" {
		t.Fatalf("phase debug with no open failure withheld a notice: %q", got)
	}
	open := []any{map[string]any{"sig": "pytest", "error": "1 failed"}}
	if got := busyWith(t, map[string]any{"version": picVersion, "phase": "explore", "open": open}); got != "open_failure" {
		t.Fatalf("an open failure must still withhold a notice, got %q", got)
	}
}

func TestPhaseIsReadOnlyWhereListed(t *testing.T) {
	allowed := map[string]int{"brief.go": 1}
	read := regexp.MustCompile(`\.Phase\b`)
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	found := map[string]int{}
	for _, name := range files {
		if strings.HasSuffix(name, "_test.go") || name == "picture.go" {
			continue
		}
		raw, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		if n := len(read.FindAll(raw, -1)); n > 0 {
			found[name] = n
		}
	}
	var names []string
	for name := range found {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		if found[name] != allowed[name] {
			t.Errorf("%s reads phase %d time(s), listed %d: phase is a weak hint (#318); list a display use here, gate on nothing", name, found[name], allowed[name])
		}
	}
	for name, n := range allowed {
		if found[name] != n {
			t.Errorf("%s is listed with %d phase read(s) and has %d", name, n, found[name])
		}
	}
}
