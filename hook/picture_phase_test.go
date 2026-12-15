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
