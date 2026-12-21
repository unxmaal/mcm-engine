package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
)

// Prepared candidates (#297): a background command asks the store, the blocking hooks read its file.
const (
	candVersion    = 1
	prepMaxQueries = 10
	prepWordTerms  = 4
	looseMinWords  = 4
	looseMaxWords  = 6
	prepLimit      = 8
	prepCallTerms  = 2
	prepFileTerms  = 2
	prepSaidTerms  = 2
	prepBudget     = 8 * time.Second
	candMaxAge     = 30 * 60.0
	candTextMax    = 8000
	prepFoundMax   = 24
)

// A lookup after a call asks at most prepAskMax one-term queries, taken in this order of source; the rest wait (#353).
const prepAskMax = 4

var prepAskOrder = []string{"failure", "call", "ask", "said", "words", "file"}

// Files the tools made (#353): under one of these directories below the project, under tasks outside one, or named by an id.
var (
	generatedDirs = set("tmp", "temp", "scratch", "scratchpad", "tool-results")
	sourceMarkers = []string{".git", "pyproject.toml"}
	uuidStemRE    = regexp.MustCompile(`^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
	hexStemRE     = regexp.MustCompile(`^[0-9a-f]{8,}$`)
	mixedStemRE   = regexp.MustCompile(`^[a-z][a-z0-9]*[0-9][a-z]+[0-9][a-z0-9]*$`)
)

func generatedPath(path string) bool {
	if path == "" {
		return false
	}
	p, abs, inProject := slashed(path), filepath.IsAbs(path), false
	if real, ok := resolve(path); abs && ok {
		if root, found := markedRoot(filepath.Dir(real), sourceMarkers); found {
			if rel, err := filepath.Rel(root, real); err == nil && !strings.HasPrefix(rel, "..") {
				p, inProject = slashed(rel), true
			}
		}
	}
	dirs := strings.Split(strings.ToLower(p), "/")
	for _, d := range dirs[:len(dirs)-1] {
		if generatedDirs[d] || (d == "tasks" && abs && !inProject) {
			return true
		}
	}
	stem, digits := fileTopic(path), 0
	for _, r := range stem {
		if r >= '0' && r <= '9' {
			digits++
		}
	}
	return uuidStemRE.MatchString(stem) || (digits >= 3 && hexStemRE.MatchString(stem)) ||
		(len(stem) >= 9 && mixedStemRE.MatchString(stem))
}

// lookupTerms are the call's terms for a lookup: what is run, path arguments too, but no file the tools made (#353).
func lookupTerms(tool string, ti map[string]any, cwd string) []string {
	made := func(path string) bool {
		if path != "" && cwd != "" && !filepath.IsAbs(path) {
			path = filepath.Join(cwd, path)
		}
		return generatedPath(path)
	}
	if cmd, ok := ti["command"].(string); ok && strings.EqualFold(tool, "bash") {
		ti = map[string]any{"command": argRE.ReplaceAllStringFunc(runLine(cmd), func(a string) string {
			if pathishRE.MatchString(a) && made(strings.Trim(a, `'"`)) {
				return "''"
			}
			return a
		})}
	} else if made(truthyStr(firstTruthy(ti, "file_path", "path"))) {
		return nil
	}
	return actionTermsFor(tool, ti).terms
}

var prepSources = []string{"failure", "call", "words", "file", "said", "ask", "loose"}

var (
	entryHeadRE = regexp.MustCompile(`^\[([A-Z]+)(?:/[A-Za-z_]+)? #([0-9]+)\][` + pyWS + `]*(.*)$`)
	namePartRE  = regexp.MustCompile(`[A-Za-z]{3,}`)
	taskIDRE    = regexp.MustCompile(`^[a-z0-9]*[0-9][a-z0-9]*[0-9][a-z0-9]*$`)
	askStop     = set(strings.Fields(`write writes written read reads add adds fix fixes see create creates
run runs running update updates change changes new also each every it should only just
please thanks okay yes sure next first second them their does that these those
into onto here there holds hold takes take gives give named name names called
prints print keeps keep starts start calls being
proceed through actually anything checking starting reading continuing searching running waiting
looking writing fixing adding testing building finished committed pushed agreed obviously
currently whatever yeah sorry possible problem explain installed expected know open project
something everything nothing already really maybe think going looks good great`)...)
)

type candEntry struct {
	Kind    string `json:"kind"`
	ID      string `json:"id"`
	Title   string `json:"title"`
	Queries []int  `json:"queries"`
}

type candFile struct {
	Version int         `json:"version"`
	At      float64     `json:"at"`
	Ask     string      `json:"ask"`
	Queries []string    `json:"queries"`
	Texts   []string    `json:"texts"`
	Entries []candEntry `json:"entries"`
	Ms      int64       `json:"ms"`
}

var preparedArg bool

// pluginMode is set by the word plugin before the command: there prepared mode is on unless switched off (#396).
var pluginMode bool

// prepared is on with MCM_PREPARED=1 or the word "prepared" before the command.
func prepared() bool {
	if preparedArg {
		return true
	}
	switch strings.ToLower(pyStrip(settingValue("PREPARED"))) {
	case "1", "true", "on", "yes":
		return true
	case "":
		return pluginMode
	}
	return false
}

func candPath(cwd, session string) string {
	return homeFile(cwd, "mcm-picture", picSidRE.ReplaceAllString(session, "_")+".cand.json")
}

// candRead is how the candidates file is read; a test counts the reads (#432).
var candRead = os.ReadFile

func loadCandidates(path string) *candFile {
	raw, err := candRead(path)
	if err != nil {
		return nil
	}
	c := &candFile{}
	if json.Unmarshal(raw, c) != nil || c.Version != candVersion || len(c.Texts) != len(c.Queries) {
		return nil
	}
	return c
}

func saveCandidates(path string, c *candFile) {
	if raw, err := json.Marshal(c); err == nil {
		writeAtomic(path, raw)
	}
}

// blocks splits a search answer into one text per entry, header line first.
func entryBlocks(text string) []string {
	var out []string
	var cur []string
	flush := func() {
		if len(cur) > 0 {
			out = append(out, strings.Join(cur, "\n"))
		}
		cur = nil
	}
	for _, line := range pySplitLines(text) {
		st := pyStrip(line)
		if entryHeadRE.MatchString(st) {
			flush()
			cur = []string{st}
		} else if cur != nil && st != "" && !strings.HasPrefix(st, "(summary view") {
			cur = append(cur, "  "+st)
		}
	}
	flush()
	return out
}

func entryKey(block string) (kind, id, title string) {
	head := block
	if i := strings.Index(block, "\n"); i >= 0 {
		head = block[:i]
	}
	m := entryHeadRE.FindStringSubmatch(head)
	if m == nil {
		return "", "", ""
	}
	id = strings.TrimLeft(m[2], "0")
	if id == "" {
		id = "0"
	}
	return strings.ToLower(m[1]), id, pyStrip(m[3])
}

func (c *candFile) index() {
	c.Entries = []candEntry{}
	at := map[string]int{}
	for qi, text := range c.Texts {
		for _, block := range entryBlocks(text) {
			kind, id, title := entryKey(block)
			key := kind + ":" + id
			i, was := at[key]
			if !was {
				i = len(c.Entries)
				at[key] = i
				c.Entries = append(c.Entries, candEntry{Kind: kind, ID: id, Title: title, Queries: []int{}})
			}
			if n := len(c.Entries[i].Queries); n == 0 || c.Entries[i].Queries[n-1] != qi {
				c.Entries[i].Queries = append(c.Entries[i].Queries, qi)
			}
		}
	}
}

// prepTerms are the words of a text worth one search each, best first.
func prepTerms(text string, max int) []string {
	if hasAnyPrefix(pyLstrip(text), machinePrefixes) {
		return nil
	}
	noPaths := absPathScan.blank(tagRE.ReplaceAllString(urlScan.blank(text), " "))
	var out []string
	seen := map[string]bool{}
	add := func(w string) {
		k := strings.ToLower(w)
		if runeLen(w) < 3 || seen[k] || stopWords[k] || askStop[k] {
			return
		}
		seen[k] = true
		out = append(out, w)
	}
	parts := func(w string) {
		for _, part := range namePartRE.FindAllString(w, -1) {
			if !strings.EqualFold(part, w) {
				add(strings.ToLower(part))
			}
		}
	}
	for _, f := range fileScan.groups(noPaths, 2) {
		if usable(f) && !taskIDRE.MatchString(f) {
			add(f)
			parts(f)
		}
	}
	for _, n := range issueScan.groups(noPaths, 2) {
		add(n)
	}
	words := filter(wordRE.FindAllString(noPaths, -1), usable)
	var plain []string
	for _, w := range words {
		if nameLike(w) {
			add(w)
			parts(w)
		} else if runeLen(w) >= 4 && !hasDigit(w) {
			plain = append(plain, w)
		}
	}
	sort.SliceStable(plain, func(i, j int) bool { return runeLen(plain[i]) > runeLen(plain[j]) })
	for _, w := range plain {
		add(w)
	}
	if len(out) > max {
		out = out[:max]
	}
	return out
}

// buildQueries are the searches to run for a session: its open failure, the call at hand, the files in play, the ask.
func buildQueries(p *picture, prompt string, call map[string]any) []string {
	out, _ := buildQueriesFrom(p, prompt, call)
	return out
}

// buildQueriesFrom also names, per query, which of prepSources gave it.
func buildQueriesFrom(p *picture, prompt string, call map[string]any) ([]string, []string) {
	out, src := []string{}, []string{}
	from := "failure"
	seen := map[string]bool{}
	add := func(t string) bool {
		k := strings.ToLower(pyStrip(t))
		if k == "" || seen[k] || len(out) >= prepMaxQueries {
			return false
		}
		seen[k] = true
		out, src = append(out, pyStrip(t)), append(src, from)
		return true
	}
	if p != nil {
		for i := len(p.Open) - 1; i >= 0; i-- {
			if p.Open[i].Term != "" && add(p.Open[i].Term) {
				break
			}
		}
	}
	from = "call"
	if call != nil {
		n := 0
		for _, t := range lookupTerms(truthyStr(call["tool_name"]), dict(call["tool_input"]), truthyStr(call["cwd"])) {
			if n < prepCallTerms && !genericTerm(t) && add(t) {
				n++
			}
		}
	}
	from = "words"
	if p != nil {
		n := 0
		for _, w := range p.Words {
			if n < prepWordTerms && add(w) {
				n++
			}
		}
	}
	from = "file"
	if p != nil {
		n := 0
		for _, f := range p.Files {
			if n < prepFileTerms && !generatedPath(f.Path) && add(fileTopic(f.Path)) {
				n++
			}
		}
	}
	ask := prompt
	if ask == "" && p != nil {
		ask = p.Ask
	}
	from = "said"
	if p != nil {
		for _, t := range prepTerms(p.Said, prepSaidTerms) {
			add(t)
		}
	}
	context := loose(out)
	askTerms := prepTerms(ask, prepMaxQueries)
	from = "ask"
	for _, t := range askTerms {
		add(t)
	}
	for _, q := range []string{context, loose(askTerms)} {
		if q != "" && !seen[strings.ToLower(q)] {
			seen[strings.ToLower(q)] = true
			out, src = append(out, q), append(src, "loose")
		}
	}
	return out, src
}

// foundIDs are the entries of one search answer as kind letter plus id, first max of them, and how many there were.
func foundIDs(text string, max int) ([]string, int) {
	ids, seen := []string{}, map[string]bool{}
	for _, block := range entryBlocks(text) {
		kind, id, _ := entryKey(block)
		key := kind + ":" + id
		if seen[key] {
			continue
		}
		seen[key] = true
		if len(ids) < max {
			switch kind {
			case "rule", "knowledge", "negative", "error":
				key = kind[:1] + id
			}
			ids = append(ids, key)
		}
	}
	return ids, len(seen)
}

// loose joins one-word terms into a query the store ranks by how many of them an entry holds.
func loose(terms []string) string {
	var words []string
	for _, t := range terms {
		if len(words) < looseMaxWords && !strings.ContainsAny(t, " \t") {
			words = append(words, t)
		}
	}
	if len(words) < looseMinWords {
		return ""
	}
	return strings.Join(words, " ")
}

// roundCap is max for a lookup a call set off and none for a prompt's, which the first call is judged on.
func roundCap(call map[string]any, max int) int {
	if call == nil {
		return 0
	}
	return max
}

// looseKey names a loose query by its words, whatever their order; "" for a one-term query.
func looseKey(q string) string {
	words := strings.Fields(strings.ToLower(q))
	if len(words) < looseMinWords {
		return ""
	}
	sort.Strings(words)
	return strings.Join(words, " ")
}

// planRound is what a lookup asks now and what waits; known holds the answers it can reuse. max 0 is no cap.
func planRound(queries, src []string, prev *candFile, max int) (known map[string]string, ask, deferred []int) {
	known = map[string]string{}
	byWords := map[string]string{}
	if prev != nil {
		for i, q := range prev.Queries {
			known[q] = prev.Texts[i]
			if k := looseKey(q); k != "" {
				byWords[k] = prev.Texts[i]
			}
		}
	}
	rank := func(i int) int {
		for r, s := range prepAskOrder {
			if s == src[i] {
				return r
			}
		}
		return len(prepAskOrder)
	}
	var single []int
	for i, q := range queries {
		if _, was := known[q]; was {
			continue
		}
		if k := looseKey(q); k == "" {
			single = append(single, i)
		} else if text, was := byWords[k]; was {
			known[q] = text
		} else {
			ask = append(ask, i)
		}
	}
	sort.SliceStable(single, func(a, b int) bool { return rank(single[a]) < rank(single[b]) })
	if max > 0 && len(single) > max {
		single, deferred = single[:max], append(deferred, single[max:]...)
	}
	ask = append(ask, single...)
	sort.Ints(ask)
	sort.Ints(deferred)
	return known, ask, deferred
}

// answered are the queries that have an answer, in list order, and their texts.
func answered(queries []string, known map[string]string) (qs, texts []string) {
	qs, texts = []string{}, []string{}
	for _, q := range queries {
		if text, ok := known[q]; ok {
			qs, texts = append(qs, q), append(texts, text)
		}
	}
	return qs, texts
}

func sameStrings(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// search runs one query per call and returns each answer, "" for a miss.
func prepSearch(url string, headers map[string]string, queries []string) ([]string, error) {
	var calls []toolCall
	var owner []int
	for i, q := range queries {
		scopes := []string{"all"}
		if len(strings.Fields(q)) >= looseMinWords {
			scopes = []string{"rules", "negative"}
		}
		for _, scope := range scopes {
			calls = append(calls, toolCall{"search", map[string]any{"query": q, "scope": scope, "limit": prepLimit, "detail": "summary"}})
			owner = append(owner, i)
		}
	}
	got, err := callTools(url, headers, calls, prepBudget)
	if err != nil {
		return nil, err
	}
	texts := make([]string, len(queries))
	for i, t := range got {
		if hit := searchHits(t); hit != "" {
			texts[owner[i]] = join(texts[owner[i]], hit)
		}
	}
	for i, t := range texts {
		texts[i] = cutBytes(t, candTextMax)
	}
	return texts, nil
}

func prepare(event map[string]any) {
	cwd, ok := eventCwd(event)
	if named, _ := event["cwd"].(string); named != "" {
		defer fetchTriggers(event, named, triggerBudget)
		cognitionPrepare(event, named)
	}
	session, _ := event["session_id"].(string)
	if !ok || session == "" {
		return
	}
	var p *picture
	if transcript, _ := event["transcript_path"].(string); transcript != "" && !strings.Contains(slashed(transcript), "/subagents/") {
		p = updatePicture(transcript, picturePath(cwd, session))
		feedbackFlush(cwd, session, picturePath(cwd, session), p)
	} else if transcript != "" {
		p = storedPicture(picturePath(cwd, session))
	}
	if own := agentTranscript(event); own != "" {
		updatePictureAs(own, fixPicturePath(event, cwd, session), true)
	}
	path := candPath(cwd, session)
	prev := loadCandidates(path)
	now := float64(nowEpoch())
	if prev != nil && now-prev.At > candMaxAge {
		prev = nil
	}
	ask, _ := event["prompt"].(string)
	if ask == "" && p != nil {
		ask = p.Ask
	}
	if ask == "" && prev != nil {
		ask = prev.Ask
	}
	var call map[string]any
	if truthy(event["tool_name"]) {
		call = event
	}
	queries, src := buildQueriesFrom(p, ask, call)
	if len(queries) == 0 {
		return
	}
	known, freshAt, deferred := planRound(queries, src, prev, roundCap(call, prepAskMax))
	if had, _ := answered(queries, known); prev != nil && len(freshAt) == 0 && sameStrings(prev.Queries, had) {
		return
	}
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return
	}
	fresh := []string{}
	for _, i := range freshAt {
		fresh = append(fresh, queries[i])
	}
	if freshAt == nil {
		freshAt = []int{}
	}
	if deferred == nil {
		deferred = []int{}
	}
	t0 := time.Now()
	got, err := prepSearch(url, headers, fresh)
	ms := time.Since(t0).Milliseconds()
	record := map[string]any{"ts": nowEpoch(), "session_id": session, "action": "prepare",
		"queries": queries, "asked": len(fresh), "ms": ms, "src": src, "fresh": freshAt, "deferred": deferred}
	if err != nil {
		record["status"] = "error"
		if isTimeout(err) {
			record["status"] = "timeout"
		}
		appendEvent(eventsPath(cwd), record)
		return
	}
	counts, found := []int{}, [][]string{}
	for i, q := range fresh {
		known[q] = got[i]
		ids, n := foundIDs(got[i], prepFoundMax)
		counts, found = append(counts, n), append(found, ids)
	}
	record["counts"], record["found"] = counts, found
	c := &candFile{Version: candVersion, At: now, Ask: cutBytes(ask, askMaxBytes), Ms: ms}
	c.Queries, c.Texts = answered(queries, known)
	c.index()
	saveCandidates(path, c)
	record["status"], record["entries"] = "ok", len(c.Entries)
	appendEvent(eventsPath(cwd), record)
}

func runPrepare(raw []byte) int {
	if event, ok := readEvent(raw); ok {
		prepare(event)
	}
	return 0
}

// freshCandidates is the session's candidates when the file is there, whole and recent.
func freshCandidates(event map[string]any, cwd string) *candFile {
	session, _ := event["session_id"].(string)
	if session == "" {
		return nil
	}
	c := loadCandidates(candPath(cwd, session))
	if c == nil || float64(nowEpoch())-c.At > candMaxAge {
		return nil
	}
	return c
}
