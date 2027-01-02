package main

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"strconv"
	"strings"
)

const (
	warnThreshold     = 8
	blockThreshold    = 20
	fixationThreshold = 8
	coverageTTL       = 24 * 3600
	missPrefix        = "No results for '"
	resetTools        = "get_resume_context, read_rule, report_error, search, session_start, sync_rules"
)

var (
	countedTools  = map[string]bool{"edit": true, "write": true, "notebookedit": true, "bash": true, "apply_patch": true}
	blockingTools = map[string]bool{"edit": true, "write": true, "notebookedit": true, "apply_patch": true}
	// Sorted, so the first match is the same on every run.
	complianceTools = []string{"get_resume_context", "read_rule", "report_error", "search", "session_start", "sync_rules"}
	toolAliases     = map[string]string{"shell": "bash", "patch": "apply_patch"}
	commentPrefix   = map[string]string{
		".py": "#", ".sh": "#", ".rb": "#", ".yaml": "#", ".yml": "#", ".toml": "#", ".cfg": "#",
		".ini": "#", ".pl": "#", ".r": "#", ".js": "//", ".jsx": "//", ".ts": "//", ".tsx": "//",
		".go": "//", ".rs": "//", ".java": "//", ".c": "//", ".h": "//", ".cpp": "//", ".hpp": "//",
		".cs": "//", ".kt": "//", ".swift": "//", ".scala": "//",
	}
	consequentialBashRE = regexp.MustCompile(`(?i)` + strings.Join([]string{
		`\brm\s+-\w*[rf]`,
		`\bgit\s+push\b[^\n]*(?:--force|\s-f\b)`,
		`\bgit\s+reset\s+--hard\b`,
		`\bgit\s+clean\s+-\w*f`,
		`\b(?:kubectl|oc)\s+(?:delete|apply|drain|cordon|scale|rollout)`,
		`\beksctl\s+(?:delete|create|upgrade|scale)`,
		`\bhelm\s+(?:install|upgrade|uninstall|rollback|delete)`,
		`\b(?:terraform|tofu)\s+(?:apply|destroy|import)`,
		`\bdocker(?:\s+compose)?\s+(?:down|rm|prune)`,
		`\b(?:systemctl|service)\b[^\n]*\b(?:stop|restart|disable)`,
		`\bdrop\s+(?:table|database)\b`,
		`\b(?:mkfs|fdisk|truncate)\b`,
		`\bdd\s+if=`,
	}, "|"))
	cmdHeadRE = regexp.MustCompile(`^\s*([A-Za-z][\w.\-]*)`)
)

func canonicalTool(name string) string {
	if a, ok := toolAliases[strings.ToLower(name)]; ok {
		return a
	}
	return name
}

func normalizeEvent(event map[string]any) {
	if name, ok := event["tool_name"].(string); ok {
		event["tool_name"] = canonicalTool(name)
	}
	if ti, ok := event["tool_input"].(map[string]any); ok {
		if v, has := ti["filePath"]; has {
			if _, ours := ti["file_path"]; !ours {
				ti["file_path"] = v
			}
		}
	}
}

// mcpSuffix is group 2 of ^mcp__(.+?)__(.+)$.
func mcpSuffix(tool string) (string, bool) {
	if !strings.HasPrefix(tool, "mcp__") || strings.Contains(tool, "\n") {
		return "", false
	}
	rest := tool[len("mcp__"):]
	for i := 1; i+2 < len(rest); i++ {
		if rest[i] == '_' && rest[i+1] == '_' {
			return rest[i+2:], true
		}
	}
	return "", false
}

func isComplianceTool(tool string) bool {
	if suffix, ok := mcpSuffix(tool); ok {
		for _, n := range complianceTools {
			if suffix == n {
				return true
			}
		}
	}
	for _, n := range complianceTools {
		if tool == n || strings.HasSuffix(tool, "_"+n) {
			return true
		}
	}
	return false
}

func normalizeBuiltin(tool string) string {
	lowered := strings.ToLower(canonicalTool(tool))
	if countedTools[lowered] {
		return lowered
	}
	return ""
}

func agentKey(event map[string]any) string {
	sid := "default"
	if v, ok := event["session_id"]; ok {
		sid = pyStr(v)
	}
	if a, ok := event["agent_id"]; ok && truthy(a) {
		return sid + ":" + pyStr(a)
	}
	return sid
}

// pyStr is str(v) for the JSON values a session or agent id can be.
func pyStr(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case nil:
		return "None"
	case bool:
		if x {
			return "True"
		}
		return "False"
	case json.Number:
		return x.String()
	}
	return fmt.Sprint(v)
}

func getInt(m map[string]any, key string) int64 {
	n, _ := asInt(m[key])
	return n
}

func toolInput(event map[string]any) map[string]any {
	if ti, ok := event["tool_input"].(map[string]any); ok {
		return ti
	}
	return map[string]any{}
}

func mutatorPathValue(tool string, event map[string]any) any {
	if !blockingTools[normalizeBuiltin(tool)] {
		return nil
	}
	return firstTruthy(toolInput(event), "file_path", "path", "notebook_path")
}

var pathSep = os.PathSeparator

// slashed is the path with the platform's backslash separators turned into slashes.
func slashed(p string) string {
	if pathSep == '\\' {
		return strings.ReplaceAll(p, `\`, "/")
	}
	return p
}

func fileTopic(path string) string {
	if path == "" {
		return ""
	}
	base := pyBasename(slashed(path))
	if i := strings.LastIndex(base, "."); i >= 0 {
		base = base[:i]
	}
	return pyStrip(strings.ToLower(base))
}

func consequentialOp(tool string, event map[string]any) (bool, string) {
	norm := normalizeBuiltin(tool)
	if blockingTools[norm] {
		return true, fileTopic(truthyStr(firstTruthy(toolInput(event), "file_path", "path", "notebook_path")))
	}
	if norm == "bash" {
		cmd := truthyStr(toolInput(event)["command"])
		if consequentialBashRE.MatchString(cmd) {
			if m := cmdHeadRE.FindStringSubmatch(cmd); m != nil {
				return true, strings.ToLower(m[1])
			}
			return true, ""
		}
	}
	return false, ""
}

func coverageKey(topic string) string { return pyStrip(strings.ToLower(topic)) }

func recordTopic(entry map[string]any, topic string, now epoch) {
	key := coverageKey(topic)
	if key == "" {
		return
	}
	topics, ok := entry["covered_topics"].(map[string]any)
	if !ok {
		topics = map[string]any{}
		entry["covered_topics"] = topics
	}
	topics[key] = now
}

func isCovered(entry map[string]any, topic string, now epoch) (bool, bool) {
	topics, _ := entry["covered_topics"].(map[string]any)
	seenRaw, has := topics[coverageKey(topic)]
	if !has || seenRaw == nil {
		return false, true
	}
	seen, ok := asFloat(seenRaw)
	if !ok {
		return false, false
	}
	if float64(now)-seen > coverageTTL {
		return false, true
	}
	if b, has := entry["last_compaction_at"]; has {
		boundary, ok := asFloat(b)
		if !ok {
			return false, false
		}
		if boundary != 0 && seen <= boundary {
			return false, true
		}
	}
	return true, true
}

// searchHits is the search text, or "" when the server answered a miss.
func searchHits(result string) string {
	if result == "" || strings.HasPrefix(pyLstrip(result), missPrefix) {
		return ""
	}
	return result
}

func observeSearchCoverage(tool string, event map[string]any, s map[string]any, now epoch) {
	suffix, ok := mcpSuffix(tool)
	if !ok {
		suffix = tool
	}
	if suffix != "search" && suffix != "report_error" {
		return
	}
	if topic, ok := firstTruthy(toolInput(event), "query", "error_text").(string); ok {
		recordTopic(s, topic, now)
	}
}

func coverageGate(tool string, event map[string]any, s map[string]any, cwd string, now epoch) string {
	if v, ok := setting("COVERAGE_GATE"); ok && v == "0" {
		return ""
	}
	consequential, topic := consequentialOp(tool, event)
	if !consequential || topic == "" {
		return ""
	}
	covered, ok := isCovered(s, topic, now)
	if covered || !ok {
		return ""
	}
	if prepared() {
		recordTopic(s, topic, now)
		return ""
	}
	result := searchHits(gateSearch(topic, cwd))
	recordTopic(s, topic, now)
	if result == "" {
		return ""
	}
	return gateText(topic, result)
}

func gateText(topic, result string) string {
	return fmt.Sprintf("[mcm-engine] consequential op on '%s' with no look-first read "+
		"this session; auto-retrieved (verify before relying on it):\n%s", topic, result)
}

func decide(tool string, s map[string]any) string {
	if isComplianceTool(tool) {
		s["builtin_calls"] = int64(0)
		s["mutator_calls"] = int64(0)
		s["fixation_locus"] = nil
		s["fixation_run"] = int64(0)
		s["warn_emitted"] = false
		s["gap_emitted"] = false
		s["last_reset_at"] = nowEpoch()
		return ""
	}
	norm := normalizeBuiltin(tool)
	if norm == "" {
		return ""
	}
	total := getInt(s, "builtin_calls") + 1
	s["builtin_calls"] = total
	isMutator := blockingTools[norm]
	if isMutator {
		s["mutator_calls"] = getInt(s, "mutator_calls") + 1
	}
	mutators := getInt(s, "mutator_calls")

	if isMutator && mutators >= blockThreshold {
		if !truthy(s["gap_emitted"]) {
			s["gap_emitted"] = true
			return "[mcm-engine] CONSULTATION GAP recorded — " +
				strconv.FormatInt(mutators, 10) + " file edits this session with no look-first MCP read. " +
				"The hook does NOT deny it — it asks the human to approve, which " +
				"is the escape hatch a restricted-tool subagent would otherwise " +
				"not have. The gap is logged to " +
				".claude/mcp-enforcement-events.jsonl and counts against this " +
				"session's informed-vs-blind ratio. The knowledge base is " +
				"authoritative for project specifics, not your pretrained weights " +
				"— strongly recommended next: call a KB search before continuing. " +
				"Reset tools: " + resetTools + "."
		}
		return "[mcm-engine] consultation gap: " + strconv.FormatInt(mutators, 10) +
			" edits, no look-first MCP read. Approve to proceed; a `search` clears it."
	}

	if total >= warnThreshold && countNagOn() {
		if !truthy(s["warn_emitted"]) {
			s["warn_emitted"] = true
			return "[mcm-engine] STOP. Project contract requires a knowledge-base " +
				"search before further work.\n" +
				"You have made " + strconv.FormatInt(total, 10) + " built-in tool calls " +
				"(" + strconv.FormatInt(mutators, 10) + " edits) this session with no look-first MCP read. " +
				"This is not a runway counter — it is a directive. The next " +
				"action should be the MCP knowledge `search` tool with a query matching " +
				"the topic at hand, NOT another Edit/Write/Bash. If the search " +
				"returns nothing relevant, say so explicitly in your reply and " +
				"then continue. Confidently asserting project-specific facts " +
				"from pretrained memory is the failure mode this hook exists to " +
				"catch.\n" +
				"\n" +
				"At " + strconv.Itoa(blockThreshold) + " edits this asks Eric to approve instead. " +
				"Reset tools: " + resetTools + "."
		}
		since := total - warnThreshold
		if since > 0 && since%warnThreshold == 0 {
			return "[mcm-engine] reminder: still no look-first MCP read " +
				"(" + strconv.FormatInt(total, 10) + " built-in calls). A `search` clears this."
		}
	}
	return ""
}

func fixationLimit() int64 {
	raw := pyStrip(settingValue("FIXATION_THRESHOLD"))
	if raw == "" {
		return fixationThreshold
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || v < 0 {
		return fixationThreshold
	}
	return v
}

func fixationCheck(tool string, event map[string]any, s map[string]any) string {
	threshold := fixationLimit()
	if threshold <= 0 {
		return ""
	}
	raw := mutatorPathValue(tool, event)
	if raw == nil {
		return ""
	}
	path := pyStr(raw)
	run := int64(1)
	if locus, ok := s["fixation_locus"].(string); ok && locus == path {
		run = getInt(s, "fixation_run") + 1
	} else {
		s["fixation_locus"] = path
	}
	s["fixation_run"] = run
	if run >= threshold && run%threshold == 0 {
		s["fixation_events"] = getInt(s, "fixation_events") + 1
		return "[mcm-engine] FIXATION CHECK — " + strconv.FormatInt(run, 10) +
			" consecutive edits to " + path + " " +
			"this session with no look-first MCP read in between. Step back: is " +
			"this the load-bearing problem, or can you route around it (stub it, " +
			"skip the test, defer, or ask)? If a hygiene trigger is pushing you " +
			"to keep hammering this one spot, that trigger may be wrong here."
	}
	return ""
}

func lineCount(text string) int64 {
	if text == "" {
		return 0
	}
	return int64(strings.Count(text, "\n")) + 1
}

func commentCodeSplit(text, ext string) (int64, int64) {
	prefix := commentPrefix[strings.ToLower(ext)]
	var comment, code int64
	for _, line := range pySplitLines(text) {
		st := pyStrip(line)
		if st == "" {
			continue
		}
		if prefix != "" && strings.HasPrefix(st, prefix) {
			comment++
		} else {
			code++
		}
	}
	return comment, code
}

// plus is v + n as Python adds them: an integer stays one, a decimal stays one.
// False when v is not a number, which is where the Python hook stops.
func plus(v any, n int64) (any, bool) {
	if flag, ok := v.(bool); ok {
		v = int64(0)
		if flag {
			v = int64(1)
		}
	}
	if i, ok := asInt(v); ok {
		return i + n, true
	}
	if num, ok := v.(json.Number); ok {
		if f, err := num.Float64(); err == nil {
			return pyFloat(f + float64(n)), true
		}
	}
	return nil, false
}

func bump(m map[string]any, key string, n int64) bool {
	cur, has := m[key]
	if !has {
		cur = int64(0)
	}
	sum, ok := plus(cur, n)
	if ok {
		m[key] = sum
	}
	return ok
}

func accumulateMetrics(tool string, event map[string]any, s map[string]any) {
	norm := normalizeBuiltin(tool)
	if !blockingTools[norm] {
		return
	}
	ti := toolInput(event)
	pathRaw := firstTruthy(ti, "file_path", "path", "notebook_path")
	var added string
	var removed int64
	switch norm {
	case "write":
		added = truthyStr(ti["content"])
	case "edit":
		added = truthyStr(ti["new_string"])
		removed = lineCount(truthyStr(ti["old_string"]))
	default:
		added = truthyStr(firstTruthy(ti, "new_source", "content"))
	}
	addedLines := lineCount(added)
	ext := ""
	if pathRaw != nil {
		ext = pySuffix(pyStr(pathRaw))
	}
	comment, code := commentCodeSplit(added, ext)

	m, ok := s["metrics"].(map[string]any)
	if !ok {
		m = map[string]any{}
		s["metrics"] = m
	}
	if !bump(m, "loc_added", addedLines) || !bump(m, "loc_removed", removed) ||
		!bump(m, "comment_lines_added", comment) || !bump(m, "code_lines_added", code) {
		return
	}
	if pathRaw == nil {
		return
	}
	path := pyStr(pathRaw)
	ef, ok := s["edited_files"].(map[string]any)
	if !ok {
		ef = map[string]any{}
		s["edited_files"] = ef
	}
	prior, has := ef[path]
	if !has {
		prior = int64(0)
	}
	cycles, ok := plus(prior, 1)
	if !ok {
		return
	}
	ef[path] = cycles
	if best, has := m["edit_cycles_max"]; has {
		zero, ok := plus(best, 0)
		if !ok {
			return
		}
		was, _ := asFloat(zero)
		if now, _ := asFloat(cycles); now > was {
			m["edit_cycles_max"] = cycles
		}
	} else if now, _ := asFloat(cycles); now > 0 {
		m["edit_cycles_max"] = cycles
	} else {
		m["edit_cycles_max"] = int64(0)
	}
	if before, _ := asFloat(cycles); before > 1 {
		bump(m, "loc_churned", addedLines+removed)
	}
}

func join(out, more string) string {
	if more == "" {
		return out
	}
	if out == "" {
		return more
	}
	return out + "\n" + more
}

func runPreToolUse(raw []byte) int {
	if len(raw) == 0 {
		raw = []byte("{}")
	}
	v, err := decodeJSON(raw)
	if err != nil {
		return 0
	}
	event, ok := v.(map[string]any)
	if !ok {
		return 0
	}
	normalizeEvent(event)
	tool := ""
	if t, has := event["tool_name"]; has {
		if tool, ok = t.(string); !ok {
			return 0
		}
	}
	sessionID, hasSession := event["session_id"]
	if !hasSession {
		sessionID = "default"
	}
	cwd, _ := os.Getwd()
	if c, has := event["cwd"]; has {
		if cs, _ := c.(string); cs != "" {
			cwd = cs
		}
	}
	key := agentKey(event)
	sp := statePath(cwd)
	state := readState(sp)
	now := nowEpoch()
	pruneStale(state, float64(now))
	s, ok := state[key].(map[string]any)
	if !ok {
		s = map[string]any{"builtin_calls": int64(0), "last_reset_at": now, "first_seen_at": nowISO()}
		state[key] = s
	}
	if _, has := s["first_seen_at"]; !has {
		s["first_seen_at"] = nowISO()
	}
	if _, has := s["last_reset_at"]; !has {
		s["last_reset_at"] = now
	}

	rows := rulesOutcome(tool, event, s, sessionMarks(state, event), cwd, now)
	if denied := rows.deny; denied != nil {
		appendEvent(eventsPath(cwd), map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "deny", "pattern": denied.ID,
		})
		if rows.said {
			writeState(sp, state, key)
		}
		reason := denied.message()
		fmt.Fprintln(os.Stderr, reason)
		emit(map[string]any{"hookEventName": "PreToolUse", "permissionDecision": "deny",
			"permissionDecisionReason": reason})
		return 0
	}

	message := decide(tool, s)
	observeSearchCoverage(tool, event, s, now)
	gateMsg := coverageGate(tool, event, s, cwd, now)
	consequential, _ := consequentialOp(tool, event)

	norm := normalizeBuiltin(tool)
	atGap := blockingTools[norm] && getInt(s, "mutator_calls") >= blockThreshold
	intervalOnly := message != "" && !atGap && !consequential
	if intervalOnly {
		s["interval_only_warns"] = getInt(s, "interval_only_warns") + 1
	}
	fixation := fixationCheck(tool, event, s)
	accumulateMetrics(tool, event, s)
	noteWork(event, s, cwd, now)
	ambient := ambientRecall(tool, event, s, cwd)
	lesson := lessonsFor(tool, event, s, cwd)
	draft, draftRec := fixNote(event, s, cwd)

	writeState(sp, state, key)

	ep := eventsPath(cwd)
	if action := map[bool]string{true: "consultation_gap", false: "warn"}[atGap]; atGap || message != "" {
		appendEvent(ep, map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": action,
			"builtin_calls": getInt(s, "builtin_calls"), "mutator_calls": getInt(s, "mutator_calls"),
		})
	}
	if intervalOnly {
		appendEvent(ep, map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "interval_only_warn",
			"count": getInt(s, "interval_only_warns"),
		})
	}
	if gateMsg != "" {
		appendEvent(ep, map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "coverage_gate",
		})
	}
	if lesson != nil {
		rec := map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "lessons",
			"status": lesson.status, "query": lesson.query, "ids": lesson.ids, "ms": lesson.ms,
		}
		if lesson.feedback != nil {
			rec["feedback"] = lesson.feedback
		}
		appendEvent(ep, rec)
	}
	if fixation != "" {
		appendEvent(ep, map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "fixation",
			"locus": s["fixation_locus"], "run": getInt(s, "fixation_run"),
		})
	}

	out := join(join(join(message, fixation), ambient), gateMsg)
	if lesson != nil {
		out = join(out, lesson.text)
	}
	if draft != "" {
		row := map[string]any{"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "fix_draft"}
		for k, v := range draftRec {
			row[k] = v
		}
		appendEvent(ep, row)
		out = join(out, draft)
	}
	for _, r := range rows.applied {
		appendEvent(ep, map[string]any{
			"ts": nowEpoch(), "session_id": sessionID, "tool": tool, "action": "rule", "rule": r.ID, "rule_action": r.Action,
		})
	}
	for _, r := range rows.inject {
		out = join(out, r.injectMessage())
	}
	if rows.ask != nil {
		out = join(rows.ask.askMessage(), out)
	}
	if out != "" {
		fmt.Fprintln(os.Stderr, out)
		hso := map[string]any{"hookEventName": "PreToolUse"}
		if rows.ask != nil || atGap && message != "" {
			hso["permissionDecision"] = "ask"
			hso["permissionDecisionReason"] = out
		} else {
			hso["additionalContext"] = out
		}
		emit(hso)
	}
	return 0
}

func emit(hso map[string]any) {
	raw, err := json.Marshal(map[string]any{"hookSpecificOutput": hso})
	if err != nil {
		return
	}
	os.Stdout.Write(append(raw, '\n'))
}

func countNagOn() bool {
	return settingValue("COUNT_NAG") == "1"
}
