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

func res(id, text string) string { return tRes(id, text, false) }

func TestACommitInTheSameCommandDoesNotHideTheFix(t *testing.T) {
	red := bash("a", `uv run pytest -q --no-cov tests/claims 2>&1 | grep -E "^E|FAILED" | head -6`) +
		res("a", "E       assert (5 == 5 and 1 == 2)\nFAILED tests/claims/test_extract.py::test_the_request_pins_a_strict_schema")
	green := bash("b", `sed -i '' 's/== 2/== 1/' tests/claims/test_extract.py && git commit -q --fixup ef18a1c -a; git log --oneline -1 && uv run pytest -q --no-cov tests/claims 2>&1 | tail -1`) +
		res("b", "a6112aa Tighten the claims prompt\n247 passed in 38.70s")
	p := feed(tAsk("x"), red, green)
	if len(p.Fixes) != 1 || !strings.Contains(p.Fixes[0].Text, "FAILED tests/claims") || p.Fixes[0].Opened != 1 || p.Fixes[0].At != 2 {
		t.Fatalf("fixes = %+v", p.Fixes)
	}
	if len(p.Open) != 0 {
		t.Errorf("still open: %+v", p.Open)
	}
	pr := bash("c", "uv run ruff check -q . && uv run pytest -q 2>&1 | tail -2 && git push -q; gh pr create --title x") +
		res("c", "E501 Line too long (101 > 100)\n  --> tests/claims/test_extract.py:47:101\n   |\naborted: you must first push the current branch")
	again := bash("d", "sed -i '' 's/a/b/' tests/claims/test_extract.py && git commit -qa -m x; uv run ruff check -q . && uv run pytest -q 2>&1 | tail -1 && git push -q; gh pr create --title x") +
		res("d", "2497 passed, 1 warning in 139.75s (0:02:19)\nhttps://github.com/o/r/pull/308")
	if p := feed(tAsk("x"), pr, again); len(p.Fixes) != 1 || !strings.Contains(p.Fixes[0].Text, "E501") {
		t.Errorf("a lint failure in a command that also pushes: %+v", p.Fixes)
	}
}

func TestAWiderSuiteThatPassesClosesATestFailure(t *testing.T) {
	red := bash("a", "uv run pytest tests/test_pipeline.py -q 2>&1 | grep -E 'assert|passed|failed' | head -4") +
		res("a", ">       assert run[\"started_at\"] == first[\"started_at\"]\n1 failed, 4 passed in 1.07s")
	edit := tUse("b", "Edit", map[string]any{"file_path": "/p/src/pipeline.py"}) + res("b", "ok")
	green := bash("c", "set -o pipefail && make check 2>&1 | tail -1 && git add src && git commit -q -m x\ngit log --oneline | head -1") +
		tRes("c", "Exit code 141\n64 passed in 2.71s\nc035611 Resume keeps run.json history", true)
	if p := feed(tAsk("x"), red, edit, green); len(p.Fixes) != 1 || p.Fixes[0].At != 3 {
		t.Errorf("make check after a pytest failure: %+v", p.Fixes)
	}
	lint := bash("c", "uv run ruff check .") + res("c", "All checks passed!")
	if p := feed(tAsk("x"), red, edit, lint); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("a lint pass closed a test failure: %+v open %+v", p.Fixes, p.Open)
	}
}

func TestAnExitCodePrintedIntoTheOutputIsRead(t *testing.T) {
	red := bash("a", "uv run pytest tests/test_cli.py -q -k report > tmp/green.log 2>&1; tail -1 tmp/green.log; make check > tmp/check.log 2>&1; echo rc=$?; tail -1 tmp/check.log") +
		res("a", "1 passed, 4 deselected in 0.05s\nrc=2\nmake: *** [check] Error 1")
	green := bash("b", "sed -i '' 's/a/b/' tests/live/test_billing.py && make check > tmp/check.log 2>&1; echo rc=$?; tail -1 tmp/check.log") +
		res("b", "rc=0\n65 passed, 2 deselected in 2.78s")
	p := feed(tAsk("x"), red, green)
	if len(p.Fixes) != 1 || !strings.Contains(p.Fixes[0].Text, "rc=2") {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

const nodeRed = "node --test test/ > tmp/test.log 2>&1; echo rc=$?; grep -E '^(✔|✖|ℹ (tests|pass|fail))' tmp/test.log | head -30"

func TestNodeTestsRunInALoopAfterAHeredocAreAFix(t *testing.T) {
	red := bash("a", nodeRed) + res("a", "rc=1\n✔ picking the icon hides the button (935.1ms)\n✖ a repeated control is hidden everywhere (2277.2ms)\nℹ pass 8\nℹ fail 2")
	green := bash("b", "cd ~/p\ncat > test/fixture.html <<'EOF'\n<!doctype html>\nEOF\nperl -0pi -e \"s/let last//\" src/store.js\n"+
		"for i in 1 2 3; do node --test test/ > tmp/test.$i.log 2>&1; echo \"run $i rc=$? $(grep -E '^ℹ (pass|fail)' tmp/test.$i.log | tr '\\n' ' ')\"; done") +
		res("b", "  watch(onChange) {\n    const base = 1;\n  }\nrun 1 rc=0 ℹ pass 10 ℹ fail 0 \nrun 2 rc=0 ℹ pass 10 ℹ fail 0 \nrun 3 rc=0 ℹ pass 10 ℹ fail 0 ")
	p := feed(tAsk("x"), red, green)
	if len(p.Fixes) != 1 || !strings.Contains(p.Fixes[0].Text, "✖ a repeated control") {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestRedThenGreenInOneCommandIsAFix(t *testing.T) {
	cmd := "cd ~/p\ncat > test/electron.test.js <<'EOF'\ntest('x')\nEOF\n" +
		"echo \"=== BEFORE FIX\"; node --test test/electron.test.js > tmp/red.log 2>&1; echo rc=$?; grep -E '^(✖|ℹ (pass|fail))' tmp/red.log\n" +
		"perl -0pi -e \"s/await run/run/\" src/app.js\n" +
		"echo \"=== AFTER FIX\"; node --test test/ > tmp/all.log 2>&1; echo rc=$?; grep -E '^(✖|ℹ (pass|fail))' tmp/all.log\ngit add src && git commit -qm x && git push -q"
	out := "npm rc=0\n=== BEFORE FIX\nrc=1\n✖ a window opened after attach loads (13335.2ms)\nℹ fail 1\nℹ pass 0\n=== AFTER FIX\nrc=0\nℹ fail 0\nℹ pass 11\n--- stray electron:        0"
	p := feed(tAsk("x"), bash("a", cmd)+res("a", out))
	if len(p.Fixes) != 1 || p.Fixes[0].Opened != 1 || p.Fixes[0].At != 1 || !strings.Contains(p.Fixes[0].Text, "✖ a window opened") {
		t.Fatalf("fixes = %+v", p.Fixes)
	}
	if len(p.Open) != 0 {
		t.Errorf("a command that ended green left a failure open: %+v", p.Open)
	}
	two := "uv run ruff check . ; uv run pytest -q 2>&1 | tail -1"
	if p := feed(tAsk("x"), bash("a", two)+res("a", "Found 3 errors.\n12 passed in 0.2s")); len(p.Fixes) != 0 {
		t.Errorf("two checks with no edit between were called a fix: %+v", p.Fixes)
	}
}

func TestAMutationRunThatRestoresIsNotAFix(t *testing.T) {
	cmd := "rp () {\n  cp \"$3\" tmp/rp.bak\n  sed -i '' \"$2\" \"$3\"\n  out=$(uv run pytest -q -k \"$4\" 2>&1 | tail -2)\n  cp tmp/rp.bak \"$3\"\n  echo \"[$1] $out\"\n}\n" +
		"rp \"no backfill\" '/UPDATE runs/d' store.py \"connect_restores\"\necho \"--- restored ---\"; uv run pytest -q 2>&1 | tail -2"
	out := "[no backfill] FAILED tests/test_c.py::test_connect_restores_the_ok_flag\n1 failed, 109 deselected in 0.06s\n--- restored ---\n110 passed in 0.45s"
	later := bash("b", "uv run pytest -q 2>&1 | tail -3 && git status --short") + res("b", "110 passed in 0.45s\nM  store.py")
	p := feed(tAsk("x"), bash("a", cmd)+res("a", out), later)
	if len(p.Fixes) != 0 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestAResultThatShowsNoPassIsNotAFix(t *testing.T) {
	for name, close := range map[string]string{
		"still failing": bash("k", "uv run pytest -q tests/test_a.py 2>&1 | grep -E '^E ' | head -5") + res("k", "E           IndexError: string index out of range"),
		"coverage":      bash("k", "uv run pytest -q --cov=x tests/test_a.py 2>&1 | grep -E 'TOTAL' | head -5") + res("k", "TOTAL                                  13216   7686   2954     61    35%"),
		"other output":  bash("k", "uv run pytest -q tests/test_a.py > tmp/log 2>&1; tail -3 conf/topics.toml") + res("k", "name = \"Ultra\"\ncandidates = [\"Ultra 5\"]\n481"),
		"rc at the top": bash("k", "uv run pytest tests/test_a.py -q > tmp/l 2>&1; echo rc=$?; uv run ruff check . | tail -1; tail -1 tmp/l") + res("k", "rc=2\nAll checks passed!\nmake: *** [lint] Error 1"),
		"stashed":       bash("k", "git stash -q && uv run pytest -q tests/test_a.py 2>&1 | tail -1; git stash pop -q && git status --short") + res("k", "1 passed in 0.03s\n M src/a.py"),
	} {
		p := feed(tAsk("x"), redA, editA, close)
		if len(p.Fixes) != 0 {
			t.Errorf("%s: %+v", name, p.Fixes)
		}
		if len(p.Open) != 1 {
			t.Errorf("%s: the failure is no longer open: %+v", name, p.Open)
		}
		if p = feed(tAsk("x"), redA, editA, close, greenA); len(p.Fixes) != 1 {
			t.Errorf("%s then a real pass: %+v", name, p.Fixes)
		}
	}
}

func TestACommandThatIsNotACheckClosesNothingAsAFix(t *testing.T) {
	bad := bash("a", "sed -n 1,5p instahelp/missing.py") + tRes("a", "Exit code 1\nsed: instahelp/missing.py: No such file or directory", true)
	good := bash("c", "cd ~/p && sed -n 18,28p instahelp/doctor.py") + res("c", "    out.append((\"pull not stopped\", why is None, why or \"ok\"))")
	if p := feed(tAsk("x"), bad, editA, good); len(p.Fixes) != 0 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestASilentCheckPassesOnlyWhenItsExitCodeShows(t *testing.T) {
	red := bash("a", "cd hook && go build ./...") + tRes("a", "Exit code 1\n./x.go:3:1: syntax error: unexpected }", true)
	if p := feed(tAsk("x"), red, editA, bash("c", "cd hook && go build ./...")+res("c", "")); len(p.Fixes) != 1 {
		t.Errorf("a quiet build: %+v", p.Fixes)
	}
	masked := bash("c", "cd hook && go build ./... 2>&1 | tail -3; ls") + res("c", "x.go\ny.go")
	if p := feed(tAsk("x"), red, editA, masked); len(p.Fixes) != 0 {
		t.Errorf("a build behind a pipe with unrelated output: %+v", p.Fixes)
	}
}

func TestAnEditAfterThePassDoesNotCount(t *testing.T) {
	late := bash("c", "uv run pytest tests/test_a.py -q 2>&1 | tail -1; sed -i '' 's/a/b/' src/a.py") + res("c", "1 passed in 0.01s")
	if p := feed(tAsk("x"), redA, late); len(p.Fixes) != 0 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestASortedNodeSummaryWithFailuresIsNotAPass(t *testing.T) {
	red := bash("a", nodeRed) + res("a", "rc=1\n✖ a repeated control is hidden everywhere (2277.2ms)\nℹ fail 2")
	still := bash("b", "perl -0pi -e 's/a/b/' src/inject.js\n"+strings.Replace(nodeRed, "| head -30", "| sort -u | head -24", 1)) +
		res("b", "8:  const targets = new Map();\nrc=1\n✖ editing the rules file applies live (2276.1ms)\nℹ fail 5\n✖ failing tests:\nℹ pass 6\n✔ rules come back after a reload (236.4ms)\nℹ tests 11")
	p := feed(tAsk("x"), red, still)
	if len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

const lintTest = "cd ~/p && make lint test > tmp/t.log 2>&1; rc=$?; grep -E '^(FAILED|All checks)' tmp/t.log | head; tail -1 tmp/t.log; echo rc=$rc"

func TestALintPassAheadOfFailingTestsClosesNothing(t *testing.T) {
	red := bash("a", lintTest) + res("a", "All checks passed!\n2 failed in 0.49s\nrc=2")
	still := bash("k", lintTest) + res("k", "All checks passed!\nFAILED tests/test_auth.py::test_the_header - assert\n1 failed, 288 passed in 75.64s\nrc=2")
	green := bash("g", lintTest) + res("g", "All checks passed!\n289 passed in 77.37s\nrc=0")
	if p := feed(tAsk("x"), red, editA, still); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
	if p := feed(tAsk("x"), red, editA, still, green); len(p.Fixes) != 1 || p.Fixes[0].Opened != 1 {
		t.Errorf("then green: %+v", p.Fixes)
	}
	lint := bash("a", lintTest) + res("a", "I001 [*] Import block is un-sorted or un-formatted\n  --> src/command.py:1:1\nrc=2")
	if p := feed(tAsk("x"), lint, editA, still); len(p.Fixes) != 0 {
		t.Errorf("lint fixed, tests red: %+v", p.Fixes)
	}
	only := bash("k", "cd ~/p && make lint test 2>&1 | grep -E '^All checks'") + res("k", "All checks passed!")
	if p := feed(tAsk("x"), red, editA, only); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("a lint line alone closed a test failure: %+v open %+v", p.Fixes, p.Open)
	}
}

func TestAMutationRunThatEndsRedOpensNothing(t *testing.T) {
	cmd := "rp () {\n  cp \"$3\" tmp/rp.bak\n  sed -i '' \"$2\" \"$3\"\n  out=$(uv run pytest -q -k \"$4\" 2>&1 | tail -2)\n  cp tmp/rp.bak \"$3\"\n  echo \"[$1] $out\"\n}\n" +
		"rp \"ok guard\" 's/a/b/' cli.py \"ok_flag\"\nrp \"no backfill\" '/UPDATE runs/d' store.py \"connect_restores\""
	out := "[ok guard] ..   [100%]\n2 passed, 106 deselected in 0.05s\n[no backfill] FAILED tests/test_c.py::test_connect\n2 failed, 106 deselected in 0.11s"
	later := bash("g", "git diff --stat && uv run pytest -q 2>&1 | tail -3") + res("g", " 6 files changed, 125 insertions(+)\n108 passed in 0.45s")
	p := feed(tAsk("x"), bash("a", cmd)+res("a", out), editA, later)
	if len(p.Fixes) != 0 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestARedProofScriptOrACheckoutRestoreOpensNothing(t *testing.T) {
	later := bash("g", "uv run pytest -q 2>&1 | tail -1") + res("g", "23 passed in 0.45s")
	for name, cmd := range map[string]string{
		"script":   "uv run python tmp/2015/red.py 2>&1 | tail -3",
		"checkout": "sed -i '' 's/return ok/return False/' src/a.py; uv run pytest -q -k scan 2>&1 | tail -1; git checkout -q src/a.py",
	} {
		p := feed(tAsk("x"), bash("a", cmd)+res("a", "[m1] 1 failed, 3 passed in 0.2s\n2 failed in 0.1s"), editA, later)
		if len(p.Fixes) != 0 || len(p.Open) != 0 {
			t.Errorf("%s: fixes = %+v open = %+v", name, p.Fixes, p.Open)
		}
	}
}

const pyEdit = "python3 - <<'EOF'\np='src/a.py'; s=open(p).read()\nopen(p,'w').write(s.replace('a','b'))\nEOF\n"

func TestAHeredocEditCountsWhereItStandsInTheCommand(t *testing.T) {
	ahead := pyEdit + "uv run ruff check --fix -q . ; uv run ruff format -q . && uv run ruff check . && uv run mypy 2>&1 | tail -1"
	out := "E501 Line too long (104 > 100)\n  --> src/a.py:76:101\nAll checks passed!\nSuccess: no issues found in 3 source files"
	if p := feed(tAsk("x"), bash("a", ahead)+res("a", out)); len(p.Fixes) != 0 {
		t.Errorf("an edit ahead of both checks: %+v", p.Fixes)
	}
	run := "uv run pytest -q tests/test_a.py 2>&1 | tail -1\n"
	if p := feed(tAsk("x"), bash("a", run+pyEdit+run)+res("a", "1 failed in 0.10s\n1 passed in 0.10s")); len(p.Fixes) != 1 {
		t.Errorf("an edit between the checks: %+v", p.Fixes)
	}
	if p := feed(tAsk("x"), redA, bash("k", run+pyEdit)+res("k", "1 passed in 0.10s")); len(p.Fixes) != 0 {
		t.Errorf("an edit after the pass: %+v", p.Fixes)
	}
	prose := run + "cat > src/a.py <<'EOF'\n# a mutation of state is restored here, see a.bak\nEOF\n" + run
	if p := feed(tAsk("x"), bash("a", prose)+res("a", "1 failed in 0.10s\n1 passed in 0.10s")); len(p.Fixes) != 1 {
		t.Errorf("restore words inside a heredoc body: %+v", p.Fixes)
	}
}

func TestABreakAndRestoreRunIsNotAFix(t *testing.T) {
	cmd := "cd ~/p && sed -i '' 's/0xe0b03a/0xe0b03b/' Theme.swift && uv run pytest -q scripts/test_theme.py > tmp/py.log 2>&1; echo \"broken rc=$?\"; " +
		"sed -i '' 's/0xe0b03b/0xe0b03a/' Theme.swift && uv run pytest -q scripts/test_theme.py > tmp/py.log 2>&1; echo \"restored rc=$?\""
	if p := feed(tAsk("x"), bash("a", cmd)+res("a", "broken rc=1\nrestored rc=0")); len(p.Fixes) != 0 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestAReadOnlyInlineScriptAfterThePassIsNotALateEdit(t *testing.T) {
	green := bash("k", "cd /p && uv run "+pyEdit+"uv run pytest tests/test_a.py -q 2>&1 | tail -1; uv run python -c \"\nfrom k import scenarios\nprint(scenarios.check())\"") +
		res("k", "1 passed in 2.33s\n{'missing': [], 'ok': True}")
	if p := feed(tAsk("x"), redA, green); len(p.Fixes) != 1 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

func TestTheSameFileEditedAheadOfAndBetweenTheChecksIsABreakAndRestore(t *testing.T) {
	cmd := "cd ~/p && sed -i '' 's/\\[\"sketch\", \"card\"\\]/[\"sketch\"]/' src/k/stages.py && uv run pytest -q tests/test_stages.py -k card 2>&1 | grep -E -o '[0-9]+ (failed|passed)'; " +
		"sed -i '' 's/\"enum\": \\[\"sketch\"\\]/\"enum\": [\"sketch\", \"card\"]/' src/k/stages.py && uv run pytest -q tests/test_stages.py -k card 2>&1 | grep -E -o '[0-9]+ (failed|passed)'"
	if p := feed(tAsk("x"), bash("a", cmd)+res("a", "1 failed\n1 passed")); len(p.Fixes) != 0 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
	other := strings.Replace(cmd, "src/k/stages.py && uv run pytest -q tests/test_stages.py -k card 2>&1 | grep -E -o '[0-9]+ (failed|passed)'; ", "tests/test_stages.py && uv run pytest -q tests/test_stages.py 2>&1 | tail -1; ", 1)
	if p := feed(tAsk("x"), bash("a", other)+res("a", "1 failed\n1 passed")); len(p.Fixes) != 1 {
		t.Errorf("a test edited, then the source: %+v", p.Fixes)
	}
}

func fixesOf(parts ...string) int { return len(feed(append([]string{tAsk("x")}, parts...)...).Fixes) }

func TestATerraformTestThatPassesAfterAPatchIsAFix(t *testing.T) {
	red := bash("a", "cd infra && cat > tests/dns.tftest.hcl <<'EOF'\nrun \"x\" {}\nEOF\nterraform init -backend=false -input=false > /dev/null && terraform test -no-color 2>&1 | tail -6") +
		res("a", "  run \"x\"... fail\n\nFailure! 0 passed, 1 failed, 8 skipped.")
	green := bash("g", "cd infra && "+pyEdit+"terraform fmt -recursive . && terraform validate -no-color | tail -2 && terraform test -no-color 2>&1 | tail -3") +
		res("g", "Success! The configuration is valid.\n\nSuccess! 9 passed, 0 failed.")
	p := feed(tAsk("x"), red, green)
	if len(p.Fixes) != 1 || !strings.Contains(p.Fixes[0].Text, "Failure!") || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestAConfigSwappedInAndCopiedBackIsNotAFix(t *testing.T) {
	cmd := "cp supabase/config.toml tmp/config.toml.branch && git show origin/main:supabase/config.toml > supabase/config.toml && npx vitest run test/tooling/x.test.ts 2>&1 | tail -4; " +
		"echo --- green; cp tmp/config.toml.branch supabase/config.toml; npx vitest run test/tooling/x.test.ts 2>&1 | tail -4"
	out := " Test Files  1 failed (1)\n      Tests  1 failed (1)\n--- green\n Test Files  1 passed (1)\n      Tests  1 passed (1)"
	if p := feed(tAsk("x"), bash("a", cmd)+res("a", out)); len(p.Fixes) != 0 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestAProjectScriptIsACheckWhenItsResultShowsOne(t *testing.T) {
	cmd := "(npm run db:reset > tmp/dbreset.log 2>&1; echo \"reset rc=$?\"); grep -iE 'error|warn|PASS|FAIL' tmp/dbreset.log | tail -8"
	red := bash("a", cmd) + res("a", "reset rc=1\nERROR:  function public.search(text) does not exist\nFAIL test-db/security/search_path.sql")
	green := bash("g", cmd) + res("g", "reset rc=0\nPASS test-db/security/search_path.sql All 25 tests passed.")
	if n := fixesOf(red, editA, green); n != 1 {
		t.Errorf("npm run db:reset: %d fixes", n)
	}
	if n := fixesOf(red, green); n != 0 {
		t.Errorf("no edit between: %d fixes", n)
	}
	other := bash("g", "npm run lint 2>&1 | tail -2") + res("g", "rc=0\nAll 3 tests passed.")
	if n := fixesOf(red, editA, other); n != 0 {
		t.Errorf("another script closed it: %d fixes", n)
	}
}

func TestAnUnknownProgramIsACheckOnlyByWhatItsResultShows(t *testing.T) {
	red := bash("a", "bundle exec rspec spec/models 2>&1 | tail -3") + res("a", "Finished in 0.4 seconds\n12 examples, 2 failures")
	green := bash("g", "bundle exec rspec spec/models 2>&1 | tail -3") + res("g", "Finished in 0.4 seconds\n12 examples, 0 failures")
	if n := fixesOf(red, editA, green); n != 1 {
		t.Errorf("rspec: %d fixes", n)
	}
	swift := bash("g", "swift test 2>&1 | tail -2") + res("g", "Executed 5 tests, with 0 failures (0 unexpected) in 0.2 seconds")
	if p := feed(tAsk("x"), red, editA, swift); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("another program closed it: %+v open %+v", p.Fixes, p.Open)
	}
	quiet := bash("g", "bundle exec rspec spec/models 2>&1 | grep -c pending") + res("g", "0")
	if p := feed(tAsk("x"), red, editA, quiet); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("a result with no marks closed it: %+v open %+v", p.Fixes, p.Open)
	}
	for name, part := range map[string]string{
		"grep":   bash("a", "grep -c passed tmp/t.log; echo rc=$?") + res("a", "0\nrc=1"),
		"status": bash("a", "gh pr checks 12 | tail -3") + res("a", "build  fail  1m\n1 failed, 2 passed"),
		"logs":   bash("a", "docker logs web 2>&1 | tail -3") + res("a", "error: connection refused\nError: upstream timed out"),
		"cat":    bash("a", "cat tmp/t.log | tail -2; echo exit=$?") + res("a", "FAILED tests/test_a.py::test_x\n1 failed in 0.1s\nexit=0"),
	} {
		if p := feed(tAsk("x"), part); len(p.Open) != 0 {
			t.Errorf("%s was read as a failing check: %+v", name, p.Open)
		}
	}
}

func TestCommonRunnersAreChecks(t *testing.T) {
	for name, c := range map[string][3]string{
		"cargo":  {"cargo test 2>&1 | tail -2", "test result: FAILED. 3 passed; 1 failed; 0 ignored", "test result: ok. 4 passed; 0 failed; 0 ignored"},
		"go":     {"cd hook && go test ./... 2>&1 | tail -3", "--- FAIL: TestX (0.00s)\nFAIL\tgithub.com/o/r/hook\t0.3s", "ok  \tgithub.com/o/r/hook\t0.3s"},
		"tsc":    {"npx tsc --noEmit > tmp/tsc.log 2>&1; echo rc=$?; head -5 tmp/tsc.log", "rc=2\nsrc/a.ts(3,1): error TS2304: Cannot find name 'x'.", "rc=0"},
		"eslint": {"npx eslint src > tmp/es.log 2>&1; echo rc=$?; tail -2 tmp/es.log", "rc=1\n✖ 2 problems (2 errors, 0 warnings)", "rc=0"},
		"jest":   {"npx jest src/a.test.ts 2>&1 | tail -4", "Tests:       1 failed, 2 passed, 3 total", "Tests:       3 passed, 3 total"},
		"vitest": {"pnpm exec vitest run test/a.test.ts 2>&1 | tail -4", " Test Files  1 failed (1)\n      Tests  1 failed | 2 passed (3)", " Test Files  1 passed (1)\n      Tests  3 passed (3)"},
		"pnpm":   {"pnpm test 2>&1 | tail -3", "Tests  2 failed | 5 passed (7)", "Tests  7 passed (7)"},
		"yarn":   {"yarn run typecheck 2>&1 | tail -3", "Found 2 errors in 1 file.", "Done in 2.31s.\nrc=0"},
		"gradle": {"./gradlew test 2>&1 | tail -3", "BUILD FAILED in 3s", "BUILD SUCCESSFUL in 3s"},
		"tfval":  {"terraform validate -no-color 2>&1 | tail -4", "Error: Unsupported argument\n\n  on main.tf line 3", "Success! The configuration is valid."},
	} {
		red, green := bash("a", c[0])+res("a", c[1]), bash("g", c[0])+res("g", c[2])
		if p := feed(tAsk("x"), red); len(p.Open) != 1 {
			t.Errorf("%s: the failure did not open: %+v", name, p.Open)
		}
		if n := fixesOf(red, editA, green); n != 1 {
			t.Errorf("%s: %d fixes", name, n)
		}
	}
}

func TestAnErrorWithNoCheckMarksIsNotClosedByAnUnknownProgramsPass(t *testing.T) {
	red := bash("a", "grep -c INT script.txt; kubrick breakdown script.txt | head -3") + tRes("a", "Exit code 2\ngrep: script.txt: No such file or directory", true)
	green := bash("g", "kubrick breakdown script.fountain > tmp/b.log 2>&1; echo rc=$?; tail -1 tmp/b.log") + res("g", "rc=0\n3 passed")
	if n := fixesOf(red, editA, green); n != 0 {
		t.Errorf("%d fixes", n)
	}
	db := bash("a", "sqlite3 tmp/x.db 'select count(*) from runs'; echo rc=$?") + res("a", "Error: no such table: runs\nrc=1")
	if p := feed(tAsk("x"), db); len(p.Open) != 0 {
		t.Errorf("a database client was read as a failing check: %+v", p.Open)
	}
}

func TestACommitOfTheFailingTestsKeepsTheFailureOpen(t *testing.T) {
	red := bash("a", "uv run pytest -q tests/test_infra.py 2>&1 | tail -1; (cd infra && terraform test -no-color > ../tmp/tf.log 2>&1; echo tftest=$?)") +
		res("a", "2 failed, 6 passed in 0.41s\ntftest=1")
	commit := bash("c", "cp tmp/tf.log tmp/red.log && git add tests/test_infra.py infra/tests && git commit -q -m \"Failing tests: budget alerts (#98)\" && echo committed") +
		res("c", "ok committed")
	edit := bash("e", "sed -i '' 's/alerts = \\[\\]/alerts = var.budget_alerts/' infra/budget.tf") + res("e", "")
	green := bash("g", "(cd infra && terraform validate -no-color | tail -1; echo validate=$?); make check > tmp/check-green.log 2>&1; rc=$?; echo check=$rc; grep -E 'passed|failed|All checks' tmp/check-green.log") +
		res("g", "Success! The configuration is valid.\nvalidate=0\ncheck=0\nAll checks passed!\n328 passed, 11 skipped in 41.2s")
	p := feed(tAsk("x"), red, commit, edit, green)
	if len(p.Fixes) != 1 || p.Fixes[0].Opened != 1 || !strings.Contains(p.Fixes[0].Text, "2 failed") {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}

const vitestLog = "npx vitest run tests/x.test.ts > tmp/va.log 2>&1; grep -B2 -A8 \"AssertionError\" tmp/va.log | head -20"

func TestACheckSentToALogIsReadFromTheCallThatShowsTheLog(t *testing.T) {
	red := bash("a", vitestLog) + res("a", "AssertionError: expected 5 to be 6 // Object.is equality\n\n- Expected\n+ Received")
	quiet := bash("q", vitestLog) + res("q", "(Bash completed with no output)")
	show := bash("s", "grep -E \"×|✓|Tests|Error|expected\" tmp/va.log | head") + res("s", "      Tests  6 passed (6)")
	p := feed(tAsk("x"), red, editA, quiet)
	if len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Fatalf("before the log is read: fixes = %+v open = %+v", p.Fixes, p.Open)
	}
	if p = feed(tAsk("x"), red, editA, quiet, show); len(p.Fixes) != 1 || !strings.Contains(p.Fixes[0].Cmd, "vitest run") || !strings.Contains(p.Fixes[0].Text, "AssertionError") {
		t.Errorf("fixes = %+v", p.Fixes)
	}
	other := bash("s", "grep -E \"Tests\" tmp/other.log | head") + res("s", "      Tests  6 passed (6)")
	if n := fixesOf(red, editA, quiet, other); n != 0 {
		t.Errorf("another file's marks closed it: %d fixes", n)
	}
	still := bash("s", "tail -3 tmp/va.log") + res("s", " Test Files  1 failed (1)\n      Tests  1 failed | 5 passed (6)")
	if p = feed(tAsk("x"), red, editA, quiet, still); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("a log that shows failures: fixes = %+v open = %+v", p.Fixes, p.Open)
	}
	if n := fixesOf(red, editA, show); n != 0 {
		t.Errorf("a log read with no run of the check since the failure: %d fixes", n)
	}
}

func TestAResultThatStillCountsFailuresIsNotAPass(t *testing.T) {
	both := bash("k", "uv run pytest tests/test_a.py -q -k one 2>&1 | tail -1; uv run pytest tests/test_a.py -q 2>&1 | tail -1") +
		res("k", "1 passed, 3 deselected in 0.10s\n2 failed, 5 passed in 0.30s")
	if p := feed(tAsk("x"), redA, editA, both); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestAnUnmarkedResultWithTextIsNotAPass(t *testing.T) {
	red := bash("a", "cd hook && go build ./...") + tRes("a", "Exit code 1\n./x.go:3:1: syntax error: unexpected }", true)
	text := bash("k", "cd hook && go build ./... && grep -n \"func main\" main.go") + res("k", "12:func main() {")
	if p := feed(tAsk("x"), red, editA, text); len(p.Fixes) != 0 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestALintFailureIsNotClosedByACallThatRunsNoLint(t *testing.T) {
	red := bash("a", "uv run pytest -q 2>&1 | tail -1; uv run ruff check src tests 2>&1 | head -3") +
		res("a", "12 passed in 0.30s\nE501 Line too long (106 > 100)\n  --> src/roster.py:58:101")
	narrow := bash("k", "uv run pytest tests/test_clubs.py -q 2>&1 | tail -1") + res("k", "7 passed in 3.22s")
	lint := bash("g", "uv run ruff check src tests && uv run pytest -q 2>&1 | tail -1") + res("g", "All checks passed!\n12 passed in 0.31s")
	quiet := bash("g", "uv run ruff check -q src tests && uv run pytest -q 2>&1 | tail -1") + res("g", "12 passed in 0.31s")
	if p := feed(tAsk("x"), red, editA, narrow); len(p.Fixes) != 0 || len(p.Open) != 1 {
		t.Errorf("tests alone: fixes = %+v open = %+v", p.Fixes, p.Open)
	}
	if n := fixesOf(red, editA, narrow, lint); n != 1 {
		t.Errorf("then lint: %d fixes", n)
	}
	if n := fixesOf(red, editA, quiet); n != 1 {
		t.Errorf("quiet lint ahead of the tests: %d fixes", n)
	}
}

const checkToLog = "make check > tmp/check.log 2>&1; echo \"check rc=$?\"; grep -E \"FAILED|FAIL |^E  \" tmp/check.log | head -8"

func TestAnRcEchoClosesAFailureThatFollowedACountedOne(t *testing.T) {
	first := bash("a", "uv run ruff format -q . ; uv run pytest -q 2>&1 | tail -3") + res("a", "FAILED tests/test_c.py::test_every_stack - AssertionError\n1 failed, 40 passed in 0.9s")
	second := bash("r", "uv run --no-project python - <<'EOF'\nimport pathlib\nt = pathlib.Path(\"tests/test_c.py\"); s = t.read_text()\nassert 'x' in s, \"pattern\"\nt.write_text(s)\nEOF\nuv run ruff format -q . ; git status --short; "+checkToLog) +
		res("r", "Traceback (most recent call last):\n  File \"<stdin>\", line 4, in <module>\nAssertionError: pattern\n M tests/test_c.py\ncheck rc=2\nE           AssertionError: assert ['a'] == ['a', 'b']")
	again := bash("r", "cd /p && uv run ruff format -q . ; git status --short; "+checkToLog)
	green := bash("g", "sed -i '' '27d' tests/test_c.py && uv run ruff format -q . ; git status --short; "+checkToLog) + res("g", " M RUNBOOK.md\n M tests/test_c.py\ncheck rc=0")
	p := feed(tAsk("x"), first, second, again, green, bash("g", "cd /p && sed -i '' '27d' tests/test_c.py && "+checkToLog))
	if len(p.Fixes) != 1 || len(p.Open) != 0 {
		t.Errorf("fixes = %+v open = %+v", p.Fixes, p.Open)
	}
}

func TestAnEmptyResultBehindAFilterIsNotAPass(t *testing.T) {
	dup := func(id, cmd string) string { return bash(id, "cd /p && "+cmd) }
	c1 := pyEdit + "npx tsc --noEmit && npx eslint . && npx vitest run > tmp/v.log 2>&1; echo rc=$?; grep -E \"×|Tests \" tmp/v.log | head -5"
	c2 := pyEdit + "grep -n \"length\" tests/b.test.ts; npx vitest run tests/a.test.ts 2>&1 | grep -E \"Expected|Received|expected\" | head -4"
	c4 := "grep -E \"×|✓|Tests|Error|expected\" tmp/va.log | head"
	p := feed(tAsk("x"),
		bash("a", c1), res("a", "tests/b.test.ts\n  64:69  error  Expected an assignment  no-unused-expressions\n\n✖ 1 problem (1 error, 0 warnings)\n\nrc=1\n   × wall hits land 178ms\n      Tests  1 failed | 67 passed (68)"), dup("a", c1),
		bash("b", c2), res("b", picNoOut), dup("b", c2),
		bash("c", vitestLog), res("c", picNoOut), dup("c", vitestLog),
		bash("d", c4), res("d", "      Tests  6 passed (6)"), dup("d", c4))
	if len(p.Fixes) != 1 || p.Fixes[0].At != 4 || p.Fixes[0].Opened != 1 {
		t.Errorf("fixes = %+v", p.Fixes)
	}
}
