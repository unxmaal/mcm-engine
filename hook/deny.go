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

func set(words ...string) map[string]bool {
	m := make(map[string]bool, len(words))
	for _, w := range words {
		m[w] = true
	}
	return m
}

var (
	shellOps = set(";", "&&", "||", "|", "|&", "&", "(", ")", "()", "((", "))", ";;")
	wrappers = set("sudo", "env", "rtk", "time", "nohup", "command", "exec", "nice", "builtin", "caffeinate", "xargs", "!")
	runners  = set("timeout", "uv", "uvx", "poetry", "hatch", "pipenv", "pdm", "stdbuf", "ionice", "doas", "arch", "chrt", "setsid", "unbuffer")
	shells   = set("bash", "sh", "zsh", "dash", "ksh")
	loopOpen = set("while", "until", "for", "select")
	// A segment may open with one of these before its command word; the word after it is the command.
	keywords = set("do", "then", "else", "elif", "if", "while", "until", "{")
	// A wrapper cannot run a builtin, so head never looks for one behind it.
	shellBuiltins = set("set", "cd", "export", "unset", "source", ".", "eval", "alias", "shopt", "trap", "ulimit", "umask")

	assignRE     = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*=`)
	heredocRE    = regexp.MustCompile(`<<-?\s*(?:'([A-Za-z_][\w.-]*)'|"([A-Za-z_][\w.-]*)"|([A-Za-z_][\w.-]*))`)
	fdDupRE      = regexp.MustCompile(`\d*[<>]&(?:\d+|-)`)
	flagCRE      = regexp.MustCompile(`^-[a-zA-Z]*c[a-zA-Z]*$`)
	fallbackTok  = regexp.MustCompile(`&&|\|\||[;&|()]|[^\s;&|()]+`)
	gitTimeout   = time.Second
	nestingLimit = 3
)

func stripHeredocs(cmd string) string {
	kept, _ := splitHeredocs(cmd)
	return kept
}

func heredocBodies(cmd string) string {
	if !strings.Contains(cmd, "<<") {
		return ""
	}
	_, bodies := splitHeredocs(cmd)
	return bodies
}

func splitHeredocs(cmd string) (kept, bodies string) {
	lines := strings.Split(cmd, "\n")
	var out, in []string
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
				in = append(in, lines[i])
				i++
			}
			i++
		}
	}
	return strings.Join(out, "\n"), strings.Join(in, "\n")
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
func head(seg []string, checked map[string]bool) []string {
	i, wrapped := 0, -1
loop:
	for i < len(seg) {
		t := seg[i]
		base := cmdBase(t)
		switch {
		case wrapped < 0 && keywords[t]:
			i++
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

func contains(list []string, want string) bool {
	for _, s := range list {
		if s == want {
			return true
		}
	}
	return false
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

func driveLetter(c byte) bool { return c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' }

// shellAbs: a leading slash is absolute in a shell on every OS, and so is a drive path.
func shellAbs(p string) bool {
	if strings.HasPrefix(p, "/") || strings.HasPrefix(p, `\`) {
		return true
	}
	return len(p) >= 3 && driveLetter(p[0]) && p[1] == ':' && (p[2] == '/' || p[2] == '\\') || filepath.IsAbs(p)
}

// msysDrive turns git-bash's /c/dir into c:/dir.
func msysDrive(p string) string {
	if len(p) >= 2 && p[0] == '/' && driveLetter(p[1]) && (len(p) == 2 || p[2] == '/') {
		return p[1:2] + ":/" + strings.TrimPrefix(p[2:], "/")
	}
	return p
}

func joinPath(base, p string) string {
	if runtime.GOOS == "windows" {
		p = msysDrive(p)
	}
	if shellAbs(p) {
		return p
	}
	return filepath.Join(base, p)
}

func bashDenial(tool string, event, s map[string]any, cwd string) *rule {
	return rulesOutcome(tool, event, s, nil, cwd, nowEpoch()).deny
}
