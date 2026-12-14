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
	picVersion      = 1
	askMaxBytes     = 300
	filesMax        = 16
	commandsMax     = 8
	seenMax         = 256
	recentMax       = 8
	pendingMax      = 64
	doneMax         = 128
	failureMaxAge   = 40
	debugWindow     = 12
	phaseWindow     = 4
	backlogMaxBytes = 4 * 1024 * 1024
	picMaxAge       = 30 * 24 * time.Hour
)

type picFailure struct {
	Sig  string `json:"sig"`
	Text string `json:"text"`
	At   int64  `json:"at"`
}

type picFile struct {
	Path  string `json:"path"`
	Edits int    `json:"edits"`
}

type picCall struct {
	Kind string `json:"kind"`
	Sig  string `json:"sig"`
	Wide bool   `json:"wide,omitempty"`
	KB   bool   `json:"kb,omitempty"`
	At   int64  `json:"at"`
}

// picture is what the session looks like right now, read from the transcript (#296).
type picture struct {
	Version  int                `json:"version"`
	Offset   int64              `json:"offset"`
	Ask      string             `json:"ask"`
	Phase    string             `json:"phase"`
	Calls    int64              `json:"calls"`
	Recent   []string           `json:"recent"`
	Open     []picFailure       `json:"open"`
	Files    []picFile          `json:"files"`
	Commands []string           `json:"commands"`
	Seen     []string           `json:"seen"`
	Pending  map[string]picCall `json:"pending"`
	Done     []string           `json:"done"`
	partial  []byte
}

func newPicture() *picture {
	return &picture{Version: picVersion, Phase: "explore", Recent: []string{}, Open: []picFailure{},
		Files: []picFile{}, Commands: []string{}, Seen: []string{}, Pending: map[string]picCall{}, Done: []string{}}
}

var (
	picIDRE     = regexp.MustCompile(`(RULE|NEGATIVE|KNOWLEDGE|ERROR)(?:/[A-Z]+)? #(\d+)`)
	picFailRE   = regexp.MustCompile(`(?m)(?:^|[^\d.])[1-9]\d* (?:failed|errors?)\b|^--- FAIL|^FAIL\b|^FAILED `)
	picWriteRE  = regexp.MustCompile(`\.write(?:_text|_bytes)?\(|open\([^)\n]*['"][wa]b?['"]`)
	picAssignRE = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*=`)
	picSidRE    = regexp.MustCompile(`[^A-Za-z0-9._-]`)

	picRefusals = []string{"Permission for this action", "PreToolUse:", "The user doesn't want to",
		"The server-side auto mode", "<tool_use_error>Blocked", "[Request interrupted"}
	picEditTools = set("Edit", "Write", "NotebookEdit", "MultiEdit")
	picReadTools = set("Read", "Grep", "Glob", "LS", "NotebookRead", "ToolSearch")
	picKBReads   = set("search", "get_entry", "report_error", "session_start", "get_resume_context", "read_rule",
		"kb_recall", "list_rules", "get_related")
	picValueFlags = set("-k", "-p", "-m", "-n", "-o", "-c", "-W", "-run", "-C", "--extra", "--group", "--with",
		"--rootdir", "--tb", "-count", "-timeout")
	picSuite     = set(".", "./", "./...", "tests", "tests/", "test", "test/")
	picLinters   = set("pytest", "py.test", "tox", "nox", "ruff", "mypy", "flake8", "pylint", "tsc", "eslint", "gofmt", "golangci-lint", "shellcheck", "unittest", "jest", "vitest")
	picBuildSubs = set("test", "vet", "build", "check", "clippy", "lint")
	picMakeGoals = set("test", "tests", "check", "ci", "lint", "build")
	picEngine    = set("hook-contract", "hook-bench", "gauntlet")
	picFileCmds  = set("mv", "cp", "rm", "mkdir", "touch", "chmod", "ln", "patch", "tee", "rmdir")
	picGitEdits  = set("apply", "add", "rebase", "checkout", "switch", "restore", "stash", "reset", "cherry-pick", "mv", "rm", "worktree", "revert", "pull")
	picGitWraps  = set("commit", "push", "tag", "merge")
	picSubbed    = set("git", "gh", "docker", "kubectl", "npm", "yarn", "pnpm", "uv", "make", "go", "cargo")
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
		case picAssignRE.MatchString(t), wrappers[base]:
			i++
		case runners[base]:
			i++
			for i < len(seg) && (picRunFlags[seg[i]] || strings.HasPrefix(seg[i], "-")) {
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
func picSegment(seg []string) (kind, sig string, wide bool) {
	w := picWords(seg)
	if len(w) == 0 {
		return "read", "", false
	}
	base, sub := cmdBase(w[0]), picSub(w)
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
			if picBuildSubs[t] {
				kind = "test"
			}
		}
	case base == "make" || base == "gmake":
		for _, t := range w[1:] {
			if picMakeGoals[t] {
				kind, name = "test", "make "+t
			}
		}
	case picFileCmds[base], base == "git" && picGitEdits[sub]:
		kind = "edit"
	case base == "sed":
		for _, t := range w[1:] {
			if strings.HasPrefix(t, "-i") {
				kind = "edit"
			}
		}
	}
	if kind == "read" {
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
		return kind, "bash:" + name, false
	}
	target := ""
	for i := 1; i < len(w); i++ {
		t := w[i]
		if picValueFlags[t] {
			i++
			continue
		}
		if strings.HasPrefix(t, "-") || strings.HasPrefix(t, ">") || t == sub && picSubbed[base] {
			continue
		}
		if i > 0 && strings.HasPrefix(w[i-1], ">") {
			continue
		}
		target = t
		break
	}
	if target == "" || picSuite[target] {
		return kind, "test:" + name, true
	}
	return kind, "test:" + name + " " + target, false
}

func picBash(cmd string) (kind, sig string, wide bool) {
	kind = "read"
	for _, s := range segments(denyTokens(cmd)) {
		k, g, w := picSegment(s.toks)
		if picRank[k] > picRank[kind] || sig == "" && picRank[k] == picRank[kind] {
			kind, sig, wide = k, g, w
		}
	}
	if kind == "read" && picWriteRE.MatchString(cmd) {
		kind = "edit"
	}
	return kind, sig, wide
}

func bashKind(cmd string) string {
	kind, _, _ := picBash(cmd)
	return kind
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
	call := picCall{Kind: "other", At: p.Calls}
	path, _ := input["file_path"].(string)
	suffix := name
	if m := picKBRE.FindStringSubmatch(name); m != nil {
		suffix = m[1]
	}
	switch {
	case name == "Bash":
		cmd, _ := input["command"].(string)
		call.Kind, call.Sig, call.Wide = picBash(cmd)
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
	case picReadTools[name]:
		call.Kind = "read"
		p.touch(path, false)
	case suffix == "session_handoff":
		call.Kind, call.Sig = "wrap", "tool:"+suffix
	case suffix != name:
		call.Sig, call.KB = "tool:"+suffix, picKBReads[suffix]
	}
	if call.Kind != "other" {
		p.Recent = append(p.Recent, call.Kind)
		if len(p.Recent) > recentMax {
			p.Recent = p.Recent[len(p.Recent)-recentMax:]
		}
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
	scan := text
	if len(scan) > picHeadCut+picTrailCut {
		scan = scan[:picHeadCut] + "\n" + scan[len(scan)-picTrailCut:]
	}
	failed := false
	if truthy(b["is_error"]) {
		failed = call.Kind != "read"
		for _, r := range picRefusals {
			if strings.HasPrefix(pyLstrip(text), r) {
				return
			}
		}
	}
	if call.Kind == "test" && picFailRE.MatchString(scan) {
		failed = true
	}
	kept := p.Open[:0]
	for _, f := range p.Open {
		same := f.Sig == call.Sig || call.Wide && strings.HasPrefix(f.Sig, call.Sig+" ")
		if !same {
			kept = append(kept, f)
		}
	}
	p.Open = kept
	if failed {
		p.Open = append(p.Open, picFailure{Sig: call.Sig, Text: cutRunes(pyStrip(scan), picTextBytes), At: call.At})
	}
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
	if !ok || truthy(rec["isSidechain"]) {
		return
	}
	if att := dict(rec["attachment"]); att != nil {
		if att["type"] == "hook_additional_context" {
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
			p.Ask, p.Recent = ask, []string{}
		}
	}
	list, _ := content.([]any)
	for _, item := range list {
		b := dict(item)
		switch b["type"] {
		case "tool_use":
			if rec["type"] == "assistant" {
				p.toolUse(b)
			}
		case "tool_result":
			p.toolResult(b)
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
		if p.Calls-f.At < debugWindow {
			recent = true
		}
	}
	p.Open = kept
	p.Phase = "explore"
	if len(p.Recent) == 0 {
		return
	}
	if recent {
		p.Phase = "debug"
		return
	}
	for i := len(p.Recent) - 1; i >= 0 && i >= len(p.Recent)-phaseWindow; i-- {
		switch p.Recent[i] {
		case "wrap":
			p.Phase = "wrap-up"
			return
		case "test":
			p.Phase = "verify"
			return
		case "edit":
			p.Phase = "edit"
			return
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
	p.feed(data)
	p.Offset += read - int64(len(p.partial))
	p.partial = nil
	savePicture(cache, p)
	return p
}

func picturePath(cwd, session string) string {
	return filepath.Join(findProjectRoot(cwd), ".claude", "mcm-picture", picSidRE.ReplaceAllString(session, "_")+".json")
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
