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
}

func fitStore(t *testing.T) *fakeStore {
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
	fitStore(t)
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
	if !fits.Admissible || fits.Source != "candidates" || !fits.Admitted || fits.Path != "kind" || fits.Score <= 0 {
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
	if lined.Source != "line" || !lined.Admitted || lined.Path != "kind" {
		t.Errorf("an entry built from its lesson line that fits: %+v", lined)
	}
}

func TestFitNamesTheStandOutPath(t *testing.T) {
	texts := append(filler(8), genRule)
	fakeKB(t, func(q string) string { return strings.Join(texts, "\n\n") })
	root := project(t)
	ask := tAsk("Write gen_constants.py: it generates constants.py with the autogen header")
	path := filepath.Join(root, "s.jsonl")
	writeFile(t, path, ask)
	got := runFit(t, map[string]any{"cwd": root, "transcript_path": path, "search": true, "points": []any{
		map[string]any{"upto": len(ask), "tool_name": "Write",
			"tool_input": map[string]any{"file_path": "/p/gen_constants.py", "content": "# generated constants header\n"},
			"entry":      fitEntry("rule", "12", "Generated files start with the header line `# @autogen <source file>` (conventions)", "")}}})
	if len(got) != 1 || !got[0].Admitted || got[0].Path != "stand-out" || got[0].Why["z"] < admitStandOut {
		t.Fatalf("an entry that stands out from a full set: %+v", got)
	}
}

func TestFitWithoutPointsOrWithoutSearchAsksNobody(t *testing.T) {
	store := fitStore(t)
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
