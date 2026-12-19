package main

import (
	"strings"
	"testing"
)

const (
	rtkRule     = "[RULE #799] The Bash output wrapper (rtk) can print \"Pytest: No tests collected\" for a pytest run that passed; redirect pytest to a file and read its tail (tooling)\n  Match: pytest tests collected"
	flakyNote   = "[NEGATIVE #23] testing: diagnosed the flaky test_a_stop_request_drains_in_flight as a submit race\n  Fix: read the scheduler first.\n  Match: test flaky"
	costFixture = "[RULE #2301] infra-factory: a pytest test of the cost report must load prices from the cost fixture, never the live price list (infra-factory)\n  Match: pytest cost fixture"
	shellNote   = "[RULE #410] shell scripts in this repo start with set -euo pipefail (conventions)\n  Match: shell script"
)

func TestATestFileDoesNotAdmitEveryEntryThatSaysTest(t *testing.T) {
	c := cands(append(filler(10), rtkRule, flakyNote)...)
	c.Ask = "Add the cost report."
	in := map[string]any{"file_path": "/repo/tests/test_cost.py", "content": "def test_cost_report():\n    assert report() == 3\n"}
	if got := admit(c, "Write", in, "", nil); len(got) != 0 {
		t.Errorf("entries that only say pytest or test were admitted on a test file: %q", keysOf(got))
	}
}

func TestATestFileStillAdmitsAnEntryTiedToWhatTheTestIsAbout(t *testing.T) {
	c := cands(append(filler(10), rtkRule, costFixture, flakyNote)...)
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

func TestANarrowKindStillAdmitsOnTheKindAlone(t *testing.T) {
	c := cands(append(filler(10), dockerRule)...)
	c.Ask = "Containerise the service."
	in := map[string]any{"file_path": "/repo/Dockerfile", "content": "FROM python:3.12\nCMD [\"python\", \"app.py\"]\n"}
	if got := keysOf(admit(c, "Write", in, "", nil)); got != "rule:7" {
		t.Errorf("admitted %q", got)
	}
}
