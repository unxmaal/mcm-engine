package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const stateTTLSeconds = 30 * 24 * 3600

var projectMarkers = []string{".git", "pyproject.toml", ".claude"}

// epoch is a Unix time written without an exponent.
type epoch float64

func (e epoch) MarshalJSON() ([]byte, error) {
	return []byte(strconv.FormatFloat(float64(e), 'f', 6, 64)), nil
}

// pyFloat is a decimal written the way Python writes one: 3.0, not 3.
type pyFloat float64

func (f pyFloat) MarshalJSON() ([]byte, error) {
	v := float64(f)
	if v != v || v > 1e308 || v < -1e308 {
		return []byte("null"), nil
	}
	if v > -1e16 && v < 1e16 {
		s := strconv.FormatFloat(v, 'f', -1, 64)
		if !strings.Contains(s, ".") {
			s += ".0"
		}
		return []byte(s), nil
	}
	return []byte(strconv.FormatFloat(v, 'e', -1, 64)), nil
}

func nowEpoch() epoch { return epoch(float64(time.Now().UnixNano()) / 1e9) }

func nowISO() string { return time.Now().UTC().Format("2006-01-02T15:04:05.000000+00:00") }

func resolve(p string) (string, bool) {
	abs, err := filepath.Abs(p)
	if err != nil {
		return p, false
	}
	if real, err := filepath.EvalSymlinks(abs); err == nil {
		return real, true
	}
	// Resolve the part that exists and keep the rest, as pathlib does.
	dir, rest := abs, ""
	for {
		parent := filepath.Dir(dir)
		if parent == dir {
			return abs, true
		}
		rest = filepath.Join(filepath.Base(dir), rest)
		dir = parent
		if real, err := filepath.EvalSymlinks(dir); err == nil {
			return filepath.Join(real, rest), true
		}
	}
}

// findProjectRoot walks up from cwd to the nearest marker, stopping at home and at the root.
func findProjectRoot(cwd string) string {
	root, _ := markedRoot(cwd, projectMarkers)
	return root
}

// markedRoot is the nearest directory at or above cwd that holds one of markers, and whether there is one.
func markedRoot(cwd string, markers []string) (string, bool) {
	start, ok := resolve(cwd)
	if !ok {
		return cwd, false
	}
	home := ""
	if h, err := os.UserHomeDir(); err == nil {
		home, _ = resolve(h)
	}
	cur := start
	for {
		for _, m := range markers {
			if _, err := os.Lstat(filepath.Join(cur, m)); err == nil {
				return cur, true
			}
		}
		if home != "" && cur == home {
			return cwd, false
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return cwd, false
		}
		cur = parent
	}
}

// launchDir is where the host says the session started, when that is a directory that exists.
func launchDir() (string, bool) {
	dir := os.Getenv("CLAUDE_PROJECT_DIR")
	if !filepath.IsAbs(dir) {
		return "", false
	}
	if st, err := os.Stat(dir); err != nil || !st.IsDir() {
		return "", false
	}
	return filepath.FromSlash(dir), true
}

// sessionDir is where the session started, else where this event is.
func sessionDir(cwd string) string {
	if dir, ok := launchDir(); ok {
		return dir
	}
	return cwd
}

// sessionHome is the one project root a session's files live under, wherever its shell has gone (#349).
func sessionHome(cwd string) string { return findProjectRoot(sessionDir(cwd)) }

func homeFile(cwd string, parts ...string) string {
	return filepath.Join(append([]string{sessionHome(cwd), ".claude"}, parts...)...)
}

func statePath(cwd string) string { return homeFile(cwd, "mcp-enforcement-state.json") }

func eventsPath(cwd string) string { return homeFile(cwd, "mcp-enforcement-events.jsonl") }

func appendEvent(path string, record map[string]any) {
	raw, err := json.Marshal(record)
	if err != nil {
		return
	}
	if os.MkdirAll(filepath.Dir(path), 0o755) != nil {
		return
	}
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	defer f.Close()
	f.Write(append(raw, '\n'))
}

var (
	intFields    = []string{"builtin_calls", "mutator_calls", "lesson_calls", "fixation_run", "fixation_events", "interval_only_warns"}
	numberFields = []string{"last_reset_at", "last_compaction_at"}
	dictFields   = []string{"metrics", "edited_files", "covered_topics", "injected_topics", "lessons_shown", "failure_lookups", flagsKey, workSeenKey}
	listFields   = []string{"ambient_suggested"}
)

// cleanEntry drops fields of the wrong type (#305).
func cleanEntry(e map[string]any) map[string]any {
	for _, k := range intFields {
		if v, ok := e[k]; ok {
			if _, isInt := asInt(v); !isInt {
				delete(e, k)
			}
		}
	}
	for _, k := range numberFields {
		if v, ok := e[k]; ok {
			if _, isNum := v.(json.Number); !isNum {
				delete(e, k)
			}
		}
	}
	for _, k := range dictFields {
		if v, ok := e[k]; ok {
			if _, isDict := v.(map[string]any); !isDict {
				delete(e, k)
			}
		}
	}
	for _, k := range listFields {
		if v, ok := e[k]; ok {
			if _, isList := v.([]any); !isList {
				delete(e, k)
			}
		}
	}
	return e
}

func readState(path string) map[string]any {
	raw, err := os.ReadFile(path)
	if err != nil {
		return map[string]any{}
	}
	v, err := decodeJSON(raw)
	if err != nil {
		return map[string]any{}
	}
	root, ok := v.(map[string]any)
	if !ok {
		return map[string]any{}
	}
	out := map[string]any{}
	for k, e := range root {
		if entry, ok := e.(map[string]any); ok {
			out[k] = cleanEntry(entry)
		}
	}
	return out
}

func pruneStale(state map[string]any, now float64) {
	cutoff := now - stateTTLSeconds
	for sid, e := range state {
		entry, ok := e.(map[string]any)
		if !ok {
			continue
		}
		at, has := entry["last_reset_at"]
		if !has {
			continue
		}
		if f, ok := asFloat(at); ok && f < cutoff {
			delete(state, sid)
		}
	}
}

// writeState replaces only this agent's entry in the file as it is now, so entries
// other hooks wrote since this one read it are kept.
func writeState(path string, state map[string]any, key string) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	unlock := lockFile(path + ".lock")
	defer unlock()
	if entry, ok := state[key]; ok && key != "" {
		fresh := readState(path)
		fresh[key] = entry
		pruneStale(fresh, float64(nowEpoch()))
		state = fresh
	}
	raw, err := json.MarshalIndent(state, "", "  ")
	if err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), filepath.Base(path)+".*.tmp")
	if err != nil {
		return err
	}
	_, werr := tmp.Write(raw)
	cerr := tmp.Close()
	if werr != nil || cerr != nil {
		os.Remove(tmp.Name())
		if werr != nil {
			return werr
		}
		return cerr
	}
	if err := os.Rename(tmp.Name(), path); err != nil {
		os.Remove(tmp.Name())
		return err
	}
	return nil
}
