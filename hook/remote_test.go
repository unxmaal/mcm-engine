package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func newRepo(t *testing.T, dir string, remote bool) string {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	calls := [][]string{{"init", "-q"}}
	if remote {
		calls = append(calls, []string{"remote", "add", "origin", "https://example.invalid/r.git"})
	}
	for _, args := range calls {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
	}
	return dir
}

func TestFetchBeforeBranchIsNotAskedWhereThereIsNoRemote(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	alone := newRepo(t, filepath.Join(root, "alone"), false)
	shared := newRepo(t, filepath.Join(root, "shared"), true)
	table := houseRules(t, root)
	const ask = "ask:fetch-before-branch"
	for _, c := range []struct{ cwd, cmd, want string }{
		{alone, "git switch -c x", ""},
		{alone, "git worktree add -q tmp/wt -b x main", ""},
		{shared, "git switch -c x", ask},
		{shared, "git -C ../alone worktree add -b x tmp/wt main", ""},
		{alone, "git -C ../shared checkout -b x", ask},
		{shared, "cd ../alone && git checkout -b x", ""},
		{alone, "cd ../shared && git checkout -b x", ask},
		{alone, "git switch -c x && git -C ../shared switch -c x", ask},
		{shared, "git -C ../not-there switch -c x", ask},
	} {
		if got := outcomeOf(table, "Bash", bashIn(c.cmd), map[string]any{}, c.cwd); got != c.want {
			t.Errorf("in %s, %s: %q, want %q", filepath.Base(c.cwd), c.cmd, got, c.want)
		}
	}
}

func TestARemoteConditionCanAskForNoneAndNeedsAProgram(t *testing.T) {
	quietHook(t)
	root := houseProject(t)
	alone := newRepo(t, filepath.Join(root, "alone"), false)
	shared := newRepo(t, filepath.Join(root, "shared"), true)
	t.Setenv("MCM_RULES_FILE", rulesFile(t, `{"rules": [
		{"id": "local", "tool": "Bash", "action": "deny", "reason": "x", "when": {"program": ["git"], "sub": [["push"]], "remote": false}},
		{"id": "loose", "tool": "Bash", "action": "deny", "reason": "x", "when": {"remote": true}}]}`))
	table := rulesFor(root)
	for cwd, want := range map[string]string{alone: "deny:local", shared: ""} {
		if got := outcomeOf(table, "Bash", bashIn("git push"), map[string]any{}, cwd); got != want {
			t.Errorf("%s: %q, want %q", filepath.Base(cwd), got, want)
		}
	}
}
