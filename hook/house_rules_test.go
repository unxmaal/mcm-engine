package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

const houseRulesFile = "../examples/hook-rules/house-rules.json"

// houseRules loads the example file through MCM_RULES_FILE, without the rows named.
func houseRules(t *testing.T, root string, without ...string) *ruleTable {
	t.Helper()
	raw, err := os.ReadFile(houseRulesFile)
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	var kept []any
	dropped := 0
	for _, r := range doc["rules"].([]any) {
		if has(without, r.(map[string]any)["id"].(string)) {
			dropped++
			continue
		}
		kept = append(kept, r)
	}
	if dropped != len(without) {
		t.Fatalf("the example file has no row for one of %v", without)
	}
	doc["rules"] = kept
	out, _ := json.Marshal(doc)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, string(out)))
	return rulesFor(root)
}

// houseProject is a project outside /tmp, where a Linux t.TempDir would put it.
func houseProject(t *testing.T) string {
	t.Helper()
	base, err := filepath.Abs(filepath.Join("..", "tmp"))
	if err != nil || os.MkdirAll(base, 0o755) != nil {
		t.Fatal("no tmp directory in the repository")
	}
	root, err := os.MkdirTemp(base, "house.")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(root) })
	root, _ = resolve(root)
	if at := slashed(root); pathUnder(at, "/tmp") || pathUnder(at, "/private/tmp") {
		t.Skip("the repository itself is under /tmp")
	}
	for _, d := range []string{".git", ".claude"} {
		os.MkdirAll(filepath.Join(root, d), 0o755)
	}
	return root
}

type houseCase struct {
	tool  string
	input map[string]any
	want  string
}

func checkHouse(t *testing.T, root, row string, cases []houseCase) {
	t.Helper()
	with, without := houseRules(t, root), houseRules(t, root, row)
	fired := false
	for _, c := range cases {
		if got := outcomeOf(with, c.tool, c.input, map[string]any{}, root); got != c.want {
			t.Errorf("%s %v: %q, want %q", c.tool, c.input, got, c.want)
		}
		if c.want == "" {
			continue
		}
		fired = true
		if got := outcomeOf(without, c.tool, c.input, map[string]any{}, root); got != "" {
			t.Errorf("without %s, %s %v still gives %q", row, c.tool, c.input, got)
		}
	}
	if !fired {
		t.Errorf("no case fires %s", row)
	}
}

func editIn(path string) map[string]any {
	return map[string]any{"file_path": path, "old_string": "a", "new_string": "b"}
}

func TestTheHouseRulesAreNotInTheBinary(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	house := houseRules(t, root)
	if len(house.rules) != len(rowCommands)+8 {
		t.Errorf("%d rows with the example file, want %d", len(house.rules), len(rowCommands)+8)
	}
	embedded := map[string]bool{}
	for _, r := range loadRules(embeddedRules).rules {
		embedded[r.ID] = true
	}
	for _, r := range house.rules[len(rowCommands):] {
		if embedded[r.ID] {
			t.Errorf("house row %s is embedded", r.ID)
		}
	}
}

func TestHouseRuleTmpWorkingFile(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	checkHouse(t, root, "tmp-working-file", []houseCase{
		{"Write", fileIn("/tmp/notes.txt"), "deny:tmp-working-file"},
		{"Edit", editIn("/private/tmp/claude/s/scratchpad/a.py"), "deny:tmp-working-file"},
		{"MultiEdit", fileIn("/tmp/a/b.go"), "deny:tmp-working-file"},
		{"Write", fileIn(filepath.Join(root, "tmp", "task.x1", "notes.txt")), ""},
		{"Write", fileIn("/tmpfiles/a.txt"), ""},
		{"Edit", editIn(filepath.Join(root, "src", "tmp.txt")), ""},
	})
}

func TestHouseRuleTmpWorkingFileBash(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	var cases []houseCase
	for _, cmd := range []string{
		"mktemp", "mktemp -d", "d=$(mktemp -d)", "mktemp -d -t task", "mktemp /tmp/task.XXXXXX", "mktemp -d --tmpdir=/tmp x.XXXXXX",
		"echo hi > /tmp/out.log", "make check >>/tmp/check.log 2>&1", "pytest -q 2>/tmp/err.log", "go test ./... &> /private/tmp/t.log",
		"ls | tee /tmp/list.txt", "ls | sudo tee -a /private/tmp/list.txt", "cat > /tmp/script.sh <<'EOF'\necho hi\nEOF",
		"cp a /tmp/b", "cp -r build /private/tmp/", "mv out.log /tmp", "touch /tmp/x", "mkdir -p /tmp/work/a", "install -m 644 a /tmp/a",
		"curl -s -o /tmp/x.json https://example.com/x", "dd if=a of=/tmp/b", "mktemp -p /tmp x.XXXX", "rsync -a build/ /tmp/build/",
		"cp a /tmp/b 2>/dev/null", "make build && cp out/bin /tmp/bin && ls", "sudo cp a /tmp/b", "wget -q -O /tmp/x https://example.com/x",
	} {
		cases = append(cases, houseCase{"Bash", bashIn(cmd), "deny:tmp-working-file-bash"})
	}
	for _, cmd := range []string{
		"cat /tmp/x.log", "grep -c foo < /tmp/x.log", "ls /tmp", "diff /tmp/a tmp/b > tmp/diff.txt", "mktemp -d tmp/task.XXXXXX",
		"mktemp -d " + filepath.ToSlash(root) + "/tmp/task.XXXXXX", "echo hi > tmp/out.log", "ls | tee tmp/list.txt", "echo '> /tmp/x'",
		"echo mktemp", "cp /tmp/a tmp/a", "make check > tmp/check.log 2>&1; tail -3 tmp/check.log",
		"mktemp -p tmp x.XXXX", "mktemp -d --tmpdir=tmp task.XXXXXX", "mktemp -dp tmp", "mv /tmp/a tmp/", "rsync -a /tmp/x/ tmp/x/",
		"cp /tmp/a /tmp/b tmp", "curl -s https://example.com/tmp/x -o tmp/x.json", "touch tmp/x", "dd if=/tmp/a of=tmp/b",
	} {
		cases = append(cases, houseCase{"Bash", bashIn(cmd), ""})
	}
	checkHouse(t, root, "tmp-working-file-bash", cases)
}

func TestHouseRuleRulesDirFile(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	home := filepath.Join(root, "home")
	t.Setenv("HOME", home)
	t.Setenv("USERPROFILE", home)
	checkHouse(t, root, "rules-dir-file", []houseCase{
		{"Write", fileIn(filepath.Join(root, "rules", "new-rule.txt")), "deny:rules-dir-file"},
		{"Edit", editIn("rules/sub/old-rule.md"), "deny:rules-dir-file"},
		{"Write", fileIn(filepath.Join(home, "projects", "rules", "x.txt")), "deny:rules-dir-file"},
		{"Write", fileIn(filepath.Join(root, "src", "rules", "a.txt")), ""},
		{"Edit", editIn(filepath.Join(root, "hook", "rules.json")), ""},
		{"Write", fileIn(filepath.Join(root, "rules.txt")), ""},
	})
}

func TestHouseRuleNewMdFile(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	readme := filepath.Join(root, "README.md")
	os.WriteFile(readme, []byte("x"), 0o644)
	checkHouse(t, root, "new-md-file", []houseCase{
		{"Write", fileIn(filepath.Join(root, "NOTES.md")), "ask:new-md-file"},
		{"Write", fileIn("docs/plan.MD"), "ask:new-md-file"},
		{"Write", fileIn(readme), ""},
		{"Edit", editIn(readme), ""},
		{"Edit", editIn(filepath.Join(root, "CHANGELOG.md")), ""},
		{"Write", fileIn(filepath.Join(root, "notes.txt")), ""},
	})
}

func TestHouseRuleFetchBeforeBranch(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	var cases []houseCase
	for _, cmd := range []string{"git switch -c fix-1", "git checkout -b fix-1 origin/main", "git -C . worktree add -b fix-1 tmp/wt", "git switch --create x",
		"echo start && git checkout -B x"} {
		cases = append(cases, houseCase{"Bash", bashIn(cmd), "ask:fetch-before-branch"})
	}
	for _, cmd := range []string{"git switch main", "git checkout main", "git worktree add tmp/wt main", "git fetch origin && git switch -c fix-1",
		"git pull --ff-only; git checkout -b x", "git branch -a"} {
		cases = append(cases, houseCase{"Bash", bashIn(cmd), ""})
	}
	checkHouse(t, root, "fetch-before-branch", cases)

	for name, table := range map[string]*ruleTable{"with": houseRules(t, root), "without": houseRules(t, root, "fetch-seen")} {
		s := map[string]any{}
		outcomeOf(table, "Bash", bashIn("git fetch origin"), s, root)
		want := map[string]string{"with": "", "without": "ask:fetch-before-branch"}[name]
		if got := outcomeOf(table, "Bash", bashIn("git switch -c fix-1"), s, root); got != want {
			t.Errorf("%s fetch-seen, a branch after a fetch: %q, want %q", name, got, want)
		}
	}
}

func TestHouseRuleIssueBeforeCode(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	src := filepath.Join(root, "src", "a.py")
	checkHouse(t, root, "issue-before-code", []houseCase{
		{"Edit", editIn(src), "inject:issue-before-code"},
		{"Write", fileIn("hook/new.go"), "inject:issue-before-code"},
		{"MultiEdit", fileIn(filepath.Join(root, "web", "app.tsx")), "inject:issue-before-code"},
		{"Edit", editIn(filepath.Join(root, "notes.txt")), ""},
		{"Edit", editIn(filepath.Join(root, "README.md")), ""},
		{"Edit", editIn("/elsewhere/project/a.py"), ""},
	})

	table := houseRules(t, root)
	s := map[string]any{}
	if got := outcomeOf(table, "Edit", editIn(src), s, root); got != "inject:issue-before-code" {
		t.Errorf("first edit: %q", got)
	}
	if got := outcomeOf(table, "Edit", editIn(src), s, root); got != "" {
		t.Errorf("the row spoke twice in one session: %q", got)
	}
	for cmd, want := range map[string]string{
		"gh issue view 300":                "",
		"gh issue create --title x":        "",
		"git commit -q -m 'Fix it (#300)'": "",
		"git commit -q -m \"$(cat <<'EOF'\nFix it (#300)\n\nBody.\nEOF\n)\"": "",
		"git commit -F - <<'EOF'\nFix it\n\nCloses #300\nEOF":                "",
		"cat <<'EOF'\n#300\nEOF":                                             "inject:issue-before-code",
		"git commit -F - <<'EOF'\nFix it\nEOF":                               "inject:issue-before-code",
		"gh pr create --title 'Fix (#300)'":                                  "",
		"git commit -m 'Fix it'":                                             "inject:issue-before-code",
		"gh issue list":                                                      "inject:issue-before-code",
		"gh pr list":                                                         "inject:issue-before-code",
		"echo '#300'":                                                        "inject:issue-before-code",
	} {
		for name, tbl := range map[string]*ruleTable{"with": table, "without": houseRules(t, root, "issue-seen")} {
			s := map[string]any{}
			outcomeOf(tbl, "Bash", bashIn(cmd), s, root)
			expect := want
			if name == "without" {
				expect = "inject:issue-before-code"
			}
			if got := outcomeOf(tbl, "Edit", editIn(src), s, root); got != expect {
				t.Errorf("%s issue-seen, an edit after %q: %q, want %q", name, cmd, got, expect)
			}
		}
	}
}
