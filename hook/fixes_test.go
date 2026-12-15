package main

import (
	"strings"
	"testing"
)

var (
	redA   = bash("a", "uv run pytest tests/test_a.py -q") + tRes("a", "Exit code 1\nFAILED tests/test_a.py::test_x - KeyError: 'tier'", true)
	editA  = tUse("b", "Edit", map[string]any{"file_path": "/p/src/a.py"}) + tRes("b", "ok", false)
	greenA = bash("c", "cd /p && uv run pytest tests/test_a.py -q -x") + tRes("c", "1 passed", false)
)

func kb(id, tool string) string {
	return tUse(id, "mcp__mcm-engine__"+tool, map[string]any{"title": "x"}) + tRes(id, "ok", false)
}

func TestAFailureThatPassesAfterAnEditIsAFix(t *testing.T) {
	p := feed(tAsk("x"), redA, editA, greenA)
	if len(p.Fixes) != 1 {
		t.Fatalf("fixes = %+v", p.Fixes)
	}
	f := p.Fixes[0]
	if !strings.Contains(f.Text, "KeyError") || strings.Join(f.Files, ",") != "/p/src/a.py" ||
		!strings.Contains(f.Cmd, "pytest tests/test_a.py") || f.Stored || f.Reported || f.Opened != 1 || f.At != 3 {
		t.Errorf("fix = %+v", f)
	}
}

func TestAPassWithNoEditBetweenIsNotAFix(t *testing.T) {
	if p := feed(tAsk("x"), redA, greenA); len(p.Fixes) != 0 {
		t.Errorf("a rerun that passed was called a fix: %+v", p.Fixes)
	}
	read := tUse("r", "Read", map[string]any{"file_path": "/p/src/a.py"}) + tRes("r", "x", false)
	if p := feed(tAsk("x"), redA, read, greenA); len(p.Fixes) != 0 {
		t.Errorf("reading is not editing: %+v", p.Fixes)
	}
}

func TestAnEditMadeBeforeTheFailureDoesNotCount(t *testing.T) {
	if p := feed(tAsk("x"), editA, redA, greenA); len(p.Fixes) != 0 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestAFailedEditThatThenWorksIsNotAFix(t *testing.T) {
	bad := tUse("e1", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("e1", "String to replace not found", true)
	good := tUse("e2", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("e2", "ok", false)
	if p := feed(tAsk("x"), bad, good); len(p.Fixes) != 0 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestStoringAfterTheFixMarksItStored(t *testing.T) {
	for _, tool := range []string{"add_rule", "add_knowledge", "add_negative"} {
		if p := feed(tAsk("x"), redA, editA, greenA, kb("k", tool)); len(p.Fixes) != 1 || !p.Fixes[0].Stored {
			t.Errorf("%s after the fix: %+v", tool, p.Fixes)
		}
	}
	if p := feed(tAsk("x"), kb("k", "add_rule"), redA, editA, greenA); p.Fixes[0].Stored {
		t.Error("a rule stored before the failure counted")
	}
	if p := feed(tAsk("x"), redA, editA, greenA, kb("k", "search")); p.Fixes[0].Stored {
		t.Error("a search counted as storing")
	}
	var later []string
	for i := 0; i < fixStoreWindow+1; i++ {
		id := "z" + string(rune('a'+i))
		later = append(later, tUse(id, "Read", map[string]any{"file_path": "/p/x"})+tRes(id, "x", false))
	}
	parts := append([]string{tAsk("x"), redA, editA, greenA}, later...)
	if p := feed(append(parts, kb("k", "add_rule"))...); p.Fixes[0].Stored {
		t.Error("a rule stored long after the fix was credited to it")
	}
}

func TestReportingTheErrorBeforeTheFixIsRemembered(t *testing.T) {
	p := feed(tAsk("x"), redA, kb("k", "report_error"), editA, greenA)
	if len(p.Fixes) != 1 || !p.Fixes[0].Reported || p.Fixes[0].Stored {
		t.Errorf("fix = %+v", p.Fixes)
	}
}

func TestOnlyTheLastFewFixesAreKept(t *testing.T) {
	var parts []string
	for i := 0; i < fixesMax+2; i++ {
		n := string(rune('a' + i))
		parts = append(parts, bash("r"+n, "uv run pytest tests/test_"+n+".py")+tRes("r"+n, "Exit code 1\nFAILED tests/test_"+n+".py::t", true),
			tUse("e"+n, "Edit", map[string]any{"file_path": "/p/" + n + ".py"})+tRes("e"+n, "ok", false),
			bash("g"+n, "uv run pytest tests/test_"+n+".py")+tRes("g"+n, "1 passed", false))
	}
	p := feed(parts...)
	if len(p.Fixes) != fixesMax || !strings.Contains(p.Fixes[len(p.Fixes)-1].Cmd, "test_"+string(rune('a'+fixesMax+1))) {
		t.Errorf("%d fixes, last %+v", len(p.Fixes), p.Fixes[len(p.Fixes)-1])
	}
}

func TestEditedFilesOfAFixAreUniqueAndCapped(t *testing.T) {
	parts := []string{tAsk("x"), redA}
	for i := 0; i < fixFilesMax+3; i++ {
		id := "e" + string(rune('a'+i))
		path := "/p/f" + string(rune('a'+i%(fixFilesMax+1))) + ".py"
		parts = append(parts, tUse(id, "Edit", map[string]any{"file_path": path})+tRes(id, "ok", false))
	}
	p := feed(append(parts, greenA)...)
	if len(p.Fixes) != 1 || len(p.Fixes[0].Files) != fixFilesMax {
		t.Errorf("files = %+v", p.Fixes)
	}
}
