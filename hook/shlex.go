package main

import "errors"

// A port of Python's shlex in POSIX mode with whitespace_split on, which is the
// only way the hooks use it. punct is shlex's punctuation_chars; comments turns
// on '#' comments.

var errShlex = errors.New("shlex: unbalanced input")

type shlexer struct {
	in       []rune
	pos      int
	pushback []rune
	punct    string
	comments bool
	state    rune // ' ', 'a', 'c', a quote, '\\', or 0 for end
}

func inSet(r rune, set string) bool {
	for _, c := range set {
		if c == r {
			return true
		}
	}
	return false
}

func (l *shlexer) next() (rune, bool) {
	if l.punct != "" && len(l.pushback) > 0 {
		r := l.pushback[len(l.pushback)-1]
		l.pushback = l.pushback[:len(l.pushback)-1]
		return r, true
	}
	if l.pos >= len(l.in) {
		return 0, false
	}
	r := l.in[l.pos]
	l.pos++
	return r, true
}

func (l *shlexer) skipLine() {
	for l.pos < len(l.in) {
		r := l.in[l.pos]
		l.pos++
		if r == '\n' {
			return
		}
	}
}

// token returns the next token; ok is false at the end of input.
func (l *shlexer) token() (tok string, ok bool, err error) {
	const whitespace = " \t\r\n"
	var buf []rune
	quoted := false
	escaped := ' '
	for {
		r, have := l.next()
		switch {
		case l.state == 0:
			return "", false, nil
		case l.state == ' ':
			switch {
			case !have:
				l.state = 0
				goto done
			case inSet(r, whitespace):
				if len(buf) > 0 || quoted {
					goto done
				}
			case l.comments && r == '#':
				l.skipLine()
			case r == '\\':
				escaped = 'a'
				l.state = r
			case inSet(r, l.punct):
				buf = []rune{r}
				l.state = 'c'
			case r == '\'' || r == '"':
				l.state = r
			default:
				buf = []rune{r}
				l.state = 'a'
			}
		case l.state == '\'' || l.state == '"':
			quoted = true
			switch {
			case !have:
				return "", false, errShlex
			case r == l.state:
				l.state = 'a'
			case r == '\\' && l.state == '"':
				escaped = l.state
				l.state = r
			default:
				buf = append(buf, r)
			}
		case l.state == '\\':
			if !have {
				return "", false, errShlex
			}
			if (escaped == '\'' || escaped == '"') && r != l.state && r != escaped {
				buf = append(buf, l.state)
			}
			buf = append(buf, r)
			l.state = escaped
		default: // 'a' or 'c'
			switch {
			case !have:
				l.state = 0
				goto done
			case inSet(r, whitespace):
				l.state = ' '
				if len(buf) > 0 || quoted {
					goto done
				}
			case l.comments && r == '#':
				l.skipLine()
				l.state = ' '
				if len(buf) > 0 || quoted {
					goto done
				}
			case l.state == 'c':
				if inSet(r, l.punct) {
					buf = append(buf, r)
				} else {
					l.pushback = append(l.pushback, r)
					l.state = ' '
					goto done
				}
			case r == '\'' || r == '"':
				l.state = r
			case r == '\\':
				escaped = 'a'
				l.state = r
			case !inSet(r, l.punct):
				buf = append(buf, r)
			default:
				l.pushback = append(l.pushback, r)
				l.state = ' '
				if len(buf) > 0 || quoted {
					goto done
				}
			}
		}
	}
done:
	if !quoted && len(buf) == 0 {
		return "", false, nil
	}
	return string(buf), true, nil
}

// shlexSplit is list(shlex.shlex(s, posix=True, punctuation_chars=punct)) with
// whitespace_split on and, unless comments is set, no comment character.
func shlexSplit(s, punct string, comments bool) ([]string, error) {
	l := &shlexer{in: []rune(s), punct: punct, comments: comments, state: ' '}
	var out []string
	for {
		tok, ok, err := l.token()
		if err != nil {
			return nil, err
		}
		if !ok {
			return out, nil
		}
		out = append(out, tok)
	}
}
