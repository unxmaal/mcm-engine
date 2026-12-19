package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strings"
)

// Rows for every tool and action, session flags, and rows from local files (#300 part 2).

const (
	kindCommand = 1 << iota
	kindFile

	contentCap    = 64 << 10
	flagCap       = 64
	flagsKey      = "rule_flags"
	saidPrefix    = "said:"
	clearedPrefix = "cleared:"
	rulesFileCap  = 1 << 20
)

var flagNameRE = regexp.MustCompile(`^[A-Za-z0-9_.-]+$`)

// toolSpec is one tool name or a list of them, kept as the names joined by commas.
type toolSpec string

func (t *toolSpec) UnmarshalJSON(raw []byte) error {
	var one string
	if json.Unmarshal(raw, &one) == nil {
		*t = toolSpec(one)
		return nil
	}
	var many []string
	if err := json.Unmarshal(raw, &many); err != nil {
		return err
	}
	for _, name := range many {
		if name == "" || strings.Contains(name, ",") {
			return errRule
		}
	}
	*t = toolSpec(strings.Join(many, ","))
	return nil
}

func ruleTool(name string) string { return strings.ToLower(canonicalTool(name)) }

type pathCond struct {
	Under []string `json:"under"`
	Match string   `json:"match"`
	Ext   []string `json:"ext"`
	Base  []string `json:"base"`
	New   *bool    `json:"new"`

	re        *regexp.Regexp
	ext, base map[string]bool
}

type flagCond struct {
	Set   string `json:"set"`
	Unset string `json:"unset"`
}

func (c *cond) compileCall() error {
	if pc := c.Path; pc != nil {
		if len(pc.Under) == 0 && pc.Match == "" && len(pc.Ext) == 0 && len(pc.Base) == 0 && pc.New == nil {
			return errRule
		}
		if pc.Match != "" {
			re, err := regexp.Compile(pc.Match)
			if err != nil {
				return err
			}
			pc.re = re
		}
		if len(pc.Ext) > 0 {
			pc.ext = map[string]bool{}
			for _, e := range pc.Ext {
				pc.ext["."+strings.ToLower(strings.TrimPrefix(e, "."))] = true
			}
		}
		if len(pc.Base) > 0 {
			pc.base = set(pc.Base...)
		}
		c.kinds |= kindFile
	}
	if c.Content != "" {
		re, err := regexp.Compile(c.Content)
		if err != nil {
			return err
		}
		c.content = re
		c.kinds |= kindFile
	}
	if f := c.Flag; f != nil && ((f.Set == "") == (f.Unset == "") || !flagNameRE.MatchString(f.Set+f.Unset)) {
		return errRule
	}
	return nil
}

// row is the rule in raw, or nil when it is not a valid one.
func (rc *ruleCompiler) row(raw json.RawMessage) *rule {
	r := &rule{}
	if strictDecode(raw, r) != nil || r.ID == "" || r.Tool == "" || !ruleActions[r.Action] || rc.compile(r.When) != nil {
		return nil
	}
	r.tools = map[string]bool{}
	for _, name := range strings.Split(string(r.Tool), ",") {
		r.tools[ruleTool(name)] = true
	}
	// A command condition needs a command, a file condition a tool that is not Bash.
	if r.When.kinds&kindCommand != 0 && (len(r.tools) != 1 || !r.tools["bash"]) || r.When.kinds&kindFile != 0 && r.tools["bash"] {
		return nil
	}
	if (r.Action == "mark") != (len(r.Set)+len(r.Clear) > 0) {
		return nil
	}
	for _, name := range append(append([]string{}, r.Set...), r.Clear...) {
		if !flagNameRE.MatchString(name) {
			return nil
		}
	}
	return r
}

// ruleCall is the pending call as conditions see it.
type ruleCall struct {
	denyContext
	tool  string
	input map[string]any
	flags map[string]any
	above map[string]any

	root, lex, real          string
	rootSet, lexSet, realSet bool
	texts                    []string
	textsSet                 bool
}

func newCall(tool string, input, s, above map[string]any, cwd string) *ruleCall {
	c := &ruleCall{denyContext: denyContext{cwd: cwd}, tool: ruleTool(tool), input: input}
	if ef, ok := s["edited_files"].(map[string]any); ok {
		for p := range ef {
			c.edited = append(c.edited, p)
		}
	}
	c.flags, _ = s[flagsKey].(map[string]any)
	c.above = above
	return c
}

// marked reads a mark from the agent's own flags, then from its session's (#395).
func (c *ruleCall) marked(name string) bool {
	if hasFlag(c.flags, name) {
		return true
	}
	return !strings.HasPrefix(name, saidPrefix) && !hasFlag(c.flags, clearedPrefix+name) && hasFlag(c.above, name)
}

// sessionMarks are the main thread's flags when the event is a subagent's, else nothing.
func sessionMarks(state map[string]any, event map[string]any) map[string]any {
	if agentID(event) == "" {
		return nil
	}
	above := map[string]any{}
	if v, ok := event["session_id"]; ok {
		above["session_id"] = v
	}
	main, _ := state[agentKey(above)].(map[string]any)
	flags, _ := main[flagsKey].(map[string]any)
	return flags
}

func (c *ruleCall) spoke(r *rule) bool { return r.Once && hasFlag(c.flags, saidPrefix+r.ID) }

// rulePath is p as an absolute slashed path: ~ expanded, relative paths under base.
func rulePath(p, base string) string {
	p = slashed(expandUser(p))
	if pathSep == '\\' {
		p = msysDrive(p)
	}
	if !shellAbs(p) {
		p = slashed(base) + "/" + p
	}
	return path.Clean(p)
}

func drivePath(p string) bool { return len(p) >= 2 && driveLetter(p[0]) && p[1] == ':' }

// pathUnder: is p the directory dir or inside it. Drive paths compare without case.
func pathUnder(p, dir string) bool {
	if drivePath(p) || drivePath(dir) {
		p, dir = strings.ToLower(p), strings.ToLower(dir)
	}
	dir = strings.TrimRight(dir, "/")
	return p == dir || strings.HasPrefix(p, dir+"/")
}

func realPath(p string) string {
	real, _ := resolve(filepath.FromSlash(p))
	return slashed(real)
}

func (c *ruleCall) projectRoot() string {
	if !c.rootSet {
		c.root, c.rootSet = slashed(findProjectRoot(c.cwd)), true
	}
	return c.root
}

// target is the file the call writes, or "" when it names none.
func (c *ruleCall) target() string {
	if !c.lexSet {
		c.lexSet = true
		if raw, _ := firstTruthy(c.input, "file_path", "path", "notebook_path").(string); raw != "" {
			c.lex = rulePath(raw, c.cwd)
		}
	}
	return c.lex
}

func (c *ruleCall) under(dirs []string) bool {
	lex := c.target()
	abs := make([]string, len(dirs))
	for i, dir := range dirs {
		abs[i] = rulePath(dir, c.projectRoot())
		if pathUnder(lex, abs[i]) {
			return true
		}
	}
	// A link in either path (macOS /tmp) must not hide the match.
	if !c.realSet {
		c.real, c.realSet = realPath(lex), true
	}
	for _, dir := range abs {
		if real := realPath(dir); pathUnder(c.real, dir) || pathUnder(c.real, real) || pathUnder(lex, real) {
			return true
		}
	}
	return false
}

func (c *ruleCall) pathOK(pc *pathCond) bool {
	lex := c.target()
	if lex == "" {
		return false
	}
	if pc.ext != nil && !pc.ext[strings.ToLower(path.Ext(lex))] || pc.base != nil && !pc.base[path.Base(lex)] ||
		pc.re != nil && !pc.re.MatchString(lex) {
		return false
	}
	if len(pc.Under) > 0 && !c.under(pc.Under) {
		return false
	}
	if pc.New != nil {
		_, err := os.Lstat(filepath.FromSlash(lex))
		return (err != nil) == *pc.New
	}
	return true
}

func (c *ruleCall) contentOK(re *regexp.Regexp) bool {
	if !c.textsSet {
		c.textsSet = true
		add := func(v any) {
			if s, ok := v.(string); ok && s != "" {
				if len(s) > contentCap {
					s = s[:contentCap]
				}
				c.texts = append(c.texts, s)
			}
		}
		for _, k := range []string{"content", "new_string", "new_source"} {
			add(c.input[k])
		}
		edits, _ := c.input["edits"].([]any)
		for _, e := range edits {
			if m, ok := e.(map[string]any); ok {
				add(m["new_string"])
			}
		}
	}
	for _, s := range c.texts {
		if re.MatchString(s) {
			return true
		}
	}
	return false
}

func hasFlag(flags map[string]any, name string) bool {
	_, ok := flags[name]
	return ok
}

// setFlag keeps the newest flagCap names.
func setFlag(s map[string]any, name string, now epoch) {
	flags, ok := s[flagsKey].(map[string]any)
	if !ok {
		flags = map[string]any{}
		s[flagsKey] = flags
	}
	flags[name] = now
	for len(flags) > flagCap {
		oldest, at := "", 0.0
		for k, v := range flags {
			if f, _ := asFloat(v); oldest == "" || f < at || f == at && k < oldest {
				oldest, at = k, f
			}
		}
		delete(flags, oldest)
	}
}

// fire lists the rows the call fires, in table order; it stops at the first deny.
func (t *ruleTable) fire(c *ruleCall) []*rule {
	if t == nil {
		return nil
	}
	var rows, out []*rule
	for _, r := range t.rules {
		if r.tools[c.tool] {
			rows = append(rows, r)
		}
	}
	if len(rows) == 0 {
		return nil
	}
	if c.tool == "bash" {
		if cmd := truthyStr(c.input["command"]); cmd != "" {
			t.fireBash(cmd, c, 0, rows, &out)
		}
		return out
	}
	p := &parsedCmd{call: c, segs: []segment{{}}, info: make([]parsedSeg, 1)}
	for _, r := range rows {
		if r.When.eval(p, 0) {
			out = append(out, r)
			if r.Action == "deny" && !c.spoke(r) {
				break
			}
		}
	}
	return out
}

// ruleOutcome is what the fired rows come to: deny over ask over inject, marks unless denied.
type ruleOutcome struct {
	deny, ask *rule
	inject    []*rule
	applied   []*rule
	said      bool
}

func (t *ruleTable) outcome(c *ruleCall, s map[string]any, now epoch) (o ruleOutcome) {
	defer func() {
		if recover() != nil {
			o = ruleOutcome{}
		}
	}()
	var fired []*rule
	for _, r := range t.fire(c) {
		if !c.spoke(r) {
			fired = append(fired, r)
		}
	}
	speak := func(r *rule) {
		o.applied = append(o.applied, r)
		if r.Once {
			setFlag(s, saidPrefix+r.ID, now)
			o.said = true
		}
	}
	for _, r := range fired {
		if r.Action == "deny" {
			o.deny = r
			speak(r)
			return o
		}
	}
	for _, r := range fired {
		switch {
		case r.Action == "mark":
			for _, name := range r.Set {
				setFlag(s, name, now)
			}
			for _, name := range r.Clear {
				if hasFlag(c.above, name) {
					setFlag(s, clearedPrefix+name, now)
				}
			}
			if flags, ok := s[flagsKey].(map[string]any); ok {
				for _, name := range r.Clear {
					delete(flags, name)
				}
				for _, name := range r.Set {
					delete(flags, clearedPrefix+name)
				}
			}
			o.applied = append(o.applied, r)
		case r.Action == "ask" && o.ask == nil:
			o.ask = r
		}
	}
	if o.ask != nil {
		speak(o.ask)
		return o
	}
	for _, r := range fired {
		if r.Action == "inject" {
			o.inject = append(o.inject, r)
			speak(r)
		}
	}
	return o
}

func readRules(path string) []byte {
	st, err := os.Stat(path)
	if err != nil || !st.Mode().IsRegular() || st.Size() > rulesFileCap {
		return nil
	}
	raw, _ := os.ReadFile(path)
	return raw
}

// ruleDocs are the embedded table, the knowledge base's rows (at kbAt), the rows of the project the call is in, then the rows MCM_RULES_FILE names.
func ruleDocs(cwd string) (docs [][]byte, kbAt int) {
	docs, kbAt = [][]byte{embeddedRules}, -1
	if raw := cachedTriggers(cwd); raw != nil {
		kbAt = len(docs)
		docs = append(docs, raw)
	}
	if raw := readRules(filepath.Join(findProjectRoot(cwd), ".claude", "mcm-rules.json")); raw != nil {
		docs = append(docs, raw)
	}
	if name := settingValue("RULES_FILE"); name != "" {
		if raw := readRules(name); raw != nil {
			docs = append(docs, raw)
		}
	}
	return docs, kbAt
}

func tableOf(docs [][]byte, kbAt int) *ruleTable {
	if len(docs) == 1 {
		return defaultRules()
	}
	return loadTables(kbAt, docs)
}

func rulesFor(cwd string) *ruleTable { return tableOf(ruleDocs(cwd)) }

// docsName: does any table spell the tool's name. Parsing is the cost, so it is skipped when none does.
func docsName(docs [][]byte, tool string) bool {
	names := [][]byte{[]byte(`"` + tool + `"`)}
	for alias, canon := range toolAliases {
		if canon == tool {
			names = append(names, []byte(`"`+alias+`"`))
		}
	}
	for _, doc := range docs {
		low := bytes.ToLower(doc)
		for _, name := range names {
			if bytes.Contains(low, name) {
				return true
			}
		}
	}
	return false
}

// tableFor is the table for a call of this tool, or nil when no row can concern it.
func tableFor(tool, cwd string) *ruleTable {
	docs, kbAt := ruleDocs(cwd)
	if !docsName(docs, ruleTool(tool)) {
		return nil
	}
	return tableOf(docs, kbAt)
}

func rulesOutcome(tool string, event, s, above map[string]any, cwd string, now epoch) (o ruleOutcome) {
	defer func() {
		if recover() != nil {
			o = ruleOutcome{}
		}
	}()
	table := tableFor(tool, cwd)
	if table == nil {
		return o
	}
	return table.outcome(newCall(tool, toolInput(event), s, above, cwd), s, now)
}
