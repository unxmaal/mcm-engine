package main

import (
	"bytes"
	"encoding/json"
	"io"
	"runtime"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Helpers that reproduce the Python hook's text handling where Go's differs.

func isPySpace(r rune) bool {
	switch r {
	case ' ', '\t', '\n', '\r', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x1f, 0x85, 0xa0, 0x1680,
		0x2028, 0x2029, 0x202f, 0x205f, 0x3000:
		return true
	}
	return r >= 0x2000 && r <= 0x200a
}

func pyStrip(s string) string { return strings.TrimFunc(s, isPySpace) }

func pyLstrip(s string) string { return strings.TrimLeftFunc(s, isPySpace) }

// pySplitLines is str.splitlines(): no trailing empty item, all of Python's line ends.
func pySplitLines(s string) []string {
	var out []string
	start := 0
	rs := []rune(s)
	for i := 0; i < len(rs); i++ {
		switch rs[i] {
		case '\r':
			out = append(out, string(rs[start:i]))
			if i+1 < len(rs) && rs[i+1] == '\n' {
				i++
			}
			start = i + 1
		case '\n', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029:
			out = append(out, string(rs[start:i]))
			start = i + 1
		}
	}
	if start < len(rs) {
		out = append(out, string(rs[start:]))
	}
	return out
}

// pyBasename is os.path.basename: everything after the last slash.
func pyBasename(p string) string {
	if i := strings.LastIndex(p, "/"); i >= 0 {
		return p[i+1:]
	}
	return p
}

// pyPathParts is PurePath(p).parts without the root: empty and "." parts dropped.
func pyPathParts(p string) []string {
	if runtime.GOOS == "windows" {
		p = strings.ReplaceAll(p, "\\", "/")
	}
	var parts []string
	for _, part := range strings.Split(p, "/") {
		if part != "" && part != "." {
			parts = append(parts, part)
		}
	}
	return parts
}

// pyPathName is Path(p).name.
func pyPathName(p string) string {
	parts := pyPathParts(p)
	if len(parts) == 0 {
		return ""
	}
	return parts[len(parts)-1]
}

// pyParentName is Path(p).parent.name.
func pyParentName(p string) string {
	parts := pyPathParts(p)
	if len(parts) < 2 {
		return ""
	}
	return parts[len(parts)-2]
}

// pySuffix is Path(p).suffix: the last dot-part of the name, "" for "a." and ".a".
func pySuffix(p string) string {
	name := pyPathName(p)
	i := strings.LastIndex(name, ".")
	if i <= 0 || i == len(name)-1 {
		return ""
	}
	return name[i:]
}

// pyStem is Path(p).stem.
func pyStem(p string) string {
	name := pyPathName(p)
	return strings.TrimSuffix(name, pySuffix(p))
}

func runeLen(s string) int { return utf8.RuneCountInString(s) }

// runePrefix is s[:n] counted in code points.
func runePrefix(s string, n int) string {
	for i := range s {
		if n == 0 {
			return s[:i]
		}
		n--
	}
	return s
}

// rsplitSpace is s.rsplit(" ", 1)[0].
func rsplitSpace(s string) string {
	if i := strings.LastIndex(s, " "); i >= 0 {
		return s[:i]
	}
	return s
}

func pyFields(s string) []string { return strings.FieldsFunc(s, isPySpace) }

func isPyWord(r rune) bool { return r == '_' || unicode.IsLetter(r) || unicode.IsNumber(r) }

func isASCIIAlnum(r rune) bool {
	return r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z'
}

// pyWS is Python's \s as a Go character class body.
const pyWS = `\s\x{0b}\x{1c}-\x{1f}\x{85}\x{a0}\x{1680}\x{2000}-\x{200a}\x{2028}\x{2029}\x{202f}\x{205f}\x{3000}`

func decodeJSON(raw []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, err
	}
	// More is false before a closing bracket, so only the end of input says the value was the whole body.
	if _, err := dec.Token(); err != io.EOF {
		return nil, errTrailing
	}
	return v, nil
}

type trailingError struct{}

func (trailingError) Error() string { return "trailing data" }

var errTrailing = trailingError{}

func str(v any) (string, bool) {
	s, ok := v.(string)
	return s, ok
}

// truthyStr is `x or ""` for a value that should be text.
func truthyStr(v any) string {
	s, _ := v.(string)
	return s
}

func dict(v any) map[string]any {
	m, _ := v.(map[string]any)
	return m
}

func asInt(v any) (int64, bool) {
	switch n := v.(type) {
	case json.Number:
		if strings.ContainsAny(n.String(), ".eE") {
			return 0, false
		}
		i, err := n.Int64()
		return i, err == nil
	case int64:
		return n, true
	case int:
		return int64(n), true
	}
	return 0, false
}

func asFloat(v any) (float64, bool) {
	switch n := v.(type) {
	case json.Number:
		f, err := n.Float64()
		return f, err == nil
	case epoch:
		return float64(n), true
	case pyFloat:
		return float64(n), true
	case float64:
		return n, true
	case int64:
		return float64(n), true
	case int:
		return float64(n), true
	}
	return 0, false
}

func truthy(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case json.Number:
		f, _ := x.Float64()
		return f != 0
	case int64:
		return x != 0
	case int:
		return x != 0
	case epoch:
		return x != 0
	case pyFloat:
		return x != 0
	case float64:
		return x != 0
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}

// firstTruthy is Python's `a or b or c` over the named keys.
func firstTruthy(m map[string]any, keys ...string) any {
	for _, k := range keys {
		if v, ok := m[k]; ok && truthy(v) {
			return v
		}
	}
	return nil
}
