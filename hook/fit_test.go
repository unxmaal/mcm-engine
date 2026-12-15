package main

import (
	"encoding/json"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

type fitTerm struct{ Term, From, Where string }

type fitResult struct {
	Admissible bool               `json:"admissible"`
	Queries    []string           `json:"queries"`
	Candidates int                `json:"candidates"`
	Source     string             `json:"source"`
	Set        int                `json:"set"`
	Admitted   bool               `json:"admitted"`
	Path       string             `json:"path"`
	Score      float64            `json:"score"`
	Why        map[string]float64 `json:"why"`
	Terms      []fitTerm          `json:"terms"`
	Shown      []struct{ Key, Title string }
	Open       *fitResult `json:"open"`
}

func fitKB(t *testing.T) *fakeStore {
	return fakeKB(t, func(q string) string {
		low := strings.ToLower(q)
		switch {
		case strings.Contains(low, "invocations"):
			return uvRule
		case strings.Contains(low, "dockerfile"), strings.Contains(low, "uploader"):
			return dockerRule
		}
		return miss
	})
}

func fitEntry(kind, id, title, fix string) map[string]any {
	return map[string]any{"kind": kind, "id": id, "title": title, "fix": fix}
}

func runFit(t *testing.T, ev map[string]any) []fitResult {
	t.Helper()
	out := captured(t, func() { debugFit(event(ev)) })
	var got struct {
		Results []fitResult `json:"results"`
	}
	if err := json.Unmarshal([]byte(out), &got); err != nil || got.Results == nil {
		t.Fatalf("output %q: %v", out, err)
	}
	return got.Results
}

func TestFitSaysWhetherTheShownEntryWouldBeAdmittedAndWhy(t *testing.T) {
	fitKB(t)
	root := project(t)
	ask := tAsk("Write a Dockerfile for the uploader")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	write := map[string]any{"file_path": filepath.ToSlash(filepath.Join(root, "Dockerfile")), "content": "FROM scratch\n"}
	point := func(tool string, input, entry map[string]any) map[string]any {
		return map[string]any{"upto": len(ask), "tool_name": tool, "tool_input": input, "entry": entry}
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		point("Write", write, fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "add USER 65532")),
		point("Write", write, fitEntry("rule", "13", "Use uv for all Python invocations (tooling)", "")),
		point("Write", write, fitEntry("negative", "99", "ran pip install inside the repo and the lock went stale", "use uv add")),
		point("Read", map[string]any{"file_path": "/p/Dockerfile"}, fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")),
		point("Write", write, fitEntry("rule", "55", "Every Dockerfile pins its base image by digest", "pin the digest")),
	}})
	if len(got) != 5 {
		t.Fatalf("results: %+v", got)
	}
	fits, stored, absent, read, lined := got[0], got[1], got[2], got[3], got[4]
	if !fits.Admissible || fits.Source != "candidates" || !fits.Admitted || fits.Path != "stand-out" || fits.Score <= 0 {
		t.Errorf("an entry that names the kind of file being written: %+v", fits)
	}
	if !has(fits.Queries, "Dockerfile") || fits.Candidates != 1 || fits.Set != 1 || fits.Why["kind_title"] == 0 {
		t.Errorf("what admission was given: %+v", fits)
	}
	named := false
	for _, term := range fits.Terms {
		named = named || (term.Term == "dockerfile" && term.From == "kind" && term.Where == "title")
	}
	if !named {
		t.Errorf("the matching terms: %+v", fits.Terms)
	}
	if len(fits.Shown) != 1 || fits.Shown[0].Key != "rule:7" || !strings.HasPrefix(fits.Shown[0].Title, "Every Dockerfile") {
		t.Errorf("what the prepared hook would show: %+v", fits.Shown)
	}
	if stored.Source != "store" || stored.Admitted || stored.Path != "" || stored.Set != 2 {
		t.Errorf("an entry the store holds but the candidates do not, and that does not fit: %+v", stored)
	}
	if len(stored.Shown) != 1 || stored.Shown[0].Key != "rule:7" {
		t.Errorf("the prepared hook shows what its own candidates hold: %+v", stored.Shown)
	}
	if absent.Source != "line" || absent.Admitted || absent.Set != 2 {
		t.Errorf("an entry the store does not hold: %+v", absent)
	}
	if read.Admissible || read.Admitted || len(read.Shown) != 0 {
		t.Errorf("a read is not a call admission acts on: %+v", read)
	}
	if lined.Source != "line" || !lined.Admitted || lined.Path == "" {
		t.Errorf("an entry built from its lesson line that fits: %+v", lined)
	}
}

func TestFitNamesThePathThatAdmitted(t *testing.T) {
	texts := strings.Join(append(filler(14), backupRule, shellRule), "\n\n")
	fakeKB(t, func(q string) string { return texts })
	root := project(t)
	ask := tAsk("Write job.sh: a nightly backup script that tars the data directory into an archive.")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	point := func(id, title string) map[string]any {
		return map[string]any{"upto": len(ask), "tool_name": "Write", "entry": fitEntry("rule", id, title, ""),
			"tool_input": map[string]any{"file_path": "/repo/job.sh", "content": "#!/bin/sh\ntar czf /tmp/data-$(date +%F).tgz data\n"}}
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		point("77", "Backups are written under /srv/backups/<host>, never /tmp (ops)"),
		point("88", "Shell scripts never call rm -rf: move what is cleared into .attic (conventions)"),
		point("110", "Repo notes: note 110 (misc)")}})
	if len(got) != 3 {
		t.Fatalf("results: %+v", got)
	}
	if !got[0].Admitted || got[0].Path != "stand-out" || got[0].Why["z"] < admitStandOut || got[0].Set != 16 {
		t.Errorf("the entry that stands out: %+v", got[0])
	}
	if !got[1].Admitted || got[1].Path != "kind" || got[1].Source != "candidates" {
		t.Errorf("the entry that names the kind of file: %+v", got[1])
	}
	if got[2].Admitted || got[2].Path != "" || got[2].Source != "candidates" || got[2].Set != 16 {
		t.Errorf("a look-alike: %+v", got[2])
	}
}

func TestFitWithoutPointsOrWithoutSearchAsksNobody(t *testing.T) {
	store := fitKB(t)
	root := project(t)
	ask := tAsk("Write a Dockerfile for the uploader")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	if got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true}); len(got) != 0 {
		t.Errorf("no points: %+v", got)
	}
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "points": []any{map[string]any{
		"upto": len(ask), "tool_name": "Write", "tool_input": map[string]any{"file_path": "/p/Dockerfile", "content": "FROM x\n"},
		"entry": fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")}}})
	if len(got) != 1 || got[0].Source != "line" || !got[0].Admitted || got[0].Candidates != 0 {
		t.Errorf("without a store the entry comes from its lesson line: %+v", got)
	}
	if n := atomic.LoadInt32(&store.posts); n != 0 {
		t.Errorf("%d requests made", n)
	}
}

func TestFitIsReachedOnlyByItsDebugName(t *testing.T) {
	want := reflect.ValueOf(debugFit).Pointer()
	var names []string
	for name, cmd := range commands {
		if reflect.ValueOf(cmd).Pointer() == want {
			names = append(names, name)
		}
	}
	if len(names) != 1 || names[0] != "x-fit" || preparedOnly["x-fit"] {
		t.Fatalf("debugFit is wired as %v", names)
	}
}

func TestFitAlsoAnswersWithTheGateOnWhichCallsCountSetAside(t *testing.T) {
	fitKB(t)
	root := project(t)
	ask := tAsk("Write a Dockerfile for the uploader")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	docker := fitEntry("rule", "7", "Every Dockerfile sets USER 65532 before CMD (containers)", "")
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		map[string]any{"upto": len(ask), "tool_name": "Bash", "tool_input": map[string]any{"command": "docker build -f Dockerfile ."}, "entry": docker},
		map[string]any{"upto": len(ask), "tool_name": "Bash", "tool_input": map[string]any{"command": "ls -la"},
			"entry": fitEntry("rule", "13", "Use uv for all Python invocations (tooling)", "")},
		map[string]any{"upto": len(ask), "tool_name": "Write", "tool_input": map[string]any{"file_path": "/p/Dockerfile", "content": "FROM x\n"}, "entry": docker},
	}})
	if len(got) != 3 || got[0].Open == nil || got[1].Open == nil || got[2].Open == nil {
		t.Fatalf("results: %+v", got)
	}
	build, list, write := got[0], got[1], got[2]
	if build.Admissible || build.Admitted || len(build.Shown) != 0 {
		t.Errorf("an ordinary command is not one admission acts on: %+v", build)
	}
	if !build.Open.Admitted || build.Open.Path == "" || build.Open.Score <= 0 || len(build.Open.Terms) == 0 || len(build.Open.Shown) != 1 {
		t.Errorf("with the gate set aside the entry that fits the command is admitted: %+v", build.Open)
	}
	if list.Open.Admitted || list.Open.Path != "" {
		t.Errorf("with the gate set aside an entry that does not fit stays out: %+v", list.Open)
	}
	if !write.Admitted || !write.Open.Admitted || write.Open.Path != write.Path || write.Open.Score != write.Score {
		t.Errorf("for a call admission acts on, both answers are the same: %+v / %+v", write, write.Open)
	}
}
