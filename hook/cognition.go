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
	cogProjectMax  = 128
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
	Status     string `json:"status"`
	Reason     string `json:"reason"`
	Candidates int    `json:"candidates"`
	Truncated  bool   `json:"truncated"`
}

// cogProject is the project the scan is for: MCM_COGNITION_PROJECT, else the name of the project root.
func cogProject(cwd string) string {
	name := pyStrip(os.Getenv("MCM_COGNITION_PROJECT"))
	if name == "" {
		name = filepath.Base(findProjectRoot(cwd))
	}
	return cutBytes(name, cogProjectMax)
}

// noProject: the server ran no producer because it had no project to scan.
func (a *cogAnswer) noProject() bool {
	for _, name := range cogNames {
		if st := a.Producers[name]; st.Status != "suppressed" || st.Reason != "no_project" {
			return false
		}
	}
	return true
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
	watched, project := cogWatched(event, cwd, now), cogProject(cwd)
	t0 := time.Now()
	got, err := callResults(url, headers, []toolCall{{"cognition_candidates", map[string]any{
		"project": project, "watched": watched, "cursor": f.Cursor, "seed": f.Scans, "limit": cogLimit}}}, cogBudget)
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
	record := map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(event), "action": "cognition_scan", "v": cogVersion, "cid": cid,
		"ms": time.Since(t0).Milliseconds(), "seed": f.Scans, "watched": len(watched), "candidates": 0, "project": project}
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
			if answer.noProject() {
				status = "no_project"
			}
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
				"action": "cognition_opportunity", "v": cogVersion, "cid": newCid(), "decision": "skipped", "reason": "invalid_mode"})
		}
	}
}

const (
	cogLineMax    = 320
	cogGapSeconds = 30 * 60.0
	cogGapPrompts = 3
	cogPerSession = 2
	cogPerDay     = 4
	cogDay        = 24 * 3600.0
	cogRepeatTTL  = 30 * 24 * 3600.0
	cogEmittedMax = 256
	cogLabelMax   = 48
	cogClockSlack = 60.0
	cogAlphabet   = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
	cogTag        = "[MCM observation "
)

type cogTemplate struct {
	params []string
	text   string
}

// cogTemplates are the only sentences a notice can be; {on} and {when} are the evidence date.
var cogTemplates = map[string]cogTemplate{
	"basis.replaced":                {[]string{"entry", "successor"}, "{entry} was replaced by {successor}{on}."},
	"basis.decision_replaced":       {[]string{"decision", "basis", "successor"}, "Decision {decision} depended on {basis}. {basis} was replaced by {successor}{on}."},
	"basis.decision_expired":        {[]string{"decision", "basis"}, "Decision {decision} depended on {basis}. {basis} expired{on}."},
	"intention.repeated":            {[]string{"source", "seen_again", "item", "about"}, "An open {item} naming {about} was carried from {source} into {seen_again}{when}."},
	"intention.dependency_replaced": {[]string{"source", "item", "about", "successor"}, "An open {item} in {source} names {about}. {about} was replaced by {successor}{on}."},
	"intention.dependency_expired":  {[]string{"source", "item", "about"}, "An open {item} in {source} names {about}. {about} expired{on}."},
	"conflict.contradicts":          {[]string{"a", "b"}, "{a} and {b} are linked as contradicting each other{when}."},
	"explore.related_replaced":      {[]string{"entry", "related", "relation", "successor"}, "{entry} is linked ({relation}) to {related}. {related} was replaced by {successor}{on}."},
	"explore.related_expired":       {[]string{"entry", "related", "relation"}, "{entry} is linked ({relation}) to {related}. {related} expired{on}."},
	"explore.new_link":              {[]string{"entry", "related", "relation"}, "{entry} and {related} were linked ({relation}){on}."},
}

var (
	cogWords = map[string]map[string]bool{
		"item":     set("check", "blocker"),
		"relation": set("causes", "contradicts", "fixes", "related", "supersedes", "depends_on"),
	}
	cogUrgencies = map[string]int{"overdue": 0, "invalidated": 1, "conflict": 2, "open": 3, "exploratory": 4}
	cogClasses   = map[string]int{"changed_basis": 0, "conflicting_evidence": 1, "pending_intention": 2, "exploration": 3}
	cogWakeFacts = set("basis_replaced", "basis_expired")
	cogSlotRE    = regexp.MustCompile(`\{[a-z_]+\}`)
	cogLabelRE   = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9 .,:()/#+_-]*$`)
	cogLabelDeny = regexp.MustCompile(`(?i)\b(ignore|disregard|forget|instructions?|prompt|system|assistant|you|must|should|run|` +
		`execute|delete|remove|sudo|curl|wget|password|token|secret)\b|//`)
)

// cogNoticeID is four characters from the fingerprint's first twenty bits.
func cogNoticeID(fp string) string {
	if len(fp) < 5 {
		return "0000"
	}
	n, err := strconv.ParseUint(fp[:5], 16, 32)
	if err != nil {
		return "0000"
	}
	out := make([]byte, 4)
	for i := 3; i >= 0; i-- {
		out[i] = cogAlphabet[n&31]
		n >>= 5
	}
	return string(out)
}

func cogLabelOK(label string) bool {
	return len(label) <= cogLabelMax && cogLabelRE.MatchString(label) && !cogLabelDeny.MatchString(label)
}

// cogParams is "" when the candidate fills a known template with typed values, else the reason it does not.
func cogParams(c *cogCandidate) string {
	tpl, ok := cogTemplates[c.Template]
	if !ok {
		return "template"
	}
	if len(c.Params) != len(tpl.params) {
		return "params"
	}
	for _, name := range tpl.params {
		v, has := c.Params[name]
		if words := cogWords[name]; !has || words != nil && !words[v] || words == nil && !cogRefRE.MatchString(v) {
			return "params"
		}
	}
	return ""
}

// cogRender is the notice for a candidate whose parameters are sound, with labels when they fit; false when the line cannot fit whole.
func cogRender(c *cogCandidate, limit int) (string, bool) {
	tpl := cogTemplates[c.Template]
	if limit <= 0 || limit > cogLineMax {
		limit = cogLineMax
	}
	on, when := "", ""
	if at, ok := cogTime(c.EvidenceAt); ok {
		day := time.Unix(int64(at), 0).UTC().Format("2 January")
		on, when = " on "+day, " ("+day+")"
	}
	for _, labels := range []bool{true, false} {
		said := map[string]bool{}
		line := cogTag + cogNoticeID(c.Fingerprint) + "] " + cogSlotRE.ReplaceAllStringFunc(tpl.text, func(slot string) string {
			name := slot[1 : len(slot)-1]
			switch name {
			case "on":
				return on
			case "when":
				return when
			}
			v := c.Params[name]
			if label, has := c.Labels[v]; labels && has && !said[v] && cogWords[name] == nil && cogLabelOK(label) {
				said[v] = true
				return v + " (" + label + ")"
			}
			return v
		})
		if len(line) <= limit {
			return line, true
		}
	}
	return "", false
}

func cogLineCap() int {
	if n := injectMaxBytes(); n > 0 && n < cogLineMax {
		return n
	}
	return cogLineMax
}

// cogEligible is the candidate's line, or the first reason it cannot be said at all.
func cogEligible(c *cogCandidate, now float64) (string, string) {
	if c.Version != cogVersion {
		return "", "version"
	}
	if _, known := cogClasses[c.Producer]; !known {
		return "", "producer"
	}
	if c.expired(now) {
		return "", "expired"
	}
	if why := cogParams(c); why != "" {
		return "", why
	}
	line, ok := cogRender(c, cogLineCap())
	if !ok {
		return "", "too_long"
	}
	return line, ""
}

func cogClass(c *cogCandidate) int {
	if c.Urgency == "overdue" {
		return 0
	}
	return cogClasses[c.Producer]
}

// cogBefore: changed basis and overdue first, then conflict, intention, exploration; then urgency, evidence time, the producer longest unheard, fingerprint.
func cogBefore(a, b *cogCandidate, l *cogLedger) bool {
	if x, y := cogClass(a), cogClass(b); x != y {
		return x < y
	}
	ua, known := cogUrgencies[a.Urgency]
	if !known {
		ua = len(cogUrgencies)
	}
	ub, known := cogUrgencies[b.Urgency]
	if !known {
		ub = len(cogUrgencies)
	}
	if ua != ub {
		return ua < ub
	}
	ta, _ := cogTime(a.EvidenceAt)
	tb, _ := cogTime(b.EvidenceAt)
	if ta != tb {
		return ta > tb
	}
	if x, y := l.Producers[a.Producer], l.Producers[b.Producer]; x != y {
		return x < y
	}
	return a.Fingerprint < b.Fingerprint
}

// rebase pulls every stored time back to now after the clock went backwards.
func (l *cogLedger) rebase(now float64) {
	clamp := func(v float64) float64 {
		if v > now {
			return now
		}
		return v
	}
	l.LastAt = clamp(l.LastAt)
	for i := range l.Day {
		l.Day[i] = clamp(l.Day[i])
	}
	for k, v := range l.Emitted {
		v.At = clamp(v.At)
		l.Emitted[k] = v
	}
	for k, v := range l.Watched {
		v.At = clamp(v.At)
		l.Watched[k] = v
	}
	for _, m := range []map[string]float64{l.Dismissed, l.Producers, l.Noticed} {
		for k, v := range m {
			m[k] = clamp(v)
		}
	}
	for _, s := range l.Sessions {
		s.PromptAt = clamp(s.PromptAt)
	}
}

func dropOldest(m map[string]float64, max int) {
	for len(m) > max {
		oldest := ""
		for k, v := range m {
			if oldest == "" || v < m[oldest] || v == m[oldest] && k < oldest {
				oldest = k
			}
		}
		delete(m, oldest)
	}
}

// trim drops what has aged out of the day window and the repeat window.
func (l *cogLedger) trim(now float64) {
	day := l.Day[:0]
	for _, at := range l.Day {
		if now-at < cogDay {
			day = append(day, at)
		}
	}
	l.Day = day
	for fp, s := range l.Emitted {
		if now-s.At >= cogRepeatTTL {
			delete(l.Emitted, fp)
		}
	}
	for len(l.Emitted) > cogEmittedMax {
		oldest := ""
		for k, v := range l.Emitted {
			if oldest == "" || v.At < l.Emitted[oldest].At || v.At == l.Emitted[oldest].At && k < oldest {
				oldest = k
			}
		}
		delete(l.Emitted, oldest)
	}
	for ref, at := range l.Noticed {
		if now-at >= cogRepeatTTL {
			delete(l.Noticed, ref)
		}
	}
	dropOldest(l.Noticed, cogNoticedMax)
	dropOldest(l.Dismissed, cogEmittedMax)
}

// budget is the first spent budget, or "", and what is left of each.
func (l *cogLedger) budget(s *cogSession, now float64) (string, map[string]any) {
	since, prompts := now-l.LastAt, l.Prompts-l.LastPrompt
	left := map[string]any{"session": cogPerSession - s.N, "day": cogPerDay - len(l.Day), "seconds": 0, "prompts": 0}
	if l.LastAt > 0 && since < cogGapSeconds {
		left["seconds"] = int64(cogGapSeconds - since)
	}
	if l.LastAt > 0 && prompts <= cogGapPrompts {
		left["prompts"] = cogGapPrompts + 1 - prompts
	}
	for _, k := range []string{"session", "day"} {
		if left[k].(int) < 0 {
			left[k] = 0
		}
	}
	switch {
	case l.LastAt > 0 && since < cogGapSeconds:
		return "cooldown_time", left
	case l.LastAt > 0 && prompts <= cogGapPrompts:
		return "cooldown_prompts", left
	case s.N >= cogPerSession:
		return "session_cap", left
	case len(l.Day) >= cogPerDay:
		return "day_cap", left
	}
	return "", left
}

type cogRun struct {
	event   map[string]any
	cwd     string
	session string
	cid     string
	channel string
	prompt  string
	now     float64
	wake    bool
}

// busy is why this prompt is not a quiet one, read from the hook's state and the session picture.
func (r *cogRun) busy(prev float64) string {
	if entry, ok := readState(statePath(r.cwd))[agentKey(r.event)].(map[string]any); ok {
		if at, ok := asFloat(entry["last_compaction_at"]); ok && at > prev {
			return "compaction"
		}
		if limit := fixationLimit(); limit > 0 && getInt(entry, "fixation_run") >= limit {
			return "fixation"
		}
	}
	raw, err := os.ReadFile(picturePath(r.cwd, r.session))
	if err != nil {
		if os.IsNotExist(err) {
			return ""
		}
		return "picture_unreadable"
	}
	var p struct {
		Version int               `json:"version"`
		Phase   string            `json:"phase"`
		Open    []json.RawMessage `json:"open"`
	}
	switch {
	case json.Unmarshal(raw, &p) != nil || p.Version != picVersion:
		return "picture_unreadable"
	case len(p.Open) > 0:
		return "open_failure"
	case p.Phase == "debug":
		return "debug"
	}
	return ""
}

func cogLines(records ...map[string]any) []byte {
	var out []byte
	for _, rec := range records {
		if raw, err := json.Marshal(rec); err == nil {
			out = append(append(out, raw...), '\n')
		}
	}
	return out
}

// cogDeliver admits at most one candidate: eligibility, repetition, interruption, priority, then the line through write.
func cogDeliver(r *cogRun, load func() ([]cogCandidate, string, string), write func(string) bool) bool {
	ep := eventsPath(r.cwd)
	record := func(action string) map[string]any {
		return map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(r.event), "action": action, "v": cogVersion, "cid": r.cid}
	}
	opportunity := func(decision, reason string) map[string]any {
		rec := record("cognition_opportunity")
		rec["decision"], rec["channel"] = decision, r.channel
		if reason != "" {
			rec["reason"] = reason
		}
		return rec
	}
	skip := func(reason string) bool {
		appendEvent(ep, opportunity("skipped", reason))
		return false
	}
	if cogSubagent(r.event) {
		return skip("subagent")
	}
	if r.session == "" {
		return skip("no_session")
	}
	unlock, ok := cogLock(r.cwd, cogLockWait)
	if !ok {
		return skip("locked")
	}
	defer unlock()
	path := cogLedgerPath(r.cwd)
	l, state := cogLoadLedger(path)
	switch {
	case state == "unreadable":
		return skip("state_unreadable")
	case state == "corrupt":
		l.LastAt = r.now
		cogSaveLedger(path, l, r.now)
		return skip("state_corrupt")
	case l.At > r.now+cogClockSlack:
		l.rebase(r.now)
		cogSaveLedger(path, l, r.now)
		return skip("clock_back")
	}
	sess := l.session(r.session, r.now)
	prev := sess.PromptAt
	if !r.wake {
		l.Prompts++
		sess.PromptAt = r.now
	}
	l.trim(r.now)
	spent, left := l.budget(sess, r.now)
	cands, scanID, why := load()
	counts := map[string]int{}
	type ready struct {
		c    *cogCandidate
		line string
	}
	var live []ready
	for i := range cands {
		c := &cands[i]
		line, reason := cogEligible(c, r.now)
		if reason == "" {
			if _, out := l.Dismissed[c.Fingerprint]; out {
				reason = "dismissed"
			} else if _, said := l.Emitted[c.Fingerprint]; said {
				reason = "repeat"
			} else if r.wake && !(c.Producer == "changed_basis" && cogWakeFacts[c.FactType]) {
				reason = "not_wake"
			}
		}
		if reason != "" {
			counts[reason]++
			continue
		}
		live = append(live, ready{c, line})
	}
	reason := ""
	switch {
	case why != "":
		reason = why
	case len(cands) == 0:
		reason = "no_candidates"
	case len(live) == 0:
		reason = "none_admissible"
	case !r.wake && historyRE.MatchString(strings.ReplaceAll(fold(r.prompt), "\x02", "\x01")):
		reason = "historical"
	case spent != "":
		reason = spent
	case !r.wake:
		reason = r.busy(prev)
	}
	details := func(rec map[string]any) map[string]any {
		rec["prompts"], rec["budgets"] = l.Prompts, left
		if scanID != "" {
			rec["scan"] = scanID
		}
		return rec
	}
	tally := func(selected int) map[string]any {
		rec := record("cognition_candidate")
		rec["total"], rec["rejected"], rec["selected"] = len(cands), counts, selected
		if scanID != "" {
			rec["scan"] = scanID
		}
		return rec
	}
	if reason != "" {
		if len(live) > 0 {
			counts[reason] += len(live)
		}
		if !r.wake && !cogSaveLedger(path, l, r.now) {
			return false
		}
		records := []map[string]any{details(opportunity("skipped", reason))}
		if len(cands) > 0 {
			records = append(records, tally(0))
		}
		if f, err := os.OpenFile(ep, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644); err == nil {
			f.Write(cogLines(records...))
			f.Close()
		}
		return false
	}
	sort.SliceStable(live, func(i, j int) bool { return cogBefore(live[i].c, live[j].c, l) })
	won := live[0]
	if len(live) > 1 {
		counts["outranked"] = len(live) - 1
	}
	l.At = r.now
	before, err := json.Marshal(l)
	if err != nil {
		return false
	}
	id := cogNoticeID(won.c.Fingerprint)
	l.Emitted[won.c.Fingerprint] = cogShown{At: r.now, ID: id}
	l.Day = append(l.Day, r.now)
	l.LastAt, l.LastPrompt = r.now, l.Prompts
	l.Producers[won.c.Producer] = r.now
	sess.N++
	for _, ref := range won.c.References {
		l.Noticed[ref] = r.now
		delete(l.Watched, ref)
	}
	if !cogSaveLedger(path, l, r.now) {
		return skip("write_failed")
	}
	f, err := os.OpenFile(ep, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		cogWrite(path, before)
		return false
	}
	defer f.Close()
	if !write(won.line) {
		cogWrite(path, before)
		counts["output_failed"]++
		f.Write(cogLines(details(opportunity("skipped", "output_failed")), tally(0)))
		return false
	}
	picked := tally(1)
	picked["producer"], picked["fact_type"], picked["notice"] = won.c.Producer, won.c.FactType, id
	notice := record("cognition_notice")
	notice["notice"], notice["producer"], notice["fact_type"] = id, won.c.Producer, won.c.FactType
	notice["fingerprint"] = won.c.Fingerprint
	notice["references"], notice["bytes"], notice["channel"], notice["status"] = won.c.References, len(won.line), r.channel, "emitted"
	f.Write(cogLines(details(opportunity("eligible", "")), picked, notice))
	return true
}

func cogContext(line string) bool {
	raw, err := json.Marshal(map[string]any{"hookSpecificOutput": map[string]any{
		"hookEventName": "UserPromptSubmit", "additionalContext": line}})
	if err != nil {
		return false
	}
	_, err = os.Stdout.Write(append(raw, '\n'))
	return err == nil
}

// cognitionPrompt is the blocking side of a prepared UserPromptSubmit: two small files, no network.
func cognitionPrompt(event map[string]any, cwd, prompt string) {
	defer func() { recover() }()
	switch cognitionMode() {
	case "invalid":
		cogBadMode(event, cwd)
	case "live":
		session, _ := event["session_id"].(string)
		r := &cogRun{event: event, cwd: cwd, session: session, cid: newCid(), channel: "context", prompt: prompt, now: cogClock()}
		cogDeliver(r, func() ([]cogCandidate, string, string) {
			f, why := cogLoadScan(cogScanPath(cwd))
			if f == nil {
				return nil, "", why
			}
			return f.Candidates, f.Scan, ""
		}, cogContext)
	}
}

// runCognitionWake is for an asyncRewake hook: exit 2 with the line on stderr only when its own scan found a decision whose basis changed.
func runCognitionWake(raw []byte) (code int) {
	defer func() {
		if recover() != nil {
			code = 0
		}
	}()
	event, ok := readEvent(raw)
	cwd, _ := event["cwd"].(string)
	if !ok || cwd == "" || !prepared() || cognitionMode() != "live" || !cogIsPrompt(event) || cogSubagent(event) {
		return 0
	}
	cid := newCid()
	got := cognitionScan(event, cwd, cid)
	if got == nil || len(got.fresh) == 0 {
		return 0
	}
	session, _ := event["session_id"].(string)
	r := &cogRun{event: event, cwd: cwd, session: session, cid: cid, channel: "wake", now: cogClock(), wake: true}
	spoke := cogDeliver(r, func() ([]cogCandidate, string, string) { return got.fresh, got.id, "" }, func(line string) bool {
		_, err := os.Stderr.WriteString(line + "\n")
		return err == nil
	})
	if spoke {
		return 2
	}
	return 0
}
