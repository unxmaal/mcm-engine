package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// mcm-hook mcp: an MCP server over stdio for one agent session, relaying each call to the server's native API.

const (
	resultHeader   = "Mcm-Result"
	nudgeDivider   = "\n\n---\n"
	replyMax       = 256 << 20
	listMax        = 8 << 20
	eventMax       = 16 << 20
	enrollMax      = 64 << 10
	defaultTimeout = 300 * time.Second
	listTimeout    = 30 * time.Second
)

// revisions are the MCP revisions served, oldest first; the last answers a host that asks for another.
var revisions = []string{"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

var pinForm = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

// serverConf is where the server is, the pin of its key, and the directory of this machine's own key when it is paired. No member is a secret.
type serverConf struct {
	URL    string
	Pin    string
	Client string
	Name   string
}

// defaultServerFile is this user's settings file, the one place a pairing counts without being named.
func defaultServerFile() (string, error) {
	dir, err := os.UserConfigDir()
	if err != nil || dir == "" {
		return "", errors.New("this user's config directory is not known")
	}
	return filepath.Join(dir, "mcm-hook", "server.json"), nil
}

// overrideNames are the settings a pairing replaces, as their environment names without the prefix.
var overrideNames = []string{"SERVER_URL", "SERVER_PIN", "SERVER_FILE", "MCP_URL", "MCP_TOKEN"}

// errNoServer is the one failure that means nothing names a server, as against settings that cannot be used.
var errNoServer = errors.New("no server is set")

// serverSettings is this user's pairing when there is one, and then nothing else is read. With no pairing:
// MCM_SERVER_URL and MCM_SERVER_PIN, else the file MCM_SERVER_FILE names, else this user's settings file.
func serverSettings() (serverConf, error) {
	def, err := defaultServerFile()
	if err != nil {
		return serverConf{}, errors.New("this user's config directory is not known, so whether this machine is paired cannot be told. No server is called")
	}
	_, missing := os.Stat(def)
	switch {
	case missing == nil:
		conf, err := readServerFile(def)
		if err != nil {
			return serverConf{}, fmt.Errorf("%s. No server is called until that file is mended, or removed and this machine paired again", err)
		}
		if conf.Client != "" {
			return conf, nil
		}
	case !os.IsNotExist(missing):
		return serverConf{}, fmt.Errorf("%s cannot be looked at, so whether this machine is paired cannot be told. No server is called", def)
	}
	addr, pin := strings.TrimSpace(settingValue("SERVER_URL")), strings.TrimSpace(settingValue("SERVER_PIN"))
	if addr != "" {
		return serverConf{URL: addr, Pin: pin}, nil
	}
	if pin != "" {
		return serverConf{}, errors.New("MCM_SERVER_PIN is set and MCM_SERVER_URL is not")
	}
	if named := strings.TrimSpace(settingValue("SERVER_FILE")); named != "" {
		if _, err := os.Stat(named); err != nil {
			return serverConf{}, fmt.Errorf("MCM_SERVER_FILE names %s, which cannot be read", named)
		}
		return readServerFile(named)
	}
	if missing != nil {
		return serverConf{}, fmt.Errorf("%w: pair this machine with `mcm-hook pair`, or set MCM_SERVER_URL, or write the address as url in %s", errNoServer, def)
	}
	return readServerFile(def)
}

// ignoredNote names what is set and not used because this user is paired; it never repeats a value.
func ignoredNote(conf serverConf) string {
	def, err := defaultServerFile()
	if err != nil || conf.Client == "" || filepath.Dir(conf.Client) != filepath.Join(filepath.Dir(def), "clients") {
		return ""
	}
	same := map[string]string{"SERVER_URL": conf.URL, "SERVER_PIN": conf.Pin, "SERVER_FILE": def}
	var names []string
	for _, base := range overrideNames {
		for _, source := range settingSources(base) {
			if v := strings.TrimSpace(source[1]); v != "" && v != same[base] {
				names = append(names, source[0])
			}
		}
	}
	if len(names) == 0 {
		return ""
	}
	return fmt.Sprintf("this machine is paired with %s, and the pairing is its only source for the server and its credentials. Set and not used: %s.", conf.URL, strings.Join(names, ", "))
}

// readServerFile reads a settings file: url and pin, and client and name when `mcm-hook pair` wrote it.
func readServerFile(path string) (serverConf, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return serverConf{}, fmt.Errorf("%s cannot be read", path)
	}
	var members map[string]json.RawMessage
	if json.Unmarshal(raw, &members) != nil || members == nil {
		return serverConf{}, fmt.Errorf("%s is not a JSON object", path)
	}
	conf := serverConf{}
	for key, val := range members {
		var text string
		switch {
		case key != "url" && key != "pin" && key != "client" && key != "name":
			return serverConf{}, fmt.Errorf("%s has a member this version does not know: %s", path, key)
		case json.Unmarshal(val, &text) != nil:
			return serverConf{}, fmt.Errorf("%s: %s must be text", path, key)
		case key == "url":
			conf.URL = strings.TrimSpace(text)
		case key == "pin":
			conf.Pin = strings.TrimSpace(text)
		case key == "name":
			conf.Name = text
		case !clientForm.MatchString(text):
			return serverConf{}, fmt.Errorf("%s: client is not a name `mcm-hook pair` wrote", path)
		default:
			conf.Client = filepath.Join(filepath.Dir(path), "clients", text)
		}
	}
	if conf.URL == "" {
		return serverConf{}, fmt.Errorf("%s names no url", path)
	}
	return conf, nil
}

func callTimeout() (time.Duration, error) {
	raw := strings.TrimSpace(settingValue("SERVER_TIMEOUT_S"))
	if raw == "" {
		return defaultTimeout, nil
	}
	secs, err := strconv.ParseFloat(raw, 64)
	if err != nil || secs <= 0 || secs > 86400 {
		return 0, errors.New("MCM_SERVER_TIMEOUT_S must be a number of seconds above 0")
	}
	return time.Duration(secs * float64(time.Second)), nil
}

func onThisMachine(host string) bool {
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

type upstream struct {
	max     int
	base    string
	how     string
	client  *http.Client
	session string
	token   string
	timeout time.Duration
}

// newUpstream is the one pooled client for the server, or why the address or pin cannot be used.
func newUpstream(conf serverConf, timeout time.Duration) (*upstream, error) {
	u, err := url.Parse(conf.URL)
	if err != nil || u.Host == "" || u.Hostname() == "" {
		return nil, errors.New("the server address (MCM_SERVER_URL) must look like https://host:port or http://127.0.0.1:port")
	}
	if u.User != nil {
		return nil, errors.New("the server address must not carry a user name or password")
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return nil, errors.New("the server address must start with http:// or https://")
	}
	if (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("the server address is the scheme, host and port only, with no path or query")
	}
	if conf.Pin != "" && !pinForm.MatchString(conf.Pin) {
		return nil, errors.New("the pin (MCM_SERVER_PIN) must be sha256: followed by 64 lowercase hex digits, as `mcm-engine identity pin` prints it")
	}
	tr := &http.Transport{
		DialContext:         (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		TLSHandshakeTimeout: 10 * time.Second,
		MaxIdleConnsPerHost: 4,
		IdleConnTimeout:     90 * time.Second,
	}
	how := "this machine, plain http"
	if conf.Client != "" && (u.Scheme != "https" || conf.Pin == "") {
		return nil, errors.New("a pairing needs an https address and a pin; these settings have a client key without them. Pair again: `mcm-hook pair --replace`")
	}
	switch {
	case u.Scheme == "http" && conf.Pin != "":
		return nil, errors.New("a pin needs an https address; plain http has no key to check")
	case u.Scheme == "http" && !onThisMachine(u.Hostname()):
		return nil, errors.New("plain http is only for a server on this machine; give an https address for any other")
	case u.Scheme == "https" && conf.Pin != "":
		tr.TLSClientConfig, how = pinnedTLS(conf.Pin), "https, the server's own key pinned"
		if conf.Client != "" {
			mine, err := clientCert(conf.Client)
			if err != nil {
				return nil, err
			}
			tr.TLSClientConfig.GetClientCertificate = func(*tls.CertificateRequestInfo) (*tls.Certificate, error) { return &mine, nil }
			how = "https, the server's own key pinned, this machine's key presented"
		}
	case u.Scheme == "https":
		tr.TLSClientConfig, tr.Proxy, how = &tls.Config{MinVersion: tls.VersionTLS12}, http.ProxyFromEnvironment, "https, certificate checked against public authorities"
	}
	id := make([]byte, 16)
	if _, err := rand.Read(id); err != nil {
		return nil, errors.New("no random source for a session id")
	}
	client := &http.Client{Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error {
		return errors.New("the server answered with a redirect, which is not followed")
	}}
	token := ""
	if conf.Client == "" {
		token = pyStrip(settingValue("MCP_TOKEN"))
	}
	return &upstream{max: replyMax, base: u.Scheme + "://" + u.Host, how: how, client: client, session: "mcp-" + hex.EncodeToString(id),
		token: token, timeout: timeout}, nil
}

func (u *upstream) do(ctx context.Context, method, path string, body []byte) (int, http.Header, []byte, error) {
	return u.doMax(ctx, method, path, body, u.max)
}

// doMax is do for a reply that has no reason to be larger than max bytes.
func (u *upstream) doMax(ctx context.Context, method, path string, body []byte, max int) (int, http.Header, []byte, error) {
	var rd io.Reader
	if body != nil {
		rd = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, u.base+path, rd)
	if err != nil {
		return 0, nil, nil, err
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", "mcm-hook/"+version)
	req.Header.Set("Mcm-Session", u.session)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if u.token != "" {
		req.Header.Set("Authorization", "Bearer "+u.token)
	}
	resp, err := u.client.Do(req)
	if err != nil {
		return 0, nil, nil, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, int64(max)+1))
	if err != nil {
		return 0, nil, nil, err
	}
	if len(raw) > max {
		return 0, nil, nil, fmt.Errorf("the reply is over %d bytes", max)
	}
	return resp.StatusCode, resp.Header, raw, nil
}

// why turns a failed request into a sentence for the agent; it names the address and never a credential.
func (u *upstream) why(err error) string {
	var unknown x509.UnknownAuthorityError
	var host x509.HostnameError
	var invalid x509.CertificateInvalidError
	var urlErr *url.Error
	inner := err
	if errors.As(err, &urlErr) {
		inner = urlErr.Err
	}
	switch {
	case errors.Is(err, errPin) || strings.Contains(err.Error(), errPin.Error()):
		return fmt.Sprintf("mcm-hook: %s at %s. Nothing was sent. If the server's key was replaced on purpose, "+
			"pair again with its new pin; if not, this is not the server you paired with.", errPin, u.base)
	case errors.As(err, &unknown) || errors.As(err, &host) || errors.As(err, &invalid):
		return fmt.Sprintf("mcm-hook: the certificate of %s is not one a public authority vouches for. Nothing was "+
			"sent. A server that uses its own key needs its pin (MCM_SERVER_PIN).", u.base)
	case isTimeout(err):
		return fmt.Sprintf("mcm-hook: no answer from the server at %s within %s (MCM_SERVER_TIMEOUT_S).", u.base, u.timeout)
	}
	return fmt.Sprintf("mcm-hook: cannot reach the server at %s: %s", u.base, inner)
}

type capability struct {
	Name        string          `json:"name"`
	Description string          `json:"description"`
	Arguments   json.RawMessage `json:"arguments"`
	Result      json.RawMessage `json:"result"`
}

type described struct {
	Instructions string `json:"instructions"`
	Server       struct {
		Name string `json:"name"`
	} `json:"server"`
	Capabilities []capability `json:"capabilities"`
}

func (u *upstream) describe(ctx context.Context) (*described, error) {
	limit := u.timeout
	if limit > listTimeout {
		limit = listTimeout
	}
	ctx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	status, _, raw, err := u.doMax(ctx, http.MethodGet, "/api/v1/capabilities", nil, listMax)
	if err != nil {
		return nil, errors.New(u.why(err))
	}
	var out described
	if status != http.StatusOK || json.Unmarshal(raw, &out) != nil || out.Capabilities == nil {
		return nil, errors.New(u.unexpected(status, raw))
	}
	return &out, nil
}

type apiError struct {
	Error  string          `json:"error"`
	Detail json.RawMessage `json:"detail"`
	Limit  json.Number     `json:"limit"`
}

func (u *upstream) unexpected(status int, raw []byte) string {
	var e apiError
	said := ""
	if json.Unmarshal(raw, &e) == nil && e.Error != "" {
		said = ": " + e.Error
	}
	switch {
	case status == http.StatusUnauthorized && e.Error == "client_certificate_required":
		return fmt.Sprintf("mcm-hook: the server at %s refused this client (HTTP 401%s). This machine is not paired with it: "+
			"run `mcm-engine pair` on the server, then `mcm-hook pair` here.", u.base, said)
	case status == http.StatusUnauthorized:
		return fmt.Sprintf("mcm-hook: the server at %s refused this client (HTTP 401%s).", u.base, said)
	case status == http.StatusForbidden && e.Error == "revoked":
		return fmt.Sprintf("mcm-hook: this client was revoked on the server at %s (HTTP 403%s). To use it again, pair again: "+
			"`mcm-engine pair` on the server, then `mcm-hook pair --replace` here.", u.base, said)
	case status == http.StatusForbidden && e.Error == "unknown_client":
		return fmt.Sprintf("mcm-hook: the server at %s does not know this client's key (HTTP 403%s). Pair again: "+
			"`mcm-engine pair` on the server, then `mcm-hook pair --replace` here.", u.base, said)
	}
	return fmt.Sprintf("mcm-hook: unexpected reply from the server at %s (HTTP %d%s). It may be older than this client.", u.base, status, said)
}

type rpcError struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type rpcReply struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Result  any             `json:"result,omitempty"`
	Error   *rpcError       `json:"error,omitempty"`
}

type textBlock struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

type toolResult struct {
	Content    []textBlock        `json:"content"`
	Structured *map[string]string `json:"structuredContent,omitempty"`
	IsError    bool               `json:"isError"`
}

func failed(text string) toolResult {
	return toolResult{Content: []textBlock{{"text", text}}, IsError: true}
}

type adapter struct {
	up     *upstream
	broken error
	idle   string
	out    io.Writer
	log    io.Writer
	wmu    sync.Mutex
	mu     sync.Mutex
	calls  map[string]context.CancelFunc
	shapes map[string]bool
}

func (a *adapter) write(reply rpcReply) {
	reply.JSONRPC = "2.0"
	if reply.ID == nil {
		reply.ID = json.RawMessage("null")
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if enc.Encode(reply) != nil {
		return
	}
	a.wmu.Lock()
	defer a.wmu.Unlock()
	a.out.Write(buf.Bytes())
}

func (a *adapter) refuse(id json.RawMessage, code int, message string) {
	a.write(rpcReply{ID: id, Error: &rpcError{code, message}})
}

// oneString says whether a capability declares its result as one string, the shape MCP wraps as {"result": text}.
func oneString(schema json.RawMessage) bool {
	var s struct {
		Properties map[string]struct {
			Type string `json:"type"`
		} `json:"properties"`
	}
	if len(schema) == 0 || json.Unmarshal(schema, &s) != nil {
		return false
	}
	return len(s.Properties) == 1 && s.Properties["result"].Type == "string"
}

func (a *adapter) describe(ctx context.Context) (*described, error) {
	if a.idle != "" {
		d := &described{Instructions: a.idle, Capabilities: []capability{}}
		d.Server.Name = "mcm-engine"
		return d, nil
	}
	if a.broken != nil {
		return nil, a.broken
	}
	d, err := a.up.describe(ctx)
	if err != nil {
		return nil, err
	}
	shapes := map[string]bool{}
	for _, c := range d.Capabilities {
		shapes[c.Name] = oneString(c.Result)
	}
	a.mu.Lock()
	a.shapes = shapes
	a.mu.Unlock()
	return d, nil
}

func (a *adapter) wraps(ctx context.Context, name string) (bool, error) {
	a.mu.Lock()
	wrap, known := a.shapes[name]
	a.mu.Unlock()
	if known {
		return wrap, nil
	}
	if _, err := a.describe(ctx); err != nil {
		return false, err
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.shapes[name], nil
}

func detailText(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) == nil {
		return text
	}
	var rows []struct {
		Argument string `json:"argument"`
		Problem  string `json:"problem"`
	}
	if json.Unmarshal(raw, &rows) == nil && len(rows) > 0 {
		parts := make([]string, len(rows))
		for i, r := range rows {
			parts[i] = r.Problem
			if r.Argument != "" {
				parts[i] = r.Argument + ": " + r.Problem
			}
		}
		return strings.Join(parts, "; ")
	}
	return string(raw)
}

type callFault int

const (
	served callFault = iota
	noSuchTool
	linkFailed
)

// call relays one call to the API; the result reads as the server's own MCP endpoint would give it.
func (u *upstream) call(ctx context.Context, name string, arguments json.RawMessage) (toolResult, callFault, error) {
	ctx, cancel := context.WithTimeout(ctx, u.timeout)
	defer cancel()
	status, header, raw, err := u.do(ctx, http.MethodPost, "/api/v1/call/"+url.PathEscape(name), arguments)
	if err != nil {
		return failed(u.why(err)), linkFailed, err
	}
	if status != http.StatusOK {
		var e apiError
		known := json.Unmarshal(raw, &e) == nil && e.Error != ""
		switch {
		case status == http.StatusNotFound && known:
			return failed("Unknown tool: " + name), noSuchTool, nil
		case known && (e.Error == "refused" || e.Error == "failed" || e.Error == "bad_arguments"):
			return failed("Error executing tool " + name + ": " + detailText(e.Detail)), served, nil
		case known && e.Error == "too_large":
			return failed("Error executing tool " + name + ": the arguments are over the server's limit of " + e.Limit.String() + " bytes"), served, nil
		}
		return failed(u.unexpected(status, raw)), linkFailed, errMCP
	}
	var text string
	switch header.Get(resultHeader) {
	case "text":
		var body struct {
			Text  string `json:"text"`
			Nudge string `json:"nudge"`
		}
		if json.Unmarshal(raw, &body) != nil {
			return failed(u.unexpected(status, nil)), linkFailed, errMCP
		}
		text = body.Text
		if body.Nudge != "" {
			text += nudgeDivider + body.Nudge
		}
	case "object":
		text = string(bytes.TrimSpace(raw))
	default:
		return failed(fmt.Sprintf("mcm-hook: the server at %s did not say whether its reply is text or an object (no %s header). "+
			"It may be older than this client.", u.base, resultHeader)), linkFailed, errMCP
	}
	return toolResult{Content: []textBlock{{"text", text}}}, served, nil
}

func (a *adapter) call(ctx context.Context, name string, arguments json.RawMessage) toolResult {
	if a.idle != "" {
		return failed(a.idle)
	}
	if a.broken != nil {
		return failed("mcm-hook: " + a.broken.Error())
	}
	wrap, err := a.wraps(ctx, name)
	if err != nil {
		return failed(err.Error())
	}
	out, _, _ := a.up.call(ctx, name, arguments)
	if wrap && !out.IsError {
		text := out.Content[0].Text
		out.Structured = &map[string]string{"result": text}
	}
	return out
}

type rpcRequest struct {
	ID     json.RawMessage `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params"`
	Result json.RawMessage `json:"result"`
	Error  json.RawMessage `json:"error"`
}

func (a *adapter) handle(ctx context.Context, line []byte, wg *sync.WaitGroup) {
	line = bytes.TrimSpace(line)
	if len(line) == 0 {
		return
	}
	if line[0] == '[' {
		a.refuse(nil, -32600, "a batch of messages is not served; send one message a line")
		return
	}
	var req rpcRequest
	if line[0] != '{' || json.Unmarshal(line, &req) != nil {
		a.refuse(nil, -32700, "the line is not a JSON message")
		return
	}
	if req.Method == "" {
		if req.Result == nil && req.Error == nil {
			a.refuse(req.ID, -32600, "the message names no method")
		}
		return
	}
	if req.ID == nil {
		if req.Method == "notifications/cancelled" {
			var p struct {
				RequestID json.RawMessage `json:"requestId"`
			}
			if json.Unmarshal(req.Params, &p) == nil && p.RequestID != nil {
				a.mu.Lock()
				if cancel := a.calls[string(p.RequestID)]; cancel != nil {
					cancel()
				}
				a.mu.Unlock()
			}
		}
		return
	}
	switch req.Method {
	case "initialize":
		var p struct {
			ProtocolVersion string `json:"protocolVersion"`
		}
		json.Unmarshal(req.Params, &p)
		d, err := a.describe(ctx)
		if err != nil {
			fmt.Fprintln(a.log, "mcm-hook mcp:", err)
			a.refuse(req.ID, -32000, err.Error())
			return
		}
		revision := revisions[len(revisions)-1]
		for _, r := range revisions {
			if r == p.ProtocolVersion {
				revision = r
			}
		}
		a.write(rpcReply{ID: req.ID, Result: map[string]any{
			"protocolVersion": revision,
			"capabilities":    map[string]any{"tools": map[string]any{"listChanged": false}},
			"serverInfo":      map[string]any{"name": d.Server.Name, "version": version},
			"instructions":    d.Instructions,
		}})
	case "ping":
		a.write(rpcReply{ID: req.ID, Result: map[string]any{}})
	case "tools/list":
		d, err := a.describe(ctx)
		if err != nil {
			a.refuse(req.ID, -32000, err.Error())
			return
		}
		type tool struct {
			Name        string          `json:"name"`
			Description string          `json:"description"`
			Input       json.RawMessage `json:"inputSchema"`
			Output      json.RawMessage `json:"outputSchema,omitempty"`
		}
		tools := make([]tool, len(d.Capabilities))
		for i, c := range d.Capabilities {
			tools[i] = tool{Name: c.Name, Description: c.Description, Input: c.Arguments}
			if len(c.Result) > 0 && string(c.Result) != "null" {
				tools[i].Output = c.Result
			}
		}
		a.write(rpcReply{ID: req.ID, Result: map[string]any{"tools": tools}})
	case "resources/list":
		a.write(rpcReply{ID: req.ID, Result: map[string]any{"resources": []any{}}})
	case "resources/templates/list":
		a.write(rpcReply{ID: req.ID, Result: map[string]any{"resourceTemplates": []any{}}})
	case "prompts/list":
		a.write(rpcReply{ID: req.ID, Result: map[string]any{"prompts": []any{}}})
	case "tools/call":
		var p struct {
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
		}
		if json.Unmarshal(req.Params, &p) != nil || p.Name == "" {
			a.refuse(req.ID, -32602, "tools/call needs the name of a tool")
			return
		}
		if len(p.Arguments) == 0 || string(p.Arguments) == "null" {
			p.Arguments = json.RawMessage("{}")
		}
		callCtx, cancel := context.WithCancel(ctx)
		key := string(req.ID)
		a.mu.Lock()
		a.calls[key] = cancel
		a.mu.Unlock()
		wg.Add(1)
		go func() {
			defer wg.Done()
			result := a.call(callCtx, p.Name, p.Arguments)
			dropped := callCtx.Err() != nil
			a.mu.Lock()
			delete(a.calls, key)
			a.mu.Unlock()
			cancel()
			if !dropped {
				a.write(rpcReply{ID: req.ID, Result: result})
			}
		}()
	default:
		a.refuse(req.ID, -32601, "Method not found: "+req.Method)
	}
}

// serveMCP answers the host until its input ends or ctx is done; every message out is one line of JSON.
func serveMCP(ctx context.Context, in io.Reader, out io.Writer, log io.Writer, up *upstream, broken error) {
	serveWith(ctx, in, &adapter{up: up, broken: broken, out: out, log: log})
}

func serveWith(ctx context.Context, in io.Reader, a *adapter) {
	ctx, cancel := context.WithCancel(ctx)
	a.calls = map[string]context.CancelFunc{}
	var wg sync.WaitGroup
	rd := bufio.NewReaderSize(in, 64<<10)
	for {
		line, err := rd.ReadBytes('\n')
		a.handle(ctx, line, &wg)
		if err != nil {
			break
		}
	}
	cancel()
	wg.Wait()
}

// mcpSetup is the server to relay to, or why there is none. A plugin on a machine nothing names a server for
// gets neither: it serves no tools and tells the agent how to pair (#455).
func mcpSetup() (up *upstream, broken error, idle string) {
	conf, broken := serverSettings()
	if pluginMode && errors.Is(broken, errNoServer) {
		self, err := os.Executable()
		if err != nil || self == "" {
			self = "mcm-hook"
		}
		return nil, nil, "mcm-engine: this machine is not paired with a knowledge-base server yet, so there are no knowledge-base tools in this session. To pair it, the user runs `mcm-engine pair --name NAME` on the server, which prints one line, then `" + self + " pair` on this machine and pastes that line, and starts a new session."
	}
	timeout, terr := callTimeout()
	if broken == nil {
		broken = terr
	}
	if broken == nil {
		up, broken = newUpstream(conf, timeout)
	}
	if broken == nil {
		fmt.Fprintf(os.Stderr, "mcm-hook mcp: relaying to %s (%s)\n", up.base, up.how)
		if note := ignoredNote(conf); note != "" {
			fmt.Fprintln(os.Stderr, "mcm-hook mcp: "+note)
		}
	}
	return up, broken, ""
}

func runMCP() int {
	up, broken, idle := mcpSetup()
	switch {
	case idle != "":
		fmt.Fprintln(os.Stderr, "mcm-hook mcp:", idle)
	case broken != nil:
		fmt.Fprintln(os.Stderr, "mcm-hook mcp:", broken)
	default:
		defer up.client.CloseIdleConnections()
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	done := make(chan struct{})
	go func() {
		serveWith(ctx, os.Stdin, &adapter{up: up, broken: broken, idle: idle, out: os.Stdout, log: os.Stderr})
		close(done)
	}()
	select {
	case <-done:
	case <-ctx.Done():
	}
	return 0
}
