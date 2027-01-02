package main

import (
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

// PreToolUse lesson injection (#210): a query from the pending action, the
// server's rule and negative hits re-scored against the action's own terms.

const (
	lessonBudgetDefault = 0.6
	lessonMaxInject     = 3
	lessonSearchLimit   = 4
	lessonDedupWindow   = 50
	lessonMinScore      = 2.0
	lessonMinTermScore  = 1.5
	lessonMaxQueryTerms = 6
	lessonFixMaxChars   = 220
)

var (
	lessonTools     = set("bash", "edit", "write", "multiedit")
	genericPrograms = set(
		"ls", "cd", "cat", "echo", "printf", "grep", "rg", "egrep", "head", "tail",
		"sed", "awk", "find", "mkdir", "rm", "cp", "mv", "touch", "chmod", "wc",
		"sort", "uniq", "xargs", "env", "export", "source", "test", "true", "false",
		"which", "pwd", "date", "kill", "tee", "cut", "tr", "diff", "less",
		"sh", "bash", "zsh", "python", "python3", "jq", "set", "unset", "read",
		"basename", "dirname", "realpath", "stat", "file", "du", "df", "ps", "open")
	twoLevel           = set("gh", "docker", "kubectl", "aws", "gcloud", "brew")
	genericSubcommands = set("status", "diff", "log", "show", "fetch", "branch", "rev-parse", "view",
		"list", "help", "version", "run", "info", "ls", "get")
	genericExtra = set("git", "uv", "gh", "src", "tests", "test", "tmp", "lib", "bin", "main",
		"init", "index", "utils", "util", "config", "readme", "make", "users",
		"home", "projects", "github", "pr", "issue")
	shellPrefix = set("while", "until", "if", "then", "else", "elif", "do", "!", "time", "sudo",
		"exec", "nohup", "command", "builtin", "{", "}", "for", "in", "case")
	shellEnd = set("done", "fi", "esac", "}")

	segmentSplitRE = regexp.MustCompile("\\|\\||&&|[;|&\\n()`]|\\$\\(")
	lessonWordRE   = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_.-]{1,40}$`)
	lessonSubRE    = regexp.MustCompile(`^[a-z][a-z0-9_-]{1,30}$`)
	pathishRE      = regexp.MustCompile(`/|\.[A-Za-z0-9]{1,5}$`)
	headerRE       = regexp.MustCompile(`^\[(RULE|NEGATIVE) #([0-9]+)\][` + pyWS + `]*(.*)$`)
	srcModuleRE    = regexp.MustCompile(`(?:^|/)src/(.+)\.py$`)
	trailParenRE   = regexp.MustCompile(`[` + pyWS + `]*\([^)]*\)[` + pyWS + `]*$`)
	getEntryTailRE = regexp.MustCompile(`…?[` + pyWS + `]*\(get_entry\([^)]*\) for full\)[` + pyWS + `]*$`)
)

func genericTerm(t string) bool {
	return genericPrograms[t] || genericSubcommands[t] || genericExtra[t]
}

type actionTerms struct {
	terms  []string
	strong map[string]bool
	flags  map[string]bool
	scope  map[string]bool
}

func (at *actionTerms) add(term string) {
	t := pyStrip(strings.ToLower(term))
	if runeLen(t) < 2 || contains(at.terms, t) {
		return
	}
	at.terms = append(at.terms, t)
}

func (at *actionTerms) query() string {
	n := len(at.terms)
	if n > lessonMaxQueryTerms {
		n = lessonMaxQueryTerms
	}
	return strings.Join(at.terms[:n], " ")
}

type lesson struct {
	kind, id, title, fix string
	score                float64
	order                int
}

func (l lesson) key() string { return strings.ToLower(l.kind) + ":" + l.id }

type lessonOutcome struct {
	query, status, text string
	ids                 []string
	ms                  int64
	feedback            map[string]any
}

func lessonsEnabled() bool {
	v, ok := setting("LESSONS")
	if !ok {
		return true
	}
	switch strings.ToLower(pyStrip(v)) {
	case "0", "false", "off", "no":
		return false
	}
	return true
}

func lessonBudget() time.Duration {
	secs := lessonBudgetDefault
	if v, ok := setting("LESSONS_BUDGET_S"); ok {
		f, err := strconv.ParseFloat(pyStrip(v), 64)
		switch {
		case err != nil:
		case f > 0.05:
			secs = f
		default:
			secs = 0.05
		}
		if f != f {
			secs = 0.05
		}
	}
	if secs > 3600 {
		secs = 3600
	}
	return time.Duration(secs * float64(time.Second))
}

func homeParts() map[string]bool {
	out := map[string]bool{}
	if home, err := os.UserHomeDir(); err == nil {
		for _, p := range pyPathParts(home) {
			out[strings.ToLower(p)] = true
		}
	}
	return out
}

func (at *actionTerms) addPath(raw string) {
	p := slashed(strings.Trim(raw, `'"`))
	stem := pyPathName(p)
	if pySuffix(p) != "" {
		stem = pyStem(p)
	}
	home := homeParts()
	if stem == "" || strings.HasPrefix(stem, "-") || home[strings.ToLower(stem)] {
		return
	}
	if runeLen(stem) >= 6 && strings.ContainsAny(stem, "_-") {
		at.strong[strings.ToLower(stem)] = true
	}
	at.add(stem)
	parent := pyParentName(p)
	if parent != "" && parent != ".." && !genericTerm(strings.ToLower(parent)) && !home[strings.ToLower(parent)] {
		at.add(parent)
	}
}

func (at *actionTerms) addModule(dotted string) {
	for _, part := range strings.Split(dotted, ".") {
		if runeLen(part) >= 3 {
			at.add(part)
		}
	}
}

func flagName(a string) string {
	if i := strings.Index(a, "="); i >= 0 {
		return a[:i]
	}
	return a
}

func (at *actionTerms) segment(seg string) {
	toks, err := shlexSplit(seg, "", true)
	if err != nil {
		toks = pyFields(seg)
	}
	for len(toks) > 0 && (shellPrefix[toks[0]] || assignRE.MatchString(toks[0])) {
		toks = toks[1:]
	}
	var kept []string
	for _, t := range toks {
		if !shellEnd[t] {
			kept = append(kept, t)
		}
	}
	if len(kept) == 0 {
		return
	}
	prog := strings.ToLower(pyPathName(kept[0]))
	if !lessonWordRE.MatchString(prog) {
		return
	}
	at.add(prog)
	subsLeft := 1
	if genericPrograms[prog] {
		subsLeft = 0
	} else if twoLevel[prog] {
		subsLeft = 2
	}
	args := kept[1:]
	for i := 0; i < len(args); {
		a := args[i]
		i++
		if strings.HasPrefix(a, "-") {
			name := flagName(a)
			at.flags[name] = true
			if name == "-m" && i < len(args) {
				python := strings.HasPrefix(prog, "python")
				for _, w := range args[:i-1] {
					python = python || strings.HasPrefix(w, "python")
				}
				if python {
					at.addModule(args[i])
					i++
				}
			}
			continue
		}
		if strings.HasPrefix(a, ">") || strings.HasPrefix(a, "<") || strings.HasPrefix(a, "/dev/") {
			continue
		}
		if subsLeft > 0 && lessonSubRE.MatchString(a) {
			at.add(a)
			subsLeft--
			continue
		}
		subsLeft = 0
		if pathishRE.MatchString(a) && !strings.Contains(a, " ") {
			at.addPath(a)
		} else if strings.Contains(a, " ") {
			for _, w := range pyFields(a) {
				if strings.HasPrefix(w, "-") {
					at.flags[flagName(w)] = true
				}
			}
		}
	}
}

func actionTermsFor(tool string, ti map[string]any) *actionTerms {
	at := &actionTerms{strong: map[string]bool{}, flags: map[string]bool{}}
	tool = strings.ToLower(tool)
	if tool == "bash" {
		cmd := ""
		if c := ti["command"]; truthy(c) {
			cmd = pyStr(c)
		}
		for _, seg := range segmentSplitRE.Split(cmd, -1) {
			if pyStrip(seg) != "" {
				at.segment(seg)
			}
		}
	} else if lessonTools[tool] {
		if raw := firstTruthy(ti, "file_path", "path"); raw != nil {
			path := pyStr(raw)
			at.addPath(path)
			if m := srcModuleRE.FindStringSubmatch(slashed(path)); m != nil {
				at.addModule(strings.ReplaceAll(m[1], "/", "."))
			}
		}
	}
	sort.SliceStable(at.terms, func(i, j int) bool {
		return !genericTerm(at.terms[i]) && genericTerm(at.terms[j])
	})
	return at
}

type hit struct{ kind, id, title, body string }

func parseHits(text string) []hit {
	var hits []hit
	var cur *hit
	var body []string
	flush := func() {
		if cur != nil {
			cur.body = strings.Join(body, "\n")
			hits = append(hits, *cur)
		}
	}
	for _, line := range pySplitLines(text) {
		st := pyStrip(line)
		if m := headerRE.FindStringSubmatch(st); m != nil {
			flush()
			id := strings.TrimLeft(m[2], "0")
			if id == "" {
				id = "0"
			}
			cur, body = &hit{kind: m[1], id: id, title: pyStrip(m[3])}, nil
		} else if cur != nil && st != "" {
			if strings.HasPrefix(st, "(summary view") {
				continue
			}
			body = append(body, st)
		}
	}
	flush()
	return hits
}

var termREs = map[string]*regexp.Regexp{}

// termHit is re.search((?<![A-Za-z0-9])term, text, re.I), and for a term under
// four characters also (?![A-Za-z0-9]) after it.
func termHit(term, text string) bool {
	re := termREs[term]
	if re == nil {
		re = regexp.MustCompile(`(?i)^` + regexp.QuoteMeta(term))
		termREs[term] = re
	}
	short := runeLen(term) < 4
	prev := rune(-1)
	for i, r := range text {
		if prev < 0 || !isASCIIAlnum(prev) {
			if loc := re.FindStringIndex(text[i:]); loc != nil {
				if !short {
					return true
				}
				next, _ := utf8DecodeAt(text, i+loc[1])
				if next < 0 || !isASCIIAlnum(next) {
					return true
				}
			}
		}
		prev = r
	}
	return false
}

func utf8DecodeAt(s string, i int) (rune, int) {
	for _, r := range s[i:] {
		return r, i
	}
	return -1, i
}

// flagHit is re.search((?<!\S)flag(?![\w-]), text).
func flagHit(flag, text string) bool {
	if flag == "" {
		return false
	}
	for from := 0; ; {
		i := strings.Index(text[from:], flag)
		if i < 0 {
			return false
		}
		i += from
		before := rune(-1)
		for _, r := range text[:i] {
			before = r
		}
		after, _ := utf8DecodeAt(text, i+len(flag))
		if (before < 0 || isPySpace(before)) && (after < 0 || !(isPyWord(after) || after == '-')) {
			return true
		}
		_, size := utf8DecodeRune(text[i:])
		from = i + size
	}
}

func utf8DecodeRune(s string) (rune, int) {
	for i, r := range s {
		_ = i
		return r, len(string(r))
	}
	return -1, 1
}

func scoringText(body string) string {
	var keep []string
	for _, ln := range pySplitLines(body) {
		if strings.HasPrefix(ln, "Match:") || strings.HasPrefix(ln, "Fix:") {
			keep = append(keep, ln)
		}
	}
	return strings.Join(keep, "\n")
}

func scoreHit(at *actionTerms, title, body string) float64 {
	snippet := scoringText(body)
	score := 0.0
	anchored := false
	for _, t := range at.terms {
		if at.strong[t] && termHit(t, title+"\n"+body) {
			score += 2.0
			anchored = true
			continue
		}
		w := 0.0
		if termHit(t, title) {
			w = 1.0
			anchored = anchored || !genericTerm(t)
		} else if termHit(t, snippet) {
			w = 0.75
		} else {
			continue
		}
		if genericTerm(t) {
			w *= 0.5
		}
		score += w
	}
	if !anchored || score < lessonMinTermScore {
		return 0
	}
	text := title + "\n" + snippet
	for f := range at.flags {
		if flagHit(f, text) {
			score += 0.5
		}
	}
	return score
}

// fixAfterMarker is group 1 of re.search(r"\bFIX:\s*(.+)", s) for a stripped line.
func fixAfterMarker(s string) (string, bool) {
	for from := 0; ; {
		i := strings.Index(s[from:], "FIX:")
		if i < 0 {
			return "", false
		}
		i += from
		before := rune(-1)
		for _, r := range s[:i] {
			before = r
		}
		rest := s[i+4:]
		if (before < 0 || !isPyWord(before)) && rest != "" {
			if trimmed := pyLstrip(rest); trimmed != "" {
				return trimmed, true
			}
			runes := []rune(rest)
			return string(runes[len(runes)-1:]), true
		}
		from = i + 4
	}
}

func oneLineFix(kind, body string) string {
	var content []string
	for _, ln := range pySplitLines(body) {
		if st := pyStrip(ln); st != "" && !strings.HasPrefix(st, "Match:") {
			content = append(content, st)
		}
	}
	fix := ""
	for idx, s := range content {
		if kind == "NEGATIVE" && strings.HasPrefix(s, "Fix:") {
			fix = s[4:]
			break
		}
		if m, ok := fixAfterMarker(s); ok {
			fix = m
			if kind == "RULE" && idx == len(content)-1 {
				fix = rsplitSpace(fix) + " ..."
			}
			break
		}
	}
	fix = pyStrip(getEntryTailRE.ReplaceAllString(fix, ""))
	if runeLen(fix) > lessonFixMaxChars {
		fix = rsplitSpace(runePrefix(fix, lessonFixMaxChars)) + " ..."
	}
	return fix
}

func rankLessons(at *actionTerms, texts []string) []lesson {
	seen := map[string]bool{}
	var out []lesson
	order := 0
	for _, text := range texts {
		for _, h := range parseHits(text) {
			order++
			l := lesson{kind: h.kind, id: h.id, title: h.title, order: order}
			if seen[l.key()] {
				continue
			}
			seen[l.key()] = true
			if l.score = scoreHit(at, h.title, h.body); l.score >= lessonMinScore {
				l.fix = oneLineFix(h.kind, h.body)
				out = append(out, l)
			}
		}
	}
	sort.SliceStable(out, func(i, j int) bool {
		if out[i].score != out[j].score {
			return out[i].score > out[j].score
		}
		return out[i].order < out[j].order
	})
	return out
}

// weighLessons is the ranked lessons under the learned weight: suppressed ones gone, the rest in their new order.
func weighLessons(ranked []lesson, fb *fbFile, now float64) ([]lesson, map[string]fbItem) {
	var out []lesson
	items := map[string]fbItem{}
	for _, l := range ranked {
		w, sup := fb.judge(l.key(), titleHash(l.kind, l.title), now)
		items[l.key()] = fbItem{l.key(), l.score, w, sup}
		if l.score *= w; !sup && l.score >= lessonMinScore {
			out = append(out, l)
		}
	}
	sort.SliceStable(out, func(i, j int) bool {
		if out[i].score != out[j].score {
			return out[i].score > out[j].score
		}
		return out[i].order < out[j].order
	})
	return out, items
}

func renderLessons(lessons []lesson) string {
	return strings.Join(append([]string{"[mcm-engine] Lessons matching this action (matched by words, not checked for fit):"}, lessonLines(lessons)...), "\n")
}

// lessonTitle is an entry's title as a lesson line shows it.
func lessonTitle(kind, title string) string {
	if kind == "RULE" {
		title = trailParenRE.ReplaceAllString(title, "")
	}
	if runeLen(title) > 200 {
		title = rsplitSpace(runePrefix(title, 200)) + " ..."
	}
	return title
}

func lessonLines(lessons []lesson) []string {
	var lines []string
	for _, l := range lessons {
		title, entry := lessonTitle(l.kind, l.title), "rule"
		if l.kind != "RULE" {
			entry = "negative"
		}
		line := "- " + l.kind + " #" + l.id + ": " + title
		if l.fix != "" {
			line += " | Fix: " + l.fix
		}
		lines = append(lines, line+" (get_entry('"+entry+"', "+l.id+"))")
	}
	return lines
}

func lessonKeys(ls []lesson) []string {
	out := []string{}
	for i, l := range ls {
		if i == lessonMaxInject {
			break
		}
		out = append(out, l.key())
	}
	return out
}

// lessonsFor is the outcome for an eligible call, nil when the call is not eligible.
func lessonsFor(tool string, event, s map[string]any, cwd string) (out *lessonOutcome) {
	defer func() {
		if recover() != nil {
			out = nil
		}
	}()
	return lessonsLookup(tool, event, s, cwd)
}

func lessonsLookup(tool string, event, s map[string]any, cwd string) *lessonOutcome {
	if lessonsEnabled() && prepared() {
		return preparedLessons(tool, event, s, cwd)
	}
	if !lessonsEnabled() || !lessonTools[strings.ToLower(tool)] {
		return nil
	}
	at := actionTermsFor(tool, toolInput(event))
	if len(at.terms) == 0 {
		return nil
	}
	url, headers := mcpEndpoint(cwd)
	if url == "" {
		return nil
	}
	calls := getInt(s, "lesson_calls") + 1
	s["lesson_calls"] = calls
	budget := lessonBudget()
	query := at.query()
	type fetched struct {
		texts []string
		err   error
	}
	done := make(chan fetched, 1)
	t0 := time.Now()
	go func() {
		var search []toolCall
		for _, scope := range []string{"rules", "negative"} {
			search = append(search, toolCall{"search", map[string]any{
				"query": query, "scope": scope, "limit": lessonSearchLimit, "detail": "summary"}})
		}
		texts, err := callTools(url, headers, search, budget)
		done <- fetched{texts, err}
	}()
	var got fetched
	select {
	case got = <-done:
	case <-time.After(budget):
		return &lessonOutcome{query: query, status: "timeout", ids: []string{}, ms: time.Since(t0).Milliseconds()}
	}
	out := &lessonOutcome{query: query, ids: []string{}, ms: time.Since(t0).Milliseconds()}
	if got.err != nil {
		out.status = "error"
		if isTimeout(got.err) {
			out.status = "timeout"
		}
		return out
	}
	return finishLessons(at, got.texts, s, out, cwd)
}

// finishLessons ranks the texts against the action and picks what this session has not been shown.
func finishLessons(at *actionTerms, texts []string, s map[string]any, out *lessonOutcome, cwd string) *lessonOutcome {
	calls := getInt(s, "lesson_calls")
	ranked := rankLessons(at, texts)
	if mode := feedbackMode(); mode != "off" && len(ranked) > 0 {
		if fb := fbLoad(fbPath(cwd)); fb != nil {
			learned, items := weighLessons(ranked, fb, float64(nowEpoch()))
			out.feedback = fbAudit(mode, lessonKeys(ranked), lessonKeys(learned), items)
			if mode == "live" {
				ranked = learned
			}
		}
	}
	if len(ranked) == 0 {
		out.status = "none"
		return out
	}
	shown, ok := s["lessons_shown"].(map[string]any)
	if !ok {
		shown = map[string]any{}
		s["lessons_shown"] = shown
	}
	for k, c := range shown {
		at, ok := asFloat(c)
		if !ok {
			panic("lessons_shown holds a non-number")
		}
		if float64(calls)-at >= lessonDedupWindow {
			delete(shown, k)
		}
	}
	var fresh []lesson
	for _, l := range ranked {
		if _, was := shown[l.key()]; !was && len(fresh) < lessonMaxInject {
			fresh = append(fresh, l)
		}
	}
	if len(fresh) == 0 {
		out.status, out.ids = "dedup", lessonKeys(ranked)
		return out
	}
	for _, l := range fresh {
		shown[l.key()] = calls
	}
	out.status, out.ids, out.text = "injected", lessonKeys(fresh), renderLessons(fresh)
	return out
}
