package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	judgeReplyMax   = 1 << 20
	judgeKeyFileMax = 4096
	judgeBodyMax    = 4096
	judgeModelMax   = 128
)

var (
	judgeModes   = map[string]bool{"none": true, "local": true, "hosted": true}
	judgeURLForm = regexp.MustCompile(`^[Hh][Tt][Tt][Pp][Ss]?://[A-Za-z0-9.\-_:\[\]]+(/[A-Za-z0-9.\-_~/]*)?$`)
	judgeNumber  = regexp.MustCompile(`^[0-9]+(\.[0-9]+)?$`)
	hostName     = regexp.MustCompile(`^[a-z0-9._\-]+$`)
	headerName   = regexp.MustCompile(`^[A-Za-z0-9\-]{1,64}$`)
	numericLabel = regexp.MustCompile(`^(0[xX][0-9a-fA-F]*|[0-9]+)$`)
	thinking     = regexp.MustCompile(`(?s)<think>.*?</think>`)
	localNets    = localPrefixes("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
	loopbackNets = localPrefixes("127.0.0.0/8", "::1/128")
	// judgeDial replaces the dialer in tests, so an address that is not on this network can reach a recorder.
	judgeDial func(ctx context.Context, network, addr string) (net.Conn, error)
	// judgeResolve is the addresses a name has; tests replace it.
	judgeResolve = func(ctx context.Context, host string) ([]string, error) {
		return net.DefaultResolver.LookupHost(ctx, host)
	}
)

const (
	judgeReplyDepth  = 64
	judgeResolveWait = 10 * time.Second
)

// judgeRefusal is a judge that may not be sent this; why is a word the Python judge uses too.
type judgeRefusal struct{ why, text string }

func (r *judgeRefusal) Error() string { return r.text }

func localPrefixes(texts ...string) []netip.Prefix {
	out := make([]netip.Prefix, len(texts))
	for i, t := range texts {
		out[i] = netip.MustParsePrefix(t)
	}
	return out
}

// judgeIP is an address written the one way every resolver reads alike, with an IPv4 inside an IPv6 taken out.
func judgeIP(text string) (netip.Addr, bool) {
	text, _, _ = strings.Cut(text, "%")
	addr, err := netip.ParseAddr(text)
	if err != nil {
		return netip.Addr{}, false
	}
	return addr.Unmap(), true
}

// lowerASCII folds A to Z only: a host is ASCII, and Go and Python fold other letters differently.
func lowerASCII(text string) string {
	return strings.Map(func(r rune) rune {
		if r >= 'A' && r <= 'Z' {
			return r + 'a' - 'A'
		}
		return r
	}, text)
}

func within(addr netip.Addr, nets []netip.Prefix) bool {
	for _, n := range nets {
		if n.Contains(addr) {
			return true
		}
	}
	return false
}

// judgeRoute is ruminate_judge._route: local is a rule about the address dialled, never the name, and a key
// crosses plain http to this machine only. Both are held to the dials of hook/testdata/judge.json.
type judgeRoute struct {
	host, mode string
	declared   bool
	keyPlain   bool
}

func (r judgeRoute) candidates(ctx context.Context) []netip.Addr {
	if addr, ok := judgeIP(r.host); ok {
		return []netip.Addr{addr}
	}
	ctx, cancel := context.WithTimeout(ctx, judgeResolveWait)
	defer cancel()
	found, err := judgeResolve(ctx, r.host)
	if err != nil {
		return nil
	}
	var out []netip.Addr
	seen := map[netip.Addr]bool{}
	for _, text := range found {
		if addr, ok := judgeIP(text); ok && !seen[addr] {
			seen[addr] = true
			out = append(out, addr)
		}
	}
	return out
}

func shownAddrs(addrs []netip.Addr) string {
	parts := make([]string, len(addrs))
	for i, a := range addrs {
		parts[i] = a.String()
	}
	return strings.Join(parts, ", ")
}

// targets is the addresses the judge may be dialled at; vetted false means it is dialled as named.
func (r judgeRoute) targets(ctx context.Context) (keep []netip.Addr, vetted, noted bool, err error) {
	if r.mode == "hosted" && !r.keyPlain {
		return nil, false, false, nil
	}
	found := r.candidates(ctx)
	keep = found
	if r.mode == "local" {
		keep = nil
		for _, a := range found {
			if within(a, localNets) {
				keep = append(keep, a)
			}
		}
		if len(keep) == 0 {
			if !r.declared {
				if len(found) == 0 {
					return nil, true, false, &judgeRefusal{"unresolved", r.host + " has no address this machine can find, so --judge local cannot tell where entries would go: use an address, --judge hosted, or name the host in MCM_RUMINATE_JUDGE_LOCAL_HOSTS"}
				}
				return nil, true, false, &judgeRefusal{"not_local", r.host + " is at " + shownAddrs(found) + ", which is not this machine or a private or link-local address, so entries would leave it: use --judge hosted, or name the host in MCM_RUMINATE_JUDGE_LOCAL_HOSTS"}
			}
			noted = true
			if !r.keyPlain {
				return nil, false, true, nil
			}
			keep = found
		}
	}
	if r.keyPlain {
		if len(found) == 0 {
			return nil, true, noted, &judgeRefusal{"unresolved", r.host + " has no address this machine can find, and the judge key is only sent over plain http to this machine: use https, or unset MCM_RUMINATE_JUDGE_KEY"}
		}
		var loop []netip.Addr
		for _, a := range keep {
			if within(a, loopbackNets) {
				loop = append(loop, a)
			}
		}
		if len(loop) == 0 {
			return nil, true, noted, &judgeRefusal{"key_plain", "the judge key would cross the network in clear: " + r.host + " is not this machine and its address is http. Use https, or unset MCM_RUMINATE_JUDGE_KEY, or set MCM_RUMINATE_JUDGE_KEY_PLAIN_HTTP=1 to send it anyway"}
		}
		keep = loop
	}
	return keep, true, noted, nil
}

// dial checks the route again at the moment of connecting and connects to an address it checked, never to the name.
func (r judgeRoute) dial(ctx context.Context, network, addr string) (net.Conn, error) {
	_, port, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, err
	}
	keep, _, _, err := r.targets(ctx)
	if err != nil {
		return nil, err
	}
	base := (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext
	if judgeDial != nil {
		base = judgeDial
	}
	last := errors.New("no address")
	for _, a := range keep {
		conn, err := base(ctx, network, net.JoinHostPort(a.String(), port))
		if err == nil {
			return conn, nil
		}
		last = err
	}
	return nil, last
}

// judgeAddress is the endpoint and host of a judge address, or why it is not one.
func judgeAddress(raw string) (endpoint, host string, err error) {
	if !judgeURLForm.MatchString(raw) {
		return "", "", errors.New("MCM_RUMINATE_JUDGE_URL must look like http://host:port/v1, with no user name, query or spaces")
	}
	u, perr := url.Parse(raw)
	if perr != nil || u.Hostname() == "" || (strings.Count(u.Host, ":") > 1 && !strings.HasPrefix(u.Host, "[")) {
		return "", "", errors.New("MCM_RUMINATE_JUDGE_URL names no host")
	}
	if port := u.Port(); port != "" {
		if n, cerr := strconv.Atoi(port); cerr != nil || n > 65535 {
			return "", "", errors.New("MCM_RUMINATE_JUDGE_URL has a port that is not one")
		}
	}
	host = strings.ToLower(u.Hostname())
	bracketed, labels := strings.HasPrefix(u.Host, "["), strings.Split(host, ".")
	_, isIP := judgeIP(host)
	numeric, empty := true, false
	for _, label := range labels {
		numeric = numeric && numericLabel.MatchString(label)
		empty = empty || label == ""
	}
	if bracketed != strings.Contains(host, ":") || (bracketed && !isIP) || (!bracketed && (empty || !hostName.MatchString(host))) {
		return "", "", errors.New("MCM_RUMINATE_JUDGE_URL has a host that is not a name or an address")
	}
	if !bracketed && numeric && !isIP {
		// A number in another notation is one address to one resolver and a name to the next.
		return "", "", errors.New("MCM_RUMINATE_JUDGE_URL has a host that is a number but not an address: write it as 1.2.3.4")
	}
	return strings.TrimRight(raw, "/") + "/chat/completions", host, nil
}

// judgeAmount reads a setting that is a plain positive number; anything else is the default.
func judgeAmount(text string, def float64) float64 {
	text = pyStrip(text)
	if !judgeNumber.MatchString(text) {
		return def
	}
	v, err := strconv.ParseFloat(text, 64)
	if err != nil || v <= 0 || v > 1e9 {
		return def
	}
	return v
}

// judgeWord is yes or no for a string that is that word in any letter case, or for a boolean; else nothing.
func judgeWord(v any) string {
	switch x := v.(type) {
	case bool:
		if x {
			return "yes"
		}
		return "no"
	case string:
		if said := lowerASCII(pyStrip(x)); said == "yes" || said == "no" {
			return said
		}
	}
	return ""
}

// judgeStructured is ruminate_judge._structured: the answer of a reply that is exactly one JSON object with an
// answer or verdict key; two keys that disagree are no answer.
func judgeStructured(text string) string {
	if !strings.HasPrefix(text, "{") || tooDeep([]byte(text)) {
		return ""
	}
	doc, err := decodeJSON([]byte(text))
	obj, ok := doc.(map[string]any)
	if err != nil || !ok {
		return ""
	}
	found := map[string]bool{}
	for _, key := range []string{"answer", "verdict"} {
		if v, has := obj[key]; has {
			if said := judgeWord(v); said != "" {
				found[said] = true
			}
		}
	}
	if len(found) != 1 {
		return ""
	}
	for said := range found {
		return said
	}
	return ""
}

// judgeVerdict is ruminate_judge.reading: yes, no or unclear, or failed when the model said nothing. A JSON object
// with an answer key is its answer; anything else is read by its first word.
func judgeVerdict(reply string) string {
	text := thinking.ReplaceAllString(reply, " ")
	fields := pyFields(text)
	if len(fields) == 0 {
		return "failed"
	}
	if said := judgeStructured(pyStrip(text)); said != "" {
		return said
	}
	var kept []byte
	for i := 0; i < len(fields[0]); i++ {
		c := fields[0][i]
		if c >= 'A' && c <= 'Z' {
			c += 'a' - 'A'
		}
		if c >= 'a' && c <= 'z' {
			kept = append(kept, c)
		}
	}
	if s := string(kept); s == "yes" || s == "no" {
		return s
	}
	return "unclear"
}

// judgeBodyWhy is what each refusal of MCM_RUMINATE_JUDGE_BODY says; it never carries the body.
var judgeBodyWhy = map[string]string{
	"too_big":    "MCM_RUMINATE_JUDGE_BODY is over 4096 bytes",
	"too_deep":   "MCM_RUMINATE_JUDGE_BODY is nested too deeply",
	"not_json":   "MCM_RUMINATE_JUDGE_BODY is not JSON",
	"not_object": `MCM_RUMINATE_JUDGE_BODY must be a JSON object, such as {"seed": 1}`,
	"reserved":   "MCM_RUMINATE_JUDGE_BODY may not set model, messages or stream: the judge sets those",
}

// judgeExtra is ruminate_judge.parse_extra: the fields MCM_RUMINATE_JUDGE_BODY adds to the request, and why not
// when it may not (a word; empty when it may).
func judgeExtra(text string) (map[string]any, string) {
	text = pyStrip(text)
	if text == "" {
		return map[string]any{}, ""
	}
	if len(text) > judgeBodyMax {
		return nil, "too_big"
	}
	if tooDeep([]byte(text)) {
		return nil, "too_deep"
	}
	doc, err := decodeJSON([]byte(text))
	if err != nil {
		return nil, "not_json"
	}
	obj, ok := doc.(map[string]any)
	if !ok {
		return nil, "not_object"
	}
	for key := range obj {
		switch lowerASCII(key) {
		case "model", "messages", "stream":
			return nil, "reserved"
		}
	}
	return obj, ""
}

// judgeHeaderName is ruminate_judge.header_name: empty for none, not ok for a name that is not a header's.
func judgeHeaderName(text string) (string, bool) {
	text = pyStrip(text)
	if text == "" {
		return "", true
	}
	if !headerName.MatchString(text) {
		return "", false
	}
	return text, true
}

// cleanModel is ruminate_judge.clean_model: text only, printable ASCII, at most judgeModelMax characters.
func cleanModel(v string) string {
	var b strings.Builder
	for _, r := range v {
		if r >= ' ' && r <= '~' {
			b.WriteRune(r)
		}
	}
	out := b.String()
	if len(out) > judgeModelMax {
		out = out[:judgeModelMax]
	}
	return strings.Trim(out, " ")
}

// pickModel is ruminate_judge.answered_by: the first value of the named header when it has one, else the reply's field.
func pickModel(bodyModel string, header []string) string {
	if len(header) > 0 {
		if named := cleanModel(header[0]); named != "" {
			return named
		}
	}
	return cleanModel(bodyModel)
}

// judgeBody is the reply text of a chat completion and the model field it names; a body that is not one is an error.
func judgeBody(raw []byte) (string, string, error) {
	bad := errors.New("the judge could not be read")
	if !utf8.Valid(raw) || tooDeep(raw) {
		return "", "", bad
	}
	doc, err := decodeJSON(raw)
	if err != nil {
		return "", "", bad
	}
	top, ok := doc.(map[string]any)
	if !ok {
		return "", "", bad
	}
	choices, ok := top["choices"].([]any)
	if !ok || len(choices) == 0 {
		return "", "", bad
	}
	first, ok := choices[0].(map[string]any)
	if !ok {
		return "", "", bad
	}
	message, ok := first["message"].(map[string]any)
	if !ok {
		return "", "", bad
	}
	content, has := message["content"]
	if !has {
		return "", "", bad
	}
	model, _ := top["model"].(string)
	if content == nil {
		return "", model, nil
	}
	text, ok := content.(string)
	if !ok {
		return "", "", bad
	}
	return text, model, nil
}

// judgeContent is the reply text of a chat completion; a body that is not one is an error.
func judgeContent(raw []byte) (string, error) {
	text, _, err := judgeBody(raw)
	return text, err
}

// tooDeep is ruminate_judge._too_deep: a reply nested past what either judge will walk.
func tooDeep(raw []byte) bool {
	depth, quoted, escaped := 0, false, false
	for _, c := range raw {
		switch {
		case quoted && escaped:
			escaped = false
		case quoted && c == '\\':
			escaped = true
		case quoted && c == '"':
			quoted = false
		case quoted:
		case c == '"':
			quoted = true
		case c == '[' || c == '{':
			if depth++; depth > judgeReplyDepth {
				return true
			}
		case c == ']' || c == '}':
			depth--
		}
	}
	return false
}

type judge struct {
	endpoint, model, key, identity string
	host                           string
	noted                          bool
	dialAt                         []netip.Addr
	maxTokens                      int
	timeout                        time.Duration
	client                         *http.Client
	extra                          map[string]any
	header                         string
}

// judgeAnswer is what the model said and the model that said it, when the reply named one.
type judgeAnswer struct{ Text, Model string }

// judgeKey is the key from the environment, else the first line of the file a setting names. It is never an argument.
func judgeKey() (string, error) {
	if key := settingValue("RUMINATE_JUDGE_KEY"); key != "" {
		return key, nil
	}
	path := strings.TrimSpace(settingValue("RUMINATE_JUDGE_KEY_FILE"))
	if path == "" {
		return "", nil
	}
	raw, err := readPrivate(path, judgeKeyFileMax)
	if err != nil {
		return "", fmt.Errorf("the file MCM_RUMINATE_JUDGE_KEY_FILE names %s", err)
	}
	line, _, _ := strings.Cut(string(raw), "\n")
	if line = strings.TrimSpace(line); line == "" {
		return "", errors.New("the file MCM_RUMINATE_JUDGE_KEY_FILE names has no key on its first line")
	}
	return line, nil
}

// makeJudge is ruminate_judge.make_judge for local and hosted: a model off this network is only used as hosted.
func makeJudge(mode string) (*judge, error) {
	if mode != "local" && mode != "hosted" {
		return nil, errors.New("the judge is one of none, local, hosted")
	}
	raw, model := pyStrip(settingValue("RUMINATE_JUDGE_URL")), pyStrip(settingValue("RUMINATE_JUDGE_MODEL"))
	if raw == "" {
		return nil, fmt.Errorf("judge %s needs MCM_RUMINATE_JUDGE_URL, the base of an OpenAI-style chat endpoint", mode)
	}
	if model == "" {
		return nil, fmt.Errorf("judge %s needs MCM_RUMINATE_JUDGE_MODEL", mode)
	}
	endpoint, host, err := judgeAddress(raw)
	if err != nil {
		return nil, err
	}
	declared := false
	for _, h := range strings.Split(settingValue("RUMINATE_JUDGE_LOCAL_HOSTS"), ",") {
		declared = declared || lowerASCII(pyStrip(h)) == host
	}
	extra, why := judgeExtra(settingValue("RUMINATE_JUDGE_BODY"))
	if why != "" {
		return nil, errors.New(judgeBodyWhy[why])
	}
	header, named := judgeHeaderName(settingValue("RUMINATE_JUDGE_MODEL_HEADER"))
	if !named {
		return nil, errors.New("MCM_RUMINATE_JUDGE_MODEL_HEADER must be the name of a header: letters, digits and hyphens, at most 64")
	}
	key, err := judgeKey()
	if err != nil {
		return nil, err
	}
	plainHTTP := strings.EqualFold(raw[:5], "http:")
	route := judgeRoute{host: host, mode: mode, declared: declared,
		keyPlain: key != "" && plainHTTP && pyStrip(settingValue("RUMINATE_JUDGE_KEY_PLAIN_HTTP")) != "1"}
	// Checked here, before anything is asked of the server, and again each time a connection is made.
	dialAt, vetted, noted, err := route.targets(context.Background())
	if err != nil {
		return nil, err
	}
	timeout := time.Duration(judgeAmount(settingValue("RUMINATE_JUDGE_TIMEOUT"), 120) * float64(time.Second))
	tokens := int(judgeAmount(settingValue("RUMINATE_JUDGE_MAX_TOKENS"), 16))
	if tokens < 1 {
		tokens = 16
	}
	dial := (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext
	if judgeDial != nil {
		dial = judgeDial
	}
	if vetted {
		dial = route.dial
	}
	tr := &http.Transport{DialContext: dial, TLSHandshakeTimeout: 10 * time.Second, MaxIdleConnsPerHost: 2, IdleConnTimeout: 90 * time.Second}
	identity := "local:" + model
	if mode == "hosted" {
		identity = "hosted:" + host + ":" + model
		if !vetted {
			// Only a hosted judge may be reached through a proxy; a vetted one is dialed at the address checked.
			tr.Proxy = http.ProxyFromEnvironment
		}
	}
	client := &http.Client{Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("the judge answered with a redirect, which is not followed")
	}}
	return &judge{endpoint: endpoint, model: model, key: key, identity: identity, host: host, noted: noted, dialAt: dialAt,
		maxTokens: tokens, timeout: timeout, client: client, extra: extra, header: header}, nil
}

type judgeMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

// judgeRequest is the request body: model, temperature, max_tokens and messages in that order, then the fields of the
// setting by name. A field of the setting replaces the temperature or max_tokens; it never replaces the model or messages.
func judgeRequest(model string, maxTokens int, messages []judgeMessage, extra map[string]any) ([]byte, error) {
	type field struct {
		key   string
		value any
	}
	fields := []field{{"model", model}, {"temperature", 0}, {"max_tokens", maxTokens}, {"messages", messages}}
	names := make([]string, 0, len(extra))
	for k := range extra {
		names = append(names, k)
	}
	sort.Strings(names)
	for _, k := range names {
		replaced := false
		for i := range fields {
			if fields[i].key == k && (k == "temperature" || k == "max_tokens") {
				fields[i].value, replaced = extra[k], true
			}
		}
		if !replaced {
			fields = append(fields, field{k, extra[k]})
		}
	}
	var out bytes.Buffer
	out.WriteByte('{')
	for i, f := range fields {
		if i > 0 {
			out.WriteByte(',')
		}
		key, err := json.Marshal(f.key)
		if err != nil {
			return nil, err
		}
		value, err := json.Marshal(f.value)
		if err != nil {
			return nil, err
		}
		out.Write(key)
		out.WriteByte(':')
		out.Write(value)
	}
	out.WriteByte('}')
	return out.Bytes(), nil
}

// ask is exchange for a caller that wants the words only.
func (j *judge) ask(ctx context.Context, system, user string) (string, error) {
	said, err := j.exchange(ctx, system, user)
	return said.Text, err
}

// exchange sends one question as the server worded it and returns the model's words and the model that gave them.
// The body may replace the numbers of the request, never the model or the messages. An error never carries the key.
func (j *judge) exchange(ctx context.Context, system, user string) (judgeAnswer, error) {
	body, err := judgeRequest(j.model, j.maxTokens, []judgeMessage{{"system", system}, {"user", user}}, j.extra)
	if err != nil {
		return judgeAnswer{}, errors.New("the question could not be written")
	}
	ctx, cancel := context.WithTimeout(ctx, j.timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, j.endpoint, bytes.NewReader(body))
	if err != nil {
		return judgeAnswer{}, errors.New("the judge could not be reached")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "mcm-hook/"+version)
	if j.key != "" {
		req.Header.Set("Authorization", "Bearer "+j.key)
	}
	resp, err := j.client.Do(req)
	if err != nil {
		var refused *judgeRefusal
		if errors.As(err, &refused) {
			return judgeAnswer{}, refused
		}
		if isTimeout(err) {
			return judgeAnswer{}, fmt.Errorf("the judge did not answer within %s (MCM_RUMINATE_JUDGE_TIMEOUT)", j.timeout)
		}
		return judgeAnswer{}, errors.New("the judge could not be reached")
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return judgeAnswer{}, fmt.Errorf("the judge answered %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, judgeReplyMax+1))
	if err != nil || len(raw) > judgeReplyMax {
		return judgeAnswer{}, errors.New("the judge could not be read")
	}
	text, said, err := judgeBody(raw)
	if err != nil {
		return judgeAnswer{}, err
	}
	var named []string
	if j.header != "" {
		named = resp.Header.Values(j.header)
	}
	return judgeAnswer{text, pickModel(said, named)}, nil
}

// debugJudge asks one question the way a run would and prints what came of it, for the test that holds it to Python.
func debugJudge(raw []byte) int {
	var in struct{ Mode, System, User string }
	out := map[string]any{}
	if json.Unmarshal(raw, &in) != nil {
		return 2
	}
	j, err := makeJudge(in.Mode)
	if err != nil {
		out["refused"] = err.Error()
	} else {
		out["identity"] = j.identity
		if reply, err := j.exchange(context.Background(), in.System, in.User); err != nil {
			out["verdict"], out["error"] = "failed", err.Error()
		} else {
			out["verdict"], out["reply"], out["model"] = judgeVerdict(reply.Text), reply.Text, reply.Model
		}
	}
	enc, _ := json.Marshal(out)
	os.Stdout.Write(append(enc, '\n'))
	return 0
}

// debugJudgeTable reads settings, replies, bodies and numbers the way a run would, for the test that holds it to Python.
func debugJudgeTable(raw []byte) int {
	var in struct {
		Settings []struct {
			URL, Declared, Model, Mode string
			Key, Plain                 bool
			Resolves                   map[string][]string
		}
		Replies, Bodies, Numbers []string
		Extras                   []string
		Models                   []struct {
			Body   string
			Values []string
		}
	}
	if json.Unmarshal(raw, &in) != nil {
		return 2
	}
	type setting struct {
		Ok       bool     `json:"ok"`
		Why      string   `json:"why"`
		Identity string   `json:"identity"`
		Endpoint string   `json:"endpoint"`
		Dial     []string `json:"dial"`
		Noted    bool     `json:"noted"`
	}
	out := struct {
		Settings []setting `json:"settings"`
		Replies  []string  `json:"replies"`
		Bodies   []string  `json:"bodies"`
		Numbers  []float64 `json:"numbers"`
		Extras   []any     `json:"extras"`
		Models   []string  `json:"models"`
	}{Settings: []setting{}, Replies: []string{}, Bodies: []string{}, Numbers: []float64{}, Extras: []any{}, Models: []string{}}
	for _, row := range in.Settings {
		key, plain := "", ""
		if row.Key {
			key = "k"
		}
		if row.Plain {
			plain = "1"
		}
		for name, value := range map[string]string{"URL": row.URL, "MODEL": row.Model, "LOCAL_HOSTS": row.Declared, "KEY": key, "KEY_PLAIN_HTTP": plain, "KEY_FILE": ""} {
			os.Setenv("MCM_RUMINATE_JUDGE_"+name, value)
		}
		names := row.Resolves
		judgeResolve = func(_ context.Context, host string) ([]string, error) {
			found, ok := names[host]
			if !ok {
				return nil, errors.New("no such host")
			}
			return found, nil
		}
		j, err := makeJudge(row.Mode)
		var refused *judgeRefusal
		switch {
		case errors.As(err, &refused):
			out.Settings = append(out.Settings, setting{Why: refused.why})
		case err != nil:
			out.Settings = append(out.Settings, setting{Why: "settings"})
		default:
			one := setting{Ok: true, Identity: j.identity, Endpoint: j.endpoint, Noted: j.noted}
			for _, a := range j.dialAt {
				one.Dial = append(one.Dial, a.String())
			}
			out.Settings = append(out.Settings, one)
		}
	}
	for _, reply := range in.Replies {
		out.Replies = append(out.Replies, judgeVerdict(reply))
	}
	for _, body := range in.Bodies {
		said := "failed"
		if raw, err := base64.StdEncoding.DecodeString(body); err == nil && len(raw) <= judgeReplyMax {
			if reply, err := judgeContent(raw); err == nil {
				said = judgeVerdict(reply)
			}
		}
		out.Bodies = append(out.Bodies, said)
	}
	for _, text := range in.Numbers {
		out.Numbers = append(out.Numbers, judgeAmount(text, -1))
	}
	for _, text := range in.Extras {
		fields, why := judgeExtra(text)
		keys := make([]string, 0, len(fields))
		for k := range fields {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		out.Extras = append(out.Extras, map[string]any{"why": why, "keys": keys})
	}
	for _, row := range in.Models {
		said := ""
		if raw, err := base64.StdEncoding.DecodeString(row.Body); err == nil && len(raw) <= judgeReplyMax {
			if _, model, err := judgeBody(raw); err == nil {
				said = pickModel(model, row.Values)
			}
		}
		out.Models = append(out.Models, said)
	}
	enc, _ := json.Marshal(out)
	os.Stdout.Write(append(enc, '\n'))
	return 0
}
