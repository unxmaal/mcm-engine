package main

import (
	"encoding/json"
	"os"
	"path/filepath"
)

const deniesNotice = "built-in denies were removed in this version. To get the old six back as stored rules, give your agent " +
	"https://github.com/unxmaal/mcm-engine/blob/main/examples/hook-rules/stored-house-rules.json " +
	"and ask it to store them with the import_rules tool"

const deniesNoticeFile = "denies-removed-noted"

// storeHasDeny asks the store whether it serves a deny row; known is false when it did not answer.
func storeHasDeny(cwd string) (has, known bool) {
	if !kbRulesOn() {
		return false, false
	}
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return false, false
	}
	got, err := callResults(url, headers, []toolCall{{"list_triggers", map[string]any{}}}, triggerBudget)
	if err != nil || len(got) == 0 || truthy(got[0]["isError"]) {
		return false, false
	}
	text, err := mcpText(got[0])
	if err != nil {
		return false, false
	}
	answer := parseTriggers(text)
	if answer == nil {
		return false, false
	}
	for _, raw := range answer.Rows {
		var row struct {
			Action string `json:"action"`
		}
		if json.Unmarshal(raw, &row) == nil && row.Action == "deny" {
			return true, true
		}
	}
	return false, true
}

// deniesRemovedNotice is the line status owes an installation that may have relied on the old built-in denies:
// said to a person once, on the first status run where neither the store nor this project holds a deny row.
// A program (install-hook reads --json) does not use it up.
func deniesRemovedNotice(cwd string, toPerson bool) string {
	server, err := defaultServerFile()
	if err != nil {
		return ""
	}
	marker := filepath.Join(filepath.Dir(server), deniesNoticeFile)
	if _, err := os.Stat(marker); err == nil {
		return ""
	}
	if table := rulesFor(cwd); table != nil && len(table.deny) > 0 {
		return ""
	}
	if has, known := storeHasDeny(cwd); has || !known {
		return ""
	}
	if toPerson && os.MkdirAll(filepath.Dir(marker), 0o755) == nil {
		os.WriteFile(marker, []byte("said\n"), 0o644)
	}
	return deniesNotice
}
