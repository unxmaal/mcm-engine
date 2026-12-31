package main

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"sync"
)

// Rules as data (#300): rules.json is the table, this file is the one engine that reads it.

//go:embed rules.json
var embeddedRules []byte

type tokPred struct {
	In       []string `json:"in"`
	Match    string   `json:"match"`
	Base     bool     `json:"base"`
	Loop     bool     `json:"loop"`
	Adjacent bool     `json:"adjacent"`
	Last     bool     `json:"last"`

	in map[string]bool
	re *regexp.Regexp
}

type pathSel struct {
	After      string   `json:"after"`
	In         []string `json:"in"`
	ValueFlags []string `json:"value_flags"`

	in, valueFlags map[string]bool
}

type cond struct {
	All          []*cond    `json:"all"`
	Any          []*cond    `json:"any"`
	Not          *cond      `json:"not"`
	Ref          string     `json:"ref"`
	Program      []string   `json:"program"`
	Sub          [][]string `json:"sub"`
	Args         []*tokPred `json:"args"`
	Words        []*tokPred `json:"words"`
	Tokens       []*tokPred `json:"tokens"`
	Op           []string   `json:"op"`
	PipelineEnd  []string   `json:"pipeline_end"`
	Later        *cond      `json:"later"`
	Earlier      *cond      `json:"earlier"`
	UnownedDirty *pathSel   `json:"unowned_dirty"`
	Remote       *bool      `json:"remote"`
	Path         *pathCond  `json:"path"`
	Content      string     `json:"content"`
	Heredoc      string     `json:"heredoc"`
	Flag         *flagCond  `json:"flag"`

	kinds                    int
	content, heredoc         *regexp.Regexp
	ref                      *cond
	program, op, pipelineEnd map[string]bool
	sub                      []map[string]bool
}

type program struct {
	ValueFlags []string `json:"value_flags"`
	DirFlag    string   `json:"dir_flag"`

	valueFlags map[string]bool
}

type rule struct {
	ID      string   `json:"id"`
	KB      string   `json:"kb"`
	Tool    toolSpec `json:"tool"`
	Action  string   `json:"action"`
	Reason  string   `json:"reason"`
	Instead string   `json:"instead"`
	Once    bool     `json:"once"`
	Set     []string `json:"set"`
	Clear   []string `json:"clear"`
	Off     bool     `json:"off"`
	When    *cond    `json:"when"`

	tools  map[string]bool
	fromKB bool
}

func (r *rule) label() string {
	kb := r.KB
	if kb == "" && r.fromKB {
		kb = "knowledge base"
	}
	if kb == "" {
		return r.ID
	}
	return r.ID + ", " + kb
}

func (r *rule) advice() string {
	if r.Instead == "" {
		return r.Reason + "."
	}
	return r.Reason + ". Instead: " + r.Instead + "."
}

func (r *rule) message() string { return "[mcm-engine] DENIED (" + r.label() + "): " + r.advice() }

func (r *rule) askMessage() string { return "[mcm-engine] ASK (" + r.label() + "): " + r.advice() }

func (r *rule) injectMessage() string {
	if r.fromKB {
		return "[mcm-engine] (" + r.label() + ") " + r.advice()
	}
	return "[mcm-engine] " + r.advice()
}

type ruleTable struct {
	rules, deny []*rule
	programs    map[string]*program
	checked     map[string]bool
}

var (
	ruleActions = set("deny", "ask", "inject", "mark")
	errRule     = errors.New("malformed rule")
)

func strictDecode(raw []byte, into any) error {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	return dec.Decode(into)
}

type ruleCompiler struct {
	raw   map[string]json.RawMessage
	done  map[string]*cond
	state map[string]int
}

func (rc *ruleCompiler) define(name string) (*cond, error) {
	const building, built, bad = 1, 2, 3
	raw, ok := rc.raw[name]
	if !ok || rc.state[name] == building || rc.state[name] == bad {
		return nil, errRule
	}
	if rc.state[name] == built {
		return rc.done[name], nil
	}
	rc.state[name] = building
	c := &cond{}
	if strictDecode(raw, c) != nil || rc.compile(c) != nil {
		rc.state[name] = bad
		return nil, errRule
	}
	rc.state[name], rc.done[name] = built, c
	return c, nil
}

func compilePreds(preds []*tokPred) error {
	for _, p := range preds {
		if p == nil || len(p.In) == 0 && p.Match == "" {
			return errRule
		}
		p.in = set(p.In...)
		if p.Match != "" {
			re, err := regexp.Compile(p.Match)
			if err != nil {
				return err
			}
			p.re = re
		}
	}
	return nil
}

func (rc *ruleCompiler) compile(c *cond) error {
	if c == nil {
		return errRule
	}
	hasProgram := len(c.Program) > 0
	if !hasProgram && (len(c.Sub) > 0 || len(c.Args) > 0 || c.UnownedDirty != nil || c.Remote != nil) {
		return errRule
	}
	command := hasProgram || len(c.Words) > 0 || len(c.Tokens) > 0 || len(c.Op) > 0 || len(c.PipelineEnd) > 0 ||
		c.Later != nil || c.Earlier != nil || c.Heredoc != ""
	if !command && len(c.All) == 0 && len(c.Any) == 0 && c.Not == nil && c.Ref == "" &&
		c.Path == nil && c.Content == "" && c.Flag == nil {
		return errRule
	}
	if command {
		c.kinds |= kindCommand
	}
	if err := c.compileCall(); err != nil {
		return err
	}
	if c.Ref != "" {
		ref, err := rc.define(c.Ref)
		if err != nil {
			return err
		}
		c.ref = ref
		c.kinds |= ref.kinds
	}
	if hasProgram {
		c.program = set(c.Program...)
	}
	if c.Heredoc != "" {
		re, err := regexp.Compile(c.Heredoc)
		if err != nil {
			return err
		}
		c.heredoc = re
	}
	for _, words := range c.Sub {
		if len(words) == 0 {
			return errRule
		}
		c.sub = append(c.sub, set(words...))
	}
	if len(c.Op) > 0 {
		c.op = set(c.Op...)
	}
	if len(c.PipelineEnd) > 0 {
		c.pipelineEnd = set(c.PipelineEnd...)
	}
	if sel := c.UnownedDirty; sel != nil {
		sel.valueFlags = set(sel.ValueFlags...)
		if len(sel.In) > 0 {
			sel.in = set(sel.In...)
		}
	}
	for _, preds := range [][]*tokPred{c.Args, c.Words, c.Tokens} {
		if err := compilePreds(preds); err != nil {
			return err
		}
	}
	for _, kids := range [][]*cond{c.All, c.Any} {
		for _, kid := range kids {
			if err := rc.compile(kid); err != nil {
				return err
			}
			c.kinds |= kid.kinds
		}
	}
	for _, kid := range []*cond{c.Not, c.Later, c.Earlier} {
		if kid != nil {
			if err := rc.compile(kid); err != nil {
				return err
			}
			c.kinds |= kid.kinds
		}
	}
	return nil
}

// commandNames are the commands a condition names: head looks for them behind a wrapper.
func (c *cond) commandNames(into map[string]bool, seen map[*cond]bool) {
	if c == nil || seen[c] {
		return
	}
	seen[c] = true
	for _, name := range c.Program {
		into[name] = true
	}
	for _, preds := range [][]*tokPred{c.Args, c.Words, c.Tokens} {
		for _, p := range preds {
			if p.Base {
				for _, name := range p.In {
					into[name] = true
				}
			}
		}
	}
	for _, kids := range [][]*cond{c.All, c.Any, {c.Not, c.Later, c.Earlier, c.ref}} {
		for _, kid := range kids {
			kid.commandNames(into, seen)
		}
	}
}

func loadRules(data []byte) *ruleTable { return loadRuleDocs(data) }

func loadRuleDocs(docs ...[]byte) *ruleTable { return loadTables(-1, docs) }

type rowSource struct {
	raw json.RawMessage
	kb  bool
}

// loadTables reads the tables in order: a later row replaces the row with its id, "off" removes it; the one at kbAt can only add.
func loadTables(kbAt int, docs [][]byte) (table *ruleTable) {
	empty := func() *ruleTable {
		return &ruleTable{programs: map[string]*program{}, checked: map[string]bool{}}
	}
	table = empty()
	defer func() {
		if recover() != nil {
			table = empty()
		}
	}()
	programs, defines := map[string]json.RawMessage{}, map[string]json.RawMessage{}
	var order []string
	rows := map[string][]rowSource{}
	for at, data := range docs {
		kb := at == kbAt
		var doc struct {
			Version  int                        `json:"version"`
			At       json.RawMessage            `json:"at"`
			Programs map[string]json.RawMessage `json:"programs"`
			Define   map[string]json.RawMessage `json:"define"`
			Rules    []json.RawMessage          `json:"rules"`
		}
		if json.Unmarshal(data, &doc) != nil || kb && (doc.Version != triggerVersion || !cacheUsable(doc.At)) {
			continue
		}
		for name, raw := range doc.Programs {
			if _, has := programs[name]; !kb || !has {
				programs[name] = raw
			}
		}
		for name, raw := range doc.Define {
			if _, has := defines[name]; !kb || !has {
				defines[name] = raw
			}
		}
		own := map[string]bool{}
		for _, raw := range doc.Rules {
			var head struct {
				ID  string `json:"id"`
				Off bool   `json:"off"`
			}
			if json.Unmarshal(raw, &head) != nil || head.ID == "" {
				continue
			}
			_, known := rows[head.ID]
			if kb && (head.Off || known && !own[head.ID]) {
				continue
			}
			if !known {
				order = append(order, head.ID)
				own[head.ID] = true
			}
			if head.Off {
				rows[head.ID] = nil
			} else {
				rows[head.ID] = append(rows[head.ID], rowSource{raw, kb})
			}
		}
	}
	for name, raw := range programs {
		p := &program{}
		if strictDecode(raw, p) != nil {
			continue
		}
		p.valueFlags = set(p.ValueFlags...)
		if p.DirFlag != "" {
			p.valueFlags[p.DirFlag] = true
		}
		table.programs[name] = p
	}
	rc := &ruleCompiler{raw: defines, done: map[string]*cond{}, state: map[string]int{}}
	seen := map[*cond]bool{}
	for _, id := range order {
		var r *rule
		// The newest version that is a valid row wins.
		for k := len(rows[id]) - 1; k >= 0 && r == nil; k-- {
			if r = rc.row(rows[id][k].raw); r != nil {
				r.fromKB = rows[id][k].kb
			}
		}
		if r == nil {
			continue
		}
		table.rules = append(table.rules, r)
		r.When.commandNames(table.checked, seen)
		for name := range shellBuiltins {
			delete(table.checked, name)
		}
		if r.Action == "deny" && r.tools["bash"] {
			table.deny = append(table.deny, r)
		}
	}
	return table
}

var (
	rulesOnce   sync.Once
	rulesLoaded *ruleTable
)

func defaultRules() *ruleTable {
	rulesOnce.Do(func() { rulesLoaded = loadRules(embeddedRules) })
	return rulesLoaded
}

// parsedSeg is one segment as conditions see it: head and rest are suffixes of toks.
type parsedSeg struct {
	head, rest     []string
	headAt, restAt int
	prog, dir      string
	loop           []bool
}

type parsedCmd struct {
	call  *ruleCall
	segs  []segment
	info  []parsedSeg
	cwds  []string
	owned map[string]bool
	here  string
}

func (t *ruleTable) parse(command string, call *ruleCall) *parsedCmd {
	segs := segments(denyTokens(command))
	p := &parsedCmd{call: call, segs: segs, info: make([]parsedSeg, len(segs)), here: heredocBodies(command)}
	depth := 0
	for i, s := range segs {
		ps := &p.info[i]
		ps.loop = make([]bool, len(s.toks))
		for k, tok := range s.toks {
			ps.loop[k] = depth > 0
			if loopOpen[tok] {
				depth++
			} else if tok == "done" && depth > 0 {
				depth--
			}
		}
		h := head(s.toks, t.checked)
		ps.head, ps.headAt = h, len(s.toks)-len(h)
		if len(h) == 0 {
			continue
		}
		ps.prog = cmdBase(h[0])
		k := 1
		if pr := t.programs[ps.prog]; pr != nil {
			for k < len(h) && strings.HasPrefix(h[k], "-") {
				if !pr.valueFlags[h[k]] {
					k++
					continue
				}
				if h[k] == pr.DirFlag && k+1 < len(h) {
					ps.dir = h[k+1]
				}
				k += 2
			}
		}
		if k > len(h) {
			k = len(h)
		}
		ps.rest, ps.restAt = h[k:], ps.headAt+k
	}
	return p
}

func (p *tokPred) ok(tok string, inLoop bool) bool {
	if p.Loop && !inLoop {
		return false
	}
	if p.Base {
		tok = cmdBase(tok)
	}
	return p.in[tok] || p.re != nil && p.re.MatchString(tok)
}

var redirectRE = regexp.MustCompile(`^\d*(?:>>?\|?|<)(.*)$`)

// lastArg reports whether only redirections follow toks[i].
func lastArg(toks []string, i int) bool {
	for j := i + 1; j < len(toks); j++ {
		m := redirectRE.FindStringSubmatch(toks[j])
		if m == nil {
			return false
		}
		if m[1] == "" {
			j++
		}
	}
	return true
}

// hasSeq reports whether toks holds a match for each test, in order.
func hasSeq(preds []*tokPred, toks []string, loop []bool, from int, pinned bool) bool {
	for i := from; i < len(toks); i++ {
		if preds[0].ok(toks[i], loop[i]) && (!preds[0].Last || lastArg(toks, i)) &&
			(len(preds) == 1 || hasSeq(preds[1:], toks, loop, i+1, preds[1].Adjacent)) {
			return true
		}
		if pinned {
			break
		}
	}
	return false
}

func (sel *pathSel) pick(args []string) []string {
	if sel.After != "" {
		for i, a := range args {
			if a == sel.After {
				return args[i+1:]
			}
		}
	}
	var out []string
	skip := false
	for _, a := range args {
		switch {
		case sel.in != nil:
			if sel.in[a] {
				out = append(out, a)
			}
		case skip:
			skip = false
		case sel.valueFlags[a]:
			skip = true
		case !strings.HasPrefix(a, "-"):
			out = append(out, a)
		}
	}
	return out
}

func (p *parsedCmd) pipelineEnd(i int) int {
	for i < len(p.segs)-1 && (p.segs[i].op == "|" || p.segs[i].op == "|&") {
		i++
	}
	return i
}

// cwdAt is the directory segment i runs in, after the cd commands before it.
func (p *parsedCmd) cwdAt(i int) string {
	if p.cwds == nil {
		p.cwds = make([]string, len(p.segs))
		cwd := p.call.cwd
		for k := range p.segs {
			p.cwds[k] = cwd
			if h := p.info[k].head; len(h) >= 2 && h[0] == "cd" {
				cwd, _ = resolve(joinPath(cwd, expandUser(h[1])))
			}
		}
	}
	return p.cwds[i]
}

// repoAt is the directory whose repository segment i works on: the program's own directory flag, else where it runs.
func (p *parsedCmd) repoAt(i int) string {
	where := p.cwdAt(i)
	if dir := p.info[i].dir; dir != "" {
		where = joinPath(where, expandUser(dir))
	}
	return where
}

// hasRemote is false only when git says the repository has none.
func (p *parsedCmd) hasRemote(i int) bool {
	out, ok := gitOut(p.repoAt(i), "remote")
	return !ok || strings.TrimSpace(out) != ""
}

// unownedDirty: do paths cover a file with uncommitted changes that this agent did not edit.
func (p *parsedCmd) unownedDirty(i int, paths []string) bool {
	if len(paths) == 0 {
		return false
	}
	where := p.repoAt(i)
	dirty := dirtyFiles(where, paths)
	if len(dirty) > 0 && p.owned == nil {
		p.owned = map[string]bool{}
		for _, f := range p.call.edited {
			real, _ := resolve(f)
			p.owned[real] = true
		}
	}
	for _, f := range dirty {
		if !p.owned[f] {
			return true
		}
	}
	return false
}

func (c *cond) eval(p *parsedCmd, i int) bool {
	s := &p.info[i]
	var args []string
	if c.program != nil {
		n := len(c.sub)
		if !c.program[s.prog] || len(s.rest) < n {
			return false
		}
		for k, words := range c.sub {
			if !words[s.rest[k]] {
				return false
			}
		}
		args = s.rest[n:]
		if len(c.Args) > 0 && !hasSeq(c.Args, args, s.loop[s.restAt+n:], 0, false) {
			return false
		}
	}
	if len(c.Words) > 0 && !hasSeq(c.Words, s.head, s.loop[s.headAt:], 0, false) {
		return false
	}
	if len(c.Tokens) > 0 && !hasSeq(c.Tokens, p.segs[i].toks, s.loop, 0, false) {
		return false
	}
	if c.heredoc != nil && !c.heredoc.MatchString(p.here) {
		return false
	}
	if c.op != nil && !c.op[p.segs[i].op] {
		return false
	}
	if c.pipelineEnd != nil && !c.pipelineEnd[p.segs[p.pipelineEnd(i)].op] {
		return false
	}
	if c.Flag != nil && p.call.marked(c.Flag.Set+c.Flag.Unset) != (c.Flag.Set != "") {
		return false
	}
	if c.Path != nil && !p.call.pathOK(c.Path) {
		return false
	}
	if c.content != nil && !p.call.contentOK(c.content) {
		return false
	}
	if c.ref != nil && !c.ref.eval(p, i) {
		return false
	}
	for _, kid := range c.All {
		if !kid.eval(p, i) {
			return false
		}
	}
	if len(c.Any) > 0 && !anyAt(c.Any, p, i) {
		return false
	}
	if c.Not != nil && c.Not.eval(p, i) {
		return false
	}
	if c.Earlier != nil && !c.Earlier.anySeg(p, 0, i) {
		return false
	}
	if c.Later != nil && !c.Later.anySeg(p, p.pipelineEnd(i)+1, len(p.segs)) {
		return false
	}
	if c.Remote != nil && p.hasRemote(i) != *c.Remote {
		return false
	}
	return c.UnownedDirty == nil || p.unownedDirty(i, c.UnownedDirty.pick(args))
}

func anyAt(conds []*cond, p *parsedCmd, i int) bool {
	for _, c := range conds {
		if c.eval(p, i) {
			return true
		}
	}
	return false
}

func (c *cond) anySeg(p *parsedCmd, from, to int) bool {
	for i := from; i < to; i++ {
		if c.eval(p, i) {
			return true
		}
	}
	return false
}

func nestedScripts(p *parsedCmd) []string {
	var out []string
	for _, s := range p.info {
		h := s.head
		if len(h) == 0 || !shells[cmdBase(h[0])] {
			continue
		}
		for k := 1; k < len(h)-1; k++ {
			if flagCRE.MatchString(h[k]) {
				out = append(out, h[k+1])
				break
			}
		}
	}
	return out
}

func hasRule(rows []*rule, r *rule) bool {
	for _, have := range rows {
		if have == r {
			return true
		}
	}
	return false
}

// fireBash appends the rows the command fires, then those its nested scripts fire.
// A deny ends the search: nothing after it can change the answer.
func (t *ruleTable) fireBash(command string, call *ruleCall, depth int, rows []*rule, out *[]*rule) (denied bool) {
	p := t.parse(command, call)
	for _, r := range rows {
		if !hasRule(*out, r) && r.When.anySeg(p, 0, len(p.segs)) {
			*out = append(*out, r)
			if r.Action == "deny" && !call.spoke(r) {
				return true
			}
		}
	}
	if depth < nestingLimit {
		for _, script := range nestedScripts(p) {
			if t.fireBash(script, call, depth+1, rows, out) {
				return true
			}
		}
	}
	return false
}

func (t *ruleTable) denial(command string, ctx denyContext, depth int) *rule {
	if t == nil || len(t.deny) == 0 {
		return nil
	}
	var out []*rule
	t.fireBash(command, &ruleCall{denyContext: ctx, tool: "bash"}, depth, t.deny, &out)
	if len(out) == 0 {
		return nil
	}
	return out[0]
}
