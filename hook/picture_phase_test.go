package main

import "testing"

func TestAStoreToTheKnowledgeBaseIsWrapUp(t *testing.T) {
	edit := tUse("c", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("c", "ok", false)
	for _, tool := range []string{"add_rule", "add_knowledge", "add_negative", "record_decision", "promote_to_rule", "save_snapshot"} {
		if got := phaseOf(tAsk("x"), edit, tUse("k", "mcp__kb__"+tool, map[string]any{}), tRes("k", `{"result":"Rule added: x"}`, false)); got != "wrap-up" {
			t.Errorf("%s: %q", tool, got)
		}
	}
	for _, tool := range []string{"search", "get_entry", "report_error", "link_knowledge", "session_start"} {
		if got := phaseOf(tAsk("x"), edit, tUse("k", "mcp__kb__"+tool, map[string]any{}), tRes("k", "ok", false)); got != "edit" {
			t.Errorf("%s keeps the phase it found: %q", tool, got)
		}
	}
	if got := phaseOf(tAsk("x"), edit, tUse("k", "add_rule", map[string]any{}), tRes("k", "ok", false)); got != "edit" {
		t.Errorf("a tool that is not a server's is not a store: %q", got)
	}
	fail := bash("a", "uv run pytest tests/test_a.py -q") + tRes("a", "Exit code 1\n1 failed", true)
	p := feed(tAsk("x"), fail, tUse("k", "mcp__kb__add_rule", map[string]any{}), tRes("k", "ok", false))
	if len(p.Open) != 1 || p.Phase != "wrap-up" {
		t.Fatalf("a store closes no failure: %s %+v", p.Phase, p.Open)
	}
	p.feed([]byte(tUse("r", "Read", map[string]any{"file_path": "/p/a.py"}) + tRes("r", "x", false)))
	if p.Phase != "debug" {
		t.Fatalf("reading after the store, with the failure still open: %s", p.Phase)
	}
}

func TestAResultThatIsATrackerLinkIsWrapUp(t *testing.T) {
	look := tUse("r", "Read", map[string]any{"file_path": "/p/a.py"}) + tRes("r", "x", false)
	comment := bash("a", `gh issue comment 13 -R o/r --body "Decision: leave it as it is."`)
	if got := phaseOf(tAsk("keep it as it is"), comment, tRes("a", "https://github.com/o/r/issues/13#issuecomment-7199019274", false)); got != "wrap-up" {
		t.Errorf("an issue comment: %q", got)
	}
	split := bash("b", "cd /p && d=$(mktemp -d tmp/split.XXXXXX) && cat > \"$d/new.md\" <<'EOF'\nSplit from #198.\nEOF\n"+
		"url=$(gh issue create --title \"move state\" --body-file \"$d/new.md\") && echo \"$url\" && gh issue edit 198 --body-file \"$d/old.md\"")
	if got := phaseOf(tAsk("split it"), look, split, tRes("b", "https://github.com/o/r/issues/225\nhttps://github.com/o/r/issues/198\n", false)); got != "wrap-up" {
		t.Errorf("an issue made from a body file: %q", got)
	}
	if got := phaseOf(tAsk("x"), look, bash("c", "glab mr create --fill"), tRes("c", "Creating merge request\n\nhttps://gitlab.com/o/r/-/merge_requests/7\n", false)); got != "wrap-up" {
		t.Errorf("another tracker: %q", got)
	}
	for name, res := range map[string]string{
		"a link inside a sentence": "see https://github.com/o/r/issues/13 for the history",
		"a list of open requests":  "12\tFix the parser\thttps://github.com/o/r/pull/12\tOPEN",
		"a page that is no ticket": "https://github.com/o/r/actions/runs/45707262796",
	} {
		if got := phaseOf(tAsk("x"), bash("d", "gh pr list"), tRes("d", res, false)); got != "explore" {
			t.Errorf("%s: %q", name, got)
		}
	}
	if got := phaseOf(tAsk("x"), comment, tRes("a", "Exit code 1\nhttps://github.com/o/r/issues/13\n", true)); got == "wrap-up" {
		t.Errorf("a call that failed: %q", got)
	}
	if got := phaseOf(tAsk("x"), tUse("r", "Read", map[string]any{"file_path": "/p/notes.txt"}), tRes("r", "https://github.com/o/r/issues/13", false)); got != "explore" {
		t.Errorf("a file that holds a link: %q", got)
	}
	fail := bash("f", "uv run pytest tests/test_a.py -q") + tRes("f", "Exit code 1\n1 failed", true)
	if p := feed(tAsk("x"), fail, comment, tRes("a", "https://github.com/o/r/issues/13#issuecomment-1", false)); len(p.Open) != 1 {
		t.Errorf("a comment closes no failure: %+v", p.Open)
	}
}

func TestClearingScratchAfterWrapUpIsStillWrapUp(t *testing.T) {
	commit := bash("w", "git add a.py && git commit -q -m done") + tRes("w", "ok", false)
	rm := bash("d", "rm -rf tmp/bs-prod.KqRzEz") + tRes("d", "(Bash completed with no output)", false)
	if got := phaseOf(tAsk("x"), commit, rm); got != "wrap-up" {
		t.Errorf("a removal after a commit: %q", got)
	}
	issue := bash("i", "gh issue create --title t --body b") + tRes("i", "https://github.com/o/r/issues/225\n", false)
	if got := phaseOf(tAsk("x"), issue, bash("d", "cd /p && rm -f tmp/a.md tmp/b.md; rmdir tmp/split"), tRes("d", "", false)); got != "wrap-up" {
		t.Errorf("removals after a ticket: %q", got)
	}
	edit := tUse("c", "Edit", map[string]any{"file_path": "/p/a.py"}) + tRes("c", "ok", false)
	for name, parts := range map[string][]string{
		"a removal in the middle of work":   {edit, bash("l", "ls"), tRes("l", "x", false), rm},
		"a removal with a write after wrap": {commit, bash("d", "rm -f a.txt && cat > b.txt <<'EOF'\nx\nEOF"), tRes("d", "", false)},
		"a move after wrap":                 {commit, bash("d", "mv a.py b.py"), tRes("d", "", false)},
	} {
		if got := phaseOf(append([]string{tAsk("x")}, parts...)...); got != "edit" {
			t.Errorf("%s: %q", name, got)
		}
	}
	fail := bash("f", "uv run pytest tests/test_a.py -q") + tRes("f", "Exit code 1\n1 failed", true)
	p := feed(tAsk("x"), fail, tUse("k", "mcp__kb__add_rule", map[string]any{}), tRes("k", "ok", false), bash("d", "rm tests/test_b.py"), tRes("d", "", false))
	if len(p.Open) != 1 || !p.Open[0].Edited {
		t.Errorf("the removal still counts as a change to an open failure: %+v", p.Open)
	}
}
