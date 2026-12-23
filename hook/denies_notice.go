package main

import (
	"os"
	"path/filepath"
)

const deniesNotice = "built-in denies were removed in this version; to get the old six back as stored rules, import examples/hook-rules/stored-house-rules.json with `scripts/import_rules.py --json`"

const deniesNoticeFile = "denies-removed-noted"

// deniesRemovedNotice is the line status owes an installation that may have relied on the old built-in denies:
// said on the first status run while no stored deny row exists, then never again.
func deniesRemovedNotice(cwd string) string {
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
	if os.MkdirAll(filepath.Dir(marker), 0o755) == nil {
		os.WriteFile(marker, []byte("said\n"), 0o644)
	}
	return deniesNotice
}
