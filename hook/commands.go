package main

import (
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"math"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// The five commands beside PreToolUse: session-start, pre-compact, session-end,
// user-prompt-submit and post-tool-use-failure.

const (
	resumeDirective = "[mcm-engine] This project's last handoff, active tasks and pinned rules are in the " +
		"knowledge base, which is reached through the mcm-engine MCP server. " +
		"`session_start` returns them, and `get_resume_context` returns more. " +
		"They are read through those tools, not from a local database or file."
	compactDirective = "[mcm-engine] This session was just compacted — the summary above dropped " +
		"detail. The knowledge base still holds the last handoff, active tasks, pinned " +
		"rules and the pre-compaction checkpoint the engine saved; `get_resume_context` " +
		"and `session_start` return them over MCP; they are not read from a local file. " +
		"Where the summary and the knowledge base differ, the summary is the less " +
		"reliable of the two. Numbers, states and finish times in the summary have not " +
		"been checked against their source since it was written."
	voiceExemplar = "[mcm-engine] House voice: a reply reads the situation, takes a position, is brief and " +
		"says the dry true thing. Directness and judgment read as warmth once the " +
		"decorative warmth is gone. Two before/after pairs show it:\n" +
		"  BEFORE: Great question! At its core, the registry is powerful, flexible, " +
		"and easy to extend, seamlessly matching the right one. Hope this helps!\n" +
		"  AFTER: The registry walks each ingester in registration order and takes " +
		"the first that matches. To add one, implement `matches` and `stream`.\n" +
		"  BEFORE: This isn't just a bug fix, it's a fundamental rethink that " +
		"leverages content hashing for a truly seamless deduplication experience.\n" +
		"  AFTER: Title-only dedup missed the same rule pasted under a new title. " +
		"Now the body is hashed, so a duplicate is caught whatever it is called."

	writeTimeout       = 5 * time.Second
	searchTimeout      = time.Second
	searchLimit        = 3
	failureDedupTTL    = 6 * 3600
	shownKeywordChars  = 64
	injectMaxBytesBase = 2048
)

var (
	historyRE = regexp.MustCompile(`(?i)\b(?:` + strings.Join([]string{
		`again`, `last time`, `earlier`, `previously`, `before`,
		`we (?:decided|agreed|chose|said|discussed|did|had|use|used)`,
		`you (?:said|told|mentioned|suggested|recommended)`,
		`remember`, `recall`, `as (?:before|usual|discussed|decided)`,
		`the usual`, `like (?:before|last time)`, `revert`, `undo`,
		`same (?:error|bug|issue|problem|thing)`, `that (?:error|bug|issue)`,
		`continue`, `resume`, `where we left off`, `still (?:failing|broken)`,
		`the plan`, `our (?:convention|standard|policy)`, `why did we`,
		`how did we`, `keep (?:getting|hitting)`, `known (?:issue|bug)`,
	}, "|") + `)\b`)
	sigPathRE = regexp.MustCompile(`(?:/[^` + pyWS + `:'"]+)+`)
	sigWSRE   = regexp.MustCompile(`[` + pyWS + `]+`)
	sigHex    = scanRE{regexp.MustCompile(`^(0x[0-9a-fA-F]+)(?:[^` + pyW + `]|$)`), notAfterWord}
	sigNum    = scanRE{regexp.MustCompile(`^(\p{Nd}+)(?:[^` + pyW + `]|$)`), notAfterWord}
	metricKey = []string{"loc_added", "loc_removed", "loc_churned", "comment_lines_added", "code_lines_added", "edit_cycles_max"}
)

// readEvent is the event object; ok is false for anything else.
func readEvent(raw []byte) (map[string]any, bool) {
	if len(raw) == 0 {
		return map[string]any{}, true
	}
	v, err := decodeJSON(raw)
	if err != nil {
		return nil, false
	}
	event, ok := v.(map[string]any)
	return event, ok
}

// eventCwd is the event's cwd, the process's when it has none; ok is false
// when cwd is set to something that is not text.
func eventCwd(event map[string]any) (string, bool) {
	if v := event["cwd"]; truthy(v) {
		s, ok := v.(string)
		return s, ok
	}
	cwd, _ := os.Getwd()
	return cwd, true
}

func entryFor(state map[string]any, key string, now epoch) map[string]any {
	entry, ok := state[key].(map[string]any)
	if !ok {
		entry = map[string]any{"last_reset_at": now}
		state[key] = entry
	}
	return entry
}

// dropOlder deletes the entries of m older than ttl; false when one is not a number.
func dropOlder(m map[string]any, now epoch, ttl float64) bool {
	for k, v := range m {
		at, ok := asFloat(v)
		if !ok {
			return false
		}
		if float64(now)-at > ttl {
			delete(m, k)
		}
	}
	return true
}

func subMap(entry map[string]any, key string) map[string]any {
	m, ok := entry[key].(map[string]any)
	if !ok {
		m = map[string]any{}
		entry[key] = m
	}
	return m
}

func stampCompaction(event map[string]any) {
	defer func() { recover() }()
	cwd, ok := eventCwd(event)
	if !ok {
		return
	}
	sp := statePath(cwd)
	state := readState(sp)
	key := agentKey(event)
	now := nowEpoch()
	entry := entryFor(state, key, now)
	entry["last_compaction_at"] = now
	delete(entry, "injected_topics")
	writeState(sp, state, key)
}

func runSessionStart(raw []byte) int {
	source := ""
	var event map[string]any
	if len(raw) > 0 {
		if v, err := decodeJSON(raw); err == nil {
			if event, _ = v.(map[string]any); event != nil {
				source, _ = event["source"].(string)
			}
		}
	}
	directive := resumeDirective
	if source == "compact" {
		stampCompaction(event)
		directive = compactDirective
	}
	context := directive + "\n\n" + voiceExemplar
	if source == "compact" && prepared() {
		if added := compactPicture(event); added != "" {
			context += "\n\n" + added
		}
	}
	if added := workContext(event); added != "" {
		context += "\n\n" + added
	}
	emit(map[string]any{"hookEventName": "SessionStart", "additionalContext": context})
	if named, _ := event["cwd"].(string); !prepared() {
		fetchTriggers(event, named, triggerStart)
	}
	return 0
}

// callOne runs one tool call, swallowing every failure.
func callOne(cwd, name string, args map[string]any, timeout time.Duration) (text string) {
	defer func() {
		if recover() != nil {
			text = ""
		}
	}()
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return ""
	}
	out, err := callTools(url, headers, []toolCall{{name, args}}, timeout)
	if err != nil {
		return ""
	}
	return out[0]
}

func runPreCompact(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	cwd, ok := eventCwd(event)
	if !ok {
		return 0
	}
	trigger := "auto"
	if t := event["trigger"]; truthy(t) {
		trigger = pyStr(t)
	}
	args := map[string]any{"progress": "Auto-checkpoint before " + trigger + " compaction.", "compaction": true}
	if c := event["custom_instructions"]; truthy(c) {
		args["open_questions"] = c
	}
	stampCompaction(event)
	callOne(cwd, "save_snapshot", args, writeTimeout)
	return 0
}

// pyInt is int(v) for a truthy JSON value; false where Python raises.
func pyInt(v any) (int64, bool) {
	switch x := v.(type) {
	case bool:
		return 1, true
	case json.Number:
		if n, ok := asInt(x); ok {
			return n, true
		}
		f, err := x.Float64()
		if err != nil || math.IsInf(f, 0) || math.Abs(f) >= 9.2e18 {
			return 0, false
		}
		return int64(f), true
	case string:
		s := pyStrip(x)
		digits := strings.TrimLeft(s, "+-")
		if len(s)-len(digits) > 1 || digits == "" || strings.HasPrefix(digits, "_") ||
			strings.HasSuffix(digits, "_") || strings.Contains(digits, "__") {
			return 0, false
		}
		n, err := strconv.ParseInt(strings.ReplaceAll(s, "_", ""), 10, 64)
		return n, err == nil
	}
	return 0, false
}

// transcriptTokens sums usage across a transcript; false where the Python hook stops.
func transcriptTokens(path string) (map[string]int64, bool) {
	totals := map[string]int64{"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}
	raw, err := os.ReadFile(path)
	if err != nil {
		return totals, true
	}
	if !utf8.Valid(raw) {
		return nil, false
	}
	fields := [][2]string{{"in", "input_tokens"}, {"out", "output_tokens"},
		{"cache_read", "cache_read_input_tokens"}, {"cache_write", "cache_creation_input_tokens"}}
	text := strings.ReplaceAll(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\r", "\n")
	for _, line := range strings.Split(text, "\n") {
		line = pyStrip(line)
		if line == "" {
			continue
		}
		v, err := decodeJSON([]byte(line))
		if err != nil {
			continue
		}
		rec, ok := v.(map[string]any)
		if !ok {
			continue
		}
		var usage any
		if msg, ok := rec["message"].(map[string]any); ok {
			usage = msg["usage"]
		}
		if usage == nil {
			usage = rec["usage"]
		}
		u, ok := usage.(map[string]any)
		if !ok {
			continue
		}
		for _, f := range fields {
			if val := u[f[1]]; truthy(val) {
				n, ok := pyInt(val)
				if !ok {
					return nil, false
				}
				totals[f[0]] += n
			}
		}
	}
	return totals, true
}

func runSessionEnd(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok || !truthy(event["session_id"]) {
		return 0
	}
	sessionID := event["session_id"]
	switch sessionID.(type) {
	case []any, map[string]any:
		return 0
	}
	cwd, ok := eventCwd(event)
	if !ok {
		return 0
	}
	tokens := map[string]int64{"in": 0, "out": 0, "cache_read": 0, "cache_write": 0}
	if t := event["transcript_path"]; truthy(t) {
		path, isText := t.(string)
		if !isText {
			return 0
		}
		if tokens, ok = transcriptTokens(path); !ok {
			return 0
		}
	}
	entry := map[string]any{}
	if sid, isText := sessionID.(string); isText {
		if e, ok := readState(statePath(cwd))[sid].(map[string]any); ok {
			entry = e
		}
	}
	metrics, _ := entry["metrics"].(map[string]any)
	args := map[string]any{
		"cc_session_id": sessionID, "first_seen_at": "",
		"in_tokens": tokens["in"], "out_tokens": tokens["out"],
		"cache_read_tokens": tokens["cache_read"], "cache_write_tokens": tokens["cache_write"],
		"fixation_events": getInt(entry, "fixation_events"),
	}
	if f := entry["first_seen_at"]; truthy(f) {
		args["first_seen_at"] = f
	}
	for _, k := range metricKey {
		args[k] = int64(0)
		if v, has := metrics[k]; has {
			args[k] = v
		}
	}
	signal := false
	for k, v := range args {
		signal = signal || k != "cc_session_id" && k != "first_seen_at" && truthy(v)
	}
	if signal {
		callOne(cwd, "record_session_metrics", args, writeTimeout)
	}
	return 0
}

const (
	failureShowMax   = 2
	failureMinShared = 2
	failureWordsMax  = 16
	failureEntryMax  = 420
)

// solidHits keeps the entries that share enough words with the failure, one of them in the head line, best first (#390).
func solidHits(result string, words []string) (kept []string, turnedAway int) {
	type scored struct {
		block string
		n     int
	}
	var good []scored
	for _, block := range entryBlocks(result) {
		low, n, titled := strings.ToLower(block), 0, false
		head := low
		if i := strings.Index(low, "\n"); i >= 0 {
			head = low[:i]
		}
		for _, w := range words {
			if hitLower(w, low) {
				n++
				titled = titled || hitLower(w, head)
			}
		}
		if n < failureMinShared || !titled {
			turnedAway++
			continue
		}
		good = append(good, scored{block, n})
	}
	sort.SliceStable(good, func(i, j int) bool { return good[i].n > good[j].n })
	for i, g := range good {
		if i == failureShowMax {
			break
		}
		lines := strings.Split(g.block, "\n")
		if len(lines) > 2 {
			lines = lines[:2]
		}
		kept = append(kept, cutBytes(strings.Join(lines, "\n"), failureEntryMax))
	}
	return kept, turnedAway
}

func kbSearch(query, cwd string) string {
	return searchHits(callOne(cwd, "search", map[string]any{
		"query": query, "scope": "all", "limit": searchLimit, "detail": "summary"}, searchTimeout))
}

func injectMaxBytes() int {
	raw := pyStrip(settingValue("INJECT_MAX_BYTES"))
	if raw == "" {
		return injectMaxBytesBase
	}
	n, ok := pyInt(raw)
	if !ok {
		return injectMaxBytesBase
	}
	if n < 0 {
		return 0
	}
	if n > math.MaxInt32 {
		return math.MaxInt32
	}
	return int(n)
}

// cutBytes is s.encode()[:n].decode("utf-8", "ignore").
func cutBytes(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

func boundedContext(result, query string) string {
	shown := runePrefix(query, shownKeywordChars)
	prefix := "[mcm-engine] This request references prior work; auto-retrieved for '" + shown +
		"' (matched by words, not checked for fit):\n"
	limit := injectMaxBytes()
	whole := prefix + result
	if limit <= 0 || len(whole) <= limit {
		return whole
	}
	pointer := "\n\n(truncated; `search('" + shown + "')` returns the rest)"
	budget := limit - len(prefix) - len(pointer)
	if budget < 0 {
		budget = 0
	}
	var kept []string
	used := 0
	for _, h := range strings.Split(result, "\n\n") {
		add := len(h)
		if len(kept) > 0 {
			add += 2
		}
		if used+add > budget {
			break
		}
		kept = append(kept, h)
		used += add
	}
	if len(kept) == 0 {
		kept = []string{cutBytes(result, budget)}
	}
	return cutBytes(prefix+strings.Join(kept, "\n\n")+pointer, limit)
}

func alreadyInjected(event map[string]any, query, cwd string) bool {
	entry, _ := readState(statePath(cwd))[agentKey(event)].(map[string]any)
	topics, _ := entry["injected_topics"].(map[string]any)
	seen, has := topics[coverageKey(query)]
	if !has || seen == nil {
		return false
	}
	at, ok := asFloat(seen)
	return ok && float64(nowEpoch())-at <= coverageTTL
}

// pruneTopics drops stale covered topics; false when one is not a number.
func pruneTopics(entry map[string]any, now epoch) bool {
	topics, _ := entry["covered_topics"].(map[string]any)
	return dropOlder(topics, now, coverageTTL)
}

func markInjected(event map[string]any, query, cwd string) {
	defer func() { recover() }()
	now := nowEpoch()
	sp := statePath(cwd)
	state := readState(sp)
	key := agentKey(event)
	entry := entryFor(state, key, now)
	injected := subMap(entry, "injected_topics")
	if !dropOlder(injected, now, coverageTTL) {
		return
	}
	injected[coverageKey(query)] = now
	recordTopic(entry, query, now)
	if !pruneTopics(entry, now) {
		return
	}
	writeState(sp, state, key)
}

func sessionIDOf(event map[string]any) any {
	if v, has := event["session_id"]; has {
		return v
	}
	return ""
}

func runUserPromptSubmit(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok || !truthy(event["prompt"]) {
		return 0
	}
	prompt, ok := event["prompt"].(string)
	if !ok {
		return 0
	}
	cwd, ok := eventCwd(event)
	if !ok {
		return 0
	}
	if prepared() {
		cognitionPrompt(event, cwd, prompt)
		return 0
	}
	if !historyRE.MatchString(strings.ReplaceAll(fold(prompt), "\x02", "\x01")) {
		return 0
	}
	log := func(status, query string) {
		appendEvent(eventsPath(cwd), map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(event),
			"action": "prompt_lookup", "status": status, "query": query})
	}
	query, why := promptTerm(prompt)
	if query == "" {
		log(why, "")
		return 0
	}
	if alreadyInjected(event, query, cwd) {
		log("dedup", "")
		return 0
	}
	result := kbSearch(query, cwd)
	if result == "" {
		log("none", query)
		return 0
	}
	log("injected", query)
	context := boundedContext(result, query)
	markInjected(event, query, cwd)
	emit(map[string]any{"hookEventName": "UserPromptSubmit", "additionalContext": context})
	return 0
}

func nonBlank(v any) (string, bool) {
	s, ok := v.(string)
	return s, ok && pyStrip(s) != ""
}

func errorText(event map[string]any) string {
	if s, ok := nonBlank(event["error"]); ok {
		return s
	}
	if s, ok := nonBlank(event["tool_response"]); ok {
		return s
	}
	if resp, ok := event["tool_response"].(map[string]any); ok {
		for _, k := range []string{"error", "stderr", "message", "output"} {
			if s, ok := nonBlank(resp[k]); ok {
				return s
			}
		}
	}
	if err, ok := event["error"].(map[string]any); ok {
		for _, k := range []string{"message", "error"} {
			if s, ok := nonBlank(err[k]); ok {
				return s
			}
		}
	}
	return ""
}

// failureSignature is the error with run-to-run noise removed.
func failureSignature(text, tool string) string {
	s := sigPathRE.ReplaceAllStringFunc(text, func(m string) string {
		return "/" + m[strings.LastIndex(m, "/")+1:]
	})
	s = sigHex.replace(s, func(string) string { return "0xADDR" })
	s = sigNum.replace(s, func(string) string { return "N" })
	s = strings.ToLower(pyStrip(sigWSRE.ReplaceAllString(s, " ")))
	return strings.ToLower(tool) + "|" + runePrefix(s, 400)
}

func seenBefore(event map[string]any, key, cwd string, now epoch) (seen bool) {
	defer func() {
		if recover() != nil {
			seen = false
		}
	}()
	sp := statePath(cwd)
	state := readState(sp)
	pruneStale(state, float64(now))
	agent := agentKey(event)
	entry := entryFor(state, agent, now)
	lookups := subMap(entry, "failure_lookups")
	if !dropOlder(lookups, now, failureDedupTTL) {
		return false
	}
	_, seen = lookups[key]
	lookups[key] = now
	writeState(sp, state, agent)
	return seen
}

func recordCoverage(event map[string]any, query, cwd string, now epoch) {
	defer func() { recover() }()
	sp := statePath(cwd)
	state := readState(sp)
	agent := agentKey(event)
	entry := entryFor(state, agent, now)
	recordTopic(entry, query, now)
	if !pruneTopics(entry, now) {
		return
	}
	writeState(sp, state, agent)
}

func runPostToolUseFailure(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok || truthy(event["is_interrupt"]) {
		return 0
	}
	text := errorText(event)
	if text == "" {
		return 0
	}
	var toolRaw any = ""
	if t := event["tool_name"]; truthy(t) {
		toolRaw = t
	}
	tool, toolIsText := toolRaw.(string)
	cwd, ok := eventCwd(event)
	if !ok {
		return 0
	}
	now := nowEpoch()
	log := func(status, query string) {
		appendEvent(eventsPath(cwd), map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(event),
			"tool": toolRaw, "action": "failure_lookup", "status": status, "query": query})
	}
	query, why := failureTerm(text, tool)
	if query == "" {
		log(why, "")
		return 0
	}
	if !toolIsText {
		return 0
	}
	sum := sha1.Sum([]byte(failureSignature(text, tool)))
	if seenBefore(event, hex.EncodeToString(sum[:])[:16], cwd, now) {
		log("dedup", "")
		return 0
	}
	result := kbSearch(query, cwd)
	recordCoverage(event, query, cwd, now)
	if result == "" {
		log("none", query)
		return 0
	}
	if prepared() {
		kept, away := solidHits(result, failureWords(text, tool, failureWordsMax))
		if len(kept) == 0 {
			appendEvent(eventsPath(cwd), map[string]any{"ts": nowEpoch(), "session_id": sessionIDOf(event),
				"tool": toolRaw, "action": "failure_lookup", "status": "weak", "query": query, "turned_away": away})
			return 0
		}
		result = strings.Join(kept, "\n") + entryPointer
	}
	log("injected", query)
	emit(map[string]any{"hookEventName": "PostToolUseFailure", "additionalContext": failureContext(query, result)})
	return 0
}

const entryPointer = "\n(`get_entry(\"<type>\", <id>)` returns a body.)"

func failureContext(query, result string) string {
	return "[mcm-engine] This failure may match known errors/fixes; auto-retrieved for '" + query +
		"' (matched by words, not checked for fit):\n" + result
}
