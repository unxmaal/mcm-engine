package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const workWhy = " (the tracker's file; the tracker was not asked; none is above the session's directory, this one was last used by this session "

// workParent is a session directory with no tracker, set as the session's, with the switch on.
func workParent(t *testing.T) string {
	t.Helper()
	quietHook(t)
	parent := project(t)
	t.Setenv("CLAUDE_PROJECT_DIR", slashDir(t, parent))
	t.Setenv("MCM_MCP_URL", "")
	t.Setenv("MCM_WORK_STATE", "1")
	return parent
}

// childRepo is a repository under parent whose tracker file is three minutes old.
func childRepo(t *testing.T, parent, name, content string) (string, string) {
	t.Helper()
	root := filepath.Join(parent, "github", name)
	path := filepath.Join(root, ".beads", "issues.jsonl")
	for _, d := range []string{filepath.Join(root, ".git"), filepath.Join(root, "src"), filepath.Dir(path)} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	at := time.Now().Add(-3*time.Minute - 5*time.Second)
	if err := os.Chtimes(path, at, at); err != nil {
		t.Fatal(err)
	}
	return root, path
}

func stateDoc(t *testing.T, parent string) map[string]map[string]any {
	t.Helper()
	raw, err := os.ReadFile(statePath(parent))
	if err != nil {
		return map[string]map[string]any{}
	}
	var doc map[string]map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("state: %v: %s", err, raw)
	}
	return doc
}

func seenIn(t *testing.T, parent, key string) map[string]any {
	t.Helper()
	seen, _ := stateDoc(t, parent)[key]["work_seen"].(map[string]any)
	return seen
}

// usedAgo moves the time key's entry last saw root to d ago.
func usedAgo(t *testing.T, parent, key, root string, d time.Duration) {
	t.Helper()
	doc := stateDoc(t, parent)
	seen, _ := doc[key]["work_seen"].(map[string]any)
	if _, ok := seen[root]; !ok {
		t.Fatalf("%s is not remembered under %s: %v", root, key, doc[key]["work_seen"])
	}
	seen[root] = float64(time.Now().Add(-d-5*time.Second).UnixNano()) / 1e9
	raw, _ := json.Marshal(doc)
	if err := os.WriteFile(statePath(parent), raw, 0o644); err != nil {
		t.Fatal(err)
	}
}

func workAdded(t *testing.T, parent, source string) string {
	t.Helper()
	text := startContext(t, captured(t, func() { runSessionStart(sessionStart(slashDir(t, parent), source, "")) }))
	before := directiveFor(source) + "\n\n" + voiceExemplar
	if !strings.HasPrefix(text, before) {
		t.Fatalf("what a session start said before is gone: %q", text)
	}
	return strings.TrimPrefix(text, before)
}

const oneClaimOneReady = ":\nClaimed (1):\n- c-000 Splice the line (agent-one)\nReady (1):\n- r-1 T r-1 (P2)"

func TestASessionStartedAboveItsReposShowsTheOneItsCallsRanIn(t *testing.T) {
	calls := map[string]func(t *testing.T, parent, repo string){
		"a command run in the repo": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, filepath.Join(repo, "src")), "Bash", bashIn("ls"))
		},
		"an edit of a file in the repo": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, parent), "Edit", editIn(slashDir(t, filepath.Join(repo, "src", "a.go"))))
		},
		"a read of a file in the repo": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, parent), "Read", map[string]any{"file_path": slashDir(t, filepath.Join(repo, "README.md"))})
		},
		"a file not yet written": func(t *testing.T, parent, repo string) {
			hookSays(t, slashDir(t, parent), "Write", fileIn(slashDir(t, filepath.Join(repo, "new", "deep", "b.go"))))
		},
	}
	for name, call := range calls {
		t.Run(name, func(t *testing.T) {
			parent := workParent(t)
			repo, path := childRepo(t, parent, "boat", claimedLines(1, "Splice the line", "agent-one")+open("r-1"))
			hookSays(t, slashDir(t, parent), "Bash", bashIn("ls"))
			call(t, parent, repo)
			hookSays(t, slashDir(t, parent), "Bash", bashIn("ls"))
			usedAgo(t, parent, "s1", repo, 4*time.Minute)
			want := "\n\n[mcm-engine] Work state from " + workShownPath(path) + ", as of 3 min ago" + workWhy + "4 min ago)" + oneClaimOneReady
			for _, source := range []string{"compact", "resume", "startup"} {
				if got := workAdded(t, parent, source); got != want {
					t.Errorf("%s:\n%s\nwant:\n%s", source, got, want)
				}
			}
			row := hookEvent(t, parent, "work")
			if row["status"] != "shown" || row["from"] != "session" || row["claimed"] != 1.0 || row["ready"] != 1.0 {
				t.Errorf("row %v", row)
			}
			if raw, _ := json.Marshal(row); strings.Contains(string(raw), "boat") || strings.Contains(string(raw), "c-000") {
				t.Errorf("the row names the tracker: %s", raw)
			}
		})
	}
}

func TestAFreshSessionAboveItsReposSaysNothing(t *testing.T) {
	parent := workParent(t)
	repo, _ := childRepo(t, parent, "boat", open("r-1"))
	hookSays(t, slashDir(t, repo), "Bash", bashIn("ls"))
	if seenIn(t, parent, "s1")[repo] == nil {
		t.Fatal("the fixture proves nothing: session s1 has no memory of the repo")
	}
	for _, source := range []string{"startup", "resume", "compact"} {
		ev := event(map[string]any{"hook_event_name": "SessionStart", "session_id": "s2", "cwd": slashDir(t, parent), "source": source})
		text := startContext(t, captured(t, func() { runSessionStart(ev) }))
		if text != directiveFor(source)+"\n\n"+voiceExemplar {
			t.Errorf("%s: a session with no memory was shown another's tracker: %q", source, text)
		}
	}
	if hookEvent(t, parent, "work") != nil {
		t.Errorf("row %v", hookEvent(t, parent, "work"))
	}
}
