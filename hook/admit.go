package main

import (
	"math"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

// Admission (#298): which prepared candidates are worth showing before this call.
const (
	admitPerCall      = 2
	admitSessionMax   = 8
	admitMinScore     = 2.0
	admitSmallMin     = 1.5
	admitStandOut     = 3.5
	admitSpreadMin    = 0.25
	admitSetMin       = 6
	admitFewTied      = 2
	admitExtraMax     = 3.0
	admitAskMax       = 2.0
	admitFoundMax     = 1.5
	admitContentBytes = 2000
	admitContentTerms = 8
	admitAskTerms     = 12
	kindLead          = 3
)

type admitted struct {
	kind, id, title, body string
	score, fixed, weight  float64
	suppressed            bool
	order                 int
	why                   map[string]float64
	stands, byKind        bool
}

type extraTerm struct {
	term   string
	weight float64
	from   string
}

// looseKinds name so many entries that one of them must also be tied to the call by another word (#324).
var looseKinds = map[string]bool{"test": true, "pytest": true, "shell": true}

// leadsWith says whether a title is about the kind: one of the words is among its first kindLead, after a "name:" prefix.
func leadsWith(title string, words []string) bool {
	low := strings.ToLower(title)
	if i := strings.Index(low, ": "); i > 0 && !strings.ContainsAny(low[:i], " \t") {
		low = low[i+2:]
	}
	head := strings.Fields(low)
	if len(head) > kindLead {
		head = head[:kindLead]
	}
	lead := strings.Join(head, " ")
	for _, w := range words {
		if hitLower(w, lead) {
			return true
		}
	}
	return false
}

// kindWords are the words an entry would use for the kind of file at path.
func kindWords(path string) []string {
	p := strings.ToLower(filepath.ToSlash(path))
	base := p[strings.LastIndex(p, "/")+1:]
	switch {
	case base == "dockerfile" || strings.HasPrefix(base, "dockerfile."):
		return []string{"dockerfile", "docker"}
	case base == ".gitignore":
		return []string{"gitignore"}
	case base == "makefile" || strings.HasSuffix(base, ".mk"):
		return []string{"makefile"}
	case base == "pyproject.toml":
		return []string{"pyproject"}
	case strings.Contains(p, ".github/workflows/"):
		return []string{"actions", "ci"}
	case strings.Contains(base, "compose") && (strings.HasSuffix(base, ".yml") || strings.HasSuffix(base, ".yaml")):
		return []string{"compose"}
	case strings.HasPrefix(base, "test_") && strings.HasSuffix(base, ".py"), strings.HasSuffix(base, "_test.py"):
		return []string{"pytest", "test"}
	case strings.HasSuffix(base, "_test.go"):
		return []string{"test"}
	case strings.HasSuffix(base, ".sql"):
		return []string{"migration", "sql"}
	case strings.HasSuffix(base, ".sh") || strings.HasSuffix(base, ".bash"):
		return []string{"shell"}
	case strings.Contains(base, "crontab") || strings.HasSuffix(base, ".cron"):
		return []string{"cron", "crontab"}
	}
	return nil
}

func extraTerms(tool string, ti map[string]any, at *actionTerms) []extraTerm {
	var out []extraTerm
	seen := map[string]bool{}
	for _, t := range at.terms {
		seen[t] = true
	}
	scoped := map[string]bool{}
	for t := range at.scope {
		scoped[t] = true
		for _, part := range namePartRE.FindAllString(t, -1) {
			scoped[part] = true
		}
	}
	add := func(term string, weight float64, from string) {
		t := strings.ToLower(pyStrip(term))
		if runeLen(t) < 3 || stopWords[t] || askStop[t] || scoped[t] {
			return
		}
		for k := range seen {
			if strings.HasPrefix(k, t) || strings.HasPrefix(t, k) {
				return
			}
		}
		seen[t] = true
		out = append(out, extraTerm{t, weight, from})
	}
	path := truthyStr(firstTruthy(ti, "file_path", "path", "notebook_path"))
	for _, w := range kindWords(path) {
		weight := 1.5
		if seen[w] {
			weight = 0
		}
		seen[w] = true
		out = append(out, extraTerm{w, weight, "kind"})
	}
	for _, part := range namePartRE.FindAllString(fileTopic(path), -1) {
		add(part, 1.0, "part")
	}
	content := truthyStr(firstTruthy(ti, "content", "new_string", "new_source"))
	for _, w := range prepTerms(cutBytes(content, admitContentBytes), admitContentTerms) {
		add(w, 1.0, "content")
	}
	return out
}

func admissible(tool string, ti map[string]any) bool {
	switch strings.ToLower(tool) {
	case "write", "edit", "multiedit", "notebookedit":
		return true
	case "bash":
		return consequentialBashRE.MatchString(truthyStr(ti["command"]))
	}
	return false
}

// callFit scores one entry against the call alone: the lesson score plus the file's kind, name parts and content.
func callFit(at *actionTerms, extras []extraTerm, title, body string) map[string]float64 {
	why := map[string]float64{"action": scoreHit(at, title, body)}
	lowTitle, lowBody := strings.ToLower(title), strings.ToLower(body)
	extra := 0.0
	for _, e := range extras {
		if hitLower(e.term, lowTitle) {
			extra += e.weight
			why[e.from+"_title"]++
			if !genericTerm(e.term) {
				why["anchor"] = 1
			}
		} else if hitLower(e.term, lowBody) {
			extra += e.weight / 2
			why[e.from+"_body"]++
		}
	}
	why["extra"] = math.Min(extra, admitExtraMax)
	return why
}

// total is the fitted admission score (#298): call fit, ask fit, how many queries found it, rare body words.
func total(why map[string]float64) float64 {
	ask := math.Min(0.5*why["ask_title"]+0.25*why["ask_body"], admitAskMax)
	found := math.Min(0.25*(why["found"]-1), admitFoundMax)
	return why["action"] + why["extra"] + ask + math.Max(found, 0) + 0.5*(why["ask_rare_body"]+why["act_rare_body"])
}

var hereDocRE = regexp.MustCompile(`(?:^|[^<])<<-?[ \t]*(?:'([^']+)'|"([^"]+)"|\\?([A-Za-z_][A-Za-z0-9_]*))`)

// commandLine is a shell command without the bodies of its here-documents: text fed to a program is not the command.
func commandLine(cmd string) string {
	if !strings.Contains(cmd, "<<") {
		return cmd
	}
	var out, ends []string
	for _, line := range strings.Split(cmd, "\n") {
		if len(ends) > 0 {
			if strings.TrimLeft(line, "\t") == ends[0] {
				ends = ends[1:]
			}
			continue
		}
		out = append(out, line)
		for _, m := range hereDocRE.FindAllStringSubmatchIndex(line, -1) {
			if before := line[:m[0]+1]; strings.Count(before, "((") > strings.Count(before, "))") {
				continue
			}
			for g := 2; g < len(m); g += 2 {
				if m[g] >= 0 {
					ends = append(ends, line[m[g]:m[g+1]])
				}
			}
		}
	}
	return strings.Join(out, "\n")
}

// quoteEnd is the index just past the quoted run that opens at cmd[i]; escapes says a backslash hides the next byte.
func quoteEnd(cmd string, i int, escapes bool) int {
	q := cmd[i]
	for j := i + 1; j < len(cmd); j++ {
		switch c := cmd[j]; {
		case c == q:
			return j + 1
		case c == '\\' && escapes:
			j++
		case q == '"' && c == '$' && j+1 < len(cmd) && cmd[j+1] == '(':
			j = substEnd(cmd, j+2) - 1
		}
	}
	return len(cmd)
}

// substEnd is the index just past the ")" that closes a "$(" whose body starts at i.
func substEnd(cmd string, i int) int {
	for depth := 1; i < len(cmd); i++ {
		switch cmd[i] {
		case '\\':
			i++
		case '\'', '"':
			i = quoteEnd(cmd, i, cmd[i] == '"') - 1
		case '(':
			depth++
		case ')':
			if depth--; depth == 0 {
				return i + 1
			}
		}
	}
	return len(cmd)
}

// bareWords is a command with every quoted run emptied: what a quoted argument holds is given to a program, not run (#342).
func bareWords(cmd string) string {
	if !strings.ContainsAny(cmd, `'"`) {
		return cmd
	}
	var b strings.Builder
	wordStart := true
	for i := 0; i < len(cmd); i++ {
		switch c := cmd[i]; {
		case c == '\\' && i+1 < len(cmd):
			b.WriteString(cmd[i : i+2])
			i++
		case c == '#' && wordStart:
			end := strings.IndexByte(cmd[i:], '\n')
			if end < 0 {
				end = len(cmd) - i
			}
			b.WriteString(cmd[i : i+end])
			i += end - 1
		case c == '\'' || c == '"':
			end := quoteEnd(cmd, i, c == '"' || (i > 0 && cmd[i-1] == '$'))
			b.WriteString("''")
			i = end - 1
		default:
			b.WriteByte(c)
		}
		wordStart = strings.IndexByte(" \t\n;&|(", cmd[i]) >= 0
	}
	return b.String()
}

// runLine is what a command runs: no here-document bodies, no quoted arguments or inline scripts.
func runLine(cmd string) string { return bareWords(commandLine(cmd)) }

var (
	argRE       = regexp.MustCompile(`\S+`)
	ownerRepoRE = regexp.MustCompile(`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`)
	scopeSkip   = set("", ".", "..", "~")
)

func addParts(scope map[string]bool, path string) {
	for _, part := range strings.Split(slashed(path), "/") {
		if part = strings.ToLower(part); !scopeSkip[part] {
			scope[part] = true
		}
	}
}

// scopeWords name where a call runs: the project root's path, a cd target, the value of a repo flag (#341).
func scopeWords(cmd, cwd string) map[string]bool {
	scope := map[string]bool{}
	if cwd != "" {
		addParts(scope, findProjectRoot(cwd))
	}
	for _, seg := range segments(denyTokens(cmd)) {
		toks := seg.toks
		for len(toks) > 0 && (shellPrefix[toks[0]] || assignRE.MatchString(toks[0])) {
			toks = toks[1:]
		}
		for i, t := range toks {
			switch {
			case i == 0 && (t == "cd" || t == "pushd"):
				for _, target := range toks[1:] {
					if !strings.HasPrefix(target, "-") {
						addParts(scope, target)
						break
					}
				}
			case (t == "-R" || t == "--repo") && i+1 < len(toks) && ownerRepoRE.MatchString(toks[i+1]):
				addParts(scope, toks[i+1])
			case strings.HasPrefix(t, "--repo=") && ownerRepoRE.MatchString(t[len("--repo="):]):
				addParts(scope, t[len("--repo="):])
			}
		}
	}
	return scope
}

func interpreter(word string) bool {
	base := strings.ToLower(pyPathName(word))
	return shells[base] || strings.HasPrefix(base, "python")
}

// withoutPaths empties path arguments in a line from bareWords; scripts keeps an interpreter's script and a -m module.
func withoutPaths(line string, scripts bool) string {
	var b strings.Builder
	at := 0
	for _, m := range append(segmentSplitRE.FindAllStringIndex(line, -1), []int{len(line), len(line)}) {
		seg := line[at:m[0]]
		words := argRE.FindAllStringIndex(seg, -1)
		word := func(i int) string { return seg[words[i][0]:words[i][1]] }
		i, from := 0, 0
		for i < len(words) && (shellPrefix[word(i)] || assignRE.MatchString(word(i))) {
			i++
		}
		empty := func(i int) {
			b.WriteString(seg[from:words[i][0]] + "''")
			from = words[i][1]
		}
		script := scripts
		runs := i < len(words) && interpreter(word(i))
		for i++; i < len(words); i++ {
			switch a := word(i); {
			case a == "-m" || a == "-c":
				script = false
				if i++; a == "-m" && !scripts && i < len(words) {
					empty(i)
				}
			case strings.HasPrefix(a, "-"):
			case !pathishRE.MatchString(a):
				runs = runs || interpreter(a)
			case runs && script:
				script = false
			default:
				empty(i)
			}
		}
		b.WriteString(seg[from:] + line[m[0]:m[1]])
		at = m[1]
	}
	return b.String()
}

// admitTerms are the call's terms for admission; a scope word stays only as a command word.
func admitTerms(tool string, ti map[string]any, cwd string) *actionTerms {
	cmd, bash := ti["command"].(string)
	if bash = bash && strings.EqualFold(tool, "bash"); !bash {
		at := actionTermsFor(tool, ti)
		at.scope = scopeWords("", cwd)
		at.terms = filter(at.terms, func(t string) bool { return !at.scope[t] })
		return at
	}
	line := runLine(cmd)
	at := actionTermsFor(tool, map[string]any{"command": withoutPaths(line, true)})
	if at.scope = scopeWords(commandLine(cmd), cwd); len(at.scope) > 0 {
		words := actionTermsFor(tool, map[string]any{"command": withoutPaths(line, false)}).terms
		at.terms = filter(at.terms, func(t string) bool { return !at.scope[t] || contains(words, t) })
	}
	return at
}

func scoreCandidates(c *candFile, tool string, ti map[string]any, cwd string, fb *fbFile, now float64) []admitted {
	if c == nil || !admissible(tool, ti) {
		return nil
	}
	at := admitTerms(tool, ti, cwd)
	return scoreWith(c, at, extraTerms(tool, ti, at), c.Ask, fb, now)
}

// scoreWith is the admission score of every candidate for the given call terms and ask, best first; fb weighs it by what showing it led to.
func scoreWith(c *candFile, at *actionTerms, extras []extraTerm, askText string, fb *fbFile, now float64) []admitted {
	found := map[string]int{}
	for _, e := range c.Entries {
		found[e.Kind+":"+e.ID] = len(e.Queries)
	}
	var out []admitted
	var titles, bodies []string
	done := map[string]bool{}
	ask := prepTerms(askText, admitAskTerms)
	for i := range ask {
		ask[i] = strings.ToLower(ask[i])
	}
	for _, text := range c.Texts {
		for order, h := range parseHits(text) {
			a := admitted{kind: h.kind, id: h.id, title: h.title, order: order}
			if done[a.key()] {
				continue
			}
			done[a.key()] = true
			why := callFit(at, extras, h.title, h.body)
			why["found"] = float64(found[a.key()])
			lowTitle, lowBody := strings.ToLower(h.title), strings.ToLower(h.body)
			for _, t := range ask {
				if hitLower(t, lowTitle) {
					why["ask_title"]++
				} else if hitLower(t, lowBody) {
					why["ask_body"]++
				}
			}
			a.body, a.why = h.body, why
			out = append(out, a)
			titles, bodies = append(titles, lowTitle), append(bodies, lowBody)
		}
	}
	rarity(out, titles, bodies, ask, "ask")
	var ex []string
	for _, e := range extras {
		ex = append(ex, e.term)
	}
	rarity(out, titles, bodies, append(ex, at.terms...), "act")
	sum, sq := 0.0, 0.0
	for i := range out {
		out[i].fixed, out[i].weight = total(out[i].why), 1
		if fb != nil {
			out[i].weight, out[i].suppressed = fb.judge(out[i].key(), titleHash(out[i].kind, out[i].title), now)
		}
		out[i].score = out[i].fixed * out[i].weight
		sum += out[i].score
		sq += out[i].score * out[i].score
	}
	var loose []string
	var others []extraTerm
	for _, e := range extras {
		if e.from == "kind" {
			if looseKinds[e.term] {
				loose = append(loose, e.term)
			}
		} else {
			others = append(others, e)
		}
	}
	rest := float64(len(out) - 1)
	for i := range out {
		w := out[i].why
		out[i].byKind = w["kind_title"] > 0 && (len(loose) == 0 || leadsWith(out[i].title, loose) || tied(at, others, out[i].title, out[i].body) >= 1)
		if len(out) < admitSetMin {
			w["tied"] = tied(at, extras, out[i].title, out[i].body) + w["ask_title"]
		}
		out[i].stands = (w["action"] > 0 || w["anchor"] > 0) && out[i].score >= admitSmallMin && w["tied"] >= admitFewTied
		if len(out) >= admitSetMin {
			mean := (sum - out[i].score) / rest
			sd := math.Sqrt(math.Max((sq-out[i].score*out[i].score)/rest-mean*mean, 0))
			w["z"] = (out[i].score - mean) / math.Max(sd, admitSpreadMin)
			out[i].stands = w["z"] >= admitStandOut && out[i].score >= admitMinScore
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].score > out[j].score })
	return out
}

// tied counts the call's own non-generic words that the entry holds, a strong one twice.
func tied(at *actionTerms, extras []extraTerm, title, body string) float64 {
	n := 0.0
	text := title + "\n" + scoringText(body)
	for _, t := range at.terms {
		switch {
		case at.strong[t] && termHit(t, title+"\n"+body):
			n += 2
		case !genericTerm(t) && termHit(t, text):
			n++
		}
	}
	low := strings.ToLower(title + "\n" + body)
	for _, e := range extras {
		if !genericTerm(e.term) && hitLower(e.term, low) {
			n++
		}
	}
	return n
}

// rarity adds, per entry, the sum over its matching terms of 1/(candidates the term matches).
func rarity(out []admitted, titles, bodies []string, terms []string, name string) {
	for _, t := range terms {
		t = strings.ToLower(t)
		var inTitle, inBody []int
		for i := range out {
			if hitLower(t, titles[i]) {
				inTitle = append(inTitle, i)
			} else if hitLower(t, bodies[i]) {
				inBody = append(inBody, i)
			}
		}
		df := float64(len(inTitle) + len(inBody))
		for _, i := range inTitle {
			out[i].why[name+"_rare_title"] += 1 / df
		}
		for _, i := range inBody {
			out[i].why[name+"_rare_body"] += 1 / df
		}
	}
}

func (a admitted) key() string { return strings.ToLower(a.kind) + ":" + a.id }

// admit picks the one candidate that stands out from the set, then entries that name the kind of file, unseen only.
func admit(c *candFile, tool string, ti map[string]any, cwd string, seen map[string]bool) []admitted {
	return pick(scoreCandidates(c, tool, ti, cwd, nil, 0), seen)
}

func pick(scored []admitted, seen map[string]bool) []admitted {
	var out []admitted
	for _, a := range scored {
		if a.stands && !a.suppressed && !seen[a.key()] {
			out = append(out, a)
			break
		}
	}
	for _, a := range scored {
		if a.byKind && !a.suppressed && !seen[a.key()] && len(out) < admitPerCall && (len(out) == 0 || out[0].key() != a.key()) {
			out = append(out, a)
		}
	}
	return out
}

func admittedKeys(got []admitted) []string {
	out := []string{}
	for _, a := range got {
		out = append(out, a.key())
	}
	return out
}

func admittedLessons(got []admitted) []lesson {
	var out []lesson
	for _, a := range got {
		out = append(out, lesson{kind: a.kind, id: a.id, title: a.title, fix: oneLineFix(a.kind, a.body), score: a.score})
	}
	return out
}

// preparedLessons is the prepared PreToolUse's one voice: admission within the session's budget.
func preparedLessons(tool string, event, s map[string]any, cwd string) *lessonOutcome {
	ti := toolInput(event)
	c := freshCandidates(event, cwd)
	if c == nil || !admissible(tool, ti) {
		return nil
	}
	out := &lessonOutcome{query: actionTermsFor(tool, ti).query(), ids: []string{}, status: "none"}
	shown, ok := s["admit_shown"].(map[string]any)
	if !ok {
		shown = map[string]any{}
		s["admit_shown"] = shown
	}
	left := admitSessionMax - len(shown)
	if left <= 0 {
		out.status = "budget"
		return out
	}
	seen := map[string]bool{}
	for k := range shown {
		seen[k] = true
	}
	got := admit(c, tool, ti, cwd, seen)
	if mode := feedbackMode(); mode != "off" {
		if fb := fbLoad(fbPath(cwd)); fb != nil {
			scored := scoreCandidates(c, tool, ti, cwd, fb, float64(nowEpoch()))
			learned := pick(scored, seen)
			items := map[string]fbItem{}
			for _, a := range scored {
				items[a.key()] = fbItem{a.key(), a.fixed, a.weight, a.suppressed}
			}
			out.feedback = fbAudit(mode, admittedKeys(got), admittedKeys(learned), items)
			if mode == "live" {
				got = learned
			}
		}
	}
	if len(got) > left {
		got = got[:left]
	}
	if len(got) == 0 {
		return out
	}
	lessons := admittedLessons(got)
	for _, l := range lessons {
		shown[l.key()] = true
	}
	out.status, out.ids, out.text = "injected", lessonKeys(lessons), renderLessons(lessons)
	return out
}

// hitLower is termHit for a lower-case term and text, without a regexp.
func hitLower(term, low string) bool {
	if term == "" {
		return false
	}
	short := runeLen(term) < 4
	for from := 0; from <= len(low)-len(term); {
		i := strings.Index(low[from:], term)
		if i < 0 {
			return false
		}
		i += from
		end := i + len(term)
		if (i == 0 || !isASCIIAlnum(rune(low[i-1]))) && (!short || end == len(low) || !isASCIIAlnum(rune(low[end]))) {
			return true
		}
		from = i + 1
	}
	return false
}
