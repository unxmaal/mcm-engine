package main

import (
	"os"
	"path/filepath"
	"testing"
)

func mkdirs(t *testing.T, parts ...string) string {
	t.Helper()
	dir := filepath.Join(parts...)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestAFileTheToolsMadeIsToldFromOneTheWorkIsAbout(t *testing.T) {
	root := project(t)
	bare, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	nested := mkdirs(t, root, "tmp", "wt-9")
	mkdirs(t, nested, ".git")
	for _, path := range []string{
		filepath.Join(root, "tmp", "tool-route", "run.log"),
		filepath.Join(root, "tmp", "task-1", "deep", "replay.py"),
		filepath.Join(root, "scratch", "notes.py"),
		filepath.Join(root, "Temp", "probe.go"),
		filepath.Join(bare, "claude", "session", "tasks", "bdwaopfxs.output"),
		filepath.Join(bare, "projects", "p", "tool-results", "listing.txt"),
		filepath.Join(bare, "claude", "s", "scratchpad", "draft.py"),
		filepath.Join(root, "out", "3f2a9c1e-77aa-4c1b-9d2e-0a1b2c3d4e5f.json"),
		filepath.Join(root, "out", "9f86d081884c7d65.bin"),
		filepath.Join(root, "logs", "b0pn02n7a.output"),
		"tmp/lookup/replay.sh",
	} {
		if !generatedPath(path) {
			t.Errorf("%s is read as a file of the work", path)
		}
	}
	for _, path := range []string{
		filepath.Join(root, "hook", "prepare.go"),
		filepath.Join(root, "src", "billing", "ledger.py"),
		filepath.Join(nested, "hook", "prepare.go"),
		filepath.Join(root, "roles", "web", "tasks", "main.yml"),
		filepath.Join(root, "src", "template", "render.py"),
		filepath.Join(root, "src", "csv2json.py"),
		filepath.Join(root, "src", "utf8to16.c"),
		filepath.Join(root, "src", "sha256sum.go"),
		filepath.Join(root, "src", "base64url.py"),
		filepath.Join(root, "src", "decade10.py"),
		filepath.Join(root, "src", "feedback.py"),
		"/repo/src/billing/ledger.py",
		"hook/prepare.go",
		"roles/web/tasks/main.yml",
		"",
	} {
		if generatedPath(path) {
			t.Errorf("%s is read as a file the tools made", path)
		}
	}
}

func TestABackslashScratchPathIsStillScratch(t *testing.T) {
	old := pathSep
	pathSep = '\\'
	defer func() { pathSep = old }()
	if !generatedPath(`C:\Users\x\AppData\Local\Temp\claude\tasks\run.output`) {
		t.Error("a Windows temp path is read as a file of the work")
	}
	if generatedPath(`C:\repo\src\billing\ledger.py`) {
		t.Error("a Windows source path is read as scratch")
	}
}

func TestAScratchFileGivesNoLookupWordAndAnOrdinaryFileStillDoes(t *testing.T) {
	root := project(t)
	bare, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	task := filepath.Join(bare, "claude", "s", "tasks", "bdwaopfxs.output")
	p := feed(
		tAsk("yes please"),
		tUse("r1", "Read", map[string]any{"file_path": filepath.Join(root, "src", "ledger.py")}),
		tRes("r1", "ok", false),
		tUse("r2", "Read", map[string]any{"file_path": filepath.Join(root, "src", "invoice.py")}),
		tRes("r2", "ok", false),
		tUse("r3", "Read", map[string]any{"file_path": filepath.Join(root, "tmp", "tool-route", "digest.log")}),
		tRes("r3", "ok", false),
		tUse("r4", "Read", map[string]any{"file_path": task}),
		tRes("r4", "ok", false),
	)
	q, src := buildQueriesFrom(p, "", nil)
	for _, junk := range []string{"bdwaopfxs", "digest"} {
		if at(q, junk) >= 0 {
			t.Errorf("%q from a scratch path is a query: %v", junk, q)
		}
	}
	for _, want := range []string{"ledger", "invoice"} {
		if i := at(q, want); i < 0 || src[i] != "file" {
			t.Errorf("%q should be a file query, scratch files must not use up its place: %v %v", want, q, src)
		}
	}
	for _, call := range []map[string]any{
		{"tool_name": "Write", "tool_input": map[string]any{"file_path": filepath.Join(root, "tmp", "probe-353", "gatecheck.py"), "content": "x"}},
		{"tool_name": "Bash", "tool_input": map[string]any{"command": "cat " + task + " " + filepath.Join(root, "tmp", "probe-353", "gatecheck.py")}},
	} {
		q, _ := buildQueriesFrom(nil, "", call)
		for _, junk := range []string{"bdwaopfxs", "gatecheck", "probe-353", "tasks"} {
			if at(q, junk) >= 0 {
				t.Errorf("%q from a scratch path in a %v call is a query: %v", junk, call["tool_name"], q)
			}
		}
	}
	q, src = buildQueriesFrom(nil, "", map[string]any{"tool_name": "Bash",
		"tool_input": map[string]any{"command": "uv run pytest " + filepath.Join(root, "tests", "test_ledger.py")}})
	if i := at(q, "test_ledger"); i < 0 || src[i] != "call" {
		t.Errorf("an ordinary path argument is no longer a query: %v", q)
	}
}
