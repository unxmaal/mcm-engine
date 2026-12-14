package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

// Known-bad Bash commands the PreToolUse hook denies (#208, #306).

type segment struct {
	toks []string
	op   string
}

type denyContext struct {
	cwd    string
	edited []string
}

type denyPattern struct {
	id, kb, reason, replacement string
	check                       func([]segment, denyContext) bool
}

func (p *denyPattern) message() string {
	return "[mcm-engine] DENIED (" + p.id + ", " + p.kb + "): " + p.reason + ". Instead: " + p.replacement + "."
}

func set(words ...string) map[string]bool {
	m := make(map[string]bool, len(words))
	for _, w := range words {
		m[w] = true
	}
	return m
}

var (
	shellOps  = set(";", "&&", "||", "|", "|&", "&", "(", ")", "((", "))", ";;")
	wrappers  = set("sudo", "env", "rtk", "time", "nohup", "command", "exec", "nice", "builtin", "caffeinate", "xargs", "!")
	runners   = set("timeout", "uv", "uvx", "poetry", "hatch", "pipenv", "pdm", "stdbuf", "ionice", "doas", "arch", "chrt", "setsid", "unbuffer")
	checked   = set("git", "gh", "launchctl", "pgrep", "pytest", "py.test", "make", "gmake", "tox", "nox", "npm", "yarn", "pnpm", "go", "cargo")
	shells    = set("bash", "sh", "zsh", "dash", "ksh")
	gitGlobal = set("-C", "-c", "--git-dir", "--work-tree", "--namespace")
	loopOpen  = set("while", "until", "for", "select")
	testMake  = set("test", "tests", "check", "ci")
	addAll    = set(".", "./", "--all", "-A", ":/", ":/.")

	assignRE     = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*=`)
	heredocRE    = regexp.MustCompile(`<<-?\s*(?:'([A-Za-z_][\w.-]*)'|"([A-Za-z_][\w.-]*)"|([A-Za-z_][\w.-]*))`)
	fdDupRE      = regexp.MustCompile(`\d*[<>]&(?:\d+|-)`)
	pgrepFRE     = regexp.MustCompile(`\bpgrep\s+(?:-[A-Za-z]+\s+|--\S+\s+)*-[A-Za-z]*f`)
	nAutoRE      = regexp.MustCompile(`(?:^|\s)(?:-n\s*auto|--numprocesses[=\s]auto)\b`)
	flagFRE      = regexp.MustCompile(`^-[A-Za-z]*f[A-Za-z]*$`)
	flagARE      = regexp.MustCompile(`^-[a-zA-Z]*A[a-zA-Z]*$`)
	flagCRE      = regexp.MustCompile(`^-[a-zA-Z]*c[a-zA-Z]*$`)
	fallbackTok  = regexp.MustCompile(`&&|\|\||[;&|()]|[^\s;&|()]+`)
	gitTimeout   = time.Second
	nestingLimit = 3
)

func stripHeredocs(cmd string) string {
	lines := strings.Split(cmd, "\n")
	var out []string
	for i := 0; i < len(lines); {
		line := lines[i]
		out = append(out, line)
		var delims []string
		for _, m := range heredocRE.FindAllStringSubmatch(line, -1) {
			delims = append(delims, m[1]+m[2]+m[3])
		}
		i++
		for _, d := range delims {
			for i < len(lines) && pyStrip(lines[i]) != d {
				i++
			}
			i++
		}
	}
	return strings.Join(out, "\n")
}

func denyTokens(cmd string) []string {
	text := strings.ReplaceAll(stripHeredocs(cmd), "\\\n", " ")
	text = strings.ReplaceAll(text, "\n", " ; ")
	text = strings.ReplaceAll(fdDupRE.ReplaceAllString(text, " "), "&>", ">")
	toks, err := shlexSplit(text, ";&|()", false)
	if err != nil {
		return fallbackTok.FindAllString(text, -1)
	}
	return toks
}

func segments(tokens []string) []segment {
	var segs []segment
	var cur []string
	for _, t := range tokens {
		if shellOps[t] {
			segs = append(segs, segment{cur, t})
			cur = nil
		} else {
			cur = append(cur, t)
		}
	}
	segs = append(segs, segment{cur, ""})
	var out []segment
	for _, s := range segs {
		if len(s.toks) > 0 || s.op == "|" || s.op == "&&" || s.op == "||" {
			out = append(out, s)
		}
	}
	return out
}

// cmdBase is os.path.basename for a command word.
func cmdBase(tok string) string {
	if runtime.GOOS == "windows" {
		tok = strings.ReplaceAll(tok, "\\", "/")
	}
	return pyBasename(tok)
}

// head is the segment from its command word on. Behind a wrapper or a runner the
// command word is the first token naming a command the table checks (#306).
func head(seg []string) []string {
	i, wrapped := 0, -1
loop:
	for i < len(seg) {
		t := seg[i]
		base := cmdBase(t)
		switch {
		case assignRE.MatchString(t):
			i++
		case wrappers[base] || base == "timeout":
			if wrapped < 0 {
				wrapped = i
			}
			i++
			for i < len(seg) && strings.HasPrefix(seg[i], "-") {
				i++
			}
			if base == "timeout" {
				i++
			}
		default:
			if wrapped < 0 && runners[base] {
				wrapped = i
			}
			break loop
		}
	}
	if wrapped >= 0 {
		for j := wrapped + 1; j < len(seg); j++ {
			if checked[cmdBase(seg[j])] {
				return seg[j:]
			}
		}
	}
	if i > len(seg) {
		return nil
	}
	return seg[i:]
}

func gitSub(seg []string) (sub string, args []string, cdir string, hasCdir bool) {
	h := head(seg)
	if len(h) == 0 || cmdBase(h[0]) != "git" {
		return "", nil, "", false
	}
	i := 1
	for i < len(h) && strings.HasPrefix(h[i], "-") {
		if gitGlobal[h[i]] {
			if h[i] == "-C" && i+1 < len(h) {
				cdir, hasCdir = h[i+1], true
			}
			i += 2
		} else {
			i++
		}
	}
	if i >= len(h) {
		return "", nil, cdir, hasCdir
	}
	return h[i], h[i+1:], cdir, hasCdir
}

func isTestRunner(seg []string) bool {
	h := head(seg)
	if len(h) == 0 {
		return false
	}
	for _, t := range h {
		if b := cmdBase(t); b == "pytest" || b == "py.test" {
			return true
		}
	}
	switch cmdBase(h[0]) {
	case "make", "gmake":
		for _, t := range h[1:] {
			if testMake[t] {
				return true
			}
		}
		return false
	case "tox", "nox":
		return true
	case "npm", "yarn", "pnpm", "go", "cargo":
		return len(h) > 1 && h[1] == "test"
	}
	return false
}

func pgrepWaitLoop(segs []segment, _ denyContext) bool {
	var flat []string
	for _, s := range segs {
		flat = append(flat, s.toks...)
		if s.op == "" {
			flat = append(flat, ";")
		} else {
			flat = append(flat, s.op)
		}
	}
	depth := 0
	for i, t := range flat {
		switch {
		case loopOpen[t]:
			depth++
		case t == "done" && depth > 0:
			depth--
		case depth > 0 && t == "pgrep":
			for j := i + 1; j < len(flat) && !shellOps[flat[j]]; j++ {
				if flagFRE.MatchString(flat[j]) {
					return true
				}
			}
		case depth > 0 && pgrepFRE.MatchString(t):
			return true
		}
	}
	return false
}

func gitAddAll(segs []segment, _ denyContext) bool {
	for _, s := range segs {
		sub, args, _, _ := gitSub(s.toks)
		if sub != "add" {
			continue
		}
		for _, a := range args {
			if a == "--" {
				continue
			}
			if addAll[a] || flagARE.MatchString(a) {
				return true
			}
		}
	}
	return false
}

func contains(list []string, want string) bool {
	for _, s := range list {
		if s == want {
			return true
		}
	}
	return false
}

func pipedTestThenCommit(segs []segment, _ denyContext) bool {
	pipefail := false
	for i, s := range segs {
		h := head(s.toks)
		if len(h) > 0 && h[0] == "set" && contains(h, "pipefail") {
			pipefail = true
		}
		if pipefail || s.op != "|" || !isTestRunner(s.toks) {
			continue
		}
		j := i
		for j < len(segs) && (segs[j].op == "|" || segs[j].op == "|&") {
			j++
		}
		if j < len(segs) && segs[j].op == "&&" {
			for _, later := range segs[j+1:] {
				if sub, _, _, _ := gitSub(later.toks); sub == "commit" {
					return true
				}
			}
		}
	}
	return false
}

func launchctlHarness(segs []segment, _ denyContext) bool {
	for _, s := range segs {
		h := head(s.toks)
		if len(h) < 2 || cmdBase(h[0]) != "launchctl" {
			continue
		}
		if h[1] == "disable" || h[1] == "unload" || h[1] == "bootout" {
			for _, t := range h[2:] {
				if strings.Contains(t, "com.unxmaal.localharness") {
					return true
				}
			}
		}
	}
	return false
}

func pytestNAuto(segs []segment, _ denyContext) bool {
	for _, s := range segs {
		for _, t := range s.toks {
			if strings.HasPrefix(t, "PYTEST_ADDOPTS=") && nAutoRE.MatchString(t[len("PYTEST_ADDOPTS="):]) {
				return true
			}
		}
		if !isTestRunner(s.toks) {
			continue
		}
		h := head(s.toks)
		for k, t := range h {
			if (t == "-n" || t == "--numprocesses") && k+1 < len(h) && h[k+1] == "auto" {
				return true
			}
			last := t
			if i := strings.Index(t, "="); i >= 0 {
				last = t[i+1:]
			}
			if t == "-nauto" || t == "--numprocesses=auto" || nAutoRE.MatchString(last) {
				return true
			}
		}
	}
	return false
}

func discardPaths(sub string, args []string) []string {
	switch sub {
	case "checkout":
		for i, a := range args {
			if a == "--" {
				return args[i+1:]
			}
		}
		var out []string
		for _, a := range args {
			if a == "." || a == "./" {
				out = append(out, a)
			}
		}
		return out
	case "restore":
		if (contains(args, "--staged") || contains(args, "-S")) &&
			!contains(args, "--worktree") && !contains(args, "-W") {
			return nil
		}
		var paths []string
		skip := false
		for _, a := range args {
			switch {
			case skip:
				skip = false
			case a == "-s" || a == "--source":
				skip = true
			case a == "--" || strings.HasPrefix(a, "-"):
			default:
				paths = append(paths, a)
			}
		}
		return paths
	}
	return nil
}

func gitOut(dir string, args ...string) (string, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), gitTimeout)
	defer cancel()
	out, err := exec.CommandContext(ctx, "git", append([]string{"-C", dir}, args...)...).Output()
	return string(out), err == nil
}

// dirtyFiles lists tracked files under paths with uncommitted changes. Any git failure yields none.
func dirtyFiles(cwd string, paths []string) []string {
	top, ok := gitOut(cwd, "rev-parse", "--show-toplevel")
	if !ok {
		return nil
	}
	st, ok := gitOut(cwd, append([]string{"status", "--porcelain=v1", "-z", "--"}, paths...)...)
	if !ok {
		return nil
	}
	root := pyStrip(top)
	var out []string
	for _, entry := range strings.Split(st, "\x00") {
		if len(entry) > 3 && entry[:2] != "??" && entry[:2] != "!!" {
			real, _ := resolve(filepath.Join(root, entry[3:]))
			out = append(out, real)
		}
	}
	return out
}

func expandUser(p string) string {
	if p == "~" || strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil {
			return home + p[1:]
		}
	}
	return p
}

func joinPath(base, p string) string {
	if filepath.IsAbs(p) {
		return p
	}
	return filepath.Join(base, p)
}

func discardUnownedChanges(segs []segment, ctx denyContext) bool {
	cwd := ctx.cwd
	owned := map[string]bool{}
	for _, p := range ctx.edited {
		real, _ := resolve(p)
		owned[real] = true
	}
	for _, s := range segs {
		h := head(s.toks)
		if len(h) >= 2 && h[0] == "cd" {
			cwd, _ = resolve(joinPath(cwd, expandUser(h[1])))
			continue
		}
		sub, args, cdir, hasCdir := gitSub(s.toks)
		paths := discardPaths(sub, args)
		if len(paths) == 0 {
			continue
		}
		where := cwd
		if hasCdir && cdir != "" {
			where = joinPath(cwd, expandUser(cdir))
		}
		for _, f := range dirtyFiles(where, paths) {
			if !owned[f] {
				return true
			}
		}
	}
	return false
}

func ghPrMerge(segs []segment, _ denyContext) bool {
	for _, s := range segs {
		h := head(s.toks)
		if len(h) >= 3 && cmdBase(h[0]) == "gh" && h[1] == "pr" && h[2] == "merge" {
			if !contains(h, "--auto") && !contains(h, "--disable-auto") {
				return true
			}
		}
	}
	return false
}

var denyTable = []*denyPattern{
	{"pgrep-wait-loop", "RULE #906",
		"a loop waiting on `pgrep -f` matches its own command line and never exits",
		"wait on a sentinel file, a captured PID (`kill -0 $pid`), or use run_in_background", pgrepWaitLoop},
	{"git-add-all", "NEGATIVE #7, #31, #40",
		"`git add -A` / `git add .` / `git add --all` sweeps in untracked files",
		"stage the named files: `git add path/one path/two`", gitAddAll},
	{"piped-test-then-commit", "NEGATIVE #41",
		"piping tests into another command hides their exit status, so `&& git commit` commits on red",
		"`set -o pipefail` first, or run the tests, check the exit code, then commit", pipedTestThenCommit},
	{"launchctl-localharness", "NEGATIVE #51",
		"`launchctl disable/unload/bootout` of a com.unxmaal.localharness unit takes the harness down behind its own back",
		"use the harness hold/pause verbs", launchctlHarness},
	{"pytest-n-auto", "NEGATIVE #53",
		"`-n auto` starts one worker per core and starves the machine",
		"use `-n 6`", pytestNAuto},
	{"discard-unowned-changes", "NEGATIVE #33, #46, #47",
		"`git checkout -- <file>` / `git restore <file>` would discard uncommitted changes this agent did not make",
		"save them first: `git stash push -m <tag> -- <file>` or `git diff -- <file> > patch`", discardUnownedChanges},
	{"gh-pr-merge", "owner rule",
		"agents never merge pull requests",
		"arm it instead: `gh pr merge <n> --auto --squash`", ghPrMerge},
}

func nestedScripts(segs []segment) []string {
	var out []string
	for _, s := range segs {
		h := head(s.toks)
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

func findDenial(command string, ctx denyContext, depth int) *denyPattern {
	segs := segments(denyTokens(command))
	for _, p := range denyTable {
		if p.check(segs, ctx) {
			return p
		}
	}
	if depth < nestingLimit {
		for _, script := range nestedScripts(segs) {
			if hit := findDenial(script, ctx, depth+1); hit != nil {
				return hit
			}
		}
	}
	return nil
}

func bashDenial(tool string, event, s map[string]any, cwd string) (hit *denyPattern) {
	defer func() {
		if recover() != nil {
			hit = nil
		}
	}()
	if normalizeBuiltin(tool) != "bash" {
		return nil
	}
	cmd := truthyStr(toolInput(event)["command"])
	if cmd == "" {
		return nil
	}
	var edited []string
	if ef, ok := s["edited_files"].(map[string]any); ok {
		for p := range ef {
			edited = append(edited, p)
		}
	}
	return findDenial(cmd, denyContext{cwd: cwd, edited: edited}, 0)
}
