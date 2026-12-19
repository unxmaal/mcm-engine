package main

import (
	"strings"
	"testing"
)

const (
	rtkRule     = "[RULE #799] The Bash output wrapper (rtk) can print \"Pytest: No tests collected\" for a pytest run that passed; redirect pytest to a file and read its tail (tooling)\n  Match: pytest tests collected"
	flakyNote   = "[NEGATIVE #23] testing: diagnosed the flaky test_a_stop_request_drains_in_flight as a submit race\n  Fix: read the scheduler first.\n  Match: test flaky"
	costFixture = "[RULE #2301] infra-factory: a pytest test of the cost report must load prices from the cost fixture, never the live price list (infra-factory)\n  Match: pytest cost fixture"
	shellNote   = "[RULE #410] The lint wrapper prints its plan and then drops to a shell on failure (ops)\n  Match: shell wrapper"
	scanTests   = "[RULE #1637] sohot scanner results are cached and the scanner tests read them from tests/tree_cache (sohot)\n  Match: tests cache"
	gateNote    = "[NEGATIVE #21] testing: re-pinned mutation survivors while make check ran; a pytest pin whose run had passed was trusted\n  Fix: wait for the gate.\n  Match: pytest pin"
	ciNote      = "[RULE #1676] sohot CI: workflow_dispatch takes jobs and pytest paths run in place of the suite (ci)\n  Match: pytest paths"
)

func TestATestFileDoesNotAdmitEveryEntryThatSaysTest(t *testing.T) {
	c := cands(append(filler(10), rtkRule, flakyNote, scanTests, gateNote, ciNote)...)
	c.Ask = "Add the cost report."
	in := map[string]any{"file_path": "/repo/tests/test_cost.py", "content": "def test_cost_report():\n    assert report() == 3\n"}
	if got := admit(c, "Write", in, "", nil); len(got) != 0 {
		t.Errorf("entries that only say pytest or test were admitted on a test file: %q", keysOf(got))
	}
}

func TestATestFileStillAdmitsAnEntryTiedToWhatTheTestIsAbout(t *testing.T) {
	c := cands(append(filler(10), rtkRule, costFixture, flakyNote, scanTests, gateNote, ciNote)...)
	c.Ask = "Add the cost report."
	in := map[string]any{"file_path": "/repo/tests/test_cost.py", "content": "def test_cost_report():\n    assert report() == 3\n"}
	if got := keysOf(admit(c, "Write", in, "", nil)); !strings.Contains(got, "rule:2301") || strings.Contains(got, "rule:799") || strings.Contains(got, "negative:23") {
		t.Errorf("admitted %q", got)
	}
}

func TestAShellScriptDoesNotAdmitEveryEntryThatSaysShell(t *testing.T) {
	c := cands(append(filler(10), shellNote)...)
	c.Ask = "Add the deploy step."
	in := map[string]any{"file_path": "/repo/scripts/deploy.sh", "content": "#!/bin/sh\nkubectl apply -f k8s/\n"}
	if got := admit(c, "Write", in, "", nil); len(got) != 0 {
		t.Errorf("admitted %q", keysOf(got))
	}
}

func TestAConventionAboutTheKindItselfIsStillAdmittedOnTheKindAlone(t *testing.T) {
	c := cands(append(filler(10), pytestRule, rtkRule, scanTests, gateNote, ciNote)...)
	c.Ask = "Add the cost report."
	in := map[string]any{"file_path": "/repo/tests/test_cost.py", "content": "def test_cost_report():\n    assert report() == 3\n"}
	if got := keysOf(admit(c, "Write", in, "", nil)); got != "rule:11" {
		t.Errorf("admitted %q", got)
	}
	for title, want := range map[string]bool{"Every pytest test module is marked": true, "Shell scripts never call rm -rf": true,
		"sohot: pytest runs under xdist": true, "The Bash output wrapper (rtk) can print Pytest": false,
		"testing: diagnosed the flaky test_a_stop": false, "sohot scanner results are cached and the tests read them": false} {
		if leadsWith(title, []string{"pytest", "test", "shell"}) != want {
			t.Errorf("leadsWith(%q) = %v", title, !want)
		}
	}
}

func TestANarrowKindStillAdmitsOnTheKindAlone(t *testing.T) {
	c := cands(append(filler(10), dockerRule)...)
	c.Ask = "Containerise the service."
	in := map[string]any{"file_path": "/repo/Dockerfile", "content": "FROM python:3.12\nCMD [\"python\", \"app.py\"]\n"}
	if got := keysOf(admit(c, "Write", in, "", nil)); got != "rule:7" {
		t.Errorf("admitted %q", got)
	}
}

func TestEveryLooseKindIsAWordTheKindTableGives(t *testing.T) {
	given := map[string]bool{}
	for _, p := range []string{"/r/tests/test_a.py", "/r/a_test.py", "/r/a_test.go", "/r/run.sh", "/r/run.bash"} {
		for _, w := range kindWords(p) {
			given[w] = true
		}
	}
	for w := range looseKinds {
		if !given[w] {
			t.Errorf("loose kind %q is not a word kindWords gives, so its rule never applies", w)
		}
	}
}
