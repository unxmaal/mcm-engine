package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Unprompted observations (#301 part B): a background scan fills a file, a quiet prompt may deliver one line from it.
const (
	cogVersion     = 1
	cogInterval    = 15 * 60.0
	cogBudget      = 800 * time.Millisecond
	cogAnswerCap   = 32 * 1024
	cogLimit       = 8
	cogKeep        = 16
	cogRefsMax     = 8
	cogFieldMax    = 64
	cogWatchMax    = 32
	cogWatchTTL    = 30 * 24 * 3600.0
	cogNoticedMax  = 64
	cogSessionsMax = 64
	cogLockWait    = 50 * time.Millisecond
	cogScanLock    = 300 * time.Millisecond
	cogStampAhead  = 3600.0
)

var (
	cogClock    = func() float64 { return float64(nowEpoch()) }
	cogWrite    = writeAtomic
	noscanArg   bool
	errNoTool   = errors.New("mcp: no such tool")
	cogRefRE    = regexp.MustCompile(`^(rule|knowledge|negative|error|session|snapshot)#[0-9]{1,12}$`)
	cogWatchRE  = regexp.MustCompile(`^(rule|knowledge|negative|error)#[0-9]{1,12}$`)
	cogFpRE     = regexp.MustCompile(`^[0-9a-f]{16}$`)
	cogCursorRE = regexp.MustCompile(`^1:[a-z]{1,16}:[0-9]{1,12}:[0-9]{1,3}$`)
	cogBackoff  = []float64{cogInterval, 5 * 60, 15 * 60, 60 * 60}
	cogNames    = []string{"changed_basis", "conflicting_evidence", "pending_intention", "exploration"}
)

// cognitionMode is "live", "off" or "invalid"; only MCM_COGNITION=live turns it on.
func cognitionMode() string {
	switch strings.ToLower(pyStrip(os.Getenv("MCM_COGNITION"))) {
	case "live":
		return "live"
	case "", "off":
		return "off"
	}
	return "invalid"
}

type cogCandidate struct {
	Version     int               `json:"version"`
	Producer    string            `json:"producer"`
	FactType    string            `json:"fact_type"`
	References  []string          `json:"references"`
	ObservedAt  string            `json:"observed_at,omitempty"`
	EvidenceAt  string            `json:"evidence_at,omitempty"`
	ExpiresAt   string            `json:"expires_at,omitempty"`
	DueAt       string            `json:"due_at,omitempty"`
	Confidence  string            `json:"confidence,omitempty"`
	Urgency     string            `json:"urgency"`
	Template    string            `json:"template"`
	Params      map[string]string `json:"params"`
	Fingerprint string            `json:"fingerprint"`
	Labels      map[string]string `json:"labels,omitempty"`
}

type cogScanFile struct {
	Version    int            `json:"version"`
	At         float64        `json:"at"`
	Tried      float64        `json:"tried"`
	Fails      int            `json:"fails"`
	Scans      int64          `json:"scans"`
	Scan       string         `json:"scan"`
	Status     string         `json:"status"`
	Cursor     string         `json:"cursor"`
	Candidates []cogCandidate `json:"candidates"`
}

type cogWatch struct {
	At  float64 `json:"at"`
	Src string  `json:"src"`
}

type cogShown struct {
	At float64 `json:"at"`
	ID string  `json:"id"`
}

type cogSession struct {
	N        int     `json:"n"`
	PromptAt float64 `json:"prompt_at"`
	BadMode  bool    `json:"bad_mode,omitempty"`
}

// cogLedger is what one project remembers across sessions: what was said, when, and what is watched.
type cogLedger struct {
	Version    int                    `json:"version"`
	At         float64                `json:"at"`
	Prompts    int64                  `json:"prompts"`
	LastAt     float64                `json:"last_notice_at"`
	LastPrompt int64                  `json:"last_notice_prompt"`
	Day        []float64              `json:"day"`
	Emitted    map[string]cogShown    `json:"emitted"`
	Dismissed  map[string]float64     `json:"dismissed"`
	Producers  map[string]float64     `json:"producers"`
	Sessions   map[string]*cogSession `json:"sessions"`
	Watched    map[string]cogWatch    `json:"watched"`
	Noticed    map[string]float64     `json:"noticed"`
}

func cogScanPath(cwd string) string {
	return filepath.Join(findProjectRoot(cwd), ".claude", "mcm-picture", "cognition.json")
}

func cogLedgerPath(cwd string) string {
	return filepath.Join(findProjectRoot(cwd), ".claude", "mcm-cognition.json")
}

func cogLock(cwd string, wait time.Duration) (func(), bool) {
	path := cogLedgerPath(cwd) + ".lock"
	if os.MkdirAll(filepath.Dir(path), 0o755) != nil {
		return nil, false
	}
	return tryLock(path, wait)
}

func newCid() string {
	b := make([]byte, 6)
	if _, err := rand.Read(b); err != nil {
		return strconv.FormatInt(time.Now().UnixNano(), 36)
	}
	return hex.EncodeToString(b)
}

// cogLoadScan is the scan file, or nil and why: "no_scan" when there is none, "bad_file" when it cannot be used.
func cogLoadScan(path string) (*cogScanFile, string) {
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, "no_scan"
		}
		return nil, "bad_file"
	}
	f := &cogScanFile{}
	if len(raw) > 4*cogAnswerCap || json.Unmarshal(raw, f) != nil || f.Version != cogVersion {
		return nil, "bad_file"
	}
	for i := range f.Candidates {
		if !f.Candidates[i].wellFormed() {
			return nil, "bad_file"
		}
	}
	return f, ""
}

func cogSaveScan(path string, f *cogScanFile) bool {
	if f.Candidates == nil {
		f.Candidates = []cogCandidate{}
	}
	raw, err := json.Marshal(f)
	return err == nil && cogWrite(path, raw)
}

func newLedger() *cogLedger {
	return &cogLedger{Version: cogVersion, Day: []float64{}, Emitted: map[string]cogShown{}, Dismissed: map[string]float64{},
		Producers: map[string]float64{}, Sessions: map[string]*cogSession{}, Watched: map[string]cogWatch{}, Noticed: map[string]float64{}}
}

// cogLoadLedger is the ledger, a new one when there is none; state is "" | "corrupt" | "unreadable".
func cogLoadLedger(path string) (*cogLedger, string) {
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return newLedger(), ""
		}
		return newLedger(), "unreadable"
	}
	l := newLedger()
	if json.Unmarshal(raw, l) != nil || l.Version != cogVersion {
		return newLedger(), "corrupt"
	}
	fresh := newLedger()
	if l.Day == nil {
		l.Day = fresh.Day
	}
	if l.Emitted == nil {
		l.Emitted = fresh.Emitted
	}
	if l.Dismissed == nil {
		l.Dismissed = fresh.Dismissed
	}
	if l.Producers == nil {
		l.Producers = fresh.Producers
	}
	if l.Sessions == nil {
		l.Sessions = fresh.Sessions
	}
	if l.Watched == nil {
		l.Watched = fresh.Watched
	}
	if l.Noticed == nil {
		l.Noticed = fresh.Noticed
	}
	for k, s := range l.Sessions {
		if s == nil {
			delete(l.Sessions, k)
		}
	}
	return l, ""
}

func cogSaveLedger(path string, l *cogLedger, now float64) bool {
	l.At = now
	raw, err := json.Marshal(l)
	return err == nil && cogWrite(path, raw)
}

func (l *cogLedger) session(id string, now float64) *cogSession {
	s := l.Sessions[id]
	if s == nil {
		s = &cogSession{}
		l.Sessions[id] = s
		for len(l.Sessions) > cogSessionsMax {
			oldest := ""
			for k, v := range l.Sessions {
				if k != id && (oldest == "" || v.PromptAt < l.Sessions[oldest].PromptAt || v.PromptAt == l.Sessions[oldest].PromptAt && k < oldest) {
					oldest = k
				}
			}
			delete(l.Sessions, oldest)
		}
	}
	return s
}

// wellFormed: every field is of the size and shape the contract allows.
func (c *cogCandidate) wellFormed() bool {
	if !cogFpRE.MatchString(c.Fingerprint) || len(c.References) == 0 || len(c.References) > cogRefsMax ||
		len(c.Params) > cogRefsMax || len(c.Labels) > cogRefsMax {
		return false
	}
	for _, r := range c.References {
		if !cogRefRE.MatchString(r) {
			return false
		}
	}
	for _, s := range []string{c.Producer, c.FactType, c.ObservedAt, c.EvidenceAt, c.ExpiresAt, c.DueAt, c.Confidence, c.Urgency, c.Template} {
		if len(s) > cogFieldMax {
			return false
		}
	}
	for k, v := range c.Params {
		if len(k) > cogFieldMax || len(v) > cogFieldMax {
			return false
		}
	}
	for k, v := range c.Labels {
		if len(k) > cogFieldMax || len(v) > 4*cogFieldMax {
			return false
		}
	}
	return true
}

func cogTime(s string) (float64, bool) {
	if s == "" {
		return 0, false
	}
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return 0, false
	}
	return float64(t.UnixNano()) / 1e9, true
}

func (c *cogCandidate) expired(now float64) bool {
	at, ok := cogTime(c.ExpiresAt)
	return !ok || at <= now
}

type cogStat struct {
	Candidates int  `json:"candidates"`
	Truncated  bool `json:"truncated"`
}

type cogAnswer struct {
	Version    *int               `json:"version"`
	Error      string             `json:"error"`
	Policy     string             `json:"policy"`
	Candidates *[]cogCandidate    `json:"candidates"`
	Producers  map[string]cogStat `json:"producers"`
	Cursor     string             `json:"cursor"`
	Wrapped    bool               `json:"wrapped"`
	Truncated  bool               `json:"truncated"`
	Deadline   bool               `json:"deadline"`
	Result     *string            `json:"result"`
}

// cogParse is the answer when it is the contract, else nil and the status of the failure.
func cogParse(text string) (*cogAnswer, string) {
	if len(text) > cogAnswerCap {
		return nil, "too_big"
	}
	a := &cogAnswer{}
	if json.Unmarshal([]byte(text), a) != nil {
		return nil, "bad"
	}
	if a.Version == nil && a.Result != nil {
		inner := &cogAnswer{}
		if json.Unmarshal([]byte(*a.Result), inner) != nil {
			return nil, "bad"
		}
		a = inner
	}
	if a.Version == nil || *a.Version != cogVersion {
		return nil, "bad"
	}
	if a.Error != "" {
		return nil, "refused"
	}
	if a.Candidates == nil || len(*a.Candidates) > cogLimit || !cogCursorRE.MatchString(a.Cursor) {
		return nil, "bad"
	}
	for i := range *a.Candidates {
		if !(*a.Candidates)[i].wellFormed() {
			return nil, "bad"
		}
	}
	return a, ""
}

func cogWait(fails int) float64 {
	if fails < 0 {
		fails = 0
	}
	if fails >= len(cogBackoff) {
		fails = len(cogBackoff) - 1
	}
	return cogBackoff[fails]
}

// cogDue: is it time to ask again. A stamp a little ahead of the clock waits; one far ahead is not believed.
func cogDue(f *cogScanFile, now float64) bool {
	if f.Tried <= 0 || f.Tried-now > cogStampAhead {
		return true
	}
	return now-f.Tried >= cogWait(f.Fails)
}

// cogMerge keeps earlier candidates that have not expired beside the new ones, newest first.
func cogMerge(old, fresh []cogCandidate, now float64) []cogCandidate {
	out := []cogCandidate{}
	seen := map[string]bool{}
	for _, list := range [][]cogCandidate{fresh, old} {
		for _, c := range list {
			if !seen[c.Fingerprint] && !c.expired(now) && len(out) < cogKeep {
				seen[c.Fingerprint] = true
				out = append(out, c)
			}
		}
	}
	return out
}

func cogIsPrompt(event map[string]any) bool {
	if name, _ := event["hook_event_name"].(string); name != "" {
		return name == "UserPromptSubmit"
	}
	_, isText := event["prompt"].(string)
	return isText && !truthy(event["tool_name"])
}

func cogSubagent(event map[string]any) bool {
	return truthy(event["agent_id"]) || truthy(event["agent_type"])
}

// cogWatched folds the lessons this session was shown into the watch set and returns it, newest first.
func cogWatched(event map[string]any, cwd string, now float64) []string {
	shown := []string{}
	if entry, ok := readState(statePath(cwd))[agentKey(event)].(map[string]any); ok {
		for _, field := range []string{"lessons_shown", "admit_shown"} {
			m, _ := entry[field].(map[string]any)
			for key := range m {
				if i := strings.Index(key, ":"); i > 0 {
					if ref := key[:i] + "#" + key[i+1:]; cogWatchRE.MatchString(ref) {
						shown = append(shown, ref)
					}
				}
			}
		}
	}
	sort.Strings(shown)
	unlock, ok := cogLock(cwd, cogScanLock)
	if !ok {
		return []string{}
	}
	defer unlock()
	path := cogLedgerPath(cwd)
	l, state := cogLoadLedger(path)
	if state != "" {
		return []string{}
	}
	changed := l.prune(now)
	for _, ref := range shown {
		changed = l.watch(ref, "lesson", now) || changed
	}
	if changed {
		cogSaveLedger(path, l, now)
	}
	refs := make([]string, 0, len(l.Watched))
	for ref := range l.Watched {
		refs = append(refs, ref)
	}
	sort.Slice(refs, func(i, j int) bool {
		a, b := l.Watched[refs[i]], l.Watched[refs[j]]
		if a.Src != b.Src {
			return a.Src == "fetch"
		}
		if a.At != b.At {
			return a.At > b.At
		}
		return refs[i] < refs[j]
	})
	return refs
}

// watch adds a reference unless a notice named it; an entry the agent fetched outranks one it was only shown.
func (l *cogLedger) watch(ref, src string, now float64) bool {
	if _, said := l.Noticed[ref]; said {
		return false
	}
	if old, has := l.Watched[ref]; has && (src == "lesson" || old.Src == "fetch" && old.At == now) {
		return false
	}
	l.Watched[ref] = cogWatch{At: now, Src: src}
	for len(l.Watched) > cogWatchMax {
		oldest := ""
		for k, w := range l.Watched {
			o := l.Watched[oldest]
			if oldest == "" || w.Src != o.Src && w.Src == "lesson" || w.Src == o.Src && (w.At < o.At || w.At == o.At && k < oldest) {
				oldest = k
			}
		}
		delete(l.Watched, oldest)
	}
	return true
}

func (l *cogLedger) prune(now float64) bool {
	changed := false
	for ref, w := range l.Watched {
		if now-w.At > cogWatchTTL {
			delete(l.Watched, ref)
			changed = true
		}
	}
	return changed
}

// cogNoteFetch watches an entry the agent fetched with get_entry, once the result shows it was there.
func cogNoteFetch(event map[string]any, cwd string) {
	tool, _ := event["tool_name"].(string)
	suffix, ok := mcpSuffix(tool)
	if !ok || suffix != "get_entry" || cogSubagent(event) {
		return
	}
	input := toolInput(event)
	kind, _ := input["entity_type"].(string)
	id, ok := asInt(input["entry_id"])
	if !ok || id <= 0 {
		return
	}
	num := strconv.FormatInt(id, 10)
	ref := kind + "#" + num
	raw, err := json.Marshal(event["tool_response"])
	if err != nil || !cogWatchRE.MatchString(ref) || !strings.Contains(string(raw), "#"+num+" ["+kind+"]") {
		return
	}
	unlock, ok := cogLock(cwd, cogScanLock)
	if !ok {
		return
	}
	defer unlock()
	path := cogLedgerPath(cwd)
	l, state := cogLoadLedger(path)
	if state != "" {
		return
	}
	now := cogClock()
	l.prune(now)
	if l.watch(ref, "fetch", now) {
		cogSaveLedger(path, l, now)
	}
}

type cogScanned struct {
	id    string
	fresh []cogCandidate
}

// cogReserve stamps the attempt under the lock, so of several prepares at once only one asks.
func cogReserve(cwd string, now float64) *cogScanFile {
	unlock, ok := cogLock(cwd, cogScanLock)
	if !ok {
		return nil
	}
	defer unlock()
	path := cogScanPath(cwd)
	f, _ := cogLoadScan(path)
	if f == nil {
		f = &cogScanFile{Version: cogVersion}
	}
	if !cogDue(f, now) {
		return nil
	}
	f.Tried = now
	f.Scans++
	if !cogSaveScan(path, f) {
		return nil
	}
	return f
}

// cognitionScan asks the store for candidates when a scan is due. It sends the watch set, the cursor and a seed, and nothing of the session.
func cognitionScan(event map[string]any, cwd, cid string) *cogScanned {
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return nil
	}
	now := cogClock()
	f := cogReserve(cwd, now)
	if f == nil {
		return nil
	}
	watched := cogWatched(event, cwd, now)
	t0 := time.Now()
	got, err := callResults(url, headers, []toolCall{{"cognition_candidates", map[string]any{
		"watched": watched, "cursor": f.Cursor, "seed": f.Scans, "limit": cogLimit}}}, cogBudget)
	status, text := "", ""
	var answer *cogAnswer
	switch {
	case errors.Is(err, errNoTool):
		status = "no_tool"
	case err != nil && isTimeout(err):
		status = "timeout"
	case err != nil:
		status = "error"
	default:
		if text, err = mcpText(got[0]); err != nil {
			status = "bad"
		} else if truthy(got[0]["isError"]) {
			status = "is_error"
			if strings.Contains(strings.ToLower(text), "unknown tool") {
				status = "no_tool"
			}
		} else {
			answer, status = cogParse(text)
		}
	}
	record := map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(event), "action": "cognition_scan", "cid": cid,
		"ms": time.Since(t0).Milliseconds(), "seed": f.Scans, "watched": len(watched), "candidates": 0}
	path := cogScanPath(cwd)
	unlock, locked := cogLock(cwd, cogScanLock)
	if g, _ := cogLoadScan(path); g != nil {
		g.Tried, g.Scans = f.Tried, f.Scans
		f = g
	}
	var out *cogScanned
	if answer != nil {
		keptFails, keptCursor, keptAt, keptScan, kept := f.Fails, f.Cursor, f.At, f.Scan, f.Candidates
		status = "ok"
		if len(*answer.Candidates) == 0 {
			status = "empty"
		}
		f.Fails, f.Cursor, f.At, f.Scan, f.Status = 0, answer.Cursor, now, cid, status
		f.Candidates = cogMerge(kept, *answer.Candidates, now)
		if cogSaveScan(path, f) {
			out = &cogScanned{id: cid, fresh: *answer.Candidates}
			per := map[string]any{}
			for _, name := range cogNames {
				per[name] = answer.Producers[name].Candidates
			}
			record["candidates"], record["producers"] = len(*answer.Candidates), per
			record["truncated"], record["deadline"], record["wrapped"] = answer.Truncated, answer.Deadline, answer.Wrapped
		} else {
			status = "write_failed"
			f.Fails, f.Cursor, f.At, f.Scan, f.Candidates = keptFails, keptCursor, keptAt, keptScan, kept
		}
	}
	if out == nil {
		f.Fails++
		if status == "no_tool" || f.Fails >= len(cogBackoff) {
			f.Fails = len(cogBackoff) - 1
		}
		f.Status = status
		cogSaveScan(path, f)
	}
	if locked {
		unlock()
	}
	record["status"], record["fails"] = status, f.Fails
	appendEvent(eventsPath(cwd), record)
	return out
}

// cognitionPrepare is the background side: it notes what the agent fetched and, on a prompt, scans when due.
func cognitionPrepare(event map[string]any, cwd string) {
	defer func() { recover() }()
	if cwd == "" || cognitionMode() != "live" {
		return
	}
	cogNoteFetch(event, cwd)
	if noscanArg || !cogIsPrompt(event) || cogSubagent(event) {
		return
	}
	cognitionScan(event, cwd, newCid())
}

// cogBadMode logs an unusable MCM_COGNITION once per session.
func cogBadMode(event map[string]any, cwd string) {
	session, _ := event["session_id"].(string)
	unlock, ok := cogLock(cwd, cogLockWait)
	if !ok {
		return
	}
	defer unlock()
	path := cogLedgerPath(cwd)
	l, state := cogLoadLedger(path)
	now := cogClock()
	if s := l.session(session, now); state == "" && !s.BadMode {
		s.BadMode, s.PromptAt = true, now
		if cogSaveLedger(path, l, now) {
			appendEvent(eventsPath(cwd), map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(event),
				"action": "cognition_opportunity", "cid": newCid(), "decision": "skipped", "reason": "invalid_mode"})
		}
	}
}

// cognitionPrompt is the blocking side of a prepared UserPromptSubmit.
func cognitionPrompt(event map[string]any, cwd, prompt string) {
	defer func() { recover() }()
	switch cognitionMode() {
	case "invalid":
		cogBadMode(event, cwd)
	}
}

func runCognitionWake(raw []byte) int {
	return 0
}
