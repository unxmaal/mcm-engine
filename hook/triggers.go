package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Rows from the knowledge base (#300 part 3): a background fetch writes a cache, the blocking path reads it.

const (
	triggerVersion = 1
	triggerMaxAge  = 10 * time.Minute
	triggerBudget  = 3 * time.Second
	triggerStart   = time.Second
	triggerUseAge  = 7 * 24 * 3600.0
	triggerCache   = "mcm-rules.cache.json"
)

type triggerAnswer struct {
	Version  int                        `json:"version"`
	Rows     []json.RawMessage          `json:"rows"`
	Programs map[string]json.RawMessage `json:"programs"`
	Define   map[string]json.RawMessage `json:"define"`
	Result   *string                    `json:"result"`
}

type triggerFile struct {
	Version  int                        `json:"version"`
	At       float64                    `json:"at"`
	Programs map[string]json.RawMessage `json:"programs,omitempty"`
	Define   map[string]json.RawMessage `json:"define,omitempty"`
	Rules    []json.RawMessage          `json:"rules"`
}

// kbRulesOn is false with MCM_KB_RULES=0: no fetch, and the cache is not read.
func kbRulesOn() bool {
	switch strings.ToLower(pyStrip(os.Getenv("MCM_KB_RULES"))) {
	case "0", "false", "off", "no":
		return false
	}
	return true
}

func triggerCachePath(cwd string) string {
	return filepath.Join(findProjectRoot(cwd), ".claude", triggerCache)
}

// triggerTriedPath marks the last fetch, so one that failed is not repeated on every call.
func triggerTriedPath(cwd string) string { return triggerCachePath(cwd) + ".tried" }

var cacheDocs = map[string][]byte{}

// cachedTriggers reads the cache once per process.
func cachedTriggers(root string) []byte {
	if !kbRulesOn() {
		return nil
	}
	path := filepath.Join(root, ".claude", triggerCache)
	raw, seen := cacheDocs[path]
	if !seen {
		raw = readRules(path)
		cacheDocs[path] = raw
	}
	return raw
}

// cacheUsable: was the cache written within triggerUseAge. A store out of reach must not pin a recalled row.
func cacheUsable(at json.RawMessage) bool {
	f, err := strconv.ParseFloat(string(at), 64)
	return err == nil && f > 0 && float64(nowEpoch())-f <= triggerUseAge
}

func newerThan(path string, d time.Duration) bool {
	st, err := os.Stat(path)
	return err == nil && time.Since(st.ModTime()) < d
}

func writeAtomic(path string, raw []byte) bool {
	if os.MkdirAll(filepath.Dir(path), 0o755) != nil {
		return false
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".*.tmp")
	if err != nil {
		return false
	}
	_, werr := tmp.Write(raw)
	if cerr := tmp.Close(); werr != nil || cerr != nil || os.Rename(tmp.Name(), path) != nil {
		os.Remove(tmp.Name())
		return false
	}
	return true
}

func parseTriggers(text string) *triggerAnswer {
	a := &triggerAnswer{}
	if json.Unmarshal([]byte(text), a) != nil {
		return nil
	}
	if a.Rows == nil && a.Result != nil {
		inner := &triggerAnswer{}
		if json.Unmarshal([]byte(*a.Result), inner) != nil {
			return nil
		}
		a = inner
	}
	if a.Version != triggerVersion || a.Rows == nil {
		return nil
	}
	return a
}

// fetchTriggers asks the store for its rows when the cache is old. Any failure leaves the cache as it was.
func fetchTriggers(event map[string]any, cwd string, budget time.Duration) {
	defer func() { recover() }()
	if cwd == "" || !kbRulesOn() {
		return
	}
	path, tried := triggerCachePath(cwd), triggerTriedPath(cwd)
	if newerThan(path, triggerMaxAge) || newerThan(tried, triggerMaxAge) {
		return
	}
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return
	}
	now := nowEpoch()
	if !writeAtomic(tried, []byte(strconv.FormatFloat(float64(now), 'f', 3, 64)+"\n")) {
		return
	}
	t0 := time.Now()
	got, err := callResults(url, headers, []toolCall{{"list_triggers", map[string]any{}}}, budget)
	text := ""
	if err == nil {
		if text, err = mcpText(got[0]); err == nil && truthy(got[0]["isError"]) {
			err = errMCP
		}
	}
	record := map[string]any{"ts": now, "session_id": sessionIDOf(event), "action": "triggers",
		"count": 0, "ms": time.Since(t0).Milliseconds(), "status": "ok"}
	defer func() { appendEvent(eventsPath(cwd), record) }()
	if err != nil {
		record["status"] = "error"
		if isTimeout(err) {
			record["status"] = "timeout"
		}
		return
	}
	answer := parseTriggers(text)
	if answer == nil {
		record["status"] = "bad"
		return
	}
	raw, err := json.Marshal(triggerFile{Version: triggerVersion, At: float64(now), Programs: answer.Programs,
		Define: answer.Define, Rules: answer.Rows})
	switch {
	case err != nil:
		record["status"] = "bad"
	case len(raw) > rulesFileCap:
		record["status"] = "too_big"
	case !writeAtomic(path, raw):
		record["status"] = "write_failed"
	default:
		record["count"] = len(answer.Rows)
	}
}
