package main

import (
	"regexp"
	"strings"
)

// The one search term a hook sends (#204, #205): a word from the error or the
// request, never echoed output, a tool name or an opaque id.

const pyW = `\p{L}\p{N}_`

var (
	toolNames = set(strings.Fields(`
add_knowledge add_negative add_rule cognition_candidates consolidation_report export_rules
find_conflicting_entries find_conflicting_rules find_duplicate_entries
find_duplicate_rules get_entry get_related get_resume_context import_rules
kb_recall link_knowledge list_quarantine list_rules list_triggers mark_quarantine_filed
pin_item promote_to_rule read_rule recall_entry recall_events record_decision
record_session_metrics reinforce_knowledge reinforce_rule report_error
report_outcome response_sizes_report restore_entry restore_rule sanitize_corpus sanitize_knowledge
ruminate_answers ruminate_links ruminate_marks ruminate_questions ruminate_recall
ruminate_report ruminate_survey ruminate_undo
save_snapshot scroll_entries search session_handoff session_metrics_report
session_start session_summary set_rule_metadata sift_candidates
supersede_knowledge supersede_rule sync_rules trace_chain unlink_knowledge
unpin_item unsupersede_knowledge unsupersede_rule
bash read edit write multiedit notebookedit glob grep agent task toolsearch
webfetch websearch croncreate crondelete cronlist pushnotification sendmessage
schedulewakeup askuserquestion skill enterplanmode exitplanmode taskstop
monitor todowrite taskcreate taskupdate tasklist taskget`)...)
	stopWords = set(strings.Fields(`
error errors failed failure exception traceback the and for with that this from
not was were are you your our its they them then than when what why how did
does doing done can could should would will shall may might must cannot none
null true false line file call last most recent during object value about into
onto over under again still same like time before after earlier previously
remember recall continue resume revert undo please let lets want need make made
get got set use used using work working thing things stuff some any all one two
now here there which where while been being have has had
found matches match such directory command eval`)...)

	wordRE    = regexp.MustCompile(`[A-Za-z][A-Za-z0-9_]*`)
	camelRE   = regexp.MustCompile(`[a-z][A-Z]`)
	quotedRE  = regexp.MustCompile("['\"`]([A-Za-z][" + pyW + ".\\-]{2,})['\"`]")
	tagRE     = regexp.MustCompile(`</?[A-Za-z][^<>\n]{0,200}>`)
	hexIDRE   = regexp.MustCompile(`^[0-9a-f]{8,}$`)
	mixedIDRE = regexp.MustCompile(`^[0-9A-Za-z]{16,}$`)

	urlScan     = scanRE{regexp.MustCompile(`(?i)^([a-z][a-z0-9+.\-]*://[^` + pyWS + `]+)`), notAfterWord}
	absPathScan = scanRE{regexp.MustCompile("^(~?/[^" + pyWS + ":'\"`>,]+)"), func(p rune) bool { return !isPyWord(p) && p != '.' }}
	relPathScan = scanRE{regexp.MustCompile(`^([` + pyW + `.\-]+(?:/[` + pyW + `.\-*]+)+)`), notAfterWordOrSlash}
	fileScan    = scanRE{regexp.MustCompile(`^((?:[` + pyW + `\-]+/)*([A-Za-z_][` + pyW + `\-]*)\.` +
		`(?:py|sh|md|ts|tsx|js|jsx|ya?ml|toml|json|rs|go|sql|tf|c|h|cpp|java|rb))(?:[^` + pyW + `]|$)`), notAfterWordOrSlash}
	issueScan = scanRE{regexp.MustCompile(`^(#(\p{Nd}{2,}))(?:[^` + pyW + `]|$)`), func(p rune) bool { return !isPyWord(p) && p != '&' }}

	exitRE       = regexp.MustCompile(`^Exit code \p{Nd}+[ \t]*\n?`)
	toolPrefixRE = regexp.MustCompile(`^Error executing tool [` + pyW + `\-]+:[` + pyWS + `]*`)
	schemaTailRE = regexp.MustCompile(`(?s)\n[` + pyWS + `]*This tool's input schema was not in your prompt.*\z`)
	excLineRE    = regexp.MustCompile(`^[` + pyWS + `]*(?:E[` + pyWS + `]+)?[A-Za-z_][` + pyW +
		`.]*(?:Error|Exception|Warning|Failure|Interrupt|Exit)(?::|[` + pyWS + `]*$)`)

	// These run on folded text, where ASCII classes mean what Python's Unicode ones do.
	validationRE  = regexp.MustCompile(`\bvalidation errors? for \w+|\[type=\w+, input_value=`)
	gateRE        = regexp.MustCompile(`\b(?:ESCALATED BLOCK:|MANDATORY STOP:|BLOCKED: \d+ tool calls)`)
	errorWordRE   = regexp.MustCompile(`(?i)(?:\b(?:error|fatal|panic)\b[\s\x02]*[:!\]]|\bERR!)`)
	errorPhraseRE = regexp.MustCompile(`(?i)^[\w()./\-]+(?::\d+)*(?:\[\d+\])?:[\s\x02].*\b(?:command not found|` +
		`no such file or directory|permission denied|no matches found|not a git repository|connection refused|` +
		`timed out|is not recognized|not found|cannot \w+|could not \w+|unable to \w+|failed to \w+)\b`)
	otherErrorRE = regexp.MustCompile(`^(?:FAILED\b|make: \*\*\*)`)
	hitRE        = regexp.MustCompile(`^[\w./\-]+:\d+:`)
	hitErrorRE   = regexp.MustCompile(`(?i)^[\w./\-]+:\d+:(?:\d+:)?[\s\x02]*(?:fatal )?error\b`)

	harnessPrefixes = []string{"The user doesn't want to proceed", "The server-side auto mode classifier",
		"Permission to use", "Permission for this", "<tool_use_error>"}
	machinePrefixes = []string{"<task-notification", "<agent-message", "Another Claude session sent a message",
		"<system-reminder", "[Cross-session", "<bash-", "<local-command"}
)

func notAfterWord(p rune) bool        { return !isPyWord(p) }
func notAfterWordOrSlash(p rune) bool { return !isPyWord(p) && p != '/' }

// scanRE walks text the way Python's re does for a pattern that starts with a
// lookbehind or \b: the anchored pattern is tried at each position the left
// test allows. Group 1 is the match; anything after it is a right-hand test.
type scanRE struct {
	re   *regexp.Regexp
	left func(prev rune) bool
}

// each calls fn with every match's submatch indexes, left to right.
func (p scanRE) each(text string, fn func(m []int)) {
	prev := rune(-1)
	skipTo := 0
	for i, r := range text {
		if i >= skipTo && (prev < 0 || p.left(prev)) {
			if m := p.re.FindStringSubmatchIndex(text[i:]); m != nil && m[3] > 0 {
				for k := range m {
					if m[k] >= 0 {
						m[k] += i
					}
				}
				fn(m)
				skipTo = m[3]
			}
		}
		prev = r
	}
}

func (p scanRE) replace(text string, repl func(match string) string) string {
	var b strings.Builder
	last := 0
	p.each(text, func(m []int) {
		b.WriteString(text[last:m[2]])
		b.WriteString(repl(text[m[2]:m[3]]))
		last = m[3]
	})
	if last == 0 {
		return text
	}
	b.WriteString(text[last:])
	return b.String()
}

func (p scanRE) blank(text string) string {
	return p.replace(text, func(string) string { return " " })
}

func (p scanRE) groups(text string, group int) []string {
	var out []string
	p.each(text, func(m []int) { out = append(out, text[m[2*group]:m[2*group+1]]) })
	return out
}

// fold maps text so that Go's ASCII \w, \b and \s agree with Python's Unicode
// ones: a non-ASCII word character becomes 'q', odd whitespace \x02, the rest \x01.
func fold(s string) string {
	return strings.Map(func(r rune) rune {
		switch {
		case r == '\v' || r >= 0x1c && r <= 0x1f:
			return 2
		case r < 0x80:
			return r
		case isPySpace(r):
			return 2
		case isPyWord(r):
			return 'q'
		}
		return 1
	}, s)
}

func hasDigit(s string) bool { return strings.ContainsAny(s, "0123456789") }

func hasAlpha(s string) bool {
	for _, r := range s {
		if r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' {
			return true
		}
	}
	return false
}

// opaque reports a generated id: a tool-use id, a session id, a hash.
func opaque(token string) bool {
	for _, part := range strings.Split(token, "_") {
		if hexIDRE.MatchString(strings.ToLower(part)) && hasDigit(part) {
			return true
		}
		if mixedIDRE.MatchString(part) && hasDigit(part) && hasAlpha(part) {
			return true
		}
	}
	return false
}

func usable(word string) bool { return !toolNames[strings.ToLower(word)] && !opaque(word) }

func stripLocations(text string) string { return absPathScan.blank(urlScan.blank(text)) }

func longest(words []string) string {
	best, n := "", -1
	for _, w := range words {
		if l := runeLen(w); l > n {
			best, n = w, l
		}
	}
	return strings.ToLower(best)
}

func filter(words []string, keep func(string) bool) []string {
	var out []string
	for _, w := range words {
		if keep(w) {
			out = append(out, w)
		}
	}
	return out
}

func isIdentifier(w string) bool { return strings.Contains(w, "_") || hasDigit(w) }

func plainTerm(words []string) string {
	return longest(filter(words, func(w string) bool {
		return runeLen(w) >= 4 && !stopWords[strings.ToLower(w)]
	}))
}

func errorLines(text string) []string {
	var out []string
	for _, line := range pySplitLines(text) {
		f := fold(line)
		if hitRE.MatchString(f) && !hitErrorRE.MatchString(f) {
			continue
		}
		if excLineRE.MatchString(line) || errorWordRE.MatchString(f) || errorPhraseRE.MatchString(f) || otherErrorRE.MatchString(f) {
			out = append(out, line)
		}
	}
	return out
}

func pickTerm(text string) string {
	text = stripLocations(text)
	var quoted []string
	for _, m := range quotedRE.FindAllStringSubmatch(text, -1) {
		if usable(m[1]) {
			quoted = append(quoted, m[1])
		}
	}
	if len(quoted) > 0 {
		return longest(quoted)
	}
	words := filter(wordRE.FindAllString(text, -1), usable)
	if t := longest(filter(words, camelRE.MatchString)); t != "" {
		return t
	}
	if t := longest(filter(words, isIdentifier)); t != "" {
		return t
	}
	return plainTerm(words)
}

func hasAnyPrefix(s string, prefixes []string) bool {
	for _, p := range prefixes {
		if strings.HasPrefix(s, p) {
			return true
		}
	}
	return false
}

// failureTerm is (term, "") to search, or ("", why) to skip.
func failureTerm(errorText, toolName string) (string, string) {
	text, why := errorLineOf(errorText, toolName)
	if why != "" {
		return "", why
	}
	if term := pickTerm(text); term != "" {
		return term, ""
	}
	return "", "no_term"
}

// failureWords are the distinct words of the failure's own line that can tell one error from another.
func failureWords(errorText, toolName string, max int) []string {
	text, _ := errorLineOf(errorText, toolName)
	var out []string
	seen := map[string]bool{}
	for _, w := range wordRE.FindAllString(text, -1) {
		low := strings.ToLower(w)
		if runeLen(low) < 4 || seen[low] || !usable(w) || stopWords[low] || genericTerm(low) {
			continue
		}
		if seen[low] = true; len(out) < max {
			out = append(out, low)
		}
	}
	return out
}

// errorLineOf is (the line of the error to read, "") or ("", why) to skip.
func errorLineOf(errorText, toolName string) (string, string) {
	if hasAnyPrefix(pyLstrip(errorText), harnessPrefixes) {
		return "", "harness"
	}
	folded := fold(errorText)
	if gateRE.MatchString(folded) {
		return "", "gate"
	}
	if validationRE.MatchString(folded) {
		return "", "validation"
	}
	shell := toolName == "Bash" || exitRE.MatchString(errorText)
	text := exitRE.ReplaceAllString(errorText, "")
	text = toolPrefixRE.ReplaceAllString(text, "")
	text = schemaTailRE.ReplaceAllString(text, "")
	if shell {
		lines := errorLines(text)
		if len(lines) == 0 {
			return "", "no_error"
		}
		exc := filter(lines, excLineRE.MatchString)
		if strings.Contains(text, "Traceback (most recent call last)") && len(exc) > 0 {
			text = exc[len(exc)-1]
		} else {
			text = lines[0]
		}
	}
	return relPathScan.blank(stripLocations(text)), ""
}

// promptTerm is (term, "") to search, or ("", why) to skip.
func promptTerm(prompt string) (string, string) {
	if hasAnyPrefix(pyLstrip(prompt), machinePrefixes) {
		return "", "machine"
	}
	text := tagRE.ReplaceAllString(urlScan.blank(prompt), " ")
	noPaths := absPathScan.blank(text)
	files := filter(fileScan.groups(noPaths, 2), func(s string) bool {
		return runeLen(s) >= 3 && usable(s) && !stopWords[strings.ToLower(s)]
	})
	if len(files) > 0 {
		return longest(files), ""
	}
	if issues := issueScan.groups(noPaths, 2); len(issues) > 0 {
		return issues[0], ""
	}
	words := filter(wordRE.FindAllString(noPaths, -1), usable)
	term := longest(filter(words, func(w string) bool { return isIdentifier(w) || camelRE.MatchString(w) }))
	if term == "" {
		term = plainTerm(words)
	}
	if term == "" {
		return "", "no_term"
	}
	return term, ""
}
