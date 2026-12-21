package main

import (
	"bytes"
	"context"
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
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const judgeReplyMax = 1 << 20

var (
	judgeModes    = map[string]bool{"none": true, "local": true, "hosted": true}
	judgeURLForm  = regexp.MustCompile(`^[Hh][Tt][Tt][Pp][Ss]?://[A-Za-z0-9.\-_:\[\]]+(/[A-Za-z0-9.\-_~/]*)?$`)
	judgeNumber   = regexp.MustCompile(`^[0-9]+(\.[0-9]+)?$`)
	bareNumber    = regexp.MustCompile(`^(0x[0-9a-f]*|[0-9]+)$`)
	thinking      = regexp.MustCompile(`(?s)<think>.*?</think>`)
	localSuffixes = []string{".local", ".lan", ".internal", ".home.arpa"}
	localNets     = localPrefixes("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
	// judgeDial replaces the dialer in tests, so a name that is not on this network can reach a recorder.
	judgeDial func(ctx context.Context, network, addr string) (net.Conn, error)
)

func localPrefixes(texts ...string) []netip.Prefix {
	out := make([]netip.Prefix, len(texts))
	for i, t := range texts {
		out[i] = netip.MustParsePrefix(t)
	}
	return out
}

// judgeLocal is ruminate_judge._is_local: the two are held to hook/testdata/judge.json.
func judgeLocal(host string, declared map[string]bool) bool {
	host = strings.ToLower(host)
	if host == "" {
		return false
	}
	if declared[host] || host == "localhost" {
		return true
	}
	for _, suffix := range localSuffixes {
		if strings.HasSuffix(host, suffix) {
			return true
		}
	}
	if !strings.ContainsAny(host, ".:") {
		return !bareNumber.MatchString(host)
	}
	addr, err := netip.ParseAddr(host)
	if err != nil {
		return false
	}
	addr = addr.Unmap().WithZone("")
	for _, n := range localNets {
		if n.Contains(addr) {
			return true
		}
	}
	return false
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
	return strings.TrimRight(raw, "/") + "/chat/completions", strings.ToLower(u.Hostname()), nil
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

// judgeVerdict is ruminate_judge.verdict: yes, no, or unclear for anything that is not one of the two words.
func judgeVerdict(reply string) string {
	word := ""
	if fields := pyFields(thinking.ReplaceAllString(reply, " ")); len(fields) > 0 {
		word = fields[0]
	}
	var kept []byte
	for i := 0; i < len(word); i++ {
		c := word[i]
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

// judgeContent is the reply text of a chat completion; a body that is not one is an error.
func judgeContent(raw []byte) (string, error) {
	bad := errors.New("the judge could not be read")
	if !utf8.Valid(raw) {
		return "", bad
	}
	doc, err := decodeJSON(raw)
	if err != nil {
		return "", bad
	}
	top, ok := doc.(map[string]any)
	if !ok {
		return "", bad
	}
	choices, ok := top["choices"].([]any)
	if !ok || len(choices) == 0 {
		return "", bad
	}
	first, ok := choices[0].(map[string]any)
	if !ok {
		return "", bad
	}
	message, ok := first["message"].(map[string]any)
	if !ok {
		return "", bad
	}
	content, has := message["content"]
	if !has {
		return "", bad
	}
	if content == nil {
		return "", nil
	}
	text, ok := content.(string)
	if !ok {
		return "", bad
	}
	return text, nil
}

type judge struct {
	endpoint, model, key, identity string
	maxTokens                      int
	timeout                        time.Duration
	client                         *http.Client
}

// judgeKey is the key from the environment, else the first line of the file a setting names. It is never an argument.
func judgeKey() (string, error) {
	if key := settingValue("RUMINATE_JUDGE_KEY"); key != "" {
		return key, nil
	}
	path := strings.TrimSpace(settingValue("RUMINATE_JUDGE_KEY_FILE"))
	if path == "" {
		return "", nil
	}
	f, err := os.Open(path)
	if err != nil {
		return "", errors.New("the file MCM_RUMINATE_JUDGE_KEY_FILE names cannot be read")
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, 64<<10))
	if err != nil {
		return "", errors.New("the file MCM_RUMINATE_JUDGE_KEY_FILE names cannot be read")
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
	raw, model := strings.TrimSpace(settingValue("RUMINATE_JUDGE_URL")), strings.TrimSpace(settingValue("RUMINATE_JUDGE_MODEL"))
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
	declared := map[string]bool{}
	for _, h := range strings.Split(settingValue("RUMINATE_JUDGE_LOCAL_HOSTS"), ",") {
		if h = strings.ToLower(pyStrip(h)); h != "" {
			declared[h] = true
		}
	}
	if mode == "local" && !judgeLocal(host, declared) {
		return nil, fmt.Errorf("%s is not on this machine or network, so entries would leave it: use --judge hosted, or name the host in MCM_RUMINATE_JUDGE_LOCAL_HOSTS", host)
	}
	key, err := judgeKey()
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
	tr := &http.Transport{DialContext: dial, TLSHandshakeTimeout: 10 * time.Second, MaxIdleConnsPerHost: 2, IdleConnTimeout: 90 * time.Second}
	identity := "local:" + model
	if mode == "hosted" {
		// Only a hosted judge may be reached through a proxy; a local one is dialed as named.
		tr.Proxy, identity = http.ProxyFromEnvironment, "hosted:"+host+":"+model
	}
	client := &http.Client{Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("the judge answered with a redirect, which is not followed")
	}}
	return &judge{endpoint: endpoint, model: model, key: key, identity: identity, maxTokens: tokens, timeout: timeout, client: client}, nil
}

type judgeMessage struct {
	Role    string `json:"role"`
	Content string `json:"content"`
}

// ask sends one question as the server worded it and returns the model's words. An error never carries the key.
func (j *judge) ask(ctx context.Context, system, user string) (string, error) {
	body, err := json.Marshal(struct {
		Model       string         `json:"model"`
		Temperature int            `json:"temperature"`
		MaxTokens   int            `json:"max_tokens"`
		Messages    []judgeMessage `json:"messages"`
	}{j.model, 0, j.maxTokens, []judgeMessage{{"system", system}, {"user", user}}})
	if err != nil {
		return "", errors.New("the question could not be written")
	}
	ctx, cancel := context.WithTimeout(ctx, j.timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, j.endpoint, bytes.NewReader(body))
	if err != nil {
		return "", errors.New("the judge could not be reached")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", "mcm-hook/"+version)
	if j.key != "" {
		req.Header.Set("Authorization", "Bearer "+j.key)
	}
	resp, err := j.client.Do(req)
	if err != nil {
		if isTimeout(err) {
			return "", fmt.Errorf("the judge did not answer within %s (MCM_RUMINATE_JUDGE_TIMEOUT)", j.timeout)
		}
		return "", errors.New("the judge could not be reached")
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode > 299 {
		return "", fmt.Errorf("the judge answered %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, judgeReplyMax+1))
	if err != nil || len(raw) > judgeReplyMax {
		return "", errors.New("the judge could not be read")
	}
	return judgeContent(raw)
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
		if reply, err := j.ask(context.Background(), in.System, in.User); err != nil {
			out["verdict"], out["error"] = "failed", err.Error()
		} else {
			out["verdict"], out["reply"] = judgeVerdict(reply), reply
		}
	}
	enc, _ := json.Marshal(out)
	os.Stdout.Write(append(enc, '\n'))
	return 0
}
