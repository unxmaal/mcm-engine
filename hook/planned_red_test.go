package main

import (
	"fmt"
	"testing"
)

func testEdit(id, path string) string {
	return tUse(id, "Write", map[string]any{"file_path": path}) + tRes(id, "ok", false)
}

func TestATestWrittenToFailThenMadeToPassIsNotAFix(t *testing.T) {
	if p := feed(tAsk("x"), testEdit("w", "/p/tests/test_a.py"), redA, editA, greenA); len(p.Fixes) != 0 {
		t.Errorf("a planned red was called a fix: %+v", p.Fixes)
	}
}

func TestAPlannedRedStaysPlannedThroughAnotherRedRun(t *testing.T) {
	again := bash("a2", "uv run pytest tests/test_a.py -q") + tRes("a2", "Exit code 1\nFAILED tests/test_a.py::test_x - KeyError: 'tier'", true)
	if p := feed(tAsk("x"), testEdit("w", "/p/tests/test_a.py"), redA, editA, again, editA, greenA); len(p.Fixes) != 0 {
		t.Errorf("a planned red that took two edits was called a fix: %+v", p.Fixes)
	}
}

func TestAGoTestWrittenToFailIsNotAFix(t *testing.T) {
	red := bash("a", "go test ./hook/") + tRes("a", "Exit code 1\n--- FAIL: TestX (0.00s)\nFAIL\tx/hook\t0.2s", true)
	edit := tUse("b", "Edit", map[string]any{"file_path": "/p/hook/x.go"}) + tRes("b", "ok", false)
	green := bash("c", "go test ./hook/") + tRes("c", "ok  \tx/hook\t0.2s", false)
	if p := feed(tAsk("x"), testEdit("w", "/p/hook/x_test.go"), red, edit, green); len(p.Fixes) != 0 {
		t.Errorf("a planned red was called a fix: %+v", p.Fixes)
	}
	if p := feed(tAsk("x"), red, edit, green); len(p.Fixes) != 1 {
		t.Errorf("with no test written first this is a fix: %+v", p.Fixes)
	}
}

func TestATestEditThatAlreadyPassedDoesNotHideALaterFix(t *testing.T) {
	first := bash("g", "uv run pytest tests/test_a.py -q") + tRes("g", "1 passed", false)
	if p := feed(tAsk("x"), testEdit("w", "/p/tests/test_a.py"), first, redA, editA, greenA); len(p.Fixes) != 1 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestATestEditForAnotherTargetDoesNotHideAFix(t *testing.T) {
	if p := feed(tAsk("x"), testEdit("w", "/p/tests/test_b.py"), redA, editA, greenA); len(p.Fixes) != 1 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestAnOldTestEditDoesNotHideAFix(t *testing.T) {
	steps := []string{tAsk("x"), testEdit("w", "/p/tests/test_a.py")}
	for i := 0; i <= failureMaxAge; i++ {
		id := fmt.Sprintf("r%d", i)
		steps = append(steps, tUse(id, "Read", map[string]any{"file_path": "/p/x"})+tRes(id, "x", false))
	}
	if p := feed(append(steps, redA, editA, greenA)...); len(p.Fixes) != 1 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestAnEditToAFileThatIsNotATestHidesNothing(t *testing.T) {
	if p := feed(tAsk("x"), testEdit("w", "/p/src/contest.py"), redA, editA, greenA); len(p.Fixes) != 1 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}
