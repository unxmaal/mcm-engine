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
	ID      string `json:"id"`
	KB      string `json:"kb"`
	Tool    string `json:"tool"`
	Action  string `json:"action"`
	Reason  string `json:"reason"`
	Instead string `json:"instead"`
	When    *cond  `json:"when"`
}

func (r *rule) message() string {
	return "[mcm-engine] DENIED (" + r.ID + ", " + r.KB + "): " + r.Reason + ". Instead: " + r.Instead + "."
}

type ruleTable struct {
	rules, deny []*rule
	programs    map[string]*program
	checked     map[string]bool
}

var (
	ruleActions = set("deny", "ask", "inject")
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
	if !hasProgram && (len(c.Sub) > 0 || len(c.Args) > 0 || c.UnownedDirty != nil) {
		return errRule
	}
	if !hasProgram && len(c.All) == 0 && len(c.Any) == 0 && c.Not == nil && c.Ref == "" && len(c.Words) == 0 &&
		len(c.Tokens) == 0 && len(c.Op) == 0 && len(c.PipelineEnd) == 0 && c.Later == nil && c.Earlier == nil {
		return errRule
	}
	if c.Ref != "" {
		ref, err := rc.define(c.Ref)
		if err != nil {
			return err
		}
		c.ref = ref
	}
	if hasProgram {
		c.program = set(c.Program...)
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
		}
	}
	for _, kid := range []*cond{c.Not, c.Later, c.Earlier} {
		if kid != nil {
			if err := rc.compile(kid); err != nil {
				return err
			}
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

func loadRules(data []byte) (table *ruleTable) {
	empty := func() *ruleTable {
		return &ruleTable{programs: map[string]*program{}, checked: map[string]bool{}}
	}
	table = empty()
	defer func() {
		if recover() != nil {
			table = empty()
		}
	}()
	var doc struct {
		Programs map[string]json.RawMessage `json:"programs"`
		Define   map[string]json.RawMessage `json:"define"`
		Rules    []json.RawMessage          `json:"rules"`
	}
	if json.Unmarshal(data, &doc) != nil {
		return table
	}
	for name, raw := range doc.Programs {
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
	rc := &ruleCompiler{raw: doc.Define, done: map[string]*cond{}, state: map[string]int{}}
	seen := map[*cond]bool{}
	for _, raw := range doc.Rules {
		r := &rule{}
		if strictDecode(raw, r) != nil || r.ID == "" || r.Tool == "" || !ruleActions[r.Action] || rc.compile(r.When) != nil {
			continue
		}
		table.rules = append(table.rules, r)
		r.When.commandNames(table.checked, seen)
		for name := range shellBuiltins {
			delete(table.checked, name)
		}
		if r.Action == "deny" && normalizeBuiltin(r.Tool) == "bash" {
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
	ctx   denyContext
	segs  []segment
	info  []parsedSeg
	cwds  []string
	owned map[string]bool
}

func (t *ruleTable) parse(command string, ctx denyContext) *parsedCmd {
	segs := segments(denyTokens(command))
	p := &parsedCmd{ctx: ctx, segs: segs, info: make([]parsedSeg, len(segs))}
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

// hasSeq reports whether toks holds a match for each test, in order.
func hasSeq(preds []*tokPred, toks []string, loop []bool, from int, pinned bool) bool {
	for i := from; i < len(toks); i++ {
		if preds[0].ok(toks[i], loop[i]) &&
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
		cwd := p.ctx.cwd
		for k := range p.segs {
			p.cwds[k] = cwd
			if h := p.info[k].head; len(h) >= 2 && h[0] == "cd" {
				cwd, _ = resolve(joinPath(cwd, expandUser(h[1])))
			}
		}
	}
	return p.cwds[i]
}

// unownedDirty: do paths cover a file with uncommitted changes that this agent did not edit.
func (p *parsedCmd) unownedDirty(i int, paths []string) bool {
	if len(paths) == 0 {
		return false
	}
	where := p.cwdAt(i)
	if dir := p.info[i].dir; dir != "" {
		where = joinPath(where, expandUser(dir))
	}
	dirty := dirtyFiles(where, paths)
	if len(dirty) > 0 && p.owned == nil {
		p.owned = map[string]bool{}
		for _, f := range p.ctx.edited {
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
	if c.op != nil && !c.op[p.segs[i].op] {
		return false
	}
	if c.pipelineEnd != nil && !c.pipelineEnd[p.segs[p.pipelineEnd(i)].op] {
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

func (t *ruleTable) denial(command string, ctx denyContext, depth int) *rule {
	if t == nil || len(t.deny) == 0 {
		return nil
	}
	p := t.parse(command, ctx)
	for _, r := range t.deny {
		if r.When.anySeg(p, 0, len(p.segs)) {
			return r
		}
	}
	if depth < nestingLimit {
		for _, script := range nestedScripts(p) {
			if hit := t.denial(script, ctx, depth+1); hit != nil {
				return hit
			}
		}
	}
	return nil
}
