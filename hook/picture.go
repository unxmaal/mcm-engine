package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	picVersion      = 7
	fixesMax        = 5
	testEditsMax    = 4
	shelfMax        = 6
	fixFilesMax     = 6
	fixStoreWindow  = 15
	fixCmdRunes     = 200
	wordsMax        = 24
	askMaxBytes     = 300
	filesMax        = 16
	commandsMax     = 8
	seenMax         = 256
	recentMax       = 8
	pendingMax      = 64
	doneMax         = 128
	failureMaxAge   = 20
	debugWindow     = 6
	backlogMaxBytes = 4 * 1024 * 1024
	picMaxAge       = 30 * 24 * time.Hour
)

type picFailure struct {
	Sig     string   `json:"sig"`
	Progs   []string `json:"progs,omitempty"`
	Targets []string `json:"targets,omitempty"`
	Wide    bool     `json:"wide,omitempty"`
	Text    string   `json:"text"`
	Cmd     string   `json:"cmd,omitempty"`
	Term    string   `json:"term,omitempty"`
	Tests   bool     `json:"tests,omitempty"`
	Lint    bool     `json:"lint,omitempty"`
	At      int64    `json:"at"`
	picTrail
}

// picTrail is what happened to a failure while it was open.
type picTrail struct {
	Opened   int64    `json:"opened,omitempty"`
	Edits    []string `json:"edits,omitempty"`
	Edited   bool     `json:"edited,omitempty"`
	Reported bool     `json:"reported,omitempty"`
	Planned  bool     `json:"planned,omitempty"`
}

// picTestEdit is a test file written and not yet seen to pass (#386).
type picTestEdit struct {
	Path string `json:"path"`
	At   int64  `json:"at"`
}

// picFix is a command that failed and then passed with an edit between (#299).
type picFix struct {
	Sig      string   `json:"sig"`
	Cmd      string   `json:"cmd"`
	Text     string   `json:"text"`
	Term     string   `json:"term,omitempty"`
	Files    []string `json:"files"`
	Opened   int64    `json:"opened"`
	At       int64    `json:"at"`
	Reported bool     `json:"reported,omitempty"`
	Stored   bool     `json:"stored,omitempty"`
}

type picFile struct {
	Path  string `json:"path"`
	Edits int    `json:"edits"`
}

type picCall struct {
	Kind    string   `json:"kind"`
	Sig     string   `json:"sig"`
	Progs   []string `json:"progs,omitempty"`
	Targets []string `json:"targets,omitempty"`
	Wide    bool     `json:"wide,omitempty"`
	KB      bool     `json:"kb,omitempty"`
	Mid     bool     `json:"mid,omitempty"`
	Late    bool     `json:"late,omitempty"`
	Bare    bool     `json:"bare,omitempty"`
	Undo    bool     `json:"undo,omitempty"`
	Leads   []string `json:"leads,omitempty"`
	Log     string   `json:"log,omitempty"`
	Reads   []string `json:"reads,omitempty"`
	Cmd     string   `json:"cmd,omitempty"`
	At      int64    `json:"at"`
}

// picLog is a check whose output went to a file and whose own result showed nothing.
type picLog struct {
	Path string  `json:"path"`
	Call picCall `json:"call"`
}

// picture is what the session looks like right now, read from the transcript (#296).
type picture struct {
	Version  int                `json:"version"`
	Offset   int64              `json:"offset"`
	Ask      string             `json:"ask"`
	Said     string             `json:"said"`
	Words    []string           `json:"words"`
	Broken   bool               `json:"ask_broken"`
	Phase    string             `json:"phase"`
	Calls    int64              `json:"calls"`
	Recent   []string           `json:"recent"`
	Open     []picFailure       `json:"open"`
	Files    []picFile          `json:"files"`
	Commands []string           `json:"commands"`
	Seen     []string           `json:"seen"`
	Pending  map[string]picCall `json:"pending"`
	Done     []string           `json:"done"`
	Fixes    []picFix           `json:"fixes"`
	Logs     []picLog           `json:"logs"`
	Shelf    []picFailure       `json:"shelf"`
	Shown    []picShown         `json:"shown,omitempty"`
	Verdicts []picVerdict       `json:"verdicts,omitempty"`
	Side     bool               `json:"side,omitempty"`
	Tests    []picTestEdit      `json:"test_edits,omitempty"`
	partial  []byte
}

func newPicture() *picture {
	return &picture{Version: picVersion, Phase: "explore", Recent: []string{}, Open: []picFailure{},
		Files: []picFile{}, Commands: []string{}, Seen: []string{}, Pending: map[string]picCall{}, Done: []string{}, Fixes: []picFix{}, Logs: []picLog{}, Shelf: []picFailure{}}
}

var (
	picIDRE     = regexp.MustCompile(`(RULE|NEGATIVE|KNOWLEDGE|ERROR)(?:/[A-Z]+)? #(\d+)`)
	picFailRE   = regexp.MustCompile(`(?m)(?:^|[^\d.])[1-9]\d* (?:failed|errors?)\b|^--- FAIL|^\s*FAIL\b|^FAILED |^Failure!|BUILD FAILED|error TS\d+|^Error: |(?:^|[^\d.])[1-9]\d* failures?\b|\b(?:Failures|Errors): [1-9]|\b(?:rc|RC|exit|EXIT|exit code|exit status)[=:] ?[1-9]|^\s*✖|ℹ fail [1-9]|^not ok\b|^make(?:\[\d+\])?: \*\*\*|^Traceback \(most recent|\bAssertionError\b|^E {2,}\S|^[A-Z]{1,4}\d{3,4} (?:\[\*\] )?[A-Z\x60]|^\s*--> \S+:\d+:\d+|^\S+:\d+:(?:\d+:)? (?:error|[A-Z]+\d{3,4})\b|^error(?:\[\w+\])?:`)
	picPassRE   = regexp.MustCompile(`(?:^|[^\d.])[1-9]\d* (?:passed|passing)\b|\b(?:rc|RC|exit|EXIT|exit code|exit status)[=:] ?0\b|(?i:\bfail(?:ed|ures)?[ :=]+0\b)|(?:^|[^\d.])0 (?:failed|failures|errors)\b|(?:^|[^\d.])[1-9]\d* tests? passed\b|\bAll tests passed|^Success!|BUILD SUCCESSFUL|^ok\s+\S+\s+(?:\(cached\)|[\d.]+s)|^\s*PASS\b|^All checks passed|^Success: no issues|^OK(?: \(.*\))?$`)
	picTestsRE  = regexp.MustCompile(`\d+ (?:passed|passing|failed|failures?)\b|tests? passed\b|Failures: \d|(?:^|\] )FAILED |^--- FAIL|^\s*FAIL\b|✖|ℹ (?:pass|fail) \d|^not ok|^ok\s+\S+\s|^\s*PASS\b|\bpass(?:ed)?[ :=]+\d`)
	picStrongRE = regexp.MustCompile(`\b(?:rc|RC|exit|EXIT|exit code|exit status)[=:] ?\d|^Success!|^Failure!|BUILD (?:SUCCESSFUL|FAILED)`)
	picLeadRE   = regexp.MustCompile(`^[A-Za-z][\w:.-]*$`)
	picLintRE   = regexp.MustCompile(`^[A-Z]{1,4}\d{3,4} (?:\[\*\] )?[A-Z\x60]|^\s*--> \S+:\d+|^\S+:\d+:(?:\d+:)? (?:error|[A-Z]+\d{3,4})\b|Found \d+ errors?|\[lint\]|error TS\d+`)
	picLinterRE = regexp.MustCompile(`ruff|mypy|flake8|pylint|eslint|tsc|lint|check|clippy|vet|^make |^run |\bci$`)
	picNpx      = set("npx", "bunx", "pnpx")
	picUtils    = set("cd", "echo", "printf", "cat", "grep", "egrep", "fgrep", "rg", "tail", "head", "sed", "awk", "cut", "sort", "uniq", "tr", "wc", "ls", "cp", "mv", "rm",
		"mkdir", "touch", "find", "git", "gh", "test", "true", "false", "sleep", "export", "set", "source", "jq", "tee", "diff", "date", "pwd", "which", "for", "done", "fi",
		"case", "esac", "read", "kill", "pkill", "pgrep", "ps", "chmod", "ln", "open", "curl", "wget", "perl", "python", "python3", "node", "sh", "bash", "zsh", "stat", "du", "df",
		"basename", "dirname", "local", "return", "exit", "wait", "trap", "unset", "eval", "type", "less", "file", "xxd", "tar", "ssh", "scp", "rsync", "lsof", "launchctl", "defaults", "sqlite3", "psql", "mysql", "redis-cli")
	picUndoRE     = regexp.MustCompile(`\.bak\b|\.orig\b|\bgit stash\b|\bgit (?:checkout|restore) (?:-q )?(?:-- |\S*[/.]\S)|\b(?:red|mut)\.py\b|(?i:mutat|red.?proof|\b(?:broken|restored|reverted)\b)`)
	picSigpipe    = "Exit code 141"
	picKeywords   = set("do", "then", "else", "elif", "if", "while", "until", "{")
	picRedirectRE = regexp.MustCompile(`(?:[^<>&\d]>>?|\btee(?:\s+-a)?)\s*["']?([^\s"'<>|;&()]+)`)
	picCodeExt    = set(".py", ".go", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".rb", ".rs", ".java", ".kt", ".swift", ".c", ".cc", ".cpp", ".cs", ".php", ".ex", ".exs", ".sh", ".bats", ".lua", ".scala")
	picWriteRE    = regexp.MustCompile(`write_(?:text|bytes)\(|writeFileSync\(|open\([^)\n]*['"][wa]b?['"]`)
	picErrRE      = regexp.MustCompile(`(?i)\b(?:error|failed|refused|denied|not found|no such file|traceback|cannot|fatal|timed out|unreachable)\b`)
	picExitRE     = regexp.MustCompile(`(?m)^Exit code \d+$`)
	picBrokenRE   = regexp.MustCompile(`(?i)\b(?:bug|broken|fail(?:s|ed|ing|ure)?|errors?|crash(?:es|ed|ing)?|not working|doesn'?t work|won'?t|will not|can'?t|cannot|could ?n[o']t|unable to|why (?:is|does|did|are|do)|debug|regression)\b`)
	picScriptRE   = regexp.MustCompile(`\.(?:py|sh|js|ts|rb|pl)$`)
	picShells     = set("bash", "sh", "zsh", "node", "ruby", "perl", "deno", "bun")
	picSpanRE     = regexp.MustCompile(`^[\d.]+[smhd]?$`)
	picAssignRE   = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*=`)
	picSidRE      = regexp.MustCompile(`[^A-Za-z0-9._-]`)

	picRefusals = []string{"Permission for this action", "PreToolUse:", "The user doesn't want to",
		"The server-side auto mode", "<tool_use_error>Blocked", "[Request interrupted"}
	picEditTools = set("Edit", "Write", "NotebookEdit", "MultiEdit")
	picReadTools = set("Read", "Grep", "Glob", "LS", "NotebookRead")
	picKBReads   = set("search", "get_entry", "report_error", "session_start", "get_resume_context", "read_rule",
		"kb_recall", "list_rules", "get_related")
	picValueFlags = set("-k", "-p", "-m", "-n", "-o", "-c", "-W", "-run", "-C", "--extra", "--group", "--with",
		"--rootdir", "--tb", "-count", "-timeout")
	picSuite     = set(".", "./", "./...", "tests", "tests/", "test", "test/")
	picLinters   = set("pytest", "py.test", "tox", "nox", "ruff", "mypy", "flake8", "pylint", "tsc", "eslint", "gofmt", "golangci-lint", "shellcheck", "unittest", "jest", "vitest")
	picBuildSubs = set("test", "vet", "build", "check", "clippy", "lint")
	picMakeGoals = set("test", "tests", "check", "ci", "lint", "build")
	picEngine    = set("hook-contract", "hook-bench", "gauntlet")
	picFileCmds  = set("mv", "cp", "rm", "patch", "tee")
	picAuthors   = set("cat", "echo", "printf")
	picGitEdits  = set("apply", "rebase", "restore", "stash", "reset", "cherry-pick", "mv", "rm", "revert")
	picGitWraps  = set("commit", "push", "tag", "merge")
	picSubbed    = set("git", "gh", "docker", "kubectl", "npm", "yarn", "pnpm", "uv", "make", "go", "cargo", "terraform", "tofu")
	picRunFlags  = set("run", "tool", "exec", "x")
	picPythonRE  = regexp.MustCompile(`^(python[\d.]*|py)$`)
	picRank      = map[string]int{"read": 0, "edit": 1, "test": 2, "wrap": 3}
	picCdRE      = regexp.MustCompile(`^\s*cd\s+\S+\s*(?:&&|;)\s*`)
	picEnvRE     = regexp.MustCompile(`^(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+`)
	picKBRE      = regexp.MustCompile(`^mcp__.*__([a-z_]+)$`)
	picSeenMark  = []byte("[mcm-engine]")
	picUserMark  = []byte(`"user"`)
	picAsstMark  = []byte(`"assistant"`)
	picTrailCut  = 4096
	picHeadCut   = 2048
	picTextBytes = 160
	picCmdBytes  = 80
)

// words is the segment from its command word on, past assignments, wrappers and runners.
func picWords(seg []string) []string {
	i := 0
	for i < len(seg) {
		t := seg[i]
		base := cmdBase(t)
		switch {
		case picAssignRE.MatchString(t), wrappers[base], picKeywords[t]:
			i++
		case picNpx[base], (base == "pnpm" || base == "yarn" || base == "npm") && i+1 < len(seg) && (seg[i+1] == "exec" || seg[i+1] == "dlx"):
			if i++; !picNpx[base] {
				i++
			}
			for i < len(seg) && strings.HasPrefix(seg[i], "-") {
				i++
			}
		case runners[base]:
			i++
			for i < len(seg) && (picRunFlags[seg[i]] || strings.HasPrefix(seg[i], "-") || base == "timeout" && picSpanRE.MatchString(seg[i])) {
				if picValueFlags[seg[i]] {
					i++
				}
				i++
			}
		case picPythonRE.MatchString(base):
			j := i + 1
			for j < len(seg) && strings.HasPrefix(seg[j], "-") && seg[j] != "-m" {
				j++
			}
			if j+1 < len(seg) && seg[j] == "-m" {
				return seg[j+1:]
			}
			return seg[i:]
		default:
			return seg[i:]
		}
	}
	return nil
}

func picSub(w []string) string {
	for _, t := range w[1:] {
		if !strings.HasPrefix(t, "-") {
			return t
		}
	}
	return ""
}

// picSegment sorts one command segment and names it for failure matching.
func picSegment(seg []string) (kind, sig, prog, target string, wide bool) {
	w := picWords(seg)
	if len(w) == 0 || cmdBase(w[0]) == "cd" {
		return "read", "", "", "", false
	}
	base, sub := cmdBase(w[0]), picSub(w)
	script := ""
	if picScriptRE.MatchString(base) {
		script = w[0]
	} else if (picShells[base] || picPythonRE.MatchString(base)) && len(w) > 1 && picScriptRE.MatchString(w[1]) {
		script = w[1]
	}
	if script != "" {
		return "test", "test:run " + script, "run", script, false
	}
	name := base
	if picSubbed[base] && sub != "" {
		name = base + " " + sub
	}
	kind = "read"
	switch {
	case base == "git" && picGitWraps[sub]:
		kind = "wrap"
	case base == "gh" && (sub == "pr" || sub == "release"):
		for _, t := range w[1:] {
			if t == "create" || t == "merge" {
				kind = "wrap"
			}
		}
	case picLinters[base], base == "mcm-engine" && picEngine[sub]:
		kind = "test"
	case (base == "go" || base == "cargo") && picBuildSubs[sub]:
		kind = "test"
	case base == "npm" || base == "yarn" || base == "pnpm":
		for _, t := range w[1:] {
			if picBuildSubs[t] || t == sub && (t == "run" || t == "run-script") {
				kind = "test"
			}
		}
	case base == "terraform" || base == "tofu":
		if sub == "test" || sub == "validate" || sub == "plan" {
			kind = "test"
		} else if sub == "fmt" && !contains(w, "-check") {
			kind = "edit"
		}
	case base == "gradlew" || base == "gradle" || base == "mvn" || base == "mvnw":
		for _, t := range w[1:] {
			if picBuildSubs[t] || t == "verify" {
				kind, name = "test", base+" "+t
			}
		}
	case base == "make" || base == "gmake":
		for _, t := range w[1:] {
			if picMakeGoals[t] {
				kind, name = "test", "make "+t
			}
		}
	case base == "node" && contains(w[1:], "--test"):
		kind, name = "test", "node --test"
	case picFileCmds[base], base == "git" && picGitEdits[sub]:
		kind = "edit"
	case base == "perl":
		for _, t := range w[1:] {
			if !strings.HasPrefix(t, "-") || t == "-e" {
				break
			}
			if strings.Contains(t, "i") {
				kind = "edit"
			}
		}
	case base == "sed":
		for _, t := range w[1:] {
			if strings.HasPrefix(t, "-i") {
				kind = "edit"
			}
		}
	}
	if kind == "read" && picAuthors[base] {
		for i, t := range seg {
			if !strings.HasPrefix(t, ">") || strings.HasPrefix(t, ">&") {
				continue
			}
			target := strings.TrimLeft(t, ">")
			if target == "" && i+1 < len(seg) {
				target = seg[i+1]
			}
			if target != "/dev/null" {
				kind = "edit"
			}
		}
	}
	if kind != "test" {
		return kind, "bash:" + name, "", "", false
	}
	for i := 1; i < len(w); i++ {
		t := w[i]
		if picValueFlags[t] {
			i++
			continue
		}
		if strings.HasPrefix(t, "-") || strings.HasPrefix(t, ">") || t == sub && picSubbed[base] || t == "run" && base == "vitest" ||
			name == base+" "+t {
			continue
		}
		if i > 0 && strings.HasPrefix(w[i-1], ">") {
			continue
		}
		target = t
		break
	}
	if target == "" || picSuite[target] {
		return kind, "test:" + name, name, "", true
	}
	return kind, "test:" + name + " " + target, name, target, false
}

// picBash sorts a command line: each thing it does in order, and the strongest of them with its name.
func picBash(cmd string) (kinds []string, call picCall) {
	call.Kind, call.Bare = "read", true
	testSig, firstEdit, lastEdit, firstTest, lastTest, between, n, placed := "", -1, -1, -1, -1, false, 0, false
	wrote := picWriteRE.MatchString(cmd) && (strings.Contains(cmd, "python") || strings.Contains(cmd, "node"))
	var early []string
	back, firstLead, nLead, betweenL := false, -1, 0, false
	for i, seg := range segments(denyTokens(cmd)) {
		k, sig, prog, target, wide := picSegment(seg.toks)
		if wrote && k == "read" && picInline(seg.toks) {
			k, placed = "edit", true
		}
		if k != "read" && (len(kinds) == 0 || kinds[len(kinds)-1] != k) {
			kinds = append(kinds, k)
		}
		call.Bare = call.Bare && (seg.op == "&&" || seg.op == "")
		switch k {
		case "test":
			call.Progs = append(call.Progs, prog)
			if target != "" {
				call.Targets = append(call.Targets, target)
			}
			call.Wide = call.Wide || wide
			if n++; firstTest < 0 {
				firstTest, testSig = i, sig
			}
			for j, t := range seg.toks {
				if !strings.HasPrefix(t, ">") || strings.HasPrefix(t, ">&") || call.Log != "" {
					continue
				}
				if call.Log = strings.TrimLeft(t, ">"); call.Log == "" && j+1 < len(seg.toks) {
					call.Log = seg.toks[j+1]
				}
				if call.Log == "/dev/null" {
					call.Log = ""
				}
			}
			if lastTest = i; lastEdit > firstTest {
				between = true
			}
		case "edit":
			if lastEdit = i; firstEdit < 0 {
				firstEdit = i
			}
			if w := picWords(seg.toks); len(w) > 2 && picInPlace[cmdBase(w[0])] {
				files := w[len(w)-1:]
				if cmdBase(w[0]) == "cp" || cmdBase(w[0]) == "mv" {
					files = w[1:]
				}
				for _, file := range files {
					if strings.HasPrefix(file, "-") {
						continue
					}
					if firstTest < 0 && firstLead < 0 {
						early = append(early, file)
					} else {
						back = back || contains(early, file)
					}
				}
			}
		case "read":
			if w := picWords(seg.toks); len(w) > 1 && picReaders[cmdBase(w[0])] {
				for _, t := range w[1:] {
					if !strings.HasPrefix(t, "-") && strings.ContainsAny(t, "/.") && len(call.Reads) < 4 {
						call.Reads = append(call.Reads, t)
					}
				}
			}
			if lead := picLead(seg.toks); lead != "" {
				if nLead++; firstLead < 0 {
					firstLead = i
				}
				betweenL = betweenL || lastEdit > firstLead
				if len(call.Leads) < 4 && !contains(call.Leads, lead) {
					call.Leads = append(call.Leads, lead)
				}
			}
		}
		if picRank[k] > picRank[call.Kind] || call.Sig == "" && picRank[k] == picRank[call.Kind] {
			call.Kind, call.Sig = k, sig
		}
	}
	if wrote = wrote && !placed; wrote {
		if call.Kind == "read" {
			call.Kind = "edit"
		}
		has := false
		for _, k := range kinds {
			has = has || k == "edit"
		}
		if !has {
			kinds = append([]string{"edit"}, kinds...)
		}
	}
	if n > 0 {
		call.Sig = testSig
		call.Mid = n > 1 && (between || wrote)
		call.Late = !wrote && firstEdit > lastTest
		call.Undo = back || picUndoRE.MatchString(stripHeredocs(cmd))
	} else if nLead > 0 {
		call.Mid = nLead > 1 && betweenL
		call.Undo = back || picUndoRE.MatchString(stripHeredocs(cmd))
	}
	if len(kinds) == 0 {
		kinds = []string{"read"}
	}
	return kinds, call
}

// picInline is an interpreter given its program on the command line or on stdin.
func picInline(seg []string) bool {
	w := picWords(seg)
	if len(w) == 0 || !picPythonRE.MatchString(cmdBase(w[0])) && cmdBase(w[0]) != "node" {
		return false
	}
	for i, t := range w[1:] {
		if strings.HasPrefix(t, "<<") || (t == "-c" || t == "-e") && i+2 < len(w) && picWriteRE.MatchString(w[i+2]) {
			return true
		}
	}
	return false
}

var (
	picInPlace = set("sed", "perl", "cp", "mv")
	picReaders = set("grep", "egrep", "rg", "tail", "head", "cat", "sed", "awk", "less")
	picNoOut   = "(Bash completed with no output)"
)

// picLead names a command the picture does not know, for matching if its result turns out to be a check's.
func picLead(seg []string) string {
	w := picWords(seg)
	if len(w) == 0 {
		return ""
	}
	base := cmdBase(w[0])
	if picUtils[base] || !picLeadRE.MatchString(base) {
		return ""
	}
	if sub := picSub(w); picLeadRE.MatchString(sub) {
		return base + " " + sub
	}
	return base
}

func bashKind(cmd string) string {
	_, call := picBash(cmd)
	return call.Kind
}

func cutRunes(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

func picCommandHead(cmd string) string {
	line := cmd
	if i := strings.IndexByte(line, '\n'); i >= 0 {
		line = line[:i]
	}
	line = picEnvRE.ReplaceAllString(picCdRE.ReplaceAllString(line, ""), "")
	return cutRunes(pyStrip(line), picCmdBytes)
}

func picResultText(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	var b strings.Builder
	if list, ok := v.([]any); ok {
		for _, item := range list {
			if s, ok := dict(item)["text"].(string); ok {
				b.WriteString(s)
				b.WriteByte('\n')
			}
		}
	}
	return b.String()
}

func (p *picture) touch(path string, edit bool) {
	if path == "" {
		return
	}
	f := picFile{Path: path}
	for i, old := range p.Files {
		if old.Path == path {
			f = old
			p.Files = append(p.Files[:i], p.Files[i+1:]...)
			break
		}
	}
	if edit {
		f.Edits++
	}
	p.Files = append([]picFile{f}, p.Files...)
	if len(p.Files) > filesMax {
		p.Files = p.Files[:filesMax]
	}
}

func (p *picture) see(text string) {
	for _, m := range picIDRE.FindAllStringSubmatch(text, -1) {
		id := strings.ToLower(m[1]) + ":" + m[2]
		known := false
		for _, s := range p.Seen {
			if s == id {
				known = true
				break
			}
		}
		if !known {
			p.Seen = append(p.Seen, id)
		}
	}
	if len(p.Seen) > seenMax {
		p.Seen = p.Seen[len(p.Seen)-seenMax:]
	}
}

// note keeps the words of recent calls, newest first.
func (p *picture) note(words ...string) {
	for i := len(words) - 1; i >= 0; i-- {
		w := pyStrip(words[i])
		if w == "" {
			continue
		}
		kept := []string{w}
		for _, old := range p.Words {
			if !strings.EqualFold(old, w) {
				kept = append(kept, old)
			}
		}
		p.Words = kept
	}
	if len(p.Words) > wordsMax {
		p.Words = p.Words[:wordsMax]
	}
}

func nameLike(w string) bool {
	return runeLen(w) >= 4 && (strings.Contains(strings.Trim(w, "_"), "_") || camelRE.MatchString(w)) && usable(w)
}

// callWords are what a call was about: a store query whole, the names in a pattern or an edit.
func callWords(name, suffix string, input map[string]any) []string {
	var out []string
	names := func(text string, max int) {
		n := 0
		for _, w := range wordRE.FindAllString(text, -1) {
			if n < max && nameLike(w) && !contains(out, w) {
				out = append(out, w)
				n++
			}
		}
	}
	switch {
	case suffix != name && suffix == "search":
		if q := strings.Fields(truthyStr(input["query"])); len(q) > 0 && len(q) <= 3 {
			out = append(out, strings.Join(q, " "))
		}
	case name == "Grep":
		pattern := truthyStr(input["pattern"])
		if names(pattern, 3); len(out) == 0 && lessonWordRE.MatchString(pattern) && runeLen(pattern) >= 4 {
			out = append(out, pattern)
		}
	case picEditTools[name]:
		names(truthyStr(input["old_string"])+" "+truthyStr(input["new_string"]), 4)
	case name == "Bash":
		cmd := truthyStr(input["command"])
		texts := searchPatterns(cmd)
		for _, a := range argRE.FindAllString(runLine(cmd), -1) {
			if !strings.HasPrefix(a, "-") {
				texts = append(texts, a)
			}
		}
		for _, w := range wordRE.FindAllString(strings.Join(texts, " "), -1) {
			if len(out) < 3 && nameLike(w) && w != strings.ToUpper(w) && !contains(out, w) {
				out = append(out, w)
			}
		}
	}
	return out
}

var picSearchers = set("grep", "egrep", "fgrep", "rg", "ag", "ack")

// searchPatterns are the patterns a command gives grep and its kin: the Bash spelling of a Grep call (#353).
func searchPatterns(cmd string) []string {
	var out []string
	for _, seg := range segments(denyTokens(cmd)) {
		w := picWords(seg.toks)
		if len(w) > 1 && cmdBase(w[0]) == "git" && w[1] == "grep" {
			w = w[1:]
		}
		if len(w) == 0 || !picSearchers[cmdBase(w[0])] {
			continue
		}
		for _, a := range w[1:] {
			if !strings.HasPrefix(a, "-") {
				out = append(out, a)
				break
			}
		}
	}
	return out
}

func (p *picture) toolUse(b map[string]any) {
	id, _ := b["id"].(string)
	if id == "" {
		return
	}
	for _, d := range p.Done {
		if d == id {
			return
		}
	}
	if _, waiting := p.Pending[id]; waiting {
		return
	}
	name, _ := b["name"].(string)
	input := dict(b["input"])
	p.Calls++
	call := picCall{Kind: "other"}
	var kinds []string
	path, _ := input["file_path"].(string)
	suffix := name
	if m := picKBRE.FindStringSubmatch(name); m != nil {
		suffix = m[1]
	}
	switch {
	case name == "Bash":
		cmd, _ := input["command"].(string)
		kinds, call = picBash(cmd)
		call.Cmd = cutRunes(pyStrip(cmd), fixCmdRunes)
		for _, m := range picRedirectRE.FindAllStringSubmatch(commandLine(cmd), -1) {
			p.testEdit(m[1])
		}
		for _, k := range kinds {
			if k == "edit" && !call.Late {
				p.edited("")
			}
		}
		if head := picCommandHead(cmd); head != "" && (len(p.Commands) == 0 || p.Commands[0] != head) {
			p.Commands = append([]string{head}, p.Commands...)
			if len(p.Commands) > commandsMax {
				p.Commands = p.Commands[:commandsMax]
			}
		}
	case picEditTools[name]:
		if path == "" {
			path, _ = input["notebook_path"].(string)
		}
		call.Kind, call.Sig = "edit", "edit:"+path
		p.touch(path, true)
		p.edited(path)
		p.testEdit(path)
	case picReadTools[name]:
		call.Kind = "read"
		p.touch(path, false)
	case suffix == "session_handoff":
		call.Kind = "wrap"
	case suffix != name:
		call.KB = picKBReads[suffix]
		p.kbWrite(suffix)
	}
	p.note(callWords(name, suffix, input)...)
	p.fbCall(id, suffix, input)
	call.At = p.Calls
	if kinds == nil && call.Kind != "other" {
		kinds = []string{call.Kind}
	}
	p.Recent = append(p.Recent, kinds...)
	if len(p.Recent) > recentMax {
		p.Recent = p.Recent[len(p.Recent)-recentMax:]
	}
	if len(p.Pending) >= pendingMax {
		oldest, at := "", int64(0)
		for k, c := range p.Pending {
			if oldest == "" || c.At < at {
				oldest, at = k, c.At
			}
		}
		delete(p.Pending, oldest)
	}
	p.Pending[id] = call
}

func (p *picture) toolResult(b map[string]any) {
	id, _ := b["tool_use_id"].(string)
	p.fbResult(id, truthy(b["is_error"]))
	call, ok := p.Pending[id]
	if !ok {
		return
	}
	delete(p.Pending, id)
	p.Done = append(p.Done, id)
	if len(p.Done) > doneMax {
		p.Done = p.Done[len(p.Done)-doneMax:]
	}
	text := picResultText(b["content"])
	if call.KB {
		p.see(text)
	}
	if call.Sig == "" {
		return
	}
	isErr, check := truthy(b["is_error"]), len(call.Progs) > 0
	if isErr {
		for _, r := range picRefusals {
			if strings.HasPrefix(pyLstrip(text), r) {
				return
			}
		}
	}
	scan := text
	if len(scan) > picHeadCut+picTrailCut {
		scan = scan[:picHeadCut] + "\n" + scan[len(scan)-picTrailCut:]
	}
	shown := pyStrip(scan)
	failed, passed, known, inCall, tests, passTests, failTests, clean, marked := false, false, true, false, false, false, false, false, false
	unshown, failLint, linter, rcPass := false, false, false, false
	var marks []picMark
	if !check && len(call.Reads) > 0 {
		for i, l := range p.Logs {
			if contains(call.Reads, l.Path) && len(picMarks(scan)) > 0 {
				at := call.At
				call, check = l.Call, true
				call.At, call.Mid, call.Late, call.Bare, call.Log = at, false, false, false, ""
				p.Logs = append(p.Logs[:i], p.Logs[i+1:]...)
				break
			}
		}
	}
	if check {
		marks = picMarks(scan)
	} else if len(call.Leads) > 0 {
		for _, m := range picMarks(scan) {
			if m.strong {
				marks = append(marks, m)
			}
		}
		if check = len(marks) > 0; check {
			call.Progs, call.Sig = call.Leads, "test:"+call.Leads[0]
		}
	}
	if !check {
		failed = isErr && (call.Kind != "read" || picErrRE.MatchString(picExitRE.ReplaceAllString(scan, "")))
	} else if len(marks) == 0 {
		failed = isErr
		empty := shown == "" || shown == picNoOut
		passed = !isErr && !call.Undo && call.Bare && (empty || !picErrRE.MatchString(scan))
		unshown = passed && !empty
		known = failed || passed
	} else {
		first, last := -1, marks[len(marks)-1]
		for i, m := range marks {
			if tests = tests || m.tests; m.fail && first < 0 {
				first = i
			}
			passTests = passTests || first < 0 && m.tests
			failTests, failLint = failTests || m.fail && m.tests, failLint || m.lint
			rcPass = rcPass || !m.fail && m.strong && !m.tests
		}
		clean, marked = first < 0, true
		failed = last.fail || isErr && !strings.HasPrefix(pyLstrip(text), picSigpipe)
		passed = !call.Undo && (first != 0 || !failed)
		inCall = first >= 0 && !failed && call.Mid && !call.Undo
		if first >= 0 {
			shown = pyStrip(scan[marks[first].at:])
		}
		if call.Undo {
			failed, passed, inCall = false, false, false
		}
		known = failed || passed
	}
	if check && call.Log != "" {
		for i, l := range p.Logs {
			if l.Path == call.Log {
				p.Logs = append(p.Logs[:i], p.Logs[i+1:]...)
				break
			}
		}
		if !known {
			if p.Logs = append(p.Logs, picLog{call.Log, call}); len(p.Logs) > 4 {
				p.Logs = p.Logs[1:]
			}
		}
	}
	for _, prog := range call.Progs {
		linter = linter || picLinterRE.MatchString(prog)
	}
	trail, closed, carried := picTrail{Opened: call.At}, false, false
	sift := func(list []picFailure, shelved bool) []picFailure {
		kept := list[:0]
		for _, f := range list {
			same := f.Sig == call.Sig || check && len(f.Progs) > 0 && (call.Wide && f.Tests && tests ||
				overlap(f.Progs, call.Progs) && (call.Wide || f.Wide || overlap(f.Targets, call.Targets) || len(f.Targets)+len(call.Targets) == 0))
			ok := passed && (!marked || f.Tests && passTests && !failTests || clean && (!f.Tests || rcPass && f.Sig == call.Sig)) && (linter || !f.Lint || f.Sig == call.Sig)
			if !same || !known || !ok && !failed && (check || shelved) {
				kept = append(kept, f)
				continue
			}
			if f.Opened < trail.Opened {
				trail.Opened = f.Opened
			}
			trail.Edited, trail.Reported, carried = trail.Edited || f.Edited, trail.Reported || f.Reported, carried || f.Tests
			trail.Planned = trail.Planned || f.Planned
			for _, e := range f.Edits {
				trail.Edits = addFile(trail.Edits, e)
			}
			if closed = closed || ok; ok && f.Edited && !unshown && !f.Planned {
				inCall = false
				p.fixed(picFix{Sig: f.Sig, Cmd: firstOf(f.Cmd, call.Cmd), Text: f.Text, Term: f.Term, Files: f.Edits,
					Opened: f.Opened, At: call.At, Reported: f.Reported})
			}
		}
		return kept
	}
	p.Open, p.Shelf = sift(p.Open, false), sift(p.Shelf, true)
	if inCall {
		term, _ := failureTerm(scan, "Bash")
		p.fixed(picFix{Sig: call.Sig, Cmd: call.Cmd, Text: cutRunes(shown, picTextBytes), Term: term, Files: []string{},
			Opened: call.At, At: call.At})
	}
	if closed {
		trail = picTrail{Opened: call.At}
	}
	if passed && passTests && !failTests {
		p.Tests = nil
	}
	if failed {
		term, _ := failureTerm(scan, "Bash")
		trail.Planned = trail.Planned || failTests && p.plannedRed(call)
		p.Open = append(p.Open, picFailure{Sig: call.Sig, Progs: call.Progs, Targets: call.Targets, Wide: call.Wide, Cmd: call.Cmd,
			Text: cutRunes(shown, picTextBytes), Term: term, Tests: failTests, Lint: failLint && !failTests && !(carried && !closed), At: call.At, picTrail: trail})
	} else if call.Kind == "wrap" && !isErr {
		if p.Shelf = append(p.Shelf, p.Open...); len(p.Shelf) > shelfMax {
			p.Shelf = p.Shelf[len(p.Shelf)-shelfMax:]
		}
		p.Open = p.Open[:0]
	}
	if call.Late {
		p.edited("")
	}
}

// testFile says whether path is named as a test's source file.
func testFile(path string) bool {
	base := strings.ToLower(path[strings.LastIndexAny(path, `/\\`)+1:])
	dot := strings.LastIndex(base, ".")
	if dot <= 0 || !picCodeExt[base[dot:]] {
		return false
	}
	stem := base[:strings.Index(base, ".")]
	return strings.HasPrefix(stem, "test_") || strings.HasSuffix(stem, "_test") || strings.HasSuffix(stem, "_spec") ||
		strings.Contains(base, ".test.") || strings.Contains(base, ".spec.")
}

func (p *picture) testEdit(path string) {
	if !testFile(path) {
		return
	}
	if p.Tests = append(p.Tests, picTestEdit{slashed(path), p.Calls}); len(p.Tests) > testEditsMax {
		p.Tests = p.Tests[1:]
	}
}

// plannedRed says whether this failing test run follows a test file written for it.
func (p *picture) plannedRed(call picCall) bool {
	for _, e := range p.Tests {
		if call.At-e.At > failureMaxAge {
			continue
		}
		if call.Wide || len(call.Targets) == 0 {
			return true
		}
		for _, t := range call.Targets {
			if i := strings.Index(t, "::"); i >= 0 {
				t = t[:i]
			}
			t = strings.Trim(strings.TrimSuffix(strings.TrimPrefix(slashed(t), "./"), "..."), "/")
			if t == "" || t == "." || strings.Contains(e.Path, t) || strings.Contains(t, e.Path[strings.LastIndex(e.Path, "/")+1:]) {
				return true
			}
		}
	}
	return false
}

func firstOf(a, b string) string {
	if a != "" {
		return a
	}
	return b
}

func (p *picture) fixed(f picFix) {
	if p.Fixes = append(p.Fixes, f); len(p.Fixes) > fixesMax {
		p.Fixes = p.Fixes[len(p.Fixes)-fixesMax:]
	}
}

type picMark struct {
	fail, tests, strong, lint bool
	at                        int
}

// picMarks are the lines of a result that show a check failing or passing, in order.
func picMarks(scan string) []picMark {
	var out []picMark
	for pos := 0; pos < len(scan); {
		end := strings.IndexByte(scan[pos:], '\n')
		if end < 0 {
			end = len(scan) - pos
		}
		if line := scan[pos : pos+end]; line != "" {
			if fail := picFailRE.MatchString(line); fail || picPassRE.MatchString(line) {
				tests := picTestsRE.MatchString(line)
				out = append(out, picMark{fail, tests, tests || picStrongRE.MatchString(line), fail && picLintRE.MatchString(line), pos})
			}
		}
		pos += end + 1
	}
	return out
}

func picAsk(rec map[string]any, content any) (string, bool) {
	if truthy(rec["isMeta"]) || truthy(rec["isCompactSummary"]) || rec["toolUseResult"] != nil {
		return "", false
	}
	text, ok := content.(string)
	if !ok {
		list, _ := content.([]any)
		var parts []string
		for _, item := range list {
			b := dict(item)
			switch b["type"] {
			case "tool_result":
				return "", false
			case "text":
				if s, ok := b["text"].(string); ok {
					parts = append(parts, s)
				}
			}
		}
		text = strings.Join(parts, "\n")
	}
	text = pyStrip(text)
	if text == "" || strings.HasPrefix(text, "<") || strings.HasPrefix(text, "[Request interrupted") {
		return "", false
	}
	return cutRunes(text, askMaxBytes), true
}

func (p *picture) record(line []byte) {
	if !bytes.Contains(line, picUserMark) && !bytes.Contains(line, picAsstMark) && !bytes.Contains(line, picSeenMark) {
		return
	}
	v, err := decodeJSON(line)
	if err != nil {
		return
	}
	rec, ok := v.(map[string]any)
	if !ok || (truthy(rec["isSidechain"]) && !p.Side) {
		return
	}
	if att := dict(rec["attachment"]); att != nil {
		if att["type"] == "hook_additional_context" {
			if feedbackMode() != "off" {
				p.fbShown(rec, att)
			}
			if text := picResultText(att["content"]); text != "" {
				p.see(text)
			} else if list, ok := att["content"].([]any); ok {
				for _, item := range list {
					if s, ok := item.(string); ok && strings.Contains(s, "[mcm-engine]") {
						p.see(s)
					}
				}
			}
		}
		return
	}
	content := dict(rec["message"])["content"]
	if rec["type"] == "user" {
		if ask, ok := picAsk(rec, content); ok {
			p.Ask, p.Recent, p.Broken = ask, []string{}, picBrokenRE.MatchString(ask)
		}
	}
	list, _ := content.([]any)
	for _, item := range list {
		b := dict(item)
		switch b["type"] {
		case "text":
			if text, _ := b["text"].(string); rec["type"] == "assistant" && pyStrip(text) != "" {
				p.Said = cutRunes(pyStrip(text), askMaxBytes)
			}
		case "tool_use":
			if rec["type"] == "assistant" {
				p.toolUse(b)
			}
		case "tool_result":
			p.toolResult(b)
		}
	}
}

func overlap(a, b []string) bool {
	for _, x := range a {
		for _, y := range b {
			if x == y {
				return true
			}
		}
	}
	return false
}

func addFile(list []string, path string) []string {
	for _, x := range list {
		if x == path {
			return list
		}
	}
	if path == "" || len(list) >= fixFilesMax {
		return list
	}
	return append(list, path)
}

// edited marks every open command failure as having had an edit since it opened.
func (p *picture) edited(path string) {
	for _, list := range [][]picFailure{p.Open, p.Shelf} {
		for i := range list {
			if !strings.HasPrefix(list[i].Sig, "edit:") {
				list[i].Edited = true
				list[i].Edits = addFile(list[i].Edits, path)
			}
		}
	}
}

var picKBStores = set("add_rule", "add_knowledge", "add_negative", "promote_to_rule", "record_decision")

// kbWrite credits a store call to the fixes just made, and an error report to the failures still open.
func (p *picture) kbWrite(tool string) {
	if tool == "report_error" {
		for i := range p.Open {
			p.Open[i].Reported = true
		}
	}
	if picKBStores[tool] {
		for i := range p.Fixes {
			if p.Calls-p.Fixes[i].At <= fixStoreWindow {
				p.Fixes[i].Stored = true
			}
		}
	}
}

func (p *picture) settle() {
	kept := p.Open[:0]
	recent := false
	for _, f := range p.Open {
		if p.Calls-f.At >= failureMaxAge {
			continue
		}
		kept = append(kept, f)
		if p.Calls-f.At < debugWindow && !strings.HasPrefix(f.Sig, "edit:") {
			recent = true
		}
	}
	p.Open = kept
	for len(p.Shelf) > 0 && p.Calls-p.Shelf[0].At >= failureMaxAge {
		p.Shelf = p.Shelf[1:]
	}
	for len(p.Logs) > 0 && p.Calls-p.Logs[0].Call.At >= failureMaxAge {
		p.Logs = p.Logs[1:]
	}
	p.Phase = "explore"
	if len(p.Recent) == 0 {
		return
	}
	if p.Recent[len(p.Recent)-1] == "wrap" {
		p.Phase = "wrap-up"
		return
	}
	if recent {
		p.Phase = "debug"
		return
	}
	switch p.Recent[len(p.Recent)-1] {
	case "test":
		p.Phase = "verify"
	case "edit":
		p.Phase = "edit"
	default:
		if p.Broken {
			p.Phase = "debug"
		}
	}
}

// feed reads whole lines from chunk and keeps a trailing piece for the next call.
func (p *picture) feed(chunk []byte) {
	buf := append(p.partial, chunk...)
	for {
		i := bytes.IndexByte(buf, '\n')
		if i < 0 {
			break
		}
		if line := bytes.TrimSpace(buf[:i]); len(line) > 0 {
			p.record(line)
		}
		buf = buf[i+1:]
	}
	p.partial = append([]byte(nil), buf...)
	p.settle()
}

func loadPicture(cache string) *picture {
	raw, err := os.ReadFile(cache)
	if err != nil {
		return newPicture()
	}
	p := newPicture()
	if json.Unmarshal(raw, p) != nil || p.Version != picVersion || p.Offset < 0 || p.Pending == nil {
		return newPicture()
	}
	return p
}

func savePicture(cache string, p *picture) {
	raw, err := json.Marshal(p)
	if err != nil || os.MkdirAll(filepath.Dir(cache), 0o755) != nil {
		return
	}
	_, statErr := os.Stat(cache)
	tmp, err := os.CreateTemp(filepath.Dir(cache), filepath.Base(cache)+".*.tmp")
	if err != nil {
		return
	}
	_, werr := tmp.Write(raw)
	if cerr := tmp.Close(); werr != nil || cerr != nil || os.Rename(tmp.Name(), cache) != nil {
		os.Remove(tmp.Name())
		return
	}
	if statErr != nil {
		prunePictures(filepath.Dir(cache))
	}
}

func prunePictures(dir string) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	for _, e := range entries {
		if info, err := e.Info(); err == nil && !e.IsDir() && time.Since(info.ModTime()) > picMaxAge {
			os.Remove(filepath.Join(dir, e.Name()))
		}
	}
}

// updatePicture brings the cached picture up to the transcript's end, reading only what is new.
func updatePicture(transcript, cache string) *picture {
	return updatePictureAs(transcript, cache, false)
}

// updatePictureAs with side reads a subagent's own transcript, whose records are all sidechain.
func updatePictureAs(transcript, cache string, side bool) *picture {
	f, err := os.Open(transcript)
	if err != nil {
		return nil
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil
	}
	size := info.Size()
	p := loadPicture(cache)
	if p.Offset > size {
		p = newPicture()
	}
	if size == p.Offset {
		return p
	}
	skipLine := false
	if size-p.Offset > backlogMaxBytes {
		p = newPicture()
		p.Offset = size - backlogMaxBytes
		skipLine = true
	}
	if _, err := f.Seek(p.Offset, io.SeekStart); err != nil {
		return nil
	}
	data, err := io.ReadAll(io.LimitReader(f, size-p.Offset))
	if err != nil {
		return nil
	}
	read := int64(len(data))
	if skipLine {
		i := bytes.IndexByte(data, '\n')
		if i < 0 {
			return p
		}
		data = data[i+1:]
	}
	p.partial = nil
	p.Side = side
	p.feed(data)
	p.Offset += read - int64(len(p.partial))
	p.partial = nil
	savePicture(cache, p)
	return p
}

func picturePath(cwd, session string) string {
	return homeFile(cwd, "mcm-picture", picSidRE.ReplaceAllString(session, "_")+".json")
}

func runPicture(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	cwd, ok := eventCwd(event)
	transcript, _ := event["transcript_path"].(string)
	session, _ := sessionIDOf(event).(string)
	if !ok || transcript == "" || session == "" {
		return 0
	}
	updatePicture(transcript, picturePath(cwd, session))
	return 0
}

// debugPicture prints the picture of a transcript's first `upto` bytes, with no cache.
func debugPicture(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	transcript, _ := event["transcript_path"].(string)
	f, err := os.Open(transcript)
	if err != nil {
		return 0
	}
	defer f.Close()
	var src io.Reader = f
	if upto, ok := asInt(event["upto"]); ok && upto >= 0 {
		src = io.LimitReader(f, upto)
	}
	p := newPicture()
	buf := make([]byte, 1<<20)
	for {
		n, err := src.Read(buf)
		if n > 0 {
			p.feed(buf[:n])
			p.Offset += int64(n)
		}
		if err != nil {
			break
		}
	}
	p.Offset -= int64(len(p.partial))
	out, err := json.Marshal(p)
	if err != nil {
		return 0
	}
	os.Stdout.Write(append(out, '\n'))
	return 0
}

// debugKind prints how a Bash command is sorted.
func debugKind(raw []byte) int {
	event, ok := readEvent(raw)
	if !ok {
		return 0
	}
	var out []any
	list, _ := event["commands"].([]any)
	for _, c := range list {
		cmd, _ := c.(string)
		kinds, call := picBash(cmd)
		out = append(out, []any{call.Kind, call.Sig, call.Wide, kinds})
	}
	b, _ := json.Marshal(out)
	os.Stdout.Write(append(b, '\n'))
	return 0
}
