package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// Work state read from a beads tracker's .beads/issues.jsonl (#356).

const (
	workMaxFileBytes = 8 << 20
	workMaxBytes     = 1200
	workReadyShown   = 3
	workDir          = ".beads"
	workName         = "issues.jsonl"
	workIDBytes      = 40
	workTitleBytes   = 60
	workWhoBytes     = 24
	workPathBytes    = 100
	workAsk          = " Ask the tracker what is claimed and ready."
	workSeenKey      = "work_seen"
	workSeenKept     = 3
	workCutBytes     = 50
)

type workItem struct {
	ID, Title, Assignee string
	Priority            int
	LeaseExpired        bool
}

type workState struct {
	Claimed, Ready []workItem
	BadLines       int
	Unknown        int
}

type workDep struct {
	On   string `json:"depends_on_id"`
	Type string `json:"type"`
}

type workIssue struct {
	RecType  *string   `json:"_type"`
	ID       string    `json:"id"`
	Title    string    `json:"title"`
	Status   string    `json:"status"`
	Assignee string    `json:"assignee"`
	Priority int       `json:"priority"`
	Defer    string    `json:"defer_until"`
	Lease    string    `json:"lease_expires_at"`
	Deps     []workDep `json:"dependencies"`
}

var workBlocking = map[string]bool{"blocks": true, "conditional-blocks": true, "waits-for": true}

func workDone(status string) bool { return status == "closed" || status == "tombstone" }

func workIssues(data []byte) ([]workIssue, int) {
	var issues []workIssue
	at := map[string]int{}
	bad := 0
	for _, line := range bytes.Split(data, []byte("\n")) {
		if line = bytes.TrimSpace(line); len(line) == 0 {
			continue
		}
		var is workIssue
		if json.Unmarshal(line, &is) != nil {
			bad++
			continue
		}
		if is.RecType != nil && *is.RecType != "issue" {
			continue
		}
		if is.ID == "" {
			bad++
			continue
		}
		if i, seen := at[is.ID]; seen {
			issues[i] = is
			continue
		}
		at[is.ID] = len(issues)
		issues = append(issues, is)
	}
	return issues, bad
}

// readWork is who holds what and what can be started, by the rule the trackers' own ready commands follow.
func readWork(data []byte, now time.Time) workState {
	issues, bad := workIssues(data)
	out := workState{BadLines: bad}
	status := make(map[string]string, len(issues))
	for _, is := range issues {
		status[is.ID] = is.Status
	}
	blocked, waiting := map[string]bool{}, map[string]bool{}
	for _, is := range issues {
		for _, d := range is.Deps {
			st, known := status[d.On]
			switch {
			case d.Type == "parent-child":
				if !workDone(is.Status) {
					waiting[d.On] = true
				}
			case !workBlocking[d.Type]:
			case strings.HasPrefix(d.On, "external:"):
				blocked[is.ID] = true
				out.Unknown++
			case !known:
				out.Unknown++
			case !workDone(st):
				blocked[is.ID] = true
			}
		}
	}
	for changed := true; changed; {
		changed = false
		for _, is := range issues {
			for _, d := range is.Deps {
				if d.Type == "parent-child" && blocked[d.On] && !blocked[is.ID] {
					blocked[is.ID], changed = true, true
				}
			}
		}
	}
	for _, is := range issues {
		it := workItem{ID: is.ID, Title: is.Title, Assignee: is.Assignee, Priority: is.Priority}
		switch is.Status {
		case "in_progress":
			if is.Assignee == "" {
				continue
			}
			if lease, err := time.Parse(time.RFC3339, is.Lease); err == nil && lease.Before(now) {
				it.LeaseExpired = true
			}
			out.Claimed = append(out.Claimed, it)
		case "open":
			if is.Defer != "" {
				until, err := time.Parse(time.RFC3339, is.Defer)
				if err != nil {
					out.BadLines++
					continue
				}
				if until.After(now) {
					continue
				}
			}
			if !blocked[is.ID] && !waiting[is.ID] {
				out.Ready = append(out.Ready, it)
			}
		}
	}
	for _, list := range [][]workItem{out.Claimed, out.Ready} {
		sort.SliceStable(list, func(a, b int) bool {
			if list[a].Priority != list[b].Priority {
				return list[a].Priority < list[b].Priority
			}
			return list[a].ID < list[b].ID
		})
	}
	return out
}

var workOpen = os.Open

// workShownPath is the path with forward slashes, its end kept when it is long.
func workShownPath(path string) string {
	p := slashed(path)
	if len(p) <= workPathBytes {
		return p
	}
	cut := len(p) - (workPathBytes - 3)
	for cut < len(p) && !utf8.RuneStart(p[cut]) {
		cut++
	}
	return "..." + p[cut:]
}

func workAge(d time.Duration) string {
	switch s := int64(d / time.Second); {
	case s <= 0:
		return "just now"
	case s < 60:
		return strconv.FormatInt(s, 10) + " s ago"
	case s < 3600:
		return strconv.FormatInt(s/60, 10) + " min ago"
	case s < 48*3600:
		return strconv.FormatInt(s/3600, 10) + " h ago"
	default:
		return strconv.FormatInt(s/86400, 10) + " days ago"
	}
}

// workWord is one line of text from the tracker, cut to max bytes with a mark where it was cut.
func workWord(s string, max int) string {
	s = strings.Join(strings.Fields(s), " ")
	if len(s) <= max {
		return s
	}
	return cutRunes(s, max-3) + "..."
}

func workCount(n int, one, many string) string {
	if n == 1 {
		return "1 " + one
	}
	return strconv.Itoa(n) + " " + many
}

func workHead(name string, shown, total int, how string) string {
	switch {
	case total == 0:
		return name + ": none."
	case shown == total:
		return name + " (" + strconv.Itoa(total) + "):"
	}
	return name + " (" + strconv.Itoa(shown) + " of " + strconv.Itoa(total) + " shown" + how + "):"
}

// workFile is the issues file of the nearest tracker at or above the session's directory.
func workFile(cwd string) (path, root string, ok bool) {
	root, ok = markedRoot(sessionDir(cwd), []string{workDir})
	if !ok {
		return "", "", false
	}
	return filepath.Join(root, workDir, workName), root, true
}

// workLoad is the tracker file's bytes and time; status is empty when it was read, else gone, unreadable or too_big.
func workLoad(path string) (data []byte, mod time.Time, status string) {
	f, err := workOpen(path)
	if os.IsNotExist(err) {
		return nil, mod, "gone"
	}
	if err != nil {
		return nil, mod, "unreadable"
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil || st.IsDir() {
		return nil, mod, "unreadable"
	}
	if st.Size() > workMaxFileBytes {
		return nil, mod, "too_big"
	}
	data, err = io.ReadAll(io.LimitReader(f, workMaxFileBytes+1))
	if err != nil {
		return nil, mod, "unreadable"
	}
	if len(data) > workMaxFileBytes {
		return nil, mod, "too_big"
	}
	return data, st.ModTime(), ""
}

// workBlock is the work-state text for a session in cwd and its event-log row; both empty when there is no file.
func workBlock(cwd string, now time.Time) (string, map[string]any) {
	path, root, ok := workFile(cwd)
	if !ok {
		return "", nil
	}
	return workBlockAt(path, root, "", now, workMaxBytes)
}

// workBlockAt is the block for the tracker at root in at most limit bytes; why says how it was chosen when not by place.
func workBlockAt(path, root, why string, now time.Time, limit int) (string, map[string]any) {
	data, mod, status := workLoad(path)
	shown := workShownPath(path)
	switch status {
	case "gone":
		return "", nil
	case "":
	default:
		said := " could not be read."
		if status == "too_big" {
			said = " is over " + strconv.Itoa(workMaxFileBytes>>20) + " MB and was not read."
		}
		text := "[mcm-engine] Work state: " + shown + said + workAsk
		return text, map[string]any{"status": status, "bytes": len(text)}
	}
	state := readWork(data, now)
	rec := map[string]any{"status": "shown", "claimed": len(state.Claimed), "ready": len(state.Ready),
		"bad_lines": state.BadLines, "unknown": state.Unknown}
	var notes []string
	if state.BadLines > 0 {
		notes = append(notes, "Not read: "+workCount(state.BadLines, "line", "lines")+".")
	}
	if state.Unknown > 0 {
		notes = append(notes, "Not checked: "+workCount(state.Unknown, "dependency on an issue", "dependencies on issues")+" outside this file.")
	}
	var tail []string
	if len(notes) > 0 {
		tail = append(tail, strings.Join(notes, " "))
	}
	if gst, err := os.Lstat(filepath.Join(root, ".git")); err == nil && gst.Mode().IsRegular() {
		rec["worktree"] = true
		tail = append(tail, "This is a git worktree: the tracker may keep its current file in the main checkout.")
	}
	head := "[mcm-engine] Work state from " + shown + ", as of " + workAge(now.Sub(mod)) +
		" (the tracker's file; the tracker was not asked" + why + ")"
	if len(state.Claimed)+len(state.Ready) == 0 {
		text := strings.Join(append([]string{head + ": nothing is claimed and nothing is ready."}, tail...), " ")
		rec["left_out"], rec["bytes"] = 0, len(text)
		return text, rec
	}
	var ready []string
	for i := 0; i < len(state.Ready) && i < workReadyShown; i++ {
		it := state.Ready[i]
		ready = append(ready, "- "+workWord(it.ID, workIDBytes)+" "+workWord(it.Title, workTitleBytes)+" (P"+strconv.Itoa(it.Priority)+")")
	}
	size := func(lines []string) (n int) {
		for _, l := range lines {
			n += len(l) + 1
		}
		return n
	}
	fixed := len(head) + 1 + size(tail) + 1 + len(workHead("Claimed", len(state.Claimed), len(state.Claimed)+1, ""))
	for len(ready) > 0 && fixed+1+len(workHead("Ready", len(ready), len(state.Ready), ", by priority"))+size(ready) > limit {
		ready = ready[:len(ready)-1]
	}
	used := fixed + 1 + len(workHead("Ready", len(ready), len(state.Ready), ", by priority")) + size(ready)
	var claimed []string
	for _, it := range state.Claimed {
		line := "- " + workWord(it.ID, workIDBytes) + " " + workWord(it.Title, workTitleBytes) + " (" + workWord(it.Assignee, workWhoBytes)
		if it.LeaseExpired {
			line += ", lease expired"
		}
		line += ")"
		if used+len(line)+1 > limit {
			break
		}
		claimed = append(claimed, line)
		used += len(line) + 1
	}
	lines := append([]string{head + ":", workHead("Claimed", len(claimed), len(state.Claimed), "")}, claimed...)
	lines = append(append(append(lines, workHead("Ready", len(ready), len(state.Ready), ", by priority")), ready...), tail...)
	text := strings.Join(lines, "\n")
	rec["left_out"], rec["bytes"] = len(state.Claimed)-len(claimed)+len(state.Ready)-len(ready), len(text)
	return text, rec
}

func workStateOn() bool {
	switch strings.ToLower(pyStrip(settingValue("WORK_STATE"))) {
	case "", "1", "true", "on", "yes":
		return true
	}
	return false
}

// workContext is the block for this session start, logged as one row of counts, when the switch is on.
func workContext(event map[string]any) (out string) {
	defer func() {
		if recover() != nil {
			out = ""
		}
	}()
	if !workStateOn() {
		return ""
	}
	cwd, ok := eventCwd(event)
	if !ok {
		return ""
	}
	start := time.Now()
	text, rec := workBlock(cwd, start)
	if rec == nil {
		if text, rec = workRecalled(event, cwd, start); rec == nil {
			return ""
		}
	}
	rec["ts"], rec["session_id"], rec["action"] = nowEpoch(), sessionIDOf(event), "work"
	rec["ms"] = float64(time.Since(start).Microseconds()) / 1000
	appendEvent(eventsPath(cwd), rec)
	return text
}

var workStat = os.Stat

// noteWork remembers the trackers of the directories this call names: its cwd and the file it reads or writes.
func noteWork(event, s map[string]any, cwd string, now epoch) {
	defer func() { recover() }()
	if !workStateOn() {
		return
	}
	dirs := []string{cwd}
	ti := toolInput(event)
	for _, k := range []string{"file_path", "notebook_path"} {
		p, _ := ti[k].(string)
		if p == "" {
			continue
		}
		if !filepath.IsAbs(p) {
			p = filepath.Join(cwd, p)
		}
		if dir := filepath.Dir(p); dir != filepath.Clean(cwd) {
			dirs = append(dirs, dir)
		}
	}
	for _, dir := range dirs {
		root, ok := markedRoot(dir, []string{workDir})
		if !ok {
			continue
		}
		if st, err := workStat(filepath.Join(root, workDir, workName)); err != nil || st.IsDir() {
			continue
		}
		seen := subMap(s, workSeenKey)
		seen[root] = now
		for len(seen) > workSeenKept {
			oldest, least := "", 0.0
			for k, v := range seen {
				if at, _ := asFloat(v); oldest == "" || at < least || at == least && k < oldest {
					oldest, least = k, at
				}
			}
			delete(seen, oldest)
		}
	}
}

type workUsed struct {
	root string
	at   float64
}

// workRemembered are the trackers the calls of this session and its subagents ran in, the latest first; one whose file is gone is forgotten.
func workRemembered(event map[string]any, cwd string) []workUsed {
	sid := "default"
	if v, ok := event["session_id"]; ok {
		sid = pyStr(v)
	}
	sp := statePath(cwd)
	state := readState(sp)
	last := map[string]float64{}
	gone := map[string]bool{}
	for key, e := range state {
		entry, _ := e.(map[string]any)
		seen, _ := entry[workSeenKey].(map[string]any)
		if key != sid && !strings.HasPrefix(key, sid+":") {
			continue
		}
		dropped := false
		for root, v := range seen {
			at, ok := asFloat(v)
			if ok = ok && at > 0 && filepath.IsAbs(root); ok {
				if _, checked := gone[root]; !checked {
					_, err := workStat(workUsed{root: root}.file())
					gone[root] = os.IsNotExist(err)
				}
			}
			if !ok || gone[root] {
				delete(seen, root)
				dropped = true
				continue
			}
			if at > last[root] {
				last[root] = at
			}
		}
		if dropped {
			writeState(sp, state, key)
		}
	}
	var used []workUsed
	for root, at := range last {
		used = append(used, workUsed{root, at})
	}
	sort.Slice(used, func(a, b int) bool {
		if used[a].at != used[b].at {
			return used[a].at > used[b].at
		}
		return used[a].root < used[b].root
	})
	return used
}

func (u workUsed) file() string { return filepath.Join(u.root, workDir, workName) }

func (u workUsed) ago(now time.Time) string {
	return workAge(now.Sub(time.Unix(0, int64(u.at*1e9))))
}

// workRecalled is the block for the tracker this session last worked in, then a line for each other, when none is above its directory.
func workRecalled(event map[string]any, cwd string, now time.Time) (string, map[string]any) {
	used := workRemembered(event, cwd)
	if len(used) == 0 {
		return "", nil
	}
	others, cut := workOthers(used[1:], now, workMaxBytes/3)
	extra := 0
	for _, line := range others {
		extra += len(line) + 1
	}
	why := "; none is above the session's directory, this one was last used by this session " + used[0].ago(now)
	text, rec := workBlockAt(used[0].file(), used[0].root, why, now, workMaxBytes-extra)
	if rec == nil {
		return "", nil
	}
	text = strings.Join(append([]string{text}, others...), "\n")
	rec["from"], rec["others"], rec["others_cut"], rec["bytes"] = "session", len(used)-1-cut, cut, len(text)
	return text, rec
}

// workOthers is one line for each further tracker within limit bytes, and how many were left out.
func workOthers(rest []workUsed, now time.Time, limit int) ([]string, int) {
	var lines []string
	used, cut := 0, 0
	for i, u := range rest {
		line := "Also used by this session: " + workWord(workShownPath(u.file()), workPathBytes) + ", " + u.ago(now) + ": "
		if data, _, status := workLoad(u.file()); status == "" {
			st := readWork(data, now)
			line += strconv.Itoa(len(st.Claimed)) + " claimed, " + strconv.Itoa(len(st.Ready)) + " ready."
		} else {
			line += "not read."
		}
		room := limit
		if i < len(rest)-1 {
			room -= workCutBytes
		}
		if len(lines) == workSeenKept-1 || used+len(line)+1 > room {
			cut = len(rest) - i
			break
		}
		lines = append(lines, line)
		used += len(line) + 1
	}
	if cut > 0 {
		lines = append(lines, "Not shown: "+workCount(cut, "more tracker", "more trackers")+" this session used.")
	}
	return lines, cut
}
