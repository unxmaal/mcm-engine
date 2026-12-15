package main

import (
	"os"
	"path/filepath"
	"strings"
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

const junkCommand = `gh pr view 12 --jq '.headRefOid | select(.tool_input)' && curl -s -d '{"hook_event_name": "PreToolUse", "permission_mode": "x"}' http://localhost:1 ; python3 -c "import json; print(json.load(open('b0pn02n7a.output'))['session_id'])"
cat > notes.txt <<'EOF'
{"transcript_path": "x", "stop_hook_active": true}
jq '.additionalContext' | to_entries ; hookSpecificOutput
EOF
uv run pytest -k follow_type`

var junkWords = []string{"headRefOid", "tool_input", "hook_event_name", "permission_mode", "session_id",
	"transcript_path", "stop_hook_active", "additionalContext", "to_entries", "hookSpecificOutput", "b0pn02n7a", "json", "select", "PreToolUse"}

func holdsWord(queries []string, word string) bool {
	for _, q := range queries {
		for _, w := range wordRE.FindAllString(q, -1) {
			if strings.EqualFold(w, word) {
				return true
			}
		}
	}
	return false
}

func TestWhatACommandQuotesOrFeedsAProgramIsNotALookupWord(t *testing.T) {
	call := map[string]any{"tool_name": "Bash", "tool_input": map[string]any{"command": junkCommand}}
	words := callWords("Bash", "Bash", map[string]any{"command": junkCommand})
	p := feed(tAsk("yes please"), bash("b1", junkCommand), tRes("b1", "ok", false))
	fromCall, _ := buildQueriesFrom(nil, "", call)
	fromBoth, _ := buildQueriesFrom(p, "", call)
	for name, got := range map[string][]string{"words of the call": words, "the picture": p.Words,
		"queries of the call": fromCall, "queries": fromBoth} {
		for _, junk := range junkWords {
			if holdsWord(got, junk) {
				t.Errorf("%s hold %q: %v", name, junk, got)
			}
		}
	}
	if !has(words, "follow_type") || !has(p.Words, "follow_type") || !has(fromBoth, "follow_type") {
		t.Errorf("a bare word of the command is lost: %v, %v, %v", words, p.Words, fromBoth)
	}
	if !holdsWord(fromCall, "pytest") || !holdsWord(fromCall, "gh") {
		t.Errorf("the programs run are lost: %v", fromCall)
	}
}

func TestAJunkWordIsStillALookupWordWhenItIsWhatIsRun(t *testing.T) {
	for _, cmd := range []string{"to_entries --all", "hook_event_name", "./bin/headRefOid --fast", "tool_input list && b0pn02n7a"} {
		q, src := buildQueriesFrom(nil, "", map[string]any{"tool_name": "Bash", "tool_input": map[string]any{"command": cmd}})
		prog := fileTopic(strings.Fields(cmd)[0])
		if i := at(q, prog); i < 0 || src[i] != "call" {
			t.Errorf("%q is run by %q and is not a query: %v", prog, cmd, q)
		}
	}
	words := callWords("Bash", "Bash", map[string]any{"command": "deploy --field tool_input --ref headRefOid"})
	if !has(words, "tool_input") || !has(words, "headRefOid") {
		t.Errorf("bare arguments are lost: %v", words)
	}
}

func TestLookupKeepsWhatAdmissionDropsOnPurpose(t *testing.T) {
	root := project(t)
	cmd := "uv run pytest tests/test_ledger.py -k refunds"
	lookup := lookupTerms("Bash", map[string]any{"command": cmd})
	admission := admitTerms("Bash", map[string]any{"command": cmd}, root).terms
	if !contains(lookup, "test_ledger") || contains(admission, "test_ledger") {
		t.Errorf("path argument: lookup %v, admission %v", lookup, admission)
	}
	name := strings.ToLower(filepath.Base(root))
	cmd = "make -C ../" + name + "/" + name + ".mk"
	if lookup = lookupTerms("Bash", map[string]any{"command": cmd}); !contains(lookup, name) {
		t.Errorf("a word that names the project is dropped from the lookup: %v", lookup)
	}
	if admission = admitTerms("Bash", map[string]any{"command": cmd}, root).terms; contains(admission, name) {
		t.Errorf("admission keeps the project's name: %v", admission)
	}
	quoted := `psql -c "select 1" && sh -c 'terraform apply'`
	if got := admitTerms("Bash", map[string]any{"command": quoted}, root).terms; strings.Join(got, " ") != strings.Join(lookupTerms("Bash", map[string]any{"command": quoted}), " ") {
		t.Errorf("the two readings of a quoted command differ: %v", got)
	}
}
