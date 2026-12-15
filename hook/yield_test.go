package main

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"testing"
)

func prepareRows(t *testing.T, root string) []map[string]any {
	t.Helper()
	raw, err := os.ReadFile(eventsPath(root))
	if err != nil {
		t.Fatal(err)
	}
	var out []map[string]any
	for _, line := range strings.Split(string(raw), "\n") {
		if strings.TrimSpace(line) == "" {
			continue
		}
		row := map[string]any{}
		if err := json.Unmarshal([]byte(line), &row); err != nil {
			t.Fatalf("event row is not JSON: %q", line)
		}
		if row["action"] == "prepare" {
			row["_bytes"] = float64(len(line))
			out = append(out, row)
		}
	}
	return out
}

func strs(v any) []string {
	out := []string{}
	list, _ := v.([]any)
	for _, s := range list {
		out = append(out, fmt.Sprint(s))
	}
	return out
}

func at(list []string, want string) int {
	for i, s := range list {
		if strings.EqualFold(s, want) {
			return i
		}
	}
	return -1
}

func TestPrepareLogsWhatEachQueryReturned(t *testing.T) {
	root := project(t)
	fakeKB(t, func(q string) string {
		switch strings.ToLower(q) {
		case "dockerfile":
			return dockerRule
		case "json":
			return dockerRule + "\n" + jsonNote
		}
		return miss
	})
	prepareOnce(root, "Write a Dockerfile for the uploader that prints json")
	rows := prepareRows(t, root)
	if len(rows) != 1 {
		t.Fatalf("%d prepare rows", len(rows))
	}
	row := rows[0]
	queries, src, fresh := strs(row["queries"]), strs(row["src"]), strs(row["fresh"])
	counts, found := strs(row["counts"]), row["found"].([]any)
	if len(src) != len(queries) || len(fresh) != len(queries) || len(counts) != len(fresh) || len(found) != len(fresh) {
		t.Fatalf("row shape: %v", row)
	}
	if row["asked"] != float64(len(fresh)) {
		t.Errorf("asked %v for %d fresh", row["asked"], len(fresh))
	}
	d, j := at(queries, "Dockerfile"), at(queries, "json")
	if d < 0 || j < 0 {
		t.Fatalf("queries %v", queries)
	}
	if fresh[d] != fmt.Sprint(d) || src[d] != "ask" {
		t.Errorf("fresh %v src %v", fresh, src)
	}
	if got := strs(found[d]); len(got) != 1 || got[0] != "r7" || counts[d] != "1" {
		t.Errorf("Dockerfile found %v count %s", got, counts[d])
	}
	if got := strs(found[j]); len(got) != 2 || got[0] != "r7" || got[1] != "k31" || counts[j] != "2" {
		t.Errorf("json found %v count %s", got, counts[j])
	}
	u := at(queries, "uploader")
	if u < 0 || len(strs(found[u])) != 0 || counts[u] != "0" {
		t.Errorf("a miss is logged as found: %v", row)
	}

	prepareOnce(root, "Now add a healthcheck to the Dockerfile")
	rows = prepareRows(t, root)
	if len(rows) != 2 {
		t.Fatalf("%d prepare rows", len(rows))
	}
	row = rows[1]
	queries, fresh = strs(row["queries"]), strs(row["fresh"])
	d = at(queries, "Dockerfile")
	if d < 0 || has(fresh, fmt.Sprint(d)) {
		t.Errorf("a reused query is logged as asked: queries %v fresh %v", queries, fresh)
	}
	if len(fresh) == 0 || row["asked"] != float64(len(fresh)) || len(row["found"].([]any)) != len(fresh) {
		t.Errorf("second row: %v", row)
	}
}

func TestPrepareCapsTheIdsItLogsAndSaysHowManyThereWere(t *testing.T) {
	root := project(t)
	var many []string
	for i := 1; i <= 40; i++ {
		many = append(many, fmt.Sprintf("[RULE #%d] Rule number %d (misc)", 9000+i, i))
	}
	fakeKB(t, func(string) string { return strings.Join(many, "\n") })
	prepareOnce(root, "Write csv2json.py: it reads the uploader ledger and prints refunds as json with a Dockerfile beside it")
	row := prepareRows(t, root)[0]
	counts, found := strs(row["counts"]), row["found"].([]any)
	if len(found) < prepAskMax {
		t.Fatalf("only %d queries asked", len(found))
	}
	for i, f := range found {
		if n := len(strs(f)); n != prepFoundMax {
			t.Errorf("query %d logs %d ids, cap %d", i, n, prepFoundMax)
		}
		if counts[i] != "40" {
			t.Errorf("query %d count %s, want the true 40", i, counts[i])
		}
	}
	if b := row["_bytes"].(float64); b > 2500 {
		t.Errorf("a full row is %v bytes", b)
	}
}

func TestAKindWithNoLetterIsLoggedWhole(t *testing.T) {
	ids, n := foundIDs("[RULE #007] a\n[PLUGIN #3] b\n[ERROR #12] c\n[RULE #7] again", 8)
	if n != 3 || strings.Join(ids, " ") != "r7 plugin:3 e12" {
		t.Errorf("ids %v of %d", ids, n)
	}
}

func TestAFailedRoundLogsWhatItAskedAndNoResults(t *testing.T) {
	root := project(t)
	t.Setenv("MCM_MCP_URL", "http://127.0.0.1:1/mcp")
	t.Setenv("MCM_KB_RULES", "0")
	prepareOnce(root, "Write a Dockerfile for the uploader")
	row := prepareRows(t, root)[0]
	if row["status"] == "ok" {
		t.Fatalf("status %v", row["status"])
	}
	if len(strs(row["fresh"])) == 0 || len(strs(row["src"])) != len(strs(row["queries"])) {
		t.Errorf("a failed round does not say what it asked: %v", row)
	}
	if _, has := row["found"]; has {
		t.Errorf("a failed round logs results: %v", row)
	}
}

func TestEveryQueryNamesWhereItCameFrom(t *testing.T) {
	p := feed(
		tAsk("the invoice totals are wrong for refunds, please fix"),
		tUse("e1", "Edit", map[string]any{"file_path": "/repo/src/billing/ledger.py", "old_string": "a", "new_string": "b"}),
		tRes("e1", "ok", false),
		bash("b1", "uv run pytest tests/test_ledger.py"),
		tRes("b1", "E   ModuleNotFoundError: No module named 'pendulum'\n1 failed in 0.2s", true),
	)
	call := map[string]any{"tool_name": "Write", "tool_input": map[string]any{"file_path": "/repo/deploy/compose.yaml", "content": "x"}}
	q, src := buildQueriesFrom(p, "", call)
	if len(q) != len(src) {
		t.Fatalf("%d queries, %d sources", len(q), len(src))
	}
	known := map[string]bool{}
	for _, s := range prepSources {
		known[s] = true
	}
	for i, s := range src {
		if !known[s] {
			t.Errorf("query %q has source %q", q[i], s)
		}
	}
	for want, from := range map[string]string{"pendulum": "failure", "compose": "call", "refunds": "ask"} {
		if i := at(q, want); i < 0 || src[i] != from {
			t.Errorf("%q should come from %s: %v %v", want, from, q, src)
		}
	}
	if !has(src, "file") && !has(src, "words") {
		t.Errorf("nothing from the picture: %v %v", q, src)
	}
	if plain := buildQueries(p, "", call); !sameStrings(plain, q) {
		t.Errorf("the two builders disagree: %v, %v", plain, q)
	}
	for i, s := range q {
		if (len(strings.Fields(s)) >= looseMinWords) != (src[i] == "loose") {
			t.Errorf("%q is marked %s", s, src[i])
		}
	}
}
