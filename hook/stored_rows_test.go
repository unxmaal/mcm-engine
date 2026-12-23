package main

import (
	"encoding/json"
	"os"
	"strings"
)

// The binary ships no rows. The tests read the six example rows (examples/hook-rules/stored-house-rules.json)
// plus one fixture row for gh as if they were stored in a knowledge base.
const storedExamples = "../examples/hook-rules/stored-house-rules.json"

const ghMergeFixture = `{"id": "fixture-gh-merge", "tool": "Bash", "action": "deny",
	"reason": "fixture row: a command word behind a flag value is still the command",
	"instead": "none",
	"when": {"program": ["gh"], "sub": [["pr"], ["merge"]], "not": {"words": [{"in": ["--auto", "--disable-auto"]}]}}}`

var productionRules []byte

func init() {
	productionRules = append([]byte(nil), embeddedRules...)
	embeddedRules = storedRowsDoc(productionRules)
}

// storedBlocks are the bodies of the mcm-trigger blocks in a rule's text.
func storedBlocks(content string) []string {
	var out, body []string
	in := false
	for _, line := range strings.Split(content, "\n") {
		switch {
		case !in && strings.HasPrefix(line, "```mcm-trigger"):
			in, body = true, nil
		case in && strings.HasPrefix(line, "```"):
			out, in = append(out, strings.Join(body, "\n")), false
		case in:
			body = append(body, line)
		}
	}
	return out
}

// storedRowsDoc is the rows document the example file gives once stored: the programs of base, its blocks' rows and named conditions.
func storedRowsDoc(base []byte) []byte {
	raw, err := os.ReadFile(storedExamples)
	if err != nil {
		panic(err)
	}
	var rules []struct{ Content string }
	if err := json.Unmarshal(raw, &rules); err != nil {
		panic(err)
	}
	var doc struct {
		Programs map[string]json.RawMessage `json:"programs"`
	}
	json.Unmarshal(base, &doc)
	out := map[string]any{"programs": doc.Programs, "define": map[string]any{}}
	define := out["define"].(map[string]any)
	var rows []any
	for _, r := range rules {
		for _, block := range storedBlocks(r.Content) {
			var obj map[string]any
			if err := json.Unmarshal([]byte(block), &obj); err != nil {
				panic(err)
			}
			if _, isRow := obj["action"]; isRow {
				rows = append(rows, obj)
			} else if d, ok := obj["define"].(map[string]any); ok {
				for k, v := range d {
					define[k] = v
				}
			}
		}
	}
	var fixture any
	json.Unmarshal([]byte(ghMergeFixture), &fixture)
	out["rules"] = append(rows, fixture)
	data, err := json.Marshal(out)
	if err != nil {
		panic(err)
	}
	return data
}
